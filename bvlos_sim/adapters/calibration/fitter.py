"""Deterministic parameter fitting from observed flight data.

Derives a narrow set of vehicle performance parameters from normalized flight
traces and their phase segmentations, emitting a versioned
``CalibrationProfile`` that layers on a base vehicle. The fit is pure and
deterministic: the same base vehicle and the same ordered set of
trace/segmentation pairs always produce the same artifact.

Core estimator formulas are untouched — this module only summarizes observed
data into parameters. Parameters with no supporting samples are reported in
``notes``, never fabricated.

Phase energy coefficients are fitted from observed electrical power
(``battery_current_a`` x ``battery_voltage_v``) over the records of the phase
each coefficient governs. They are the parameters ``ENERGY_MODEL_UNCALIBRATED``
asks for; a trace without battery telemetry yields none of them, and the profile
then leaves the energy model uncalibrated rather than appearing to answer it.
"""

from __future__ import annotations

import json
import math
from collections.abc import Collection
from dataclasses import dataclass
from hashlib import sha256

from bvlos_sim.adapters.phase_segmentation import CLIMB_VERT_RATE_MPS, LOITER_SPEED_MPS
from bvlos_sim.schemas.calibration import (
    CALIBRATION_PROFILE_SCHEMA_VERSION,
    MIN_ENERGY_SAMPLE_COUNT,
    CalibratedParameter,
    CalibratedParameterName,
    CalibrationProfile,
    CalibrationProvenance,
)
from bvlos_sim.schemas.flight_log import FlightTraceRecord, NormalizedFlightTrace
from bvlos_sim.schemas.phase_segment import PhaseSegment, PhaseSegmentResult, TracePhase
from bvlos_sim.schemas.vehicle import VehicleProfile

# Estimator leg-phase keys (the bridge populated by segmentation) the fitter reads.
_TRANSIT_PHASE = "transit"
_LOITER_DWELL_PHASE = "loiter_dwell"

# Trace phases that carry vertical motion. Climb/descent have no estimator
# leg-phase, so the fitter selects them by TracePhase rather than by the bridge.
_CLIMB_PHASES = frozenset({TracePhase.TAKEOFF, TracePhase.CLIMB})
_DESCENT_PHASES = frozenset({TracePhase.DESCENT, TracePhase.LANDING})


@dataclass(frozen=True)
class CalibrationInput:
    """One observed flight: a normalized trace and its phase segmentation."""

    trace: NormalizedFlightTrace
    segments: PhaseSegmentResult


class DuplicateCalibrationTraceError(ValueError):
    """The same trace_id was supplied more than once to one fit."""

    def __init__(self, trace_id: str) -> None:
        super().__init__(
            f"flight trace_id {trace_id!r} was supplied more than once; "
            "counting one flight repeatedly would inflate sample_count and "
            "silently overweight it in the fit"
        )
        self.trace_id = trace_id


def require_unique_trace_ids(trace_ids: Collection[str]) -> None:
    """Reject duplicate trace identities before fitting or hashing a dataset."""
    seen: set[str] = set()
    for trace_id in trace_ids:
        if trace_id in seen:
            raise DuplicateCalibrationTraceError(trace_id)
        seen.add(trace_id)


def require_unique_calibration_traces(inputs: Collection[CalibrationInput]) -> None:
    """Reject duplicate ``CalibrationInput`` trace identities."""
    require_unique_trace_ids([item.trace.trace_id for item in inputs])


@dataclass(frozen=True)
class _SampleStats:
    """Summary statistics over an ordered list of observed samples."""

    count: int
    mean: float
    low: float
    high: float
    spread: float

    @classmethod
    def of(cls, samples: list[float]) -> _SampleStats | None:
        if not samples:
            return None
        mean = sum(samples) / len(samples)
        variance = sum((value - mean) ** 2 for value in samples) / len(samples)
        return cls(
            count=len(samples),
            mean=mean,
            low=min(samples),
            high=max(samples),
            spread=math.sqrt(variance),
        )


def fit_calibration_profile(
    *,
    vehicle: VehicleProfile,
    inputs: list[CalibrationInput],
    calibration_id: str,
    tool_version: str,
    validation_report_ids: list[str] | None = None,
) -> CalibrationProfile:
    """Fit a calibration profile from a base vehicle and observed flights.

    Raises ValueError if any input's segmentation describes a different trace
    than its paired trace, or if a trace identity is repeated.
    """
    require_unique_calibration_traces(inputs)
    for item in inputs:
        if item.segments.trace_id != item.trace.trace_id:
            raise ValueError(
                f"segmentation trace_id ({item.segments.trace_id}) does not match "
                f"trace_id ({item.trace.trace_id})"
            )

    trace_ids = sorted(item.trace.trace_id for item in inputs)
    version = dataset_version(inputs)

    notes: list[str] = []
    parameters: list[CalibratedParameter] = []
    for fit in (
        _fit_cruise_speed,
        _fit_climb_rate,
        _fit_descent_rate,
        _fit_station_keep_authority,
        _fit_hover_power,
        _fit_cruise_power,
        _fit_climb_power,
        _fit_descent_power,
    ):
        parameter = fit(inputs, version, notes)
        if parameter is not None:
            parameters.append(parameter)

    parameters.sort(key=lambda record: record.parameter.value)

    return CalibrationProfile(
        schema_version=CALIBRATION_PROFILE_SCHEMA_VERSION,
        calibration_id=calibration_id,
        base_vehicle_id=vehicle.vehicle_id,
        provenance=CalibrationProvenance(
            tool_version=tool_version,
            calibration_dataset_version=version,
            source_trace_ids=trace_ids,
            validation_report_ids=sorted(validation_report_ids or []),
        ),
        parameters=parameters,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# Per-parameter fitters
# ---------------------------------------------------------------------------


def _fit_cruise_speed(
    inputs: list[CalibrationInput],
    dataset_version: str,
    notes: list[str],
) -> CalibratedParameter | None:
    true_airspeeds: list[float] = []
    winds: list[float] = []
    for item in inputs:
        for record in _phase_records(item, _TRANSIT_PHASE):
            true_airspeed = _true_airspeed(record)
            if true_airspeed is None:
                continue
            true_airspeeds.append(true_airspeed)
            wind = _wind_speed(record)
            if wind is not None:
                winds.append(wind)

    stats = _SampleStats.of(true_airspeeds)
    if stats is None:
        notes.append(
            "cruise_speed_mps not fit: transit records require groundspeed, "
            "ground course, and both east/north wind components to derive true airspeed."
        )
        return None

    conditions: list[str] = []
    if winds:
        conditions.append(f"observed wind speed up to {max(winds):.2f} m/s")
    return CalibratedParameter(
        parameter=CalibratedParameterName.CRUISE_SPEED_MPS,
        fitted_value=stats.mean,
        unit="m/s",
        sample_count=stats.count,
        confidence_low=stats.low,
        confidence_high=stats.high,
        spread=stats.spread,
        calibration_dataset_version=dataset_version,
        applicable_conditions=conditions,
        derivation=(
            "mean wind-corrected true airspeed derived from ground-velocity "
            "and wind vectors over transit-phase trace records"
        ),
    )


def _fit_climb_rate(
    inputs: list[CalibrationInput],
    dataset_version: str,
    notes: list[str],
) -> CalibratedParameter | None:
    rates: list[float] = []
    altitudes: list[float] = []
    for item in inputs:
        item_rates, item_alts = _vertical_rate_samples(
            item, _CLIMB_PHASES, climbing=True
        )
        rates.extend(item_rates)
        altitudes.extend(item_alts)

    stats = _SampleStats.of(rates)
    if stats is None:
        notes.append(
            "climb_rate_mps not fit: no climbing records "
            f"(vertical rate >= {CLIMB_VERT_RATE_MPS} m/s) in takeoff/climb segments."
        )
        return None

    return CalibratedParameter(
        parameter=CalibratedParameterName.CLIMB_RATE_MPS,
        fitted_value=stats.mean,
        unit="m/s",
        sample_count=stats.count,
        confidence_low=stats.low,
        confidence_high=stats.high,
        spread=stats.spread,
        calibration_dataset_version=dataset_version,
        applicable_conditions=[_altitude_band(altitudes)],
        derivation="mean positive vertical rate over takeoff/climb-phase records",
    )


def _fit_descent_rate(
    inputs: list[CalibrationInput],
    dataset_version: str,
    notes: list[str],
) -> CalibratedParameter | None:
    rates: list[float] = []
    altitudes: list[float] = []
    for item in inputs:
        item_rates, item_alts = _vertical_rate_samples(
            item, _DESCENT_PHASES, climbing=False
        )
        rates.extend(item_rates)
        altitudes.extend(item_alts)

    stats = _SampleStats.of(rates)
    if stats is None:
        notes.append(
            "descent_rate_mps not fit: no descending records "
            f"(vertical rate <= -{CLIMB_VERT_RATE_MPS} m/s) in descent/landing segments."
        )
        return None

    return CalibratedParameter(
        parameter=CalibratedParameterName.DESCENT_RATE_MPS,
        fitted_value=stats.mean,
        unit="m/s",
        sample_count=stats.count,
        confidence_low=stats.low,
        confidence_high=stats.high,
        spread=stats.spread,
        calibration_dataset_version=dataset_version,
        applicable_conditions=[_altitude_band(altitudes)],
        derivation="mean descent rate (positive magnitude) over descent/landing-phase records",
    )


def _fit_station_keep_authority(
    inputs: list[CalibrationInput],
    dataset_version: str,
    notes: list[str],
) -> CalibratedParameter | None:
    winds: list[float] = []
    for item in inputs:
        for record in _phase_records(item, _LOITER_DWELL_PHASE):
            if record.groundspeed_mps is not None and record.groundspeed_mps >= (
                LOITER_SPEED_MPS
            ):
                continue
            wind = _wind_speed(record)
            if wind is not None:
                winds.append(wind)

    stats = _SampleStats.of(winds)
    if stats is None:
        notes.append(
            "max_station_keep_wind_mps not fit: no loiter-dwell records holding "
            "position with a wind estimate."
        )
        return None

    # Station-keep authority is the strongest wind the vehicle was observed to
    # hold against, so the fitted value is the demonstrated maximum, not the mean.
    return CalibratedParameter(
        parameter=CalibratedParameterName.MAX_STATION_KEEP_WIND_MPS,
        fitted_value=stats.high,
        unit="m/s",
        sample_count=stats.count,
        confidence_low=stats.low,
        confidence_high=stats.high,
        spread=stats.spread,
        calibration_dataset_version=dataset_version,
        applicable_conditions=[
            f"held position (groundspeed < {LOITER_SPEED_MPS:.1f} m/s) during loiter dwell"
        ],
        derivation="maximum observed wind speed while holding position in loiter dwell",
    )


# ---------------------------------------------------------------------------
# Energy coefficient fitters
# ---------------------------------------------------------------------------


def _fit_phase_power(
    *,
    parameter: CalibratedParameterName,
    records: list[FlightTraceRecord],
    dataset_version: str,
    notes: list[str],
    derivation: str,
    missing_note: str,
) -> CalibratedParameter | None:
    """Summarize observed electrical power over ``records`` into one coefficient."""
    samples = [
        power
        for power in (_electrical_power_w(record) for record in records)
        if power is not None
    ]
    stats = _SampleStats.of(samples)
    if stats is None:
        notes.append(missing_note)
        return None
    if stats.count < MIN_ENERGY_SAMPLE_COUNT:
        # The apply path refuses an energy coefficient resting on fewer samples
        # than this, so emitting one would hand the operator a profile this same
        # tool declines to load. A lone reading has no spread to report and
        # nothing to average, so it is reported as unfittable like any other
        # coefficient the data cannot support.
        notes.append(
            f"{parameter.value} not fit: {stats.count} usable power sample(s) in "
            f"this phase, fewer than the {MIN_ENERGY_SAMPLE_COUNT} an energy fit "
            "needs."
        )
        return None

    altitudes = [record.alt_amsl_m for record in records if record.alt_amsl_m is not None]
    return CalibratedParameter(
        parameter=parameter,
        fitted_value=stats.mean,
        unit="W",
        sample_count=stats.count,
        confidence_low=stats.low,
        confidence_high=stats.high,
        spread=stats.spread,
        calibration_dataset_version=dataset_version,
        applicable_conditions=[_altitude_band(altitudes)] if altitudes else [],
        derivation=derivation,
    )


def _fit_hover_power(
    inputs: list[CalibrationInput],
    dataset_version: str,
    notes: list[str],
) -> CalibratedParameter | None:
    records: list[FlightTraceRecord] = []
    for item in inputs:
        records.extend(_station_keeping_records(item))
    return _fit_phase_power(
        parameter=CalibratedParameterName.HOVER_POWER_W,
        records=records,
        dataset_version=dataset_version,
        notes=notes,
        derivation=(
            "mean electrical power (battery current x voltage) over loiter-dwell "
            "records holding position"
        ),
        missing_note=(
            "hover_power_w not fit: no loiter-dwell records holding position "
            "(groundspeed < "
            f"{LOITER_SPEED_MPS:.1f} m/s) carry both battery current and voltage."
        ),
    )


def _fit_cruise_power(
    inputs: list[CalibrationInput],
    dataset_version: str,
    notes: list[str],
) -> CalibratedParameter | None:
    records: list[FlightTraceRecord] = []
    for item in inputs:
        records.extend(_phase_records(item, _TRANSIT_PHASE))
    return _fit_phase_power(
        parameter=CalibratedParameterName.CRUISE_POWER_W,
        records=records,
        dataset_version=dataset_version,
        notes=notes,
        derivation=(
            "mean electrical power (battery current x voltage) over transit-phase records"
        ),
        missing_note=(
            "cruise_power_w not fit: no transit-phase records carry both battery "
            "current and voltage."
        ),
    )


def _fit_climb_power(
    inputs: list[CalibrationInput],
    dataset_version: str,
    notes: list[str],
) -> CalibratedParameter | None:
    records: list[FlightTraceRecord] = []
    for item in inputs:
        records.extend(_trace_phase_records(item, _CLIMB_PHASES))
    return _fit_phase_power(
        parameter=CalibratedParameterName.CLIMB_POWER_W,
        records=records,
        dataset_version=dataset_version,
        notes=notes,
        derivation=(
            "mean electrical power (battery current x voltage) over "
            "takeoff/climb-phase records"
        ),
        missing_note=(
            "climb_power_w not fit: no takeoff/climb-phase records carry both "
            "battery current and voltage."
        ),
    )


def _fit_descent_power(
    inputs: list[CalibrationInput],
    dataset_version: str,
    notes: list[str],
) -> CalibratedParameter | None:
    records: list[FlightTraceRecord] = []
    for item in inputs:
        records.extend(_trace_phase_records(item, _DESCENT_PHASES))
    return _fit_phase_power(
        parameter=CalibratedParameterName.DESCENT_POWER_W,
        records=records,
        dataset_version=dataset_version,
        notes=notes,
        derivation=(
            "mean electrical power (battery current x voltage) over "
            "descent/landing-phase records"
        ),
        missing_note=(
            "descent_power_w not fit: no descent/landing-phase records carry both "
            "battery current and voltage."
        ),
    )


# ---------------------------------------------------------------------------
# Sample extraction helpers
# ---------------------------------------------------------------------------


def _electrical_power_w(record: FlightTraceRecord) -> float | None:
    """Instantaneous electrical power draw, or None when telemetry is incomplete.

    Non-positive products are discarded rather than averaged in: a zero or
    negative sample means the pack was not sourcing (bench power, regeneration, a
    dropped field), and folding those into a mean would understate the
    coefficient the estimator budgets against.
    """
    if record.battery_current_a is None or record.battery_voltage_v is None:
        return None
    power = record.battery_current_a * record.battery_voltage_v
    if power <= 0.0:
        return None
    return power


def _station_keeping_records(item: CalibrationInput) -> list[FlightTraceRecord]:
    """Loiter-dwell records where the vehicle was actually holding position."""
    return [
        record
        for record in _phase_records(item, _LOITER_DWELL_PHASE)
        if record.groundspeed_mps is not None
        and record.groundspeed_mps < LOITER_SPEED_MPS
    ]


def _trace_phase_records(
    item: CalibrationInput, phases: frozenset[TracePhase]
) -> list[FlightTraceRecord]:
    """Records inside segments labelled with any of ``phases``."""
    selected: list[FlightTraceRecord] = []
    for segment in item.segments.segments:
        if segment.phase in phases:
            selected.extend(_segment_records(item.trace.records, segment))
    return selected


def _phase_records(
    item: CalibrationInput, estimator_leg_phase: str
) -> list[FlightTraceRecord]:
    records = item.trace.records
    selected: list[FlightTraceRecord] = []
    for segment in item.segments.segments:
        if segment.estimator_leg_phase == estimator_leg_phase:
            selected.extend(_segment_records(records, segment))
    return selected


def _segment_records(
    records: list[FlightTraceRecord], segment: PhaseSegment
) -> list[FlightTraceRecord]:
    return records[segment.start_index : segment.end_index + 1]


def _vertical_rate_samples(
    item: CalibrationInput,
    phases: frozenset[TracePhase],
    *,
    climbing: bool,
) -> tuple[list[float], list[float]]:
    """Return (rates, altitudes) for vertical motion inside the given phases.

    Rates are finite differences over adjacent record pairs *within* each
    qualifying segment (never across a segment boundary), with known altitude and
    positive dt, gated by the segmenter's climb/descent threshold. Descent rates
    are returned as positive magnitudes. Altitudes are the endpoint AMSL values of
    the qualifying pairs, used to report the observed altitude band. Restricting to
    climb/descent (and takeoff/landing) segments keeps flat-cruise or loiter
    altitude jitter from being mistaken for a sustained climb or descent.
    """
    rates: list[float] = []
    altitudes: list[float] = []
    for segment in item.segments.segments:
        if segment.phase not in phases:
            continue
        records = _segment_records(item.trace.records, segment)
        for prev, nxt in zip(records, records[1:], strict=False):
            if prev.alt_amsl_m is None or nxt.alt_amsl_m is None:
                continue
            dt = nxt.timestamp_s - prev.timestamp_s
            if dt <= 0.0:
                continue
            rate = (nxt.alt_amsl_m - prev.alt_amsl_m) / dt
            if climbing and rate >= CLIMB_VERT_RATE_MPS:
                rates.append(rate)
                altitudes.extend((prev.alt_amsl_m, nxt.alt_amsl_m))
            elif not climbing and rate <= -CLIMB_VERT_RATE_MPS:
                rates.append(-rate)
                altitudes.extend((prev.alt_amsl_m, nxt.alt_amsl_m))
    return rates, altitudes


def _wind_speed(record: FlightTraceRecord) -> float | None:
    if record.wind_east_mps is None or record.wind_north_mps is None:
        return None
    return math.hypot(record.wind_east_mps, record.wind_north_mps)


def _true_airspeed(record: FlightTraceRecord) -> float | None:
    """Derive TAS magnitude from ground course/speed and the EN wind vector."""
    if (
        record.groundspeed_mps is None
        or record.heading_deg is None
        or record.wind_east_mps is None
        or record.wind_north_mps is None
    ):
        return None
    course_rad = math.radians(record.heading_deg)
    ground_east_mps = record.groundspeed_mps * math.sin(course_rad)
    ground_north_mps = record.groundspeed_mps * math.cos(course_rad)
    air_east_mps = ground_east_mps - record.wind_east_mps
    air_north_mps = ground_north_mps - record.wind_north_mps
    return math.hypot(air_east_mps, air_north_mps)


def _altitude_band(altitudes: list[float]) -> str:
    return f"AMSL band {min(altitudes):.1f} to {max(altitudes):.1f} m"


def dataset_version(inputs: list[CalibrationInput]) -> str:
    """Hash complete trace and segmentation content, independent of input order.

    Public because a consumer holding the traces can re-derive the identifier a
    profile claims and find out whether the profile really was fitted from them
    — see ``adapters.calibration.io.verify_calibration_dataset``. Both sides
    must call *this* function: a second implementation of the canonicalisation
    would drift and start reporting genuine profiles as forgeries.

    Changing the payload shape or the ``format`` tag invalidates every dataset
    identifier ever written, so it is a breaking change to the artifact, not an
    implementation detail.
    """
    canonical_items = sorted(
        json.dumps(
            {
                "trace": item.trace.model_dump(mode="json"),
                "segmentation": item.segments.model_dump(mode="json"),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        for item in inputs
    )
    payload = json.dumps(
        {
            "format": "calibration-dataset.v2",
            "items": canonical_items,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    digest = sha256(payload.encode("utf-8")).hexdigest()
    return f"ds-{len(inputs)}-{digest}"


def fitted_parameters_sha256(parameters: Collection[CalibratedParameter]) -> str:
    """Hash canonical fitted parameter records, independent of list order.

    Dataset provenance alone binds a profile to input traces but not its output:
    an author could copy a genuine dataset id and replace ``cruise_power_w`` with
    1 W. Verification refits the traces and compares this digest for the claimed
    and reproduced records, binding every applied value and its supporting
    statistics to the deterministic fitter output.
    """
    canonical_records = sorted(
        json.dumps(
            parameter.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        for parameter in parameters
    )
    payload = json.dumps(
        {
            "format": "calibration-parameters.v1",
            "records": canonical_records,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    return sha256(payload.encode("utf-8")).hexdigest()


__all__ = [
    "CalibrationInput",
    "DuplicateCalibrationTraceError",
    "dataset_version",
    "fitted_parameters_sha256",
    "fit_calibration_profile",
    "require_unique_calibration_traces",
    "require_unique_trace_ids",
]
