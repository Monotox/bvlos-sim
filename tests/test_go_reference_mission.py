"""The shipped complete-evidence mission must keep producing a GO.

Before this suite existed the project contained no GO verdict anywhere — not in
a fixture, an example, or a doc — so the passing branch of the readiness gate
was never exercised and teams had no reference for what complete evidence looks
like. These tests pin the example itself: if a future change makes GO
unreachable, or reachable without the evidence it is supposed to require, they
fail.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner
import yaml

from bvlos_sim.adapters.cli import CliExitCode, app

REPO_ROOT = Path(__file__).resolve().parents[1]
MISSION = REPO_ROOT / "examples/missions/pipeline_demo_001_go.yaml"
VEHICLE = REPO_ROOT / "examples/vehicles/quadplane_v1_complete.yaml"
CALIBRATION = REPO_ROOT / "examples/calibration/quadplane_v1_calibration.json"
CALIBRATION_TRACE = REPO_ROOT / "examples/flight_logs/pipeline_demo_001_trace.json"
CALIBRATION_ARGS = (
    "--calibration",
    str(CALIBRATION),
    "--calibration-traces",
    str(CALIBRATION_TRACE),
)

runner = CliRunner()

# Every category evaluate_operational_readiness() can report as missing.
GATED_EVIDENCE = (
    "energy",
    "geofence",
    "landing_zone",
    "resource",
    "link",
    "obstacle",
    "weather",
    "ground_risk",
)


def _estimate(*extra: str) -> dict:
    result = runner.invoke(
        app,
        ["estimate", str(MISSION), str(VEHICLE), "--format", "json", *extra],
    )
    assert result.stdout, result.output
    return json.loads(result.stdout)


def _calibrated() -> dict:
    return _estimate(*CALIBRATION_ARGS)


def test_reference_mission_reaches_go() -> None:
    result = runner.invoke(
        app,
        [
            "estimate",
            str(MISSION),
            str(VEHICLE),
            *CALIBRATION_ARGS,
            "--format",
            "checklist",
        ],
    )

    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert "Status: GO" in result.stdout


def test_go_requires_no_warning_waiver() -> None:
    """A GO that needs a waiver trains operators to waive warnings by habit."""
    readiness = _calibrated()["operational_readiness"]

    assert readiness["verdict"] == "go"
    assert readiness["is_go"] is True
    assert readiness["warning_codes"] == []
    assert readiness.get("acknowledged_warning_codes", []) == []
    assert MISSION.read_text(encoding="utf-8").find("accepted_warning_codes") == -1


def test_every_gated_evidence_category_is_present_and_feasible() -> None:
    envelope = _calibrated()
    readiness = envelope["operational_readiness"]

    assert readiness["missing_evidence"] == []
    assert readiness["failed_checks"] == []
    for category in GATED_EVIDENCE:
        check = envelope["result"][category]
        assert check is not None, f"{category} evidence is missing"
    assert envelope["result"]["rth_is_feasible"] is not False


def test_uncalibrated_run_of_the_same_mission_is_blocked() -> None:
    """Identical inputs minus the calibration profile must not reach GO.

    Placeholder power coefficients used to produce a GO indistinguishable from
    one backed by real flight data.
    """
    readiness = _estimate()["operational_readiness"]

    assert readiness["is_go"] is False
    assert "ENERGY_MODEL_UNCALIBRATED" in readiness["warning_codes"]


def _vehicle_with(tmp_path: Path, **performance: object) -> Path:
    """The reference vehicle with `performance` overridden; None deletes a field."""
    payload = yaml.safe_load(VEHICLE.read_text(encoding="utf-8"))
    for field, value in performance.items():
        if value is None:
            del payload["performance"][field]
        else:
            payload["performance"][field] = value
    path = tmp_path / "vehicle.yaml"
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return path


def _readiness_for(vehicle: Path) -> tuple[int, dict]:
    result = runner.invoke(
        app,
        [
            "estimate",
            str(MISSION),
            str(vehicle),
            *CALIBRATION_ARGS,
            "--format",
            "json",
        ],
    )
    assert result.stdout, result.output
    return result.exit_code, json.loads(result.stdout)["operational_readiness"]


def test_deleting_max_wind_mps_blocks_the_go(tmp_path: Path) -> None:
    """One optional line used to void a gate the mission schema cannot waive.

    `MAX_WIND_EXCEEDED` is non-waivable, so `accepted_warning_codes` cannot
    acknowledge past the aircraft's wind envelope. Omitting
    `performance.max_wind_mps` did the same job silently: wind was still
    sampled, nothing compared it to a limit, and the reference mission still
    printed GO.
    """
    exit_code, readiness = _readiness_for(_vehicle_with(tmp_path, max_wind_mps=None))

    assert exit_code == int(CliExitCode.INFEASIBLE)
    assert readiness["is_go"] is False
    assert "VEHICLE_WIND_ENVELOPE_UNDECLARED" in readiness["warning_codes"]


def test_lowering_max_wind_mps_below_the_forecast_blocks_the_go(
    tmp_path: Path,
) -> None:
    """The declared-limit path still works: the reference flies 2.72 m/s winds."""
    exit_code, readiness = _readiness_for(_vehicle_with(tmp_path, max_wind_mps=2.0))

    assert exit_code == int(CliExitCode.INFEASIBLE)
    assert readiness["is_go"] is False
    assert "MAX_WIND_EXCEEDED" in readiness["warning_codes"]


def test_evidence_pointed_at_another_hemisphere_blocks_the_go(
    tmp_path: Path,
) -> None:
    """A single zone and a single mast 15 000 km away used to produce a GO.

    The anti-vacuity guards counted features instead of testing whether any of
    them lie anywhere the aircraft can reach, so one irrelevant polygon and one
    irrelevant point reproduced the reference verdict exactly.
    """
    far_side = {"lat": -80.0, "lon": -70.0}
    geofences = tmp_path / "geofences.geojson"
    geofences.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "id": "far_side_zone",
                        "properties": {
                            "kind": "forbidden",
                            "floor_m": 0.0,
                            "ceiling_m": 300.0,
                        },
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [
                                [
                                    [far_side["lon"], far_side["lat"]],
                                    [far_side["lon"] + 0.01, far_side["lat"]],
                                    [far_side["lon"] + 0.01, far_side["lat"] + 0.01],
                                    [far_side["lon"], far_side["lat"] + 0.01],
                                    [far_side["lon"], far_side["lat"]],
                                ]
                            ],
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    obstacles = tmp_path / "obstacles.geojson"
    obstacles.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "id": "far_side_mast",
                        "properties": {
                            "height_m": 45.0,
                            "radius_m": 15.0,
                            "uncertainty_m": 5.0,
                        },
                        "geometry": {
                            "type": "Point",
                            "coordinates": [far_side["lon"], far_side["lat"]],
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    payload = yaml.safe_load(MISSION.read_text(encoding="utf-8"))
    assets = payload["assets"]
    for name, value in list(assets.items()):
        assets[name] = str((MISSION.parent / value).resolve())
    assets["geofences_file"] = str(geofences)
    assets["obstacles_file"] = str(obstacles)
    relocated = tmp_path / "relocated.yaml"
    relocated.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "estimate",
            str(relocated),
            str(VEHICLE),
            *CALIBRATION_ARGS,
            "--format",
            "json",
        ],
    )
    readiness = json.loads(result.stdout)["operational_readiness"]

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    assert readiness["is_go"] is False
    assert set(readiness["warning_codes"]) == {
        "GEOFENCE_COVERAGE_MISSING",
        "OBSTACLE_COVERAGE_MISSING",
    }


@pytest.mark.parametrize(
    "asset",
    ["geofences_file", "landing_zones_file", "obstacles_file", "population_grid_file"],
)
def test_dropping_any_asset_falls_back_to_no_go(asset: str, tmp_path: Path) -> None:
    """Fail-closed means the GO is load-bearing on every asset, not decorative."""
    payload = yaml.safe_load(MISSION.read_text(encoding="utf-8"))
    assets = payload["assets"]
    for name, value in list(assets.items()):
        assets[name] = str((MISSION.parent / value).resolve())
    del assets[asset]
    reduced = tmp_path / "reduced.yaml"
    reduced.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "estimate",
            str(reduced),
            str(VEHICLE),
            *CALIBRATION_ARGS,
            "--format",
            "json",
        ],
    )
    readiness = json.loads(result.stdout)["operational_readiness"]

    assert readiness["is_go"] is False


def test_the_mission_cannot_waive_its_own_missing_evidence(tmp_path: Path) -> None:
    """`accepted_warning_codes` used to reach the zero/coverage codes.

    The file supplying the geofence and obstacle assets was the file waiving
    the check on them: two empty FeatureCollections plus two acknowledged
    codes reproduced the reference GO exactly, with the checklist printing
    "0 conflicts across 0 zone(s)" and "0 violations across 0 obstacle(s)".
    The codes are non-waivable now, so listing one is a schema error rather
    than a waiver.
    """
    empty = tmp_path / "empty.geojson"
    empty.write_text(
        json.dumps({"type": "FeatureCollection", "features": []}), encoding="utf-8"
    )

    payload = yaml.safe_load(MISSION.read_text(encoding="utf-8"))
    assets = payload["assets"]
    for name, value in list(assets.items()):
        assets[name] = str((MISSION.parent / value).resolve())
    assets["geofences_file"] = str(empty)
    assets["obstacles_file"] = str(empty)
    payload["constraints"]["accepted_warning_codes"] = [
        "GEOFENCE_ZERO_ZONES",
        "OBSTACLE_ZERO_FEATURES",
    ]
    waived = tmp_path / "waived.yaml"
    waived.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")

    result = runner.invoke(
        app,
        ["estimate", str(waived), str(VEHICLE), *CALIBRATION_ARGS],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)


def test_empty_evidence_without_a_waiver_still_blocks_the_go(tmp_path: Path) -> None:
    """Removing the waiver must not turn the block into a pass either."""
    empty = tmp_path / "empty.geojson"
    empty.write_text(
        json.dumps({"type": "FeatureCollection", "features": []}), encoding="utf-8"
    )

    payload = yaml.safe_load(MISSION.read_text(encoding="utf-8"))
    assets = payload["assets"]
    for name, value in list(assets.items()):
        assets[name] = str((MISSION.parent / value).resolve())
    assets["geofences_file"] = str(empty)
    assets["obstacles_file"] = str(empty)
    emptied = tmp_path / "emptied.yaml"
    emptied.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "estimate",
            str(emptied),
            str(VEHICLE),
            *CALIBRATION_ARGS,
            "--format",
            "json",
        ],
    )
    readiness = json.loads(result.stdout)["operational_readiness"]

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    assert readiness["is_go"] is False
    assert {"GEOFENCE_ZERO_ZONES", "OBSTACLE_ZERO_FEATURES"} <= set(
        readiness["warning_codes"]
    )


def test_a_cheap_cruise_power_cannot_widen_the_relevance_envelope(
    tmp_path: Path,
) -> None:
    """The vehicle profile used to set the threshold its own evidence was judged by.

    The relevance envelope was battery_capacity_wh / cruise_power_w *
    cruise_speed_mps, so declaring 3 W of cruise power stretched it to
    19 440 km and the hemisphere test's own Antarctic assets came back GO with
    no warnings at all. The envelope is a fixed locality buffer now.
    """
    far_side = {"lat": -80.0, "lon": -70.0}
    geofences = tmp_path / "geofences.geojson"
    geofences.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "id": "far_side_zone",
                        "properties": {
                            "kind": "forbidden",
                            "floor_m": 0.0,
                            "ceiling_m": 300.0,
                        },
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [
                                [
                                    [far_side["lon"], far_side["lat"]],
                                    [far_side["lon"] + 0.01, far_side["lat"]],
                                    [far_side["lon"] + 0.01, far_side["lat"] + 0.01],
                                    [far_side["lon"], far_side["lat"] + 0.01],
                                    [far_side["lon"], far_side["lat"]],
                                ]
                            ],
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    payload = yaml.safe_load(MISSION.read_text(encoding="utf-8"))
    assets = payload["assets"]
    for name, value in list(assets.items()):
        assets[name] = str((MISSION.parent / value).resolve())
    assets["geofences_file"] = str(geofences)
    relocated = tmp_path / "relocated.yaml"
    relocated.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")

    vehicle_payload = yaml.safe_load(VEHICLE.read_text(encoding="utf-8"))
    vehicle_payload["energy"]["cruise_power_w"] = 3.0
    cheap = tmp_path / "cheap_cruise.yaml"
    cheap.write_text(yaml.safe_dump(vehicle_payload, sort_keys=False), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "estimate",
            str(relocated),
            str(cheap),
            *CALIBRATION_ARGS,
            "--format",
            "json",
        ],
    )
    readiness = json.loads(result.stdout)["operational_readiness"]

    assert readiness["is_go"] is False
    assert "GEOFENCE_COVERAGE_MISSING" in readiness["warning_codes"]


def test_a_wind_grid_for_another_continent_blocks_the_go(tmp_path: Path) -> None:
    """Out-of-coverage wind queries used to clamp to the nearest edge value.

    A forecast grid covering Kansas answered every query for a route over the
    Netherlands, so the weather row read `PASS`, no warning fired, and the
    mission reached GO. Terrain and population already failed closed on the
    same question.
    """
    source = REPO_ROOT / "examples/wind/pipeline_wind_grid.yaml"
    grid = yaml.safe_load(source.read_text(encoding="utf-8"))
    axes = grid["axes"]
    # Relocate to Kansas, keeping the axis lengths so the values shape holds.
    axes["lat"] = [38.0 + index * 0.01 for index in range(len(axes["lat"]))]
    axes["lon"] = [-99.0 + index * 0.01 for index in range(len(axes["lon"]))]
    relocated_grid = tmp_path / "kansas_wind.yaml"
    relocated_grid.write_text(yaml.safe_dump(grid, sort_keys=False), encoding="utf-8")

    payload = yaml.safe_load(MISSION.read_text(encoding="utf-8"))
    assets = payload["assets"]
    for name, value in list(assets.items()):
        assets[name] = str((MISSION.parent / value).resolve())
    assets["wind_grid_file"] = str(relocated_grid)
    mission = tmp_path / "kansas_mission.yaml"
    mission.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "estimate",
            str(mission),
            str(VEHICLE),
            *CALIBRATION_ARGS,
            "--format",
            "json",
        ],
    )
    envelope = json.loads(result.stdout)

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert envelope["diagnostics"][-1]["code"] == "WIND_COVERAGE_MISSING"
    assert envelope["operational_readiness"]["is_go"] is False


def test_declaring_log_calibrated_on_the_vehicle_cannot_earn_the_go(
    tmp_path: Path,
) -> None:
    """The reference GO used to be one uncommented line away from free.

    `examples/vehicles/quadplane_v1_complete.yaml` shipped
    `calibration_status: log_calibrated` pre-written as a comment. Uncommenting
    it printed `Warnings NONE`, `Status: GO` and exit 0 with no flight log and
    no `--calibration`, on a `cruise_power_w` of 450 W where the shipped fit
    says 642 W. The status now requires the evidence block an applied
    calibration writes, so declaring it is a schema error.
    """
    payload = yaml.safe_load(VEHICLE.read_text(encoding="utf-8"))
    payload["calibration_status"] = "log_calibrated"
    declared = tmp_path / "declared.yaml"
    declared.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")

    result = runner.invoke(
        app, ["estimate", str(MISSION), str(declared), "--format", "json"]
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    envelope = json.loads(result.stdout)
    assert envelope["operational_readiness"]["is_go"] is False
    context = envelope["diagnostics"][-1]["context"]
    assert context["input_name"] == "vehicle"
    assert "energy_calibration" in context["first_error_message"]


def test_the_reference_vehicle_no_longer_ships_the_declaration(
    tmp_path: Path,
) -> None:
    """A commented-out `calibration_status` is a copy-paste invitation."""
    assert "calibration_status: log_calibrated" not in VEHICLE.read_text(
        encoding="utf-8"
    )


def test_a_forged_calibration_profile_cannot_earn_the_go(tmp_path: Path) -> None:
    """A hand-written profile flipped this mission's NO-GO into GO.

    `CalibrationProvenance` asked only for non-empty strings, and
    `calibration_dataset_version` — documented as content-addressed — was never
    recomputed. Supplying the real trace with a profile that claims a different
    dataset and 1 W power coefficients must now fail before estimation.
    """
    real = json.loads(CALIBRATION.read_text(encoding="utf-8"))
    forged = {
        **real,
        "calibration_id": "totally-legit",
        "provenance": {
            "tool_version": "0.33.0",
            "calibration_dataset_version": "i-made-this-up",
            "source_trace_ids": [],
            "validation_report_ids": [],
        },
        "parameters": [
            {
                "parameter": name,
                "fitted_value": 1.0,
                "unit": "W",
                "sample_count": 1,
                "confidence_low": 1.0,
                "confidence_high": 1.0,
                "spread": 0.0,
                "calibration_dataset_version": "also-made-up",
                "applicable_conditions": [],
                "derivation": "vibes",
            }
            for name in ("climb_power_w", "cruise_power_w", "hover_power_w")
        ],
    }
    path = tmp_path / "forged.json"
    path.write_text(json.dumps(forged), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "estimate",
            str(MISSION),
            str(VEHICLE),
            "--calibration",
            str(path),
            "--calibration-traces",
            str(CALIBRATION_TRACE),
            "--format",
            "json",
        ],
    )

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    envelope = json.loads(result.stdout)
    assert envelope["operational_readiness"]["is_go"] is False
    assert "was not fitted from the supplied trace" in envelope["diagnostics"][-1][
        "message"
    ]


def test_manufacturer_derived_no_longer_produces_a_clean_go(tmp_path: Path) -> None:
    """The one-line bypass the other guards do not touch.

    Nothing in a run checks a published power figure against observed flight, so
    the status is an operator attestation. It stays a supported workflow — the
    code is waivable — but it has to be acknowledged rather than pass silently.
    """
    payload = yaml.safe_load(VEHICLE.read_text(encoding="utf-8"))
    payload["calibration_status"] = "manufacturer_derived"
    attested = tmp_path / "attested.yaml"
    attested.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")

    # No --calibration: the attestation is the whole claim, which is the point.
    result = runner.invoke(
        app, ["estimate", str(MISSION), str(attested), "--format", "json"]
    )
    readiness = json.loads(result.stdout)["operational_readiness"]

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    assert readiness["is_go"] is False
    assert readiness["warning_codes"] == ["ENERGY_MODEL_CALIBRATION_SELF_DECLARED"]


def test_an_acknowledged_attestation_reaches_go_and_leaves_a_record(
    tmp_path: Path,
) -> None:
    """Waivable means waivable: the documented workflow still gets there."""
    vehicle_payload = yaml.safe_load(VEHICLE.read_text(encoding="utf-8"))
    vehicle_payload["calibration_status"] = "manufacturer_derived"
    attested = tmp_path / "attested.yaml"
    attested.write_text(
        yaml.safe_dump(vehicle_payload, sort_keys=False), encoding="utf-8"
    )

    payload = yaml.safe_load(MISSION.read_text(encoding="utf-8"))
    assets = payload["assets"]
    for name, value in list(assets.items()):
        assets[name] = str((MISSION.parent / value).resolve())
    payload["constraints"]["accepted_warning_codes"] = [
        "ENERGY_MODEL_CALIBRATION_SELF_DECLARED"
    ]
    accepted = tmp_path / "accepted.yaml"
    accepted.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")

    result = runner.invoke(
        app, ["estimate", str(accepted), str(attested), "--format", "json"]
    )
    readiness = json.loads(result.stdout)["operational_readiness"]

    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert readiness["is_go"] is True
    assert readiness["acknowledged_warning_codes"] == [
        "ENERGY_MODEL_CALIBRATION_SELF_DECLARED"
    ]
