"""Unit tests for the propagation/ subpackage helper modules."""

import math
import random

import pytest

from bvlos_sim.estimator.execution.propagation.curves import (
    EnergyDrainCurve,
    EnergyLegDrain,
    PositionInterpolator,
    timeline_steps,
)
from bvlos_sim.estimator.execution.propagation.stats import (
    compute_stats,
    conditional_reserve_violation_rate,
    modeled_constraint_pass_rate,
    sample_dist,
    sample_optional,
    sample_positive_optional,
)
from bvlos_sim.estimator.execution.propagation.timeline import _geographic_mean
from bvlos_sim.estimator.execution.propagator_ekf import (
    _DEAD_RECKONING_DRIFT_M_PER_ROOT_S,
    _DEG_PER_M,
    EstimatedStateTracker,
)
from bvlos_sim.schemas.uncertainty import NormalDistribution, UniformDistribution
from bvlos_sim.schemas.vehicle_sensors import GpsModel, SensorProfile


# ---------------------------------------------------------------------------
# stats.py
# ---------------------------------------------------------------------------


def test_compute_stats_empty_returns_none() -> None:
    assert compute_stats([]) is None


def test_compute_stats_single_value() -> None:
    s = compute_stats([42.0])
    assert s is not None
    assert s.count == 1
    assert s.mean == 42.0
    assert s.std == 0.0
    assert s.min == s.max == s.p5 == s.p50 == s.p95 == 42.0


def test_compute_stats_multiple_values() -> None:
    values = list(range(1, 101))  # 1..100
    s = compute_stats([float(v) for v in values])
    assert s is not None
    assert s.count == 100
    assert s.min == 1.0
    assert s.max == 100.0
    assert 50.0 <= s.p50 <= 51.0
    assert s.p5 < s.p50 < s.p95


def test_compute_stats_small_sample_quantiles_stay_within_observations() -> None:
    s = compute_stats([0.0, 10.0])
    assert s is not None
    assert s.p5 == pytest.approx(0.5)
    assert s.p50 == pytest.approx(5.0)
    assert s.p95 == pytest.approx(9.5)
    assert s.min <= s.p5 <= s.p95 <= s.max


def test_compute_stats_rejects_nonfinite_values() -> None:
    with pytest.raises(ValueError, match="finite"):
        compute_stats([1.0, float("nan")])


def test_reserve_violation_rate_none_threshold_returns_zero() -> None:
    assert (
        conditional_reserve_violation_rate([1.0, 2.0, 3.0], reserve_threshold_wh=None)
        == 0.0
    )


def test_reserve_violation_rate_empty_returns_zero() -> None:
    assert conditional_reserve_violation_rate([], reserve_threshold_wh=100.0) == 0.0


def test_reserve_violation_rate_all_below() -> None:
    assert (
        conditional_reserve_violation_rate([1.0, 2.0, 3.0], reserve_threshold_wh=10.0)
        == 1.0
    )


def test_reserve_violation_rate_partial() -> None:
    rate = conditional_reserve_violation_rate(
        [5.0, 15.0, 25.0], reserve_threshold_wh=10.0
    )
    assert abs(rate - 1 / 3) < 1e-9


def test_reserve_violation_rate_uses_per_particle_thresholds() -> None:
    rate = conditional_reserve_violation_rate(
        [30.0, 30.0],
        reserve_thresholds_wh=[20.0, 40.0],
    )
    assert rate == pytest.approx(0.5)


def test_modeled_pass_rate_empty_returns_none() -> None:
    assert modeled_constraint_pass_rate(0) is None


def test_modeled_pass_rate_all_pass() -> None:
    assert modeled_constraint_pass_rate(3) == 1.0


def test_modeled_pass_rate_counts_infeasible_samples_once() -> None:
    rate = modeled_constraint_pass_rate(
        2,
        infeasible_sample_count=2,
    )
    assert rate == pytest.approx(0.5)


def test_modeled_pass_rate_rejects_negative_counts() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        modeled_constraint_pass_rate(-1)


def test_per_particle_threshold_count_must_match_values() -> None:
    with pytest.raises(ValueError, match="must match"):
        conditional_reserve_violation_rate([30.0], reserve_thresholds_wh=[20.0, 40.0])


def test_sample_dist_normal_seeded() -> None:
    rng = random.Random(42)
    dist = NormalDistribution(kind="normal", mean=10.0, std=1.0)
    v = sample_dist(rng, dist)
    assert isinstance(v, float)


def test_sample_dist_uniform_seeded() -> None:
    rng = random.Random(42)
    dist = UniformDistribution(kind="uniform", low=5.0, high=15.0)
    v = sample_dist(rng, dist)
    assert 5.0 <= v < 15.0


def test_sample_optional_none_dist_returns_none() -> None:
    rng = random.Random(0)
    assert sample_optional(rng, None) is None


def test_sample_positive_optional_rejects_nonpositive_draw() -> None:
    rng = random.Random(0)
    dist = NormalDistribution(kind="normal", mean=-1000.0, std=0.001)
    with pytest.raises(ValueError, match="greater than 0"):
        sample_positive_optional(rng, dist)


# ---------------------------------------------------------------------------
# curves.py — EnergyDrainCurve
# ---------------------------------------------------------------------------


def _two_leg_curve() -> EnergyDrainCurve:
    return EnergyDrainCurve(
        legs=(
            EnergyLegDrain(duration_s=60.0, energy_wh=10.0),
            EnergyLegDrain(duration_s=120.0, energy_wh=20.0),
        )
    )


def test_energy_drain_curve_total_duration() -> None:
    curve = _two_leg_curve()
    assert curve.total_duration_s == 180.0


def test_energy_drain_curve_at_start() -> None:
    assert _two_leg_curve().energy_consumed_at(0.0) == 0.0


def test_energy_drain_curve_at_end_of_first_leg() -> None:
    assert _two_leg_curve().energy_consumed_at(60.0) == 10.0


def test_energy_drain_curve_midway_through_first_leg() -> None:
    consumed = _two_leg_curve().energy_consumed_at(30.0)
    assert abs(consumed - 5.0) < 1e-9


def test_energy_drain_curve_at_total_duration() -> None:
    curve = _two_leg_curve()
    assert abs(curve.energy_consumed_at(180.0) - 30.0) < 1e-9


def test_energy_drain_curve_past_end_clamps() -> None:
    curve = _two_leg_curve()
    assert abs(curve.energy_consumed_at(999.0) - 30.0) < 1e-9


def test_energy_drain_curve_zero_duration_leg_returns_full_energy() -> None:
    curve = EnergyDrainCurve(legs=(EnergyLegDrain(duration_s=0.0, energy_wh=5.0),))
    assert curve.energy_consumed_at(0.0) == 5.0


# ---------------------------------------------------------------------------
# curves.py — PositionInterpolator
# ---------------------------------------------------------------------------


def _make_leg(
    start_lat: float, start_lon: float, end_lat: float, end_lon: float, time_s: float
) -> object:
    from bvlos_sim.estimator.core.results import LegEstimate
    from bvlos_sim.estimator.core.enums import LegPhase

    return LegEstimate(
        leg_index=0,
        route_item_index=0,
        route_item_id="wp1",
        action="waypoint",
        phase=LegPhase.TRANSIT,
        start_lat=start_lat,
        start_lon=start_lon,
        start_alt_amsl_m=100.0,
        end_lat=end_lat,
        end_lon=end_lon,
        end_alt_amsl_m=100.0,
        horizontal_distance_m=1000.0,
        vertical_delta_m=0.0,
        vertical_distance_m=0.0,
        path_distance_m=1000.0,
        time_s=time_s,
    )


def test_position_interpolator_no_legs_returns_fallback() -> None:
    pos = PositionInterpolator(legs=[], fallback_lat=52.0, fallback_lon=4.0)
    assert pos.at(0.0) == (52.0, 4.0)
    assert pos.at(999.0) == (52.0, 4.0)


def test_position_interpolator_at_start() -> None:
    leg = _make_leg(52.0, 4.0, 52.1, 4.1, time_s=100.0)
    pos = PositionInterpolator(legs=[leg], fallback_lat=0.0, fallback_lon=0.0)
    lat, lon = pos.at(0.0)
    assert abs(lat - 52.0) < 1e-9
    assert abs(lon - 4.0) < 1e-9


def test_position_interpolator_at_midpoint() -> None:
    leg = _make_leg(52.0, 4.0, 52.2, 4.2, time_s=100.0)
    pos = PositionInterpolator(legs=[leg], fallback_lat=0.0, fallback_lon=0.0)
    lat, lon = pos.at(50.0)
    assert lat == pytest.approx(52.1000433, abs=1e-6)
    assert lon == pytest.approx(4.0997769, abs=1e-6)


def test_position_interpolator_past_end_returns_last_position() -> None:
    leg = _make_leg(52.0, 4.0, 52.2, 4.2, time_s=100.0)
    pos = PositionInterpolator(legs=[leg], fallback_lat=0.0, fallback_lon=0.0)
    lat, lon = pos.at(999.0)
    assert abs(lat - 52.2) < 1e-9
    assert abs(lon - 4.2) < 1e-9


def test_position_interpolator_crosses_antimeridian_geodesically() -> None:
    leg = _make_leg(0.0, 179.0, 0.0, -179.0, time_s=100.0)
    pos = PositionInterpolator(legs=[leg], fallback_lat=0.0, fallback_lon=0.0)

    lat, lon = pos.at(50.0)

    assert lat == pytest.approx(0.0, abs=1e-9)
    assert abs(lon) == pytest.approx(180.0, abs=1e-9)


def test_geographic_mean_handles_antimeridian() -> None:
    lat, lon = _geographic_mean([(10.0, 179.0), (10.0, -179.0)])

    assert lat == pytest.approx(10.0014925, abs=1e-6)
    assert abs(lon) == pytest.approx(180.0, abs=1e-9)


# ---------------------------------------------------------------------------
# curves.py — timeline_steps
# ---------------------------------------------------------------------------


def test_timeline_steps_zero_or_negative_returns_single_zero() -> None:
    assert timeline_steps(0.0, 1.0) == [0.0]
    assert timeline_steps(-1.0, 1.0) == [0.0]


def test_timeline_steps_exact_multiple() -> None:
    steps = timeline_steps(3.0, 1.0)
    assert steps == [0.0, 1.0, 2.0, 3.0]


def test_timeline_steps_non_multiple_appends_t_max() -> None:
    steps = timeline_steps(2.5, 1.0)
    assert steps[-1] == pytest.approx(2.5)
    assert len(steps) == 4  # 0, 1, 2, 2.5


def test_timeline_steps_are_non_decreasing() -> None:
    steps = timeline_steps(10.3, 1.5)
    assert all(steps[i] <= steps[i + 1] for i in range(len(steps) - 1))


# ---------------------------------------------------------------------------
# propagator_ekf.py — process-noise units
# ---------------------------------------------------------------------------


def _unaided_tracker(accuracy_m: float) -> EstimatedStateTracker:
    """A tracker whose GPS never produces a fix, so only drift moves it."""

    return EstimatedStateTracker.initial(
        true_lat=52.0,
        true_lon=4.0,
        battery_cap_wh=900.0,
        sensors=SensorProfile(
            gps=GpsModel(
                horizontal_accuracy_m=accuracy_m,
                availability=0.0,
                fix_rate_hz=5.0,
            )
        ),
    )


def _drift_for(accuracy_m: float, *, seconds: float, dt_s: float) -> float:
    """RMS unaided position error after `seconds`, over a fixed seed sweep."""

    errors = []
    for seed in range(120):
        tracker = _unaided_tracker(accuracy_m)
        rng = random.Random(seed)
        for step_index in range(round(seconds / dt_s)):
            tracker.step(
                step_index=step_index,
                dt_s=dt_s,
                true_lat=52.0,
                true_lon=4.0,
                true_energy_consumed_since_last_wh=0.0,
                rng=rng,
            )
        errors.append(tracker.position_error_m(52.0, 4.0))
    return math.sqrt(sum(error * error for error in errors) / len(errors))


def test_dead_reckoning_drift_is_independent_of_gps_measurement_noise() -> None:
    """Process noise was taken from the measurement-noise parameter.

    ``horizontal_accuracy_m`` is the receiver's 1-sigma fix noise and is the
    filter's R. Using it as the prediction step's Q made the airframe's
    dead-reckoning quality a property of the receiver: with ``availability=0``,
    where no fix is ever produced and the parameter can have no physical effect
    at all, raising it from 2.5 m to 50 m moved the 400 s unaided drift from
    about 70 m RMS to about 1400 m RMS.
    """

    accurate = _drift_for(2.5, seconds=400.0, dt_s=1.0)
    noisy = _drift_for(50.0, seconds=400.0, dt_s=1.0)

    assert accurate == pytest.approx(noisy)
    # And the drift is still a real process: the estimate does degrade unaided.
    assert accurate > 0.0


def test_dead_reckoning_drift_variance_is_a_rate_per_second() -> None:
    """``P += q * dt_s`` only integrates a rate if q is a variance per second.

    q was computed as ``(horizontal_accuracy_m * deg/m) ** 2``, a plain
    variance in deg^2, so the "per_s" in its name was carried by an unwritten
    one second. The invariant that catches it: covariance growth must be
    proportional to elapsed time and independent of how that time is stepped.
    """

    long_step = _unaided_tracker(2.5)
    short_steps = _unaided_tracker(2.5)
    rng = random.Random(0)

    long_step.step(
        step_index=0,
        dt_s=8.0,
        true_lat=52.0,
        true_lon=4.0,
        true_energy_consumed_since_last_wh=0.0,
        rng=rng,
    )
    for step_index in range(8):
        short_steps.step(
            step_index=step_index,
            dt_s=1.0,
            true_lat=52.0,
            true_lon=4.0,
            true_energy_consumed_since_last_wh=0.0,
            rng=rng,
        )

    assert long_step.P_lat == pytest.approx(short_steps.P_lat)
    initial_P = _unaided_tracker(2.5).P_lat
    growth_deg2 = long_step.P_lat - initial_P
    expected_rate_deg2_per_s = (_DEAD_RECKONING_DRIFT_M_PER_ROOT_S * _DEG_PER_M) ** 2
    assert growth_deg2 == pytest.approx(expected_rate_deg2_per_s * 8.0)
