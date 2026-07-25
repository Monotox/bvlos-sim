"""Tests for the machine-readable preflight validation envelope (Ticket 107)."""

import json
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from bvlos_sim.adapters.cli import CliExitCode, app
from bvlos_sim.schemas.preflight_validation import (
    PREFLIGHT_VALIDATION_SCHEMA_VERSION,
    FileCheck,
    PreflightError,
    PreflightValidationReport,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MISSION = REPO_ROOT / "examples/missions/pipeline_demo_001.yaml"
VEHICLE = REPO_ROOT / "examples/vehicles/quadplane_v1.yaml"
SCENARIO = REPO_ROOT / "examples/scenarios/pipeline_demo_001_scenario.yaml"
TRACE = REPO_ROOT / "examples/flight_logs/pipeline_demo_001_trace.json"
REAL_GEOFENCE = REPO_ROOT / "data/geofences/demo.geojson"

runner = CliRunner()


def _json(result) -> dict:
    return json.loads(result.stdout)


def _file_by_role(payload: dict, role: str) -> dict:
    return next(f for f in payload["files"] if f["role"] == role)


def _mission_with_geofence(tmp_path: Path, geofence_value: str) -> Path:
    """Copy the example mission but reference only the given geofence file."""
    mission = yaml.safe_load(MISSION.read_text(encoding="utf-8"))
    mission["assets"] = {"geofences_file": geofence_value}
    path = tmp_path / "mission.yaml"
    path.write_text(yaml.safe_dump(mission), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def test_schema_round_trip() -> None:
    report = PreflightValidationReport(
        schema_version=PREFLIGHT_VALIDATION_SCHEMA_VERSION,
        command="estimate",
        ok=False,
        files=[
            FileCheck(path="m.yaml", role="mission", ok=True),
            FileCheck(
                path="g.geojson",
                role="geofence",
                ok=False,
                stage="asset-load",
                error=PreflightError(code="ASSET_FILE_MISSING", message="gone"),
            ),
        ],
    )
    restored = PreflightValidationReport.model_validate(report.model_dump(mode="json"))
    assert restored == report
    assert restored.generated_at is None


def test_schema_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError):
        PreflightValidationReport(
            schema_version=PREFLIGHT_VALIDATION_SCHEMA_VERSION,
            command="estimate",
            ok=True,
            files=[],
            unexpected="x",
        )


def test_schema_version_literal_pinned() -> None:
    assert PREFLIGHT_VALIDATION_SCHEMA_VERSION == "preflight-validation.v1"
    with pytest.raises(ValidationError):
        PreflightValidationReport(
            schema_version="preflight-validation.v2",
            command="estimate",
            ok=True,
            files=[],
        )


# ---------------------------------------------------------------------------
# estimate
# ---------------------------------------------------------------------------


def test_estimate_valid_json_envelope() -> None:
    result = runner.invoke(
        app,
        [
            "estimate",
            str(MISSION),
            str(VEHICLE),
            "--validate-only",
            "--validate-format",
            "json",
        ],
    )
    assert result.exit_code == int(CliExitCode.SUCCESS)
    payload = _json(result)
    assert payload["schema_version"] == PREFLIGHT_VALIDATION_SCHEMA_VERSION
    assert payload["command"] == "estimate"
    assert payload["ok"] is True
    assert payload["generated_at"] is None
    assert all(f["ok"] for f in payload["files"])
    assert {"mission", "vehicle"} <= {f["role"] for f in payload["files"]}


def test_estimate_bad_schema_json_envelope(tmp_path: Path) -> None:
    bad = tmp_path / "bad_mission.yaml"
    bad.write_text("schema_version: mission.v6\nmission_id: x\n", encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "estimate",
            str(bad),
            str(VEHICLE),
            "--validate-only",
            "--validate-format",
            "json",
        ],
    )
    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    payload = _json(result)
    assert payload["ok"] is False
    mission = _file_by_role(payload, "mission")
    assert mission["ok"] is False
    assert mission["stage"] == "schema"
    assert mission["error"]["code"] == "SCHEMA_VALIDATION_FAILED"


def test_estimate_missing_asset_json_envelope(tmp_path: Path) -> None:
    mission = _mission_with_geofence(tmp_path, "missing.geojson")
    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission),
            str(VEHICLE),
            "--validate-only",
            "--validate-format",
            "json",
        ],
    )
    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    payload = _json(result)
    assert payload["ok"] is False
    geofence = _file_by_role(payload, "geofence")
    assert geofence["ok"] is False
    assert geofence["stage"] == "asset-load"
    assert geofence["error"]["code"] == "ASSET_FILE_MISSING"


def test_estimate_malformed_geojson_json_envelope(tmp_path: Path) -> None:
    bad_geojson = tmp_path / "bad.geojson"
    bad_geojson.write_text("{ this is not valid json ", encoding="utf-8")
    mission = _mission_with_geofence(tmp_path, "bad.geojson")
    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission),
            str(VEHICLE),
            "--validate-only",
            "--validate-format",
            "json",
        ],
    )
    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    payload = _json(result)
    geofence = _file_by_role(payload, "geofence")
    assert geofence["ok"] is False
    assert geofence["stage"] == "asset-load"
    # A malformed asset is distinct from a missing one.
    assert geofence["error"]["code"] == "GEOJSON_PARSE_FAILED"
    assert geofence["error"]["code"] != "ASSET_FILE_MISSING"


def test_estimate_plain_text_default_unchanged() -> None:
    result = runner.invoke(
        app, ["estimate", str(MISSION), str(VEHICLE), "--validate-only"]
    )
    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert "mission: pipeline_demo_001.yaml: OK" in result.stdout
    assert "vehicle: quadplane_v1.yaml: OK" in result.stdout
    # Default output is plain text, not the JSON envelope.
    with pytest.raises(json.JSONDecodeError):
        json.loads(result.stdout)


# ---------------------------------------------------------------------------
# scenario
# ---------------------------------------------------------------------------


def test_scenario_valid_json_envelope() -> None:
    result = runner.invoke(
        app, ["scenario", str(SCENARIO), "--validate-only", "--validate-format", "json"]
    )
    assert result.exit_code == int(CliExitCode.SUCCESS)
    payload = _json(result)
    assert payload["command"] == "scenario"
    assert payload["ok"] is True
    assert {"scenario", "mission", "vehicle"} <= {f["role"] for f in payload["files"]}


def test_scenario_bad_schema_json_envelope(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("{bad yaml: [unclosed", encoding="utf-8")
    result = runner.invoke(
        app, ["scenario", str(bad), "--validate-only", "--validate-format", "json"]
    )
    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    payload = _json(result)
    assert payload["ok"] is False
    scenario = _file_by_role(payload, "scenario")
    assert scenario["ok"] is False


# ---------------------------------------------------------------------------
# batch
# ---------------------------------------------------------------------------


def _batch_manifest(tmp_path: Path, mission: Path) -> Path:
    manifest = tmp_path / "batch.yaml"
    manifest.write_text(
        "\n".join(
            [
                "format_version: batch.v1",
                "runs:",
                "  - id: run_a",
                f"    mission: {mission}",
                f"    vehicle: {VEHICLE}",
            ]
        ),
        encoding="utf-8",
    )
    return manifest


def test_batch_valid_json_envelope(tmp_path: Path) -> None:
    manifest = _batch_manifest(tmp_path, MISSION)
    result = runner.invoke(
        app, ["batch", str(manifest), "--validate-only", "--validate-format", "json"]
    )
    assert result.exit_code == int(CliExitCode.SUCCESS)
    payload = _json(result)
    assert payload["command"] == "batch"
    assert payload["ok"] is True
    assert _file_by_role(payload, "batch")["ok"] is True
    assert {"mission", "vehicle"} <= {f["role"] for f in payload["files"]}


def test_batch_missing_asset_json_envelope(tmp_path: Path) -> None:
    mission = _mission_with_geofence(tmp_path, "missing.geojson")
    manifest = _batch_manifest(tmp_path, mission)
    result = runner.invoke(
        app, ["batch", str(manifest), "--validate-only", "--validate-format", "json"]
    )
    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    payload = _json(result)
    geofence = _file_by_role(payload, "geofence")
    assert geofence["ok"] is False
    assert geofence["stage"] == "asset-load"


# ---------------------------------------------------------------------------
# export (the chosen one of sora/convert/export)
# ---------------------------------------------------------------------------


def test_export_valid_json_envelope() -> None:
    result = runner.invoke(
        app, ["export", str(MISSION), "--validate-only", "--validate-format", "json"]
    )
    assert result.exit_code == int(CliExitCode.SUCCESS)
    payload = _json(result)
    assert payload["command"] == "export"
    assert payload["ok"] is True
    assert _file_by_role(payload, "mission")["ok"] is True


def test_export_bad_schema_json_envelope(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("mission_id: 1\n", encoding="utf-8")
    result = runner.invoke(
        app, ["export", str(bad), "--validate-only", "--validate-format", "json"]
    )
    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    payload = _json(result)
    assert payload["ok"] is False
    assert _file_by_role(payload, "mission")["stage"] == "schema"


# ---------------------------------------------------------------------------
# calibrate / size-battery / compare — one valid + one invalid, text and json
# ---------------------------------------------------------------------------


def test_calibrate_validate_only_text_and_json() -> None:
    text = runner.invoke(
        app, ["calibrate", str(VEHICLE), str(TRACE), "--validate-only"]
    )
    assert text.exit_code == int(CliExitCode.SUCCESS)
    assert "vehicle: quadplane_v1.yaml: OK" in text.stdout

    js = runner.invoke(
        app,
        [
            "calibrate",
            str(VEHICLE),
            str(TRACE),
            "--validate-only",
            "--validate-format",
            "json",
        ],
    )
    assert js.exit_code == int(CliExitCode.SUCCESS)
    payload = _json(js)
    assert payload["command"] == "calibrate"
    assert {"vehicle", "flight-trace"} == {f["role"] for f in payload["files"]}


def test_calibrate_invalid_trace(tmp_path: Path) -> None:
    bad_trace = tmp_path / "bad_trace.json"
    bad_trace.write_text("{ not valid ", encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "calibrate",
            str(VEHICLE),
            str(bad_trace),
            "--validate-only",
            "--validate-format",
            "json",
        ],
    )
    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    payload = _json(result)
    assert payload["ok"] is False
    assert _file_by_role(payload, "flight-trace")["ok"] is False


def test_size_battery_validate_only_text_and_json() -> None:
    text = runner.invoke(
        app, ["size-battery", str(MISSION), str(VEHICLE), "--validate-only"]
    )
    assert text.exit_code == int(CliExitCode.SUCCESS)
    assert "mission: pipeline_demo_001.yaml: OK" in text.stdout

    js = runner.invoke(
        app,
        [
            "size-battery",
            str(MISSION),
            str(VEHICLE),
            "--validate-only",
            "--validate-format",
            "json",
        ],
    )
    assert js.exit_code == int(CliExitCode.SUCCESS)
    assert _json(js)["command"] == "size-battery"


def test_size_battery_invalid_mission(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("mission_id: 1\n", encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "size-battery",
            str(bad),
            str(VEHICLE),
            "--validate-only",
            "--validate-format",
            "json",
        ],
    )
    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert _json(result)["ok"] is False


def _evidence_bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "evidence.json"
    result = runner.invoke(
        app, ["sitl", str(SCENARIO), "--format", "json", "--output", str(bundle)]
    )
    assert result.exit_code == int(CliExitCode.SUCCESS)
    return bundle


def test_compare_validate_only_text_and_json(tmp_path: Path) -> None:
    bundle = _evidence_bundle(tmp_path)
    text = runner.invoke(app, ["compare", str(bundle), "--validate-only"])
    assert text.exit_code == int(CliExitCode.SUCCESS)
    assert "evidence: evidence.json: OK" in text.stdout

    js = runner.invoke(
        app, ["compare", str(bundle), "--validate-only", "--validate-format", "json"]
    )
    assert js.exit_code == int(CliExitCode.SUCCESS)
    payload = _json(js)
    assert payload["command"] == "compare"
    assert _file_by_role(payload, "evidence")["ok"] is True


def test_compare_invalid_bundle(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{ not valid ", encoding="utf-8")
    result = runner.invoke(
        app, ["compare", str(bad), "--validate-only", "--validate-format", "json"]
    )
    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    payload = _json(result)
    assert payload["ok"] is False
    assert _file_by_role(payload, "evidence")["stage"] == "asset-load"


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------


def test_envelope_is_deterministic() -> None:
    args = [
        "estimate",
        str(MISSION),
        str(VEHICLE),
        "--validate-only",
        "--validate-format",
        "json",
    ]
    first = runner.invoke(app, args)
    second = runner.invoke(app, args)
    assert first.stdout == second.stdout


# ---------------------------------------------------------------------------
# Absent safety blocks
# ---------------------------------------------------------------------------


def test_validate_only_notes_absent_safety_blocks(tmp_path: Path) -> None:
    minimal = tmp_path / "minimal.yaml"
    minimal.write_text(
        "\n".join(
            [
                "schema_version: mission.v7",
                "mission_id: minimal_001",
                "vehicle_profile: quadplane_v1",
                "planned_home: {lat: 52.0, lon: 4.0, altitude_amsl_m: 12.0}",
                "defaults: {cruise_speed_mps: 18.0, altitude_reference: relative_home}",
                "route:",
                "  - {id: takeoff, action: vtol_takeoff, altitude_m: 80.0}",
                "  - {id: rtl, action: rtl}",
            ]
        ),
        encoding="utf-8",
    )

    result = runner.invoke(
        app, ["estimate", str(minimal), str(VEHICLE), "--validate-only"]
    )
    assert result.exit_code == 0
    assert "no constraints/assets/policy block declared" in result.stdout

    as_json = runner.invoke(
        app,
        [
            "estimate",
            str(minimal),
            str(VEHICLE),
            "--validate-only",
            "--validate-format",
            "json",
        ],
    )
    payload = _json(as_json)
    assert _file_by_role(payload, "mission")["notes"] == [
        "no constraints/assets/policy block declared"
    ]


def test_validate_only_full_mission_has_no_notes() -> None:
    result = runner.invoke(
        app,
        ["estimate", str(MISSION), str(VEHICLE), "--validate-only", "--validate-format", "json"],
    )
    payload = _json(result)
    assert "notes" not in _file_by_role(payload, "mission")


# ---------------------------------------------------------------------------
# Actionable schema errors (audit: every schema mistake printed one opaque line)
# ---------------------------------------------------------------------------


def _mission_lines(**overrides: str) -> list[str]:
    """A valid minimal mission as text lines, so a test can break exactly one."""
    return [
        overrides.get("schema_version", "schema_version: mission.v7"),
        "mission_id: authoring_001",
        "vehicle_profile: quadplane_v1",
        "planned_home: {lat: 52.0, lon: 4.0, altitude_amsl_m: 12.0}",
        "defaults: {cruise_speed_mps: 18.0, altitude_reference: relative_home}",
        "route:",
        overrides.get(
            "route_first", "  - {id: takeoff, action: vtol_takeoff, altitude_m: 80.0}"
        ),
        "  - {id: rtl, action: rtl}",
    ]


def _write_mission(tmp_path: Path, name: str, lines: list[str]) -> Path:
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _validate_text(mission: Path):
    return runner.invoke(
        app, ["estimate", str(mission), str(VEHICLE), "--validate-only"]
    )


def test_validate_only_text_names_the_field_behind_each_authoring_mistake(
    tmp_path: Path,
) -> None:
    """Four different mistakes must not print four identical lines.

    Before this, a bad enum, a quoted number, an unknown field and an empty
    route all rendered `FAILED (Mission file failed schema validation.)` and
    nothing else, so the message told an author only that something, somewhere,
    was wrong.
    """
    bad_enum = _write_mission(
        tmp_path,
        "bad_enum.yaml",
        _mission_lines(
            route_first="  - {id: takeoff, action: waypoints, altitude_m: 80.0}"
        ),
    )
    quoted_number = _write_mission(
        tmp_path,
        "quoted_number.yaml",
        _mission_lines(
            route_first='  - {id: takeoff, action: vtol_takeoff, altitude_m: "110 m"}'
        ),
    )
    unknown_field = _write_mission(
        tmp_path,
        "unknown_field.yaml",
        [*_mission_lines(), "constraints: {maximum_wind_mps: 10.0}"],
    )
    empty_route = _write_mission(
        tmp_path,
        "empty_route.yaml",
        _mission_lines()[:5] + ["route: []"],
    )

    reports = {
        name: _validate_text(path).stderr
        for name, path in (
            ("bad_enum", bad_enum),
            ("quoted_number", quoted_number),
            ("unknown_field", unknown_field),
            ("empty_route", empty_route),
        )
    }

    assert "route.0.action: Input should be" in reports["bad_enum"]
    assert "'vtol_takeoff'" in reports["bad_enum"]
    assert "route.0.altitude_m: " in reports["quoted_number"]
    unknown_field_report = reports["unknown_field"]
    assert "constraints.maximum_wind_mps: Extra inputs are not permitted" in (
        unknown_field_report
    )
    assert "route: List should have at least 1 item" in reports["empty_route"]
    # The whole point: four mistakes, four distinguishable reports.
    assert len(set(reports.values())) == 4


def test_validate_only_text_reports_every_schema_error_not_only_the_first(
    tmp_path: Path,
) -> None:
    mission = _write_mission(
        tmp_path,
        "two_errors.yaml",
        _mission_lines(
            route_first="  - {id: takeoff, action: waypoints, altitude_m: 80.0}"
        )
        + ["constraints: {maximum_wind_mps: 10.0}"],
    )

    stderr = _validate_text(mission).stderr

    assert "route.0.action: Input should be" in stderr
    assert "constraints.maximum_wind_mps: Extra inputs are not permitted" in stderr


def test_validate_only_text_caps_the_error_list_and_points_at_json(
    tmp_path: Path,
) -> None:
    """A broken block can produce dozens of errors; the CLI stays scannable."""
    route = [
        f"  - {{id: wp{index}, action: waypoints, altitude_m: 80.0}}"
        for index in range(8)
    ]
    mission = _write_mission(
        tmp_path, "many.yaml", _mission_lines()[:5] + ["route:"] + route
    )

    stderr = _validate_text(mission).stderr

    reported = [line for line in stderr.splitlines() if line.startswith("  route.")]
    assert len(reported) == 5
    assert "... and 3 more" in stderr
    assert "--validate-format json" in stderr


def test_validate_only_json_carries_every_schema_error(tmp_path: Path) -> None:
    mission = _write_mission(
        tmp_path,
        "two_errors.yaml",
        _mission_lines(
            route_first="  - {id: takeoff, action: waypoints, altitude_m: 80.0}"
        )
        + ["constraints: {maximum_wind_mps: 10.0}"],
    )

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission),
            str(VEHICLE),
            "--validate-only",
            "--validate-format",
            "json",
        ],
    )

    detail = _file_by_role(_json(result), "mission")["error"]["detail"]
    assert detail["validation_error_count"] == 2
    assert detail["validation_errors"] == [
        (
            "route.0.action: Input should be 'takeoff', 'vtol_takeoff', 'waypoint', "
            "'loiter_time', 'land' or 'rtl'"
        ),
        "constraints.maximum_wind_mps: Extra inputs are not permitted",
    ]


# ---------------------------------------------------------------------------
# YAML syntax errors (audit: line and column were discarded)
# ---------------------------------------------------------------------------


def test_yaml_syntax_error_reports_the_problem_with_line_and_column(
    tmp_path: Path,
) -> None:
    """A stray indent has a position; PyYAML supplies it and it must survive.

    The error used to read `FAILED (Unable to parse mission file.)`, which is
    the same line a truncated file, a tab character or an unclosed quote gives.
    """
    mission = tmp_path / "stray_indent.yaml"
    mission.write_text(
        "\n".join(
            [
                "schema_version: mission.v7",
                "mission_id: stray_001",
                "planned_home:",
                "  lat: 52.0",
                "   lon: -8.6100",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    stderr = _validate_text(mission).stderr

    assert "mapping values are not allowed" in stderr
    # 1-based, as an editor reports it: the offending token is on the fifth line.
    assert "Line 5, column 7" in stderr


def test_yaml_syntax_error_json_detail_carries_the_mark(tmp_path: Path) -> None:
    mission = tmp_path / "stray_indent.yaml"
    mission.write_text("a: 1\n b: 2\n  c: 3\n", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission),
            str(VEHICLE),
            "--validate-only",
            "--validate-format",
            "json",
        ],
    )

    detail = _file_by_role(_json(result), "mission")["error"]["detail"]
    assert detail["format"] == "yaml"
    assert detail["parse_error_type"] == "ScannerError"
    assert detail["parse_error_problem"]
    assert detail["parse_error_line"] >= 1
    assert detail["parse_error_column"] >= 1


def test_yaml_error_without_a_mark_keeps_the_plain_message(tmp_path: Path) -> None:
    """A ReaderError is a YAMLError with no problem_mark; do not invent one."""
    mission = tmp_path / "control_character.yaml"
    mission.write_text("mission_id: a\x00b\n", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission),
            str(VEHICLE),
            "--validate-only",
            "--validate-format",
            "json",
        ],
    )

    error = _file_by_role(_json(result), "mission")["error"]
    assert error["message"] == "Unable to parse mission file."
    assert error["detail"]["parse_error_type"] == "ReaderError"
    assert "parse_error_line" not in error["detail"]


def test_load_mission_yaml_mark_is_reported_one_based(tmp_path: Path) -> None:
    """PyYAML marks are 0-based; operators and editors count from one."""
    from bvlos_sim.adapters.io import _YAML_LOADER, InputLoadError, load_mission

    source = "a: 1\n b: 2: 3\n"
    mission = tmp_path / "stray_indent.yaml"
    mission.write_text(source, encoding="utf-8")

    with pytest.raises(yaml.MarkedYAMLError) as raw_info:
        yaml.load(source, Loader=_YAML_LOADER)
    raw_mark = raw_info.value.problem_mark
    assert raw_mark is not None

    with pytest.raises(InputLoadError) as exc_info:
        load_mission(mission)

    details = exc_info.value.details
    assert details["parse_error_line"] == raw_mark.line + 1
    assert details["parse_error_column"] == raw_mark.column + 1
    assert details["parse_error_problem"] == raw_info.value.problem
    assert "mapping values are not allowed" in str(exc_info.value)
