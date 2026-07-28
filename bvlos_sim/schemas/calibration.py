"""Calibration profile schema models.

A calibration profile is a versioned, deterministic artifact that *layers on top
of* a base vehicle profile: it references the base ``vehicle_id`` and carries a
narrow set of fitted performance parameters derived from observed flight data. It
never replaces the base vehicle profile — the apply path copies the base vehicle
and overrides only the matching fields.

Kinematics fitted since v1: ``cruise_speed_mps``, ``climb_rate_mps``,
``descent_rate_mps``, and station-keep wind authority
(``max_station_keep_wind_mps``). v2 adds the phase energy coefficients
(``hover_power_w``, ``cruise_power_w``, ``climb_power_w``, ``descent_power_w``),
fitted from observed battery current and voltage.

Only the energy coefficients answer ``ENERGY_MODEL_UNCALIBRATED``, and the gate
requires at least ``cruise_power_w`` because every moving mission uses it or
falls back to it. A profile carrying kinematics alone is still useful, but it
leaves the energy model uncalibrated and must not clear that warning — see
``bvlos_sim.adapters.calibration.apply``.

Clearing that warning is not the same as covering a mission. ``cruise_power_w``
is the floor for any credit at all; whether the fit covers the phases a
particular mission bills against is a second, per-mission question, answered by
``energy_calibration_coverage_gap`` and reported as
``ENERGY_MODEL_PARTIALLY_CALIBRATED``.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

CALIBRATION_PROFILE_SCHEMA_VERSION = "calibration-profile.v2"

#: Versions this schema accepts on load. v1 profiles carry a strict subset of the
#: v2 parameter set, so upgrading one is a version rename and nothing else.
SUPPORTED_CALIBRATION_PROFILE_SCHEMA_VERSIONS = (
    "calibration-profile.v1",
    "calibration-profile.v2",
)

#: Vehicle profile sections a calibrated parameter can land in.
PERFORMANCE_SECTION = "performance"
ENERGY_SECTION = "energy"


class CalibratedParameterName(StrEnum):
    """Vehicle parameters the fitter can calibrate.

    Each value is the exact vehicle field name it overrides. Which section of the
    vehicle profile that field lives in is resolved by ``parameter_section``, so
    the apply path needs no name translation.
    """

    CRUISE_SPEED_MPS = "cruise_speed_mps"
    CLIMB_RATE_MPS = "climb_rate_mps"
    DESCENT_RATE_MPS = "descent_rate_mps"
    MAX_STATION_KEEP_WIND_MPS = "max_station_keep_wind_mps"
    HOVER_POWER_W = "hover_power_w"
    CRUISE_POWER_W = "cruise_power_w"
    CLIMB_POWER_W = "climb_power_w"
    DESCENT_POWER_W = "descent_power_w"


_PARAMETER_SECTIONS: dict[CalibratedParameterName, str] = {
    CalibratedParameterName.CRUISE_SPEED_MPS: PERFORMANCE_SECTION,
    CalibratedParameterName.CLIMB_RATE_MPS: PERFORMANCE_SECTION,
    CalibratedParameterName.DESCENT_RATE_MPS: PERFORMANCE_SECTION,
    CalibratedParameterName.MAX_STATION_KEEP_WIND_MPS: PERFORMANCE_SECTION,
    CalibratedParameterName.HOVER_POWER_W: ENERGY_SECTION,
    CalibratedParameterName.CRUISE_POWER_W: ENERGY_SECTION,
    CalibratedParameterName.CLIMB_POWER_W: ENERGY_SECTION,
    CalibratedParameterName.DESCENT_POWER_W: ENERGY_SECTION,
}

#: Parameters that constitute an energy-model calibration. Fitting any of these
#: is what ``ENERGY_MODEL_UNCALIBRATED`` asks for; the kinematic parameters are
#: not a substitute.
ENERGY_PARAMETER_NAMES = frozenset(
    parameter
    for parameter, section in _PARAMETER_SECTIONS.items()
    if section == ENERGY_SECTION
)

#: Energy coefficients a profile must carry before it may claim the vehicle's
#: energy model was fitted at all. ``cruise_power_w`` is the only one the
#: estimator needs on every mission: ``execution.energy._validate_energy_model``
#: fails the run outright when it is missing, and every phase resolver that has
#: no coefficient of its own falls back to it. Fitting some other phase and
#: leaving cruise on a placeholder answers the warning for no mission that moves.
#:
#: This threshold is deliberately *not* the coverage rule. A wider one —
#: *every declared energy coefficient* — was rejected and stays rejected: the
#: reference vehicle declares a placeholder ``hover_power_w`` the reference
#: profile's own notes report as unfittable, and no mission that never hovers is
#: made any less trustworthy by that. A coefficient nothing bills against is not
#: evidence anyone is missing.
#:
#: The rule that *was* wrong here is what this set used to be asked to carry on
#: its own. Fitting cruise alone stamped the vehicle ``log_calibrated`` and
#: silenced ``ENERGY_MODEL_UNCALIBRATED`` for every other coefficient, including
#: ones the mission bills real energy against and no trace ever touched. Measured
#: on the shipped reference mission and vehicle, with ``hover_power_w`` and
#: ``descent_power_w`` edited down to 1.0 W and the genuine fitted cruise and
#: real traces supplied: ``verdict: go``, ``warnings: []``, 9.93 Wh against the
#: honest profile's 24.92 Wh — a 60% understatement with nothing on the record.
#: The earlier note calling that "a known gap, not an oversight" was reasoning
#: backwards from the shipped example staying green.
#:
#: Coverage is a per-mission question, so it is answered per mission rather than
#: by widening this set: ``energy_calibration_coverage_gap`` compares the fit
#: against the coefficients a specific mission actually consumes, and the
#: shortfall raises the waivable ``ENERGY_MODEL_PARTIALLY_CALIBRATED``. The
#: reference GO does consume ``descent_power_w``, which the shipped profile does
#: not fit, so it now reaches GO only by acknowledging that code — which is the
#: honest outcome, not a reason to move the threshold.
REQUIRED_ENERGY_CALIBRATION_PARAMETERS = frozenset(
    {CalibratedParameterName.CRUISE_POWER_W}
)

#: Fewest observations an energy fit may rest on. A single reading has no spread
#: to report and nothing to average, so it is a sample, not a fit. The floor sits
#: at two because the shipped reference profile fits ``cruise_power_w`` from two
#: transit records; raising it would reject the fitter's own output.
MIN_ENERGY_SAMPLE_COUNT = 2

#: Shape ``adapters.calibration.fitter.dataset_version`` gives the dataset
#: identifier: ``ds-<input count>-<sha256 hex>``.
#:
#: Matching this is a plausibility rule on the *string*, and it is not
#: verification: a well-formed identifier is evidence that the file is shaped
#: like fitter output, not evidence that the traces exist or that the fitted
#: values came from them. Re-deriving the digest is what settles that, and it
#: needs the traces — ``adapters.calibration.io.verify_calibration_dataset``
#: does it when a caller supplies them.
CALIBRATION_DATASET_VERSION_PATTERN = r"^ds-[1-9][0-9]*-[0-9a-f]{64}$"


def parameter_section(parameter: CalibratedParameterName) -> str:
    """Return the vehicle profile section ``parameter`` overrides."""
    return _PARAMETER_SECTIONS[parameter]


def energy_calibration_gap(
    fitted: Collection[CalibratedParameterName],
) -> list[CalibratedParameterName]:
    """Return the required energy coefficients ``fitted`` does not cover.

    Empty means the fit clears ``ENERGY_MODEL_UNCALIBRATED``: the energy model
    was fitted from observed flight. It does not mean the fit covers the mission
    at hand — see ``energy_calibration_coverage_gap`` for that question.
    """
    return sorted(REQUIRED_ENERGY_CALIBRATION_PARAMETERS - set(fitted))


def energy_calibration_coverage_gap(
    fitted: Collection[CalibratedParameterName],
    consumed: Collection[CalibratedParameterName],
) -> list[CalibratedParameterName]:
    """Return the energy coefficients ``consumed`` bills against but ``fitted`` misses.

    ``consumed`` is the set of coefficients one specific mission's energy figures
    actually depend on, derived by the estimator from the phases it resolved —
    not from the vehicle file, which declares coefficients no route need touch.
    Empty means every phase this mission bills energy against rests on a fitted
    number. Non-empty names exactly the coefficients that do not, and raises
    ``ENERGY_MODEL_PARTIALLY_CALIBRATED``.

    That code is waivable on purpose. An unfitted coefficient a mission consumes
    is a real gap in the evidence, but it is a gap an operator can look at, judge
    against the flying they are about to do, and accept on the record — unlike
    the codes in ``NON_WAIVABLE_WARNING_CODES``, where the file doing the waiving
    would be the file that supplied the evidence being waived. Refusing outright
    would also make a partly-fitted profile worth less than no profile at all,
    which is the wrong incentive: it would push operators back to
    ``manufacturer_derived``, where nothing is fitted and one line clears the way.

    Non-energy names in either argument are ignored rather than rejected: the
    fitter emits kinematic parameters alongside the energy ones and they answer a
    different question.
    """
    return sorted(
        (set(consumed) & ENERGY_PARAMETER_NAMES) - (set(fitted) & ENERGY_PARAMETER_NAMES)
    )


class CalibratedParameter(BaseModel):
    """One fitted parameter record.

    ``fitted_value`` is the value applied to the base vehicle. ``confidence_low``
    and ``confidence_high`` bound the fitted value (the observed spread of the
    samples it was derived from); ``spread`` is the population standard deviation
    of those samples. ``sample_count`` is the number of observations behind the
    fit, and ``applicable_conditions`` records the envelope the value was observed
    under so a consumer can judge whether it transfers.
    """

    # The canonical digest deliberately refuses NaN/Infinity. Reject them at
    # the schema boundary so a hostile profile becomes a named input error
    # instead of leaking ``ValueError: Out of range float values`` from hashing.
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    parameter: CalibratedParameterName = Field(
        description="Calibrated parameter, named for the vehicle field it overrides."
    )
    fitted_value: float = Field(
        description="Value fitted from observed data, in the parameter's unit."
    )
    unit: str = Field(min_length=1, description="Physical unit of the fitted value.")
    sample_count: int = Field(
        ge=1, description="Number of observed samples behind the fit."
    )
    confidence_low: float = Field(
        description="Lower bound of the observed sample range."
    )
    confidence_high: float = Field(
        description="Upper bound of the observed sample range."
    )
    spread: float = Field(
        ge=0.0,
        description="Population standard deviation of the observed samples.",
    )
    calibration_dataset_version: str = Field(
        min_length=1,
        description=(
            "Content-addressed identifier of the complete traces and segmentations "
            "this fit was derived from."
        ),
    )
    applicable_conditions: list[str] = Field(
        default_factory=list,
        description="Observed conditions the fitted value applies to.",
    )
    derivation: str = Field(
        min_length=1,
        description="How the value was derived from the observed data.",
    )

    @model_validator(mode="after")
    def _confidence_ordered(self) -> CalibratedParameter:
        if self.confidence_high < self.confidence_low:
            raise ValueError(
                f"confidence_high ({self.confidence_high}) must be >= "
                f"confidence_low ({self.confidence_low})"
            )
        return self


class CalibrationProvenance(BaseModel):
    """Traceability linking fitted values back to their sources."""

    model_config = ConfigDict(extra="forbid")

    tool_version: str = Field(
        min_length=1, description="bvlos-sim version that produced the profile."
    )
    calibration_dataset_version: str = Field(
        min_length=1,
        description=(
            "Content-addressed identifier covering trace records/provenance and "
            "segmentation records/settings."
        ),
    )
    source_trace_ids: list[str] = Field(
        default_factory=list,
        description="trace_ids of the NormalizedFlightTraces the fit consumed, sorted.",
    )
    validation_report_ids: list[str] = Field(
        default_factory=list,
        description="validation_ids of any linked predicted-vs-observed reports, sorted.",
    )


class EnergyCalibrationEvidence(BaseModel):
    """The artifact a vehicle points at when it claims ``log_calibrated``.

    ``calibration_status`` names a claim; this records the artifact identity the
    claim refers to. Both are serializable and therefore author-controlled. The
    estimator grants operational credit only when a separate runtime-only
    ``VerifiedCalibration`` reproduces these fields and the current coefficient
    values from supplied trace documents.
    """

    model_config = ConfigDict(extra="forbid")

    calibration_id: str = Field(
        min_length=1,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
        description="calibration_id of the profile that produced the fitted values.",
    )
    calibration_dataset_version: str = Field(
        min_length=1,
        description=(
            "calibration_dataset_version the fitted energy coefficients were "
            "derived under, copied from the profile's provenance."
        ),
    )
    source_trace_ids: list[str] = Field(
        min_length=1,
        description="trace_ids of the NormalizedFlightTraces the fit consumed, sorted.",
    )
    fitted_energy_parameters: list[CalibratedParameterName] = Field(
        min_length=1,
        description=(
            "Energy coefficients the profile actually fitted, sorted. Coefficients "
            "absent here are still whatever the base vehicle declared."
        ),
    )

    @model_validator(mode="after")
    def _fitted_energy_parameters_are_energy_and_sorted(self) -> EnergyCalibrationEvidence:
        not_energy = sorted(
            parameter.value
            for parameter in self.fitted_energy_parameters
            if parameter not in ENERGY_PARAMETER_NAMES
        )
        if not_energy:
            raise ValueError(
                "fitted_energy_parameters may only name energy coefficients; "
                f"{', '.join(not_energy)} " + ("are" if len(not_energy) > 1 else "is")
                + " not one"
            )
        values = [parameter.value for parameter in self.fitted_energy_parameters]
        if len(set(values)) != len(values):
            raise ValueError("fitted_energy_parameters must not repeat a coefficient")
        if values != sorted(values):
            raise ValueError("fitted_energy_parameters must be sorted by name")
        return self


class CalibrationLineageState(StrEnum):
    """Whether this run reproduced the profile it applied.

    ``VERIFIED`` means the traces were supplied, their dataset and source ids
    were recomputed, and the deterministic fitter reproduced the profile's
    canonical parameters. ``UNVERIFIED`` means a profile was applied without
    its traces, so its coefficients are in use but its origin is unproven.

    Refusing to load an unverified profile was the alternative, and it is the
    wrong shape twice over: a schema-valid profile supplied without an optional
    input is not invalid input, and this module already answers an unprovable
    claim with a warning that blocks GO rather than with a refusal — that is
    what ``manufacturer_derived`` does. Unverified coefficients therefore apply
    and leave the vehicle short of ``log_calibrated``, so
    ENERGY_MODEL_UNCALIBRATED blocks the operational verdict until either the
    traces arrive or the operator acknowledges the code on the record.
    """

    VERIFIED = "verified"
    UNVERIFIED = "unverified"


class CalibrationSourceTrace(BaseModel):
    """One normalized trace document whose bytes participated in verification.

    ``document_sha256`` identifies the exact JSON/YAML document supplied to the
    verifier. ``raw_log_sha256`` is copied from the normalized trace and remains
    an assertion until the raw log bytes are supplied and checked separately.
    """

    model_config = ConfigDict(extra="forbid")

    trace_id: str = Field(
        min_length=1,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
    )
    document_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    raw_log_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class CalibrationLineage(BaseModel):
    """What a result artifact can honestly say about a calibration's origin.

    A reader of a result envelope could previously not tell a profile fitted
    from real flights from one typed by hand, because both produce the same
    ``log_calibrated`` vehicle and the same silence. This records which of the
    two checks actually ran, so "not checked" is stated rather than implied.
    """

    model_config = ConfigDict(extra="forbid")

    state: CalibrationLineageState = Field(
        description=(
            "verified: supplied traces reproduced the dataset, trace ids, and "
            "deterministic fitted parameter records. unverified: the profile "
            "was applied without its traces and nothing reproduced it."
        )
    )
    calibration_dataset_version: str = Field(
        min_length=1,
        description=(
            "Dataset identifier the profile carries. When state is verified "
            "this is also the identifier recomputed from the supplied traces; "
            "when it is unverified this is the profile's unchecked claim."
        ),
    )
    fitted_parameters_sha256: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description=(
            "Digest of the canonical parameter records reproduced by the fitter. "
            "Present only when state is verified: there is nothing to record "
            "when no reproduction ran."
        ),
    )
    source_traces: list[CalibrationSourceTrace] | None = Field(
        default=None,
        min_length=1,
        description=(
            "Exact normalized trace documents supplied to verification, sorted "
            "by trace id and document digest. Present only when state is "
            "verified."
        ),
    )

    @model_validator(mode="after")
    def validate_state_evidence(self) -> "CalibrationLineage":
        """Keep the evidence fields and the state from contradicting each other.

        A lineage claiming ``verified`` with nothing reproduced, or
        ``unverified`` while carrying reproduction digests, would be a worse
        artifact than the silence this record replaced.
        """
        verified = self.state is CalibrationLineageState.VERIFIED
        has_evidence = (
            self.fitted_parameters_sha256 is not None and self.source_traces is not None
        )
        if verified and not has_evidence:
            raise ValueError(
                "a verified lineage requires fitted_parameters_sha256 and "
                "source_traces"
            )
        if not verified and (
            self.fitted_parameters_sha256 is not None or self.source_traces is not None
        ):
            raise ValueError(
                "an unverified lineage must not carry reproduction evidence"
            )
        return self

@dataclass(frozen=True)
class VerifiedCalibration:
    """Runtime-only proof that the current fitter reproduced a profile.

    This object is deliberately not a Pydantic model and is not part of any
    vehicle file. The calibration I/O verifier creates it only after supplied
    trace documents reproduce the dataset id, declared trace ids, and canonical
    fitted parameter records. Estimator code treats serialized provenance as a
    claim and this object as the fact that the check ran.
    """

    calibration_id: str
    base_vehicle_id: str
    calibration_dataset_version: str
    fitted_parameters_sha256: str
    source_traces: tuple[tuple[str, str, str], ...]
    fitted_energy_values: tuple[tuple[CalibratedParameterName, float], ...]

    @property
    def state(self) -> CalibrationLineageState:
        return CalibrationLineageState.VERIFIED

    @property
    def source_trace_ids(self) -> tuple[str, ...]:
        return tuple(trace_id for trace_id, _document_sha, _raw_sha in self.source_traces)

    def public_lineage(self) -> CalibrationLineage:
        """Return the serializable audit record for this runtime proof."""
        return CalibrationLineage(
            state=CalibrationLineageState.VERIFIED,
            calibration_dataset_version=self.calibration_dataset_version,
            fitted_parameters_sha256=self.fitted_parameters_sha256,
            source_traces=[
                CalibrationSourceTrace(
                    trace_id=trace_id,
                    document_sha256=document_sha256,
                    raw_log_sha256=raw_log_sha256,
                )
                for trace_id, document_sha256, raw_log_sha256 in self.source_traces
            ],
        )


class CalibrationProfile(BaseModel):
    """Versioned, deterministic calibration artifact layered on a base vehicle.

    The same base vehicle and the same collection of traces/segmentations always
    produce the same profile. The artifact references ``base_vehicle_id`` and
    overrides only the listed parameters when applied; every other vehicle field is
    inherited unchanged.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["calibration-profile.v2"] = Field(
        description="Calibration profile schema version."
    )
    calibration_id: str = Field(
        min_length=1,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
        description="Stable calibration profile identifier.",
    )
    base_vehicle_id: str = Field(
        min_length=1,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
        description="vehicle_id of the base profile this calibration layers on.",
    )
    provenance: CalibrationProvenance = Field(
        description="Traceability for the fitted values."
    )
    parameters: list[CalibratedParameter] = Field(
        default_factory=list,
        description="Fitted parameter records, sorted by parameter name.",
    )
    notes: list[str] = Field(
        default_factory=list,
        description="Parameters that could not be fit and other data-availability caveats.",
    )


__all__ = [
    "CALIBRATION_DATASET_VERSION_PATTERN",
    "CALIBRATION_PROFILE_SCHEMA_VERSION",
    "ENERGY_PARAMETER_NAMES",
    "ENERGY_SECTION",
    "MIN_ENERGY_SAMPLE_COUNT",
    "PERFORMANCE_SECTION",
    "REQUIRED_ENERGY_CALIBRATION_PARAMETERS",
    "SUPPORTED_CALIBRATION_PROFILE_SCHEMA_VERSIONS",
    "CalibratedParameter",
    "CalibratedParameterName",
    "CalibrationLineage",
    "CalibrationLineageState",
    "CalibrationProfile",
    "CalibrationProvenance",
    "CalibrationSourceTrace",
    "EnergyCalibrationEvidence",
    "VerifiedCalibration",
    "energy_calibration_coverage_gap",
    "energy_calibration_gap",
    "parameter_section",
]
