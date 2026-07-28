"""GeoJSON adapter for static geofence inputs."""

from dataclasses import dataclass
from math import isfinite
from pathlib import Path

from pydantic import ValidationError

from bvlos_sim.adapters.assets.geojson import (
    GeoJsonEntry,
    GeoJsonGeometryType,
    GeoJsonLoadStage,
    geojson_entries_from_root,
    polygon_payloads_from_geometry,
    read_geojson_object,
)
from bvlos_sim.adapters.io import InputDocument, validation_error_summary
from bvlos_sim.estimator.core.enums import FailureCode, FailureKind, GeofenceKind
from bvlos_sim.estimator.core.geofence import GeofenceZone
from bvlos_sim.estimator.core.results import EstimatorContextValue, EstimatorFailure

GeofenceLoadStage = GeoJsonLoadStage

_SUPPORTED_ROOT_GEOMETRIES = {
    GeoJsonGeometryType.POLYGON,
    GeoJsonGeometryType.MULTI_POLYGON,
}
_TIME_WINDOW_PROPERTY_NAMES = ("active_from", "active_until", "recurrence")
_ALTITUDE_PROPERTY_NAMES = ("floor_m", "ceiling_m")
_AIRSPACE_CLASS_PROPERTY_NAME = "airspace_class"
_AIRSPACE_CLASS_SOURCE_SCOPE_PROPERTY_NAME = "airspace_class_source_scope"


@dataclass(frozen=True)
class GeofenceLoadError(ValueError):
    """Raised when GeoJSON geofence input cannot be loaded."""

    message: str
    path: Path
    stage: GeofenceLoadStage
    failure: EstimatorFailure
    document: InputDocument | None = None

    def __str__(self) -> str:
        return self.message


def load_geofences(path: Path) -> tuple[list[GeofenceZone], InputDocument]:
    """Load static geofence zones from a GeoJSON file."""

    root, document = read_geojson_object(
        path,
        format_error_message="Unsupported geofence file format. Use .geojson or .json.",
        read_error_message="Unable to read geofence file.",
        parse_error_message="Unable to parse geofence GeoJSON file.",
        root_error_message="Geofence GeoJSON root must be an object.",
        error_factory=_invalid_geometry_error,
    )
    entries = geojson_entries_from_root(
        root,
        default_id_prefix="geofence",
        supported_root_geometry_types=_SUPPORTED_ROOT_GEOMETRIES,
        unsupported_root_message="Unsupported GeoJSON geofence root type.",
        path=path,
        document=document,
        invalid_geometry_error=_invalid_geometry_error,
        unsupported_geometry_error=_unsupported_geometry_error,
    )
    zones = [_zone_from_entry(entry, path=path, document=document) for entry in entries]
    return zones, document


def _zone_from_entry(
    entry: GeoJsonEntry,
    *,
    path: Path,
    document: InputDocument,
) -> GeofenceZone:
    kind = _parse_kind(
        entry.properties.get("kind", GeofenceKind.FORBIDDEN),
        entry,
        path=path,
        document=document,
    )
    polygons = polygon_payloads_from_geometry(
        entry.geometry,
        feature_index=entry.index,
        unsupported_message="Unsupported GeoJSON geofence geometry type.",
        path=path,
        document=document,
        invalid_geometry_error=_invalid_geometry_error,
        unsupported_geometry_error=_unsupported_geometry_error,
    )

    try:
        payload = {
            "id": entry.id,
            "kind": kind,
            "geometry": {"polygons": polygons},
            **_zone_properties(entry, path=path, document=document),
        }
        return GeofenceZone.model_validate(payload)
    except ValidationError as exc:
        raise _schema_validation_error(
            exc,
            path=path,
            document=document,
            feature_index=entry.index,
        ) from exc


def _zone_properties(
    entry: GeoJsonEntry,
    *,
    path: Path,
    document: InputDocument,
) -> dict[str, object]:
    properties: dict[str, object] = {
        name: entry.properties[name]
        for name in _TIME_WINDOW_PROPERTY_NAMES
        if name in entry.properties
    }
    properties.update(
        {
            name: _parse_altitude_property(
                entry.properties[name],
                property_name=name,
                entry=entry,
                path=path,
                document=document,
            )
            for name in _ALTITUDE_PROPERTY_NAMES
            if name in entry.properties
        }
    )
    if _AIRSPACE_CLASS_PROPERTY_NAME in entry.properties:
        airspace_class = _parse_airspace_class_property(
            entry.properties[_AIRSPACE_CLASS_PROPERTY_NAME],
            entry=entry,
            path=path,
            document=document,
        )
        if airspace_class is not None:
            properties[_AIRSPACE_CLASS_PROPERTY_NAME] = airspace_class
    if _AIRSPACE_CLASS_SOURCE_SCOPE_PROPERTY_NAME in entry.properties:
        source_scope = entry.properties[_AIRSPACE_CLASS_SOURCE_SCOPE_PROPERTY_NAME]
        if not isinstance(source_scope, dict):
            raise _invalid_geometry_error(
                "GeoJSON geofence airspace_class_source_scope must be an object.",
                path,
                GeofenceLoadStage.SCHEMA_VALIDATION,
                {
                    "feature_index": entry.index,
                    "property": _AIRSPACE_CLASS_SOURCE_SCOPE_PROPERTY_NAME,
                    "value_type": type(source_scope).__name__,
                },
                document,
            )
        properties["metadata"] = {
            _AIRSPACE_CLASS_SOURCE_SCOPE_PROPERTY_NAME: source_scope
        }
    return properties


def _parse_airspace_class_property(
    value: object,
    *,
    entry: GeoJsonEntry,
    path: Path,
    document: InputDocument,
) -> str | None:
    """Return the recorded airspace class label, or None when the source had none.

    ``fetch_geofences.py`` writes this alongside ``kind`` so a reader can still
    tell a Class D control zone from a prohibited area after both were mapped to
    ``forbidden``. Dropping it here is what left the SORA Air Risk Class picking
    its row from an operator boolean while the airspace data sat unread in the
    file, so it is carried through to the zone.

    A non-string value is refused rather than coerced. openAIP transmits
    ``icaoClass`` and ``type`` as integer enums, and ``str(3)`` cannot be told
    apart from Class D or a prohibited area; accepting it would put a number
    where a class letter belongs and read as a class nothing recorded.
    """

    if not isinstance(value, str):
        raise _invalid_geometry_error(
            "GeoJSON geofence airspace_class must be a decoded class or area "
            "type label, not a raw source enum value.",
            path,
            GeofenceLoadStage.SCHEMA_VALIDATION,
            {
                "feature_index": entry.index,
                "property": _AIRSPACE_CLASS_PROPERTY_NAME,
                "value_type": type(value).__name__,
            },
            document,
        )
    label = value.strip().upper()
    # The fetcher writes "" when the source recorded no class at all; that is an
    # absent label, not a zone whose class is the empty string.
    return label or None


def _parse_altitude_property(
    value: object,
    *,
    property_name: str,
    entry: GeoJsonEntry,
    path: Path,
    document: InputDocument,
) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _invalid_geometry_error(
            "GeoJSON geofence altitude properties must be numbers.",
            path,
            GeofenceLoadStage.SCHEMA_VALIDATION,
            {
                "feature_index": entry.index,
                "property": property_name,
                "value_type": type(value).__name__,
            },
            document,
        )
    altitude_m = float(value)
    # A non-finite bound disarms the zone rather than failing: every altitude
    # comparison against NaN is False, so the zone reads as inactive at every
    # altitude and a forbidden zone straddling the route stops blocking.
    if not isfinite(altitude_m):
        raise _invalid_geometry_error(
            "GeoJSON geofence altitude properties must be finite.",
            path,
            GeofenceLoadStage.SCHEMA_VALIDATION,
            {
                "feature_index": entry.index,
                "property": property_name,
                "value": str(altitude_m),
            },
            document,
        )
    return altitude_m


def _parse_kind(
    value: object,
    entry: GeoJsonEntry,
    *,
    path: Path,
    document: InputDocument,
) -> GeofenceKind:
    try:
        return GeofenceKind(str(value))
    except ValueError as exc:
        raise _invalid_geometry_error(
            "GeoJSON geofence kind must be forbidden or required.",
            path,
            GeofenceLoadStage.FEATURE,
            {"feature_index": entry.index, "kind": str(value)},
            document,
        ) from exc


def _schema_validation_error(
    exc: ValidationError,
    *,
    path: Path,
    document: InputDocument,
    feature_index: int,
) -> GeofenceLoadError:
    return _invalid_geometry_error(
        "GeoJSON geofence geometry failed schema validation.",
        path,
        GeofenceLoadStage.GEOMETRY,
        {"feature_index": feature_index, **validation_error_summary(exc)},
        document,
    )


def _invalid_geometry_error(
    message: str,
    path: Path,
    stage: GeofenceLoadStage,
    context: dict[str, EstimatorContextValue],
    document: InputDocument | None,
) -> GeofenceLoadError:
    code = (
        FailureCode.ASSET_LOAD_ERROR
        if stage == GeofenceLoadStage.READ
        else FailureCode.INVALID_GEOMETRY
    )
    return _error(
        message,
        path=path,
        stage=stage,
        kind=FailureKind.INVALID_INPUT,
        code=code,
        context=context,
        document=document,
    )


def _unsupported_geometry_error(
    message: str,
    path: Path,
    geometry_type: str,
    feature_index: int | None,
    document: InputDocument | None,
) -> GeofenceLoadError:
    context: dict[str, EstimatorContextValue] = {
        "geometry_type": geometry_type,
        "stage": GeofenceLoadStage.GEOMETRY.value,
    }
    if feature_index is not None:
        context["feature_index"] = feature_index
    return _error(
        message,
        path=path,
        stage=GeofenceLoadStage.GEOMETRY,
        kind=FailureKind.UNSUPPORTED,
        code=FailureCode.UNSUPPORTED_GEOMETRY_TYPE,
        context=context,
        document=document,
    )


def _error(
    message: str,
    *,
    path: Path,
    stage: GeofenceLoadStage,
    kind: FailureKind,
    code: FailureCode,
    context: dict[str, EstimatorContextValue],
    document: InputDocument | None = None,
) -> GeofenceLoadError:
    return GeofenceLoadError(
        message=message,
        path=path,
        stage=stage,
        document=document,
        failure=EstimatorFailure(
            kind=kind,
            code=code,
            message=message,
            context={
                "input_name": "geofences",
                "path": str(path),
                "stage": stage.value,
                **context,
            },
        ),
    )
