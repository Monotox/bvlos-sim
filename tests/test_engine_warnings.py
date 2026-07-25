"""Tests for engine-level advisory warnings: max_wind, failsafe thresholds, and route structure."""

from bvlos_sim.estimator import (
    EstimationOptions,
    GeofenceZone,
    LandingZone,
    WarningCode,
    estimate_mission_distance_time,
)
from bvlos_sim.estimator.core.obstacle import Obstacle
from bvlos_sim.estimator.environment.obstacle import ListObstacleProvider
from bvlos_sim.schemas.mission import MissionAction, MissionPlan, RouteItem
from bvlos_sim.schemas.vehicle import VehicleProfile
from tests.helpers import make_mission, make_vehicle

# Far enough from the 52.0N 4.0E route that no aircraft leaves the airfield and
# reaches it: roughly 15 000 km, the attack that defeated the count-only guard.
_FAR_SIDE_LAT = -80.0
_FAR_SIDE_LON = -70.0

# ~556 km due north of the route. Beyond the reference vehicle's 129.6 km reach
# (900 Wh / 450 W = 2 h at 18 m/s) but well inside a ten-times-larger pack, so a
# pair of tests can pin the envelope to the reach derivation rather than to a
# hard-coded distance.
_BEYOND_REACH_LAT = 57.0


def _square_zone(zone_id: str, lat: float, lon: float) -> GeofenceZone:
    return GeofenceZone.model_validate(
        {
            "id": zone_id,
            "kind": "forbidden",
            "floor_m": 0.0,
            "ceiling_m": 300.0,
            "geometry": {
                "polygons": [
                    {
                        "exterior": [
                            {"lat": lat, "lon": lon},
                            {"lat": lat, "lon": lon + 0.01},
                            {"lat": lat + 0.01, "lon": lon + 0.01},
                            {"lat": lat + 0.01, "lon": lon},
                            {"lat": lat, "lon": lon},
                        ]
                    }
                ]
            },
        }
    )


def _mast(obstacle_id: str, lat: float, lon: float) -> Obstacle:
    return Obstacle.model_validate(
        {
            "id": obstacle_id,
            "geometry": {"type": "point", "points": [{"lat": lat, "lon": lon}]},
            "height_m": 45.0,
            "radius_m": 15.0,
            "uncertainty_m": 5.0,
        }
    )


def _long_range_vehicle() -> VehicleProfile:
    """Same aircraft with a ten-times-larger pack, so its reach is ten times longer."""
    vehicle = make_vehicle()
    vehicle.energy.battery_capacity_wh *= 10.0
    return vehicle


def test_zero_zone_geofence_file_emits_warning() -> None:
    result = estimate_mission_distance_time(
        make_mission(), make_vehicle(), geofences=[]
    )

    codes = {w.code for w in result.warnings}
    assert WarningCode.GEOFENCE_ZERO_ZONES in codes
    assert WarningCode.GEOFENCE_EVALUATED_2D_ONLY not in codes


def test_no_geofence_file_emits_no_zero_zone_warning() -> None:
    result = estimate_mission_distance_time(make_mission(), make_vehicle())

    codes = {w.code for w in result.warnings}
    assert WarningCode.GEOFENCE_ZERO_ZONES not in codes


def test_geofence_zones_beyond_aircraft_reach_do_not_read_as_proven_clear() -> None:
    """One zone 15 000 km away passed the count test and reported PASS.

    `0 conflicts across 1 zone(s)` was byte-identical to honest evidence, so a
    geofence file pointed at the wrong hemisphere earned a GO.
    """
    result = estimate_mission_distance_time(
        make_mission(),
        make_vehicle(),
        geofences=[_square_zone("far", _FAR_SIDE_LAT, _FAR_SIDE_LON)],
    )

    codes = {w.code for w in result.warnings}
    assert WarningCode.GEOFENCE_COVERAGE_MISSING in codes
    assert WarningCode.GEOFENCE_ZERO_ZONES not in codes


def test_geofence_zone_near_the_route_emits_no_coverage_warning() -> None:
    result = estimate_mission_distance_time(
        make_mission(), make_vehicle(), geofences=[_square_zone("near", 52.01, 4.02)]
    )

    codes = {w.code for w in result.warnings}
    assert WarningCode.GEOFENCE_COVERAGE_MISSING not in codes


def test_empty_geofence_file_reports_zero_zones_not_missing_coverage() -> None:
    """The two codes name different repairs: an empty fetch, or the wrong area."""
    result = estimate_mission_distance_time(
        make_mission(), make_vehicle(), geofences=[]
    )

    codes = {w.code for w in result.warnings}
    assert WarningCode.GEOFENCE_ZERO_ZONES in codes
    assert WarningCode.GEOFENCE_COVERAGE_MISSING not in codes


def test_obstacles_beyond_aircraft_reach_do_not_read_as_proven_clear() -> None:
    """One mast 15 000 km away passed the count test and reported PASS."""
    mission = make_mission()
    mission.constraints.min_obstacle_clearance_m = 25.0

    result = estimate_mission_distance_time(
        mission,
        make_vehicle(),
        obstacle_provider=ListObstacleProvider(
            [_mast("far", _FAR_SIDE_LAT, _FAR_SIDE_LON)]
        ),
    )

    codes = {w.code for w in result.warnings}
    assert WarningCode.OBSTACLE_COVERAGE_MISSING in codes
    assert WarningCode.OBSTACLE_ZERO_FEATURES not in codes


def test_obstacle_near_the_route_emits_no_coverage_warning() -> None:
    mission = make_mission()
    mission.constraints.min_obstacle_clearance_m = 25.0

    result = estimate_mission_distance_time(
        mission,
        make_vehicle(),
        obstacle_provider=ListObstacleProvider([_mast("near", 52.05, 4.05)]),
    )

    codes = {w.code for w in result.warnings}
    assert WarningCode.OBSTACLE_COVERAGE_MISSING not in codes


def test_one_relevant_obstacle_among_distant_ones_satisfies_the_check() -> None:
    """The guard asks whether the file describes this area, not whether every
    feature in it does. A national fetch that happens to include the route is
    real evidence."""
    mission = make_mission()
    mission.constraints.min_obstacle_clearance_m = 25.0

    result = estimate_mission_distance_time(
        mission,
        make_vehicle(),
        obstacle_provider=ListObstacleProvider(
            [_mast("far", _FAR_SIDE_LAT, _FAR_SIDE_LON), _mast("near", 52.05, 4.05)]
        ),
    )

    codes = {w.code for w in result.warnings}
    assert WarningCode.OBSTACLE_COVERAGE_MISSING not in codes


def test_relevance_envelope_grows_with_the_aircrafts_reach() -> None:
    """The envelope is the furthest the aircraft can divert, not a fixed radius.

    The same mast 556 km away is out of reach of the reference pack and inside
    the reach of one ten times larger, which is what makes the margin defensible
    rather than arbitrary.
    """
    mission = make_mission()
    mission.constraints.min_obstacle_clearance_m = 25.0
    provider = ListObstacleProvider([_mast("distant", _BEYOND_REACH_LAT, 4.0)])

    short_range = estimate_mission_distance_time(
        mission, make_vehicle(), obstacle_provider=provider
    )
    long_range = estimate_mission_distance_time(
        mission, _long_range_vehicle(), obstacle_provider=provider
    )

    assert WarningCode.OBSTACLE_COVERAGE_MISSING in {
        w.code for w in short_range.warnings
    }
    assert WarningCode.OBSTACLE_COVERAGE_MISSING not in {
        w.code for w in long_range.warnings
    }


def test_max_wind_warning_emitted_when_leg_wind_exceeds_limit() -> None:
    vehicle = make_vehicle()
    vehicle.performance.max_wind_mps = 2.0
    mission = make_mission()

    result = estimate_mission_distance_time(
        mission,
        vehicle,
        options=EstimationOptions(wind_east_mps=5.0, wind_north_mps=0.0),
    )

    codes = {w.code for w in result.warnings}
    assert WarningCode.MAX_WIND_EXCEEDED in codes


def test_max_wind_warning_not_emitted_below_limit() -> None:
    vehicle = make_vehicle()
    vehicle.performance.max_wind_mps = 10.0
    mission = make_mission()

    result = estimate_mission_distance_time(
        mission,
        vehicle,
        options=EstimationOptions(wind_east_mps=3.0, wind_north_mps=0.0),
    )

    codes = {w.code for w in result.warnings}
    assert WarningCode.MAX_WIND_EXCEEDED not in codes


def test_max_wind_warning_not_emitted_when_max_wind_not_set() -> None:
    vehicle = make_vehicle()
    vehicle.performance.max_wind_mps = None
    mission = make_mission()

    result = estimate_mission_distance_time(
        mission,
        vehicle,
        options=EstimationOptions(wind_east_mps=8.0, wind_north_mps=0.0),
    )

    codes = {w.code for w in result.warnings}
    assert WarningCode.MAX_WIND_EXCEEDED not in codes


def test_undeclared_wind_envelope_warns_when_wind_was_evaluated() -> None:
    """Deleting one optional line must not silently void the wind gate.

    `MAX_WIND_EXCEEDED` is non-waivable precisely so a mission file cannot
    acknowledge past the aircraft's own envelope. Omitting
    `performance.max_wind_mps` used to achieve exactly that: wind was sampled,
    no limit existed to compare it against, and the mission reached GO.
    """
    vehicle = make_vehicle()
    vehicle.performance.max_wind_mps = None

    result = estimate_mission_distance_time(
        make_mission(),
        vehicle,
        options=EstimationOptions(wind_east_mps=8.0, wind_north_mps=0.0),
    )

    codes = {w.code for w in result.warnings}
    assert WarningCode.VEHICLE_WIND_ENVELOPE_UNDECLARED in codes


def test_undeclared_wind_envelope_does_not_warn_when_the_limit_is_declared() -> None:
    vehicle = make_vehicle()
    vehicle.performance.max_wind_mps = 10.0

    result = estimate_mission_distance_time(
        make_mission(),
        vehicle,
        options=EstimationOptions(wind_east_mps=3.0, wind_north_mps=0.0),
    )

    codes = {w.code for w in result.warnings}
    assert WarningCode.VEHICLE_WIND_ENVELOPE_UNDECLARED not in codes


def test_undeclared_wind_envelope_does_not_warn_when_no_wind_was_evaluated() -> None:
    """A route of one vertical column samples no along-track wind at all.

    The warning reports an unverifiable limit, not a missing field, so a mission
    that never evaluated wind has nothing to verify and must stay silent.
    """
    vehicle = make_vehicle()
    vehicle.performance.max_wind_mps = None
    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.route = [
        RouteItem(id="climb", action=MissionAction.VTOL_TAKEOFF, altitude_m=80.0)
    ]

    result = estimate_mission_distance_time(
        mission,
        vehicle,
        options=EstimationOptions(wind_east_mps=8.0, wind_north_mps=0.0),
    )

    assert all(leg.wind_speed_mps is None for leg in result.legs)
    codes = {w.code for w in result.warnings}
    assert WarningCode.VEHICLE_WIND_ENVELOPE_UNDECLARED not in codes


def test_failsafe_abort_warning_emitted_when_reserve_below_abort_percent() -> None:
    # Default mission leaves ~95.4% reserve; set abort threshold above that.
    vehicle = make_vehicle()
    vehicle.failsafe = vehicle.failsafe.model_copy(
        update={"low_battery_abort_percent": 97, "low_battery_warn_percent": 50}
    )
    mission = make_mission()

    result = estimate_mission_distance_time(mission, vehicle)

    codes = {w.code for w in result.warnings}
    assert WarningCode.RESERVE_BELOW_FAILSAFE_ABORT_THRESHOLD in codes


def test_failsafe_warn_warning_emitted_when_reserve_between_warn_and_abort() -> None:
    # Default mission leaves ~95.4% reserve; warn=97% fires, abort=94% does not.
    vehicle = make_vehicle()
    vehicle.failsafe = vehicle.failsafe.model_copy(
        update={"low_battery_abort_percent": 94, "low_battery_warn_percent": 97}
    )
    mission = make_mission()

    result = estimate_mission_distance_time(mission, vehicle)

    codes = {w.code for w in result.warnings}
    assert WarningCode.RESERVE_BELOW_FAILSAFE_WARN_THRESHOLD in codes
    assert WarningCode.RESERVE_BELOW_FAILSAFE_ABORT_THRESHOLD not in codes


def test_no_failsafe_warning_when_reserve_above_thresholds() -> None:
    vehicle = make_vehicle()
    mission = make_mission()

    result = estimate_mission_distance_time(mission, vehicle)

    codes = {w.code for w in result.warnings}
    assert WarningCode.RESERVE_BELOW_FAILSAFE_ABORT_THRESHOLD not in codes
    assert WarningCode.RESERVE_BELOW_FAILSAFE_WARN_THRESHOLD not in codes


def test_no_failsafe_warning_when_failsafe_not_set() -> None:
    vehicle = make_vehicle()
    vehicle.failsafe = None
    mission = make_mission()

    result = estimate_mission_distance_time(mission, vehicle)

    codes = {w.code for w in result.warnings}
    assert WarningCode.RESERVE_BELOW_FAILSAFE_ABORT_THRESHOLD not in codes
    assert WarningCode.RESERVE_BELOW_FAILSAFE_WARN_THRESHOLD not in codes


def test_route_actions_after_rtl_warning_emitted() -> None:
    mission = make_mission()
    # Move RTL to index 1 (between takeoff and waypoint) so waypoint follows it.
    route = list(mission.route)
    # takeoff, RTL, waypoint
    route = [route[0], route[3], route[1]]
    mission = MissionPlan.model_validate(
        {
            **mission.model_dump(),
            "route": [r.model_dump() for r in route],
        }
    )
    vehicle = make_vehicle()

    result = estimate_mission_distance_time(mission, vehicle)

    codes = {w.code for w in result.warnings}
    assert WarningCode.ROUTE_ACTIONS_AFTER_RTL in codes


def test_divert_energy_tas_only_warning_not_emitted_for_reachability() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    zone = LandingZone.model_validate(
        {
            "id": "lz",
            "altitude_amsl_m": 12.0,
            "geometry": {"points": [{"lat": 52.001, "lon": 4.001}], "polygons": []},
        }
    )

    result = estimate_mission_distance_time(mission, vehicle, landing_zones=[zone])

    codes = {w.code for w in result.warnings}
    assert WarningCode.DIVERT_ENERGY_TAS_ONLY not in codes


def test_divert_energy_tas_only_warning_not_emitted_without_landing_zones() -> None:
    mission = make_mission()
    vehicle = make_vehicle()

    result = estimate_mission_distance_time(mission, vehicle)

    codes = {w.code for w in result.warnings}
    assert WarningCode.DIVERT_ENERGY_TAS_ONLY not in codes


def test_geofence_2d_only_warning_emitted_when_geofences_configured() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    zone = GeofenceZone.model_validate(
        {
            "id": "fence",
            "kind": "forbidden",
            "geometry": {
                "polygons": [
                    {
                        "exterior": [
                            {"lat": 51.9, "lon": 4.1},
                            {"lat": 51.9, "lon": 4.2},
                            {"lat": 52.1, "lon": 4.2},
                            {"lat": 52.1, "lon": 4.1},
                            {"lat": 51.9, "lon": 4.1},
                        ]
                    }
                ]
            },
        }
    )

    result = estimate_mission_distance_time(mission, vehicle, geofences=[zone])

    codes = {w.code for w in result.warnings}
    assert WarningCode.GEOFENCE_EVALUATED_2D_ONLY in codes


def test_geofence_2d_only_warning_not_emitted_without_geofences() -> None:
    mission = make_mission()
    vehicle = make_vehicle()

    result = estimate_mission_distance_time(mission, vehicle)

    codes = {w.code for w in result.warnings}
    assert WarningCode.GEOFENCE_EVALUATED_2D_ONLY not in codes


def test_loiter_radius_ignored_warning_emitted() -> None:
    mission = make_mission()
    route = list(mission.route)
    loiter = route[2].model_copy(update={"loiter_radius_m": 50.0})
    route[2] = loiter
    mission = MissionPlan.model_validate(
        {
            **mission.model_dump(),
            "route": [r.model_dump() for r in route],
        }
    )
    vehicle = make_vehicle()

    result = estimate_mission_distance_time(mission, vehicle)

    codes = {w.code for w in result.warnings}
    assert WarningCode.LOITER_RADIUS_IGNORED in codes
