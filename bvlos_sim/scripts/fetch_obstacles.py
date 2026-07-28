"""Fetch static obstacle candidates from Overpass and write obstacle GeoJSON.

Output schema: obstacle-geojson.v1. The estimator expects properties.height_m
to be the obstacle top altitude in metres AMSL. OSM height tags are usually AGL,
so this helper needs a ground elevation to add them to.

Most OSM obstacles carry no `ele` tag, so that ground elevation has to come from
somewhere else. `--base-altitude-amsl-m` supplies one number for the whole
bounding box, which is only safe over flat ground: over the demo's own fetch
area the SRTM relief is 1632 m (393 m to 2025 m), so a 30 m mast on a 1500 m
ridge stamped with the 440 m valley base is written more than a kilometre below
its real top and a clearance check declares a route clear of it. Pass
`--terrain-file` (the terrain.yaml `fetch_terrain.py` and `fetch_all.py`
already write for the same area) to take each obstacle's ground elevation from
the terrain grid instead; the script warns about every obstacle it still had to
fall back on.
"""

import argparse
import json
import math
import re
import sys
from pathlib import Path

import yaml

try:
    import requests
except ImportError:
    requests = None  # type: ignore[assignment]

try:
    from . import _overpass
except ImportError:
    import _overpass  # type: ignore[no-redef]  # executed as a script

try:  # package import
    from ._attribution import (
        OPENSTREETMAP,
        OPENSTREETMAP_LICENCE,
        print_attribution,
    )
    from ._provenance import asset_metadata
except ImportError:  # executed as a script
    from _attribution import (  # type: ignore[no-redef]
        OPENSTREETMAP,
        OPENSTREETMAP_LICENCE,
        print_attribution,
    )
    from _provenance import asset_metadata  # type: ignore[no-redef]

_MISSING_REQUESTS = (
    "'requests' package not installed; run: pip install 'bvlos-sim[scripts]'"
)

_OVERPASS_URL = _overpass.DEFAULT_URL
_HEIGHT_RE = re.compile(r"-?\d+(?:\.\d+)?")

# Relief above which one scalar base altitude stops being a rounding error and
# starts being a wrong answer: 100 m is already more than three times the
# default 30 m obstacle height.
_RELIEF_WARNING_M = 100.0
_EDGE_EPSILON = 1e-9

_OSM_ELE = "osm_ele"
_TERRAIN_GRID = "terrain_grid"
_SCALAR_BASE = "scalar_base_altitude"


class TerrainGridError(ValueError):
    """Raised when --terrain-file cannot be used as an elevation source."""


def _object_dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items()}


def _object_list(value: object) -> list[object]:
    if not isinstance(value, list):
        return []
    return value


def _parse_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if not isinstance(value, str):
        return None
    match = _HEIGHT_RE.search(value)
    if match is None:
        return None
    return float(match.group(0))


class _TerrainGrid:
    """The uniform elevation grid `fetch_terrain.py` writes, read back.

    Parsed here rather than through `bvlos_sim.adapters.assets.terrain_grid`:
    these scripts are documented to run as standalone files with only their
    optional extras installed, and the format is four scalars and a list of
    rows.
    """

    def __init__(self, payload: dict[str, object], *, path: Path) -> None:
        try:
            self.origin_lat = float(payload["origin_lat"])  # type: ignore[arg-type]
            self.origin_lon = float(payload["origin_lon"])  # type: ignore[arg-type]
            self.step_lat = float(payload["step_lat_deg"])  # type: ignore[arg-type]
            self.step_lon = float(payload["step_lon_deg"])  # type: ignore[arg-type]
            self.rows = [
                [float(value) for value in _object_list(row)]
                for row in _object_list(payload.get("elevations_m"))
            ]
        except (KeyError, TypeError, ValueError) as exc:
            raise TerrainGridError(
                f"{path} is not a terrain grid this script can read: {exc}"
            ) from exc
        if not self.rows or not self.rows[0]:
            raise TerrainGridError(f"{path} contains no elevations")
        if self.step_lat <= 0.0 or self.step_lon <= 0.0:
            raise TerrainGridError(f"{path} has a non-positive grid step")
        if any(len(row) != len(self.rows[0]) for row in self.rows):
            raise TerrainGridError(f"{path} has ragged elevation rows")
        values = [value for row in self.rows for value in row]
        if not all(math.isfinite(value) for value in values):
            raise TerrainGridError(f"{path} contains a non-finite elevation")
        self.min_m = min(values)
        self.max_m = max(values)

    @property
    def relief_m(self) -> float:
        return self.max_m - self.min_m

    def elevation_m(self, lat: float, lon: float) -> float | None:
        """Return ground elevation at a point, or None when outside the grid.

        The maximum of the surrounding cells is returned rather than an
        interpolated value: a slightly high ground elevation puts the obstacle
        top slightly high, which is the safe direction for a clearance check.
        """
        n_lat = len(self.rows)
        n_lon = len(self.rows[0])
        row = (lat - self.origin_lat) / self.step_lat
        col = (lon - self.origin_lon) / self.step_lon
        # The tolerance is floating-point noise only: a point exactly on the
        # last grid line divides to 1.0000000000000142 and would otherwise read
        # as outside coverage.
        if not -_EDGE_EPSILON <= row <= n_lat - 1 + _EDGE_EPSILON:
            return None
        if not -_EDGE_EPSILON <= col <= n_lon - 1 + _EDGE_EPSILON:
            return None
        i0 = min(max(int(math.floor(row)), 0), n_lat - 1)
        j0 = min(max(int(math.floor(col)), 0), n_lon - 1)
        neighbours = [
            self.rows[i][j]
            for i in (i0, i0 + 1)
            if 0 <= i < n_lat
            for j in (j0, j0 + 1)
            if 0 <= j < n_lon
        ]
        return max(neighbours) if neighbours else None


class _BaseAltitudes:
    """Resolves the ground elevation each obstacle's AGL height is added to."""

    def __init__(self, *, scalar_m: float, terrain: "_TerrainGrid | None") -> None:
        self._scalar_m = scalar_m
        self._terrain = terrain
        self.counts = {_OSM_ELE: 0, _TERRAIN_GRID: 0, _SCALAR_BASE: 0}

    def resolve(
        self, tags: dict[str, object], coordinates: list[list[float]]
    ) -> tuple[float, str]:
        ele_m = _parse_float(tags.get("ele"))
        if ele_m is not None:
            self.counts[_OSM_ELE] += 1
            return ele_m, _OSM_ELE
        if self._terrain is not None:
            elevations = [
                elevation
                for lon, lat in coordinates
                if (elevation := self._terrain.elevation_m(lat, lon)) is not None
            ]
            if elevations:
                self.counts[_TERRAIN_GRID] += 1
                return max(elevations), _TERRAIN_GRID
        self.counts[_SCALAR_BASE] += 1
        return self._scalar_m, _SCALAR_BASE


def _load_terrain_grid(path: Path) -> _TerrainGrid:
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise TerrainGridError(f"unable to read terrain file {path}: {exc}") from exc
    return _TerrainGrid(_object_dict(payload), path=path)


def _height_amsl(
    tags: dict[str, object], default_height_m: float, base_altitude_amsl_m: float
) -> float:
    height_agl_m = _parse_float(tags.get("height")) or default_height_m
    return base_altitude_amsl_m + height_agl_m


def _query_overpass(
    *,
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
    url: str | None = None,
) -> list[dict[str, object]]:
    if requests is None:
        raise RuntimeError(_MISSING_REQUESTS)
    bbox = f"{lat_min},{lon_min},{lat_max},{lon_max}"
    query = (
        "[out:json][timeout:60];\n"
        "(\n"
        f'  node["man_made"~"^(tower|mast|crane)$"]({bbox});\n'
        f'  way["man_made"~"^(tower|mast|crane)$"]({bbox});\n'
        f'  way["power"="line"]({bbox});\n'
        f'  way["building"]({bbox});\n'
        ");\n"
        "out body geom;\n"
    )
    headers = {"User-Agent": "bvlos-sim/fetch_obstacles"}
    response = _overpass.post_with_retry(
        url or _overpass.default_endpoint(),
        data={"data": query},
        headers=headers,
        timeout=90,
    )
    payload: object = response.json()
    return [
        _object_dict(element)
        for element in _object_list(_object_dict(payload).get("elements"))
        if isinstance(element, dict)
    ]


def _node_feature(
    element: dict[str, object],
    *,
    default_height_m: float,
    default_radius_m: float,
    default_uncertainty_m: float,
    base_altitudes: _BaseAltitudes,
) -> dict[str, object] | None:
    lat = _parse_float(element.get("lat"))
    lon = _parse_float(element.get("lon"))
    if lat is None or lon is None:
        return None
    tags = _object_dict(element.get("tags"))
    return _feature(
        element,
        geometry={"type": "Point", "coordinates": [lon, lat]},
        tags=tags,
        coordinates=[[lon, lat]],
        default_height_m=default_height_m,
        default_radius_m=default_radius_m,
        default_uncertainty_m=default_uncertainty_m,
        base_altitudes=base_altitudes,
    )


def _way_feature(
    element: dict[str, object],
    *,
    default_height_m: float,
    default_radius_m: float,
    default_uncertainty_m: float,
    base_altitudes: _BaseAltitudes,
) -> dict[str, object] | None:
    geometry = _object_list(element.get("geometry"))
    coordinates = [
        _node_coordinate(_object_dict(node))
        for node in geometry
        if isinstance(node, dict)
    ]
    coordinates = [coordinate for coordinate in coordinates if coordinate is not None]
    if len(coordinates) < 2:
        return None
    tags = _object_dict(element.get("tags"))
    geometry_type = (
        {"type": "Polygon", "coordinates": [_closed_ring(coordinates)]}
        if tags.get("building") is not None and len(coordinates) >= 3
        else {"type": "LineString", "coordinates": coordinates}
    )
    return _feature(
        element,
        geometry=geometry_type,
        tags=tags,
        coordinates=coordinates,
        default_height_m=default_height_m,
        default_radius_m=default_radius_m,
        default_uncertainty_m=default_uncertainty_m,
        base_altitudes=base_altitudes,
    )


def _node_coordinate(node: dict[str, object]) -> list[float] | None:
    lat = _parse_float(node.get("lat"))
    lon = _parse_float(node.get("lon"))
    if lat is None or lon is None:
        return None
    return [lon, lat]


def _closed_ring(coordinates: list[list[float]]) -> list[list[float]]:
    if coordinates[0] == coordinates[-1]:
        return coordinates
    return [*coordinates, coordinates[0]]


def _feature(
    element: dict[str, object],
    *,
    geometry: dict[str, object],
    tags: dict[str, object],
    coordinates: list[list[float]],
    default_height_m: float,
    default_radius_m: float,
    default_uncertainty_m: float,
    base_altitudes: _BaseAltitudes,
) -> dict[str, object]:
    element_id = str(element.get("id", "unknown"))
    base_altitude_m, base_source = base_altitudes.resolve(tags, coordinates)
    properties = {
        "height_m": _height_amsl(tags, default_height_m, base_altitude_m),
        "radius_m": default_radius_m,
        "uncertainty_m": default_uncertainty_m,
        "source": "overpass",
        "source_id": element_id,
        # Which ground elevation the AGL height was added to. A reviewer can
        # then tell a measured `ele` from a whole-bbox scalar guess without
        # re-fetching anything.
        "base_altitude_amsl_m": base_altitude_m,
        "base_altitude_source": base_source,
    }
    name = tags.get("name")
    if name is not None:
        properties["name"] = str(name)
    return {
        "type": "Feature",
        "id": f"overpass-{element.get('type', 'element')}-{element_id}",
        "geometry": geometry,
        "properties": properties,
    }


def _features(
    elements: list[dict[str, object]],
    *,
    default_height_m: float,
    default_radius_m: float,
    default_uncertainty_m: float,
    base_altitudes: _BaseAltitudes,
) -> list[dict[str, object]]:
    features: list[dict[str, object]] = []
    for element in elements:
        feature = (
            _node_feature(
                element,
                default_height_m=default_height_m,
                default_radius_m=default_radius_m,
                default_uncertainty_m=default_uncertainty_m,
                base_altitudes=base_altitudes,
            )
            if element.get("type") == "node"
            else _way_feature(
                element,
                default_height_m=default_height_m,
                default_radius_m=default_radius_m,
                default_uncertainty_m=default_uncertainty_m,
                base_altitudes=base_altitudes,
            )
        )
        if feature is not None:
            features.append(feature)
    return features


def _base_altitude_warnings(
    base_altitudes: _BaseAltitudes,
    *,
    scalar_m: float,
    terrain: _TerrainGrid | None,
) -> list[str]:
    """Say out loud how many obstacle tops rest on a guessed ground elevation."""
    messages: list[str] = []
    if terrain is not None:
        messages.append(
            f"Terrain grid relief {terrain.relief_m:.0f} m "
            f"({terrain.min_m:.0f}-{terrain.max_m:.0f} m AMSL); "
            f"{base_altitudes.counts[_TERRAIN_GRID]} obstacle(s) based on it."
        )
    scalar_count = base_altitudes.counts[_SCALAR_BASE]
    if scalar_count == 0:
        return messages
    detail = (
        "fall outside the terrain grid"
        if terrain is not None
        else "no --terrain-file was given"
    )
    warning = (
        f"Warning: {scalar_count} obstacle(s) have no OSM 'ele' tag and "
        f"{detail}, so their tops were computed from the single "
        f"--base-altitude-amsl-m value {scalar_m} m."
    )
    if terrain is not None:
        if terrain.relief_m > _RELIEF_WARNING_M:
            warning += (
                f" The terrain grid spans {terrain.relief_m:.0f} m of relief, "
                "so that one number can be wrong by up to that much."
            )
    else:
        warning += (
            " Every obstacle in the bounding box is therefore assumed to stand "
            "on ground at that altitude. Over hilly terrain that understates "
            "ridge-top obstacles by the local relief, and a clearance check "
            "then declares a route clear of them. Pass --terrain-file to use "
            "real ground elevations."
        )
    messages.append(warning)
    return messages


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lat_min", type=float)
    parser.add_argument("lat_max", type=float)
    parser.add_argument("lon_min", type=float)
    parser.add_argument("lon_max", type=float)
    parser.add_argument("--output", default="obstacles.geojson", metavar="PATH")
    parser.add_argument("--default-height-m", type=float, default=30.0)
    parser.add_argument("--default-radius-m", type=float, default=10.0)
    parser.add_argument("--default-uncertainty-m", type=float, default=10.0)
    parser.add_argument(
        "--base-altitude-amsl-m",
        type=float,
        required=True,
        help=(
            "Fallback terrain base altitude in metres AMSL, used for obstacles "
            "with no 'ele' tag and no terrain-grid coverage; output heights are "
            "base + relative height in metres AMSL. It is one number for the "
            "whole bounding box, so it is only safe over flat ground"
        ),
    )
    parser.add_argument(
        "--terrain-file",
        default=None,
        metavar="PATH",
        help=(
            "terrain.yaml covering the same area (written by fetch_terrain.py "
            "or fetch_all.py). Each obstacle's ground elevation is then read "
            "from the grid instead of --base-altitude-amsl-m, which is what "
            "makes the output usable over anything but flat ground"
        ),
    )
    parser.add_argument(
        "--overpass-url",
        default=None,
        metavar="URL",
        help=(
            "Overpass endpoint to query; use a self-hosted or commercial "
            "instance instead of the public one. Defaults to "
            f"${_overpass.ENDPOINT_ENV_VAR}, then {_overpass.DEFAULT_URL}"
        ),
    )
    args = parser.parse_args()

    if requests is None:
        sys.exit(f"Error: {_MISSING_REQUESTS}")

    if args.lat_min >= args.lat_max:
        sys.exit("Error: lat_min must be less than lat_max")
    if args.lon_min >= args.lon_max:
        sys.exit("Error: lon_min must be less than lon_max")

    terrain: _TerrainGrid | None = None
    if args.terrain_file is not None:
        try:
            terrain = _load_terrain_grid(Path(args.terrain_file))
        except TerrainGridError as exc:
            sys.exit(f"Error: {exc}")

    endpoint = args.overpass_url or _overpass.default_endpoint()
    print(
        f"Querying Overpass for obstacles in lat [{args.lat_min}, {args.lat_max}] "
        f"lon [{args.lon_min}, {args.lon_max}] ..."
    )
    try:
        elements = _query_overpass(
            lat_min=args.lat_min,
            lat_max=args.lat_max,
            lon_min=args.lon_min,
            lon_max=args.lon_max,
            url=endpoint,
        )
    except _overpass.OverpassError as exc:
        sys.exit(f"Error: {exc}")

    base_altitudes = _BaseAltitudes(scalar_m=args.base_altitude_amsl_m, terrain=terrain)
    features = _features(
        elements,
        default_height_m=args.default_height_m,
        default_radius_m=args.default_radius_m,
        default_uncertainty_m=args.default_uncertainty_m,
        base_altitudes=base_altitudes,
    )
    payload = {
        "type": "FeatureCollection",
        "metadata": asset_metadata(
            source="OpenStreetMap via Overpass",
            source_url=endpoint,
            licence=OPENSTREETMAP_LICENCE,
            extra={
                "bbox": {
                    "lat_min": args.lat_min,
                    "lat_max": args.lat_max,
                    "lon_min": args.lon_min,
                    "lon_max": args.lon_max,
                },
                "vertical_reference": "AMSL",
                "fallback_base_altitude_amsl_m": args.base_altitude_amsl_m,
                "terrain_file": str(args.terrain_file) if args.terrain_file else None,
                "terrain_relief_m": (
                    round(terrain.relief_m, 1) if terrain is not None else None
                ),
                "base_altitude_sources": dict(base_altitudes.counts),
            },
        ),
        "features": features,
    }
    output = Path(args.output)
    output.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(f"Wrote {len(features)} obstacle features to {output}")
    for message in _base_altitude_warnings(
        base_altitudes, scalar_m=args.base_altitude_amsl_m, terrain=terrain
    ):
        print(message, file=sys.stderr)
    print_attribution(OPENSTREETMAP)


if __name__ == "__main__":
    main()
