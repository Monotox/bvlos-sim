import math
from pathlib import Path
import re

import pytest

from bvlos_sim.adapters.checklist_markdown import render_checklist_markdown
from bvlos_sim.adapters.envelope import EnvelopeInputs, build_estimator_envelope
from bvlos_sim.adapters.io import InputDocument
from bvlos_sim.adapters.markdown import render_envelope_markdown
from bvlos_sim.estimator import (
    ConstantWindProvider,
    EstimationOptions,
    EnergyPowerSource,
    EstimateStatus,
    FailureCode,
    InvalidEstimatorInputError,
    LandingZone,
    LegPhase,
    WarningCode,
    WindVector,
    estimate_mission_distance_time,
    try_estimate_mission_distance_time,
)
from bvlos_sim.estimator.execution.context_builder import build_estimation_context
from bvlos_sim.estimator.execution.energy import (
    _MAX_LOAD_FACTOR_POWER_MULTIPLIER,
    descent_power_fallback_w,
    evaluate_energy_feasibility,
    sustained_bank_power_multiplier,
)
from bvlos_sim.estimator.execution.executors import execute_route_item
from bvlos_sim.estimator.math.atmosphere import isa_air_density_kgm3
from bvlos_sim.estimator.math.dubins import (
    geodesic_dubins_path_lengths,
    geodesic_dubins_path_to_point_m,
)
from bvlos_sim.estimator.environment.wind import TimedWindChange, TimeVaryingWindProvider
from pyproj import Geod
from bvlos_sim.schemas import MissionAction, RouteItem, VehicleProfile
from bvlos_sim.schemas.mission import MissionEstimation
from pydantic import ValidationError

from tests.helpers import (
    make_fw_vehicle,
    make_mission,
    make_vehicle,
    make_vehicle_payload,
)


def _point_zone(zone_id: str, *, lat: float, lon: float) -> LandingZone:
    return LandingZone.model_validate(
        {
            "id": zone_id,
            "altitude_amsl_m": 12.0,
            "geometry": {"points": [{"lat": lat, "lon": lon}]},
        }
    )


def _scaled_energy_vehicle(*, operating_mass_kg: float = 12.0) -> VehicleProfile:
    vehicle = make_vehicle()
    vehicle.mass.operating_mass_kg = operating_mass_kg
    vehicle.energy.reference_mass_kg = 10.0
    vehicle.energy.induced_power_mass_exponent = 2.0
    return vehicle


def _mission_with_intermediate_rth_breach(*, require_gate: bool = False):
    mission = make_mission()
    mission.constraints.min_landing_reserve_percent = 25.0
    mission.constraints.require_rth_reserve = require_gate
    mission.route = [
        RouteItem(
            id="far",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon + 0.05,
            altitude_m=120.0,
        ),
        RouteItem(
            id="near_far",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat + 0.001,
            lon=mission.planned_home.lon + 0.05,
            altitude_m=120.0,
        ),
    ]
    return mission


def _rth_gate_low_capacity_vehicle() -> VehicleProfile:
    vehicle = make_vehicle()
    # Sized so the mission itself still fits while the RTH leg from "far" does
    # not: the outbound leg climbs and cruises, so it costs far less than the
    # whole-leg climb power the estimator used to charge.
    vehicle.energy.battery_capacity_wh = 80.0
    return vehicle


def test_successful_estimate_includes_energy_breakdown_and_reserve() -> None:
    mission = make_mission()
    vehicle = make_vehicle()

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    assert result.energy.is_feasible is True
    assert len(result.energy.legs) == len(result.legs)
    assert result.energy.legs[0].power_source == EnergyPowerSource.CLIMB_POWER
    assert any(
        leg.power_source == EnergyPowerSource.HOVER_POWER
        for leg in result.energy.legs
        if leg.phase == LegPhase.LOITER_DWELL
    )
    assert math.isclose(
        result.energy.total_energy_wh,
        sum(leg.energy_wh for leg in result.energy.legs),
        rel_tol=1e-9,
    )
    assert result.energy.reserve_threshold_percent == (
        mission.constraints.min_landing_reserve_percent
    )
    assert math.isclose(
        result.energy.reserve_threshold_wh,
        vehicle.energy.battery_capacity_wh
        * result.energy.reserve_threshold_percent
        / 100.0,
        rel_tol=1e-9,
    )
    assert math.isclose(
        result.energy.usable_energy_wh,
        vehicle.energy.battery_capacity_wh - result.energy.reserve_threshold_wh,
        rel_tol=1e-9,
    )
    assert math.isclose(
        result.energy.reserve_at_landing_wh,
        vehicle.energy.battery_capacity_wh - result.energy.total_energy_wh,
        rel_tol=1e-9,
    )


def test_energy_reserve_below_threshold_returns_complete_infeasible_result() -> None:
    vehicle = make_vehicle()
    # The pack must hold the whole mission (57.9 Wh) and still land under the
    # 25% reserve floor, so this branch is reached rather than
    # INSUFFICIENT_ENERGY: total < capacity < total / (1 - 0.25).
    vehicle.energy.battery_capacity_wh = 65.0

    result = try_estimate_mission_distance_time(make_mission(), vehicle)

    assert result.status == EstimateStatus.INFEASIBLE
    assert result.failure is not None
    assert result.failure.code == FailureCode.RESERVE_BELOW_THRESHOLD
    assert result.totals_are_partial is False
    assert result.energy is not None
    assert result.energy.is_feasible is False
    assert len(result.energy.legs) == len(result.legs)
    assert result.energy.total_energy_wh <= result.energy.battery_capacity_wh
    assert result.energy.reserve_at_landing_wh < result.energy.reserve_threshold_wh


def test_vehicle_reserve_default_is_used_when_mission_has_no_override() -> None:
    mission = make_mission()
    mission.constraints.min_landing_reserve_percent = None
    vehicle = make_vehicle()
    vehicle.energy.reserve_percent_default = 30.0

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    assert result.energy.reserve_threshold_percent == 30.0
    assert result.energy.reserve_threshold_wh == 270.0


def test_energy_capacity_exhaustion_returns_insufficient_energy() -> None:
    vehicle = make_vehicle()
    vehicle.energy.battery_capacity_wh = 30.0

    result = try_estimate_mission_distance_time(make_mission(), vehicle)

    assert result.status == EstimateStatus.INFEASIBLE
    assert result.failure is not None
    assert result.failure.code == FailureCode.INSUFFICIENT_ENERGY
    assert result.totals_are_partial is False
    assert result.energy is not None
    assert result.energy.total_energy_wh > result.energy.battery_capacity_wh


def test_missing_hover_power_detected_before_per_leg_energy_evaluation() -> None:
    vehicle = make_vehicle()
    vehicle.energy = vehicle.energy.model_copy(update={"hover_power_w": None})

    with pytest.raises(InvalidEstimatorInputError) as exc_info:
        estimate_mission_distance_time(make_mission(), vehicle)

    error = exc_info.value
    assert error.failure.code == FailureCode.MISSING_ENERGY_MODEL
    assert "hover_power_w" in error.failure.message
    assert error.totals_are_partial is False
    assert error.energy is None
    assert len(error.partial_legs) > 0


def test_invalid_energy_policy_fails_after_kinematics_are_complete() -> None:
    mission = make_mission()
    mission.constraints.min_landing_reserve_percent = -1.0

    result = try_estimate_mission_distance_time(mission, make_vehicle())

    assert result.status == EstimateStatus.ERROR
    assert result.failure is not None
    assert result.failure.code == FailureCode.INVALID_ENERGY_POLICY
    assert result.totals_are_partial is False
    assert result.energy is None
    assert len(result.legs) > 0


def test_hover_capable_vehicle_without_hover_power_fails_before_kinematics() -> None:
    vehicle = make_vehicle()
    assert vehicle.capabilities.hover is True
    vehicle.energy = vehicle.energy.model_copy(update={"hover_power_w": None})

    result = try_estimate_mission_distance_time(make_mission(), vehicle)

    assert result.status == EstimateStatus.ERROR
    assert result.failure is not None
    assert result.failure.code == FailureCode.MISSING_ENERGY_MODEL
    assert "hover_power_w" in result.failure.message


def test_rth_reserve_timeline_feasible_for_all_legs() -> None:
    result = estimate_mission_distance_time(make_mission(), make_vehicle())

    assert result.energy is not None
    assert result.energy.rth_reserve_timeline is not None
    assert len(result.energy.rth_reserve_timeline) == len(result.legs)
    assert result.rth_is_feasible is True
    assert all(point.is_feasible for point in result.energy.rth_reserve_timeline)


def test_rth_distance_uses_dubins_path_from_leg_heading() -> None:
    mission = make_mission()
    mission.route = [
        RouteItem(
            id="east",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon + 0.01,
            altitude_m=120.0,
        )
    ]

    result = estimate_mission_distance_time(mission, make_vehicle())

    assert result.energy is not None
    assert result.energy.rth_reserve_timeline is not None
    point = result.energy.rth_reserve_timeline[0]
    geod = Geod(ellps="WGS84")
    _, _, geodesic_distance_m = geod.inv(
        result.legs[0].end_lon,
        result.legs[0].end_lat,
        mission.planned_home.lon,
        mission.planned_home.lat,
    )
    expected_distance_m = geodesic_dubins_path_to_point_m(
        geod,
        start_lat=result.legs[0].end_lat,
        start_lon=result.legs[0].end_lon,
        heading_deg=result.legs[0].ground_track_deg,
        target_lat=mission.planned_home.lat,
        target_lon=mission.planned_home.lon,
        turn_radius_m=make_vehicle().performance.turn_radius_m,
    )
    assert point.rth_distance_m == pytest.approx(expected_distance_m)
    assert point.rth_distance_m > geodesic_distance_m


def test_pure_vertical_waypoint_uses_climb_power() -> None:
    mission = make_mission()
    mission.route = [
        RouteItem(
            id="vertical",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon,
            altitude_m=220.0,
        )
    ]

    result = estimate_mission_distance_time(mission, make_vehicle())

    assert result.energy is not None
    leg = result.energy.legs[0]
    assert leg.power_source == EnergyPowerSource.CLIMB_POWER
    assert leg.power_w == pytest.approx(1500.0)
    assert leg.energy_wh == pytest.approx(30.5555555556)


def test_rtl_descent_uses_configured_descent_power() -> None:
    mission = make_mission()
    mission.route = [
        RouteItem(
            id="takeoff",
            action=MissionAction.VTOL_TAKEOFF,
            altitude_m=80.0,
        ),
        RouteItem(id="rtl", action=MissionAction.RTL),
    ]
    vehicle = make_vehicle()
    vehicle.energy.descent_power_w = 300.0

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    rtl_energy = next(
        leg for leg in result.energy.legs if leg.phase == LegPhase.RTL_TRANSIT
    )
    assert rtl_energy.power_source == EnergyPowerSource.DESCENT_POWER
    assert rtl_energy.power_w == pytest.approx(300.0)
    assert rtl_energy.energy_wh == pytest.approx(3.3333333333)


def test_rth_energy_includes_cruise_and_terminal_descent() -> None:
    mission = make_mission()
    mission.route = [
        RouteItem(
            id="east",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon + 0.01,
            altitude_m=120.0,
        )
    ]
    vehicle = make_vehicle()

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    assert result.energy.rth_reserve_timeline is not None
    point = result.energy.rth_reserve_timeline[0]
    lengths = geodesic_dubins_path_lengths(
        Geod(ellps="WGS84"),
        start_lat=result.legs[0].end_lat,
        start_lon=result.legs[0].end_lon,
        heading_deg=result.legs[0].ground_track_deg,
        target_lat=mission.planned_home.lat,
        target_lon=mission.planned_home.lon,
        turn_radius_m=vehicle.performance.turn_radius_m,
    )
    assert lengths.total_length_m == pytest.approx(point.rth_distance_m)
    # The entry arc is flown at a sustained bank at turn_radius_m, so it pays
    # the same load factor a mission TURN_ARC leg pays; the straight run does
    # not. Charging the whole path flat is what this test used to assert.
    tan_bank = mission.defaults.cruise_speed_mps**2 / (
        9.80665 * vehicle.performance.turn_radius_m
    )
    horizontal_energy_wh = (
        vehicle.energy.cruise_power_w
        * (
            lengths.straight_length_m
            + lengths.arc_length_m * (1.0 + tan_bank**2)
        )
        / mission.defaults.cruise_speed_mps
        / 3600.0
    )
    descent_distance_m = result.legs[0].end_alt_amsl_m - (
        mission.planned_home.altitude_amsl_m
    )
    # The fixture is a VTOL that declares no descent_power_w, so the terminal
    # descent is billed at hover power: it comes down on its lift rotors.
    descent_energy_wh = (
        vehicle.energy.hover_power_w
        * (descent_distance_m / vehicle.performance.descent_rate_mps)
        / 3600.0
    )
    assert point.rth_energy_wh == pytest.approx(
        horizontal_energy_wh + descent_energy_wh
    )


def test_vertical_only_rth_still_budgets_terminal_descent_energy() -> None:
    mission = make_mission()
    mission.route = [
        RouteItem(
            id="vertical",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon,
            altitude_m=120.0,
        )
    ]
    vehicle = make_vehicle()
    vehicle.energy.descent_power_w = 300.0

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    assert result.energy.rth_reserve_timeline is not None
    point = result.energy.rth_reserve_timeline[0]
    assert point.rth_distance_m == 0.0
    assert point.rth_energy_wh == pytest.approx(5.0)


def test_rth_reserve_can_fail_at_intermediate_leg_without_landing_failure() -> None:
    mission = _mission_with_intermediate_rth_breach()
    vehicle = _rth_gate_low_capacity_vehicle()

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    assert result.energy.is_feasible is True
    assert result.rth_is_feasible is False
    assert result.energy.rth_reserve_timeline is not None
    failed_points = [
        point for point in result.energy.rth_reserve_timeline if not point.is_feasible
    ]
    assert failed_points
    assert failed_points[0].route_item_id == "far"


def test_rth_reserve_gate_opt_out_keeps_advisory_success() -> None:
    mission = _mission_with_intermediate_rth_breach(require_gate=False)
    vehicle = _rth_gate_low_capacity_vehicle()

    result = try_estimate_mission_distance_time(mission, vehicle)

    assert result.status == EstimateStatus.SUCCESS
    assert result.failure is None
    assert result.energy is not None
    assert result.energy.is_feasible is True
    assert result.rth_is_feasible is False


def test_rth_reserve_gate_infeasible_uses_first_failing_leg() -> None:
    mission = _mission_with_intermediate_rth_breach(require_gate=True)
    vehicle = _rth_gate_low_capacity_vehicle()

    result = try_estimate_mission_distance_time(mission, vehicle)

    assert result.status == EstimateStatus.INFEASIBLE
    assert result.failure is not None
    assert result.failure.code == FailureCode.RTH_RESERVE_BELOW_THRESHOLD
    assert result.failure.leg_index == 0
    assert result.failure.route_item_index == 0
    assert result.failure.route_item_id == "far"
    assert result.failure.context["reserve_margin_wh"] < 0.0
    assert result.failure.context["reserve_threshold_wh"] == pytest.approx(20.0)
    assert result.totals_are_partial is False
    assert result.energy is not None
    assert result.energy.is_feasible is True
    assert result.rth_is_feasible is False
    assert result.metadata["require_rth_reserve"] is True


def test_rth_reserve_gate_feasible_allows_success() -> None:
    mission = make_mission()
    mission.constraints.require_rth_reserve = True
    mission.route = [
        RouteItem(
            id="home_hold",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon,
            altitude_m=80.0,
        )
    ]

    result = try_estimate_mission_distance_time(mission, make_vehicle())

    assert result.status == EstimateStatus.SUCCESS
    assert result.failure is None
    assert result.rth_is_feasible is True
    assert result.metadata["require_rth_reserve"] is True


def test_rth_reserve_failure_code_is_public_export() -> None:
    assert (
        FailureCode.RTH_RESERVE_BELOW_THRESHOLD.value == "RTH_RESERVE_BELOW_THRESHOLD"
    )


def test_rth_reserve_short_mission_is_feasible() -> None:
    mission = make_mission()
    mission.route = [
        RouteItem(
            id="home_hold",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon,
            altitude_m=80.0,
        )
    ]

    result = estimate_mission_distance_time(mission, make_vehicle())

    assert result.rth_is_feasible is True
    assert result.energy is not None
    assert result.energy.rth_reserve_timeline is not None
    assert result.energy.rth_reserve_timeline[0].rth_distance_m == 0.0
    assert result.energy.rth_reserve_timeline[0].is_feasible is True


def test_rth_reserve_timeline_is_none_when_home_is_missing() -> None:
    mission = make_mission()
    context = build_estimation_context(mission, make_vehicle())
    for route_item_index, item in enumerate(context.mission.route):
        execute_route_item(context, item, route_item_index=route_item_index)
    context.mission = mission.model_copy(update={"planned_home": None})

    evaluation = evaluate_energy_feasibility(context)

    assert evaluation.failure is None
    assert evaluation.energy is not None
    assert evaluation.energy.rth_reserve_timeline is None


def test_isa_air_density_matches_reference_values() -> None:
    assert math.isclose(isa_air_density_kgm3(0.0), 1.225, rel_tol=1e-3)
    assert math.isclose(isa_air_density_kgm3(1_000.0), 1.1116, rel_tol=1e-3)
    assert math.isclose(isa_air_density_kgm3(2_000.0), 1.0065, rel_tol=1e-3)
    assert isa_air_density_kgm3(1_000.0, temperature_offset_c=15.0) < (
        isa_air_density_kgm3(1_000.0)
    )


def test_default_energy_model_omits_power_scaling_fields() -> None:
    result = estimate_mission_distance_time(make_mission(), make_vehicle())

    assert result.energy is not None
    assert all(leg.mass_multiplier is None for leg in result.energy.legs)
    assert all(leg.density_multiplier is None for leg in result.energy.legs)
    assert "mass_multiplier" not in result.energy.legs[0].model_dump(mode="json")
    assert "density_multiplier" not in result.energy.legs[0].model_dump(mode="json")


def test_operating_mass_increases_induced_leg_energy() -> None:
    base_vehicle = _scaled_energy_vehicle(operating_mass_kg=10.0)
    heavy_vehicle = _scaled_energy_vehicle(operating_mass_kg=12.0)

    base = estimate_mission_distance_time(make_mission(), base_vehicle)
    heavy = estimate_mission_distance_time(make_mission(), heavy_vehicle)

    assert base.energy is not None
    assert heavy.energy is not None
    base_takeoff = base.energy.legs[0]
    heavy_takeoff = heavy.energy.legs[0]
    assert base_takeoff.power_source == EnergyPowerSource.CLIMB_POWER
    assert heavy_takeoff.mass_multiplier == pytest.approx(1.44)
    assert heavy_takeoff.energy_wh > base_takeoff.energy_wh


def test_lower_air_density_increases_power_at_altitude() -> None:
    low_mission = make_mission()
    high_mission = make_mission()
    high_mission.planned_home.altitude_amsl_m = 2_000.0
    vehicle = make_vehicle()
    vehicle.energy.reference_density_kgm3 = isa_air_density_kgm3(0.0)

    low = estimate_mission_distance_time(low_mission, vehicle)
    high = estimate_mission_distance_time(high_mission, vehicle)

    assert low.energy is not None
    assert high.energy is not None
    assert high.energy.total_energy_wh > low.energy.total_energy_wh
    assert high.energy.legs[0].density_multiplier is not None
    assert high.energy.legs[0].density_multiplier > 1.0


def test_usable_capacity_fraction_derates_usable_energy_not_reserve_threshold() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    vehicle.energy = vehicle.energy.model_copy(
        update={"usable_capacity_fraction": 0.8}
    )

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    assert result.energy.reserve_threshold_wh == pytest.approx(225.0)
    assert result.energy.usable_energy_wh == pytest.approx(495.0)


@pytest.mark.parametrize("fraction", [0.5, 0.8, 0.95])
def test_a_declared_derating_actually_changes_the_budget(fraction: float) -> None:
    """The whole point of ticket 110: declaring derating used to do nothing.

    `usable_capacity_curve` was read only at soc=1.0 and the schema forced the
    fraction non-decreasing in soc, so soc=1.0 was the curve's maximum and every
    physically natural sag curve returned the un-derated answer. An operator
    modelling voltage sag got the same number as one who modelled nothing.
    """
    vehicle = make_vehicle()
    vehicle.energy = vehicle.energy.model_copy(
        update={"usable_capacity_fraction": fraction}
    )

    baseline = estimate_mission_distance_time(make_mission(), make_vehicle())
    derated = estimate_mission_distance_time(make_mission(), vehicle)

    assert derated.energy.deliverable_capacity_wh == pytest.approx(
        baseline.energy.battery_capacity_wh * fraction
    )
    assert derated.energy.usable_energy_wh < baseline.energy.usable_energy_wh


def test_the_replaced_capacity_curve_is_rejected_by_name() -> None:
    """A silently ignored field is worse than one that does not exist."""
    payload = make_vehicle_payload()
    payload["energy"]["usable_capacity_curve"] = [
        {"soc": 0.0, "usable_fraction": 0.85},
        {"soc": 1.0, "usable_fraction": 1.0},
    ]

    with pytest.raises(ValidationError, match="usable_capacity_fraction"):
        VehicleProfile.model_validate(payload)


def _derated_pack_mission_and_vehicle(
    *,
    battery_capacity_wh: float,
    usable_fraction: float = 0.70,
):
    """A one-leg mission on a pack whose usable-capacity fraction derates it."""

    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.constraints.min_distance_to_landing_zone_m = None
    mission.route = [
        RouteItem(
            id="far",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon + 0.07,
            altitude_m=120.0,
        )
    ]
    vehicle = make_vehicle()
    vehicle.energy = vehicle.energy.model_copy(
        update={
            "battery_capacity_wh": battery_capacity_wh,
            "usable_capacity_fraction": usable_fraction,
        }
    )
    return mission, vehicle


def test_reserve_at_landing_is_budgeted_against_the_deliverable_capacity() -> None:
    """The reported reserve must use the same budget feasibility is judged on.

    reserve_at_landing_wh subtracted the mission from the *nameplate* capacity
    while every other contingency margin — the RTH timeline, divert and the
    resource path — budgets against the derated deliverable capacity, so
    declaring a usable-capacity derating tightened the gate without moving the
    number the operator reads.
    """

    mission, vehicle = _derated_pack_mission_and_vehicle(battery_capacity_wh=900.0)

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    energy = result.energy
    deliverable_capacity_wh = 900.0 * 0.70
    assert energy.deliverable_capacity_wh == pytest.approx(deliverable_capacity_wh)
    assert energy.reserve_at_landing_wh == pytest.approx(
        deliverable_capacity_wh - energy.total_energy_wh
    )
    assert energy.reserve_at_landing_percent == pytest.approx(
        energy.reserve_at_landing_wh / deliverable_capacity_wh * 100.0
    )


def test_infeasible_derated_mission_reports_a_reserve_below_its_threshold() -> None:
    """The checklist's reserve line must not contradict the verdict beside it.

    A nameplate-based reserve against a derated feasibility gate printed, for
    405.06 Wh drawn from a 900 Wh pack on a flat 0.70 curve with a 25 %
    threshold: "FAIL reserve 269.94 Wh below threshold (494.94 Wh at landing,
    225.00 Wh threshold)" — a landing figure 269.94 Wh *above* the threshold
    it was declared to be below. The verdict was right and all three numbers
    were wrong.
    """

    mission, vehicle = _derated_pack_mission_and_vehicle(battery_capacity_wh=80.0)

    result = try_estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    energy = result.energy
    assert energy.is_feasible is False
    assert energy.total_energy_wh <= energy.battery_capacity_wh
    assert energy.reserve_at_landing_wh < energy.reserve_threshold_wh
    # The derating, not the route, is what removed the margin, and the failure
    # code still says so rather than collapsing into the reserve shortfall.
    assert result.failure is not None
    assert result.failure.code == FailureCode.INSUFFICIENT_ENERGY


def test_checklist_energy_row_margin_matches_the_figures_it_prints() -> None:
    """The rendered card is where the contradiction was visible to an operator.

    "reserve X Wh below threshold (Y Wh at landing, Z Wh threshold)" is only
    coherent when Y is below Z by X. A nameplate-based landing figure against
    a derated verdict broke all three at once.
    """

    mission, vehicle = _derated_pack_mission_and_vehicle(battery_capacity_wh=80.0)
    result = try_estimate_mission_distance_time(mission, vehicle)
    fake_doc = InputDocument(
        path=Path("/fake/input.yaml"), format="yaml", sha256="0" * 64
    )
    envelope = build_estimator_envelope(
        result=result,
        inputs=EnvelopeInputs(mission=fake_doc, vehicle=fake_doc),
    )

    output = render_checklist_markdown(envelope)

    assert result.energy is not None
    shortfall_wh = (
        result.energy.reserve_threshold_wh - result.energy.reserve_at_landing_wh
    )
    assert shortfall_wh > 0.0
    assert (
        f"reserve {shortfall_wh:.2f} Wh below threshold "
        f"({result.energy.reserve_at_landing_wh:.2f} Wh at landing, "
        f"{result.energy.reserve_threshold_wh:.2f} Wh threshold)"
    ) in output


def _long_descending_leg_mission():
    """A leg that covers ground while losing one metre of altitude."""

    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.route = [
        RouteItem(
            id="climb",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon,
            altitude_m=120.0,
        ),
        RouteItem(
            id="far",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon + 0.1464,
            altitude_m=119.0,
        ),
    ]
    return mission


def test_descent_power_cannot_lower_energy_of_a_mostly_horizontal_leg() -> None:
    """Characterising the descent must never buy endurance.

    A 10 km leg that ends one metre lower is horizontal flight with a few
    seconds of descent in it. Charging the whole leg at descent power made
    supplying descent_power_w reduce total energy by a third and flipped
    INFEASIBLE to FEASIBLE on identical inputs.
    """

    mission = _long_descending_leg_mission()
    without_descent = make_vehicle()
    with_descent = make_vehicle()
    with_descent.energy.descent_power_w = 250.0
    assert with_descent.energy.descent_power_w < with_descent.energy.cruise_power_w

    baseline = estimate_mission_distance_time(mission, without_descent)
    characterised = estimate_mission_distance_time(mission, with_descent)

    assert baseline.energy is not None and characterised.energy is not None
    # The descent is real, so a small reduction is expected; a whole-leg
    # rebilling would cut roughly a third of the mission energy.
    assert characterised.energy.total_energy_wh <= baseline.energy.total_energy_wh
    assert characterised.energy.total_energy_wh > baseline.energy.total_energy_wh * 0.99


def test_mixed_leg_power_is_the_time_weighted_blend_of_its_phases() -> None:
    mission = _long_descending_leg_mission()
    vehicle = make_vehicle()
    vehicle.energy.descent_power_w = 250.0

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    mixed = [
        (leg, energy)
        for leg, energy in zip(result.legs, result.energy.legs)
        if leg.route_item_id == "far"
    ]
    assert mixed
    leg, energy = mixed[0]
    assert leg.horizontal_distance_m > 1_000.0
    profile = leg.timing_profile
    assert profile is not None
    vertical_time_s = profile.vertical_time_s
    horizontal_time_s = leg.time_s - vertical_time_s
    assert horizontal_time_s > vertical_time_s
    expected_power_w = (
        vehicle.energy.descent_power_w * vertical_time_s
        + vehicle.energy.cruise_power_w * horizontal_time_s
    ) / leg.time_s
    assert energy.power_w == pytest.approx(expected_power_w)


def test_usable_capacity_fraction_derates_rth_reserve_margins() -> None:
    """A declared derating curve must reach the contingency budget too.

    The curve used to gate the mission total only, leaving every RTH margin
    computed against the nameplate pack.
    """

    nameplate = make_vehicle()
    nameplate.energy.battery_capacity_wh = 150.0
    baseline = try_estimate_mission_distance_time(
        _mission_with_intermediate_rth_breach(require_gate=True), nameplate
    )
    assert baseline.status == EstimateStatus.SUCCESS
    assert baseline.rth_is_feasible is True

    derated_vehicle = make_vehicle()
    derated_vehicle.energy.battery_capacity_wh = 150.0
    derated_vehicle.energy = derated_vehicle.energy.model_copy(
        update={"usable_capacity_fraction": 0.55}
    )
    derated = try_estimate_mission_distance_time(
        _mission_with_intermediate_rth_breach(require_gate=True), derated_vehicle
    )

    assert derated.status == EstimateStatus.INFEASIBLE
    assert derated.failure is not None
    assert derated.failure.code == FailureCode.RTH_RESERVE_BELOW_THRESHOLD
    # The mission itself still fits: only the contingency budget moved.
    assert derated.energy is not None and derated.energy.is_feasible is True
    assert derated.energy.rth_reserve_timeline is not None
    assert any(not point.is_feasible for point in derated.energy.rth_reserve_timeline)


def test_missing_energy_reference_conditions_warns() -> None:
    vehicle = make_vehicle()
    vehicle.mass.operating_mass_kg = 11.0

    result = estimate_mission_distance_time(make_mission(), vehicle)

    assert any(
        warning.code == WarningCode.ENERGY_REFERENCE_CONDITIONS_MISSING
        for warning in result.warnings
    )


def _reference_conditions_warnings(result) -> list:
    return [
        warning
        for warning in result.warnings
        if warning.code == WarningCode.ENERGY_REFERENCE_CONDITIONS_MISSING
    ]


def _high_altitude_mission(*, home_altitude_amsl_m: float = 1500.0):
    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.constraints.min_distance_to_landing_zone_m = None
    mission.planned_home.altitude_amsl_m = home_altitude_amsl_m
    mission.route = [
        RouteItem(
            id="ridge",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon + 0.01,
            altitude_m=120.0,
        )
    ]
    return mission


def test_high_altitude_mission_without_a_reference_density_warns() -> None:
    """The profiles the omission mis-scales worst used to be the silent ones.

    The check returned early unless the profile declared operating_mass_kg,
    which no shipped profile does, so no shipped profile could ever warn — and
    without reference_density_kgm3 the density multiplier is None and altitude
    has no effect on power at all. Measured on the pipeline demo route flown
    from a 2500 m AMSL home with the shipped quadplane profile: 45.394 Wh,
    against 52.935 Wh once reference_density_kgm3: 1.225 is declared.
    """

    vehicle = make_vehicle()
    assert vehicle.mass.operating_mass_kg is None
    assert vehicle.energy.reference_density_kgm3 is None

    result = estimate_mission_distance_time(_high_altitude_mission(), vehicle)

    warnings = _reference_conditions_warnings(result)
    assert len(warnings) == 1
    assert "vehicle.energy.reference_density_kgm3" in warnings[0].message


def test_sea_level_mission_without_a_reference_density_stays_quiet() -> None:
    """Below the trigger the unapplied correction is not worth a GO block."""

    result = estimate_mission_distance_time(make_mission(), make_vehicle())

    assert _reference_conditions_warnings(result) == []


def test_high_altitude_mission_with_a_reference_density_stays_quiet() -> None:
    vehicle = make_vehicle()
    vehicle.energy.reference_density_kgm3 = 1.225

    result = estimate_mission_distance_time(_high_altitude_mission(), vehicle)

    assert _reference_conditions_warnings(result) == []


def test_declaring_a_reference_density_changes_high_altitude_energy() -> None:
    """The warning has to track a correction that actually moves the answer."""

    mission = _high_altitude_mission(home_altitude_amsl_m=2500.0)
    scaled_vehicle = make_vehicle()
    scaled_vehicle.energy.reference_density_kgm3 = 1.225

    unscaled = estimate_mission_distance_time(mission, make_vehicle())
    scaled = estimate_mission_distance_time(mission, scaled_vehicle)

    assert unscaled.energy is not None
    assert scaled.energy is not None
    # Above the 10 % trigger the check keys on; measured 13.5 % on this route,
    # whose short climb is costed at the gentler inverse-square-root factor.
    assert scaled.energy.total_energy_wh > unscaled.energy.total_energy_wh * 1.10


def test_rth_energy_uses_adjusted_cruise_power() -> None:
    mission = make_mission()
    mission.route = [
        RouteItem(
            id="east",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon + 0.01,
            altitude_m=120.0,
        )
    ]

    base = estimate_mission_distance_time(mission, make_vehicle())
    scaled = estimate_mission_distance_time(mission, _scaled_energy_vehicle())

    assert base.energy is not None
    assert scaled.energy is not None
    assert base.energy.rth_reserve_timeline is not None
    assert scaled.energy.rth_reserve_timeline is not None
    assert (
        scaled.energy.rth_reserve_timeline[0].rth_energy_wh
        > base.energy.rth_reserve_timeline[0].rth_energy_wh
    )


def test_landing_zone_divert_energy_uses_adjusted_cruise_power() -> None:
    mission = make_mission()
    mission.route = [mission.route[0]]
    mission.constraints.min_distance_to_landing_zone_m = 10_000.0
    zone = _point_zone("distant_lz", lat=52.045, lon=4.0)

    base = estimate_mission_distance_time(
        mission,
        make_vehicle(),
        landing_zones=[zone],
    )
    scaled = estimate_mission_distance_time(
        mission,
        _scaled_energy_vehicle(),
        landing_zones=[zone],
    )

    assert base.landing_zone is not None
    assert scaled.landing_zone is not None
    assert base.landing_zone.states[0].divert_energy_wh is not None
    assert scaled.landing_zone.states[0].divert_energy_wh is not None
    assert (
        scaled.landing_zone.states[0].divert_energy_wh
        > base.landing_zone.states[0].divert_energy_wh
    )


def test_markdown_report_includes_energy_power_factors() -> None:
    result = estimate_mission_distance_time(
        make_mission(),
        _scaled_energy_vehicle(),
    )
    fake_doc = InputDocument(
        path=Path("/fake/input.yaml"), format="yaml", sha256="0" * 64
    )
    envelope = build_estimator_envelope(
        result=result,
        inputs=EnvelopeInputs(mission=fake_doc, vehicle=fake_doc),
    )

    output = render_envelope_markdown(envelope)

    assert "| Leg | ID | Mass factor | Density factor |" in output


def test_induced_phase_density_scaling_uses_inverse_square_root() -> None:
    mission = make_mission()
    mission.route = [
        RouteItem(
            id="vertical",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon,
            altitude_m=220.0,
        )
    ]
    vehicle = make_vehicle()
    midpoint_altitude_m = mission.planned_home.altitude_amsl_m + 110.0
    vehicle.energy.reference_density_kgm3 = 2.0 * isa_air_density_kgm3(
        midpoint_altitude_m
    )

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    climb = result.energy.legs[0]
    assert climb.power_source == EnergyPowerSource.CLIMB_POWER
    assert climb.density_multiplier == pytest.approx(math.sqrt(2.0))


def _single_eastbound_waypoint_mission():
    mission = make_mission()
    mission.constraints.max_wind_mps = None
    mission.constraints.require_rth_reserve = False
    mission.route = [
        RouteItem(
            id="east",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon + 0.01,
            altitude_m=120.0,
        )
    ]
    return mission


class _NorthernWindProvider:
    def wind_at(
        self,
        *,
        lat: float,
        lon: float,
        altitude_amsl_m: float,
        elapsed_time_s: float,
    ) -> WindVector:
        del lon, altitude_amsl_m, elapsed_time_s
        # Keep the nearly constant-latitude outbound route calm while loading
        # the materially north-going initial RTH turn.
        return WindVector(
            wind_east_mps=0.0,
            wind_north_mps=12.0 if lat > 52.00001 else 0.0,
        )


def test_rth_energy_integrates_headwind_along_dubins_return_path() -> None:
    mission = _single_eastbound_waypoint_mission()
    calm_vehicle = make_vehicle()
    windy_vehicle = make_vehicle()
    calm_vehicle.performance.max_crab_angle_deg = 89.0
    windy_vehicle.performance.max_crab_angle_deg = 89.0
    calm = estimate_mission_distance_time(
        mission,
        calm_vehicle,
        wind_provider=ConstantWindProvider(0.0, 0.0),
    )
    windy = estimate_mission_distance_time(
        mission,
        windy_vehicle,
        wind_provider=ConstantWindProvider(15.0, 0.0),
    )

    assert calm.energy is not None and calm.energy.rth_reserve_timeline is not None
    assert windy.energy is not None and windy.energy.rth_reserve_timeline is not None
    calm_rth = calm.energy.rth_reserve_timeline[0]
    windy_rth = windy.energy.rth_reserve_timeline[0]
    assert windy_rth.rth_distance_m == pytest.approx(calm_rth.rth_distance_m)
    # VTOL fixture with no descent_power_w: the terminal descent is billed at
    # hover power. It is wind-independent, so subtracting it isolates the
    # horizontal component this test is actually about.
    descent_energy_wh = (
        calm_vehicle.energy.hover_power_w
        * (
            (calm.legs[0].end_alt_amsl_m - mission.planned_home.altitude_amsl_m)
            / calm_vehicle.performance.descent_rate_mps
        )
        / 3600.0
    )
    assert (
        windy_rth.rth_energy_wh - descent_energy_wh
        > (calm_rth.rth_energy_wh - descent_energy_wh) * 4.5
    )


def test_rth_integrates_time_varying_wind_change_during_return() -> None:
    mission = _single_eastbound_waypoint_mission()
    vehicle = make_vehicle()
    vehicle.performance.turn_radius_m = None
    vehicle.performance.max_crab_angle_deg = 89.0
    calm = estimate_mission_distance_time(
        mission,
        vehicle,
        wind_provider=ConstantWindProvider(0.0, 0.0),
    )
    change_time_s = calm.legs[0].time_s + 5.0
    provider = TimeVaryingWindProvider(
        ConstantWindProvider(0.0, 0.0),
        [
            TimedWindChange(
                effective_elapsed_time_s=change_time_s,
                provider=ConstantWindProvider(15.0, 0.0),
            )
        ],
    )

    changed = estimate_mission_distance_time(
        mission,
        vehicle,
        wind_provider=provider,
    )

    assert calm.energy is not None and calm.energy.rth_reserve_timeline is not None
    assert (
        changed.energy is not None and changed.energy.rth_reserve_timeline is not None
    )
    # The terminal descent is wind-independent and, for this VTOL fixture, is
    # billed at hover power. Comparing totals would let that shared constant
    # dilute the ratio, so isolate the horizontal component under test.
    descent_energy_wh = (
        vehicle.energy.hover_power_w
        * (
            (calm.legs[0].end_alt_amsl_m - mission.planned_home.altitude_amsl_m)
            / vehicle.performance.descent_rate_mps
        )
        / 3600.0
    )
    assert (
        changed.energy.rth_reserve_timeline[0].rth_energy_wh - descent_energy_wh
        > (calm.energy.rth_reserve_timeline[0].rth_energy_wh - descent_energy_wh) * 2.0
    )


def test_rth_fails_closed_when_headwind_makes_return_segment_impossible() -> None:
    vehicle = make_vehicle()
    vehicle.performance.max_crab_angle_deg = 89.0
    result = try_estimate_mission_distance_time(
        _single_eastbound_waypoint_mission(),
        vehicle,
        wind_provider=ConstantWindProvider(18.0, 0.0),
    )

    assert result.status == EstimateStatus.INFEASIBLE
    assert result.failure is not None
    # A headwind above TAS is now rejected by solve_wind_triangle itself
    # rather than surfacing as a negative groundspeed the caller re-checks,
    # so the segment reports no triangle solution instead.
    assert result.failure.code in {
        FailureCode.WIND_TRIANGLE_NO_SOLUTION,
        FailureCode.GROUNDSPEED_BELOW_MIN,
    }
    assert result.failure.context["segment_index"] > 0


def test_rth_checks_crosswind_on_initial_dubins_turn() -> None:
    mission = _single_eastbound_waypoint_mission()
    vehicle = make_vehicle()
    vehicle.performance.max_crab_angle_deg = 20.0

    result = try_estimate_mission_distance_time(
        mission,
        vehicle,
        wind_provider=_NorthernWindProvider(),
    )

    assert result.status == EstimateStatus.INFEASIBLE
    assert result.failure is not None
    assert result.failure.code == FailureCode.CRAB_ANGLE_LIMIT_EXCEEDED
    assert result.failure.context["segment_index"] == 0


def test_rth_aborts_when_return_groundspeed_falls_below_the_minimum() -> None:
    """The RTH min-groundspeed gate must fire between zero and the minimum.

    Deleting the check left the suite green: only the non-positive-groundspeed
    case was covered, so a return leg crawling at 2 m/s into a 16 m/s headwind
    was accepted as a valid contingency.
    """

    mission = make_mission()
    mission.constraints.max_wind_mps = None
    mission.constraints.require_rth_reserve = False
    mission.route = [
        RouteItem(
            id="east",
            action=MissionAction.WAYPOINT,
            lat=52.0,
            lon=4.01,
            altitude_m=120.0,
        )
    ]
    vehicle = make_vehicle()
    vehicle.performance.max_crab_angle_deg = 89.0

    result = try_estimate_mission_distance_time(
        mission, vehicle, wind_provider=ConstantWindProvider(16.0, 0.0)
    )

    assert result.status == EstimateStatus.INFEASIBLE
    assert result.failure is not None
    assert result.failure.code == FailureCode.GROUNDSPEED_BELOW_MIN
    groundspeed_mps = result.failure.context["groundspeed_mps"]
    minimum_mps = result.failure.context["min_groundspeed_mps"]
    # Strictly positive, so this is the below-minimum gate and not the
    # non-positive-groundspeed one.
    assert 0.0 < groundspeed_mps < minimum_mps


def test_cruise_mass_exponent_is_configurable() -> None:
    """The hover exponent does not apply in forward flight.

    Transit power scaled by a hardcoded 0.5, so induced_power_mass_exponent
    had no effect on cruise and there was no way to set the forward-flight
    exponent at all.
    """

    def transit_multiplier(exponent: float) -> float:
        vehicle = make_vehicle()
        vehicle.mass.operating_mass_kg = 12.0
        vehicle.energy.reference_mass_kg = 8.0
        vehicle.energy.cruise_power_mass_exponent = exponent
        result = estimate_mission_distance_time(make_mission(), vehicle)
        assert result.energy is not None
        leg = next(
            energy
            for energy in result.energy.legs
            if energy.power_source == EnergyPowerSource.CRUISE_POWER
        )
        assert leg.mass_multiplier is not None
        return leg.mass_multiplier

    # (12/8) ** exponent
    assert transit_multiplier(0.5) == pytest.approx(1.5**0.5)
    assert transit_multiplier(1.1) == pytest.approx(1.5**1.1)
    assert transit_multiplier(1.1) > transit_multiplier(0.5)


# --- reserve threshold boundary -------------------------------------------
#
# Mutation testing showed the landing reserve requirement could be halved
# (`* 0.5`) with all 1834 tests still green: the only infeasible-reserve test
# used a ~100% overshoot, so nothing constrained the predicate anywhere near the
# limit it enforces. These tests pin the boundary itself, at both enforcement
# sites, so a threshold that drifts in the permissive direction fails here.


def _reserve_boundary_capacity_wh() -> tuple[float, float]:
    """Capacity at which landing reserve exactly equals the required threshold.

    reserve = capacity - used and threshold = capacity * pct/100, so the two meet
    at capacity = used / (1 - pct/100).
    """
    vehicle = make_vehicle()
    vehicle.energy.battery_capacity_wh = 100_000.0
    result = try_estimate_mission_distance_time(make_mission(), vehicle)
    assert result.energy is not None
    used_wh = result.energy.total_energy_wh
    threshold_percent = result.energy.reserve_threshold_percent
    return used_wh / (1.0 - threshold_percent / 100.0), threshold_percent


def _energy_at_capacity(capacity_wh: float):
    vehicle = make_vehicle()
    vehicle.energy.battery_capacity_wh = capacity_wh
    return try_estimate_mission_distance_time(make_mission(), vehicle)


def test_reserve_at_the_solved_boundary_equals_the_threshold() -> None:
    """The solved capacity puts landing reserve exactly on the requirement.

    Feasibility is deliberately not asserted at this point. With reserve and
    threshold equal, the verdict turns on the RTH margin, which lands within one
    unit in the last place of zero and takes its sign from the order the leg
    energies happen to be summed in — it came out at -1.8e-15 Wh on macOS and at
    zero on Linux. The tests either side of the boundary carry real margin and
    are what pin the predicate.
    """
    capacity_wh, _ = _reserve_boundary_capacity_wh()
    result = _energy_at_capacity(capacity_wh)

    assert result.energy is not None
    assert result.energy.reserve_at_landing_wh == pytest.approx(
        result.energy.reserve_threshold_wh
    )


def test_reserve_just_above_threshold_is_feasible() -> None:
    capacity_wh, _ = _reserve_boundary_capacity_wh()
    result = _energy_at_capacity(capacity_wh * 1.001)

    assert result.energy is not None
    assert result.energy.is_feasible is True
    assert result.energy.reserve_at_landing_wh > result.energy.reserve_threshold_wh


def test_reserve_just_below_threshold_is_infeasible() -> None:
    """One tenth of a percent under the requirement must already fail.

    A reserve requirement quietly scaled down (0.9x, 0.5x) still passes every
    far-from-boundary test; it cannot pass this one.
    """
    capacity_wh, _ = _reserve_boundary_capacity_wh()
    result = _energy_at_capacity(capacity_wh * 0.999)

    assert result.energy is not None
    assert result.energy.is_feasible is False
    assert result.energy.reserve_at_landing_wh < result.energy.reserve_threshold_wh


def test_reserve_just_below_threshold_reports_the_reserve_failure() -> None:
    """The second enforcement site must agree with the feasibility predicate."""
    capacity_wh, _ = _reserve_boundary_capacity_wh()
    result = _energy_at_capacity(capacity_wh * 0.999)

    assert result.failure is not None
    assert result.failure.code is FailureCode.RESERVE_BELOW_THRESHOLD


def test_seconds_per_hour_is_defined_once_across_the_estimator() -> None:
    """One conversion, one constant, or the copies drift apart unnoticed.

    energy.py and divert.py each carried their own SECONDS_PER_HOUR and
    resource_link.py inlined "/ 3600.0" twice — four copies of the same
    watt-second to watt-hour conversion. Mutating energy.py's copy broke
    seventeen tests and mutating divert.py's broke none, which is exactly what
    an undetected divergence between copies looks like.
    """

    estimator_root = Path(__file__).resolve().parents[1] / "bvlos_sim" / "estimator"
    shared_constants = estimator_root / "core" / "constants.py"
    literal = re.compile(r"(?<![\w.])3_?600(?:\.\d+)?(?![\w.])")
    sources = {
        path: path.read_text(encoding="utf-8")
        for path in sorted(estimator_root.rglob("*.py"))
        if path != shared_constants
    }
    offenders = {
        str(path.relative_to(estimator_root)): literal.findall(source)
        for path, source in sources.items()
        if literal.search(source)
    }

    assert not offenders, (
        "seconds-per-hour is spelled out instead of imported from "
        f"bvlos_sim.estimator.core.constants in: {offenders}"
    )


def test_a_pack_declared_to_deliver_nothing_fails_closed_instead_of_dividing() -> None:
    """usable_fraction is allowed to be zero, and the report must survive it.

    Budgeting the landing reserve against the deliverable capacity means
    dividing by it. The nameplate denominator used to absorb a fully derated
    pack; a bare division would turn a schema-valid profile into an unhandled
    ZeroDivisionError and an "unexpected internal error" exit.
    """

    mission, vehicle = _derated_pack_mission_and_vehicle(
        battery_capacity_wh=900.0,
        usable_fraction=0.0,
    )

    result = try_estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    assert result.energy.is_feasible is False
    assert result.energy.reserve_at_landing_wh < 0.0
    assert result.energy.reserve_at_landing_percent == 0.0


def test_omitted_descent_power_is_billed_at_hover_not_cruise() -> None:
    """A VTOL descends on its lift rotors, so cruise was the wrong fallback.

    cruise_power_w is the cheapest number in the profile and descent is one of
    the most expensive phases, so the omission was optimistic in the direction
    that matters: on the shipped reference profile it understated worst-case
    RTH energy by 37%. No shipped vehicle declares descent_power_w and the
    reference calibration reports it as unfittable, so this fallback is the
    path that actually runs.
    """
    vehicle = make_vehicle()
    assert vehicle.energy.descent_power_w is None
    assert vehicle.energy.hover_power_w > vehicle.energy.cruise_power_w

    result = estimate_mission_distance_time(make_mission(), vehicle)

    descending = [
        leg
        for leg, energy_leg in zip(result.legs, result.energy.legs)
        if leg.vertical_delta_m < 0.0
    ]
    assert descending, "fixture must contain a descending leg"
    powers = {
        energy_leg.power_w
        for leg, energy_leg in zip(result.legs, result.energy.legs)
        if leg.vertical_delta_m < 0.0
    }
    assert powers == {vehicle.energy.hover_power_w}
    assert WarningCode.HOVER_POWER_USED_AS_DESCENT_POWER in {
        warning.code for warning in result.warnings
    }


def test_declared_descent_power_wins_and_silences_the_warning() -> None:
    """Declaring the measured value is the way out of the substitution."""
    vehicle = make_vehicle()
    vehicle.energy = vehicle.energy.model_copy(update={"descent_power_w": 700.0})

    result = estimate_mission_distance_time(make_mission(), vehicle)

    powers = {
        energy_leg.power_w
        for leg, energy_leg in zip(result.legs, result.energy.legs)
        if leg.vertical_delta_m < 0.0
    }
    assert powers == {700.0}
    assert WarningCode.HOVER_POWER_USED_AS_DESCENT_POWER not in {
        warning.code for warning in result.warnings
    }


def test_fixed_wing_descent_still_falls_back_to_cruise() -> None:
    """A wing genuinely descends at or below cruise power, so cruise is right.

    The hover substitution must not leak onto vehicles that cannot hover:
    cruise is already conservative for them.
    """
    energy = make_vehicle().energy

    assert (
        descent_power_fallback_w(energy, hover_capable=False) == energy.cruise_power_w
    )
    assert descent_power_fallback_w(energy, hover_capable=True) == energy.hover_power_w


def _mission_at_isa_offset(offset_c: float) -> object:
    mission = make_mission()
    mission.estimation = MissionEstimation(isa_temperature_offset_c=offset_c)
    return mission


def test_isa_temperature_offset_scales_the_energy_budget() -> None:
    """isa_air_density_kgm3 accepted a temperature offset that nothing passed.

    Every density correction in the estimator assumed a standard day, so a
    summer mission was costed as though it were flying in spring. Warm air is
    less dense and less dense air costs more power, so the omission was
    optimistic in exactly the direction that matters.
    """
    vehicle = make_vehicle()
    vehicle.energy.reference_density_kgm3 = 1.225

    standard = estimate_mission_distance_time(_mission_at_isa_offset(0.0), vehicle)
    hot = estimate_mission_distance_time(_mission_at_isa_offset(25.0), vehicle)
    cold = estimate_mission_distance_time(_mission_at_isa_offset(-25.0), vehicle)

    assert hot.energy.total_energy_wh > standard.energy.total_energy_wh
    assert cold.energy.total_energy_wh < standard.energy.total_energy_wh


def test_the_default_isa_offset_is_a_standard_day() -> None:
    """Omitting the field must not silently change any existing estimate."""
    vehicle = make_vehicle()
    vehicle.energy.reference_density_kgm3 = 1.225

    without_block = estimate_mission_distance_time(make_mission(), vehicle)
    explicit_zero = estimate_mission_distance_time(
        _mission_at_isa_offset(0.0), vehicle
    )

    assert without_block.energy.total_energy_wh == pytest.approx(
        explicit_zero.energy.total_energy_wh
    )


def test_isa_offset_does_nothing_without_a_reference_density() -> None:
    """Density scaling is gated on the profile declaring what it was calibrated at.

    Without reference_density_kgm3 there is no ratio to form, and inventing one
    would silently rescale every existing profile.
    """
    vehicle = make_vehicle()
    assert vehicle.energy.reference_density_kgm3 is None

    standard = estimate_mission_distance_time(_mission_at_isa_offset(0.0), vehicle)
    hot = estimate_mission_distance_time(_mission_at_isa_offset(25.0), vehicle)

    assert hot.energy.total_energy_wh == pytest.approx(
        standard.energy.total_energy_wh
    )


def test_reserve_percentages_printed_together_share_one_denominator() -> None:
    """The two percentages on the card must not disagree with the verdict.

    reserve_threshold_percent is a percentage of the nameplate capacity and
    reserve_at_landing_percent is a percentage of the deliverable capacity, so
    a derated pack printed them against different denominators. A 92 Wh pack
    at usable_capacity_fraction 0.70 with a 25 % reserve reported "Reserve
    threshold percent: 25.00 / Reserve at landing percent: 30.05" — the
    landing figure reading 5.05 points clear of the bar — while the verdict
    was is_feasible=False on a 19.35 Wh reserve against a 23.00 Wh threshold.
    """

    mission, vehicle = _derated_pack_mission_and_vehicle(battery_capacity_wh=92.0)

    result = try_estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    energy = result.energy
    assert energy.is_feasible is False
    assert energy.reserve_at_landing_wh < energy.reserve_threshold_wh
    # The Wh gate is unmoved: the threshold is still a share of the nameplate.
    assert energy.reserve_threshold_wh == pytest.approx(
        92.0 * energy.reserve_threshold_percent / 100.0
    )
    threshold_percent_of_deliverable = (
        energy.reserve_threshold_wh / energy.deliverable_capacity_wh * 100.0
    )
    assert energy.reserve_at_landing_percent < threshold_percent_of_deliverable
    # And the raw policy percentage would still have contradicted it.
    assert energy.reserve_at_landing_percent > energy.reserve_threshold_percent


def test_rendered_reserve_percentages_never_contradict_the_verdict() -> None:
    """The report is where an operator saw the two numbers side by side."""

    mission, vehicle = _derated_pack_mission_and_vehicle(battery_capacity_wh=92.0)
    result = try_estimate_mission_distance_time(mission, vehicle)
    fake_doc = InputDocument(
        path=Path("/fake/input.yaml"), format="yaml", sha256="0" * 64
    )
    envelope = build_estimator_envelope(
        result=result,
        inputs=EnvelopeInputs(mission=fake_doc, vehicle=fake_doc),
    )

    output = render_envelope_markdown(envelope)

    assert result.energy is not None
    energy = result.energy
    assert "- Feasible: `false`" in output
    threshold_percent_of_deliverable = (
        energy.reserve_threshold_wh / energy.deliverable_capacity_wh * 100.0
    )
    assert (
        "- Reserve threshold percent of deliverable capacity: "
        f"`{threshold_percent_of_deliverable:.2f}`"
    ) in output
    assert (
        "- Reserve at landing percent of deliverable capacity: "
        f"`{energy.reserve_at_landing_percent:.2f}`"
    ) in output
    # The declared policy stays visible, labelled with the basis it applies to.
    assert (
        "- Reserve policy percent of battery capacity: "
        f"`{energy.reserve_threshold_percent:.2f}`"
    ) in output


def test_feasible_derated_mission_prints_a_reserve_above_its_threshold() -> None:
    """The other direction of the same invariant: a PASS must read as a pass."""

    mission, vehicle = _derated_pack_mission_and_vehicle(battery_capacity_wh=900.0)

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    energy = result.energy
    assert energy.is_feasible is True
    threshold_percent_of_deliverable = (
        energy.reserve_threshold_wh / energy.deliverable_capacity_wh * 100.0
    )
    assert energy.reserve_at_landing_percent >= threshold_percent_of_deliverable


def _bank_load_factor_squared(*, tas_mps: float, turn_radius_m: float) -> float:
    """sec(bank)**2 for a coordinated level turn, from tan(bank) = V^2/(g R)."""

    return 1.0 + (tas_mps**2 / (9.80665 * turn_radius_m)) ** 2


def test_fixed_wing_circular_loiter_is_charged_for_its_bank() -> None:
    """An orbit was billed at flat cruise power for its whole duration.

    A constant-radius orbit holds a bank the whole time, so the wings carry
    n = sec(bank) times the weight and induced power rises with n**2. For the
    shipped quadplane geometry (turn_radius_m 80 m at 18 m/s TAS) that is a
    22.44 deg bank and n**2 = 1.1706, and a 600 s orbit was reported at
    75.00 Wh — exactly cruise_power_w x time, the reference straight-and-level
    figure, for a leg that never flies straight and level.
    """

    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.estimation = MissionEstimation(fidelity="v2")
    mission.route = [
        RouteItem(
            id="wp1",
            action=MissionAction.WAYPOINT,
            lat=52.001,
            lon=4.002,
            altitude_m=120.0,
        ),
        RouteItem(
            id="orbit",
            action=MissionAction.LOITER_TIME,
            lat=52.002,
            lon=4.004,
            altitude_m=120.0,
            loiter_time_s=600.0,
        ),
    ]
    vehicle = make_fw_vehicle()

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    dwell = next(
        leg for leg in result.energy.legs if leg.phase == LegPhase.LOITER_DWELL
    )
    assert dwell.power_source == EnergyPowerSource.CRUISE_POWER
    load_factor_squared = _bank_load_factor_squared(
        tas_mps=18.0,
        turn_radius_m=vehicle.performance.turn_radius_m,
    )
    assert load_factor_squared == pytest.approx(1.170557, rel=1e-6)
    assert dwell.power_w == pytest.approx(
        vehicle.energy.cruise_power_w * load_factor_squared
    )
    assert dwell.energy_wh == pytest.approx(
        vehicle.energy.cruise_power_w * load_factor_squared * 600.0 / 3600.0
    )


def test_turn_arc_legs_are_charged_for_their_bank() -> None:
    """A turn arc is a constant-radius fillet, so it is banked by construction."""

    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.constraints.min_distance_to_landing_zone_m = None
    mission.estimation = MissionEstimation(fidelity="v2")
    mission.route = [
        RouteItem(
            id="wp1", action=MissionAction.WAYPOINT, lat=52.010, lon=4.000,
            altitude_m=120.0,
        ),
        RouteItem(
            id="wp2", action=MissionAction.WAYPOINT, lat=52.010, lon=4.020,
            altitude_m=120.0,
        ),
        RouteItem(
            id="wp3", action=MissionAction.WAYPOINT, lat=52.000, lon=4.020,
            altitude_m=120.0,
        ),
    ]
    vehicle = make_vehicle()

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    arcs = [leg for leg in result.energy.legs if leg.phase == LegPhase.TURN_ARC]
    assert arcs
    load_factor_squared = _bank_load_factor_squared(
        tas_mps=18.0,
        turn_radius_m=vehicle.performance.turn_radius_m,
    )
    for arc in arcs:
        assert arc.power_source == EnergyPowerSource.CRUISE_POWER
        assert arc.power_w == pytest.approx(
            vehicle.energy.cruise_power_w * load_factor_squared
        )


def test_hover_loiter_dwell_carries_no_bank_penalty() -> None:
    """A station-keeping multirotor is not turning, and must not be charged as if.

    The correction keys on cruise-sourced power for exactly this reason: a
    hover-capable dwell is billed at hover power and never banks.
    """

    mission = make_mission()
    vehicle = make_vehicle()

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    dwell = next(
        leg for leg in result.energy.legs if leg.phase == LegPhase.LOITER_DWELL
    )
    assert dwell.power_source == EnergyPowerSource.HOVER_POWER
    assert dwell.power_w == pytest.approx(vehicle.energy.hover_power_w)


def test_straight_transit_legs_carry_no_bank_penalty() -> None:
    """Only sustained-bank phases move; a straight cruise leg is unchanged."""

    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.constraints.min_distance_to_landing_zone_m = None
    mission.route = [
        RouteItem(
            id="wp1", action=MissionAction.WAYPOINT, lat=52.001, lon=4.002,
            altitude_m=80.0,
        ),
        RouteItem(
            id="wp2", action=MissionAction.WAYPOINT, lat=52.002, lon=4.006,
            altitude_m=80.0,
        ),
    ]
    vehicle = make_vehicle()

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    transits = [
        leg
        for leg in result.energy.legs
        if leg.phase == LegPhase.TRANSIT
        and leg.power_source == EnergyPowerSource.CRUISE_POWER
    ]
    assert transits
    for leg in transits:
        assert leg.power_w == pytest.approx(vehicle.energy.cruise_power_w)


# ---------------------------------------------------------------------------
# Sustained-bank load factor: contingency paths and the bound on the surcharge
# ---------------------------------------------------------------------------


def _high_arc_rth_mission():
    """A route whose last leg ends near home pointing away from it.

    The shortest Dubins return is then dominated by the entry arc -- 86 % of
    the flown path -- which is the case that makes flat-cruise billing of the
    contingency budget visible.
    """

    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.constraints.min_landing_reserve_percent = 0.0
    mission.route = [
        RouteItem(
            id="out",
            action=MissionAction.WAYPOINT,
            lat=52.0,
            lon=4.03,
            altitude_m=120.0,
        ),
        RouteItem(
            id="back",
            action=MissionAction.WAYPOINT,
            lat=52.0015,
            lon=4.0002,
            altitude_m=120.0,
        ),
    ]
    return mission


def test_rth_arc_is_billed_at_the_same_load_factor_as_a_mission_turn() -> None:
    """RTH flies arcs at turn_radius_m; it must not fly them at flat cruise power.

    ``_load_factor_power_multiplier`` gates on ``leg.phase``, and RTH segments
    are never ``LegEstimate``s, so the mission's own TURN_ARC legs paid n**2
    while the contingency budget -- the safety-critical one -- did not. On the
    worst point of this route the flown path is 86 % arc.
    """

    mission = _high_arc_rth_mission()
    vehicle = make_vehicle()
    result = estimate_mission_distance_time(
        mission, vehicle, options=EstimationOptions(fidelity="v2")
    )

    assert result.energy is not None
    assert result.energy.rth_reserve_timeline is not None
    geod = Geod(ellps="WGS84")
    legs_by_index = {leg.leg_index: leg for leg in result.legs}
    tan_bank = vehicle.performance.cruise_speed_mps**2 / (
        9.80665 * vehicle.performance.turn_radius_m
    )
    multiplier = 1.0 + tan_bank**2
    checked_arc_fractions = []
    for point in result.energy.rth_reserve_timeline:
        leg = legs_by_index[point.leg_index]
        if leg.ground_track_deg is None:
            continue
        lengths = geodesic_dubins_path_lengths(
            geod,
            start_lat=leg.end_lat,
            start_lon=leg.end_lon,
            heading_deg=leg.ground_track_deg,
            target_lat=mission.planned_home.lat,
            target_lon=mission.planned_home.lon,
            turn_radius_m=vehicle.performance.turn_radius_m,
        )
        if lengths.arc_length_m <= 0.0:
            continue
        checked_arc_fractions.append(lengths.arc_length_m / lengths.total_length_m)
        flat_wh = (
            vehicle.energy.cruise_power_w
            * (lengths.total_length_m / vehicle.performance.cruise_speed_mps)
            / 3600.0
        )
        billed_wh = (
            vehicle.energy.cruise_power_w
            * (
                lengths.straight_length_m + lengths.arc_length_m * multiplier
            )
            / vehicle.performance.cruise_speed_mps
            / 3600.0
        )
        # The terminal descent rides on top of both figures identically.
        descent_wh = point.rth_energy_wh - billed_wh
        assert point.rth_energy_wh == pytest.approx(billed_wh + descent_wh)
        assert point.rth_energy_wh > flat_wh + descent_wh

    assert max(checked_arc_fractions) > 0.8


def test_rth_straight_run_is_not_over_charged_for_the_bank() -> None:
    """Only the arc pays. A path with no arc must cost exactly flat cruise."""

    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.route = [
        RouteItem(
            id="east",
            action=MissionAction.WAYPOINT,
            lat=mission.planned_home.lat,
            lon=mission.planned_home.lon + 0.01,
            altitude_m=120.0,
        )
    ]
    vehicle = make_vehicle()
    # No turn radius means no materializable arc: the emergency path is sampled
    # as straight segments, and every metre of it stays at flat cruise power.
    vehicle.performance.turn_radius_m = None

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    assert result.energy.rth_reserve_timeline is not None
    point = result.energy.rth_reserve_timeline[0]
    horizontal_wh = (
        vehicle.energy.cruise_power_w
        * (point.rth_distance_m / mission.defaults.cruise_speed_mps)
        / 3600.0
    )
    descent_wh = (
        vehicle.energy.hover_power_w
        * (
            (result.legs[0].end_alt_amsl_m - mission.planned_home.altitude_amsl_m)
            / vehicle.performance.descent_rate_mps
        )
        / 3600.0
    )
    assert point.rth_energy_wh == pytest.approx(horizontal_wh + descent_wh)


def test_load_factor_multiplier_is_bounded_by_a_sustainable_bank_angle() -> None:
    """1 + tan(bank)**2 diverges; turn_radius_m is bounded only by gt=0.

    At 18 m/s a 5 m radius asks for 81.4 degrees of bank and billed x44.7, and
    a 1 m radius billed x1092 -- 81.9 kWh for a ten-minute orbit from a 900 Wh
    pack, with nothing in the result to attribute the factor to. The surcharge
    is held at its 60 degree value: load factor 2.0, the steepest bank flown as
    a sustained coordinated manoeuvre.
    """

    assert _MAX_LOAD_FACTOR_POWER_MULTIPLIER == pytest.approx(4.0)

    for turn_radius_m, expected in (
        (80.0, 1.0 + (18.0**2 / (9.80665 * 80.0)) ** 2),
        (20.0, 1.0 + (18.0**2 / (9.80665 * 20.0)) ** 2),
        (5.0, _MAX_LOAD_FACTOR_POWER_MULTIPLIER),
        (1.0, _MAX_LOAD_FACTOR_POWER_MULTIPLIER),
    ):
        multiplier = sustained_bank_power_multiplier(
            tas_mps=18.0, turn_radius_m=turn_radius_m
        )
        assert multiplier == pytest.approx(expected)
        assert multiplier <= _MAX_LOAD_FACTOR_POWER_MULTIPLIER

    # The bound must not touch the shipped geometry it was introduced to make
    # defensible: 80 m at 18 m/s is a 22.4 degree bank.
    assert sustained_bank_power_multiplier(
        tas_mps=18.0, turn_radius_m=80.0
    ) == pytest.approx(1.1706, abs=1e-4)


def test_bounded_load_factor_caps_a_fixed_wing_orbit_energy_bill() -> None:
    """The bound is what a pathological turn_radius_m actually costs the mission."""

    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.route = [mission.route[2]]
    vehicle = make_fw_vehicle()
    vehicle.performance.turn_radius_m = 1.0

    result = estimate_mission_distance_time(
        mission, vehicle, options=EstimationOptions(fidelity="v2")
    )

    assert result.energy is not None
    dwell = next(
        leg for leg in result.energy.legs if leg.phase == LegPhase.LOITER_DWELL
    )
    assert dwell.power_w == pytest.approx(
        vehicle.energy.cruise_power_w * _MAX_LOAD_FACTOR_POWER_MULTIPLIER
    )
    # Unbounded, this 60 s dwell billed 1092x cruise power.
    assert dwell.energy_wh < 1_000.0


# ---------------------------------------------------------------------------
# Descent power fallback: hover must actually bound powered descent
# ---------------------------------------------------------------------------


def test_descent_fallback_never_bills_below_the_cruise_number_it_replaced() -> None:
    """A bucket-shaped power curve lets a Vne-calibrated cruise exceed hover.

    Nothing in the schema forbids it, and returning hover alone then billed a
    300 W descent where the previous cruise-based fallback billed 450 W --
    *less* conservative -- while HOVER_POWER_USED_AS_DESCENT_POWER told the
    operator the substitution was conservative.
    """

    vehicle = make_vehicle()
    vehicle.energy.hover_power_w = 300.0
    vehicle.energy.cruise_power_w = 450.0
    vehicle.energy.descent_power_w = None

    assert descent_power_fallback_w(vehicle.energy, hover_capable=True) == 450.0
    # The ordinary case is untouched: hover above cruise still bounds descent.
    vehicle.energy.hover_power_w = 1200.0
    assert descent_power_fallback_w(vehicle.energy, hover_capable=True) == 1200.0
    # A declared descent power still wins outright, and a fixed wing still
    # descends at cruise.
    vehicle.energy.descent_power_w = 200.0
    assert descent_power_fallback_w(vehicle.energy, hover_capable=True) == 200.0
    vehicle.energy.descent_power_w = None
    assert descent_power_fallback_w(vehicle.energy, hover_capable=False) == 450.0
    # A hover-capable profile with no hover power still has nothing to
    # substitute, and the caller still fails closed on None.
    vehicle.energy.hover_power_w = None
    assert descent_power_fallback_w(vehicle.energy, hover_capable=True) is None


def test_descent_leg_is_billed_at_the_greater_of_hover_and_cruise() -> None:
    """The per-leg descent resolver has to agree with the fallback helper."""

    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.route = [
        RouteItem(id="up", action=MissionAction.VTOL_TAKEOFF, altitude_m=120.0),
        RouteItem(
            id="down",
            action=MissionAction.WAYPOINT,
            lat=52.002,
            lon=4.002,
            altitude_m=20.0,
        ),
    ]
    vehicle = make_vehicle()
    vehicle.energy.hover_power_w = 300.0
    vehicle.energy.cruise_power_w = 450.0
    vehicle.energy.climb_power_w = 1500.0

    result = estimate_mission_distance_time(mission, vehicle)

    assert result.energy is not None
    descending = [
        leg
        for leg, kinematic in zip(result.energy.legs, result.legs, strict=True)
        if kinematic.vertical_delta_m < 0.0
    ]
    assert descending
    for leg in descending:
        assert leg.power_source == EnergyPowerSource.CRUISE_POWER
        assert leg.power_w >= 450.0
