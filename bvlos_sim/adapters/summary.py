"""Single-line summary rendering for estimator and scenario results."""

from collections.abc import Iterable

from bvlos_sim.adapters.operational_readiness import (
    OperationalReadiness,
    evaluate_operational_readiness,
)
from bvlos_sim.estimator.core.enums import (
    NON_WAIVABLE_WARNING_CODES,
    AssertionOutcome,
    EstimateStatus,
    FailureCode,
    ScenarioStatus,
)
from bvlos_sim.estimator.core.results import EnergyEstimate, MissionEstimate, EstimatorWarning
from bvlos_sim.estimator.core.uncertainty import MonteCarloResult
from bvlos_sim.schemas.stochastic import StochasticPropagationResult
from bvlos_sim.estimator.core.scenario import (
    CommsLinkPolicyOutcome,
    ScenarioAssertionResult,
    ScenarioEventOutcome,
    ScenarioResult,
)

_FIELD_SEPARATOR = "   "
_MINUS_SIGN = "\u2212"
_ESTIMATE_STATUS_LABELS: dict[EstimateStatus, str] = {
    EstimateStatus.SUCCESS: "FEASIBLE",
    EstimateStatus.INFEASIBLE: "INFEASIBLE",
    EstimateStatus.ERROR: "ERROR",
}
_SCENARIO_STATUS_LABELS: dict[ScenarioStatus, str] = {
    ScenarioStatus.PASSED: "PASSED",
    ScenarioStatus.FAILED: "FAILED",
    ScenarioStatus.ERROR: "ERROR",
}


# Name evaluate_operational_readiness() gives the roll-up of every warning the
# run has not accepted. It is the one failed check --engineering-only may relax,
# and only down to the codes that cannot be waived at all.
WARNINGS_READINESS_CHECK = "warnings"


def engineering_only_blockers(readiness: OperationalReadiness) -> list[str]:
    """Return what still blocks success once missing evidence is forgiven.

    ``--engineering-only`` exists to analyse a run whose operational evidence
    has not been assembled yet, so it forgives missing evidence and the warnings
    it is expected to produce along the way. It cannot forgive a check that ran
    and failed, and it cannot forgive a non-waivable warning code: those report
    the aircraft exceeding a limit its own profile declares, or evidence failing
    its own invariants, which is why the mission schema refuses to let an
    operator accept them either.

    This is the floor ``estimate`` has always applied. ``batch`` and
    ``scenario`` passed the flag straight through and dropped it, so a mission
    carrying ``GEOFENCE_ZERO_ZONES`` exited 10 through ``estimate
    --engineering-only`` and 0 through ``batch --engineering-only``, and
    ``--format summary`` printed ``FEASIBLE`` beside exit 10 because the token
    came from the raw estimator status. Taking a readiness rather than an
    estimate lets the scenario surfaces, whose readiness also carries the
    scenario's own assertion evidence, share the one rule.
    """
    blockers = [
        check
        for check in readiness.failed_checks
        if check != WARNINGS_READINESS_CHECK
    ]
    blockers.extend(
        code for code in readiness.warning_codes if code in NON_WAIVABLE_WARNING_CODES
    )
    return blockers


def readiness_is_acceptable(
    readiness: OperationalReadiness,
    *,
    engineering_only: bool,
) -> bool:
    """Whether a readiness verdict clears the bar the caller asked for."""
    if engineering_only:
        return not engineering_only_blockers(readiness)
    return readiness.is_go


def _join_fields(fields: Iterable[str | None]) -> str:
    return _FIELD_SEPARATOR.join(field for field in fields if field is not None)


def _format_signed_decimal(value: float) -> str:
    formatted = f"{abs(value):.1f}"
    prefix = _MINUS_SIGN if value < 0 else ""
    return f"{prefix}{formatted}"


def _reserve_margin_percent(energy: EnergyEstimate | None) -> float | None:
    if energy is None:
        return None
    if energy.reserve_threshold_wh == 0:
        return None
    return (energy.reserve_at_landing_wh / energy.reserve_threshold_wh - 1) * 100


def _reserve_margin_field(energy: EnergyEstimate | None) -> str | None:
    reserve_margin_pct = _reserve_margin_percent(energy)
    if reserve_margin_pct is None:
        return None
    return f"reserve {_format_signed_decimal(reserve_margin_pct)} %"


def _flight_time_field(total_time_s: float) -> str | None:
    if total_time_s == 0:
        return None
    minutes = int(total_time_s // 60)
    seconds = int(total_time_s % 60)
    return f"flight {minutes}m {seconds:02d}s"


def operational_status_label(
    estimate: MissionEstimate,
    *,
    engineering_only: bool = False,
) -> str:
    """Return the status token every estimate renderer must print.

    ``docs/design.md`` makes "no renderer-dependent verdicts" a versioned
    contract, but the summary line reported the raw estimator status while the
    checklist card and the batch table applied the fail-closed readiness gate.
    One mission therefore printed ``FEASIBLE`` through ``--format summary``,
    ``Status: NO-GO`` through ``--format checklist`` and ``INFEASIBLE`` through
    ``batch`` — all three exiting 10. The summary line is the one an operator
    reads at the flight line, and it was the one claiming the mission was good
    to go.

    The token is the first whitespace-delimited field of the summary line so a
    caller can compare it exactly. Substring matching is not safe here and
    never was: ``"INFEASIBLE".find("FEASIBLE")`` succeeds, so a shell script
    grepping for ``FEASIBLE`` reads every rejected mission as a pass. Take
    ``line.split()[0]`` (``awk '{print $1}'``) and compare for equality.

    ``engineering_only`` mirrors the non-operational analysis mode of
    ``estimate`` and ``batch``. It relaxes the gate to exactly what those
    callers gate their exit code on — see :func:`engineering_only_blockers` —
    and not to the raw estimator status. Reading the raw status printed
    ``FEASIBLE`` beside exit 10 for a mission carrying a non-waivable warning,
    reintroducing the renderer/verdict split this function exists to close.
    """
    if estimate.status == EstimateStatus.SUCCESS and not readiness_is_acceptable(
        evaluate_operational_readiness(estimate),
        engineering_only=engineering_only,
    ):
        return _ESTIMATE_STATUS_LABELS[EstimateStatus.INFEASIBLE]
    return _ESTIMATE_STATUS_LABELS.get(estimate.status, "ERROR")


def _failure_code(estimate: MissionEstimate) -> FailureCode | None:
    return estimate.failure.code if estimate.failure is not None else None


def _failure_field(estimate: MissionEstimate) -> str | None:
    code = _failure_code(estimate)
    return f"[{code.name}]" if code is not None else None


def _warnings_field(warnings: list[EstimatorWarning]) -> str | None:
    n = len(warnings)
    return f"warnings {n}" if n > 0 else None


def _weather_field(estimate: MissionEstimate) -> str | None:
    weather = estimate.weather
    if weather is None or weather.is_feasible:
        return None
    return "weather FAIL"


def _obstacle_field(estimate: MissionEstimate) -> str | None:
    obstacle = estimate.obstacle
    if obstacle is None or obstacle.is_feasible:
        return None
    return "obstacle FAIL"


def _rth_field(estimate: MissionEstimate) -> str | None:
    if estimate.rth_is_feasible is False:
        return "RTH infeasible"
    return None


def format_estimate_summary(
    estimate: MissionEstimate,
    *,
    engineering_only: bool = False,
) -> str:
    """Format an estimate as a single summary line."""
    return _join_fields(
        (
            operational_status_label(estimate, engineering_only=engineering_only),
            _reserve_margin_field(estimate.energy),
            _flight_time_field(estimate.total_time_s),
            _weather_field(estimate),
            _obstacle_field(estimate),
            _rth_field(estimate),
            _warnings_field(estimate.warnings),
            _failure_field(estimate),
        )
    )


def _passed_assertion_count(assertions: Iterable[ScenarioAssertionResult]) -> int:
    return sum(assertion.outcome == AssertionOutcome.PASSED for assertion in assertions)


def _scenario_status_field(result: ScenarioResult) -> str:
    status = _SCENARIO_STATUS_LABELS.get(result.status, "FAILED")
    if result.status == ScenarioStatus.ERROR:
        return status
    passed_count = _passed_assertion_count(result.assertion_results)
    total_count = len(result.assertion_results)
    return f"{status} {passed_count}/{total_count}"


def _policy_outcome(
    event_outcomes: Iterable[ScenarioEventOutcome],
) -> CommsLinkPolicyOutcome | None:
    return next(
        (
            outcome.policy_outcome
            for outcome in event_outcomes
            if outcome.policy_outcome is not None
        ),
        None,
    )


def _policy_action_field(result: ScenarioResult) -> str | None:
    policy = _policy_outcome(result.event_outcomes)
    if policy is None:
        return None
    return f"policy {policy.action.upper()}"


def _first_failed_assertion(
    assertions: Iterable[ScenarioAssertionResult],
) -> ScenarioAssertionResult | None:
    return next(
        (
            assertion
            for assertion in assertions
            if assertion.outcome == AssertionOutcome.FAILED
        ),
        None,
    )


def _unsupported_assertion_field(
    assertions: Iterable[ScenarioAssertionResult],
) -> str | None:
    count = sum(a.outcome == AssertionOutcome.UNSUPPORTED for a in assertions)
    return f"[{count} unsupported]" if count > 0 else None


def _failed_assertion_field(result: ScenarioResult) -> str | None:
    assertion = _first_failed_assertion(result.assertion_results)
    if assertion is None:
        return None
    assertion_field = assertion.field_path or assertion.assertion_id
    return f"[ASSERTION: {assertion_field}]"


def _estimate_fields(estimate: MissionEstimate | None) -> tuple[str | None, str | None]:
    if estimate is None:
        return None, None
    return (
        _reserve_margin_field(estimate.energy),
        _flight_time_field(estimate.total_time_s),
    )


def format_uncertainty_summary(result: MonteCarloResult) -> str:
    """Format a diagnostic sampled-parameter result as a single summary line."""
    pass_rate = result.modeled_constraint_pass_rate
    pass_rate_field = (
        f"modeled_pass {pass_rate * 100:.0f}%" if pass_rate is not None else None
    )
    reserve = result.reserve_at_mission_end_wh
    reserve_field: str | None = None
    if reserve is not None:
        reserve_field = (
            f"conditional_end_energy p5 {reserve.p5:.1f} Wh   "
            f"p50 {reserve.p50:.1f} Wh"
            f"   p95 {reserve.p95:.1f} Wh"
        )
    time_field: str | None = None
    if result.total_time_s is not None:
        minutes = int(result.total_time_s.p50 // 60)
        seconds = int(result.total_time_s.p50 % 60)
        time_field = f"time p50 {minutes}m {seconds:02d}s"
    samples_field = f"n={result.modeled_pass_sample_count}"
    infeasible_field = (
        f"infeasible={result.infeasible_sample_count}"
        if result.infeasible_sample_count > 0
        else None
    )
    failed_field = (
        f"failed={result.failed_sample_count}"
        if result.failed_sample_count > 0
        else None
    )
    return _join_fields(
        (
            "DIAGNOSTIC",
            pass_rate_field,
            reserve_field,
            time_field,
            samples_field,
            infeasible_field,
            failed_field,
        )
    )


def format_stochastic_summary(result: StochasticPropagationResult) -> str:
    """Format a diagnostic stochastic result as a single summary line."""
    pass_rate = result.modeled_constraint_pass_rate
    pass_rate_field = (
        f"modeled_pass {pass_rate * 100:.0f}%" if pass_rate is not None else None
    )
    reserve = result.reserve_at_mission_end_wh
    reserve_field: str | None = None
    if reserve is not None:
        reserve_field = (
            f"conditional_reserve p5 {reserve.p5:.1f} Wh   p50 {reserve.p50:.1f} Wh"
            f"   p95 {reserve.p95:.1f} Wh"
        )
    time_field: str | None = None
    total_time = result.baseline.total_time_s
    if total_time:
        minutes = int(total_time // 60)
        seconds = int(total_time % 60)
        time_field = f"time {minutes}m {seconds:02d}s"
    samples_field = f"n={result.sample_count}"
    failed_field = (
        f"failed={result.failed_sample_count}"
        if result.failed_sample_count > 0
        else None
    )
    infeasible_field = (
        f"infeasible={result.infeasible_sample_count}"
        if result.infeasible_sample_count > 0
        else None
    )
    spatial_field = (
        f"spatial_infeasible={result.spatial_infeasible_count}"
        if result.spatial_infeasible_count > 0
        else None
    )
    return _join_fields(
        (
            "DIAGNOSTIC",
            pass_rate_field,
            reserve_field,
            time_field,
            samples_field,
            infeasible_field,
            failed_field,
            spatial_field,
        )
    )


def format_scenario_summary(result: ScenarioResult) -> str:
    """Format a scenario result as a single summary line."""
    reserve_field, flight_time_field = _estimate_fields(result.estimate)
    warnings = result.estimate.warnings if result.estimate is not None else []
    return _join_fields(
        (
            _scenario_status_field(result),
            reserve_field,
            flight_time_field,
            _warnings_field(warnings),
            _policy_action_field(result),
            _failed_assertion_field(result),
            _unsupported_assertion_field(result.assertion_results),
        )
    )
