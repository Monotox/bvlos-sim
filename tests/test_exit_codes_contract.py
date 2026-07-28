"""Backend-facing CLI exit-code contract (Ticket 103).

These tests pin the part of the contract that is easy to regress: an unexpected
exception inside ``validate``, ``sora``, or ``calibrate`` must surface as the
documented ``INTERNAL_ERROR`` (exit ``13``) rather than escaping as a bare
traceback (shell status ``1``). They also assert the success exit is unchanged
by the catch-all. See ``docs/cli.md`` for the full per-command table.
"""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

# Import the CLI app first so adapters.cli finishes registering every command
# before we grab the individual command modules (avoids a circular import).
from bvlos_sim.adapters.cli import CliExitCode, app
import bvlos_sim.adapters.commands.calibrate as calibrate_cmd
import bvlos_sim.adapters.commands.sora as sora_cmd
import bvlos_sim.adapters.commands.validate as validate_cmd

runner = CliRunner()

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"

_MISSION = EXAMPLES / "missions" / "pipeline_demo_001.yaml"
_VEHICLE = EXAMPLES / "vehicles" / "quadplane_v1.yaml"
_SORA_MISSION = EXAMPLES / "missions" / "pipeline_demo_001_ground_risk.yaml"
_SORA_VEHICLE = EXAMPLES / "vehicles" / "quadplane_v1_ground_risk.yaml"
_TRACE = EXAMPLES / "flight_logs" / "pipeline_demo_001_trace.json"

INTERNAL_ERROR = int(CliExitCode.INTERNAL_ERROR)
SUCCESS = int(CliExitCode.SUCCESS)
INFEASIBLE = int(CliExitCode.INFEASIBLE)


def _boom(*_args: object, **_kwargs: object) -> None:
    raise RuntimeError("unexpected failure")


# --- validate -------------------------------------------------------------


def test_validate_out_of_threshold_exit_code(tmp_path: Path) -> None:
    trace = json.loads(_TRACE.read_text(encoding="utf-8"))
    for record in trace["records"]:
        record["timestamp_s"] = round(record["timestamp_s"] * 2.0, 1)
    slow_trace = tmp_path / "slow_trace.json"
    slow_trace.write_text(json.dumps(trace), encoding="utf-8")

    result = runner.invoke(
        app, ["validate", str(_MISSION), str(_VEHICLE), str(slow_trace)]
    )
    assert result.exit_code == INFEASIBLE
    assert "Acceptance: **FAIL**" in result.stdout


def test_validate_rejects_mismatched_trace_hash(tmp_path: Path) -> None:
    payload = json.loads(_TRACE.read_text(encoding="utf-8"))
    payload["mission_ref"]["mission_sha256"] = "0" * 64
    trace = tmp_path / "trace.json"
    trace.write_text(json.dumps(payload), encoding="utf-8")

    result = runner.invoke(app, ["validate", str(_MISSION), str(_VEHICLE), str(trace)])

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "does not match" in result.stdout


def test_validate_internal_error_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(validate_cmd, "build_validation_report", _boom)
    result = runner.invoke(app, ["validate", str(_MISSION), str(_VEHICLE), str(_TRACE)])
    assert result.exit_code == INTERNAL_ERROR


# --- sora -----------------------------------------------------------------


def test_sora_success_exit_code() -> None:
    result = runner.invoke(app, ["sora", str(_SORA_MISSION), str(_SORA_VEHICLE)])
    assert result.exit_code == SUCCESS


def test_sora_internal_error_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sora_cmd, "build_sora_assessment", _boom)
    result = runner.invoke(app, ["sora", str(_SORA_MISSION), str(_SORA_VEHICLE)])
    assert result.exit_code == INTERNAL_ERROR


# --- convert --------------------------------------------------------------


def _write_survey_plan(tmp_path: Path) -> Path:
    plan = {
        "fileType": "Plan",
        "mission": {
            "plannedHomePosition": [52.0, 4.0, 12.0],
            "items": [
                {"type": "ComplexItem", "complexItemType": "survey", "command": 16},
                {
                    "type": "SimpleItem",
                    "command": 16,
                    "frame": 3,
                    "coordinate": [52.001, 4.002, 120.0],
                    "params": [0, 0, 0, None, 52.001, 4.002, 120.0],
                },
            ],
        },
    }
    plan_path = tmp_path / "survey.plan"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    return plan_path


def test_convert_lossy_plan_exits_unsupported(tmp_path: Path) -> None:
    plan_path = _write_survey_plan(tmp_path)
    result = runner.invoke(
        app, ["convert", str(plan_path), "--vehicle-profile", "quadplane_v1"]
    )
    assert result.exit_code == int(CliExitCode.UNSUPPORTED)


def test_convert_lossy_plan_with_allow_lossy_exits_success(tmp_path: Path) -> None:
    plan_path = _write_survey_plan(tmp_path)
    result = runner.invoke(
        app,
        [
            "convert",
            str(plan_path),
            "--vehicle-profile",
            "quadplane_v1",
            "--allow-lossy",
        ],
    )
    assert result.exit_code == SUCCESS


# --- calibrate ------------------------------------------------------------


def test_calibrate_success_exit_code() -> None:
    result = runner.invoke(app, ["calibrate", str(_VEHICLE), str(_TRACE)])
    assert result.exit_code == SUCCESS


def test_calibrate_internal_error_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calibrate_cmd, "fit_calibration_profile", _boom)
    result = runner.invoke(app, ["calibrate", str(_VEHICLE), str(_TRACE)])
    assert result.exit_code == INTERNAL_ERROR


# --- output writes --------------------------------------------------------


def test_estimate_unwritable_output_is_not_an_internal_error(tmp_path: Path) -> None:
    """A refused --output destination is the operator's to fix, not a crash.

    Reporting it as ``INTERNAL_ERROR`` (13) told an automated runner the
    estimator had broken when the real cause was a mistyped directory, a
    read-only mount or a full disk — all of which the run itself can name.
    ``--no-clobber`` already exits ``INVALID_INPUT`` for the neighbouring
    "this --output path is unusable" case; this matches it.
    """
    unwritable = tmp_path / "missing-directory" / "report.json"

    result = runner.invoke(
        app,
        ["estimate", str(_MISSION), str(_VEHICLE), "--output", str(unwritable)],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert result.exit_code != INTERNAL_ERROR
    diagnostic = json.loads(result.stdout)["diagnostics"][-1]
    assert diagnostic["message"] != "Unexpected internal error while running estimator CLI."
    assert str(unwritable) in diagnostic["message"]
    assert diagnostic["context"]["output_path"] == str(unwritable)
    assert diagnostic["context"]["os_error"]
    assert diagnostic["context"]["stage"] == "output_write"


def test_estimate_no_clobber_and_unwritable_output_agree(tmp_path: Path) -> None:
    """Both say the same thing: the --output path you gave cannot be used."""
    existing = tmp_path / "report.json"
    existing.write_text("{}", encoding="utf-8")

    refused = runner.invoke(
        app,
        [
            "estimate",
            str(_MISSION),
            str(_VEHICLE),
            "--output",
            str(existing),
            "--no-clobber",
        ],
    )
    unwritable = runner.invoke(
        app,
        [
            "estimate",
            str(_MISSION),
            str(_VEHICLE),
            "--output",
            str(tmp_path / "nope" / "report.json"),
        ],
    )

    assert refused.exit_code == unwritable.exit_code == int(CliExitCode.INVALID_INPUT)


# --- broken pipe ----------------------------------------------------------


def test_broken_pipe_preserves_the_verdict_exit_code() -> None:
    """A reader closing the pipe must not turn a NO-GO into a passing gate.

    `bvlos-sim estimate ... | head -1` is a realistic CI shape. Swallowing the
    BrokenPipeError as exit 0 inverted the contract, and only for outputs large
    enough to fill the 64 KB pipe buffer, so it passed on small missions and
    silently reported success on large ones.
    """
    import subprocess
    import sys

    argv = [
        sys.executable,
        "-m",
        "bvlos_sim",
        "estimate",
        str(EXAMPLES / "real_world" / "alpine_mission.yaml"),
        str(EXAMPLES / "real_world" / "quadplane_v1.yaml"),
        "--format",
        "json",
    ]
    producer = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    assert producer.stdout is not None
    reader = subprocess.Popen(
        ["head", "-1"], stdin=producer.stdout, stdout=subprocess.DEVNULL
    )
    producer.stdout.close()
    reader.wait()

    assert producer.wait() == int(CliExitCode.INFEASIBLE)
