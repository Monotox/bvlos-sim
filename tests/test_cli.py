import json
import os
from pathlib import Path

import yaml
import pytest
from typer.testing import CliRunner

import bvlos_sim.adapters.cli_contract as cli_module
import bvlos_sim.adapters.cli_support as cli_support
from bvlos_sim.adapters.atomic_write import AtomicWriteDurabilityError
from bvlos_sim.adapters.cli import CliExitCode, app
from bvlos_sim.adapters.commands.estimate import _exit_code_for_result
from bvlos_sim.adapters.envelope import RESULT_ENVELOPE_SCHEMA_VERSION
from bvlos_sim.adapters.operational_readiness import evaluate_operational_readiness
from bvlos_sim.adapters.version import tool_version
from bvlos_sim.estimator.core.enums import NON_WAIVABLE_WARNING_CODES, WarningCode
from bvlos_sim.estimator.core.results import EstimatorWarning, MissionEstimate
from bvlos_sim.schemas import MissionPlan, VehicleProfile
from tests.helpers import make_mission_payload, make_vehicle_payload

runner = CliRunner()


def _write_yaml(path: Path, payload: dict) -> None:
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def test_cli_success_json_output_is_deterministic_and_complete(tmp_path: Path) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.json"
    _write_yaml(mission_path, make_mission_payload())
    _write_json(vehicle_path, make_vehicle_payload())

    first = runner.invoke(app, ["estimate", str(mission_path), str(vehicle_path)])
    second = runner.invoke(app, ["estimate", str(mission_path), str(vehicle_path)])

    assert first.exit_code == int(CliExitCode.INFEASIBLE)
    assert second.exit_code == int(CliExitCode.INFEASIBLE)
    assert first.stdout == second.stdout

    envelope = json.loads(first.stdout)
    assert envelope["schema_version"] == RESULT_ENVELOPE_SCHEMA_VERSION
    assert envelope["tool_version"] == tool_version()
    assert envelope["status"] == "success"
    assert envelope["result_validity"]["is_complete"] is True
    assert envelope["result_validity"]["is_valid_for_full_mission"] is True
    assert envelope["result"]["status"] == "success"
    assert envelope["operational_readiness"]["verdict"] == "no_go"
    assert envelope["operational_readiness"]["missing_evidence"]

    engineering = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--engineering-only",
        ],
    )
    assert engineering.exit_code == int(CliExitCode.SUCCESS)


def test_cli_markdown_can_write_to_file(tmp_path: Path) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    output_path = tmp_path / "report.md"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--format",
            "markdown",
            "--engineering-only",
            "--output",
            str(output_path),
        ],
    )
    stdout_result = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--format",
            "markdown",
            "--engineering-only",
        ],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert stdout_result.exit_code == int(CliExitCode.SUCCESS)
    assert result.stdout == ""
    report = output_path.read_text(encoding="utf-8")
    assert report == stdout_result.stdout


def test_cli_partial_invalid_result_is_marked_partial(tmp_path: Path) -> None:
    mission_payload = make_mission_payload()
    # Route: waypoint (succeeds) then terrain-referenced waypoint (fails at execution time
    # without a terrain provider), producing a partial result after the first leg.
    mission_payload["route"] = [
        mission_payload["route"][1],
        {
            **mission_payload["route"][1],
            "id": "wp2_terrain",
            "altitude_reference": "terrain",
        },
    ]

    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, mission_payload)
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        ["estimate", str(mission_path), str(vehicle_path), "--engineering-only"],
    )

    assert result.exit_code == int(CliExitCode.UNSUPPORTED)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "error"
    assert envelope["result_validity"]["is_partial"] is True
    assert envelope["result_validity"]["scope"] == "completed_legs_only"
    assert envelope["result"]["totals_are_partial"] is True
    assert envelope["diagnostics"][-1]["kind"] == "unsupported"


def test_cli_unsupported_result_maps_to_exit_code(tmp_path: Path) -> None:
    mission_payload = make_mission_payload()
    mission_payload["route"] = [mission_payload["route"][2]]
    vehicle_payload = make_vehicle_payload()
    vehicle_payload["vehicle_class"] = "fixed_wing"
    vehicle_payload["capabilities"] = {
        "hover": False,
        "forward_flight": True,
    }

    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, mission_payload)
    _write_yaml(vehicle_path, vehicle_payload)

    result = runner.invoke(
        app,
        ["estimate", str(mission_path), str(vehicle_path), "--engineering-only"],
    )

    assert result.exit_code == int(CliExitCode.UNSUPPORTED)
    envelope = json.loads(result.stdout)
    assert envelope["diagnostics"][-1]["kind"] == "unsupported"
    assert envelope["result_validity"]["is_valid_for_full_mission"] is False


def test_cli_infeasible_result_maps_to_exit_code(tmp_path: Path) -> None:
    mission_payload = make_mission_payload()
    mission_payload["route"] = [mission_payload["route"][1]]
    mission_payload["route"][0]["lat"] = 52.01
    mission_payload["route"][0]["lon"] = 4.0
    mission_payload["estimation"] = {
        "wind_east_mps": 30.0,
        "wind_north_mps": 0.0,
        "min_groundspeed_mps": 3.0,
    }

    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, mission_payload)
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(app, ["estimate", str(mission_path), str(vehicle_path)])

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "infeasible"
    assert envelope["diagnostics"][-1]["kind"] == "infeasible"


def test_cli_energy_infeasible_result_has_complete_result_validity(
    tmp_path: Path,
) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    vehicle_payload = make_vehicle_payload()
    # Must hold the whole 57.9 Wh mission and still land under the 25% floor,
    # so the reserve branch is reached rather than INSUFFICIENT_ENERGY.
    vehicle_payload["energy"]["battery_capacity_wh"] = 65.0
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, vehicle_payload)

    result = runner.invoke(app, ["estimate", str(mission_path), str(vehicle_path)])

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "infeasible"
    assert envelope["diagnostics"][-1]["code"] == "RESERVE_BELOW_THRESHOLD"
    assert envelope["result_validity"]["is_complete"] is True
    assert envelope["result_validity"]["is_valid_for_full_mission"] is True
    assert envelope["result"]["totals_are_partial"] is False
    assert envelope["result"]["energy"]["is_feasible"] is False


def test_cli_rth_reserve_gate_failure_maps_to_infeasible_exit_code(
    tmp_path: Path,
) -> None:
    mission_payload = make_mission_payload()
    home = mission_payload["planned_home"]
    mission_payload["constraints"]["require_rth_reserve"] = True
    mission_payload["route"] = [
        {
            "id": "far",
            "action": "waypoint",
            "lat": home["lat"],
            "lon": home["lon"] + 0.05,
            "altitude_m": 120.0,
        },
        {
            "id": "near_far",
            "action": "waypoint",
            "lat": home["lat"] + 0.001,
            "lon": home["lon"] + 0.05,
            "altitude_m": 120.0,
        },
    ]
    vehicle_payload = make_vehicle_payload()
    # Sized so the mission fits but the RTH leg from "far" does not; see
    # tests/test_estimator_energy.py::_rth_gate_low_capacity_vehicle.
    vehicle_payload["energy"]["battery_capacity_wh"] = 80.0
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, mission_payload)
    _write_yaml(vehicle_path, vehicle_payload)

    result = runner.invoke(app, ["estimate", str(mission_path), str(vehicle_path)])

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "infeasible"
    assert envelope["diagnostics"][-1]["code"] == "RTH_RESERVE_BELOW_THRESHOLD"
    assert envelope["diagnostics"][-1]["leg_index"] == 0
    assert envelope["diagnostics"][-1]["route_item_id"] == "far"
    assert envelope["result_validity"]["is_complete"] is True
    assert envelope["result_validity"]["is_valid_for_full_mission"] is True
    assert envelope["result"]["rth_is_feasible"] is False
    assert envelope["result"]["metadata"]["require_rth_reserve"] is True


def test_cli_loads_relative_geofence_asset_and_reports_conflict(
    tmp_path: Path,
) -> None:
    mission_payload = make_mission_payload()
    mission_payload["assets"] = {"geofences_file": "geofences.geojson"}
    mission_payload["route"] = [mission_payload["route"][1]]

    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    geofence_path = tmp_path / "geofences.geojson"
    _write_yaml(mission_path, mission_payload)
    _write_yaml(vehicle_path, make_vehicle_payload())
    _write_json(
        geofence_path,
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "id": "no_fly",
                    "properties": {"kind": "forbidden"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [4.001, 51.999],
                                [4.003, 51.999],
                                [4.003, 52.003],
                                [4.001, 52.003],
                                [4.001, 51.999],
                            ]
                        ],
                    },
                }
            ],
        },
    )

    result = runner.invoke(app, ["estimate", str(mission_path), str(vehicle_path)])

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "infeasible"
    assert envelope["diagnostics"][-1]["code"] == "ROUTE_ENTERS_FORBIDDEN_ZONE"
    assert envelope["result_validity"]["is_complete"] is True
    assert envelope["provenance"]["inputs"]["geofences"]["format"] == "geojson"
    assert envelope["result"]["geofence"]["is_feasible"] is False


def test_cli_loads_relative_landing_zone_asset_and_reports_reachability(
    tmp_path: Path,
) -> None:
    mission_payload = make_mission_payload()
    mission_payload["assets"] = {"landing_zones_file": "landing_zones.geojson"}
    mission_payload["route"] = [mission_payload["route"][1]]

    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    landing_zone_path = tmp_path / "landing_zones.geojson"
    _write_yaml(mission_path, mission_payload)
    _write_yaml(vehicle_path, make_vehicle_payload())
    _write_json(
        landing_zone_path,
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "id": "wp1_lz",
                    "properties": {"altitude_amsl_m": 12.0},
                    "geometry": {
                        "type": "Point",
                        "coordinates": [4.002, 52.001],
                    },
                }
            ],
        },
    )

    result = runner.invoke(
        app,
        ["estimate", str(mission_path), str(vehicle_path), "--engineering-only"],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "success"
    assert envelope["provenance"]["inputs"]["landing_zones"]["format"] == "geojson"
    assert envelope["result"]["landing_zone"]["is_feasible"] is True
    assert envelope["result"]["landing_zone"]["checked_zone_count"] == 1


def test_cli_unsupported_input_extension_maps_to_invalid_input(
    tmp_path: Path,
) -> None:
    mission_path = tmp_path / "mission.txt"
    vehicle_path = tmp_path / "vehicle.yaml"
    mission_path.write_text("not-used", encoding="utf-8")
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(app, ["estimate", str(mission_path), str(vehicle_path)])

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "error"
    assert envelope["diagnostics"][-1]["kind"] == "invalid_input"
    assert envelope["diagnostics"][-1]["code"] == "INPUT_LOAD_ERROR"


def test_cli_mission_vehicle_profile_mismatch_maps_to_invalid_input(
    tmp_path: Path,
) -> None:
    mission_payload = make_mission_payload()
    mission_payload["vehicle_profile"] = "different_vehicle"

    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, mission_payload)
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(app, ["estimate", str(mission_path), str(vehicle_path)])

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "error"
    assert envelope["diagnostics"][-1]["kind"] == "invalid_input"
    assert envelope["diagnostics"][-1]["message"] == (
        "mission.vehicle_profile must match vehicle.vehicle_id."
    )


def test_cli_internal_error_outputs_internal_error_envelope(
    tmp_path: Path,
    monkeypatch,
) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    def raise_runtime_error(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(
        cli_module,
        "try_estimate_mission_distance_time",
        raise_runtime_error,
    )

    result = runner.invoke(app, ["estimate", str(mission_path), str(vehicle_path)])

    assert result.exit_code == int(CliExitCode.INTERNAL_ERROR)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "error"
    assert envelope["diagnostics"][-1]["kind"] == "internal_error"
    assert envelope["diagnostics"][-1]["context"] == {"error_type": "RuntimeError"}


def test_cli_wind_layer_flag_tailwind_is_faster_than_headwind(tmp_path: Path) -> None:
    mission_payload = make_mission_payload()
    mission_payload["route"] = [
        {
            "id": "wp_east",
            "action": "waypoint",
            "lat": 52.0,
            "lon": 4.05,
            "altitude_reference": "amsl",
            "altitude_m": 12.0,
            "acceptance_radius_m": 10.0,
        }
    ]

    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, mission_payload)
    _write_yaml(vehicle_path, make_vehicle_payload())

    tail = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--engineering-only",
            "--wind-layer",
            "12:5:0",
        ],
    )
    head = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--engineering-only",
            "--wind-layer",
            "12:-5:0",
        ],
    )

    assert tail.exit_code == int(CliExitCode.SUCCESS)
    assert head.exit_code == int(CliExitCode.SUCCESS)
    tail_time = json.loads(tail.stdout)["result"]["total_time_s"]
    head_time = json.loads(head.stdout)["result"]["total_time_s"]
    assert tail_time < head_time


def test_cli_wind_layer_malformed_entry_returns_invalid_input(tmp_path: Path) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        ["estimate", str(mission_path), str(vehicle_path), "--wind-layer", "12:5"],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "error"
    assert envelope["diagnostics"][-1]["kind"] == "invalid_input"


def test_cli_wind_layer_non_numeric_returns_invalid_input(tmp_path: Path) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        ["estimate", str(mission_path), str(vehicle_path), "--wind-layer", "abc:5:0"],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "error"
    assert envelope["diagnostics"][-1]["kind"] == "invalid_input"


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_cli_wind_layer_non_finite_returns_invalid_input(
    tmp_path: Path,
    value: str,
) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--wind-layer",
            f"12:{value}:0",
        ],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "error"


def test_cli_fidelity_v2_returns_success(tmp_path: Path) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--engineering-only",
            "--fidelity",
            "v2",
        ],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "success"
    assert envelope["result"]["metadata"]["estimator_version"] == "v2"


def test_cli_explicit_fidelity_v1_overrides_mission_yaml_v2(tmp_path: Path) -> None:
    mission_payload = make_mission_payload()
    mission_payload["estimation"] = {"fidelity": "v2"}

    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, mission_payload)
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--engineering-only",
            "--fidelity",
            "v1",
        ],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    envelope = json.loads(result.stdout)
    assert envelope["result"]["metadata"]["options_source"] == "runtime_options"
    assert envelope["result"]["metadata"]["estimator_version"] == "v1"


def test_cli_combines_fidelity_wind_layer_and_max_segment_length(
    tmp_path: Path,
) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--engineering-only",
            "--fidelity",
            "v2",
            "--wind-layer",
            "0:2:0",
            "--wind-layer",
            "120:4:-1",
            "--max-segment-length-m",
            "500",
        ],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    envelope = json.loads(result.stdout)
    metadata = envelope["result"]["metadata"]
    assert metadata["estimator_version"] == "v2"
    assert metadata["options_source"] == "runtime_options"
    assert metadata["wind_provider_id"] == "layered"


def test_cli_fidelity_v1_default_unchanged(tmp_path: Path) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        ["estimate", str(mission_path), str(vehicle_path), "--engineering-only"],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    envelope = json.loads(result.stdout)
    assert envelope["result"]["metadata"]["estimator_version"] == "v1"


def test_cli_max_segment_length_m_zero_returns_invalid_input(tmp_path: Path) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--engineering-only",
            "--max-segment-length-m",
            "0",
        ],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "error"
    assert envelope["diagnostics"][-1]["kind"] == "invalid_input"


def test_cli_max_segment_length_without_fidelity_respects_mission_fidelity(
    tmp_path: Path,
) -> None:
    """--max-segment-length-m alone must not downgrade mission estimation.fidelity."""
    mission_payload = make_mission_payload()
    mission_payload["estimation"] = {"fidelity": "v2"}

    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, mission_payload)
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--engineering-only",
            "--max-segment-length-m",
            "5000",
        ],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    envelope = json.loads(result.stdout)
    assert envelope["result"]["metadata"]["estimator_version"] == "v2"
    assert envelope["result"]["metadata"]["options_source"] == "runtime_options"


def test_cli_validate_only_exits_zero_for_valid_inputs(tmp_path: Path) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        ["estimate", str(mission_path), str(vehicle_path), "--validate-only"],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert "mission.yaml: OK" in result.stdout
    assert "vehicle.yaml: OK" in result.stdout


def test_cli_validate_only_exits_invalid_input_for_bad_mission(tmp_path: Path) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    mission_path.write_text("{", encoding="utf-8")
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        ["estimate", str(mission_path), str(vehicle_path), "--validate-only"],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)


def test_cli_validate_only_does_not_run_estimator(tmp_path: Path, monkeypatch) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    called = []

    def mock_estimator(*args, **kwargs):
        called.append(True)
        raise AssertionError("estimator must not be called with --validate-only")

    monkeypatch.setattr(
        cli_module, "try_estimate_mission_distance_time", mock_estimator
    )

    result = runner.invoke(
        app,
        ["estimate", str(mission_path), str(vehicle_path), "--validate-only"],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert not called


def test_cli_summary_format_input_load_error_includes_code_and_stage(
    tmp_path: Path,
) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    vehicle_path.write_text("bad yaml: [unclosed", encoding="utf-8")

    result = runner.invoke(
        app,
        ["estimate", str(mission_path), str(vehicle_path), "--format", "summary"],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert result.stdout.startswith("ERROR   [INPUT_LOAD_ERROR: vehicle ")
    # One line still has to say which file and why, or a typo in a path is
    # indistinguishable from a schema mismatch.
    assert str(vehicle_path) in result.stdout
    assert "Unable to parse vehicle file." in result.stdout


def test_cli_summary_format_missing_file_names_the_path(tmp_path: Path) -> None:
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(vehicle_path, make_vehicle_payload())
    missing = tmp_path / "does-not-exist.yaml"

    result = runner.invoke(
        app,
        ["estimate", str(missing), str(vehicle_path), "--format", "summary"],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert str(missing) in result.stdout


def test_cli_summary_format_asset_load_error_names_the_path(tmp_path: Path) -> None:
    """A missing asset must be as actionable as a missing mission file.

    The asset handler builds a placeholder result to stand in for the estimate
    that never ran, so the summary renderer stopped treating the run as an error
    with a diagnostic and printed the bare ``ERROR   [ASSET_LOAD_ERROR]`` — no
    path, no reason, and nothing on stderr either. summary is the format read at
    the flight line and parsed by shell scripts.
    """
    mission_payload = make_mission_payload()
    missing_geofence = tmp_path / "does-not-exist.geojson"
    mission_payload.setdefault("assets", {})["geofences_file"] = str(missing_geofence)
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, mission_payload)
    _write_yaml(vehicle_path, make_vehicle_payload())

    summary = runner.invoke(
        app,
        ["estimate", str(mission_path), str(vehicle_path), "--format", "summary"],
    )

    assert summary.exit_code == int(CliExitCode.INVALID_INPUT)
    assert summary.stdout.startswith("ERROR   [ASSET_LOAD_ERROR: geofences read (")
    assert str(missing_geofence) in summary.stdout
    assert "Unable to read geofence file." in summary.stdout

    # The one line must not say less than the JSON envelope already knew.
    as_json = runner.invoke(
        app,
        ["estimate", str(mission_path), str(vehicle_path), "--format", "json"],
    )
    diagnostic = json.loads(as_json.stdout)["diagnostics"][-1]
    assert diagnostic["message"] in summary.stdout
    assert diagnostic["context"]["path"] in summary.stdout


def test_cli_summary_format_still_reports_a_computed_failure_plainly(
    tmp_path: Path,
) -> None:
    """The asset-load branch must not rewrite ordinary feasibility failures.

    Only a diagnostic that blames one named input file may replace the computed
    line; a failure the estimator worked out for itself keeps its own fields.
    """
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    computed = runner.invoke(
        app,
        ["estimate", str(mission_path), str(vehicle_path), "--format", "summary"],
    )
    assert not computed.stdout.startswith("ERROR")
    assert "reserve " in computed.stdout
    assert str(mission_path) not in computed.stdout

    infeasible = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--format",
            "summary",
            "--wind-layer",
            "0:0:-100",
        ],
    )
    assert infeasible.exit_code == int(CliExitCode.INFEASIBLE)
    assert infeasible.stdout.startswith("INFEASIBLE   ")
    assert "[WIND_TRIANGLE_NO_SOLUTION]" in infeasible.stdout
    assert str(mission_path) not in infeasible.stdout


def _fail_output_write(monkeypatch, error: Exception) -> None:
    """Make the atomic output write fail the way a real filesystem would."""

    def fail_replace(src: object, dst: object) -> None:
        raise error

    # Output writes are atomic (Ticket 104): inject the failure at the final
    # os.replace, which is where _write_output's write path can now raise.
    monkeypatch.setattr(os, "replace", fail_replace)


def _run_estimate_to_output(tmp_path: Path, *extra: str) -> tuple:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    output_path = tmp_path / "report.json"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--output",
            str(output_path),
            *extra,
        ],
    )
    return result, output_path


def test_cli_output_write_failure_names_the_path_and_the_os_reason(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A refused --output must not be reported as an estimator crash.

    Every write failure used to collapse to exit 13 with "Unexpected internal
    error while running estimator CLI" and a context of nothing but
    ``{"error_type": "OutputWriteError"}``, so a read-only mount, a typo'd
    directory and a full disk were indistinguishable from a genuine bug.
    """
    _fail_output_write(monkeypatch, PermissionError(13, "Permission denied"))

    result, output_path = _run_estimate_to_output(tmp_path)

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "error"
    diagnostic = envelope["diagnostics"][-1]
    assert str(output_path) in diagnostic["message"]
    assert "Permission denied" in diagnostic["message"]
    assert diagnostic["context"] == {
        "error_type": "OutputWriteError",
        "errno": 13,
        "os_error": "Permission denied",
        "os_error_type": "PermissionError",
        "output_path": str(output_path),
        "stage": "output_write",
    }


def test_cli_output_write_failure_summary_line_is_actionable(
    tmp_path: Path,
    monkeypatch,
) -> None:
    _fail_output_write(monkeypatch, OSError(28, "No space left on device"))

    result, output_path = _run_estimate_to_output(tmp_path, "--format", "summary")

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "Unexpected internal error" not in result.stdout
    assert str(output_path) in result.stdout
    assert "No space left on device" in result.stdout


def test_cli_unconfirmed_durability_stays_an_internal_error(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """The bytes landed; only crash durability is unconfirmed.

    That is an adapter runtime failure, not an operator-fixable path, so it
    keeps INTERNAL_ERROR while still naming the file it wrote.
    """

    def fail_durably(path: Path, text: str, **_kwargs: object) -> None:
        raise AtomicWriteDurabilityError(f"Replaced {path}, but could not fsync")

    monkeypatch.setattr(cli_support, "atomic_write_text", fail_durably)

    result, output_path = _run_estimate_to_output(tmp_path)

    assert result.exit_code == int(CliExitCode.INTERNAL_ERROR)
    diagnostic = json.loads(result.stdout)["diagnostics"][-1]
    assert str(output_path) in diagnostic["message"]
    assert "durability could not be confirmed" in diagnostic["message"]


# ---------------------------------------------------------------------------
# Package surface
# ---------------------------------------------------------------------------


def test_importing_the_package_exposes_its_subpackages() -> None:
    """``import bvlos_sim`` used to yield an empty namespace."""
    import bvlos_sim

    assert set(bvlos_sim.__all__) == {"adapters", "estimator", "schemas", "scripts"}
    assert set(bvlos_sim.__all__) <= set(dir(bvlos_sim))
    assert bvlos_sim.estimator.EstimateStatus is not None
    assert bvlos_sim.schemas.MissionPlan is MissionPlan
    with pytest.raises(AttributeError):
        bvlos_sim.not_a_subpackage


def test_importing_the_package_stays_lazy() -> None:
    """The bare import is on every CLI invocation's path; keep it free."""
    import subprocess
    import sys

    probe = (
        "import sys; import bvlos_sim; "
        "assert 'bvlos_sim.estimator' not in sys.modules; "
        "assert 'pydantic' not in sys.modules; "
        "bvlos_sim.estimator; "
        "assert 'bvlos_sim.estimator' in sys.modules"
    )
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr


def test_py_typed_marker_ships_in_the_package() -> None:
    """Annotated signatures are invisible downstream without the marker."""
    import tomllib

    repo_root = Path(__file__).resolve().parents[1]
    assert (repo_root / "bvlos_sim" / "py.typed").is_file()

    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text("utf-8"))
    package_data = pyproject["tool"]["setuptools"]["package-data"]
    assert "py.typed" in package_data["bvlos_sim"]


# ---------------------------------------------------------------------------
# --engineering-only forgives missing evidence and nothing else
# ---------------------------------------------------------------------------


def _demo_estimate() -> MissionEstimate:
    """A successful estimate with evidence gaps and only waivable warnings."""
    mission = MissionPlan.model_validate(make_mission_payload())
    vehicle = VehicleProfile.model_validate(make_vehicle_payload())
    return cli_module.try_estimate_mission_distance_time(mission, vehicle)


def test_engineering_only_forgives_missing_evidence() -> None:
    result = _demo_estimate()
    readiness = evaluate_operational_readiness(result)

    assert readiness.missing_evidence and not readiness.is_go
    assert _exit_code_for_result(result) == CliExitCode.INFEASIBLE
    assert _exit_code_for_result(result, engineering_only=True) == CliExitCode.SUCCESS


def test_engineering_only_does_not_forgive_a_failed_check() -> None:
    """The flag covers evidence never gathered, not a check that ran and failed."""
    result = _demo_estimate().model_copy(update={"totals_are_partial": True})

    readiness = evaluate_operational_readiness(result)
    assert "estimate_completeness" in readiness.failed_checks
    assert _exit_code_for_result(result, engineering_only=True) == CliExitCode.INFEASIBLE


@pytest.mark.parametrize("code", sorted(NON_WAIVABLE_WARNING_CODES))
def test_engineering_only_does_not_forgive_a_non_waivable_warning(code: str) -> None:
    """A mission file cannot waive these codes; neither can an analysis flag."""
    base = _demo_estimate()
    result = base.model_copy(
        update={
            "warnings": [
                *base.warnings,
                EstimatorWarning(code=WarningCode(code), message="limit exceeded"),
            ]
        }
    )

    assert _exit_code_for_result(result, engineering_only=True) == CliExitCode.INFEASIBLE


def test_cli_engineering_only_exits_infeasible_on_max_wind_exceeded(
    tmp_path: Path,
) -> None:
    """End to end: a NO-GO checklist used to be printed alongside exit 0."""
    vehicle_payload = make_vehicle_payload()
    vehicle_payload["performance"]["max_wind_mps"] = 1.0
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, vehicle_payload)

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--wind-layer",
            "0:2:0",
            "--format",
            "checklist",
            "--engineering-only",
        ],
    )

    assert "MAX_WIND_EXCEEDED" in result.stdout
    assert "Status: NO-GO" in result.stdout
    assert result.exit_code == int(CliExitCode.INFEASIBLE)


# ---------------------------------------------------------------------------
# Error envelopes are as reproducible as successful ones
# ---------------------------------------------------------------------------


def _write_invalid_mission_pair(directory: Path) -> None:
    payload = make_mission_payload()
    del payload["vehicle_profile"]
    _write_yaml(directory / "mission.yaml", payload)
    _write_yaml(directory / "vehicle.yaml", make_vehicle_payload())


def test_error_envelope_reports_the_path_as_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_invalid_mission_pair(tmp_path)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["estimate", "mission.yaml", "vehicle.yaml"])

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    context = json.loads(result.stdout)["diagnostics"][0]["context"]
    assert context["path"] == "mission.yaml"


def test_error_envelope_is_identical_from_two_checkouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Identical inputs, different checkout directories, one canonical digest.

    The diagnostic embeds the input path, so resolving it to an absolute path
    made the same failure hash differently on every CI worker.
    """
    outputs = []
    for name in ("checkout-a", "some/deeper/checkout-b"):
        checkout = tmp_path / name
        checkout.mkdir(parents=True)
        _write_invalid_mission_pair(checkout)
        monkeypatch.chdir(checkout)
        outputs.append(runner.invoke(app, ["estimate", "mission.yaml", "vehicle.yaml"]))

    assert [result.exit_code for result in outputs] == [
        int(CliExitCode.INVALID_INPUT)
    ] * 2
    assert outputs[0].stdout == outputs[1].stdout


# ---------------------------------------------------------------------------
# convert command
# ---------------------------------------------------------------------------

PLAN_FILE = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "missions"
    / "pipeline_demo_001.plan"
)


def test_convert_command_outputs_valid_yaml() -> None:
    result = runner.invoke(
        app, ["convert", str(PLAN_FILE), "--vehicle-profile", "quadplane_v1"]
    )
    assert result.exit_code == int(CliExitCode.SUCCESS)
    yaml_text = "\n".join(
        line for line in result.output.splitlines() if not line.startswith("Warning:")
    )
    payload = yaml.safe_load(yaml_text)
    assert isinstance(payload, dict)
    assert "mission_id" in payload
    assert "route" in payload


def test_convert_command_route_items_are_block_style() -> None:
    result = runner.invoke(
        app, ["convert", str(PLAN_FILE), "--vehicle-profile", "quadplane_v1"]
    )
    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert "- id:" in result.output
    assert "  action:" in result.output


def test_convert_command_writes_to_output_file(tmp_path: Path) -> None:
    out_file = tmp_path / "mission.yaml"
    result = runner.invoke(
        app,
        [
            "convert",
            str(PLAN_FILE),
            "--vehicle-profile",
            "quadplane_v1",
            "--output",
            str(out_file),
        ],
    )
    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert out_file.exists()
    payload = yaml.safe_load(out_file.read_text(encoding="utf-8"))
    assert "route" in payload


def test_convert_command_invalid_json_exits_invalid_input(tmp_path: Path) -> None:
    bad_plan = tmp_path / "bad.plan"
    bad_plan.write_text("not valid json", encoding="utf-8")
    result = runner.invoke(app, ["convert", str(bad_plan)])
    assert result.exit_code == int(CliExitCode.INVALID_INPUT)


def test_convert_validate_only_exits_success() -> None:
    result = runner.invoke(
        app,
        [
            "convert",
            str(PLAN_FILE),
            "--vehicle-profile",
            "quadplane_v1",
            "--validate-only",
        ],
    )
    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert "OK" in result.output
    assert "route:" not in result.output  # YAML must not be written


def test_convert_validate_only_invalid_plan_exits_invalid_input(tmp_path: Path) -> None:
    bad_plan = tmp_path / "bad.plan"
    bad_plan.write_text("not valid json", encoding="utf-8")
    result = runner.invoke(app, ["convert", str(bad_plan), "--validate-only"])
    assert result.exit_code == int(CliExitCode.INVALID_INPUT)


# ---------------------------------------------------------------------------
# --version flag
# ---------------------------------------------------------------------------


def test_version_flag_prints_version_and_exits() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert tool_version() in result.output


# ---------------------------------------------------------------------------
# estimate --format geojson / kml
# ---------------------------------------------------------------------------


def test_estimate_geojson_format_produces_feature_collection(tmp_path: Path) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--engineering-only",
            "--format",
            "geojson",
        ],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    payload = json.loads(result.output)
    assert payload["type"] == "FeatureCollection"
    layers = {f["properties"]["layer"] for f in payload["features"]}
    assert "route" in layers


def test_estimate_kml_format_produces_kml_document(tmp_path: Path) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission_path),
            str(vehicle_path),
            "--engineering-only",
            "--format",
            "kml",
        ],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert result.output.startswith("<?xml")
    assert "<kml" in result.output
    assert "<Placemark" in result.output


def test_estimate_checklist_format_shows_mission_id(tmp_path: Path) -> None:
    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, make_mission_payload())
    _write_yaml(vehicle_path, make_vehicle_payload())

    result = runner.invoke(
        app, ["estimate", str(mission_path), str(vehicle_path), "--format", "checklist"]
    )

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    assert "## Pre-Flight Checklist: pipeline_demo_001" in result.output
    assert "Status: NO-GO" in result.output


# ---------------------------------------------------------------------------
# --calibration-traces: checking a profile's lineage at estimate time
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[1]
GO_MISSION = REPO_ROOT / "examples/missions/pipeline_demo_001_go.yaml"
GO_VEHICLE = REPO_ROOT / "examples/vehicles/quadplane_v1_complete.yaml"
GO_CALIBRATION = REPO_ROOT / "examples/calibration/quadplane_v1_calibration.json"
GO_TRACE = REPO_ROOT / "examples/flight_logs/pipeline_demo_001_trace.json"

_FORGED_DATASET = "ds-3-" + "de" * 32


def _forged_calibration_payload() -> dict:
    """A profile shaped exactly like fitter output and fitted from nothing."""
    return {
        "schema_version": "calibration-profile.v2",
        "calibration_id": "quadplane_v1-calibration",
        "base_vehicle_id": "quadplane_v1",
        "provenance": {
            "tool_version": "0.0.0",
            "calibration_dataset_version": _FORGED_DATASET,
            "source_trace_ids": ["flight-a", "flight-b", "flight-c"],
            "validation_report_ids": [],
        },
        "parameters": [
            {
                "parameter": "cruise_power_w",
                "fitted_value": 1.0,
                "unit": "W",
                "sample_count": 40,
                "confidence_low": 1.0,
                "confidence_high": 1.0,
                "spread": 0.0,
                "calibration_dataset_version": _FORGED_DATASET,
                "applicable_conditions": [],
                "derivation": "hand-written",
            }
        ],
        "notes": [],
    }


def test_estimate_refuses_a_forged_calibration_once_its_traces_are_supplied(
    tmp_path: Path,
) -> None:
    """The whole point: 1 W of cruise power stops reaching GO.

    With the real trace alongside it, the run is refused as invalid input and
    the message carries both digests so the operator can tell a wrong-traces
    mistake from a bad profile. The neighbouring test pins the same refusal
    when no traces are supplied.
    """
    forged_path = tmp_path / "forged.json"
    _write_json(forged_path, _forged_calibration_payload())

    result = runner.invoke(
        app,
        [
            "estimate",
            str(GO_MISSION),
            str(GO_VEHICLE),
            "--calibration",
            str(forged_path),
            "--calibration-traces",
            str(GO_TRACE),
        ],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    envelope = json.loads(result.stdout)
    message = envelope["diagnostics"][0]["message"]
    assert _FORGED_DATASET in message
    assert (
        "ds-1-133fb0b533b5ba7dcb4b35de037a786827b101d6eb3bb9c2796fb3d631257041"
        in message
    )
    assert envelope["provenance"].get("calibration_lineage") is None


def test_a_forgery_without_traces_earns_no_calibrated_credit(
    tmp_path: Path,
) -> None:
    """Fitter-shaped metadata cannot substitute for source trace bytes.

    The forged coefficients apply, and buy nothing: the run reports the lineage
    as unverified and the readiness gate still blocks on
    ENERGY_MODEL_UNCALIBRATED.
    """
    forged_path = tmp_path / "forged.json"
    _write_json(forged_path, _forged_calibration_payload())

    result = runner.invoke(
        app,
        [
            "estimate",
            str(GO_MISSION),
            str(GO_VEHICLE),
            "--calibration",
            str(forged_path),
        ],
    )

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    envelope = json.loads(result.stdout)
    lineage = envelope["provenance"]["calibration_lineage"]
    assert lineage["state"] == "unverified"
    assert lineage["source_traces"] is None
    readiness = envelope["operational_readiness"]
    assert readiness["is_go"] is False
    assert "ENERGY_MODEL_UNCALIBRATED" in readiness["warning_codes"]


def test_estimate_verifies_the_shipped_calibration_against_the_shipped_trace() -> None:
    """The reference GO, earned with a lineage that was actually checked."""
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
            "--format",
            "checklist",
        ],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert "Status: GO" in result.stdout


def test_the_reference_calibration_without_traces_is_no_go_not_invalid_input() -> None:
    """A valid profile supplied without an optional input is not invalid input.

    It loads and applies; what it does not do is reach GO, because nothing
    reproduced it.
    """
    result = runner.invoke(
        app,
        [
            "estimate",
            str(GO_MISSION),
            str(GO_VEHICLE),
            "--calibration",
            str(GO_CALIBRATION),
            "--format",
            "checklist",
        ],
    )

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    assert "Status: NO-GO" in result.stdout
    assert "ENERGY_MODEL_UNCALIBRATED" in result.stdout


def test_estimate_rejects_a_genuine_dataset_id_with_a_substituted_fit(
    tmp_path: Path,
) -> None:
    payload = json.loads(GO_CALIBRATION.read_text(encoding="utf-8"))
    cruise = next(
        parameter
        for parameter in payload["parameters"]
        if parameter["parameter"] == "cruise_power_w"
    )
    cruise["fitted_value"] = 1.0
    forged_path = tmp_path / "copied-digest-forgery.json"
    _write_json(forged_path, payload)

    result = runner.invoke(
        app,
        [
            "estimate",
            str(GO_MISSION),
            str(GO_VEHICLE),
            "--calibration",
            str(forged_path),
            "--calibration-traces",
            str(GO_TRACE),
        ],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "deterministic fitter reproduces" in result.stdout


def test_direct_vehicle_yaml_cannot_copy_log_calibrated_credit(tmp_path: Path) -> None:
    payload = yaml.safe_load(GO_VEHICLE.read_text(encoding="utf-8"))
    payload["calibration_status"] = "log_calibrated"
    payload["energy_calibration"] = {
        "calibration_id": "quadplane_v1-calibration",
        "calibration_dataset_version": (
            "ds-1-133fb0b533b5ba7dcb4b35de037a786827b101d6eb3bb9c2796fb3d631257041"
        ),
        "source_trace_ids": ["pipeline-demo-001-obs"],
        "fitted_energy_parameters": ["climb_power_w", "cruise_power_w"],
    }
    vehicle_path = tmp_path / "forged-vehicle.yaml"
    _write_yaml(vehicle_path, payload)

    result = runner.invoke(
        app,
        ["estimate", str(GO_MISSION), str(vehicle_path)],
    )

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    envelope = json.loads(result.stdout)
    codes = {warning["code"] for warning in envelope["result"]["warnings"]}
    assert "ENERGY_MODEL_UNCALIBRATED" in codes


def test_estimate_refuses_calibration_traces_without_a_calibration() -> None:
    """Ignoring them would answer a request to check with silence."""
    result = runner.invoke(
        app,
        [
            "estimate",
            str(GO_MISSION),
            str(GO_VEHICLE),
            "--calibration-traces",
            str(GO_TRACE),
        ],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "--calibration-traces needs --calibration" in result.output


def test_estimate_validate_only_reports_unreadable_calibration_traces(
    tmp_path: Path,
) -> None:
    """A trace file that will not parse is named against its own path."""
    broken = tmp_path / "broken_trace.json"
    broken.write_text("{", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "estimate",
            str(GO_MISSION),
            str(GO_VEHICLE),
            "--calibration",
            str(GO_CALIBRATION),
            "--calibration-traces",
            str(broken),
            "--validate-only",
            "--validate-format",
            "json",
        ],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    files = json.loads(result.stdout)["files"]
    trace_check = next(f for f in files if f["role"] == "calibration-trace")
    assert trace_check["ok"] is False
