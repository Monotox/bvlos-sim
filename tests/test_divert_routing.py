"""Tests for computed divert routing (Ticket 036 and Ticket 062)."""

import math

import pytest
from pyproj import Geod

from bvlos_sim.estimator import DivertRouteEstimate, LandingZone
from bvlos_sim.estimator.core.enums import EnergyPowerSource, LegPhase, WarningCode
from bvlos_sim.estimator.core.results import EnergyEstimate, EnergyLegEstimate
from bvlos_sim.estimator.environment.wind import ConstantWindProvider
from bvlos_sim.estimator.execution.divert import compute_divert_estimate
from bvlos_sim.estimator.execution.scenario import run_scenario
from bvlos_sim.estimator.math.dubins import geodesic_dubins_path_lengths
from bvlos_sim.schemas.scenario import ScenarioPlan
from tests.helpers import make_mission, make_vehicle


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _point_zone(zone_id: str, *, lat: float, lon: float) -> LandingZone:
    return LandingZone.model_validate(
        {
            "id": zone_id,
            "altitude_amsl_m": 12.0,
            "geometry": {"points": [{"lat": lat, "lon": lon}]},
        }
    )


def _energy(
    *,
    battery_capacity_wh: float = 900.0,
    reserve_percent: float = 25.0,
    used_wh: float = 0.0,
) -> EnergyEstimate:
    reserve_threshold_wh = battery_capacity_wh * reserve_percent / 100.0
    remaining_wh = battery_capacity_wh - used_wh
    return EnergyEstimate(
        is_feasible=remaining_wh >= reserve_threshold_wh,
        total_energy_wh=used_wh,
        battery_capacity_wh=battery_capacity_wh,
        usable_energy_wh=battery_capacity_wh - reserve_threshold_wh,
        reserve_threshold_percent=reserve_percent,
        reserve_threshold_wh=reserve_threshold_wh,
        reserve_at_landing_wh=remaining_wh,
        reserve_at_landing_percent=remaining_wh / battery_capacity_wh * 100.0,
        legs=[
            EnergyLegEstimate(
                leg_index=0,
                route_item_index=0,
                route_item_id="takeoff",
                phase=LegPhase.VERTICAL_TAKEOFF,
                time_s=16.0,
                power_w=1200.0,
                power_source=EnergyPowerSource.HOVER_POWER,
                energy_wh=used_wh,
            )
        ]
        if used_wh > 0
        else [],
    )


def _divert_scenario(
    *,
    divert_target_id: str = "lz-near",
    loiter_s: float = 0.0,
    lost_link_trigger: str = "at_mission_start",
) -> ScenarioPlan:
    return ScenarioPlan.model_validate(
        {
            "schema_version": "scenario.v1",
            "scenario_id": "divert-test",
            "mission_file": "mission.yaml",
            "vehicle_file": "vehicle.yaml",
            "initial_conditions": {
                "wind_east_mps": 0.0,
                "wind_north_mps": 0.0,
                "lost_link_policy": {
                    "action": "divert",
                    "loiter_s": loiter_s,
                    "divert_target_id": divert_target_id,
                },
            },
            "events": [
                {
                    "event_id": "link-lost",
                    "kind": "lost_link",
                    "trigger": lost_link_trigger,
                }
            ],
            "assertions": [],
        }
    )


def _rtl_scenario() -> ScenarioPlan:
    return ScenarioPlan.model_validate(
        {
            "schema_version": "scenario.v1",
            "scenario_id": "rtl-test",
            "mission_file": "mission.yaml",
            "vehicle_file": "vehicle.yaml",
            "initial_conditions": {
                "wind_east_mps": 0.0,
                "wind_north_mps": 0.0,
                "lost_link_policy": {
                    "action": "rtl",
                    "loiter_s": 0.0,
                },
            },
            "events": [
                {
                    "event_id": "link-lost",
                    "kind": "lost_link",
                    "trigger": "at_mission_start",
                }
            ],
            "assertions": [],
        }
    )


# ---------------------------------------------------------------------------
# Unit tests — compute_divert_estimate directly
# ---------------------------------------------------------------------------


def test_divert_estimate_feasible_near_zone() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    zone = _point_zone("lz-near", lat=52.001, lon=4.001)
    energy = _energy(battery_capacity_wh=900.0, reserve_percent=25.0, used_wh=0.0)

    result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz-near",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
    )

    assert isinstance(result, DivertRouteEstimate)
    assert result.target_zone_id == "lz-near"
    assert result.distance_m > 0.0
    assert result.time_s > 0.0
    assert result.energy_wh > 0.0
    assert result.energy_remaining_at_action_wh == pytest.approx(900.0)
    assert result.reserve_threshold_wh == pytest.approx(225.0)
    assert result.reserve_after_divert_wh == pytest.approx(900.0 - result.energy_wh)
    assert result.is_feasible is True
    assert result.infeasible_reason is None


def test_divert_estimate_infeasible_insufficient_reserve() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    zone = _point_zone("lz-far", lat=52.001, lon=4.001)
    energy = _energy(battery_capacity_wh=900.0, reserve_percent=25.0, used_wh=675.5)

    result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=1,
        target_zone_id="lz-far",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
    )

    assert result.is_feasible is False
    assert result.infeasible_reason is not None
    assert result.reserve_after_divert_wh < result.reserve_threshold_wh


def test_divert_estimate_no_energy_returns_infeasible() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    zone = _point_zone("lz-near", lat=52.001, lon=4.001)

    result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz-near",
        landing_zones=[zone],
        energy=None,
        mission=mission,
        vehicle=vehicle,
    )

    assert result.is_feasible is False
    assert result.infeasible_reason is not None
    assert "energy" in result.infeasible_reason.lower()
    assert result.distance_m == 0.0
    assert result.time_s == 0.0


def test_divert_estimate_target_zone_not_found() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    zone = _point_zone("lz-other", lat=52.001, lon=4.001)
    energy = _energy()

    result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz-missing",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
    )

    assert result.target_zone_id == "lz-missing"
    assert result.is_feasible is False
    assert result.infeasible_reason is not None
    assert "lz-missing" in result.infeasible_reason


def test_divert_estimate_action_at_index_uses_legs_up_to_that_point() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    zone = _point_zone("lz-near", lat=52.001, lon=4.001)
    capacity_wh = 900.0
    leg_wh = 100.0
    energy = _energy(
        battery_capacity_wh=capacity_wh, reserve_percent=25.0, used_wh=leg_wh
    )

    result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=1,
        target_zone_id="lz-near",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
    )

    assert result.energy_remaining_at_action_wh == pytest.approx(capacity_wh - leg_wh)


def test_divert_estimate_at_index_zero_uses_full_battery() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    zone = _point_zone("lz-near", lat=52.001, lon=4.001)
    capacity_wh = 900.0
    energy = _energy(
        battery_capacity_wh=capacity_wh, reserve_percent=25.0, used_wh=50.0
    )

    result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz-near",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
    )

    assert result.energy_remaining_at_action_wh == pytest.approx(capacity_wh)


def test_divert_estimate_uses_mission_cruise_speed_over_vehicle() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    zone = _point_zone("lz-near", lat=52.001, lon=4.001)
    energy = _energy()

    result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz-near",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
    )

    expected_time_s = result.distance_m / mission.defaults.cruise_speed_mps
    assert result.time_s == pytest.approx(expected_time_s, rel=1e-6)


def test_divert_estimate_distance_is_zero_when_inside_zone() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    zone = LandingZone.model_validate(
        {
            "id": "lz-polygon",
            "altitude_amsl_m": 12.0,
            "geometry": {
                "polygons": [
                    {
                        "exterior": [
                            {"lat": 52.0 - 0.01, "lon": 4.0 - 0.01},
                            {"lat": 52.0 - 0.01, "lon": 4.0 + 0.01},
                            {"lat": 52.0 + 0.01, "lon": 4.0 + 0.01},
                            {"lat": 52.0 + 0.01, "lon": 4.0 - 0.01},
                            {"lat": 52.0 - 0.01, "lon": 4.0 - 0.01},
                        ]
                    }
                ]
            },
        }
    )
    energy = _energy()

    result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz-polygon",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
    )

    assert result.distance_m == pytest.approx(0.0)
    assert result.time_s == pytest.approx(0.0)
    assert result.energy_wh == pytest.approx(0.0)
    assert result.is_feasible is True


# ---------------------------------------------------------------------------
# Integration tests — run_scenario
# ---------------------------------------------------------------------------


def test_divert_estimate_populated_on_divert_policy_outcome() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    scenario = _divert_scenario(divert_target_id="lz-near")
    zone = _point_zone("lz-near", lat=52.001, lon=4.001)

    result = run_scenario(scenario, mission, vehicle, landing_zones=[zone])

    outcome = result.event_outcomes[0]
    assert outcome.policy_outcome is not None
    assert outcome.policy_outcome.divert_estimate is not None
    divert = outcome.policy_outcome.divert_estimate
    assert divert.target_zone_id == "lz-near"
    assert divert.distance_m > 0.0
    assert divert.is_feasible is True


def test_divert_estimate_infeasible_when_no_landing_zones() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    scenario = _divert_scenario(divert_target_id="lz-near")

    result = run_scenario(scenario, mission, vehicle, landing_zones=None)

    outcome = result.event_outcomes[0]
    assert outcome.policy_outcome is not None
    divert = outcome.policy_outcome.divert_estimate
    assert divert is not None
    assert divert.is_feasible is False
    assert divert.infeasible_reason is not None
    assert "not found" in divert.infeasible_reason


def test_divert_estimate_infeasible_when_landing_zones_empty() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    scenario = _divert_scenario(divert_target_id="lz-near")

    result = run_scenario(scenario, mission, vehicle, landing_zones=[])

    outcome = result.event_outcomes[0]
    assert outcome.policy_outcome is not None
    divert = outcome.policy_outcome.divert_estimate
    assert divert is not None
    assert divert.is_feasible is False
    assert divert.infeasible_reason is not None


def test_non_divert_action_has_no_divert_estimate() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    scenario = _rtl_scenario()
    zone = _point_zone("lz-near", lat=52.001, lon=4.001)

    result = run_scenario(scenario, mission, vehicle, landing_zones=[zone])

    outcome = result.event_outcomes[0]
    assert outcome.policy_outcome is not None
    assert outcome.policy_outcome.action == "rtl"
    assert outcome.policy_outcome.divert_estimate is None


def test_divert_estimate_infeasible_when_target_not_in_landing_zones() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    scenario = _divert_scenario(divert_target_id="lz-missing")
    zone = _point_zone("lz-other", lat=52.001, lon=4.001)

    result = run_scenario(scenario, mission, vehicle, landing_zones=[zone])

    outcome = result.event_outcomes[0]
    assert outcome.policy_outcome is not None
    divert = outcome.policy_outcome.divert_estimate
    assert divert is not None
    assert divert.is_feasible is False
    assert "lz-missing" in (divert.infeasible_reason or "")


def test_divert_estimate_target_id_on_policy_outcome() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    scenario = _divert_scenario(divert_target_id="lz-near")
    zone = _point_zone("lz-near", lat=52.001, lon=4.001)

    result = run_scenario(scenario, mission, vehicle, landing_zones=[zone])

    outcome = result.event_outcomes[0]
    assert outcome.policy_outcome is not None
    assert outcome.policy_outcome.divert_target_id == "lz-near"


def test_divert_estimate_reserve_after_divert_percent_sums_correctly() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    scenario = _divert_scenario(divert_target_id="lz-near")
    zone = _point_zone("lz-near", lat=52.001, lon=4.001)

    result = run_scenario(scenario, mission, vehicle, landing_zones=[zone])

    divert = result.event_outcomes[0].policy_outcome.divert_estimate
    assert divert is not None
    expected_pct = divert.reserve_after_divert_wh / 900.0 * 100.0
    assert divert.reserve_after_divert_percent == pytest.approx(expected_pct, rel=1e-6)


def test_divert_estimate_combined_with_lz_unavailability_events() -> None:
    mission = make_mission()
    vehicle = make_vehicle()
    scenario = ScenarioPlan.model_validate(
        {
            "schema_version": "scenario.v1",
            "scenario_id": "divert-lz-combined-test",
            "mission_file": "mission.yaml",
            "vehicle_file": "vehicle.yaml",
            "initial_conditions": {
                "wind_east_mps": 0.0,
                "wind_north_mps": 0.0,
                "lost_link_policy": {
                    "action": "divert",
                    "loiter_s": 0.0,
                    "divert_target_id": "lz-near",
                },
            },
            "events": [
                {
                    "event_id": "link-lost",
                    "kind": "lost_link",
                    "trigger": "at_mission_start",
                },
                {
                    "event_id": "lz-mark-unavail",
                    "kind": "landing_zone_unavailable",
                    "trigger": "at_mission_end",
                    "unavailable_zone_ids": ["lz-other"],
                },
            ],
            "assertions": [],
        }
    )
    near_zone = _point_zone("lz-near", lat=52.001, lon=4.001)
    other_zone = _point_zone("lz-other", lat=52.002, lon=4.002)

    result = run_scenario(
        scenario, mission, vehicle, landing_zones=[near_zone, other_zone]
    )

    lost_link_outcome = next(
        o for o in result.event_outcomes if o.event_id == "link-lost"
    )
    assert lost_link_outcome.policy_outcome is not None
    divert = lost_link_outcome.policy_outcome.divert_estimate
    assert divert is not None
    assert divert.target_zone_id == "lz-near"
    assert divert.is_feasible is True


# ---------------------------------------------------------------------------
# Wind-corrected divert estimate tests (Ticket 062)
# ---------------------------------------------------------------------------


def test_divert_estimate_no_wind_emits_tas_only_warning() -> None:
    """Without wind_corrected=True the estimate emits DIVERT_ENERGY_TAS_ONLY."""
    mission = make_mission()
    vehicle = make_vehicle()
    zone = _point_zone("lz", lat=52.1, lon=4.0)
    energy = _energy()

    result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
    )

    assert result.is_feasible is True
    assert WarningCode.DIVERT_ENERGY_TAS_ONLY in result.warnings


def test_divert_estimate_headwind_increases_energy() -> None:
    """A direct headwind raises energy relative to no-wind TAS estimate."""
    mission = make_mission()
    vehicle = make_vehicle()
    # Target is due north of action point; headwind = south-to-north = positive north
    zone = _point_zone("lz", lat=52.1, lon=4.0)
    energy = _energy()

    no_wind_result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
        wind_east_mps=0.0,
        wind_north_mps=-5.0,  # headwind (wind from north, aircraft heading north)
        wind_corrected=True,
    )

    tas_result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
        wind_corrected=False,
    )

    assert no_wind_result.energy_wh > tas_result.energy_wh
    assert WarningCode.DIVERT_ENERGY_TAS_ONLY not in no_wind_result.warnings


def test_divert_estimate_tailwind_decreases_energy() -> None:
    """A direct tailwind lowers energy relative to no-wind TAS estimate."""
    mission = make_mission()
    vehicle = make_vehicle()
    zone = _point_zone("lz", lat=52.1, lon=4.0)
    energy = _energy()

    tailwind_result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
        wind_east_mps=0.0,
        wind_north_mps=5.0,  # tailwind (wind from south, aircraft heading north)
        wind_corrected=True,
    )

    tas_result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
        wind_corrected=False,
    )

    assert tailwind_result.energy_wh < tas_result.energy_wh
    assert WarningCode.DIVERT_ENERGY_TAS_ONLY not in tailwind_result.warnings


def test_divert_estimate_crosswind_increases_energy() -> None:
    """A pure crosswind forces a crab, lowering along-track ground speed."""
    mission = make_mission()
    vehicle = make_vehicle()
    zone = _point_zone("lz", lat=52.1, lon=4.0)
    energy = _energy()

    crosswind_result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
        wind_east_mps=6.0,  # due-east wind, aircraft heading north: pure crosswind
        wind_north_mps=0.0,
        wind_corrected=True,
    )

    tas_result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
        wind_corrected=False,
    )

    assert crosswind_result.energy_wh > tas_result.energy_wh
    assert WarningCode.DIVERT_ENERGY_TAS_ONLY not in crosswind_result.warnings


def test_divert_estimate_zero_wind_with_corrected_flag_matches_tas() -> None:
    """Zero wind with wind_corrected=True produces same result as TAS."""
    mission = make_mission()
    vehicle = make_vehicle()
    zone = _point_zone("lz", lat=52.1, lon=4.0)
    energy = _energy()

    corrected = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
        wind_east_mps=0.0,
        wind_north_mps=0.0,
        wind_corrected=True,
    )

    uncorrected = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz",
        landing_zones=[zone],
        energy=energy,
        mission=mission,
        vehicle=vehicle,
        wind_corrected=False,
    )

    assert corrected.time_s == pytest.approx(uncorrected.time_s, rel=1e-6)
    assert corrected.energy_wh == pytest.approx(uncorrected.energy_wh, rel=1e-6)
    assert WarningCode.DIVERT_ENERGY_TAS_ONLY not in corrected.warnings
    assert WarningCode.DIVERT_ENERGY_TAS_ONLY in uncorrected.warnings


def test_divert_estimate_wind_corrected_via_scenario_runner() -> None:
    """run_scenario applies wind correction when wind provider is available."""
    mission = make_mission()
    vehicle = make_vehicle()
    zone = _point_zone("lz-near", lat=52.001, lon=4.001)

    # Scenario without explicit initial wind: no wind provider → TAS fallback
    scenario_no_wind = ScenarioPlan.model_validate(
        {
            "schema_version": "scenario.v1",
            "scenario_id": "divert-no-wind",
            "mission_file": "mission.yaml",
            "vehicle_file": "vehicle.yaml",
            "initial_conditions": {
                "lost_link_policy": {
                    "action": "divert",
                    "loiter_s": 0.0,
                    "divert_target_id": "lz-near",
                }
            },
            "events": [
                {
                    "event_id": "link-lost",
                    "kind": "lost_link",
                    "trigger": "at_mission_start",
                }
            ],
            "assertions": [],
        }
    )
    # Same scenario with a constant wind provider
    wind_provider = ConstantWindProvider(0.0, 0.0)

    result_no_wind = run_scenario(
        scenario_no_wind, mission, vehicle, landing_zones=[zone]
    )
    result_with_wind = run_scenario(
        scenario_no_wind,
        mission,
        vehicle,
        landing_zones=[zone],
        wind_provider=wind_provider,
    )

    divert_no_wind = result_no_wind.event_outcomes[0].policy_outcome.divert_estimate
    divert_with_wind = result_with_wind.event_outcomes[0].policy_outcome.divert_estimate
    assert divert_no_wind is not None
    assert divert_with_wind is not None
    assert WarningCode.DIVERT_ENERGY_TAS_ONLY in divert_no_wind.warnings
    assert WarningCode.DIVERT_ENERGY_TAS_ONLY not in divert_with_wind.warnings


def _divert_energy() -> EnergyEstimate:
    return EnergyEstimate(
        is_feasible=True,
        total_energy_wh=10.0,
        battery_capacity_wh=900.0,
        usable_energy_wh=675.0,
        reserve_threshold_percent=25.0,
        reserve_threshold_wh=225.0,
        reserve_at_landing_wh=890.0,
        reserve_at_landing_percent=98.9,
        legs=[],
    )


def _high_divert(**kwargs):
    zone = LandingZone.model_validate(
        {
            "id": "lz",
            "altitude_amsl_m": 12.0,
            "geometry": {"points": [{"lat": 52.01, "lon": 4.0}]},
        }
    )
    return compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz",
        landing_zones=[zone],
        energy=_divert_energy(),
        mission=make_mission(),
        vehicle=make_vehicle(),
        action_altitude_amsl_m=412.0,
        **kwargs,
    )


def test_divert_energy_includes_the_terminal_descent() -> None:
    """A divert is not pure horizontal transit to a point in the air."""

    result = _high_divert()

    transit_only_wh = (
        make_vehicle().energy.cruise_power_w * result.time_s / 3600.0
    )
    # The fixture is a VTOL declaring no descent_power_w, so the descent is
    # billed at hover power: 400 m at 2 m/s on 1200 W is ~66.7 Wh on top of
    # the transit. Billing it at cruise understated the manoeuvre by 41.7 Wh.
    assert result.energy_wh > transit_only_wh
    assert result.energy_wh == pytest.approx(transit_only_wh + 66.7, abs=1.0)


def test_divert_rejects_a_crab_angle_the_vehicle_cannot_hold() -> None:
    """The gate the RTH and landing-zone paths already apply."""

    result = _high_divert(
        wind_east_mps=17.0, wind_north_mps=0.0, wind_corrected=True
    )

    assert result.is_feasible is False
    assert result.infeasible_reason is not None
    assert "crab" in result.infeasible_reason


def test_divert_rejects_a_groundspeed_below_the_minimum() -> None:
    result = _high_divert(
        wind_east_mps=0.0, wind_north_mps=-16.0, wind_corrected=True
    )

    assert result.is_feasible is False
    assert result.infeasible_reason is not None
    assert "groundspeed" in result.infeasible_reason


def test_divert_turn_is_not_charged_at_the_straight_line_groundspeed() -> None:
    """The entry arc turns into wind the final bearing never sees."""

    with_arc = _high_divert(
        entry_heading_deg=180.0,
        wind_east_mps=0.0,
        wind_north_mps=-8.0,
        wind_corrected=True,
    )
    straight_only = _high_divert(
        entry_heading_deg=None,
        wind_east_mps=0.0,
        wind_north_mps=-8.0,
        wind_corrected=True,
    )

    assert with_arc.time_s > straight_only.time_s
    assert with_arc.energy_wh > straight_only.energy_wh


def test_divert_fails_closed_without_a_landing_surface_altitude() -> None:
    zone = LandingZone.model_validate(
        {"id": "lz", "geometry": {"points": [{"lat": 52.01, "lon": 4.0}]}}
    )
    result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz",
        landing_zones=[zone],
        energy=_divert_energy(),
        mission=make_mission(),
        vehicle=make_vehicle(),
        action_altitude_amsl_m=412.0,
    )

    assert result.is_feasible is False
    assert result.infeasible_reason is not None
    assert "descent" in result.infeasible_reason.lower()


def _polygon_zone(zone_id: str, *, points: list[tuple[float, float]]) -> LandingZone:
    return LandingZone.model_validate(
        {
            "id": zone_id,
            "altitude_amsl_m": 12.0,
            "geometry": {
                "polygons": [
                    {
                        "exterior": [
                            {"lat": lat, "lon": lon} for lat, lon in [*points, points[0]]
                        ]
                    }
                ]
            },
        }
    )


def _true_nearest_boundary_point(
    lat: float,
    lon: float,
    points: list[tuple[float, float]],
    *,
    samples: int = 20_000,
) -> tuple[float, float, float]:
    """Brute-force geodesic nearest boundary point, the reference for this test.

    Returns (distance_m, bearing_deg, latitude, longitude) minimised over a
    dense walk of the ring, so the assertions below do not depend on the same
    minimisation they are checking.
    """

    geod = Geod(ellps="WGS84")
    ring = [*points, points[0]]
    best = None
    for (start_lat, start_lon), (end_lat, end_lon) in zip(ring, ring[1:]):
        for index in range(samples + 1):
            fraction = index / samples
            sample_lat = start_lat + (end_lat - start_lat) * fraction
            sample_lon = start_lon + (end_lon - start_lon) * fraction
            bearing_deg, _, distance_m = geod.inv(lon, lat, sample_lon, sample_lat)
            if best is None or distance_m < best[0]:
                best = (distance_m, bearing_deg)
    assert best is not None
    return best


# A triangle north-east of the aircraft whose closest boundary point in raw
# lon/lat degrees is not its closest point on the ground: at 60 deg N one
# degree of longitude spans about half the distance of one degree of latitude.
_SKEWED_ZONE_POINTS = [
    (60.03455, 10.26493),
    (60.22202, 10.07448),
    (60.13886, 10.43162),
]
_SKEWED_ZONE_LAT = 60.0
_SKEWED_ZONE_LON = 10.0


def test_divert_distance_is_minimised_on_the_ground_not_in_degrees() -> None:
    """shapely minimised in raw lon/lat, so it measured to the wrong point.

    The geodesic call that followed was exact, which is what made the error
    invisible: it faithfully reported the distance to a boundary point that was
    not the nearest one. From (60.0, 10.0) against this zone the reported
    distance was 18623.84 m against a 14910.39 m true geodesic minimum,
    +24.9 %, and it drives divert time, energy and reserve_after_divert_wh.
    """

    zone = _polygon_zone("skewed", points=_SKEWED_ZONE_POINTS)
    expected_m, _ = _true_nearest_boundary_point(
        _SKEWED_ZONE_LAT, _SKEWED_ZONE_LON, _SKEWED_ZONE_POINTS
    )

    result = compute_divert_estimate(
        action_lat=_SKEWED_ZONE_LAT,
        action_lon=_SKEWED_ZONE_LON,
        action_at_timeline_index=0,
        target_zone_id="skewed",
        landing_zones=[zone],
        energy=_divert_energy(),
        mission=make_mission(),
        vehicle=make_vehicle(),
    )

    assert result.distance_m == pytest.approx(expected_m, rel=1e-3)


def test_divert_track_bearing_is_taken_to_the_ground_nearest_point() -> None:
    """The same wrong point also set the track the wind triangle corrects for.

    Here the two bearings differ by 36.7 deg, so a wind blowing straight down
    the true track was billed as part crosswind: 12.83 m/s of groundspeed
    instead of the 12.00 m/s a pure headwind leaves, understating the divert
    time against its own reported distance.
    """

    zone = _polygon_zone("skewed", points=_SKEWED_ZONE_POINTS)
    _, track_deg = _true_nearest_boundary_point(
        _SKEWED_ZONE_LAT, _SKEWED_ZONE_LON, _SKEWED_ZONE_POINTS
    )
    track_rad = math.radians(track_deg)
    headwind_mps = 6.0
    cruise_speed_mps = make_vehicle().performance.cruise_speed_mps

    result = compute_divert_estimate(
        action_lat=_SKEWED_ZONE_LAT,
        action_lon=_SKEWED_ZONE_LON,
        action_at_timeline_index=0,
        target_zone_id="skewed",
        landing_zones=[zone],
        energy=_divert_energy(),
        mission=make_mission(),
        vehicle=make_vehicle(),
        wind_east_mps=-headwind_mps * math.sin(track_rad),
        wind_north_mps=-headwind_mps * math.cos(track_rad),
        wind_corrected=True,
    )

    assert result.time_s == pytest.approx(
        result.distance_m / (cruise_speed_mps - headwind_mps), rel=1e-3
    )


def _derated_energy(
    *,
    battery_capacity_wh: float = 900.0,
    usable_fraction: float = 0.70,
    reserve_percent: float = 25.0,
) -> EnergyEstimate:
    """An EnergyEstimate whose deliverable capacity is below its nameplate."""

    deliverable_wh = battery_capacity_wh * usable_fraction
    reserve_threshold_wh = battery_capacity_wh * reserve_percent / 100.0
    return EnergyEstimate(
        is_feasible=True,
        total_energy_wh=0.0,
        battery_capacity_wh=battery_capacity_wh,
        usable_energy_wh=deliverable_wh - reserve_threshold_wh,
        reserve_threshold_percent=reserve_percent,
        reserve_threshold_wh=reserve_threshold_wh,
        reserve_at_landing_wh=deliverable_wh,
        reserve_at_landing_percent=100.0,
        legs=[],
    )


def test_divert_reserve_percent_is_a_share_of_the_deliverable_capacity() -> None:
    """The percentage divided a derated numerator by the nameplate capacity.

    reserve_after_divert_wh counts down from deliverable_capacity_wh, so
    dividing it by battery_capacity_wh produced a third convention that
    matched neither the reserve gate beside it nor the landing reserve the
    energy result reports. On a 900 Wh pack at usable_capacity_fraction 0.70
    it understated every divert margin by the derating: a full pack with the
    whole divert still to fly reported 70 %, not 100 %.
    """

    energy = _derated_energy()
    zone = _point_zone("lz", lat=52.010, lon=4.010)

    result = compute_divert_estimate(
        action_lat=52.000,
        action_lon=4.000,
        action_at_timeline_index=0,
        target_zone_id="lz",
        landing_zones=[zone],
        energy=energy,
        mission=make_mission(),
        vehicle=make_vehicle(),
        action_altitude_amsl_m=120.0,
    )

    assert energy.deliverable_capacity_wh == pytest.approx(630.0)
    assert result.energy_remaining_at_action_wh == pytest.approx(630.0)
    assert result.reserve_after_divert_percent == pytest.approx(
        result.reserve_after_divert_wh / energy.deliverable_capacity_wh * 100.0
    )
    # The nameplate denominator would have reported a materially lower figure.
    assert result.reserve_after_divert_percent > (
        result.reserve_after_divert_wh / energy.battery_capacity_wh * 100.0
    )


def test_unavailable_divert_reserve_percent_uses_the_same_denominator() -> None:
    """The no-estimate path carried the nameplate denominator too."""

    energy = _derated_energy()

    result = compute_divert_estimate(
        action_lat=52.000,
        action_lon=4.000,
        action_at_timeline_index=0,
        target_zone_id="missing",
        landing_zones=[],
        energy=energy,
        mission=make_mission(),
        vehicle=make_vehicle(),
    )

    assert result.is_feasible is False
    assert result.reserve_after_divert_wh == pytest.approx(630.0)
    assert result.reserve_after_divert_percent == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# Sustained-bank load factor on the divert entry arc
# ---------------------------------------------------------------------------


def test_divert_arc_pays_the_load_factor_the_straight_run_does_not() -> None:
    """A divert flies its entry arc at turn_radius_m, not wings level.

    ``_load_factor_power_multiplier`` gates on ``leg.phase`` and a divert
    segment is never a ``LegEstimate``, so a mission TURN_ARC leg paid the
    n**2 surcharge while the divert -- a contingency budget -- did not. Only
    the arc pays: the straight run to the zone stays at flat cruise power.
    """

    vehicle = make_vehicle()
    result = _high_divert(entry_heading_deg=180.0)

    lengths = geodesic_dubins_path_lengths(
        Geod(ellps="WGS84"),
        start_lat=52.0,
        start_lon=4.0,
        heading_deg=180.0,
        target_lat=52.01,
        target_lon=4.0,
        turn_radius_m=vehicle.performance.turn_radius_m,
    )
    assert lengths.arc_length_m > 0.0
    assert result.distance_m == pytest.approx(lengths.total_length_m)

    tan_bank = vehicle.performance.cruise_speed_mps**2 / (
        9.80665 * vehicle.performance.turn_radius_m
    )
    multiplier = 1.0 + tan_bank**2
    groundspeed_mps = vehicle.performance.cruise_speed_mps
    billed_transit_wh = (
        vehicle.energy.cruise_power_w
        * (lengths.straight_length_m + lengths.arc_length_m * multiplier)
        / groundspeed_mps
        / 3600.0
    )
    flat_transit_wh = (
        vehicle.energy.cruise_power_w * result.time_s / 3600.0
    )
    descent_wh = (
        vehicle.energy.hover_power_w * ((412.0 - 12.0) / 2.0) / 3600.0
    )

    assert result.energy_wh == pytest.approx(billed_transit_wh + descent_wh)
    assert result.energy_wh > flat_transit_wh + descent_wh
    # The bank costs power, not seconds: reported time is still the true one.
    assert result.time_s == pytest.approx(result.distance_m / groundspeed_mps)


def test_divert_without_a_turn_radius_is_still_billed_flat() -> None:
    """No arc, no surcharge: the straight portion is never over-charged."""

    vehicle = make_vehicle()
    vehicle.performance.turn_radius_m = None
    zone = LandingZone.model_validate(
        {
            "id": "lz",
            "altitude_amsl_m": 12.0,
            "geometry": {"points": [{"lat": 52.01, "lon": 4.0}]},
        }
    )
    result = compute_divert_estimate(
        action_lat=52.0,
        action_lon=4.0,
        action_at_timeline_index=0,
        target_zone_id="lz",
        landing_zones=[zone],
        energy=_divert_energy(),
        mission=make_mission(),
        vehicle=vehicle,
        entry_heading_deg=180.0,
        action_altitude_amsl_m=412.0,
    )

    transit_wh = vehicle.energy.cruise_power_w * result.time_s / 3600.0
    descent_wh = vehicle.energy.hover_power_w * ((412.0 - 12.0) / 2.0) / 3600.0
    assert result.energy_wh == pytest.approx(transit_wh + descent_wh)
