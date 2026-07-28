"""Tests for --operator-id/--generated-at provenance flags and --no-clobber."""

import json
import warnings
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bvlos_sim.adapters import version as version_module
from bvlos_sim.adapters.cli import CliExitCode, app
from bvlos_sim.adapters.version import (
    TOOL_VERSION_ENV,
    resolved_package_version,
    tool_version,
)

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "golden"
MISSION = FIXTURE_ROOT / "success" / "mission.yaml"
VEHICLE = FIXTURE_ROOT / "success" / "vehicle.yaml"
SCENARIO = FIXTURE_ROOT / "scenarios" / "passed" / "scenario.yaml"

runner = CliRunner()


# --- provenance identity flags --------------------------------------------


def test_estimate_records_operator_id_and_generated_at() -> None:
    result = runner.invoke(
        app,
        [
            "estimate",
            str(MISSION),
            str(VEHICLE),
            "--operator-id",
            "ops-anna",
            "--generated-at",
            "2026-07-23T10:00:00Z",
        ],
    )

    metadata = json.loads(result.output)["result"]["metadata"]
    assert metadata["operator_id"] == "ops-anna"
    assert metadata["generated_at"] == "2026-07-23T10:00:00Z"


def test_estimate_metadata_absent_by_default_and_byte_identical() -> None:
    first = runner.invoke(app, ["estimate", str(MISSION), str(VEHICLE)])
    second = runner.invoke(app, ["estimate", str(MISSION), str(VEHICLE)])

    metadata = json.loads(first.output)["result"]["metadata"]
    assert "operator_id" not in metadata
    assert "generated_at" not in metadata
    assert first.output == second.output


def test_estimate_generated_at_now_resolves_to_utc_iso8601() -> None:
    result = runner.invoke(
        app,
        ["estimate", str(MISSION), str(VEHICLE), "--generated-at", "now"],
    )

    generated_at = json.loads(result.output)["result"]["metadata"]["generated_at"]
    assert generated_at.endswith("Z")
    parsed = datetime.fromisoformat(generated_at)
    assert parsed.tzinfo is not None


def test_estimate_rejects_invalid_generated_at() -> None:
    result = runner.invoke(
        app,
        ["estimate", str(MISSION), str(VEHICLE), "--generated-at", "yesterday"],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)


def test_scenario_records_provenance_metadata() -> None:
    result = runner.invoke(
        app,
        [
            "scenario",
            str(SCENARIO),
            "--operator-id",
            "ops-anna",
            "--generated-at",
            "2026-07-23T10:00:00Z",
        ],
    )

    metadata = json.loads(result.output)["estimate"]["metadata"]
    assert metadata["operator_id"] == "ops-anna"
    assert metadata["generated_at"] == "2026-07-23T10:00:00Z"


def test_scenario_metadata_absent_by_default() -> None:
    result = runner.invoke(app, ["scenario", str(SCENARIO)])

    metadata = json.loads(result.output)["estimate"]["metadata"]
    assert "operator_id" not in metadata
    assert "generated_at" not in metadata


def test_sitl_records_provenance_metadata() -> None:
    result = runner.invoke(
        app,
        [
            "sitl",
            str(SCENARIO),
            "--operator-id",
            "ops-anna",
            "--generated-at",
            "2026-07-23T10:00:00Z",
        ],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    metadata = json.loads(result.output)["metadata"]
    assert metadata["operator_id"] == "ops-anna"
    assert metadata["generated_at"] == "2026-07-23T10:00:00Z"


def test_sitl_metadata_absent_by_default() -> None:
    result = runner.invoke(app, ["sitl", str(SCENARIO)])

    assert result.exit_code == int(CliExitCode.SUCCESS)
    metadata = json.loads(result.output)["metadata"]
    assert "operator_id" not in metadata
    assert "generated_at" not in metadata


def test_sitl_rejects_invalid_generated_at() -> None:
    result = runner.invoke(
        app,
        ["sitl", str(SCENARIO), "--generated-at", "not-a-timestamp"],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    payload = json.loads(result.output)
    assert payload["command"] == "sitl"
    assert payload["status"] == "error"


# --- --no-clobber ----------------------------------------------------------


def test_estimate_no_clobber_refuses_existing_output(tmp_path: Path) -> None:
    output = tmp_path / "envelope.json"
    output.write_text("sentinel", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "estimate",
            str(MISSION),
            str(VEHICLE),
            "--output",
            str(output),
            "--no-clobber",
        ],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert output.read_text(encoding="utf-8") == "sentinel"
    payload = json.loads(result.output)
    assert payload["command"] == "estimate"
    assert payload["status"] == "error"
    assert "--no-clobber" in payload["message"]


def test_estimate_no_clobber_allows_new_output_file(tmp_path: Path) -> None:
    output = tmp_path / "envelope.json"

    result = runner.invoke(
        app,
        [
            "estimate",
            str(MISSION),
            str(VEHICLE),
            "--engineering-only",
            "--output",
            str(output),
            "--no-clobber",
        ],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["schema_version"] == "estimator-envelope.v11"


def test_estimate_overwrites_existing_output_without_no_clobber(
    tmp_path: Path,
) -> None:
    output = tmp_path / "envelope.json"
    output.write_text("sentinel", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "estimate",
            str(MISSION),
            str(VEHICLE),
            "--engineering-only",
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert output.read_text(encoding="utf-8") != "sentinel"


def test_sitl_no_clobber_refuses_existing_output(tmp_path: Path) -> None:
    output = tmp_path / "evidence.json"
    output.write_text("sentinel", encoding="utf-8")

    result = runner.invoke(
        app,
        ["sitl", str(SCENARIO), "--output", str(output), "--no-clobber"],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert output.read_text(encoding="utf-8") == "sentinel"
    payload = json.loads(result.output)
    assert payload["command"] == "sitl"
    assert "--no-clobber" in payload["message"]


# --- tool_version is provenance, not configuration ------------------------


@pytest.fixture
def refusing_tool_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """Put the process on the non-test branch with a stale override exported."""
    monkeypatch.setattr(version_module, "_running_under_pytest", lambda: False)
    monkeypatch.setattr(version_module, "_override_refusal_reported", False)
    monkeypatch.setenv(TOOL_VERSION_ENV, "99.99.99-EVIL")


def test_tool_version_refuses_an_environment_override_outside_the_test_suite(
    refusing_tool_version: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``BVLOS_SIM_TOOL_VERSION`` silently relabelled every artifact it touched.

    ``tool_version`` is the one field in an evidence bundle that says which
    code produced the sha256 provenance beside it, and it was read straight
    from the ambient environment with no validation and no marker. Exporting
    ``BVLOS_SIM_TOOL_VERSION=99.99.99-EVIL`` forged it, and a stale value left
    in a batch worker's shell profile mislabelled every artifact that worker
    wrote — which ``docs/tickets/103`` could only warn about in prose.
    """
    reported = tool_version()

    assert reported == resolved_package_version()
    assert reported != "99.99.99-EVIL"
    stderr = capsys.readouterr().err
    assert TOOL_VERSION_ENV in stderr
    assert "99.99.99-EVIL" in stderr


def test_refusing_the_override_cannot_itself_kill_the_cli(
    refusing_tool_version: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The refusal was a ``RuntimeWarning``, so ``-W error`` turned it fatal.

    ``PYTHONWARNINGS=error`` is standard CI hardening and the obvious way to
    make a dependency's deprecations fatal. Under it the refusal raised, the
    CLI died with exit ``1`` — a code outside the documented set — and an
    operator lost every artifact of the run to a stale environment variable the
    tool had already decided to ignore.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        reported = tool_version()

    assert reported == resolved_package_version()
    assert TOOL_VERSION_ENV in capsys.readouterr().err


def test_the_override_refusal_is_reported_once_per_process(
    refusing_tool_version: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A batch builds one envelope per run; the notice must not scale with them."""
    for _ in range(5):
        tool_version()

    assert capsys.readouterr().err.count(TOOL_VERSION_ENV) == 1


def test_tool_version_override_still_pins_the_placeholder_under_pytest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ticket 098 strategy B must survive: golden fixtures stay version-agnostic.

    The override exists so a release version bump never churns every golden
    envelope. Closing the forgery hole must not close this.
    """
    assert version_module._running_under_pytest() is True
    assert tool_version() == "0.0.0-test"

    monkeypatch.setenv(TOOL_VERSION_ENV, "1.2.3-fixture")
    assert tool_version() == "1.2.3-fixture"


def test_estimate_envelope_records_the_real_version_despite_a_forged_override(
    refusing_tool_version: None,
) -> None:
    """The forged value must not reach the artifact an auditor reads."""
    result = runner.invoke(
        app, ["estimate", str(MISSION), str(VEHICLE), "--engineering-only"]
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert json.loads(result.stdout)["tool_version"] == resolved_package_version()
    assert TOOL_VERSION_ENV in result.stderr


# --- calibration lineage in the artifact -----------------------------------

REPO_ROOT = Path(__file__).resolve().parents[1]
GO_MISSION = REPO_ROOT / "examples/missions/pipeline_demo_001_go.yaml"
GO_VEHICLE = REPO_ROOT / "examples/vehicles/quadplane_v1_complete.yaml"
GO_CALIBRATION = REPO_ROOT / "examples/calibration/quadplane_v1_calibration.json"
GO_TRACE = REPO_ROOT / "examples/flight_logs/pipeline_demo_001_trace.json"


def _lineage(*extra: str) -> object:
    result = runner.invoke(
        app, ["estimate", str(GO_MISSION), str(GO_VEHICLE), *extra]
    )
    assert result.exit_code == int(CliExitCode.SUCCESS), result.output
    return json.loads(result.stdout)["provenance"]["calibration_lineage"]


def test_provenance_separates_no_calibration_from_verified_calibration() -> None:
    """A successful calibrated run always carries reproduced lineage."""
    no_calibration = _lineage("--engineering-only")
    verified = _lineage(
        "--calibration", str(GO_CALIBRATION), "--calibration-traces", str(GO_TRACE)
    )

    assert no_calibration is None
    assert verified["state"] == "verified"
    assert verified["calibration_dataset_version"].startswith("ds-1-")
    assert len(verified["fitted_parameters_sha256"]) == 64
    assert verified["source_traces"] == [
        {
            "trace_id": "pipeline-demo-001-obs",
            "document_sha256": (
                "397fbdd742d1f556678391f303a1c91cc0f61f1dd06a131ac5c5814d09cc87c6"
            ),
            "raw_log_sha256": (
                "29a10db08ecff2200826c2af499a69f15efce4083e2cf5210b1984ff6d3e3a35"
            ),
        }
    ]


def test_a_calibration_without_traces_records_an_unverified_lineage() -> None:
    """The artifact has to say which check ran, not stay silent.

    A reader could not previously tell a profile fitted from real flights from
    one typed by hand, because both produced the same log_calibrated vehicle
    and the same silence. Applying without traces now states the gap.
    """
    result = runner.invoke(
        app,
        [
            "estimate",
            str(GO_MISSION),
            str(GO_VEHICLE),
            "--calibration",
            str(GO_CALIBRATION),
        ],
    )

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    envelope = json.loads(result.stdout)
    lineage = envelope["provenance"]["calibration_lineage"]
    assert lineage["state"] == "unverified"
    assert lineage["fitted_parameters_sha256"] is None
    assert "ENERGY_MODEL_UNCALIBRATED" in (
        envelope["operational_readiness"]["warning_codes"]
    )


def test_the_assumptions_state_the_remaining_trace_authenticity_boundary() -> None:
    result = runner.invoke(
        app,
        [
            "estimate",
            str(GO_MISSION),
            str(GO_VEHICLE),
            "--calibration",
            str(GO_CALIBRATION),
            "--calibration-traces",
            str(GO_TRACE),
        ],
    )

    assumptions = " ".join(json.loads(result.stdout)["assumptions"])
    assert "calibration_lineage" in assumptions
    assert "not that the logged flight actually occurred" in assumptions
