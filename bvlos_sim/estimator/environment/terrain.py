"""Terrain elevation provider abstractions."""

import math
from typing import Protocol

from pyproj import Geod

_METRES_PER_DEGREE_LAT = 111_320.0
# Deliberately low WGS84 metres-per-degree factors used only for conservative
# coverage bounds. The latitude scale never falls to 110 km/degree, and 111 km
# times the cosine at the most poleward point is below the ellipsoidal
# longitude scale. Dividing by these values therefore grows, never shrinks, a
# geodesic circle's latitude/longitude box.
_CONSERVATIVE_METRES_PER_DEGREE_LAT = 110_000.0
_CONSERVATIVE_METRES_PER_DEGREE_LON_EQUATOR = 111_000.0
_CORRIDOR_INTERIOR_POINT_COUNT = 7


def _finite_numeric_input(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{label} must be a finite number, not a boolean")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite")
    return number


def _validated_corridor_half_width_m(value: object) -> float:
    half_width_m = _finite_numeric_input(value, label="corridor_half_width_m")
    if half_width_m < 0.0:
        # A negative width would shrink the sampled region below the segment
        # itself, turning a conservative query into an optimistic one.
        raise ValueError("corridor_half_width_m must not be negative")
    return half_width_m


class TerrainProvider(Protocol):
    provider_id: str

    def elevation_at(self, lat: float, lon: float) -> float | None:
        """Return ground elevation AMSL in metres, or None if outside coverage."""

    def conservative_max_elevation_along_segment(
        self,
        start_lat: float,
        start_lon: float,
        end_lat: float,
        end_lon: float,
        *,
        geod: Geod,
        corridor_half_width_m: float = 0.0,
    ) -> float | None:
        """Return a conservative maximum or None when it cannot be proven.

        ``corridor_half_width_m`` widens the region the extreme is taken over to
        everything within that lateral distance of the segment. A footprint is a
        corridor, not a line, so a caller assessing a volume has to be able to
        ask for one; the default of zero is the bare segment and must reproduce
        the segment-only answer exactly.

        A provider that cannot cover the widened corridor must return ``None``
        rather than silently answering for the centreline.
        """

    def conservative_min_elevation_along_segment(
        self,
        start_lat: float,
        start_lon: float,
        end_lat: float,
        end_lon: float,
        *,
        geod: Geod,
        corridor_half_width_m: float = 0.0,
    ) -> float | None:
        """Return a conservative minimum or None when it cannot be proven.

        See ``conservative_max_elevation_along_segment`` for the meaning of
        ``corridor_half_width_m``.
        """


class ConstantElevationProvider:
    """Provider returning a fixed ground elevation AMSL for all positions.

    The surface is constant, so widening the query corridor cannot change the
    answer; ``corridor_half_width_m`` is validated and then ignored.
    """

    provider_id = "constant"

    def __init__(self, elevation_m: float) -> None:
        value = _finite_numeric_input(elevation_m, label="elevation_m")
        self._elevation_m = value

    def elevation_at(self, lat: float, lon: float) -> float | None:
        return self._elevation_m

    def conservative_max_elevation_along_segment(
        self,
        start_lat: float,
        start_lon: float,
        end_lat: float,
        end_lon: float,
        *,
        geod: Geod,
        corridor_half_width_m: float = 0.0,
    ) -> float | None:
        _validated_corridor_half_width_m(corridor_half_width_m)
        return self._elevation_m

    def conservative_min_elevation_along_segment(
        self,
        start_lat: float,
        start_lon: float,
        end_lat: float,
        end_lon: float,
        *,
        geod: Geod,
        corridor_half_width_m: float = 0.0,
    ) -> float | None:
        _validated_corridor_half_width_m(corridor_half_width_m)
        return self._elevation_m


class GridTerrainProvider:
    """Provider backed by a uniform elevation grid with bilinear interpolation.

    The grid is indexed as elevations_m[row][col] where row increases with
    increasing latitude and col increases with increasing longitude.
    Returns None for positions outside grid bounds.
    """

    provider_id = "uniform_grid"

    def __init__(
        self,
        *,
        origin_lat: float,
        origin_lon: float,
        step_lat_deg: float,
        step_lon_deg: float,
        elevations_m: list[list[float]],
    ) -> None:
        self._origin_lat = _finite_numeric_input(origin_lat, label="origin_lat")
        self._origin_lon = _finite_numeric_input(origin_lon, label="origin_lon")
        self._step_lat = _finite_numeric_input(step_lat_deg, label="step_lat_deg")
        self._step_lon = _finite_numeric_input(step_lon_deg, label="step_lon_deg")
        self._elevations: tuple[tuple[float, ...], ...] = tuple(
            tuple(_finite_numeric_input(value, label="elevations_m") for value in row)
            for row in elevations_m
        )
        self._rows = len(self._elevations)
        self._cols = len(self._elevations[0]) if self._elevations else 0
        self._validate()

    def _validate(self) -> None:
        scalars = (
            self._origin_lat,
            self._origin_lon,
            self._step_lat,
            self._step_lon,
        )
        if not all(math.isfinite(value) for value in scalars):
            raise ValueError("terrain grid origin and steps must be finite")
        if not -90.0 <= self._origin_lat <= 90.0:
            raise ValueError("terrain grid origin_lat must be between -90 and 90")
        if not -180.0 <= self._origin_lon <= 180.0:
            raise ValueError("terrain grid origin_lon must be between -180 and 180")
        if self._step_lat <= 0.0 or self._step_lon <= 0.0:
            raise ValueError("terrain grid steps must be positive")
        if self._rows < 2 or self._cols < 2:
            raise ValueError("terrain grid must contain at least two rows and columns")
        if any(len(row) != self._cols for row in self._elevations):
            raise ValueError("terrain grid rows must have equal length")
        if any(not math.isfinite(value) for row in self._elevations for value in row):
            raise ValueError("terrain grid elevations must be finite")
        if self._origin_lat + self._step_lat * (self._rows - 1) > 90.0:
            raise ValueError("terrain grid extends beyond latitude 90")
        if self._origin_lon + self._step_lon * (self._cols - 1) > 180.0:
            raise ValueError("terrain grid extends beyond longitude 180")

    def elevation_at(self, lat: float, lon: float) -> float | None:
        if not math.isfinite(lat) or not math.isfinite(lon):
            return None
        r = (lat - self._origin_lat) / self._step_lat
        c = (lon - self._origin_lon) / self._step_lon
        tolerance = 1e-9
        if (
            r < -tolerance
            or c < -tolerance
            or r > self._rows - 1 + tolerance
            or c > self._cols - 1 + tolerance
        ):
            return None
        r = min(max(r, 0.0), self._rows - 1)
        c = min(max(c, 0.0), self._cols - 1)
        # Select the final interpolation cell for points on the north/east
        # boundary.  ``floor`` is essential here: ``int(-0.5)`` truncates to
        # zero and used to extrapolate southwest out-of-coverage positions.
        r0 = min(math.floor(r), self._rows - 2)
        c0 = min(math.floor(c), self._cols - 2)
        t, u = r - r0, c - c0
        e = self._elevations
        return (
            (1 - t) * (1 - u) * e[r0][c0]
            + (1 - t) * u * e[r0][c0 + 1]
            + t * (1 - u) * e[r0 + 1][c0]
            + t * u * e[r0 + 1][c0 + 1]
        )

    def recommended_sample_spacing_m(self, lat: float) -> float:
        """Return a conservative half-cell spacing for route coverage checks."""

        metres_per_degree_lon = _METRES_PER_DEGREE_LAT * max(
            abs(math.cos(math.radians(lat))), 1e-6
        )
        return 0.5 * min(
            self._step_lat * _METRES_PER_DEGREE_LAT,
            self._step_lon * metres_per_degree_lon,
        )

    def _corridor_bounds(
        self,
        start_lat: float,
        start_lon: float,
        end_lat: float,
        end_lon: float,
        *,
        geod: Geod,
        corridor_half_width_m: float,
    ) -> tuple[float, float, float, float] | None:
        """Return the lat/lon box enclosing the segment's corridor, or None.

        The box is the segment's own bounding box grown by the corridor half
        width. Growing a box rather than sweeping a true capsule over-covers the
        corridor ends; that is the safe direction, because an extreme taken over
        a larger region is still conservative for the smaller one.
        """

        coordinates = (start_lat, start_lon, end_lat, end_lon)
        if not all(math.isfinite(value) for value in coordinates):
            return None
        interior = geod.npts(
            start_lon,
            start_lat,
            end_lon,
            end_lat,
            _CORRIDOR_INTERIOR_POINT_COUNT,
        )
        route_points = [
            (start_lon, start_lat),
            *interior,
            (end_lon, end_lat),
        ]
        route_lons = [point_lon for point_lon, _ in route_points]
        route_lats = [point_lat for _, point_lat in route_points]
        if max(route_lons) - min(route_lons) > 180.0:
            return None
        lat_min, lat_max = min(route_lats), max(route_lats)
        lon_min, lon_max = min(route_lons), max(route_lons)
        if corridor_half_width_m == 0.0:
            return lat_min, lat_max, lon_min, lon_max

        # Each point of the geodesic lies within half one sample interval of a
        # route point. A circle grown by that interval plus the requested
        # lateral width therefore contains every point in the true corridor by
        # the triangle inequality. Bounding those circles is slightly wider
        # than the geodesic capsule, which is the safe direction for both an
        # extrema query and a coverage proof.
        _, _, segment_length_m = geod.inv(
            start_lon, start_lat, end_lon, end_lat
        )
        half_sample_interval_m = abs(float(segment_length_m)) / (
            2.0 * (len(route_points) - 1)
        )
        bounding_radius_m = corridor_half_width_m + half_sample_interval_m
        point_bounds = [
            _conservative_circle_bounds(
                point_lat,
                point_lon,
                bounding_radius_m,
            )
            for point_lon, point_lat in route_points
        ]
        if any(bounds is None for bounds in point_bounds):
            return None
        finite_bounds = [bounds for bounds in point_bounds if bounds is not None]
        return (
            min(bounds[0] for bounds in finite_bounds),
            max(bounds[1] for bounds in finite_bounds),
            min(bounds[2] for bounds in finite_bounds),
            max(bounds[3] for bounds in finite_bounds),
        )

    def conservative_max_elevation_along_segment(
        self,
        start_lat: float,
        start_lon: float,
        end_lat: float,
        end_lon: float,
        *,
        geod: Geod,
        corridor_half_width_m: float = 0.0,
    ) -> float | None:
        """Return a conservative bilinear maximum over a geodesic corridor."""

        return self._corridor_elevation_extreme(
            start_lat,
            start_lon,
            end_lat,
            end_lon,
            geod=geod,
            corridor_half_width_m=corridor_half_width_m,
            find_maximum=True,
        )

    def conservative_min_elevation_along_segment(
        self,
        start_lat: float,
        start_lon: float,
        end_lat: float,
        end_lon: float,
        *,
        geod: Geod,
        corridor_half_width_m: float = 0.0,
    ) -> float | None:
        """Return a conservative bilinear minimum over a geodesic corridor."""

        return self._corridor_elevation_extreme(
            start_lat,
            start_lon,
            end_lat,
            end_lon,
            geod=geod,
            corridor_half_width_m=corridor_half_width_m,
            find_maximum=False,
        )

    def _corridor_elevation_extreme(
        self,
        start_lat: float,
        start_lon: float,
        end_lat: float,
        end_lon: float,
        *,
        geod: Geod,
        corridor_half_width_m: float,
        find_maximum: bool,
    ) -> float | None:
        half_width_m = _validated_corridor_half_width_m(corridor_half_width_m)
        bounds = self._corridor_bounds(
            start_lat,
            start_lon,
            end_lat,
            end_lon,
            geod=geod,
            corridor_half_width_m=half_width_m,
        )
        if bounds is None:
            return None
        lat_min, lat_max, lon_min, lon_max = bounds
        return self._elevation_extreme_in_bounds(
            lat_min=lat_min,
            lat_max=lat_max,
            lon_min=lon_min,
            lon_max=lon_max,
            find_maximum=find_maximum,
        )

    def _elevation_extreme_in_bounds(
        self,
        *,
        lat_min: float,
        lat_max: float,
        lon_min: float,
        lon_max: float,
        find_maximum: bool,
    ) -> float | None:
        latitudes = _axis_partition_points(
            self._origin_lat,
            self._step_lat,
            self._rows,
            lat_min,
            lat_max,
        )
        longitudes = _axis_partition_points(
            self._origin_lon,
            self._step_lon,
            self._cols,
            lon_min,
            lon_max,
        )
        if latitudes is None or longitudes is None:
            return None
        elevations = [
            self.elevation_at(candidate_lat, candidate_lon)
            for candidate_lat in latitudes
            for candidate_lon in longitudes
        ]
        if any(value is None for value in elevations):
            return None
        finite_elevations = [float(value) for value in elevations if value is not None]
        return max(finite_elevations) if find_maximum else min(finite_elevations)


def _axis_partition_points(
    origin: float,
    step: float,
    count: int,
    lower: float,
    upper: float,
) -> list[float] | None:
    axis_upper = origin + step * (count - 1)
    tolerance = 1e-9
    if lower < origin - tolerance or upper > axis_upper + tolerance:
        return None
    lower = max(lower, origin)
    upper = min(upper, axis_upper)
    first_internal = max(0, math.ceil((lower - origin) / step))
    last_internal = min(count - 1, math.floor((upper - origin) / step))
    return [
        lower,
        *(origin + index * step for index in range(first_internal, last_internal + 1)),
        upper,
    ]


def _conservative_circle_bounds(
    lat: float,
    lon: float,
    radius_m: float,
) -> tuple[float, float, float, float] | None:
    """Return a fail-closed lat/lon box containing a WGS84 geodesic circle."""

    lat_delta = radius_m / _CONSERVATIVE_METRES_PER_DEGREE_LAT
    lat_min = lat - lat_delta
    lat_max = lat + lat_delta
    if lat_min <= -90.0 or lat_max >= 90.0:
        return None
    most_poleward_lat = max(abs(lat_min), abs(lat_max))
    metres_per_degree_lon = (
        _CONSERVATIVE_METRES_PER_DEGREE_LON_EQUATOR
        * math.cos(math.radians(most_poleward_lat))
    )
    if metres_per_degree_lon <= 0.0:
        return None
    lon_delta = radius_m / metres_per_degree_lon
    lon_min = lon - lon_delta
    lon_max = lon + lon_delta
    # Uniform grids do not wrap across the antimeridian. Refusing the proof is
    # safer than treating a wrapped interval as an ordinary numeric range.
    if lon_min < -180.0 or lon_max > 180.0:
        return None
    return lat_min, lat_max, lon_min, lon_max


def terrain_provider_id(provider: TerrainProvider) -> str:
    pid = getattr(provider, "provider_id", None)
    if isinstance(pid, str) and pid:
        return pid
    return "custom"
