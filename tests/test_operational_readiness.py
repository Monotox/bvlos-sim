"""Direct tests for the fail-closed GO/NO-GO gate.

``evaluate_operational_readiness`` is the function the whole tool exists to
serve, and it was reachable only through end-to-end paths where a mission-level
failure masked the per-category branches. Mutation testing showed the cost:
disabling the entire ``elif not check.is_feasible`` branch, or moving the iGRC
limit from ``> 7`` to ``> 8``, left all 1834 tests green.

These tests feed the gate one hand-mutated category at a time against a real GO
baseline and assert the exact payload, so a regression in any single branch
fails here rather than silently widening what earns a GO.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from bvlos_sim.adapters.cli import app
from bvlos_sim.adapters.operational_readiness import (
    OperationalVerdict,
    evaluate_operational_readiness,
)
from bvlos_sim.estimator.core.results import MissionEstimate

from tests.test_go_reference_mission import CALIBRATION, MISSION, VEHICLE

runner = CliRunner()


@pytest.fixture(scope="module")
def baseline() -> MissionEstimate:
    """A genuine complete-evidence estimate that the gate passes."""
    result = runner.invoke(
        app,
        [
            "estimate",
            str(MISSION),
            str(VEHICLE),
            "--calibration",
            str(CALIBRATION),
            "--format",
            "json",
        ],
    )
    assert result.stdout, result.output
    return MissionEstimate.model_validate(json.loads(result.stdout)["result"])


def test_baseline_is_go(baseline: MissionEstimate) -> None:
    readiness = evaluate_operational_readiness(baseline)
    assert readiness.is_go is True
    assert readiness.verdict is OperationalVerdict.GO
    assert readiness.missing_evidence == []
    assert readiness.failed_checks == []


# --- missing evidence -----------------------------------------------------

_CATEGORIES = (
    "energy",
    "geofence",
    "landing_zone",
    "resource",
    "link",
    "obstacle",
    "weather",
)


@pytest.mark.parametrize("category", _CATEGORIES)
def test_absent_category_is_missing_evidence(
    baseline: MissionEstimate, category: str
) -> None:
    readiness = evaluate_operational_readiness(
        baseline.model_copy(update={category: None})
    )
    assert category in readiness.missing_evidence
    assert readiness.is_go is False


def test_absent_rth_is_missing_evidence(baseline: MissionEstimate) -> None:
    readiness = evaluate_operational_readiness(
        baseline.model_copy(update={"rth_is_feasible": None})
    )
    assert "rth" in readiness.missing_evidence
    assert readiness.is_go is False


def test_absent_ground_risk_is_missing_evidence(baseline: MissionEstimate) -> None:
    readiness = evaluate_operational_readiness(
        baseline.model_copy(update={"ground_risk": None})
    )
    assert "ground_risk" in readiness.missing_evidence
    assert readiness.is_go is False


# --- failed checks --------------------------------------------------------


@pytest.mark.parametrize("category", _CATEGORIES)
def test_infeasible_category_fails_the_gate(
    baseline: MissionEstimate, category: str
) -> None:
    """The branch a surviving mutant proved untested: infeasible must block GO."""
    check = getattr(baseline, category)
    readiness = evaluate_operational_readiness(
        baseline.model_copy(
            update={category: check.model_copy(update={"is_feasible": False})}
        )
    )
    assert category in readiness.failed_checks
    assert readiness.is_go is False
    assert readiness.verdict is OperationalVerdict.NO_GO


def test_infeasible_rth_fails_the_gate(baseline: MissionEstimate) -> None:
    readiness = evaluate_operational_readiness(
        baseline.model_copy(update={"rth_is_feasible": False})
    )
    assert "rth" in readiness.failed_checks
    assert readiness.is_go is False


# --- ground risk boundary -------------------------------------------------


@pytest.mark.parametrize(
    ("igrc", "expected_go"),
    [(6, True), (7, True), (8, False), (9, False)],
)
def test_igrc_specific_category_boundary(
    baseline: MissionEstimate, igrc: int, expected_go: bool
) -> None:
    """iGRC 7 is the last value inside the specific-category envelope."""
    readiness = evaluate_operational_readiness(
        baseline.model_copy(
            update={
                "ground_risk": baseline.ground_risk.model_copy(
                    update={"mission_igrc": igrc}
                )
            }
        )
    )
    assert readiness.is_go is expected_go
    assert ("ground_risk" in readiness.failed_checks) is not expected_go


@pytest.mark.parametrize("buffer_m", [0.0, -1.0])
def test_unbuffered_ground_risk_is_not_evidence(
    baseline: MissionEstimate, buffer_m: float
) -> None:
    """Centerline sampling is a diagnostic, so it cannot stand in as evidence."""
    readiness = evaluate_operational_readiness(
        baseline.model_copy(
            update={
                "ground_risk": baseline.ground_risk.model_copy(
                    update={"population_assessment_buffer_m": buffer_m}
                )
            }
        )
    )
    assert "ground_risk_footprint" in readiness.missing_evidence
    assert readiness.is_go is False


# --- totals guard ---------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    [
        "total_horizontal_distance_m",
        "total_vertical_distance_m",
        "total_path_distance_m",
        "total_time_s",
    ],
)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1.0])
def test_non_finite_or_negative_totals_fail(
    baseline: MissionEstimate, field: str, value: float
) -> None:
    readiness = evaluate_operational_readiness(
        baseline.model_copy(update={field: value})
    )
    assert "estimate_totals" in readiness.failed_checks
    assert readiness.is_go is False


# --- coverage consistency -------------------------------------------------


def test_energy_coverage_mismatch_fails(baseline: MissionEstimate) -> None:
    """Energy that skipped a leg must not read as a whole-mission pass."""
    energy = baseline.energy
    readiness = evaluate_operational_readiness(
        baseline.model_copy(
            update={"energy": energy.model_copy(update={"legs": energy.legs[:-1]})}
        )
    )
    assert "energy_coverage" in readiness.failed_checks
    assert readiness.is_go is False


def test_ground_risk_coverage_mismatch_fails(baseline: MissionEstimate) -> None:
    ground_risk = baseline.ground_risk
    readiness = evaluate_operational_readiness(
        baseline.model_copy(
            update={
                "ground_risk": ground_risk.model_copy(
                    update={"legs": ground_risk.legs[:-1]}
                )
            }
        )
    )
    assert "ground_risk_coverage" in readiness.failed_checks
    assert readiness.is_go is False


@pytest.mark.parametrize("category", ["geofence", "obstacle", "weather"])
def test_partial_leg_coverage_fails(baseline: MissionEstimate, category: str) -> None:
    check = getattr(baseline, category)
    readiness = evaluate_operational_readiness(
        baseline.model_copy(
            update={
                category: check.model_copy(
                    update={"checked_leg_count": check.checked_leg_count - 1}
                )
            }
        )
    )
    assert f"{category}_coverage" in readiness.failed_checks
    assert readiness.is_go is False


def test_landing_zone_with_no_checked_states_fails(baseline: MissionEstimate) -> None:
    landing_zone = baseline.landing_zone
    readiness = evaluate_operational_readiness(
        baseline.model_copy(
            update={
                "landing_zone": landing_zone.model_copy(
                    update={"checked_state_count": 0, "states": []}
                )
            }
        )
    )
    assert "landing_zone_coverage" in readiness.failed_checks
    assert readiness.is_go is False


# --- resource and link selection -----------------------------------------


@pytest.mark.parametrize(
    ("category", "id_field"),
    [("resource", "selected_resource_id"), ("link", "selected_link_id")],
)
def test_nothing_selected_fails(
    baseline: MissionEstimate, category: str, id_field: str
) -> None:
    check = getattr(baseline, category)
    readiness = evaluate_operational_readiness(
        baseline.model_copy(
            update={category: check.model_copy(update={id_field: None})}
        )
    )
    assert category in readiness.failed_checks
    assert readiness.is_go is False


@pytest.mark.parametrize(
    ("category", "id_field"),
    [("resource", "selected_resource_id"), ("link", "selected_link_id")],
)
def test_selection_without_a_matching_feasible_system_fails(
    baseline: MissionEstimate, category: str, id_field: str
) -> None:
    """A selected id that no feasible system backs is a coverage failure."""
    check = getattr(baseline, category)
    readiness = evaluate_operational_readiness(
        baseline.model_copy(
            update={category: check.model_copy(update={id_field: "no-such-system"})}
        )
    )
    assert f"{category}_coverage" in readiness.failed_checks
    assert readiness.is_go is False


# --- warnings -------------------------------------------------------------


def test_unaccepted_warning_blocks_go(baseline: MissionEstimate) -> None:
    from bvlos_sim.estimator.core.enums import WarningCode
    from bvlos_sim.estimator.core.results import EstimatorWarning

    readiness = evaluate_operational_readiness(
        baseline.model_copy(
            update={
                "warnings": [
                    EstimatorWarning(
                        code=WarningCode.DEPARTURE_TIME_MISSING, message="test"
                    )
                ]
            }
        )
    )
    assert "warnings" in readiness.failed_checks
    assert readiness.is_go is False


def test_accepted_warning_is_acknowledged_not_failed(
    baseline: MissionEstimate,
) -> None:
    from bvlos_sim.estimator.core.enums import WarningCode
    from bvlos_sim.estimator.core.results import EstimatorWarning

    code = WarningCode.DEPARTURE_TIME_MISSING
    readiness = evaluate_operational_readiness(
        baseline.model_copy(
            update={
                "warnings": [EstimatorWarning(code=code, message="test")],
                "metadata": {**baseline.metadata, "accepted_warning_codes": str(code)},
            }
        )
    )
    assert readiness.failed_checks == []
    assert str(code) in readiness.acknowledged_warning_codes
    assert readiness.is_go is True


def test_no_estimate_at_all_is_missing_evidence() -> None:
    readiness = evaluate_operational_readiness(None)
    assert readiness.missing_evidence == ["estimate"]
    assert readiness.is_go is False
