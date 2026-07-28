"""Timing-sensitive altitude regressions for hazard-route sampling."""

import pytest
from pyproj import Geod

from bvlos_sim.estimator import EstimationOptions, LegEstimate, estimate_mission_distance_time
from bvlos_sim.estimator.core.enums import FidelityMode, LegPhase
from bvlos_sim.estimator.execution.spatial_sampling import SpatialSamplingError, route_leg_samples
from bvlos_sim.schemas import AltitudeReference, MissionPlan
from bvlos_sim.schemas.mission import MissionAction, RouteItem
from tests.helpers import make_fw_vehicle, make_mission, make_vehicle

_GEOD = Geod(ellps="WGS84")
_ORBIT_RADIUS_M = 80.0


def _single_waypoint_mission(
    *,
    start_alt_amsl_m: float,
    end_alt_amsl_m: float,
    horizontal_distance_m: float,
) -> MissionPlan:
    mission = make_mission()
    mission.planned_home.altitude_amsl_m = start_alt_amsl_m
    waypoint = mission.route[1]
    lon, lat, _ = _GEOD.fwd(
        mission.planned_home.lon,
        mission.planned_home.lat,
        90.0,
        horizontal_distance_m,
    )
    waypoint.lat = lat
    waypoint.lon = lon
    waypoint.altitude_reference = AltitudeReference.AMSL
    waypoint.altitude_m = end_alt_amsl_m
    mission.route = [waypoint]
    mission.defaults.cruise_speed_mps = 20.0
    mission.constraints.require_rth_reserve = False
    return mission


def test_zero_horizontal_vertical_leg_samples_both_altitude_endpoints() -> None:
    result = estimate_mission_distance_time(
        _single_waypoint_mission(
            start_alt_amsl_m=100.0,
            end_alt_amsl_m=10.0,
            horizontal_distance_m=0.0,
        ),
        make_vehicle(),
    )

    samples = route_leg_samples(
        result.legs,
        geod=_GEOD,
        max_segment_length_m=50.0,
    )[0]

    assert [sample.altitude_amsl_m for sample in samples] == [100.0, 10.0]
    assert samples[0].lat == pytest.approx(samples[1].lat)
    assert samples[0].lon == pytest.approx(samples[1].lon)


def test_hazard_altitude_uses_transit_time_not_spatial_fraction() -> None:
    vertical_distance_m = 100.0
    climb_rate_mps = make_vehicle().performance.climb_rate_mps
    assert climb_rate_mps is not None
    result = estimate_mission_distance_time(
        _single_waypoint_mission(
            start_alt_amsl_m=12.0,
            end_alt_amsl_m=112.0,
            horizontal_distance_m=100.2699,
        ),
        make_vehicle(),
        options=EstimationOptions(max_segment_length_m=34.0),
    )

    leg = result.legs[0]
    samples = route_leg_samples(
        [leg],
        geod=_GEOD,
        max_segment_length_m=34.0,
    )[0]
    one_third = next(
        sample for sample in samples if sample.fraction == pytest.approx(1.0 / 3.0)
    )
    expected_elapsed_s = leg.horizontal_distance_m / (3.0 * 20.0)
    expected_altitude_m = 12.0 + vertical_distance_m * (
        expected_elapsed_s / (vertical_distance_m / climb_rate_mps)
    )

    assert one_third.altitude_amsl_m == pytest.approx(expected_altitude_m)
    assert one_third.altitude_amsl_m < 20.0
    assert samples[-1].fraction == 1.0
    assert samples[-1].altitude_amsl_m == 112.0


def test_altitude_changing_leg_without_private_timing_fails_closed() -> None:
    result = estimate_mission_distance_time(
        _single_waypoint_mission(
            start_alt_amsl_m=12.0,
            end_alt_amsl_m=112.0,
            horizontal_distance_m=100.2699,
        ),
        make_vehicle(),
        options=EstimationOptions(max_segment_length_m=34.0),
    )
    restored_without_private_timing = LegEstimate.model_validate(
        result.legs[0].model_dump()
    )

    with pytest.raises(SpatialSamplingError, match="no transit timing profile"):
        route_leg_samples(
            [restored_without_private_timing],
            geod=_GEOD,
            max_segment_length_m=34.0,
        )


def _fixed_wing_orbit_legs() -> list[LegEstimate]:
    """Return legs whose last leg is a fixed-wing circular loiter dwell."""

    mission = make_mission()
    mission.route = [mission.route[1], mission.route[2]]
    vehicle = make_fw_vehicle()
    vehicle.performance.turn_radius_m = _ORBIT_RADIUS_M
    result = estimate_mission_distance_time(
        mission,
        vehicle,
        options=EstimationOptions(fidelity=FidelityMode.V2),
    )
    return result.legs


def test_fixed_wing_loiter_orbit_is_sampled_around_its_ground_track() -> None:
    """An orbit contributed one sample, at a point the aircraft never overflies.

    loiter.py stores a fixed-wing circular loiter as a zero-displacement leg at
    the orbit centre, and route_leg_samples had no branch for it, so an 80 m
    orbit was assessed as its centre. Everything out to the orbit radius --
    ground risk, obstacles, geofences, landing-zone reachability -- was left
    out of the footprint the report calls a corridor "from nominal route".
    """

    legs = _fixed_wing_orbit_legs()
    dwell_index = next(
        index
        for index, leg in enumerate(legs)
        if leg.phase == LegPhase.LOITER_DWELL
    )
    dwell = legs[dwell_index]

    samples = route_leg_samples(
        legs,
        geod=_GEOD,
        max_segment_length_m=50.0,
        loiter_orbit_radius_m=_ORBIT_RADIUS_M,
    )[dwell_index]

    distances_m = [
        abs(
            float(
                _GEOD.inv(dwell.start_lon, dwell.start_lat, sample.lon, sample.lat)[2]
            )
        )
        for sample in samples
    ]
    # The centre stays in the set, so nothing that used to be checked is lost.
    assert min(distances_m) == pytest.approx(0.0, abs=0.01)
    # ... and the orbit itself is now walked, at the radius it is flown at.
    on_orbit = [value for value in distances_m if value > 0.01]
    assert len(on_orbit) >= 8
    assert all(value == pytest.approx(_ORBIT_RADIUS_M, abs=0.1) for value in on_orbit)
    # A full lap: samples must appear on both sides of the centre in both axes.
    assert max(sample.lat for sample in samples) > dwell.start_lat
    assert min(sample.lat for sample in samples) < dwell.start_lat
    assert max(sample.lon for sample in samples) > dwell.start_lon
    assert min(sample.lon for sample in samples) < dwell.start_lon
    assert all(sample.altitude_amsl_m == dwell.start_alt_amsl_m for sample in samples)


def test_loiter_orbit_without_a_radius_is_refused_not_reduced_to_a_point() -> None:
    """The orbit radius is a vehicle property the stored leg does not carry.

    Rather than silently fall back to the centre point -- which is what
    understated the footprint in the first place -- an orbit whose radius the
    caller has not supplied fails closed.
    """

    legs = _fixed_wing_orbit_legs()

    with pytest.raises(SpatialSamplingError, match="orbit radius is required"):
        route_leg_samples(legs, geod=_GEOD, max_segment_length_m=50.0)


def test_station_keep_loiter_is_still_a_single_point() -> None:
    """A hover dwell holds one position, so it must not grow a phantom orbit."""

    mission = make_mission()
    mission.route = [mission.route[2]]
    result = estimate_mission_distance_time(mission, make_vehicle())
    dwell_index = next(
        index
        for index, leg in enumerate(result.legs)
        if leg.phase == LegPhase.LOITER_DWELL
    )
    assert result.legs[dwell_index].path_distance_m == 0.0

    samples = route_leg_samples(
        result.legs,
        geod=_GEOD,
        max_segment_length_m=50.0,
    )[dwell_index]

    assert len(samples) == 1


def test_orbit_branch_leaves_every_other_leg_untouched() -> None:
    """Obstacle, geofence and landing-zone checks share this sampler.

    They pass no orbit radius, so the loiter branch must be reachable only from
    a fixed-wing loiter dwell: every other leg has to sample identically with
    and without a radius supplied.
    """

    mission = make_mission()
    # Due north then due east forces a 90 degree turn, so the comparison covers
    # a reconstructed turn arc as well as straight and vertical legs.
    north = RouteItem(
        id="north",
        action=MissionAction.WAYPOINT,
        lat=52.01,
        lon=4.0,
        altitude_m=120.0,
    )
    east = RouteItem(
        id="east",
        action=MissionAction.WAYPOINT,
        lat=52.01,
        lon=4.02,
        altitude_m=120.0,
    )
    mission.route = [north, east, mission.route[-1]]
    result = estimate_mission_distance_time(
        mission,
        make_vehicle(),
        options=EstimationOptions(fidelity=FidelityMode.V2),
    )
    assert any(leg.phase == LegPhase.TURN_ARC for leg in result.legs)

    without_radius = route_leg_samples(
        result.legs, geod=_GEOD, max_segment_length_m=50.0
    )
    with_radius = route_leg_samples(
        result.legs,
        geod=_GEOD,
        max_segment_length_m=50.0,
        loiter_orbit_radius_m=_ORBIT_RADIUS_M,
    )

    assert [
        [(sample.fraction, sample.lat, sample.lon, sample.altitude_amsl_m)
         for sample in leg_samples]
        for leg_samples in without_radius
    ] == [
        [(sample.fraction, sample.lat, sample.lon, sample.altitude_amsl_m)
         for sample in leg_samples]
        for leg_samples in with_radius
    ]
