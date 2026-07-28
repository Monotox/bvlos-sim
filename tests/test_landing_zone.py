import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from pyproj import Geod

from bvlos_sim.adapters.landing_zone_geojson import LandingZoneLoadError, load_landing_zones
from bvlos_sim.adapters.markdown import render_envelope_markdown
from bvlos_sim.estimator import (
    ConstantWindProvider,
    EstimateStatus,
    FailureCode,
    FailureKind,
    LandingZone,
    try_estimate_mission_distance_time,
)
from bvlos_sim.schemas import AltitudeReference
from tests.helpers import make_mission, make_vehicle
from bvlos_sim.schemas.mission import MissionAction, RouteItem


def _point_zone(
    zone_id: str,
    *,
    lat: float,
    lon: float,
    altitude_amsl_m: float = 12.0,
) -> LandingZone:
    return LandingZone.model_validate(
        {
            "id": zone_id,
            "altitude_amsl_m": altitude_amsl_m,
            "geometry": {
                "points": [
                    {
                        "lat": lat,
                        "lon": lon,
                    }
                ]
            },
        }
    )


@pytest.mark.parametrize("altitude", [True, "12", float("inf"), float("nan")])
def test_landing_zone_surface_altitude_must_be_finite_numeric(
    altitude: object,
) -> None:
    with pytest.raises(ValidationError, match="altitude_amsl_m"):
        LandingZone.model_validate(
            {
                "id": "invalid-altitude",
                "altitude_amsl_m": altitude,
                "geometry": {"points": [{"lat": 52.0, "lon": 4.0}]},
            }
        )


def test_nearby_landing_zone_returns_complete_reachability_result() -> None:
    mission = make_mission()
    mission.route = [mission.route[1]]
    zone = _point_zone("wp1_lz", lat=52.001, lon=4.002)

    result = try_estimate_mission_distance_time(
        mission,
        make_vehicle(),
        landing_zones=[zone],
    )

    assert result.status == EstimateStatus.SUCCESS
    assert result.landing_zone is not None
    assert result.landing_zone.is_feasible is True
    assert result.landing_zone.checked_zone_count == 1
    assert result.landing_zone.checked_state_count > len(result.legs)
    endpoint = result.landing_zone.states[-1]
    assert endpoint.reachable_zone_id == "wp1_lz"
    assert endpoint.divert_energy_wh is not None
    assert endpoint.divert_energy_wh > 0.0


def test_no_landing_zone_within_max_distance_is_infeasible() -> None:
    mission = make_mission()
    mission.route = [mission.route[1]]
    mission.constraints.min_distance_to_landing_zone_m = 250.0
    zone = _point_zone("far_lz", lat=52.05, lon=4.05)

    result = try_estimate_mission_distance_time(
        mission,
        make_vehicle(),
        landing_zones=[zone],
    )

    assert result.status == EstimateStatus.INFEASIBLE
    assert result.failure is not None
    assert result.failure.code == FailureCode.NO_REACHABLE_LANDING_ZONE
    assert result.totals_are_partial is False
    assert result.energy is not None
    assert result.landing_zone is not None
    assert result.landing_zone.is_feasible is False
    assert result.landing_zone.states[0].nearest_zone_id == "far_lz"


def test_landing_zone_behind_aircraft_uses_dubins_reachability_distance() -> None:
    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.constraints.min_distance_to_landing_zone_m = 200.0
    geod = Geod(ellps="WGS84")
    waypoint_lon, waypoint_lat, _ = geod.fwd(
        mission.planned_home.lon,
        mission.planned_home.lat,
        0.0,
        1_000.0,
    )
    zone_lon, zone_lat, _ = geod.fwd(
        waypoint_lon,
        waypoint_lat,
        180.0,
        100.0,
    )
    mission.route = [
        RouteItem(
            id="north",
            action=MissionAction.WAYPOINT,
            lat=waypoint_lat,
            lon=waypoint_lon,
            altitude_m=120.0,
        )
    ]
    vehicle = make_vehicle()
    vehicle.performance.turn_radius_m = 100.0

    result = try_estimate_mission_distance_time(
        mission,
        vehicle,
        landing_zones=[_point_zone("behind", lat=zone_lat, lon=zone_lon)],
    )

    assert result.status == EstimateStatus.INFEASIBLE
    assert result.failure is not None
    assert result.failure.code == FailureCode.NO_REACHABLE_LANDING_ZONE
    assert result.landing_zone is not None
    state = result.landing_zone.states[-1]
    assert state.nearest_zone_distance_m == pytest.approx(571.2389, rel=0.01)
    assert state.nearest_zone_distance_m > 200.0


def test_reachable_landing_zone_below_reserve_is_infeasible() -> None:
    mission = make_mission()
    mission.route = [mission.route[0]]
    mission.constraints.min_distance_to_landing_zone_m = 10_000.0
    vehicle = make_vehicle()
    vehicle.energy.battery_capacity_wh = 50.0
    zone = _point_zone("distant_lz", lat=52.045, lon=4.0)

    result = try_estimate_mission_distance_time(
        mission,
        vehicle,
        landing_zones=[zone],
    )

    assert result.status == EstimateStatus.INFEASIBLE
    assert result.failure is not None
    assert result.failure.code == FailureCode.LANDING_ZONE_REACHABLE_BUT_BELOW_RESERVE
    assert result.energy is not None
    assert result.energy.is_feasible is True
    assert result.landing_zone is not None
    state = next(state for state in result.landing_zone.states if not state.reserve_ok)
    assert state.reachable_zone_id == "distant_lz"
    assert state.reserve_after_divert_wh < result.landing_zone.reserve_threshold_wh


def test_landing_zone_divert_fails_when_headwind_blocks_path() -> None:
    mission = make_mission()
    mission.route = [mission.route[0]]
    mission.constraints.require_rth_reserve = False
    mission.constraints.max_wind_mps = None
    mission.constraints.min_distance_to_landing_zone_m = 2_000.0
    zone_lon, zone_lat, _ = Geod(ellps="WGS84").fwd(
        mission.planned_home.lon,
        mission.planned_home.lat,
        90.0,
        500.0,
    )
    vehicle = make_vehicle()
    vehicle.performance.turn_radius_m = None
    vehicle.performance.max_crab_angle_deg = 89.0

    result = try_estimate_mission_distance_time(
        mission,
        vehicle,
        wind_provider=ConstantWindProvider(-18.0, 0.0),
        landing_zones=[_point_zone("east", lat=zone_lat, lon=zone_lon)],
    )

    assert result.status == EstimateStatus.INFEASIBLE
    assert result.failure is not None
    # solve_wind_triangle now rejects a headwind above TAS outright, so the
    # divert leg reports no triangle solution rather than a negative
    # groundspeed the caller has to catch.
    assert result.failure.code == FailureCode.WIND_TRIANGLE_NO_SOLUTION


def _reachability_divert_energy_wh(wind_east: float, wind_north: float) -> float:
    """Divert energy for a single east-of-home landing zone under a wind."""
    mission = make_mission()
    mission.route = [mission.route[0]]
    mission.constraints.require_rth_reserve = False
    mission.constraints.max_wind_mps = None
    mission.constraints.min_distance_to_landing_zone_m = 3_000.0
    zone_lon, zone_lat, _ = Geod(ellps="WGS84").fwd(
        mission.planned_home.lon, mission.planned_home.lat, 90.0, 800.0
    )
    vehicle = make_vehicle()
    vehicle.performance.turn_radius_m = None
    vehicle.performance.max_crab_angle_deg = 89.0
    result = try_estimate_mission_distance_time(
        mission,
        vehicle,
        wind_provider=ConstantWindProvider(wind_east, wind_north),
        landing_zones=[_point_zone("east", lat=zone_lat, lon=zone_lon)],
    )
    assert result.landing_zone is not None
    return result.landing_zone.states[0].divert_energy_wh


def test_landing_zone_reachability_energy_tracks_wind() -> None:
    """Reachability divert energy is wind-corrected, not TAS-only."""
    # Zone due east of home: negative east wind is a headwind, positive a tailwind.
    no_wind = _reachability_divert_energy_wh(0.0, 0.0)
    headwind = _reachability_divert_energy_wh(-6.0, 0.0)
    tailwind = _reachability_divert_energy_wh(6.0, 0.0)
    crosswind = _reachability_divert_energy_wh(0.0, 6.0)

    assert headwind > no_wind > tailwind
    assert crosswind > no_wind


def test_landing_zone_distance_is_checked_between_long_leg_endpoints() -> None:
    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.constraints.min_distance_to_landing_zone_m = 200.0
    end_lon, end_lat, _ = Geod(ellps="WGS84").fwd(
        mission.planned_home.lon,
        mission.planned_home.lat,
        90.0,
        1_000.0,
    )
    waypoint = mission.route[1]
    waypoint.lat = end_lat
    waypoint.lon = end_lon
    waypoint.altitude_reference = AltitudeReference.AMSL
    waypoint.altitude_m = mission.planned_home.altitude_amsl_m
    mission.route = [waypoint]
    zone = LandingZone.model_validate(
        {
            "id": "endpoint_pair",
            "altitude_amsl_m": mission.planned_home.altitude_amsl_m,
            "geometry": {
                "points": [
                    {
                        "lat": mission.planned_home.lat,
                        "lon": mission.planned_home.lon,
                    },
                    {"lat": end_lat, "lon": end_lon},
                ]
            },
        }
    )
    vehicle = make_vehicle()
    vehicle.performance.turn_radius_m = None

    result = try_estimate_mission_distance_time(
        mission,
        vehicle,
        landing_zones=[zone],
    )

    assert result.status == EstimateStatus.INFEASIBLE
    assert result.failure is not None
    assert result.failure.code == FailureCode.NO_REACHABLE_LANDING_ZONE
    assert result.landing_zone is not None
    assert result.landing_zone.checked_state_count > 2
    assert any(
        state.code == FailureCode.NO_REACHABLE_LANDING_ZONE
        for state in result.landing_zone.states
    )


def test_missing_landing_surface_altitude_fails_closed_without_terrain() -> None:
    mission = make_mission()
    mission.route = [mission.route[1]]
    zone = LandingZone.model_validate(
        {
            "id": "unknown_height",
            "geometry": {
                "points": [{"lat": 52.001, "lon": 4.002}],
            },
        }
    )

    result = try_estimate_mission_distance_time(
        mission,
        make_vehicle(),
        landing_zones=[zone],
    )

    assert result.status == EstimateStatus.ERROR
    assert result.failure is not None
    assert result.failure.code == FailureCode.TERRAIN_COVERAGE_MISSING


def test_polygon_landing_zone_contains_route_state_with_zero_horizontal_divert() -> (
    None
):
    zone = LandingZone.model_validate(
        {
            "id": "area_lz",
            "altitude_amsl_m": 12.0,
            "geometry": {
                "polygons": [
                    {
                        "exterior": [
                            {"lat": 52.0005, "lon": 4.0015},
                            {"lat": 52.0015, "lon": 4.0015},
                            {"lat": 52.0015, "lon": 4.0025},
                            {"lat": 52.0005, "lon": 4.0025},
                            {"lat": 52.0005, "lon": 4.0015},
                        ]
                    }
                ]
            },
        }
    )
    mission = make_mission()
    mission.route = [mission.route[1]]

    result = try_estimate_mission_distance_time(
        mission,
        make_vehicle(),
        landing_zones=[zone],
    )

    assert result.status == EstimateStatus.SUCCESS
    assert result.landing_zone is not None
    endpoint = result.landing_zone.states[-1]
    assert endpoint.reachable_zone_distance_m == 0.0
    assert endpoint.divert_energy_wh is not None
    assert endpoint.divert_energy_wh > 0.0


def test_geojson_landing_zone_importer_supports_point_and_polygon(
    tmp_path: Path,
) -> None:
    path = tmp_path / "landing_zones.geojson"
    path.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "id": "point_lz",
                        "properties": {
                            "surface": "grass",
                            "altitude_amsl_m": 12.0,
                        },
                        "geometry": {
                            "type": "Point",
                            "coordinates": [4.002, 52.001],
                        },
                    },
                    {
                        "type": "Feature",
                        "id": "area_lz",
                        "properties": {},
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [
                                [
                                    [4.0015, 52.0005],
                                    [4.0025, 52.0005],
                                    [4.0025, 52.0015],
                                    [4.0015, 52.0015],
                                    [4.0015, 52.0005],
                                ]
                            ],
                        },
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    zones, document = load_landing_zones(path)

    assert document.format == "geojson"
    assert zones[0].id == "point_lz"
    assert zones[0].altitude_amsl_m == 12.0
    assert zones[0].metadata["surface"] == "grass"
    assert zones[0].geometry.points[0].lon == 4.002
    assert zones[0].geometry.points[0].lat == 52.001
    assert zones[1].geometry.polygons[0].exterior[0].lon == 4.0015


def test_geojson_landing_zone_importer_rejects_unsupported_geometry_type(
    tmp_path: Path,
) -> None:
    path = tmp_path / "landing_zones.geojson"
    path.write_text(
        json.dumps(
            {
                "type": "Feature",
                "properties": {},
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[4.0, 52.0], [4.1, 52.1]],
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(LandingZoneLoadError) as exc_info:
        load_landing_zones(path)

    error = exc_info.value
    assert error.failure.kind == FailureKind.UNSUPPORTED
    assert error.failure.code == FailureCode.UNSUPPORTED_LANDING_ZONE_GEOMETRY


def test_geojson_landing_zone_importer_rejects_invalid_json(tmp_path: Path) -> None:
    path = tmp_path / "landing_zones.geojson"
    path.write_text("{bad json", encoding="utf-8")

    with pytest.raises(LandingZoneLoadError) as exc_info:
        load_landing_zones(path)

    assert exc_info.value.failure.code == FailureCode.INVALID_GEOMETRY


def test_geojson_landing_zone_importer_rejects_non_object_root(tmp_path: Path) -> None:
    path = tmp_path / "landing_zones.geojson"
    path.write_text("[1, 2, 3]", encoding="utf-8")

    with pytest.raises(LandingZoneLoadError) as exc_info:
        load_landing_zones(path)

    assert exc_info.value.failure.code == FailureCode.INVALID_GEOMETRY


def test_markdown_render_does_not_crash_when_max_allowed_distance_is_none() -> None:
    """Regression: _fmt(None) caused TypeError when max_allowed_distance_m was unset."""
    from pathlib import Path as _Path

    from bvlos_sim.adapters.envelope import EnvelopeInputs, build_estimator_envelope
    from bvlos_sim.adapters.io import InputDocument

    mission = make_mission()
    mission.constraints.min_distance_to_landing_zone_m = None
    zone = _point_zone("lz", lat=52.001, lon=4.001)
    vehicle = make_vehicle()

    result = try_estimate_mission_distance_time(mission, vehicle, landing_zones=[zone])
    assert result.landing_zone is not None
    assert result.landing_zone.max_allowed_distance_m is None

    fake_doc = InputDocument(path=_Path("/fake/m.yaml"), format="yaml", sha256="0" * 64)
    envelope = build_estimator_envelope(
        result=result,
        inputs=EnvelopeInputs(mission=fake_doc, vehicle=fake_doc),
    )
    md = render_envelope_markdown(envelope)
    assert "Max allowed distance m: `none`" in md


def test_landing_zone_distance_check_is_widened_by_the_sampling_half_gap() -> None:
    """Reachability must budget for the gap between sampled route states.

    The route is only evaluated at discrete samples, so a zone that is exactly
    within the limit at every sample can still be out of range between them.
    Dropping the half-gap term from the comparison left the suite green.
    """

    geod = Geod(ellps="WGS84")
    zone_lon, zone_lat, _ = geod.fwd(4.01, 52.0, 0.0, 1000.0)
    zone = LandingZone.model_validate(
        {
            "id": "LZ",
            "altitude_amsl_m": 12.0,
            "geometry": {"points": [{"lat": zone_lat, "lon": zone_lon}]},
        }
    )

    def run(max_distance_m: float):
        mission = make_mission()
        mission.constraints.require_rth_reserve = False
        mission.constraints.min_distance_to_landing_zone_m = max_distance_m
        mission.route = [
            RouteItem(
                id="east",
                action=MissionAction.WAYPOINT,
                lat=52.0,
                lon=4.02,
                altitude_m=120.0,
            )
        ]
        return try_estimate_mission_distance_time(
            mission, make_vehicle(), landing_zones=[zone]
        )

    generous = run(2_000.0)
    assert generous.landing_zone is not None
    assert generous.landing_zone.is_feasible is True
    worst_sampled_distance_m = max(
        state.nearest_zone_distance_m
        for state in generous.landing_zone.states
        if state.nearest_zone_distance_m is not None
    )

    # Nominally satisfied at every sample by 5 m, but the ~25 m half-gap
    # between samples means the aircraft can be further than that in between.
    marginal = run(worst_sampled_distance_m + 5.0)

    assert marginal.landing_zone is not None
    assert marginal.landing_zone.is_feasible is False
    assert marginal.status == EstimateStatus.INFEASIBLE


# --- divert reserve boundary ----------------------------------------------
#
# Mutation testing showed the divert-reserve requirement could be scaled to
# 0.9x with the whole suite still green: the only below-reserve test used a
# 50 Wh pack against a 10 km divert, so nothing constrained the predicate near
# the threshold it enforces. These tests solve for the pack that puts the
# tightest route state exactly on the threshold and then move the pack across
# it by 0.1%, so a requirement that drifts in the permissive direction fails
# here.


def _divert_reserve_boundary_capacity_wh() -> float:
    """Capacity at which the tightest state's post-divert reserve meets the bar.

    For a state that has burned ``used`` and needs ``divert`` to reach its zone,
    the reserve left after diverting is ``capacity - used - divert`` and the
    threshold is ``capacity * percent/100``, so the two meet at
    ``capacity = (used + divert) / (1 - percent/100)``. The binding state is the
    one demanding the largest capacity.
    """
    reference_capacity_wh = 100_000.0
    result = _divert_run(reference_capacity_wh)
    assert result.landing_zone is not None
    threshold_percent = result.landing_zone.reserve_threshold_percent
    return max(
        (
            reference_capacity_wh
            - state.energy_remaining_before_divert_wh
            + state.divert_energy_wh
        )
        / (1.0 - threshold_percent / 100.0)
        for state in result.landing_zone.states
        if state.divert_energy_wh is not None
    )


def _divert_run(capacity_wh: float):
    mission = make_mission()
    mission.route = [mission.route[1]]
    mission.constraints.require_rth_reserve = False
    vehicle = make_vehicle()
    vehicle.energy.battery_capacity_wh = capacity_wh
    return try_estimate_mission_distance_time(
        mission,
        vehicle,
        landing_zones=[_point_zone("wp1_lz", lat=52.001, lon=4.002)],
    )


def test_divert_reserve_exactly_at_the_threshold_is_feasible() -> None:
    """Landing on the threshold satisfies it; the predicate is `>=`."""
    result = _divert_run(_divert_reserve_boundary_capacity_wh())

    assert result.landing_zone is not None
    assert result.landing_zone.is_feasible is True
    assert result.status == EstimateStatus.SUCCESS
    binding = min(
        (
            state
            for state in result.landing_zone.states
            if state.reserve_after_divert_wh is not None
        ),
        key=lambda state: state.reserve_after_divert_wh,
    )
    assert binding.reserve_after_divert_wh == pytest.approx(
        result.landing_zone.reserve_threshold_wh
    )


def test_divert_reserve_just_above_the_threshold_is_feasible() -> None:
    result = _divert_run(_divert_reserve_boundary_capacity_wh() * 1.001)

    assert result.landing_zone is not None
    assert result.landing_zone.is_feasible is True


def test_divert_reserve_just_below_the_threshold_is_infeasible() -> None:
    """A tenth of a percent short of the divert reserve must already fail.

    A threshold quietly scaled down (0.9x) still passes every far-from-boundary
    test; it cannot pass this one. The energy check stays feasible throughout,
    so the verdict here is the divert reserve and nothing else.
    """
    result = _divert_run(_divert_reserve_boundary_capacity_wh() * 0.999)

    assert result.energy is not None and result.energy.is_feasible is True
    assert result.landing_zone is not None
    assert result.landing_zone.is_feasible is False
    assert result.status == EstimateStatus.INFEASIBLE
    assert result.failure is not None
    assert result.failure.code == FailureCode.LANDING_ZONE_REACHABLE_BUT_BELOW_RESERVE
    short = next(state for state in result.landing_zone.states if not state.reserve_ok)
    assert short.reserve_after_divert_wh < result.landing_zone.reserve_threshold_wh


def test_state_reserve_percent_is_a_share_of_the_deliverable_capacity() -> None:
    """The state percentage divided a derated numerator by the nameplate.

    energy_remaining_before_divert_wh counts down from the deliverable
    capacity, so reporting the post-divert reserve as a fraction of
    battery_capacity_wh was a third convention: it matched neither the Wh gate
    it sits beside nor energy.reserve_at_landing_percent. On a pack at
    usable_capacity_fraction 0.70 it understated every state's margin by the
    full derating.
    """

    mission = make_mission()
    mission.route = [mission.route[1]]
    mission.constraints.require_rth_reserve = False
    vehicle = make_vehicle()
    vehicle.energy = vehicle.energy.model_copy(
        update={"usable_capacity_fraction": 0.70}
    )

    result = try_estimate_mission_distance_time(
        mission,
        vehicle,
        landing_zones=[_point_zone("wp1_lz", lat=52.001, lon=4.002)],
    )

    assert result.energy is not None
    assert result.landing_zone is not None
    deliverable_capacity_wh = result.energy.deliverable_capacity_wh
    assert deliverable_capacity_wh == pytest.approx(
        vehicle.energy.battery_capacity_wh * 0.70
    )
    scored = [
        state
        for state in result.landing_zone.states
        if state.reserve_after_divert_percent is not None
    ]
    assert scored
    for state in scored:
        assert state.reserve_after_divert_percent == pytest.approx(
            state.reserve_after_divert_wh / deliverable_capacity_wh * 100.0
        )
        # The nameplate denominator understated the margin by the derating.
        assert state.reserve_after_divert_percent > (
            state.reserve_after_divert_wh
            / result.energy.battery_capacity_wh
            * 100.0
        )


def test_landing_zone_reserve_percentages_share_one_denominator() -> None:
    """Both percentages in this object must be of the deliverable capacity.

    ``reserve_after_divert_percent`` goes through
    ``reserve_percent_of_deliverable`` while ``reserve_threshold_percent`` was
    ``energy.reserve_threshold_percent``, a percentage of the *nameplate* by
    design. On a 900 Wh pack at ``usable_capacity_fraction: 0.5`` with a 25 %
    threshold, 156 of 601 states printed a divert reserve of ~49.9 % above a
    "25.00" threshold they had just failed on the Wh figures beside it.
    """

    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.constraints.min_landing_reserve_percent = 25.0
    mission.constraints.min_distance_to_landing_zone_m = 50_000.0
    mission.route = [
        RouteItem(
            id=f"wp{index}",
            action=MissionAction.WAYPOINT,
            lat=52.0 + 0.03 * (index % 2),
            lon=4.0 + 0.06 * (index // 2 + 1),
            altitude_m=120.0,
        )
        for index in range(6)
    ]
    vehicle = make_vehicle()
    vehicle.energy.usable_capacity_fraction = 0.5

    result = try_estimate_mission_distance_time(
        mission,
        vehicle,
        landing_zones=[_point_zone("lz1", lat=52.0, lon=4.0)],
    )

    landing_zone = result.landing_zone
    assert landing_zone is not None
    assert result.energy is not None
    deliverable_wh = result.energy.deliverable_capacity_wh
    assert deliverable_wh < result.energy.battery_capacity_wh

    # The threshold percentage is of the same capacity the states divide by.
    assert landing_zone.reserve_threshold_percent == pytest.approx(
        landing_zone.reserve_threshold_wh / deliverable_wh * 100.0
    )
    assert landing_zone.reserve_threshold_percent != pytest.approx(
        result.energy.reserve_threshold_percent
    )

    failing = [state for state in landing_zone.states if not state.reserve_ok]
    assert failing, "the fixture must exercise at least one failing state"
    for state in landing_zone.states:
        if state.reserve_after_divert_percent is None:
            continue
        assert state.reserve_after_divert_percent == pytest.approx(
            state.reserve_after_divert_wh / deliverable_wh * 100.0
        )
        # No state may print a percentage above a threshold it just failed.
        assert state.reserve_ok is (
            state.reserve_after_divert_percent
            >= landing_zone.reserve_threshold_percent - 1e-9
        )


def test_landing_zone_threshold_percent_is_unchanged_without_derating() -> None:
    """Without derating the two denominators coincide, so nothing moves."""

    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.constraints.min_landing_reserve_percent = 25.0

    result = try_estimate_mission_distance_time(
        mission,
        make_vehicle(),
        landing_zones=[_point_zone("lz1", lat=52.0, lon=4.0)],
    )

    assert result.landing_zone is not None
    assert result.energy is not None
    assert result.energy.battery_capacity_wh == result.energy.deliverable_capacity_wh
    assert result.landing_zone.reserve_threshold_percent == pytest.approx(
        result.energy.reserve_threshold_percent
    )
