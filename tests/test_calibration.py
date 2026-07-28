"""Tests for calibration profile fitting and apply (Ticket 083)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from bvlos_sim.adapters.cli import app

from bvlos_sim.adapters.calibration import (
    CalibrationInput,
    CalibrationMismatchError,
    apply_calibration,
    apply_calibration_candidate,
    fit_calibration_profile,
    load_and_apply_calibration,
    load_calibration_profile,
    write_calibration_profile,
)
from bvlos_sim.adapters.calibration.fitter import fitted_parameters_sha256
from bvlos_sim.adapters.calibration.apply import CalibrationEvidenceError
from bvlos_sim.adapters.calibration.io import (
    CALIBRATION_TRACES_INPUT_NAME,
    load_verify_and_apply_calibration,
    verify_calibration_dataset,
)
from bvlos_sim.adapters.canonical_json import render_canonical_json
from bvlos_sim.adapters.operational_readiness import evaluate_operational_readiness
from bvlos_sim.estimator import try_estimate_mission_distance_time
from bvlos_sim.estimator.core.enums import (
    NON_WAIVABLE_WARNING_CODES,
    LegPhase,
    WarningCode,
)
from bvlos_sim.estimator.execution.energy import descent_power_fallback_w
from bvlos_sim.schemas.mission import MissionPlan
from bvlos_sim.schemas.vehicle import VehicleProfile
from bvlos_sim.schemas.vehicle_enums import CalibrationStatus
from tests.helpers import make_mission, make_mission_payload
from bvlos_sim.adapters.flight_log import ingest_dataflash_log
from bvlos_sim.adapters.io import InputLoadError, load_vehicle
from bvlos_sim.adapters.phase_segmentation import segment_trace
from bvlos_sim.schemas.calibration import (
    CALIBRATION_PROFILE_SCHEMA_VERSION,
    REQUIRED_ENERGY_CALIBRATION_PARAMETERS,
    CalibratedParameter,
    CalibratedParameterName,
    CalibrationLineageState,
    CalibrationProfile,
    CalibrationProvenance,
    VerifiedCalibration,
    energy_calibration_coverage_gap,
)
from bvlos_sim.schemas.flight_log import (
    FlightTraceProvenance,
    FlightTraceRecord,
    NormalizedFlightTrace,
)
from bvlos_sim.schemas.phase_segment import (
    PHASE_SEGMENT_SCHEMA_VERSION,
    PhaseSegment,
    PhaseSegmentResult,
    SegmentationMetadata,
    TracePhase,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_LOG = REPO_ROOT / "examples" / "flight_logs" / "pipeline_demo_001.log"
EXAMPLE_VEHICLE = REPO_ROOT / "examples" / "vehicles" / "quadplane_v1.yaml"
EXAMPLE_MISSION = REPO_ROOT / "examples" / "missions" / "pipeline_demo_001.yaml"
EXAMPLE_TRACE = REPO_ROOT / "examples" / "flight_logs" / "pipeline_demo_001_trace.json"
EXAMPLE_CALIBRATION = (
    REPO_ROOT / "examples" / "calibration" / "quadplane_v1_calibration.json"
)

runner = CliRunner()

_PROVENANCE = FlightTraceProvenance(
    source_format="test",
    raw_log_sha256="0" * 64,
    raw_log_filename="test.log",
    tool_version="0.0.0",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _record(
    t: float,
    *,
    alt: float | None = None,
    speed: float | None = None,
    wind_e: float | None = None,
    wind_n: float | None = None,
    heading: float | None = 0.0,
    current: float | None = None,
    voltage: float | None = None,
) -> FlightTraceRecord:
    return FlightTraceRecord(
        timestamp_s=t,
        lat_deg=47.0,
        lon_deg=9.0,
        alt_amsl_m=alt,
        groundspeed_mps=speed,
        heading_deg=heading,
        wind_east_mps=wind_e,
        wind_north_mps=wind_n,
        battery_current_a=current,
        battery_voltage_v=voltage,
    )


def _trace(*records: FlightTraceRecord, trace_id: str = "t1") -> NormalizedFlightTrace:
    return NormalizedFlightTrace(
        schema_version="flight-trace.v1",
        trace_id=trace_id,
        provenance=_PROVENANCE,
        records=list(records),
    )


def _segment(
    records: list[FlightTraceRecord],
    *,
    phase: TracePhase,
    estimator_leg_phase: str | None,
    start: int,
    end: int,
) -> PhaseSegment:
    return PhaseSegment(
        phase=phase,
        start_index=start,
        end_index=end,
        start_time_s=records[start].timestamp_s,
        end_time_s=records[end].timestamp_s,
        record_count=end - start + 1,
        estimator_leg_phase=estimator_leg_phase,
    )


def _segments(*segments: PhaseSegment, trace_id: str = "t1") -> PhaseSegmentResult:
    return PhaseSegmentResult(
        schema_version=PHASE_SEGMENT_SCHEMA_VERSION,
        trace_id=trace_id,
        segments=list(segments),
        metadata=SegmentationMetadata(
            method="test", source_fields_used=[], unknown_record_count=0
        ),
    )


def _vehicle():
    vehicle, _ = load_vehicle(EXAMPLE_VEHICLE)
    return vehicle


def _fit(*inputs: CalibrationInput, calibration_id: str = "cal-1", **kwargs):
    return fit_calibration_profile(
        vehicle=_vehicle(),
        inputs=list(inputs),
        calibration_id=calibration_id,
        tool_version="0.0.0",
        **kwargs,
    )


def _param(profile: CalibrationProfile, name: CalibratedParameterName):
    return next(
        (p for p in profile.parameters if p.parameter == name),
        None,
    )


# ---------------------------------------------------------------------------
# Cruise speed
# ---------------------------------------------------------------------------


def test_cruise_speed_fit_from_transit_segments() -> None:
    records = [
        _record(0.0, speed=20.0, heading=90.0, wind_e=5.0, wind_n=0.0),
        _record(5.0, speed=15.0, heading=0.0, wind_e=0.0, wind_n=0.0),
        _record(10.0, speed=10.0, heading=270.0, wind_e=5.0, wind_n=0.0),
    ]
    trace = _trace(*records)
    segments = _segments(
        _segment(
            records,
            phase=TracePhase.TRANSIT,
            estimator_leg_phase="transit",
            start=0,
            end=2,
        )
    )
    profile = _fit(CalibrationInput(trace=trace, segments=segments))

    cruise = _param(profile, CalibratedParameterName.CRUISE_SPEED_MPS)
    assert cruise is not None
    assert cruise.fitted_value == pytest.approx(15.0)
    assert cruise.confidence_low == pytest.approx(15.0)
    assert cruise.confidence_high == pytest.approx(15.0)
    assert cruise.sample_count == 3
    assert cruise.unit == "m/s"
    assert cruise.spread == pytest.approx(0.0, abs=1e-12)
    assert any("5.00 m/s" in c for c in cruise.applicable_conditions)


def test_cruise_speed_is_not_fit_without_complete_wind_vector_and_course() -> None:
    records = [
        _record(0.0, speed=18.0, heading=None, wind_e=0.0, wind_n=0.0),
        _record(5.0, speed=18.0, heading=0.0, wind_e=None, wind_n=0.0),
    ]
    segments = _segments(
        _segment(
            records,
            phase=TracePhase.TRANSIT,
            estimator_leg_phase="transit",
            start=0,
            end=1,
        )
    )

    profile = _fit(CalibrationInput(trace=_trace(*records), segments=segments))

    assert _param(profile, CalibratedParameterName.CRUISE_SPEED_MPS) is None
    assert any("both east/north wind components" in note for note in profile.notes)


# ---------------------------------------------------------------------------
# Climb / descent rate
# ---------------------------------------------------------------------------


def test_climb_rate_fit_from_vertical_rate() -> None:
    # 0->10 m over 5 s = 2.0 m/s; 10->25 m over 5 s = 3.0 m/s.
    records = [_record(0.0, alt=0.0), _record(5.0, alt=10.0), _record(10.0, alt=25.0)]
    segments = _segments(
        _segment(
            records, phase=TracePhase.CLIMB, estimator_leg_phase=None, start=0, end=2
        )
    )
    profile = _fit(CalibrationInput(trace=_trace(*records), segments=segments))
    climb = _param(profile, CalibratedParameterName.CLIMB_RATE_MPS)
    assert climb is not None
    assert climb.fitted_value == pytest.approx(2.5)
    assert climb.confidence_low == pytest.approx(2.0)
    assert climb.confidence_high == pytest.approx(3.0)
    assert climb.sample_count == 2
    assert any("AMSL band 0.0 to 25.0 m" in c for c in climb.applicable_conditions)


def test_descent_rate_fit_stored_as_positive_magnitude() -> None:
    # 100->90 over 5 s = -2.0; 90->75 over 5 s = -3.0 -> magnitudes 2.0, 3.0.
    records = [
        _record(0.0, alt=100.0),
        _record(5.0, alt=90.0),
        _record(10.0, alt=75.0),
    ]
    segments = _segments(
        _segment(
            records, phase=TracePhase.DESCENT, estimator_leg_phase=None, start=0, end=2
        )
    )
    profile = _fit(CalibrationInput(trace=_trace(*records), segments=segments))
    descent = _param(profile, CalibratedParameterName.DESCENT_RATE_MPS)
    assert descent is not None
    assert descent.fitted_value == pytest.approx(2.5)
    assert descent.confidence_low == pytest.approx(2.0)
    assert descent.confidence_high == pytest.approx(3.0)
    assert descent.sample_count == 2


def test_small_vertical_rate_below_threshold_is_not_climb() -> None:
    # 0.2 m/s is below the 0.5 m/s climb threshold -> no climb fit.
    records = [_record(0.0, alt=0.0), _record(10.0, alt=2.0)]
    segments = _segments(
        _segment(
            records, phase=TracePhase.CLIMB, estimator_leg_phase=None, start=0, end=1
        )
    )
    profile = _fit(CalibrationInput(trace=_trace(*records), segments=segments))
    assert _param(profile, CalibratedParameterName.CLIMB_RATE_MPS) is None
    assert any("climb_rate_mps not fit" in note for note in profile.notes)


# ---------------------------------------------------------------------------
# Station-keep wind authority
# ---------------------------------------------------------------------------


def test_station_keep_authority_is_max_observed_hold_wind() -> None:
    records = [
        _record(0.0, speed=0.5, wind_e=3.0, wind_n=4.0),  # wind 5.0
        _record(5.0, speed=0.8, wind_e=6.0, wind_n=8.0),  # wind 10.0
    ]
    trace = _trace(*records)
    segments = _segments(
        _segment(
            records,
            phase=TracePhase.LOITER,
            estimator_leg_phase="loiter_dwell",
            start=0,
            end=1,
        )
    )
    profile = _fit(CalibrationInput(trace=trace, segments=segments))
    authority = _param(profile, CalibratedParameterName.MAX_STATION_KEEP_WIND_MPS)
    assert authority is not None
    # Demonstrated authority is the strongest wind held against, not the mean.
    assert authority.fitted_value == pytest.approx(10.0)
    assert authority.confidence_low == pytest.approx(5.0)
    assert authority.confidence_high == pytest.approx(10.0)
    assert authority.sample_count == 2


def test_moving_loiter_records_excluded_from_station_keep() -> None:
    records = [_record(0.0, speed=5.0, wind_e=3.0, wind_n=4.0)]  # not holding
    trace = _trace(*records)
    segments = _segments(
        _segment(
            records,
            phase=TracePhase.LOITER,
            estimator_leg_phase="loiter_dwell",
            start=0,
            end=0,
        )
    )
    profile = _fit(CalibrationInput(trace=trace, segments=segments))
    assert _param(profile, CalibratedParameterName.MAX_STATION_KEEP_WIND_MPS) is None
    assert any("max_station_keep_wind_mps not fit" in n for n in profile.notes)


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------


def test_provenance_carries_sorted_traces_version_and_links() -> None:
    records = [
        _record(0.0, speed=18.0, wind_e=0.0, wind_n=0.0),
        _record(5.0, speed=18.0, wind_e=0.0, wind_n=0.0),
    ]
    seg_a = _segments(
        _segment(
            records,
            phase=TracePhase.TRANSIT,
            estimator_leg_phase="transit",
            start=0,
            end=1,
        ),
        trace_id="zzz",
    )
    seg_b = _segments(
        _segment(
            records,
            phase=TracePhase.TRANSIT,
            estimator_leg_phase="transit",
            start=0,
            end=1,
        ),
        trace_id="aaa",
    )
    profile = _fit(
        CalibrationInput(trace=_trace(*records, trace_id="zzz"), segments=seg_a),
        CalibrationInput(trace=_trace(*records, trace_id="aaa"), segments=seg_b),
        validation_report_ids=["v2", "v1"],
    )
    assert profile.provenance.source_trace_ids == ["aaa", "zzz"]
    assert profile.provenance.validation_report_ids == ["v1", "v2"]
    assert profile.provenance.tool_version == "0.0.0"
    assert profile.provenance.calibration_dataset_version.startswith("ds-2-")
    cruise = _param(profile, CalibratedParameterName.CRUISE_SPEED_MPS)
    assert cruise is not None
    assert (
        cruise.calibration_dataset_version
        == profile.provenance.calibration_dataset_version
    )


def test_trace_id_mismatch_between_trace_and_segments_raises() -> None:
    records = [_record(0.0, speed=18.0)]
    bad = _segments(trace_id="other")
    with pytest.raises(ValueError, match="does not match"):
        _fit(CalibrationInput(trace=_trace(*records, trace_id="t1"), segments=bad))


def test_dataset_version_changes_when_trace_content_changes() -> None:
    first_records = [
        _record(0.0, speed=18.0, wind_e=0.0, wind_n=0.0),
        _record(5.0, speed=18.0, wind_e=0.0, wind_n=0.0),
    ]
    second_records = [
        _record(0.0, speed=19.0, wind_e=0.0, wind_n=0.0),
        _record(5.0, speed=19.0, wind_e=0.0, wind_n=0.0),
    ]
    segments = _segments(
        _segment(
            first_records,
            phase=TracePhase.TRANSIT,
            estimator_leg_phase="transit",
            start=0,
            end=1,
        )
    )

    first = _fit(CalibrationInput(trace=_trace(*first_records), segments=segments))
    second = _fit(CalibrationInput(trace=_trace(*second_records), segments=segments))

    assert (
        first.provenance.calibration_dataset_version
        != second.provenance.calibration_dataset_version
    )


def test_dataset_version_changes_with_segmentation_settings() -> None:
    records = [
        _record(0.0, speed=18.0, wind_e=0.0, wind_n=0.0),
        _record(5.0, speed=18.0, wind_e=0.0, wind_n=0.0),
    ]
    segments = _segments(
        _segment(
            records,
            phase=TracePhase.TRANSIT,
            estimator_leg_phase="transit",
            start=0,
            end=1,
        )
    )
    changed_segments = segments.model_copy(
        update={"metadata": segments.metadata.model_copy(update={"method": "changed"})}
    )

    first = _fit(CalibrationInput(trace=_trace(*records), segments=segments))
    second = _fit(CalibrationInput(trace=_trace(*records), segments=changed_segments))

    assert (
        first.provenance.calibration_dataset_version
        != second.provenance.calibration_dataset_version
    )


# ---------------------------------------------------------------------------
# Apply path
# ---------------------------------------------------------------------------


#: A dataset identifier shaped the way the fitter writes one: ds-<count>-<sha256>.
#: The apply gate refuses energy coefficients stamped with anything else, so the
#: helpers below have to look like fitter output for the tests that are not
#: about the gate itself.
_DATASET = "ds-1-" + "a" * 64


def _calibration(
    *params: CalibratedParameter,
    base_vehicle_id: str = "quadplane_v1",
    dataset_version: str = _DATASET,
    source_trace_ids: list[str] | None = None,
) -> CalibrationProfile:
    return CalibrationProfile(
        schema_version=CALIBRATION_PROFILE_SCHEMA_VERSION,
        calibration_id="cal-1",
        base_vehicle_id=base_vehicle_id,
        provenance=CalibrationProvenance(
            tool_version="0.0.0",
            calibration_dataset_version=dataset_version,
            source_trace_ids=["t1"] if source_trace_ids is None else source_trace_ids,
        ),
        parameters=list(params),
    )


def _calibrated_param(
    name: CalibratedParameterName,
    value: float,
    unit: str = "m/s",
    *,
    sample_count: int = 2,
    dataset_version: str = _DATASET,
) -> CalibratedParameter:
    return CalibratedParameter(
        parameter=name,
        fitted_value=value,
        unit=unit,
        sample_count=sample_count,
        confidence_low=value,
        confidence_high=value,
        spread=0.0,
        calibration_dataset_version=dataset_version,
        derivation="test",
    )


def _verified(profile: CalibrationProfile) -> VerifiedCalibration:
    """Test-only stand-in for the proof exercised end to end below."""
    source_ids = sorted(profile.provenance.source_trace_ids)
    return VerifiedCalibration(
        calibration_id=profile.calibration_id,
        base_vehicle_id=profile.base_vehicle_id,
        calibration_dataset_version=profile.provenance.calibration_dataset_version,
        fitted_parameters_sha256=fitted_parameters_sha256(profile.parameters),
        source_traces=tuple(
            (trace_id, "1" * 64, "2" * 64) for trace_id in source_ids
        ),
        fitted_energy_values=tuple(
            sorted(
                (
                    (parameter.parameter, parameter.fitted_value)
                    for parameter in profile.parameters
                    if parameter.parameter.value.endswith("_power_w")
                ),
                key=lambda item: item[0].value,
            )
        ),
    )


def _apply_verified(
    vehicle: VehicleProfile, profile: CalibrationProfile
) -> VehicleProfile:
    return apply_calibration(vehicle, profile, verification=_verified(profile))


def test_apply_overrides_only_listed_fields() -> None:
    vehicle = _vehicle()
    calibration = _calibration(
        _calibrated_param(CalibratedParameterName.CRUISE_SPEED_MPS, 20.0),
        _calibrated_param(CalibratedParameterName.CLIMB_RATE_MPS, 2.5),
    )
    calibrated = _apply_verified(vehicle, calibration)

    assert calibrated.performance.cruise_speed_mps == pytest.approx(20.0)
    assert calibrated.performance.climb_rate_mps == pytest.approx(2.5)
    # Untouched fields are inherited from the base vehicle.
    assert (
        calibrated.performance.descent_rate_mps == vehicle.performance.descent_rate_mps
    )
    assert calibrated.performance.max_speed_mps == vehicle.performance.max_speed_mps
    # The base vehicle is not mutated.
    assert vehicle.performance.cruise_speed_mps == pytest.approx(18.0)


def test_apply_is_noop_when_no_parameters() -> None:
    vehicle = _vehicle()
    calibrated = _apply_verified(vehicle, _calibration())
    assert calibrated is vehicle


def test_candidate_apply_never_mints_operational_calibration_proof() -> None:
    """Validation may compare a candidate without granting it flight credit."""
    candidate = apply_calibration_candidate(
        _vehicle(),
        _calibration(
            _calibrated_param(
                CalibratedParameterName.CRUISE_POWER_W,
                1.0,
                unit="W",
            )
        ),
    )

    assert candidate.energy.cruise_power_w == pytest.approx(1.0)
    assert candidate.calibration_status is CalibrationStatus.PLACEHOLDER_VALUES
    assert candidate.energy_calibration is None
    assert candidate.verified_calibration is None

    estimate = try_estimate_mission_distance_time(make_mission(), candidate)
    assert WarningCode.ENERGY_MODEL_UNCALIBRATED in {
        warning.code for warning in estimate.warnings
    }


def test_apply_vehicle_id_mismatch_rejected() -> None:
    vehicle = _vehicle()
    calibration = _calibration(
        _calibrated_param(CalibratedParameterName.CRUISE_SPEED_MPS, 20.0),
        base_vehicle_id="some_other_vehicle",
    )
    with pytest.raises(CalibrationMismatchError, match="does not match"):
        _apply_verified(vehicle, calibration)


def test_apply_revalidates_vehicle_invariants() -> None:
    vehicle = _vehicle()
    # max_speed_mps is 25.0; a calibrated cruise above it must be rejected.
    calibration = _calibration(
        _calibrated_param(CalibratedParameterName.CRUISE_SPEED_MPS, 30.0),
    )
    with pytest.raises(ValidationError):
        _apply_verified(vehicle, calibration)


def test_load_and_apply_calibration_maps_mismatch_to_input_error(
    tmp_path: Path,
) -> None:
    calibration = _calibration(
        _calibrated_param(CalibratedParameterName.CRUISE_SPEED_MPS, 20.0),
        base_vehicle_id="some_other_vehicle",
    )
    path = tmp_path / "cal.json"
    write_calibration_profile(calibration, path)
    with pytest.raises(InputLoadError) as exc_info:
        load_and_apply_calibration(_vehicle(), path)
    assert exc_info.value.input_name == "calibration"


# ---------------------------------------------------------------------------
# Determinism and I/O
# ---------------------------------------------------------------------------


def test_fit_is_deterministic() -> None:
    records = [
        _record(0.0, alt=0.0, speed=18.0, wind_e=1.0, wind_n=2.0),
        _record(5.0, alt=10.0, speed=18.0, wind_e=1.0, wind_n=2.0),
    ]
    trace = _trace(*records)
    segments = _segments(
        _segment(
            records,
            phase=TracePhase.TRANSIT,
            estimator_leg_phase="transit",
            start=0,
            end=1,
        )
    )
    first = _fit(CalibrationInput(trace=trace, segments=segments))
    second = _fit(CalibrationInput(trace=trace, segments=segments))
    assert render_canonical_json(
        first.model_dump(mode="json")
    ) == render_canonical_json(second.model_dump(mode="json"))


def test_calibration_write_read_roundtrip(tmp_path: Path) -> None:
    calibration = _calibration(
        _calibrated_param(CalibratedParameterName.CRUISE_SPEED_MPS, 18.0),
    )
    out = tmp_path / "cal.json"
    write_calibration_profile(calibration, out)
    loaded, document = load_calibration_profile(out)

    assert loaded.schema_version == CALIBRATION_PROFILE_SCHEMA_VERSION
    assert loaded.base_vehicle_id == "quadplane_v1"
    assert loaded.parameters[0].fitted_value == pytest.approx(18.0)
    assert document.format == "json"


# ---------------------------------------------------------------------------
# Full path: ingest example log -> segment -> fit
# ---------------------------------------------------------------------------


def test_full_path_from_example_log() -> None:
    trace = ingest_dataflash_log(EXAMPLE_LOG, trace_id="pipeline-demo-001-obs")
    segments = segment_trace(trace)
    profile = fit_calibration_profile(
        vehicle=_vehicle(),
        inputs=[CalibrationInput(trace=trace, segments=segments)],
        calibration_id="pipeline-demo-001-calibration",
        tool_version="0.0.0",
    )

    cruise = _param(profile, CalibratedParameterName.CRUISE_SPEED_MPS)
    climb = _param(profile, CalibratedParameterName.CLIMB_RATE_MPS)
    expected_tas = math.hypot(0.8, 18.0 - 1.5)
    assert cruise is not None and cruise.fitted_value == pytest.approx(expected_tas)
    assert climb is not None and climb.fitted_value == pytest.approx(2.5)
    # This flight neither descends nor station-keeps; both are noted, not invented.
    assert _param(profile, CalibratedParameterName.DESCENT_RATE_MPS) is None
    assert _param(profile, CalibratedParameterName.MAX_STATION_KEEP_WIND_MPS) is None
    assert any("descent_rate_mps not fit" in note for note in profile.notes)

    # Applying the fitted profile produces a usable, valid calibrated vehicle.
    calibrated = _apply_verified(_vehicle(), profile)
    assert calibrated.performance.cruise_speed_mps == pytest.approx(expected_tas)
    assert calibrated.performance.climb_rate_mps == pytest.approx(2.5)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_calibrate_json_emits_versioned_envelope() -> None:
    result = runner.invoke(
        app,
        ["calibrate", str(EXAMPLE_VEHICLE), str(EXAMPLE_TRACE), "--format", "json"],
    )
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == CALIBRATION_PROFILE_SCHEMA_VERSION
    assert payload["base_vehicle_id"] == "quadplane_v1"
    fitted = {p["parameter"] for p in payload["parameters"]}
    assert fitted == {
        "cruise_speed_mps",
        "climb_rate_mps",
        "max_station_keep_wind_mps",
        "climb_power_w",
        "cruise_power_w",
    }


def test_cli_calibrate_markdown_default() -> None:
    result = runner.invoke(app, ["calibrate", str(EXAMPLE_VEHICLE), str(EXAMPLE_TRACE)])
    assert result.exit_code == 0
    assert result.stdout.startswith("# Calibration Profile:")


def test_cli_calibrate_is_deterministic() -> None:
    args = ["calibrate", str(EXAMPLE_VEHICLE), str(EXAMPLE_TRACE), "--format", "json"]
    first = runner.invoke(app, args)
    second = runner.invoke(app, args)
    assert first.stdout == second.stdout


def test_cli_calibrate_bad_id_is_invalid_input() -> None:
    result = runner.invoke(
        app,
        [
            "calibrate",
            str(EXAMPLE_VEHICLE),
            str(EXAMPLE_TRACE),
            "--calibration-id",
            "bad id with spaces",
        ],
    )
    assert result.exit_code == 11


def test_cli_estimate_with_matching_calibration_succeeds() -> None:
    result = runner.invoke(
        app,
        [
            "estimate",
            str(EXAMPLE_MISSION),
            str(EXAMPLE_VEHICLE),
            "--calibration",
            str(EXAMPLE_CALIBRATION),
            "--calibration-traces",
            str(EXAMPLE_TRACE),
            "--format",
            "summary",
            "--engineering-only",
        ],
    )
    assert result.exit_code == 0


def test_cli_estimate_with_mismatched_calibration_is_invalid_input(
    tmp_path: Path,
) -> None:
    calibration = _calibration(
        _calibrated_param(CalibratedParameterName.CRUISE_SPEED_MPS, 20.0),
        base_vehicle_id="some_other_vehicle",
    )
    path = tmp_path / "mismatch.json"
    write_calibration_profile(calibration, path)
    result = runner.invoke(
        app,
        [
            "estimate",
            str(EXAMPLE_MISSION),
            str(EXAMPLE_VEHICLE),
            "--calibration",
            str(path),
        ],
    )
    assert result.exit_code == 11


__all__: list[str] = []


def test_calibration_is_recorded_in_envelope_provenance(tmp_path: Path) -> None:
    """A run made under a calibration is not the base vehicle's run.

    Provenance enumerated a fixed set of inputs, so two runs differing in
    flight time and landing reserve had byte-identical provenance naming the
    base vehicle hash.
    """

    runner = CliRunner()
    repo = Path(__file__).resolve().parents[1]
    args = [
        "estimate",
        str(repo / "examples/missions/pipeline_demo_001.yaml"),
        str(repo / "examples/vehicles/quadplane_v1.yaml"),
        "--format",
        "json",
    ]

    plain = json.loads(runner.invoke(app, args).stdout)
    calibrated = json.loads(
        runner.invoke(
            app,
            [
                *args,
                "--calibration",
                str(repo / "examples/calibration/quadplane_v1_calibration.json"),
                "--calibration-traces",
                str(repo / "examples/flight_logs/pipeline_demo_001_trace.json"),
            ],
        ).stdout
    )

    assert "calibration" not in plain["provenance"]["inputs"]
    calibration = calibrated["provenance"]["inputs"]["calibration"]
    assert len(calibration["sha256"]) == 64
    # The base vehicle hash is unchanged, which is exactly why the calibration
    # needs its own entry.
    assert (
        calibrated["provenance"]["inputs"]["vehicle"]["sha256"]
        == plain["provenance"]["inputs"]["vehicle"]["sha256"]
    )


def test_apply_stamps_the_vehicle_as_log_calibrated() -> None:
    """Fitted energy coefficients are what ENERGY_MODEL_UNCALIBRATED asks for."""
    vehicle = _vehicle()
    assert vehicle.calibration_status is CalibrationStatus.PLACEHOLDER_VALUES

    calibrated = _apply_verified(
        vehicle,
        _calibration(
            _calibrated_param(CalibratedParameterName.CRUISE_POWER_W, 420.0, unit="W")
        ),
    )

    assert calibrated.calibration_status is CalibrationStatus.LOG_CALIBRATED
    assert calibrated.energy.cruise_power_w == 420.0
    assert vehicle.calibration_status is CalibrationStatus.PLACEHOLDER_VALUES


def test_kinematics_only_calibration_does_not_clear_the_energy_warning() -> None:
    """The warning is about power coefficients; fitting speeds does not answer it.

    A profile can fit cruise speed perfectly and still leave every energy figure
    resting on placeholder power draw, so it must not stamp log_calibrated.
    """
    vehicle = _vehicle()
    calibrated = _apply_verified(
        vehicle,
        _calibration(_calibrated_param(CalibratedParameterName.CRUISE_SPEED_MPS, 20.0)),
    )

    assert calibrated.performance.cruise_speed_mps == 20.0
    assert calibrated.calibration_status is CalibrationStatus.PLACEHOLDER_VALUES


def test_v1_profile_loads_but_does_not_claim_energy_provenance(tmp_path: Path) -> None:
    """A pre-v2 profile stays readable and keeps meaning exactly what it meant.

    v1 could not express an energy coefficient, so upgrading one must not let it
    clear a warning it never answered.
    """
    path = tmp_path / "legacy.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": "calibration-profile.v1",
                "calibration_id": "legacy-1",
                "base_vehicle_id": "quadplane_v1",
                "provenance": {
                    "tool_version": "0.30.0",
                    "calibration_dataset_version": "ds-legacy",
                    "source_trace_ids": ["flight-a"],
                },
                "parameters": [
                    {
                        "parameter": "cruise_speed_mps",
                        "fitted_value": 19.0,
                        "unit": "m/s",
                        "sample_count": 5,
                        "confidence_low": 18.0,
                        "confidence_high": 20.0,
                        "spread": 0.5,
                        "calibration_dataset_version": "ds-legacy",
                        "derivation": "legacy fit",
                    }
                ],
            }
        )
    )

    profile, _ = load_calibration_profile(path)
    assert profile.schema_version == CALIBRATION_PROFILE_SCHEMA_VERSION

    calibrated = _apply_verified(_vehicle(), profile)
    assert calibrated.performance.cruise_speed_mps == 19.0
    assert calibrated.calibration_status is CalibrationStatus.PLACEHOLDER_VALUES


def test_kinematics_only_profile_cannot_earn_a_go() -> None:
    """End-to-end guard on the fail-open: no energy fit, no operational GO.

    A hand-authored profile carrying one kinematic parameter used to stamp
    log_calibrated and clear ENERGY_MODEL_UNCALIBRATED outright, turning a NO-GO
    into a GO without a single power coefficient behind it.
    """
    vehicle, _ = load_vehicle(EXAMPLE_VEHICLE)
    calibrated = _apply_verified(
        vehicle,
        _calibration(
            _calibrated_param(CalibratedParameterName.CLIMB_RATE_MPS, 2.5),
            base_vehicle_id=vehicle.vehicle_id,
        ),
    )

    result = try_estimate_mission_distance_time(make_mission(), calibrated)
    codes = {warning.code for warning in result.warnings}
    assert WarningCode.ENERGY_MODEL_UNCALIBRATED in codes


def test_energy_parameters_land_in_the_energy_section() -> None:
    """Power coefficients override vehicle.energy, not vehicle.performance."""
    calibrated = _apply_verified(
        _vehicle(),
        _calibration(
            _calibrated_param(CalibratedParameterName.HOVER_POWER_W, 1100.0, unit="W"),
            _calibrated_param(CalibratedParameterName.CLIMB_POWER_W, 1300.0, unit="W"),
            _calibrated_param(CalibratedParameterName.DESCENT_POWER_W, 300.0, unit="W"),
        ),
    )

    assert calibrated.energy.hover_power_w == 1100.0
    assert calibrated.energy.climb_power_w == 1300.0
    assert calibrated.energy.descent_power_w == 300.0


def test_empty_calibration_does_not_clear_the_uncalibrated_warning() -> None:
    """An empty profile overrides nothing, so it must not claim provenance."""
    vehicle = _vehicle()
    calibrated = _apply_verified(vehicle, _calibration())
    assert calibrated.calibration_status is CalibrationStatus.PLACEHOLDER_VALUES


@pytest.mark.parametrize(
    "status",
    [None, CalibrationStatus.PLACEHOLDER_VALUES],
)
def test_unvalidated_coefficients_raise_energy_model_uncalibrated(status) -> None:
    vehicle = _vehicle().model_copy(update={"calibration_status": status})
    result = try_estimate_mission_distance_time(make_mission(), vehicle)

    assert WarningCode.ENERGY_MODEL_UNCALIBRATED in {w.code for w in result.warnings}
    assert evaluate_operational_readiness(result).is_go is False


def test_manufacturer_attestation_uses_its_own_warning_not_uncalibrated() -> None:
    vehicle = _vehicle().model_copy(
        update={"calibration_status": CalibrationStatus.MANUFACTURER_DERIVED}
    )
    result = try_estimate_mission_distance_time(make_mission(), vehicle)

    assert WarningCode.ENERGY_MODEL_UNCALIBRATED not in {
        w.code for w in result.warnings
    }
    assert WarningCode.ENERGY_MODEL_CALIBRATION_SELF_DECLARED in {
        w.code for w in result.warnings
    }


def test_energy_model_uncalibrated_is_waivable() -> None:
    """Unlike a vehicle-limit exceedance, coefficient provenance is a judgement call."""
    mission = make_mission()
    baseline = evaluate_operational_readiness(
        try_estimate_mission_distance_time(mission, _vehicle())
    )
    assert "warnings" in baseline.failed_checks

    mission.constraints.accepted_warning_codes = sorted(baseline.warning_codes)
    readiness = evaluate_operational_readiness(
        try_estimate_mission_distance_time(mission, _vehicle())
    )

    assert "ENERGY_MODEL_UNCALIBRATED" in readiness.acknowledged_warning_codes
    assert "warnings" not in readiness.failed_checks


# ---------------------------------------------------------------------------
# Calibration evidence: log_calibrated is not a declaration
# ---------------------------------------------------------------------------


def _profile_payload(**overrides) -> dict:
    """The reference vehicle as a plain mapping, with top-level overrides."""
    payload = _vehicle().model_dump(mode="python")
    payload.update(overrides)
    return payload


def _energy_evidence(**overrides) -> dict:
    evidence = {
        "calibration_id": "cal-1",
        "calibration_dataset_version": _DATASET,
        "source_trace_ids": ["t1"],
        "fitted_energy_parameters": ["cruise_power_w"],
    }
    evidence.update(overrides)
    return evidence


def test_a_vehicle_file_cannot_declare_itself_log_calibrated() -> None:
    """One line in a vehicle file used to answer ENERGY_MODEL_UNCALIBRATED.

    The reference vehicle shipped `calibration_status: log_calibrated`
    pre-written as a comment. Uncommenting it produced `Warnings NONE`,
    `Status: GO` and exit 0 on a `cruise_power_w` of 450 W where the shipped fit
    says 642 W — no flight log, no `--calibration`, nothing to point at.
    """
    with pytest.raises(ValidationError) as excinfo:
        VehicleProfile.model_validate(
            _profile_payload(calibration_status=CalibrationStatus.LOG_CALIBRATED)
        )

    message = str(excinfo.value)
    assert "energy_calibration" in message
    # The refusal has to name the way through, or it just moves the guesswork.
    assert "bvlos-sim calibrate" in message
    assert "--calibration" in message


def test_a_shape_correct_serialized_log_claim_stays_uncalibrated() -> None:
    """Copying both serializable halves still cannot reproduce runtime proof."""
    vehicle = VehicleProfile.model_validate(
        _profile_payload(
            calibration_status=CalibrationStatus.LOG_CALIBRATED,
            energy_calibration=_energy_evidence(),
        )
    )

    result = try_estimate_mission_distance_time(make_mission(), vehicle)

    assert vehicle.verified_calibration is None
    warning = next(
        w for w in result.warnings if w.code is WarningCode.ENERGY_MODEL_UNCALIBRATED
    )
    assert "no matching runtime proof" in warning.message


def test_evidence_without_the_matching_status_is_rejected() -> None:
    """The claim and the artifact travel together in both directions."""
    with pytest.raises(ValidationError) as excinfo:
        VehicleProfile.model_validate(
            _profile_payload(
                calibration_status=CalibrationStatus.PLACEHOLDER_VALUES,
                energy_calibration=_energy_evidence(),
            )
        )

    assert "energy_calibration" in str(excinfo.value)


def test_evidence_must_name_a_trace_and_an_energy_coefficient() -> None:
    """An empty list is not a source; a kinematic name is not an energy fit."""
    for broken in (
        _energy_evidence(source_trace_ids=[]),
        _energy_evidence(fitted_energy_parameters=[]),
        _energy_evidence(fitted_energy_parameters=["cruise_speed_mps"]),
        _energy_evidence(
            fitted_energy_parameters=["cruise_power_w", "climb_power_w"]
        ),  # unsorted
    ):
        with pytest.raises(ValidationError):
            VehicleProfile.model_validate(
                _profile_payload(
                    calibration_status=CalibrationStatus.LOG_CALIBRATED,
                    energy_calibration=broken,
                )
            )


def test_apply_writes_the_evidence_beside_the_status() -> None:
    """The trusted path has to satisfy the same invariant as a hand-written file."""
    calibrated = _apply_verified(
        _vehicle(),
        _calibration(
            _calibrated_param(CalibratedParameterName.CRUISE_POWER_W, 642.07, unit="W")
        ),
    )

    assert calibrated.calibration_status is CalibrationStatus.LOG_CALIBRATED
    evidence = calibrated.energy_calibration
    assert evidence is not None
    assert evidence.calibration_id == "cal-1"
    assert evidence.calibration_dataset_version == _DATASET
    assert evidence.source_trace_ids == ["t1"]
    assert evidence.fitted_energy_parameters == [CalibratedParameterName.CRUISE_POWER_W]


def test_serialization_deliberately_drops_runtime_calibration_proof() -> None:
    """A copied vehicle document must not be able to copy operational trust."""
    calibrated = _apply_verified(
        _vehicle(),
        _calibration(
            _calibrated_param(CalibratedParameterName.CRUISE_POWER_W, 642.07, unit="W")
        ),
    )

    for mode in ("python", "json"):
        restored = VehicleProfile.model_validate(calibrated.model_dump(mode=mode))
        assert restored.energy_calibration == calibrated.energy_calibration
        assert restored.calibration_status is CalibrationStatus.LOG_CALIBRATED
        assert restored.verified_calibration is None
        result = try_estimate_mission_distance_time(make_mission(), restored)
        assert WarningCode.ENERGY_MODEL_UNCALIBRATED in {
            warning.code for warning in result.warnings
        }


# ---------------------------------------------------------------------------
# Apply gate: energy coefficients must be attributable
# ---------------------------------------------------------------------------


def _write(tmp_path: Path, profile: CalibrationProfile) -> Path:
    path = tmp_path / "calibration.json"
    write_calibration_profile(profile, path)
    return path


@pytest.mark.parametrize(
    ("label", "profile_kwargs", "param_kwargs"),
    [
        ("no trace named", {"source_trace_ids": []}, {}),
        ("invented dataset id", {"dataset_version": "i-made-this-up"}, {}),
        ("dataset id without a digest", {"dataset_version": "ds-1-cafe"}, {}),
        ("coefficient from another dataset", {}, {"dataset_version": "ds-2-" + "b" * 64}),
        ("one-sample fit", {}, {"sample_count": 1}),
    ],
)
def test_no_profile_field_substitutes_for_the_runtime_proof(
    label: str, profile_kwargs: dict, param_kwargs: dict, tmp_path: Path
) -> None:
    """No profile field can substitute for the trace/refit runtime proof.

    Each of these profiles is shaped to look fitted. Without the traces none of
    them earns log_calibrated, so the coefficients apply while
    ENERGY_MODEL_UNCALIBRATED keeps blocking the operational verdict.
    """
    profile = _calibration(
        _calibrated_param(
            CalibratedParameterName.CRUISE_POWER_W, 1.0, unit="W", **param_kwargs
        ),
        **profile_kwargs,
    )

    vehicle, _document = load_and_apply_calibration(
        _vehicle(), _write(tmp_path, profile)
    )

    assert vehicle.calibration_status is not CalibrationStatus.LOG_CALIBRATED, label
    assert vehicle.energy_calibration is None, label
    assert vehicle.verified_calibration is None, label


def test_a_kinematics_only_profile_also_requires_reproducible_lineage(
    tmp_path: Path,
) -> None:
    """Unverified speed changes can distort time and energy just as power can.

    A kinematics-only profile earns no calibrated credit either: it is applied
    and the vehicle stays short of log_calibrated.
    """
    profile = _calibration(
        _calibrated_param(
            CalibratedParameterName.CRUISE_SPEED_MPS,
            20.0,
            sample_count=1,
            dataset_version="ds-legacy",
        ),
        dataset_version="ds-legacy",
        source_trace_ids=[],
    )

    vehicle, _document = load_and_apply_calibration(
        _vehicle(), _write(tmp_path, profile)
    )

    assert vehicle.calibration_status is not CalibrationStatus.LOG_CALIBRATED
    assert vehicle.verified_calibration is None


def test_the_shipped_reference_profile_passes_the_gate() -> None:
    """The rules are calibrated against real fitter output, not against a guess."""
    vehicle, _ = load_vehicle(
        REPO_ROOT / "examples" / "vehicles" / "quadplane_v1_complete.yaml"
    )
    calibrated, _ = load_and_apply_calibration(
        vehicle, EXAMPLE_CALIBRATION, trace_paths=[EXAMPLE_TRACE]
    )

    assert calibrated.calibration_status is CalibrationStatus.LOG_CALIBRATED
    assert calibrated.verified_calibration is not None
    evidence = calibrated.energy_calibration
    assert evidence is not None
    assert evidence.source_trace_ids == ["pipeline-demo-001-obs"]
    assert evidence.fitted_energy_parameters == [
        CalibratedParameterName.CLIMB_POWER_W,
        CalibratedParameterName.CRUISE_POWER_W,
    ]


# ---------------------------------------------------------------------------
# Coverage: which coefficients a fit has to reach
# ---------------------------------------------------------------------------


def test_an_energy_fit_that_misses_cruise_power_does_not_claim_calibration() -> None:
    """Every mission bills something against cruise_power_w.

    `_validate_energy_model` fails the run outright without it and every phase
    resolver lacking its own coefficient falls back to it, so a profile that
    fits hover alone leaves the number the whole estimate leans on untouched.
    """
    calibrated = _apply_verified(
        _vehicle(),
        _calibration(
            _calibrated_param(CalibratedParameterName.HOVER_POWER_W, 1100.0, unit="W")
        ),
    )

    assert calibrated.energy.hover_power_w == 1100.0
    assert calibrated.calibration_status is CalibrationStatus.PLACEHOLDER_VALUES
    assert calibrated.energy_calibration is None


def test_hand_written_evidence_missing_cruise_power_still_raises_the_warning() -> None:
    """The engine re-derives coverage instead of trusting the vehicle's claim.

    The schema only guarantees the evidence block exists. A vehicle file can
    carry one, so the coefficient the mission bills against is checked where the
    warning is raised, not only where the profile is applied.
    """
    vehicle = VehicleProfile.model_validate(
        _profile_payload(
            calibration_status=CalibrationStatus.LOG_CALIBRATED,
            energy_calibration=_energy_evidence(
                fitted_energy_parameters=["hover_power_w"]
            ),
        )
    )

    result = try_estimate_mission_distance_time(make_mission(), vehicle)

    assert WarningCode.ENERGY_MODEL_UNCALIBRATED in {w.code for w in result.warnings}
    assert evaluate_operational_readiness(result).is_go is False


# ---------------------------------------------------------------------------
# manufacturer_derived is an attestation, not evidence
# ---------------------------------------------------------------------------


def test_manufacturer_derived_is_acknowledged_rather_than_silent() -> None:
    """Otherwise the fix is theatre: one line is still the cheapest way past it.

    Nothing in a run checks a published number against observed flight, so the
    status is the operator saying so. It stays a supported workflow — the code
    is waivable — but it has to be accepted, which leaves the attestation on the
    record instead of in nobody's memory.
    """
    vehicle = _vehicle().model_copy(
        update={"calibration_status": CalibrationStatus.MANUFACTURER_DERIVED}
    )

    result = try_estimate_mission_distance_time(make_mission(), vehicle)
    codes = {w.code for w in result.warnings}

    assert WarningCode.ENERGY_MODEL_CALIBRATION_SELF_DECLARED in codes
    assert WarningCode.ENERGY_MODEL_UNCALIBRATED not in codes
    assert evaluate_operational_readiness(result).is_go is False


def test_the_self_declared_code_is_waivable() -> None:
    """The documented manufacturer_derived workflow has to survive the fix."""
    assert (
        WarningCode.ENERGY_MODEL_CALIBRATION_SELF_DECLARED.value
        not in NON_WAIVABLE_WARNING_CODES
    )

    mission = make_mission()
    vehicle = _vehicle().model_copy(
        update={"calibration_status": CalibrationStatus.MANUFACTURER_DERIVED}
    )
    baseline = evaluate_operational_readiness(
        try_estimate_mission_distance_time(mission, vehicle)
    )
    mission.constraints.accepted_warning_codes = sorted(baseline.warning_codes)

    readiness = evaluate_operational_readiness(
        try_estimate_mission_distance_time(mission, vehicle)
    )

    assert (
        "ENERGY_MODEL_CALIBRATION_SELF_DECLARED" in readiness.acknowledged_warning_codes
    )
    assert "warnings" not in readiness.failed_checks


def test_the_fitter_never_emits_a_profile_its_own_loader_refuses() -> None:
    """A one-record phase used to produce an energy coefficient.

    The apply path refuses an energy fit resting on a single sample, so emitting
    one would hand the operator an artifact `bvlos-sim calibrate` wrote and
    `--calibration` declines to load. It is reported as unfittable instead.
    """
    records = [
        FlightTraceRecord(
            timestamp_s=0.0,
            lat_deg=47.0,
            lon_deg=9.0,
            alt_amsl_m=100.0,
            groundspeed_mps=18.0,
            battery_current_a=30.0,
            battery_voltage_v=22.0,
        )
    ]
    profile = _fit(
        CalibrationInput(
            trace=_trace(*records),
            segments=_segments(
                _segment(
                    records,
                    phase=TracePhase.TRANSIT,
                    estimator_leg_phase="transit",
                    start=0,
                    end=0,
                )
            ),
        )
    )

    assert _param(profile, CalibratedParameterName.CRUISE_POWER_W) is None
    assert any("fewer than the 2" in note for note in profile.notes)
    # And what it does emit still loads.
    assert _apply_verified(_vehicle(), profile) is not None


def _forged_profile() -> CalibrationProfile:
    """A profile copying the fitter's output shape and nothing else.

    Well-formed `ds-<n>-<sha256>` identifier, three trace ids naming nothing,
    a sample count above the floor, matching dataset versions on every record —
    and 1 W of cruise power, which no aircraft draws.
    """
    return _calibration(
        _calibrated_param(
            CalibratedParameterName.CRUISE_POWER_W, 1.0, unit="W", sample_count=40
        ),
        dataset_version=_DATASET,
        source_trace_ids=["flight-a", "flight-b", "flight-c"],
    )


def test_a_shape_perfect_forgery_cannot_be_applied_without_runtime_proof() -> None:
    """Fitter-shaped metadata no longer grants log-calibrated credit."""
    forged = _forged_profile()

    with pytest.raises(CalibrationEvidenceError, match="no source traces were verified"):
        apply_calibration(_vehicle(), forged)


def test_a_verified_profile_is_still_only_as_good_as_the_traces_it_names(
    tmp_path: Path,
) -> None:
    """Pins the residue that survives verification itself.

    Recomputing the digest establishes that the fitted numbers are derivable
    from the supplied traces. It establishes nothing about whether those traces
    describe a flight that happened: this trace is typed out here, claims 1 A at
    1 V, and the profile fitted from it verifies perfectly — 1 W of cruise power
    with a lineage this code calls VERIFIED, because it is. The next link in the
    chain is the trace's own provenance (`raw_log_sha256` back to a raw log),
    which nothing in this path checks.
    """
    records = [
        _record(
            float(index), alt=100.0, speed=18.0, wind_e=0.0, wind_n=0.0,
            current=1.0, voltage=1.0,
        )
        for index in range(6)
    ]
    trace = _trace(*records, trace_id="invented-001")
    trace_path = tmp_path / "invented.json"
    trace_path.write_text(
        render_canonical_json(trace.model_dump(mode="json")), encoding="utf-8"
    )
    profile = _fit(CalibrationInput(trace=trace, segments=segment_trace(trace)))

    cruise_power = _param(profile, CalibratedParameterName.CRUISE_POWER_W)
    assert cruise_power is not None
    assert cruise_power.fitted_value == pytest.approx(1.0)

    lineage = verify_calibration_dataset(
        profile,
        vehicle=_vehicle(),
        path=tmp_path / "cal.json",
        trace_paths=[trace_path],
    )
    assert lineage.state is CalibrationLineageState.VERIFIED


# ---------------------------------------------------------------------------
# Dataset-lineage verification
# ---------------------------------------------------------------------------


def _shipped_trace_paths() -> list[Path]:
    return [EXAMPLE_TRACE]


def test_the_shipped_profile_verifies_against_the_shipped_trace() -> None:
    """The reference calibration can be checked end to end with what ships.

    If this fails, either the example trace or the example profile was
    regenerated without the other, and the repository no longer contains a
    single demonstrable calibration lineage.
    """
    profile, _ = load_calibration_profile(EXAMPLE_CALIBRATION)

    lineage = verify_calibration_dataset(
        profile,
        vehicle=_vehicle(),
        path=EXAMPLE_CALIBRATION,
        trace_paths=_shipped_trace_paths(),
    )

    assert lineage.state is CalibrationLineageState.VERIFIED
    assert (
        lineage.calibration_dataset_version
        == profile.provenance.calibration_dataset_version
    )


def test_supplying_the_traces_rejects_a_shape_perfect_forgery(tmp_path: Path) -> None:
    """The forgery the shape gate cannot see, seen.

    The error has to name both digests: the operator has to be able to tell
    "I passed the wrong traces" from "this profile is not what it says it is",
    and only the two values side by side make that distinguishable.
    """
    forged_path = tmp_path / "forged.json"
    write_calibration_profile(_forged_profile(), forged_path)

    with pytest.raises(InputLoadError) as exc_info:
        verify_calibration_dataset(
            _forged_profile(),
            vehicle=_vehicle(),
            path=forged_path,
            trace_paths=_shipped_trace_paths(),
        )

    message = str(exc_info.value)
    assert _DATASET in message
    assert "ds-1-133fb0b533b5ba7dcb4b35de037a786827b101d6eb3bb9c2796fb3d631257041" in message
    details = exc_info.value.details
    assert details["claimed_calibration_dataset_version"] == _DATASET
    assert details["recomputed_calibration_dataset_version"] != _DATASET
    assert exc_info.value.input_name == CALIBRATION_TRACES_INPUT_NAME


def test_genuine_dataset_digest_cannot_cover_a_substituted_coefficient() -> None:
    """Dataset association is not fitter-output verification.

    Copying the shipped digest and source id used to let an author replace the
    genuine 642 W cruise fit with 1 W while the supplied trace still verified.
    The deterministic parameter digest closes that second-stage forgery.
    """
    profile, _ = load_calibration_profile(EXAMPLE_CALIBRATION)
    parameters = list(profile.parameters)
    index = next(
        i
        for i, record in enumerate(parameters)
        if record.parameter is CalibratedParameterName.CRUISE_POWER_W
    )
    parameters[index] = parameters[index].model_copy(update={"fitted_value": 1.0})
    forged = profile.model_copy(update={"parameters": parameters})

    with pytest.raises(InputLoadError) as exc_info:
        verify_calibration_dataset(
            forged,
            vehicle=_vehicle(),
            path=EXAMPLE_CALIBRATION,
            trace_paths=_shipped_trace_paths(),
        )

    assert "deterministic fitter reproduces" in str(exc_info.value)
    assert (
        exc_info.value.details["claimed_fitted_parameters_sha256"]
        != exc_info.value.details["reproduced_fitted_parameters_sha256"]
    )


def test_verification_reuses_the_fitters_own_canonicalisation(tmp_path: Path) -> None:
    """A profile fitted from traces verifies against those same traces.

    Reimplementing the hash on the verifying side would drift from the fitter
    and start rejecting honest profiles, so this pins that a freshly fitted
    profile round-trips.
    """
    records = [
        _record(
            float(index), alt=100.0, speed=18.0, wind_e=1.0, wind_n=0.0,
            current=30.0, voltage=22.0,
        )
        for index in range(6)
    ]
    trace = _trace(*records)
    trace_path = tmp_path / "trace.json"
    trace_path.write_text(
        render_canonical_json(trace.model_dump(mode="json")), encoding="utf-8"
    )
    profile = _fit(CalibrationInput(trace=trace, segments=segment_trace(trace)))

    lineage = verify_calibration_dataset(
        profile,
        vehicle=_vehicle(),
        path=tmp_path / "cal.json",
        trace_paths=[trace_path],
    )

    assert lineage.state is CalibrationLineageState.VERIFIED


def test_verification_rejects_a_profile_naming_traces_it_was_not_fitted_from(
    tmp_path: Path,
) -> None:
    """A genuine digest with an invented source_trace_ids list is still a lie.

    `source_trace_ids` is not inside the hashed payload, so a profile can carry
    the right digest and name the wrong flights. The list is what a reader
    follows back to the logs, so it is recomputed too.
    """
    profile, _ = load_calibration_profile(EXAMPLE_CALIBRATION)
    relabelled = profile.model_copy(
        update={
            "provenance": profile.provenance.model_copy(
                update={"source_trace_ids": ["some-other-flight"]}
            )
        }
    )

    with pytest.raises(InputLoadError) as exc_info:
        verify_calibration_dataset(
            relabelled,
            vehicle=_vehicle(),
            path=EXAMPLE_CALIBRATION,
            trace_paths=_shipped_trace_paths(),
        )

    assert "some-other-flight" in str(exc_info.value)
    assert "pipeline-demo-001-obs" in str(exc_info.value)


def test_verification_rejects_a_profile_fitted_from_more_traces_than_supplied(
    tmp_path: Path,
) -> None:
    """Half the dataset is a different dataset, and the count is in the digest."""
    records = [
        _record(
            float(index), alt=100.0, speed=18.0, wind_e=0.0, wind_n=0.0,
            current=30.0, voltage=22.0,
        )
        for index in range(6)
    ]
    paths: list[Path] = []
    inputs: list[CalibrationInput] = []
    for index in (1, 2):
        trace = _trace(*records, trace_id=f"flight-{index}")
        path = tmp_path / f"trace-{index}.json"
        path.write_text(
            render_canonical_json(trace.model_dump(mode="json")), encoding="utf-8"
        )
        paths.append(path)
        inputs.append(CalibrationInput(trace=trace, segments=segment_trace(trace)))
    profile = _fit(*inputs)

    with pytest.raises(InputLoadError):
        verify_calibration_dataset(
            profile,
            vehicle=_vehicle(),
            path=tmp_path / "cal.json",
            trace_paths=paths[:1],
        )

    assert (
        verify_calibration_dataset(
            profile,
            vehicle=_vehicle(),
            path=tmp_path / "cal.json",
            trace_paths=list(reversed(paths)),
        ).state
        is CalibrationLineageState.VERIFIED
    ), "the dataset digest is order-independent, so verification must be too"


def test_apply_without_traces_grants_no_calibrated_credit() -> None:
    """Applied, but nothing reproduced it, so the vehicle stays uncalibrated.

    Refusing the load was the alternative and it was the wrong shape twice: a
    schema-valid profile supplied without an optional input is not invalid
    input, and it made the engine's own answer to an unprovable claim
    unreachable from the CLI. The coefficients apply; the credit does not.
    """
    vehicle, _document, lineage = load_verify_and_apply_calibration(
        _vehicle(), EXAMPLE_CALIBRATION
    )

    assert lineage is not None
    assert lineage.state is CalibrationLineageState.UNVERIFIED
    assert lineage.source_traces is None
    assert lineage.fitted_parameters_sha256 is None
    assert vehicle.calibration_status is not CalibrationStatus.LOG_CALIBRATED
    assert vehicle.energy_calibration is None


def test_the_narrow_seam_also_grants_no_credit_without_traces() -> None:
    """The compatibility wrapper must not become the way around the gate."""
    vehicle, _document = load_and_apply_calibration(_vehicle(), EXAMPLE_CALIBRATION)

    assert vehicle.calibration_status is not CalibrationStatus.LOG_CALIBRATED
    assert vehicle.energy_calibration is None


# ---------------------------------------------------------------------------
# Coverage: which coefficients *this mission* bills against
# ---------------------------------------------------------------------------


_ALL_POWER_PARAMETERS = (
    CalibratedParameterName.CRUISE_POWER_W,
    CalibratedParameterName.CLIMB_POWER_W,
    CalibratedParameterName.DESCENT_POWER_W,
    CalibratedParameterName.HOVER_POWER_W,
)


def _power_fit(*names: CalibratedParameterName) -> CalibrationProfile:
    """A profile fitting `names` at the values the reference vehicle declares.

    Keeping the fitted values equal to the declared ones isolates the coverage
    question: the energy figures are identical whichever subset is fitted, so a
    verdict that changes changed because of what the fit covers.
    """
    declared = {
        CalibratedParameterName.CRUISE_POWER_W: 450.0,
        CalibratedParameterName.CLIMB_POWER_W: 1500.0,
        CalibratedParameterName.DESCENT_POWER_W: 900.0,
        CalibratedParameterName.HOVER_POWER_W: 1200.0,
    }
    return _calibration(
        *(_calibrated_param(name, declared[name], unit="W") for name in names)
    )


def _complete_vehicle() -> VehicleProfile:
    """The reference vehicle, which declares all four power coefficients."""
    vehicle, _ = load_vehicle(
        REPO_ROOT / "examples" / "vehicles" / "quadplane_v1_complete.yaml"
    )
    return vehicle


def _partial_warnings(result) -> list[str]:
    return [
        warning.message
        for warning in result.warnings
        if warning.code is WarningCode.ENERGY_MODEL_PARTIALLY_CALIBRATED
    ]


def test_a_fit_covering_every_consumed_coefficient_is_clean() -> None:
    """Full coverage of what the mission bills is silence, with no waiver."""
    calibrated = _apply_verified(_complete_vehicle(), _power_fit(*_ALL_POWER_PARAMETERS))

    result = try_estimate_mission_distance_time(make_mission(), calibrated)
    codes = {warning.code for warning in result.warnings}

    assert WarningCode.ENERGY_MODEL_UNCALIBRATED not in codes
    assert WarningCode.ENERGY_MODEL_PARTIALLY_CALIBRATED not in codes
    readiness = evaluate_operational_readiness(result)
    assert readiness.acknowledged_warning_codes == []


@pytest.mark.parametrize(
    "omitted",
    [
        CalibratedParameterName.CLIMB_POWER_W,
        CalibratedParameterName.DESCENT_POWER_W,
        CalibratedParameterName.HOVER_POWER_W,
    ],
)
def test_an_unfitted_coefficient_the_mission_consumes_is_named(
    omitted: CalibratedParameterName,
) -> None:
    """The blocker: a cruise fit used to vouch for every coefficient.

    Fitting cruise alone stamped the vehicle log_calibrated and silenced
    ENERGY_MODEL_UNCALIBRATED for phases no trace had touched. The reference
    mission climbs, hovers in a loiter dwell and descends on its RTL, so each of
    these is really billed and each has to be reported by name.
    """
    fitted = tuple(name for name in _ALL_POWER_PARAMETERS if name is not omitted)
    calibrated = _apply_verified(_complete_vehicle(), _power_fit(*fitted))

    result = try_estimate_mission_distance_time(make_mission(), calibrated)
    messages = _partial_warnings(result)

    assert len(messages) == 1
    assert omitted.value in messages[0]
    for covered in fitted:
        assert covered.value not in messages[0]
    assert evaluate_operational_readiness(result).is_go is False


def test_a_coefficient_no_leg_bills_against_is_not_demanded() -> None:
    """Coverage is per mission, not per vehicle file.

    Requiring every *declared* coefficient was the rejected alternative: the
    reference vehicle declares a placeholder hover_power_w the shipped profile
    reports as unfittable, and a route that never hovers is not made any less
    trustworthy by that. This route has no loiter dwell, so hover is billed to
    nothing and naming it would be noise.
    """
    mission_payload = make_mission_payload()
    mission_payload["route"] = [
        item for item in mission_payload["route"] if item["id"] != "loiter"
    ]
    mission = MissionPlan.model_validate(mission_payload)
    calibrated = _apply_verified(
        _complete_vehicle(),
        _power_fit(
            CalibratedParameterName.CRUISE_POWER_W,
            CalibratedParameterName.CLIMB_POWER_W,
            CalibratedParameterName.DESCENT_POWER_W,
        ),
    )

    result = try_estimate_mission_distance_time(mission, calibrated)

    assert _partial_warnings(result) == []


def test_the_partial_code_is_waivable_and_leaves_the_waiver_on_the_record() -> None:
    """A partly fitted profile must not be worth less than no profile at all.

    Refusing outright would push operators back to manufacturer_derived, where
    nothing is fitted and one line clears the way. The gap is a judgement an
    operator can make and record instead.
    """
    assert (
        WarningCode.ENERGY_MODEL_PARTIALLY_CALIBRATED.value
        not in NON_WAIVABLE_WARNING_CODES
    )

    calibrated = _apply_verified(
        _complete_vehicle(),
        _power_fit(
            CalibratedParameterName.CRUISE_POWER_W,
            CalibratedParameterName.CLIMB_POWER_W,
            CalibratedParameterName.HOVER_POWER_W,
        ),
    )
    mission = make_mission()
    blocked = evaluate_operational_readiness(
        try_estimate_mission_distance_time(mission, calibrated)
    )
    assert "ENERGY_MODEL_PARTIALLY_CALIBRATED" in blocked.warning_codes
    assert "warnings" in blocked.failed_checks

    mission.constraints.accepted_warning_codes = sorted(blocked.warning_codes)
    accepted = evaluate_operational_readiness(
        try_estimate_mission_distance_time(mission, calibrated)
    )

    assert "ENERGY_MODEL_PARTIALLY_CALIBRATED" in accepted.acknowledged_warning_codes
    assert "warnings" not in accepted.failed_checks


def test_an_uncalibrated_vehicle_is_not_also_told_which_phases_it_missed() -> None:
    """One answer per state: no fit at all is ENERGY_MODEL_UNCALIBRATED, alone.

    Reporting both would say the fit misses a coefficient of a fit that does not
    exist.
    """
    result = try_estimate_mission_distance_time(make_mission(), _complete_vehicle())
    codes = {warning.code for warning in result.warnings}

    assert WarningCode.ENERGY_MODEL_UNCALIBRATED in codes
    assert WarningCode.ENERGY_MODEL_PARTIALLY_CALIBRATED not in codes


def test_a_fit_missing_cruise_power_reports_the_uncalibrated_state_only() -> None:
    """cruise_power_w short-circuits to no credit, so no coverage report follows."""
    calibrated = _apply_verified(
        _complete_vehicle(),
        _power_fit(
            CalibratedParameterName.CLIMB_POWER_W,
            CalibratedParameterName.DESCENT_POWER_W,
        ),
    )

    result = try_estimate_mission_distance_time(make_mission(), calibrated)
    codes = {warning.code for warning in result.warnings}

    assert WarningCode.ENERGY_MODEL_PARTIALLY_CALIBRATED not in codes


def test_a_mixed_leg_horizontal_share_cannot_hide_an_unfitted_cruise_power() -> None:
    """`EnergyLegEstimate.power_source` undercounts, and the rule survives it.

    `_resolve_leg_energy` costs a mixed leg's vertical and horizontal shares
    separately and reports only the vertical source, so cruise can be billed by
    a leg that reports climb. What it hides is always exactly cruise_power_w —
    the horizontal share has no other resolver — and cruise is required for any
    credit at all, so the consumed set is seeded with it rather than read off
    the legs.
    """
    assert CalibratedParameterName.CRUISE_POWER_W in REQUIRED_ENERGY_CALIBRATION_PARAMETERS
    assert energy_calibration_coverage_gap(
        [CalibratedParameterName.CLIMB_POWER_W],
        REQUIRED_ENERGY_CALIBRATION_PARAMETERS,
    ) == [CalibratedParameterName.CRUISE_POWER_W]


def test_the_rth_descent_is_billed_even_when_no_leg_descends() -> None:
    """The reserve gate flies a phase the route never does.

    `_build_rth_reserve_timeline` estimates a return from the end of every leg
    and bills the descent onto home. A route that climbs and stops still spends
    descent power in the gate that decides whether it may fly.
    """
    mission_payload = make_mission_payload()
    mission_payload["route"] = [
        item for item in mission_payload["route"] if item["id"] in {"takeoff", "wp1"}
    ]
    mission = MissionPlan.model_validate(mission_payload)
    calibrated = _apply_verified(
        _complete_vehicle(),
        _power_fit(
            CalibratedParameterName.CRUISE_POWER_W,
            CalibratedParameterName.CLIMB_POWER_W,
        ),
    )

    result = try_estimate_mission_distance_time(mission, calibrated)
    messages = _partial_warnings(result)

    assert [leg.phase for leg in result.energy.legs] == [
        LegPhase.VERTICAL_TAKEOFF,
        LegPhase.TRANSIT,
    ]
    assert len(messages) == 1
    assert CalibratedParameterName.DESCENT_POWER_W.value in messages[0]


@pytest.mark.parametrize(
    ("descent_power_w", "hover_capable", "expected"),
    [
        (900.0, True, CalibratedParameterName.DESCENT_POWER_W),
        (None, True, CalibratedParameterName.HOVER_POWER_W),
        (None, False, CalibratedParameterName.CRUISE_POWER_W),
    ],
)
def test_the_contingency_ladder_matches_the_one_that_bills_the_descent(
    descent_power_w: float | None,
    hover_capable: bool,
    expected: CalibratedParameterName,
) -> None:
    """The derived coefficient and the billed power must name the same number.

    `_contingency_energy_parameters` mirrors `descent_power_fallback_w` because
    the fallback returns a value and the coverage rule needs the field it came
    out of. Pinning them together is what stops the mirror drifting.
    """
    energy = _complete_vehicle().energy.model_copy(
        update={"descent_power_w": descent_power_w}
    )

    assert descent_power_fallback_w(energy, hover_capable=hover_capable) == getattr(
        energy, expected.value
    )


def test_the_coverage_gap_ignores_kinematic_parameters() -> None:
    """The fitter emits both kinds; only the energy ones answer this question."""
    assert (
        energy_calibration_coverage_gap(
            [CalibratedParameterName.CRUISE_POWER_W],
            [
                CalibratedParameterName.CRUISE_POWER_W,
                CalibratedParameterName.CLIMB_RATE_MPS,
            ],
        )
        == []
    )


def test_the_coverage_gap_is_sorted_and_names_every_miss() -> None:
    assert energy_calibration_coverage_gap(
        [CalibratedParameterName.CRUISE_POWER_W],
        _ALL_POWER_PARAMETERS,
    ) == [
        CalibratedParameterName.CLIMB_POWER_W,
        CalibratedParameterName.DESCENT_POWER_W,
        CalibratedParameterName.HOVER_POWER_W,
    ]


def test_the_shipped_reference_profile_leaves_a_gap_the_reference_mission_bills() -> None:
    """The shipped example is honest about its own gap rather than sized to hide it.

    The profile's notes report descent_power_w as unfittable from the example
    trace, and the reference GO mission descends 120 m on its RTL. That is why
    examples/missions/pipeline_demo_001_go.yaml acknowledges the code: the
    alternative was to keep the threshold wide enough for the example to stay
    green, which is how the warning stopped meaning anything.
    """
    vehicle, _ = load_vehicle(
        REPO_ROOT / "examples" / "vehicles" / "quadplane_v1_complete.yaml"
    )
    calibrated, _ = load_and_apply_calibration(
        vehicle, EXAMPLE_CALIBRATION, trace_paths=[EXAMPLE_TRACE]
    )
    evidence = calibrated.energy_calibration
    assert evidence is not None

    assert any(
        "descent_power_w not fit" in note
        for note in load_calibration_profile(EXAMPLE_CALIBRATION)[0].notes
    )
    assert energy_calibration_coverage_gap(
        evidence.fitted_energy_parameters,
        _ALL_POWER_PARAMETERS,
    ) == [
        CalibratedParameterName.DESCENT_POWER_W,
        CalibratedParameterName.HOVER_POWER_W,
    ]
