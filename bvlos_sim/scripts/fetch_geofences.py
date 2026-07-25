"""Fetch airspace geofences and write a geofences.geojson for the estimator.

Primary source: OpenAIP (requires free API key, --source openaip --api-key KEY).
Fallback: Overpass API (keyless, way-based airspace only).

The estimator's geofence kinds are `forbidden` (keep out) and `required` (stay
in) — there is no advisory kind. This fetcher therefore writes keep-out zones
only: airspace an uncoordinated BVLOS flight must not enter without a clearance
it does not have. Airspace that is not a keep-out is skipped rather than written
under a kind that would misstate it.
"""

import argparse
import json
import sys
from pathlib import Path

try:
    import requests
except ImportError:
    requests = None  # type: ignore[assignment]

try:
    from . import _overpass
except ImportError:
    import _overpass  # type: ignore[no-redef]  # executed as a script

try:  # package import
    from ._attribution import OPENSTREETMAP, print_attribution
except ImportError:  # executed as a script
    from _attribution import OPENSTREETMAP, print_attribution  # type: ignore[no-redef]

_MISSING_REQUESTS = (
    "'requests' package not installed; run: pip install 'bvlos-sim[scripts]'"
)

_OPENAIP_URL = "https://api.openaip.net/api/airspaces"
_OVERPASS_URL = "https://overpass-api.de/api/interpreter"
# Airspace classes an uncoordinated BVLOS flight must stay out of. Class C and
# D control zones need an ATC clearance the flight has not obtained, so they are
# keep-outs in exactly the same operational sense as restricted, prohibited and
# danger areas. OpenAIP records the class under `icaoClass` and the area type
# (RESTRICTED/PROHIBITED/DANGER) under `type`; Overpass tags both as
# `icao:class`, where R and P are restricted and prohibited areas.
_OPENAIP_KEEP_OUT_CLASSES = {"RESTRICTED", "PROHIBITED", "DANGER", "C", "D"}
_OVERPASS_KEEP_OUT_CLASSES = {"C", "D", "R", "P"}
_KEEP_OUT_KIND = "forbidden"
_SUPPORTED_GEOMETRY_TYPES = {"Polygon", "MultiPolygon"}
_TIME_WINDOW_SOURCE_KEYS = {
    "active_from": ("active_from", "activeFrom", "valid_from", "validFrom"),
    "active_until": ("active_until", "activeUntil", "valid_until", "validUntil"),
    "recurrence": ("recurrence",),
}
_SUPPORTED_RECURRENCES = {"daily", "weekdays"}


def _object_dict(value: object) -> dict[str, object]:
    """Return a string-keyed dict when value is object-like."""
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items()}


def _object_list(value: object) -> list[object]:
    """Return value when it is a list."""
    if not isinstance(value, list):
        return []
    return value


def _time_window_properties(source: dict[str, object]) -> dict[str, str]:
    """Return estimator time-window properties copied from source metadata."""
    properties: dict[str, str] = {}
    for target_key, source_keys in _TIME_WINDOW_SOURCE_KEYS.items():
        raw_value = next(
            (source[key] for key in source_keys if key in source),
            None,
        )
        if raw_value is None:
            continue
        value = str(raw_value)
        if target_key == "recurrence":
            value = value.lower()
            if value not in _SUPPORTED_RECURRENCES:
                continue
        properties[target_key] = value
    return properties


def _openaip_features(
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
    api_key: str,
) -> list[dict[str, object]]:
    """Call OpenAIP API and return a list of GeoJSON Feature dicts."""
    if requests is None:
        raise RuntimeError(_MISSING_REQUESTS)
    params = {"bbox": f"{lon_min},{lat_min},{lon_max},{lat_max}"}
    headers = {"x-openaip-api-key": api_key}
    resp = requests.get(_OPENAIP_URL, params=params, headers=headers, timeout=60)
    resp.raise_for_status()
    payload: object = resp.json()
    features = _object_list(_object_dict(payload).get("features"))
    return [
        feature
        for raw_feature in features
        if (feature := _openaip_feature(_object_dict(raw_feature))) is not None
    ]


def _openaip_feature(feature: dict[str, object]) -> dict[str, object] | None:
    """Convert a single OpenAIP feature to estimator geofence GeoJSON."""
    geometry = _object_dict(feature.get("geometry"))
    geometry_type = geometry.get("type")
    if geometry_type not in _SUPPORTED_GEOMETRY_TYPES:
        return None

    properties = _object_dict(feature.get("properties"))
    kind = _openaip_kind(properties)
    if kind is None:
        return None

    name_value = properties.get("name")
    name = "Unknown" if name_value is None else str(name_value)
    output_properties = {
        "kind": kind,
        "name": name,
        "airspace_class": _openaip_airspace_class(properties),
    }
    output_properties.update(_time_window_properties(properties))
    return {
        "type": "Feature",
        "geometry": geometry,
        "properties": output_properties,
    }


def _overpass_elements(
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
) -> list[dict[str, object]]:
    """Call Overpass API and return raw element list."""
    if requests is None:
        raise RuntimeError(_MISSING_REQUESTS)
    bbox = f"{lat_min},{lon_min},{lat_max},{lon_max}"
    query = (
        "[out:json];\n"
        "(\n"
        f'  way["boundary"="aeronautical"]["icao:class"~"^(C|D|R|P)$"]({bbox});\n'
        ");\n"
        "out geom;\n"
    )
    headers = {"User-Agent": "bvlos-sim/fetch_geofences (github.com/Monotox/bvlos-sim)"}
    resp = _overpass.post_with_retry(
        _OVERPASS_URL, data={"data": query}, headers=headers, timeout=60
    )
    payload: object = resp.json()
    elements = _object_list(_object_dict(payload).get("elements"))
    return [_object_dict(element) for element in elements if isinstance(element, dict)]


def _way_to_feature(element: dict[str, object]) -> dict[str, object] | None:
    """Convert a single Overpass way element to a GeoJSON Feature or None."""
    if element.get("type") != "way":
        return None

    tags = _object_dict(element.get("tags"))
    kind = _overpass_kind(tags)
    if kind is None:
        return None

    geometry = _object_list(element.get("geometry"))
    coordinates = [_node_coordinate(node) for node in geometry]
    non_null: list[list[float]] = [c for c in coordinates if c is not None]
    if len(non_null) < 3:
        return None

    ring = non_null
    if ring[0] != ring[-1]:
        ring.append(ring[0])

    properties = {
        "kind": kind,
        "name": _overpass_name(tags),
        "airspace_class": _overpass_airspace_class(tags),
    }
    properties.update(_time_window_properties(tags))
    return {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [ring]},
        "properties": properties,
    }


def _node_coordinate(node: object) -> list[float] | None:
    """Convert an Overpass geometry node to a lon-lat coordinate."""
    node_dict = _object_dict(node)
    lat = node_dict.get("lat")
    lon = node_dict.get("lon")
    if not isinstance(lat, int | float) or isinstance(lat, bool):
        return None
    if not isinstance(lon, int | float) or isinstance(lon, bool):
        return None
    return [float(lon), float(lat)]


def _openaip_airspace_class(properties: dict[str, object]) -> str:
    """Return the OpenAIP airspace class exactly as the source recorded it.

    OpenAIP carries the ICAO class in `icaoClass` and falls back to the area
    `type` for airspace that has no class of its own (restricted, prohibited
    and danger areas). The raw value is copied into the output feature so an
    operator reading the geofence file can still tell a class D control zone
    from a prohibited area after both were mapped to the same kind.
    """
    raw_class = properties.get("icaoClass")
    if raw_class is None:
        raw_class = properties.get("type")
    return "" if raw_class is None else str(raw_class)


def _overpass_airspace_class(tags: dict[str, object]) -> str:
    """Return the Overpass icao:class tag exactly as the source recorded it."""
    raw_class = tags.get("icao:class")
    return "" if raw_class is None else str(raw_class)


def _openaip_kind(properties: dict[str, object]) -> str | None:
    """Map an OpenAIP airspace record to a geofence kind, or None to skip it.

    The OpenAIP query is not class-filtered, so it returns everything in the
    bounding box down to uncontrolled class G. Only keep-out airspace becomes a
    `forbidden` zone; the rest is skipped, because writing it as `forbidden`
    would ground missions in ordinary airspace and there is no other kind that
    means "fly here with care".
    """
    if _openaip_airspace_class(properties).upper() in _OPENAIP_KEEP_OUT_CLASSES:
        return _KEEP_OUT_KIND
    return None


def _overpass_kind(tags: dict[str, object]) -> str | None:
    """Map an Overpass icao:class tag to a geofence kind, or None to skip it.

    The Overpass query already restricts the result to classes C, D, R and P,
    so every element that reaches this function is normally a keep-out. The
    membership test is still applied so a hand-built or future query cannot
    smuggle uncontrolled airspace into the file as a keep-out zone.
    """
    if _overpass_airspace_class(tags).upper() in _OVERPASS_KEEP_OUT_CLASSES:
        return _KEEP_OUT_KIND
    return None


def _overpass_name(tags: dict[str, object]) -> str:
    """Return Overpass display name for a geofence."""
    name = tags.get("name")
    if name is not None:
        return str(name)
    class_name = tags.get("icao:class")
    if class_name is not None:
        return str(class_name)
    return "Unknown"


def _empty_features_error(source: str) -> str:
    """Return the refusal message for a fetch that produced zero features."""
    message = (
        "Error: no geofence features found; refusing to write an empty "
        "airspace file. "
    )
    if source == "overpass":
        message += (
            "Overpass returns way-based airspace only and skips relation-based "
            "zones (most CTR/TMA); retry with --source openaip for complete "
            "coverage, or pass "
        )
    else:
        message += "Pass "
    return message + "--allow-empty if the area genuinely has no keep-out airspace."



def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lat_min", type=float)
    parser.add_argument("lat_max", type=float)
    parser.add_argument("lon_min", type=float)
    parser.add_argument("lon_max", type=float)
    parser.add_argument("--source", choices=["openaip", "overpass"], default="overpass")
    parser.add_argument("--api-key", default=None, metavar="KEY")
    parser.add_argument("--output", default="geofences.geojson", metavar="PATH")
    parser.add_argument(
        "--allow-empty",
        action="store_true",
        help="Write the output file even when zero geofence features are found",
    )
    args = parser.parse_args()

    if requests is None:
        sys.exit(f"Error: {_MISSING_REQUESTS}")

    if args.lat_min >= args.lat_max:
        sys.exit("Error: lat_min must be less than lat_max")
    if args.lon_min >= args.lon_max:
        sys.exit("Error: lon_min must be less than lon_max")
    if args.source == "openaip" and (args.api_key is None or args.api_key == ""):
        sys.exit("Error: --api-key is required when --source=openaip")

    if args.source == "openaip":
        print(
            f"Querying OpenAIP for airspace geofences in "
            f"lat [{args.lat_min}, {args.lat_max}] "
            f"lon [{args.lon_min}, {args.lon_max}] …"
        )
        features = _openaip_features(
            args.lat_min, args.lat_max, args.lon_min, args.lon_max, args.api_key
        )
    else:
        print(
            f"Querying Overpass for airspace geofences in "
            f"lat [{args.lat_min}, {args.lat_max}] "
            f"lon [{args.lon_min}, {args.lon_max}] …"
        )
        try:
            elements = _overpass_elements(
                args.lat_min, args.lat_max, args.lon_min, args.lon_max
            )
        except _overpass.OverpassError as exc:
            sys.exit(f"Error: {exc}")
        print(
            "Warning: Overpass path returns way-based airspace only; "
            "relation-based zones (most CTR/TMA) are skipped. "
            "Use --source openaip for complete coverage.",
            file=sys.stderr,
        )
        features = [
            feature
            for element in elements
            if (feature := _way_to_feature(element)) is not None
        ]

    if not features and not args.allow_empty:
        sys.exit(_empty_features_error(args.source))

    geojson = {"type": "FeatureCollection", "features": features}

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(geojson, indent=2), encoding="utf-8")
    print(f"Wrote {out} ({len(features)} features)")
    print_attribution(OPENSTREETMAP)


if __name__ == "__main__":
    main()
