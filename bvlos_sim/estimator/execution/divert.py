"""Deterministic divert route estimation for lost-link policy outcomes."""

import math
from collections.abc import Sequence

from pyproj import CRS, Geod, Transformer
from shapely.geometry import Point
from shapely.geometry.base import BaseGeometry
from shapely.ops import nearest_points, unary_union
from shapely.ops import transform as transform_geometry

from bvlos_sim.estimator.core.constants import (
    DEFAULT_MAX_CRAB_ANGLE_DEG,
    DEFAULT_MIN_GROUNDSPEED_MPS,
    SECONDS_PER_HOUR,
)
from bvlos_sim.estimator.core.enums import WarningCode
from bvlos_sim.estimator.core.landing_zone import LandingZone
from bvlos_sim.estimator.core.results import EnergyEstimate
from bvlos_sim.estimator.core.scenario import DivertRouteEstimate
from bvlos_sim.estimator.execution.context_builder import derive_capabilities
from bvlos_sim.estimator.execution.energy import (
    adjusted_cruise_power_for_vehicle,
    descent_power_fallback_w,
    mission_isa_temperature_offset_c,
    reserve_percent_of_deliverable,
    sustained_bank_power_multiplier,
)
from bvlos_sim.estimator.execution.spatial import polygon_set_to_geometry_list
from bvlos_sim.estimator.math.dubins import (
    DubinsPathLengths,
    dubins_path_lengths_to_point,
)
from bvlos_sim.estimator.math.wind_triangle import WindTriangleSolution, solve_wind_triangle
from bvlos_sim.schemas.mission import MissionPlan
from bvlos_sim.schemas.vehicle import VehicleProfile

_GEOD = Geod(ellps="WGS84")
_MIN_BOUNDARY_SAMPLES = 8
_MAX_BOUNDARY_SAMPLES = 64
_BOUNDARY_SAMPLES_PER_DEGREE = 2
# Heading resolution used to bound the turn a Dubins divert flies.
_SWEPT_HEADING_STEP_DEG = 5.0


def _still_air_solution(tas_mps: float) -> WindTriangleSolution:
    return WindTriangleSolution(
        required_heading_deg=0.0,
        crab_angle_deg=0.0,
        groundspeed_mps=tas_mps,
        wind_along_track_mps=0.0,
        wind_cross_track_mps=0.0,
    )


def compute_divert_estimate(
    *,
    action_lat: float,
    action_lon: float,
    action_at_timeline_index: int,
    target_zone_id: str,
    landing_zones: Sequence[LandingZone],
    energy: EnergyEstimate | None,
    mission: MissionPlan,
    vehicle: VehicleProfile,
    entry_heading_deg: float | None = None,
    wind_east_mps: float = 0.0,
    wind_north_mps: float = 0.0,
    wind_corrected: bool = False,
    action_altitude_amsl_m: float = 0.0,
) -> DivertRouteEstimate:
    """Compute a deterministic divert route estimate.

    When entry_heading_deg and vehicle.performance.turn_radius_m are available,
    uses Dubins path distance (bank-angle-constrained arc + straight). Otherwise
    falls back to straight-line geodesic distance.

    When wind_corrected=True the transit time and energy use a wind-triangle
    ground speed. When wind_corrected=False (the default), TAS is used and a
    DIVERT_ENERGY_TAS_ONLY advisory warning is emitted.
    """
    if energy is None:
        return _no_estimate(
            target_zone_id,
            reason="Energy estimate is not available; cannot compute divert route.",
        )

    target_zone = next((z for z in landing_zones if z.id == target_zone_id), None)
    if target_zone is None:
        return _no_estimate(
            target_zone_id,
            energy=energy,
            action_at_timeline_index=action_at_timeline_index,
            reason=f"Divert target zone '{target_zone_id}' not found in configured landing zones.",
        )

    geometry = _compile_zone_geometry(target_zone)
    if geometry is None:
        return _no_estimate(
            target_zone_id,
            energy=energy,
            action_at_timeline_index=action_at_timeline_index,
            reason=f"Divert target zone '{target_zone_id}' has invalid or empty geometry.",
        )

    # Resolved once: the straight-line distance and the wind-triangle track
    # both measure to the same point, and locating it costs a projection.
    nearest_point = _nearest_point_on_geometry(action_lat, action_lon, geometry)
    turn_radius_m = vehicle.performance.turn_radius_m
    if entry_heading_deg is not None and turn_radius_m is not None:
        lengths = _dubins_path_lengths_to_geometry(
            action_lat, action_lon, entry_heading_deg, turn_radius_m, geometry
        )
    else:
        lengths = DubinsPathLengths(
            arc_length_m=0.0,
            straight_length_m=_geodesic_distance_to_point_m(
                action_lat, action_lon, nearest_point
            ),
        )
    distance_m = lengths.total_length_m

    tas_mps = _resolve_tas(mission, vehicle)
    if tas_mps is None or tas_mps <= 0:
        return _no_estimate(
            target_zone_id,
            energy=energy,
            action_at_timeline_index=action_at_timeline_index,
            reason="No valid cruise TAS available for divert estimate.",
        )

    solution = _resolve_groundspeed(
        action_lat,
        action_lon,
        nearest_point,
        tas_mps,
        wind_east_mps=wind_east_mps,
        wind_north_mps=wind_north_mps,
        wind_corrected=wind_corrected,
        entry_heading_deg=entry_heading_deg,
    )
    if solution is None or solution.groundspeed_mps <= 0:
        return _no_estimate(
            target_zone_id,
            energy=energy,
            action_at_timeline_index=action_at_timeline_index,
            reason="Headwind exceeds cruise TAS; divert groundspeed is zero or negative.",
        )

    # A divert the aircraft cannot aerodynamically fly is not a divert. These
    # are the same two gates the RTH and landing-zone paths already apply.
    max_crab_deg = (
        vehicle.performance.max_crab_angle_deg
        if vehicle.performance.max_crab_angle_deg is not None
        else DEFAULT_MAX_CRAB_ANGLE_DEG
    )
    if abs(solution.crab_angle_deg) > max_crab_deg:
        return _no_estimate(
            target_zone_id,
            energy=energy,
            action_at_timeline_index=action_at_timeline_index,
            reason=(
                f"Divert requires a {abs(solution.crab_angle_deg):.1f} deg crab "
                f"angle, above the {max_crab_deg:.1f} deg vehicle limit."
            ),
        )
    min_groundspeed_mps = (
        mission.estimation.min_groundspeed_mps
        if mission.estimation is not None
        and mission.estimation.min_groundspeed_mps is not None
        else DEFAULT_MIN_GROUNDSPEED_MPS
    )
    if solution.groundspeed_mps < min_groundspeed_mps:
        return _no_estimate(
            target_zone_id,
            energy=energy,
            action_at_timeline_index=action_at_timeline_index,
            reason=(
                f"Divert groundspeed {solution.groundspeed_mps:.2f} m/s is below "
                f"the {min_groundspeed_mps:.2f} m/s minimum."
            ),
        )

    gs_mps = solution.groundspeed_mps
    time_s = distance_m / gs_mps
    divert_power_w = adjusted_cruise_power_for_vehicle(
        vehicle,
        altitude_amsl_m=action_altitude_amsl_m,
        isa_temperature_offset_c=mission_isa_temperature_offset_c(mission),
    )
    # Only the Dubins entry arc is flown at a sustained bank; the straight run
    # to the zone keeps flat cruise power. Reported time_s stays the time the
    # divert actually takes -- the bank costs power, not seconds.
    divert_energy_wh = (
        divert_power_w
        * _bank_weighted_time_s(
            time_s=time_s,
            arc_time_s=lengths.arc_length_m / gs_mps,
            tas_mps=tas_mps,
            turn_radius_m=turn_radius_m,
        )
        / SECONDS_PER_HOUR
    )
    descent_energy_wh = _terminal_descent_energy_wh(
        vehicle,
        action_altitude_amsl_m=action_altitude_amsl_m,
        surface_altitude_amsl_m=target_zone.altitude_amsl_m,
    )
    if descent_energy_wh is None:
        return _no_estimate(
            target_zone_id,
            energy=energy,
            action_at_timeline_index=action_at_timeline_index,
            reason=(
                "Descent rate and power are required to budget the terminal "
                "descent to the divert zone."
            ),
        )
    divert_energy_wh += descent_energy_wh
    energy_remaining_wh = _energy_remaining_at_index(energy, action_at_timeline_index)
    reserve_after_wh = energy_remaining_wh - divert_energy_wh
    reserve_after_percent = reserve_percent_of_deliverable(
        reserve_after_wh,
        deliverable_capacity_wh=energy.deliverable_capacity_wh,
    )
    is_feasible = reserve_after_wh >= energy.reserve_threshold_wh
    warnings = [] if wind_corrected else [WarningCode.DIVERT_ENERGY_TAS_ONLY]

    return DivertRouteEstimate(
        target_zone_id=target_zone_id,
        distance_m=distance_m,
        time_s=time_s,
        energy_wh=divert_energy_wh,
        energy_remaining_at_action_wh=energy_remaining_wh,
        reserve_after_divert_wh=reserve_after_wh,
        reserve_after_divert_percent=reserve_after_percent,
        reserve_threshold_wh=energy.reserve_threshold_wh,
        is_feasible=is_feasible,
        infeasible_reason=None
        if is_feasible
        else "Insufficient reserve after completing the divert leg.",
        warnings=warnings,
    )


def _compile_zone_geometry(zone: LandingZone) -> BaseGeometry | None:
    geometries: list[BaseGeometry] = [Point(p.lon, p.lat) for p in zone.geometry.points]
    geometries.extend(polygon_set_to_geometry_list(zone.geometry.polygons))
    geometry = unary_union(geometries)
    if geometry.is_empty or not geometry.is_valid:
        return None
    return geometry


def _nearest_point_on_geometry(
    lat: float,
    lon: float,
    geometry: BaseGeometry,
) -> Point | None:
    """Point of the zone geometry closest to (lat, lon), minimised in metres.

    Returns None when the position is already inside the zone.

    shapely.ops.nearest_points minimises in raw lon/lat degrees, where one
    degree of longitude spans about half the ground distance of one degree of
    latitude at 60 deg N. It therefore returns a boundary point that is not the
    closest one on the ground, and the geodesic measurement that follows
    faithfully reports the distance and bearing to that wrong point. Measured
    from (60.0, 10.0) against a triangle near (60.1, 10.2): 18623.84 m against
    a 14910.39 m true geodesic minimum, +24.9 %, and the two bearings differ by
    36.7 deg. Both propagate straight into divert time, energy and
    reserve_after_divert_wh.

    Projecting into the local azimuthal-equidistant frame obstacle.py already
    uses for the same reason makes the minimisation metric, to within 0.1 % of
    the true minimum. It is preferred here over the boundary sampling
    _candidate_target_points performs for the Dubins path: that needs a
    candidate *set*, because the closest point by distance is not the closest
    by Dubins length, whereas this needs a single point and the eight samples a
    compact zone is allotted would still leave +2.4 % on the case above.
    """

    if geometry.covers(Point(lon, lat)):
        return None
    to_metres, to_degrees = _local_metric_transformers(lat, lon)
    metric_geometry = transform_geometry(to_metres.transform, geometry)
    _, metric_nearest = nearest_points(Point(0.0, 0.0), metric_geometry)
    nearest_lon, nearest_lat = to_degrees.transform(
        metric_nearest.x,
        metric_nearest.y,
    )
    return Point(nearest_lon, nearest_lat)


def _local_metric_transformers(
    centre_lat: float,
    centre_lon: float,
) -> tuple[Transformer, Transformer]:
    """Forward and inverse transformers for a metric frame at the aircraft."""

    local_crs = CRS.from_proj4(
        "+proj=aeqd "
        f"+lat_0={centre_lat:.12f} +lon_0={centre_lon:.12f} "
        "+datum=WGS84 +units=m +no_defs"
    )
    return (
        Transformer.from_crs("EPSG:4326", local_crs, always_xy=True),
        Transformer.from_crs(local_crs, "EPSG:4326", always_xy=True),
    )


def _geodesic_distance_to_point_m(
    lat: float,
    lon: float,
    target: Point | None,
) -> float:
    if target is None:
        return 0.0
    _, _, distance_m = _GEOD.inv(lon, lat, target.x, target.y)
    return float(distance_m)


def _bank_weighted_time_s(
    *,
    time_s: float,
    arc_time_s: float,
    tas_mps: float,
    turn_radius_m: float | None,
) -> float:
    """Elapsed time re-weighted so the entry arc pays its load-factor surcharge.

    Returns the time to bill at flat cruise power. The arc portion is scaled by
    the same factor a mission ``TURN_ARC`` leg pays, and the straight portion is
    left alone, so the straight run is never over-charged.
    """

    multiplier = sustained_bank_power_multiplier(
        tas_mps=tas_mps,
        turn_radius_m=turn_radius_m,
    )
    if multiplier is None or arc_time_s <= 0.0:
        return time_s
    arc_time_s = min(arc_time_s, time_s)
    return time_s - arc_time_s + arc_time_s * multiplier


def _dubins_path_lengths_to_geometry(
    lat: float,
    lon: float,
    heading_deg: float,
    turn_radius_m: float,
    geometry: BaseGeometry,
) -> DubinsPathLengths:
    """Split the Dubins path from a pose to the nearest zone point.

    Uses geodesic-aware sampling in a local East-North frame centred on the
    vehicle position. The arc and straight runs are kept apart because the
    divert energy budget charges them at different powers.
    """
    state_point = Point(lon, lat)
    if geometry.covers(state_point):
        return DubinsPathLengths(arc_length_m=0.0, straight_length_m=0.0)

    candidates = list(_candidate_target_points(state_point, geometry))
    heading_rad = math.radians(heading_deg)
    return min(
        (
            _dubins_path_lengths_to_target(
                lat,
                lon,
                heading_rad,
                turn_radius_m,
                candidate,
            )
            for candidate in candidates
        ),
        key=lambda lengths: lengths.total_length_m,
    )


def _candidate_target_points(
    state_point: Point,
    geometry: BaseGeometry,
) -> Sequence[Point]:
    if geometry.geom_type == "Point":
        return [geometry]

    boundary = geometry.boundary
    if not boundary.is_empty and boundary.geom_type in {
        "LineString",
        "LinearRing",
        "MultiLineString",
    }:
        sample_count = _boundary_sample_count(geometry)
        return [
            boundary.interpolate(i / sample_count, normalized=True)
            for i in range(sample_count)
        ]

    geoms = getattr(geometry, "geoms", None)
    if geoms is not None:
        candidates = [
            candidate
            for geom in geoms
            for candidate in _candidate_target_points(state_point, geom)
        ]
        if candidates:
            return candidates

    _, nearest = nearest_points(state_point, geometry)
    return [nearest]


def _boundary_sample_count(geometry: BaseGeometry) -> int:
    return max(
        _MIN_BOUNDARY_SAMPLES,
        min(
            _MAX_BOUNDARY_SAMPLES,
            int(geometry.length * _BOUNDARY_SAMPLES_PER_DEGREE),
        ),
    )


def _dubins_path_lengths_to_target(
    lat: float,
    lon: float,
    heading_rad: float,
    turn_radius_m: float,
    target: Point,
) -> DubinsPathLengths:
    fwd_az, _, dist_m = _GEOD.inv(lon, lat, target.x, target.y)
    bearing_rad = math.radians(fwd_az)
    target_e = dist_m * math.sin(bearing_rad)
    target_n = dist_m * math.cos(bearing_rad)
    return dubins_path_lengths_to_point(
        0.0, 0.0, heading_rad, target_e, target_n, turn_radius_m
    )


def _resolve_groundspeed(
    action_lat: float,
    action_lon: float,
    nearest_point: Point | None,
    tas_mps: float,
    *,
    wind_east_mps: float,
    wind_north_mps: float,
    wind_corrected: bool,
    entry_heading_deg: float | None = None,
) -> WindTriangleSolution | None:
    """Return groundspeed for the divert leg.

    When wind_corrected=True, takes the track bearing to the nearest point of
    the target geometry and applies a wind-triangle correction. A None
    nearest_point means the aircraft is already inside the zone, so there is no
    track to correct. Returns None when the headwind exceeds TAS (no valid
    triangle solution).
    """
    if not wind_corrected or nearest_point is None:
        return _still_air_solution(tas_mps)

    fwd_az, _, _ = _GEOD.inv(
        action_lon,
        action_lat,
        nearest_point.x,
        nearest_point.y,
    )
    return _worst_swept_solution(
        fwd_az,
        entry_heading_deg,
        tas_mps=tas_mps,
        wind_east_mps=wind_east_mps,
        wind_north_mps=wind_north_mps,
    )


def _swept_headings_deg(
    track_deg: float,
    entry_heading_deg: float | None,
) -> list[float]:
    """Headings the divert actually flies, entry heading through final track.

    A Dubins divert turns from its entry heading onto the track to the zone, so
    the whole path is not flown on the final bearing. Sampling the swept range
    lets the wind triangle see the headings the turn passes through.
    """

    if entry_heading_deg is None:
        return [track_deg]
    delta_deg = (track_deg - entry_heading_deg + 180.0) % 360.0 - 180.0
    steps = max(1, math.ceil(abs(delta_deg) / _SWEPT_HEADING_STEP_DEG))
    return [
        entry_heading_deg + delta_deg * index / steps for index in range(steps + 1)
    ]


def _worst_swept_solution(
    track_deg: float,
    entry_heading_deg: float | None,
    *,
    tas_mps: float,
    wind_east_mps: float,
    wind_north_mps: float,
) -> WindTriangleSolution | None:
    """Worst wind-triangle solution over the headings the divert sweeps.

    Charging the whole Dubins path at the final bearing's groundspeed
    understates time and energy whenever the entry arc turns into wind. This
    bounds the path by its harshest heading, which is conservative by
    construction: it can overstate the divert cost, never understate it.
    """

    worst: WindTriangleSolution | None = None
    for heading_deg in _swept_headings_deg(track_deg, entry_heading_deg):
        solution = solve_wind_triangle(
            track_deg=heading_deg,
            tas_mps=tas_mps,
            wind_east_mps=wind_east_mps,
            wind_north_mps=wind_north_mps,
        )
        if solution is None:
            return None
        if worst is None or solution.groundspeed_mps < worst.groundspeed_mps:
            worst = solution
    return worst


def _terminal_descent_energy_wh(
    vehicle: VehicleProfile,
    *,
    action_altitude_amsl_m: float,
    surface_altitude_amsl_m: float | None,
) -> float | None:
    """Energy to descend from the divert altitude to the landing surface.

    Omitting it budgeted a divert as pure horizontal transit, understating the
    cost of the manoeuvre the reserve check is supposed to prove. Returns None
    when the descent cannot be budgeted, so the caller fails closed the way
    landing-zone reachability already does for an unknown surface altitude.
    """

    if surface_altitude_amsl_m is None or not math.isfinite(surface_altitude_amsl_m):
        return None
    drop_m = action_altitude_amsl_m - surface_altitude_amsl_m
    if drop_m <= 0.0:
        return 0.0
    rate_mps = vehicle.performance.descent_rate_mps
    if rate_mps is None or not math.isfinite(rate_mps) or rate_mps <= 0.0:
        return None
    power_w = descent_power_fallback_w(
        vehicle.energy, hover_capable=derive_capabilities(vehicle).hover
    )
    if power_w is None or not math.isfinite(power_w) or power_w <= 0.0:
        return None
    return power_w * (drop_m / rate_mps) / SECONDS_PER_HOUR


def _resolve_tas(mission: MissionPlan, vehicle: VehicleProfile) -> float | None:
    if mission.defaults.cruise_speed_mps is not None:
        return mission.defaults.cruise_speed_mps
    return vehicle.performance.cruise_speed_mps


def _energy_remaining_at_index(energy: EnergyEstimate, timeline_index: int) -> float:
    max_leg_index = timeline_index - 1
    used_wh = sum(
        leg.energy_wh for leg in energy.legs if leg.leg_index <= max_leg_index
    )
    return energy.deliverable_capacity_wh - used_wh


def _no_estimate(
    target_zone_id: str,
    *,
    reason: str,
    energy: EnergyEstimate | None = None,
    action_at_timeline_index: int = 0,
) -> DivertRouteEstimate:
    energy_remaining = (
        _energy_remaining_at_index(energy, action_at_timeline_index)
        if energy is not None
        else 0.0
    )
    reserve_threshold = energy.reserve_threshold_wh if energy is not None else 0.0
    return DivertRouteEstimate(
        target_zone_id=target_zone_id,
        distance_m=0.0,
        time_s=0.0,
        energy_wh=0.0,
        energy_remaining_at_action_wh=energy_remaining,
        reserve_after_divert_wh=energy_remaining,
        reserve_after_divert_percent=(
            reserve_percent_of_deliverable(
                energy_remaining,
                deliverable_capacity_wh=energy.deliverable_capacity_wh,
            )
            if energy is not None
            else 0.0
        ),
        reserve_threshold_wh=reserve_threshold,
        is_feasible=False,
        infeasible_reason=reason,
    )
