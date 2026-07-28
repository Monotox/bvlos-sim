import json
import math
from pathlib import Path

import pytest
import yaml
from pyproj import Geod
from typer.testing import CliRunner

from bvlos_sim.adapters.cli import CliExitCode, app
from bvlos_sim.estimator import (
    EstimationOptions,
    LegPhase,
    estimate_mission_distance_time,
)
from bvlos_sim.estimator.execution.sora import _conservative_route_max_agl_m
from bvlos_sim.schemas.mission import MissionAction, RouteItem
from tests.helpers import (
    make_fw_vehicle,
    make_mission,
    make_mission_payload,
    make_vehicle,
    make_vehicle_payload,
)

_RUNNER = CliRunner()


def _write_yaml(path: Path, payload: dict) -> None:
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def _write_inputs(
    tmp_path: Path,
    *,
    airspace: dict | None,
    dimension_m: float | None = 1.0,
    density_ppl_km2: float = 12.0,
    sora: dict | None = None,
    include_footprint: bool = True,
    operational_footprint_assemblies_present: bool = False,
) -> tuple[Path, Path]:
    population_path = tmp_path / "population.yaml"
    _write_yaml(
        population_path,
        {
            "schema_version": "population-grid.v2",
            "origin_lat": 51.98,
            "origin_lon": 3.98,
            "step_lat_deg": 0.01,
            "step_lon_deg": 0.01,
            "density_ppl_km2": [[density_ppl_km2] * 5 for _ in range(5)],
            "metadata": {
                "source": "Test conservative population assessment",
                "population_year": 2026,
                "native_resolution_m": 100.0,
                # 0.01 degree cells are 1113 m x 685 m at latitude 52; the
                # loader rejects a resolution the grid contradicts.
                "effective_resolution_m": 685.4,
                "value_semantics": "conservative_cell_maximum",
                "authority_assessment_reference": "TEST-POP-001",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_until": "2026-12-31T23:59:59Z",
                "transient_population_assessment_reference": "TEST-EVENT-001",
                "operational_footprint_assemblies_present": (
                    operational_footprint_assemblies_present
                ),
            },
        },
    )

    terrain_path = tmp_path / "terrain.yaml"
    _write_yaml(
        terrain_path,
        {
            "origin_lat": 51.98,
            "origin_lon": 3.98,
            "step_lat_deg": 0.01,
            "step_lon_deg": 0.01,
            "elevations_m": [[12.0] * 5 for _ in range(5)],
        },
    )

    mission_payload = make_mission_payload()
    mission_payload["departure_time"] = "2026-07-21T12:00:00Z"
    mission_payload["assets"] = {
        "population_grid_file": population_path.name,
        "terrain_file": terrain_path.name,
    }
    if airspace is not None:
        airspace = dict(airspace)
        airspace.setdefault(
            "operational_and_contingency_volume_assessment_reference",
            "Test whole-volume airspace assessment",
        )
        airspace.setdefault("worst_case_arc_declared", True)
        airspace.setdefault("aerodrome_environment", False)
        airspace.setdefault("transponder_mandatory_zone", False)
        mission_payload["airspace"] = airspace
    sora_payload = dict(sora or {})
    if include_footprint:
        sora_payload["ground_risk_footprint"] = {
            "operational_volume_margin_m": 30.0,
            "ground_risk_buffer_m": 300.0,
            "vertical_contingency_margin_m": 10.0,
            "maximum_height_agl_m": 130.0,
            "derivation": "Test fixture conservative 1:1 buffer",
        }
        sora_payload.setdefault(
            "containment_evidence",
            {
                "assessment_reference": "TEST-CONTAINMENT-001",
                "average_population_density_ppl_km2": density_ppl_km2,
                "largest_outdoor_assembly": "below_40000",
                "sheltering_applicable": dimension_m is None or dimension_m <= 3.0,
                "ground_risk_buffer_revalidation_reference": "TEST-GRC-RECHECK-001",
            },
        )
    if sora_payload:
        mission_payload["sora"] = sora_payload

    vehicle_payload = make_vehicle_payload()
    if dimension_m is not None:
        vehicle_payload["characteristic_dimension_m"] = dimension_m

    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    _write_yaml(mission_path, mission_payload)
    _write_yaml(vehicle_path, vehicle_payload)
    return mission_path, vehicle_path


def _invoke(mission_path: Path, vehicle_path: Path, fmt: str):
    return _RUNNER.invoke(
        app,
        ["sora", str(mission_path), str(vehicle_path), "--format", fmt],
    )


def _attach_class_geofence(
    mission_path: Path,
    *,
    airspace_class: str,
    property_overrides: dict[str, object] | None = None,
) -> Path:
    """Attach a labelled zone just west of home, inside the 30 m volume margin."""

    geofence_path = mission_path.parent / "geofences.geojson"
    properties: dict[str, object] = {
        "kind": "forbidden",
        "airspace_class": airspace_class,
    }
    properties.update(property_overrides or {})
    geofence_path.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "id": "adjacent-class-zone",
                        "properties": properties,
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [
                                [
                                    [3.99970, 51.99995],
                                    [3.99985, 51.99995],
                                    [3.99985, 52.00005],
                                    [3.99970, 52.00005],
                                    [3.99970, 51.99995],
                                ]
                            ],
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    mission = yaml.safe_load(mission_path.read_text(encoding="utf-8"))
    mission["assets"]["geofences_file"] = geofence_path.name
    _write_yaml(mission_path, mission)
    return geofence_path


def test_sora_markdown_reports_sail_osos_and_disclaimer(tmp_path: Path) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )

    result = _invoke(mission_path, vehicle_path, "markdown")

    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert "# SORA Pre-Assessment: pipeline_demo_001" in result.stdout
    assert "SAIL:" in result.stdout
    assert "TMPR required robustness:" in result.stdout
    assert "## Table 14 OSOs at SAIL" in result.stdout
    assert "OSO#01" in result.stdout
    assert result.stdout.count("| OSO#") == 17
    assert "| OSO#02 |" in result.stdout
    assert "| NR | no |" in result.stdout
    assert "INCOMPLETE SORA" in result.stdout
    assert "Annex E containment compliance:     NOT ASSESSED" in result.stdout
    assert "not a certified determination" in result.stdout


def test_sora_json_envelope_contains_sail(tmp_path: Path) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.SUCCESS)
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == "sora-envelope.v4"
    assert payload["sora_schema_version"] == "sora-assessment.v4"
    assessment = payload["result"]
    assert assessment["intrinsic_grc"] == 3
    assert assessment["final_grc"] == 3
    assert assessment["air_risk_class"] == "b"
    assert assessment["sora_version"] == "2.5"
    assert assessment["complete_sora_assessment"] is False
    assert assessment["oso_compliance_status"] == "not_assessed"
    assert assessment["within_specific_category_method_scope"] is True
    assert assessment["max_speed_mps"] == 25.0
    assert (
        assessment["operational_and_contingency_volume_assessment_reference"]
        == "Test whole-volume airspace assessment"
    )
    assert assessment["worst_case_arc_declared"] is True
    assert assessment["population_evidence"]["schema_version"] == "population-grid.v2"
    assert "rural area" in assessment["air_risk_rationale"]
    assert assessment["ground_risk_footprint"] == {
        "buffer_method": "initial_1_to_1",
        "derivation": "Test fixture conservative 1:1 buffer",
        "ground_risk_buffer_m": 300.0,
        "maximum_height_agl_m": 130.0,
        "operational_volume_margin_m": 30.0,
        "vertical_contingency_margin_m": 10.0,
    }
    assert assessment["ground_risk_mitigations"] == []
    assert assessment["tactical_mitigation_requirement"] == {
        "required_robustness": "low"
    }
    assert assessment["sail"] == "II"
    assert assessment["containment_requirement"] == {
        "method": "tables_8_to_13",
        "adjacent_area_outer_limit_m": 5000.0,
        "adjacent_area_assessment_required": True,
        "selected_table": 9,
        "assessment_reference": "TEST-CONTAINMENT-001",
        "average_population_density_ppl_km2": 12.0,
        "largest_outdoor_assembly": "below_40000",
        "sheltering_assumed": True,
        "population_density_operational_limit": "below_5000_ppl_km2",
        "outdoor_assembly_operational_limit": "below_40000",
        "required_robustness": "low",
        "ground_risk_buffer_revalidation_reference": "TEST-GRC-RECHECK-001",
        "within_specific_category_method_scope": True,
        "annex_e_compliance_status": "not_assessed",
    }
    assert len(assessment["applicable_osos"]) == 17
    oso02 = next(
        oso for oso in assessment["applicable_osos"] if oso["oso_id"] == "OSO#02"
    )
    assert oso02["robustness"] == "NR"
    assert oso02["required"] is False
    assert oso02["party_dependencies"]["designer"] == {
        "applicable": True,
        "criterion_refs": [],
    }
    oso05 = next(
        oso for oso in assessment["applicable_osos"] if oso["oso_id"] == "OSO#05"
    )
    assert oso05["note_refs"] == ["4.9.3(c)"]


def test_sora_rejects_a_scoped_class_that_implies_higher_arc(tmp_path: Path) -> None:
    """A scoped class-D zone implies more risk than a class-G worst case."""

    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )
    _attach_class_geofence(
        mission_path,
        airspace_class="D",
        property_overrides={
            "floor_m": 0.0,
            "ceiling_m": 250.0,
            "active_from": "2026-07-21T00:00:00Z",
            "active_until": "2026-07-22T00:00:00Z",
        },
    )

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "declares Class G with initial ARC-b" in result.stdout
    assert "'adjacent-class-zone'=Class D (ARC-c)" in result.stdout
    assert "greater air risk" in result.stdout


def test_different_class_with_the_same_arc_is_advisory(tmp_path: Path) -> None:
    """Class letters may differ without changing the applicable SORA risk row."""

    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={"class": "C", "max_altitude_agl_m": 130.0},
    )
    _attach_class_geofence(
        mission_path,
        airspace_class="D",
        property_overrides={
            "floor_m": 0.0,
            "ceiling_m": 250.0,
            "active_from": "2026-07-21T00:00:00Z",
            "active_until": "2026-07-22T00:00:00Z",
        },
    )

    result = _invoke(mission_path, vehicle_path, "json")
    payload = json.loads(result.stdout)

    assert result.exit_code == int(CliExitCode.SUCCESS)
    advisory = next(
        item
        for item in payload["result"]["advisories"]
        if item["code"] == "AIRSPACE_CLASS_EVIDENCE_INCOMPLETE"
    )
    assert "Class D (ARC-c)" in advisory["message"]
    assert "equal or lower initial ARC" in advisory["message"]


def test_higher_risk_label_without_explicit_scope_is_advisory(
    tmp_path: Path,
) -> None:
    """A fetched label with unknown altitude/time relevance cannot refute."""

    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )
    _attach_class_geofence(mission_path, airspace_class="D")

    result = _invoke(mission_path, vehicle_path, "json")
    payload = json.loads(result.stdout)

    assert result.exit_code == int(CliExitCode.SUCCESS)
    advisory = next(
        item
        for item in payload["result"]["advisories"]
        if item["code"] == "AIRSPACE_CLASS_EVIDENCE_INCOMPLETE"
    )
    assert "altitude/time scope is not explicit" in advisory["message"]
    assert "'adjacent-class-zone'=Class D" in advisory["message"]


@pytest.mark.parametrize(
    "property_overrides",
    [
        {"floor_m": 500.0},
        {"active_until": "2026-07-20T23:59:59Z"},
    ],
    ids=["above-flight-altitude", "inactive-at-mission-time"],
)
def test_irrelevant_class_label_does_not_refute_the_declaration(
    tmp_path: Path,
    property_overrides: dict[str, object],
) -> None:
    """Only labels relevant in geometry, altitude, and time may contradict."""

    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )
    _attach_class_geofence(
        mission_path,
        airspace_class="D",
        property_overrides=property_overrides,
    )

    result = _invoke(mission_path, vehicle_path, "json")
    payload = json.loads(result.stdout)

    assert result.exit_code == int(CliExitCode.SUCCESS)
    advisory = next(
        item
        for item in payload["result"]["advisories"]
        if item["code"] == "AIRSPACE_CLASS_EVIDENCE_INCOMPLETE"
    )
    assert "relevant labels: none" in advisory["message"]


def test_matching_geofence_class_is_recorded_but_never_called_verification(
    tmp_path: Path,
) -> None:
    """Keep-out-only evidence can be consistent without proving exclusivity."""

    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "D",
            "max_altitude_agl_m": 130.0,
        },
    )
    _attach_class_geofence(mission_path, airspace_class="D")

    result = _invoke(mission_path, vehicle_path, "json")
    payload = json.loads(result.stdout)

    assert result.exit_code == int(CliExitCode.SUCCESS)
    advisory = next(
        item
        for item in payload["result"]["advisories"]
        if item["code"] == "AIRSPACE_CLASS_EVIDENCE_INCOMPLETE"
    )
    assert "'adjacent-class-zone'=Class D" in advisory["message"]
    assert "does not verify" in advisory["message"]
    assert "geofences" in payload["provenance"]["inputs"]


def test_aerodrome_environment_yields_higher_arc_than_low_altitude(
    tmp_path: Path,
) -> None:
    low_dir = tmp_path / "low"
    aero_dir = tmp_path / "aero"
    low_dir.mkdir()
    aero_dir.mkdir()

    low_mission, low_vehicle = _write_inputs(
        low_dir,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )
    aero_mission, aero_vehicle = _write_inputs(
        aero_dir,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "aerodrome_environment": True,
        },
    )

    low = json.loads(_invoke(low_mission, low_vehicle, "json").stdout)["result"]
    aero = json.loads(_invoke(aero_mission, aero_vehicle, "json").stdout)["result"]

    assert low["air_risk_class"] == "b"
    assert aero["air_risk_class"] == "c"


def test_missing_airspace_is_rejected(tmp_path: Path) -> None:
    mission_path, vehicle_path = _write_inputs(tmp_path, airspace=None)

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "Airspace descriptor is required" in result.stdout


def test_missing_assessed_ground_footprint_is_rejected(tmp_path: Path) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
        include_footprint=False,
    )

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "centerline-only population output is diagnostic" in result.stdout


def test_conservative_ground_risk_buffer_must_cover_operational_height(
    tmp_path: Path,
) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
        sora={
            "ground_risk_footprint": {
                "operational_volume_margin_m": 30.0,
                "ground_risk_buffer_m": 50.0,
                "vertical_contingency_margin_m": 10.0,
                "maximum_height_agl_m": 130.0,
                "derivation": "Deliberately undersized test fixture",
            }
        },
        include_footprint=False,
    )

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "must be at least the declared maximum_height_agl_m" in result.stdout
    assert (
        "checked against the lowest terrain anywhere inside the declared "
        "footprint corridor"
    ) in result.stdout


def test_airspace_ceiling_must_cover_verified_maximum_height(tmp_path: Path) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 1.0,
            "over_urban_area": False,
        },
    )

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "must cover the declared ground-risk footprint" in result.stdout


def test_grc_above_seven_flags_certified_category(tmp_path: Path) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            # The assessed footprint is not rural, and the ARC check now says so.
            "over_urban_area": True,
        },
        dimension_m=20.0,
        density_ppl_km2=600.0,
    )

    result = _invoke(mission_path, vehicle_path, "json")
    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    assessment = json.loads(result.stdout)["result"]

    assert assessment["final_grc"] > 7
    assert assessment["sail"] is None
    assert assessment["category_outcome"] == "certified"
    assert assessment["applicable_osos"] == []
    assert "OPERATION_OUTSIDE_SPECIFIC_CATEGORY" in {
        advisory["code"] for advisory in assessment["advisories"]
    }


def test_ground_risk_mitigation_credit_is_rejected_but_reported(
    tmp_path: Path,
) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            # The assessed footprint is not rural, and the ARC check now says so.
            "over_urban_area": True,
        },
        density_ppl_km2=600.0,  # density row -> iGRC 5 for a 1 m vehicle
        sora={
            "ground_risk_mitigations": {
                "m1a_sheltering": {
                    "applied": True,
                    "robustness": "medium",
                    "evidence": "Test sheltering dossier",
                },
            }
        },
    )

    result = _invoke(mission_path, vehicle_path, "json")

    # The only problem is the applied mitigation declaration: the assessment
    # is still written without credit, and the exit code is INFEASIBLE (10).
    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    assessment = json.loads(result.stdout)["result"]
    assert assessment["intrinsic_grc"] == 5
    assert assessment["final_grc"] == 5
    assert assessment["within_specific_category_method_scope"] is True
    assert assessment["ground_risk_mitigations"] == [
        {
            "mitigation_id": "M1(A)",
            "title": "Strategic mitigation by sheltering",
            "robustness": "medium",
            "evidence": "Test sheltering dossier",
            "nominal_grc_credit": 0,
            "grc_credit": 0,
            "credit_status": "credit_rejected_pending_annex_b",
        }
    ]
    advisory = next(
        advisory
        for advisory in assessment["advisories"]
        if advisory["code"] == "GROUND_MITIGATION_CREDIT_REJECTED"
    )
    assert "Annex B integrity-and-assurance criteria evaluator" in advisory["message"]
    assert "free-text evidence reference cannot earn GRC credit" in advisory["message"]


def test_tactical_air_risk_credit_is_rejected(tmp_path: Path) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        # above 500 ft AGL in controlled airspace -> ARC-d
        airspace={"class": "C", "max_altitude_agl_m": 300.0},
        sora={
            "air_risk": {
                "tactical_mitigation": {
                    "applied": True,
                    "robustness": "high",
                    "evidence": "Test DAA dossier",
                }
            }
        },
    )

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "Mission file failed schema validation" in result.stdout


def test_markdown_request_cannot_bypass_mitigation_credit_gate(tmp_path: Path) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            # The assessed footprint is not rural, and the ARC check now says so.
            "over_urban_area": True,
        },
        density_ppl_km2=600.0,
        sora={
            "ground_risk_mitigations": {
                "m1a_sheltering": {
                    "applied": True,
                    "robustness": "medium",
                    "evidence": "Test sheltering dossier",
                },
            }
        },
    )

    result = _invoke(mission_path, vehicle_path, "markdown")

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    assert "## Declared Ground Risk Mitigations: NO CREDIT APPLIED" in result.stdout
    assert "REJECTED pending an Annex B" in result.stdout
    assert "assume NO mitigation credit" in result.stdout
    assert "credit_rejected_pending_annex_b" in result.stdout
    assert "(declared mitigation credit rejected)" in result.stdout
    assert "Annex B integrity-and-assurance criteria evaluator" in result.stdout


def test_unsupported_sora_version_is_rejected(tmp_path: Path) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
        density_ppl_km2=600.0,
        sora={
            "version": "9.9",
        },
    )

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "Mission file failed schema validation" in result.stdout


def test_missing_dimension_is_rejected_for_sora(tmp_path: Path) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
        dimension_m=None,
    )

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "Ground Risk Class was not computed" in result.stdout


def test_sora_rejects_diagnostic_population_grid(tmp_path: Path) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )
    population_path = tmp_path / "population.yaml"
    population = yaml.safe_load(population_path.read_text(encoding="utf-8"))
    population.pop("schema_version")
    _write_yaml(population_path, population)

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "requires a population-grid.v2 asset" in result.stdout


def test_sora_rejects_expired_population_evidence(tmp_path: Path) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )
    population_path = tmp_path / "population.yaml"
    population = yaml.safe_load(population_path.read_text(encoding="utf-8"))
    population["metadata"]["valid_until"] = "2026-06-01T00:00:00Z"
    _write_yaml(population_path, population)

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "outside the population evidence validity interval" in result.stdout


def test_sora_rejects_declared_height_below_resolved_route_plus_margin(
    tmp_path: Path,
) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )
    mission = yaml.safe_load(mission_path.read_text(encoding="utf-8"))
    mission["sora"]["ground_risk_footprint"]["maximum_height_agl_m"] = 125.0
    _write_yaml(mission_path, mission)

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "route maximum AGL over the declared 330.000 m footprint corridor" in (
        result.stdout
    )
    assert "vertical_contingency_margin_m" in result.stdout


def test_sora_preserves_estimator_infeasibility_reason(tmp_path: Path) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )
    vehicle = yaml.safe_load(vehicle_path.read_text(encoding="utf-8"))
    vehicle["energy"]["battery_capacity_wh"] = 1.0
    _write_yaml(vehicle_path, vehicle)

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.INFEASIBLE)
    assert "INSUFFICIENT_ENERGY" in result.stdout
    assert "Ground Risk Class was not computed" not in result.stdout


def test_operational_footprint_assembly_forces_highest_population_band(
    tmp_path: Path,
) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            # The assessed footprint is not rural, and the ARC check now says so.
            "over_urban_area": True,
        },
        density_ppl_km2=12.0,
        operational_footprint_assemblies_present=True,
    )

    result = _invoke(mission_path, vehicle_path, "json")
    assessment = json.loads(result.stdout)["result"]

    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert assessment["intrinsic_grc"] == 7
    assert (
        assessment["population_evidence"]["operational_footprint_assemblies_present"]
        is True
    )


# ---------------------------------------------------------------------------
# Route AGL verification: stored path coordinate order
# ---------------------------------------------------------------------------


class _RecordingTerrainProvider:
    """Records every segment the AGL check asks about, as (lat, lon) pairs."""

    provider_id = "recording"

    def __init__(self) -> None:
        self.queried: list[tuple[float, float]] = []
        self.corridor_half_widths_m: list[float] = []

    def elevation_at(self, lat: float, lon: float) -> float | None:
        return 0.0

    def conservative_max_elevation_along_segment(
        self, start_lat, start_lon, end_lat, end_lon, *, geod, corridor_half_width_m=0.0
    ):
        return 0.0

    def conservative_min_elevation_along_segment(
        self, start_lat, start_lon, end_lat, end_lon, *, geod, corridor_half_width_m=0.0
    ):
        self.queried.append((start_lat, start_lon))
        self.queried.append((end_lat, end_lon))
        self.corridor_half_widths_m.append(corridor_half_width_m)
        return 0.0


class _SegmentOnlyTerrainProvider:
    """A provider written against the pre-corridor Protocol.

    It answers for the centreline whatever it is asked, which is precisely the
    provider the footprint check must refuse rather than quietly believe.
    """

    provider_id = "segment_only"

    def elevation_at(self, lat: float, lon: float) -> float | None:
        return 0.0

    def conservative_min_elevation_along_segment(
        self, start_lat, start_lon, end_lat, end_lon, *, geod
    ):
        return 0.0


class _KwargsOnlyTerrainProvider(_SegmentOnlyTerrainProvider):
    """A legacy provider that silently swallows unknown keyword arguments."""

    def conservative_min_elevation_along_segment(
        self, start_lat, start_lon, end_lat, end_lon, *, geod, **kwargs
    ):
        return 0.0


def _turning_mission():
    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.route = [
        RouteItem(
            id="north",
            action=MissionAction.WAYPOINT,
            lat=52.05,
            lon=4.0,
            altitude_m=120.0,
        ),
        RouteItem(
            id="east",
            action=MissionAction.WAYPOINT,
            lat=52.05,
            lon=4.08,
            altitude_m=120.0,
        ),
    ]
    return mission


@pytest.mark.parametrize("fidelity", ["v1", "v2"])
def test_route_agl_check_never_transposes_stored_path_coordinates(
    fidelity: str,
) -> None:
    """Materialized turn arcs store (lon, lat); the AGL walk must not swap them.

    Unpacking them as (lat, lon) sent every turn-arc query to lat 4.0, lon 52.05
    - a different continent - so the check either aborted on a narrow terrain
    grid or verified height over the wrong ground.
    """

    estimate = estimate_mission_distance_time(
        _turning_mission(),
        make_vehicle(),
        options=EstimationOptions(fidelity=fidelity),
    )
    provider = _RecordingTerrainProvider()

    _conservative_route_max_agl_m(estimate, terrain_provider=provider)

    assert provider.queried
    for lat, lon in provider.queried:
        assert 51.9 <= lat <= 52.2, f"latitude {lat} is not on the mission route"
        assert 3.9 <= lon <= 4.2, f"longitude {lon} is not on the mission route"


def test_route_agl_check_covers_materialized_turn_arcs() -> None:
    """The v2 arc must contribute more sampled segments than the v1 corner."""

    v1 = estimate_mission_distance_time(
        _turning_mission(), make_vehicle(), options=EstimationOptions(fidelity="v1")
    )
    v2 = estimate_mission_distance_time(
        _turning_mission(), make_vehicle(), options=EstimationOptions(fidelity="v2")
    )
    v1_provider = _RecordingTerrainProvider()
    v2_provider = _RecordingTerrainProvider()

    _conservative_route_max_agl_m(v1, terrain_provider=v1_provider)
    _conservative_route_max_agl_m(v2, terrain_provider=v2_provider)

    assert any(leg.phase == LegPhase.TURN_ARC for leg in v2.legs)
    assert len(v2_provider.queried) > len(v1_provider.queried)


def test_route_agl_check_passes_the_full_footprint_width_to_terrain() -> None:
    estimate = estimate_mission_distance_time(_turning_mission(), make_vehicle())
    provider = _RecordingTerrainProvider()

    _conservative_route_max_agl_m(
        estimate,
        terrain_provider=provider,
        corridor_half_width_m=330.0,
    )

    assert provider.corridor_half_widths_m
    assert set(provider.corridor_half_widths_m) == {330.0}


def test_route_agl_check_refuses_a_legacy_centerline_only_provider() -> None:
    estimate = estimate_mission_distance_time(_turning_mission(), make_vehicle())

    with pytest.raises(ValueError, match="cannot prove conservative minimum"):
        _conservative_route_max_agl_m(
            estimate,
            terrain_provider=_SegmentOnlyTerrainProvider(),
            corridor_half_width_m=330.0,
        )


def test_route_agl_check_refuses_a_provider_that_only_swallows_kwargs() -> None:
    estimate = estimate_mission_distance_time(_turning_mission(), make_vehicle())

    with pytest.raises(ValueError, match="cannot prove conservative minimum"):
        _conservative_route_max_agl_m(
            estimate,
            terrain_provider=_KwargsOnlyTerrainProvider(),
            corridor_half_width_m=330.0,
        )


def test_sora_markdown_carries_provenance(tmp_path: Path) -> None:
    """The filed artifact must say what produced it and what it was proven on.

    render_sora_markdown discarded everything but .result, so the report named
    neither the tool version, the SORA edition, the population vintage, nor the
    input digests, and the terrain that gates the AGL check was absent from
    provenance entirely.
    """

    repo = Path(__file__).resolve().parents[1]
    mission_path = repo / "examples/missions/pipeline_demo_001_ground_risk.yaml"
    result = _RUNNER.invoke(
        app,
        [
            "sora",
            str(mission_path),
            str(repo / "examples/vehicles/quadplane_v1_ground_risk.yaml"),
            "--format",
            "markdown",
        ],
    )

    out = result.stdout
    assert "## Provenance" in out
    assert "Tool version:" in out
    assert "SORA version:" in out
    assert "Population year:" in out
    assert "Input `terrain`:" in out
    assert "Input `population`:" in out


def test_banner_names_airspace_currency_among_what_was_not_assessed(
    tmp_path: Path,
) -> None:
    """The filed artifact enumerated two omissions and implied the rest was done.

    No NOTAM, TFR, UAS geo-zone or dynamic-airspace evaluation exists anywhere
    in the tool, but the INCOMPLETE SORA banner listed only Annex E containment
    and OSO compliance, so a reader concluded the airspace side had been
    assessed. SORA 2.5 §4.6.4(b) (p.46) warns that "Local circumstances could
    invalidate the aircraft density assumptions of the SORA, for example with
    special events." docs/roadmap.md disclosed it; the report an authority
    receives did not.
    """

    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )

    result = _invoke(mission_path, vehicle_path, "markdown")

    assert result.exit_code == int(CliExitCode.SUCCESS)
    assert "airspace currency are NOT ASSESSED" in result.stdout
    assert "No NOTAM, TFR, UAS geo-zone" in result.stdout
    assert "4.6.4(b)" in result.stdout


def test_report_says_which_arc_inputs_were_declared_rather_than_derived(
    tmp_path: Path,
) -> None:
    """"ARC rationale" read as a derived finding; two of its inputs are not.

    The singular class remains an operator declaration. A relevant labelled
    keep-out zone may refute it, but SORA permits multiple classes across the
    volume and this asset is incomplete, so consistency is not verification.
    """

    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )

    result = _invoke(mission_path, vehicle_path, "markdown")

    assert "ARC input provenance:" in result.stdout
    assert "OPERATOR-DECLARED worst-case value" in result.stdout
    assert "equal/lower-risk label, or absence cannot" in result.stdout
    assert "verify exclusivity, completeness, or currency" in result.stdout
    assert "multiple classifications across the operational volume" in result.stdout
    assert "ground-population density does not verify airspace urbanity" in (
        result.stdout
    )


def test_report_states_that_the_agl_check_covers_the_declared_corridor(
    tmp_path: Path,
) -> None:
    """The filed 1:1 floor names the full terrain region it was checked over."""

    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )

    result = _invoke(mission_path, vehicle_path, "markdown")

    assert "Maximum height terrain check:          lowest terrain anywhere" in (
        result.stdout
    )
    assert "330.0 m footprint corridor" in result.stdout
    assert "supplied elevation grid only" in result.stdout


def test_sora_rejects_a_population_grid_that_misstates_its_resolution(
    tmp_path: Path,
) -> None:
    """The Provenance block printed the declared figure straight to the authority.

    metadata.effective_resolution_m was validated only as positive, so a grid of
    0.01 degree cells (1113 m x 685 m at latitude 52) could be filed as 100 m
    evidence.
    """

    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )
    population_path = tmp_path / "population.yaml"
    population = yaml.safe_load(population_path.read_text(encoding="utf-8"))
    population["metadata"]["effective_resolution_m"] = 100.0
    _write_yaml(population_path, population)

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
    assert "does not describe this grid" in result.stdout
    assert "1113.2 m north-south by 685.4 m east-west" in result.stdout


def test_provenance_prints_the_resolution_the_grid_actually_has(
    tmp_path: Path,
) -> None:
    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
    )

    result = _invoke(mission_path, vehicle_path, "markdown")

    assert "Population resolution m: `685.4`" in result.stdout


def test_dense_ground_population_does_not_verify_airspace_urbanity(
    tmp_path: Path,
) -> None:
    """Ground-risk density and aircraft encounter environment are distinct."""

    mission_path, vehicle_path = _write_inputs(
        tmp_path,
        airspace={
            "class": "G",
            "max_altitude_agl_m": 130.0,
            "over_urban_area": False,
        },
        density_ppl_km2=600.0,
    )

    result = _invoke(mission_path, vehicle_path, "json")

    assert result.exit_code == int(CliExitCode.SUCCESS)
    payload = json.loads(result.stdout)
    assert payload["result"]["initial_air_risk_class"] == "b"
    assert "operator-declared" in payload["result"]["air_risk_rationale"]


# ---------------------------------------------------------------------------
# Route AGL verification: fixed-wing loiter orbits
# ---------------------------------------------------------------------------


_ORBIT_LAT = 52.002
_ORBIT_LON = 4.004
_ORBIT_RADIUS_M = 80.0
_GORGE_DEPTH_M = -300.0


class _GorgeUnderTheOrbitRing:
    """Flat ground everywhere except a gorge on the due-east arc of the ring.

    The gorge is confined to azimuth 75..105 degrees from the orbit centre so
    the inbound transit -- which approaches from the south-west and stops at
    the centre -- never crosses it. Only the ring the aircraft actually flies
    reaches this ground.
    """

    provider_id = "gorge_ring"

    def elevation_at(self, lat: float, lon: float) -> float | None:
        geod = Geod(ellps="WGS84")
        azimuth_deg, _, distance_m = geod.inv(_ORBIT_LON, _ORBIT_LAT, lon, lat)
        if (
            abs(abs(float(distance_m)) - _ORBIT_RADIUS_M) <= 15.0
            and 75.0 <= float(azimuth_deg) % 360.0 <= 105.0
        ):
            return _GORGE_DEPTH_M
        return 0.0

    def conservative_min_elevation_along_segment(
        self,
        start_lat,
        start_lon,
        end_lat,
        end_lon,
        *,
        geod,
        corridor_half_width_m=0.0,
    ):
        track_deg, _, distance_m = geod.inv(start_lon, start_lat, end_lon, end_lat)
        distance_m = abs(float(distance_m))
        steps = max(1, math.ceil(distance_m / 5.0))
        minimum = float("inf")
        for index in range(steps + 1):
            lon, lat, _ = geod.fwd(
                start_lon, start_lat, track_deg, distance_m * index / steps
            )
            for offset_m in (0.0, corridor_half_width_m, -corridor_half_width_m):
                if offset_m == 0.0:
                    probe_lat, probe_lon = lat, lon
                else:
                    probe_lon, probe_lat, _ = geod.fwd(
                        lon, lat, track_deg + 90.0, offset_m
                    )
                elevation = self.elevation_at(probe_lat, probe_lon)
                if elevation is not None:
                    minimum = min(minimum, elevation)
        return None if minimum == float("inf") else minimum


def _orbiting_loiter_estimate():
    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    loiter = mission.route[2]
    loiter.lat, loiter.lon = _ORBIT_LAT, _ORBIT_LON
    mission.route = [loiter]
    vehicle = make_fw_vehicle()
    vehicle.performance.turn_radius_m = _ORBIT_RADIUS_M
    estimate = estimate_mission_distance_time(
        mission, vehicle, options=EstimationOptions(fidelity="v2")
    )
    dwell = next(leg for leg in estimate.legs if leg.phase == LegPhase.LOITER_DWELL)
    # The defect's precondition: the stored leg is the orbit centre, with no
    # path to walk and zero displacement between its endpoints.
    assert dwell.path_coordinates is None
    assert (dwell.start_lat, dwell.start_lon) == (dwell.end_lat, dwell.end_lon)
    return estimate, vehicle, dwell


def test_route_agl_check_measures_terrain_under_the_flown_loiter_orbit() -> None:
    """A fixed-wing loiter dwell is stored at the orbit centre, not on the ring.

    Iterating legs and falling back to start/end collapsed the dwell to that
    centre, so terrain under the ring at turn_radius_m was never queried. With
    a 300 m gorge under the ring and flat ground elsewhere the check reported
    132 m AGL against a true 432 m: the operator would file a 1:1 ground-risk
    buffer 300 m too small over ground the aircraft overflies every lap.
    """

    estimate, vehicle, dwell = _orbiting_loiter_estimate()

    resolved_agl_m = _conservative_route_max_agl_m(
        estimate,
        terrain_provider=_GorgeUnderTheOrbitRing(),
        corridor_half_width_m=0.0,
        loiter_orbit_radius_m=vehicle.performance.turn_radius_m,
    )

    assert resolved_agl_m == pytest.approx(
        dwell.start_alt_amsl_m - _GORGE_DEPTH_M, abs=1.0
    )


def test_route_agl_check_refuses_an_orbit_it_cannot_reconstruct() -> None:
    """Without the orbit radius the ring is unknowable, so the check fails closed.

    Reporting the centre's height would be an unproven footprint presented as a
    validated one, which is the same trade the corridor-coverage check already
    refuses.
    """

    estimate, _vehicle, _dwell = _orbiting_loiter_estimate()

    with pytest.raises(ValueError, match="loiter"):
        _conservative_route_max_agl_m(
            estimate,
            terrain_provider=_GorgeUnderTheOrbitRing(),
            corridor_half_width_m=0.0,
        )


def test_route_agl_check_leaves_a_station_keep_dwell_at_its_hold_point() -> None:
    """A hover dwell has no ground track to reconstruct and needs no radius.

    It records path_distance_m == 0, so the orbit reconstruction must not fire
    and a hover-capable mission must not start demanding a turn radius.
    """

    mission = make_mission()
    mission.constraints.require_rth_reserve = False
    mission.route = [mission.route[2]]
    estimate = estimate_mission_distance_time(mission, make_vehicle())
    dwell = next(leg for leg in estimate.legs if leg.phase == LegPhase.LOITER_DWELL)
    assert dwell.path_distance_m == 0.0
    provider = _RecordingTerrainProvider()

    _conservative_route_max_agl_m(estimate, terrain_provider=provider)

    assert provider.queried
    for lat, lon in provider.queried:
        assert abs(lat - dwell.start_lat) < 0.01 or abs(lon - dwell.start_lon) < 0.01
