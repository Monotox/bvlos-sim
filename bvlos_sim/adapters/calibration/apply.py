"""Apply a calibration profile to a base vehicle.

Opt-in and non-destructive: a calibration overrides only the fields it carries,
on a copy of the base vehicle. With no calibration the base vehicle is used
unchanged — callers simply skip this seam.

This module writes the serialized ``VehicleProfile.energy_calibration`` audit
record, but the estimator does not trust that record alone. Normal application
also requires the runtime-only ``VerifiedCalibration`` minted after trace
reloading and deterministic refitting in ``adapters.calibration.io``. The
separate candidate path exists for held-out validation and deliberately grants
no operational trust.
"""

from __future__ import annotations

import re

from bvlos_sim.adapters.calibration.fitter import fitted_parameters_sha256
from bvlos_sim.schemas.calibration import (
    CALIBRATION_DATASET_VERSION_PATTERN,
    ENERGY_PARAMETER_NAMES,
    MIN_ENERGY_SAMPLE_COUNT,
    CalibratedParameter,
    CalibrationProfile,
    EnergyCalibrationEvidence,
    VerifiedCalibration,
    energy_calibration_gap,
    parameter_section,
)
from bvlos_sim.schemas.vehicle import VehicleProfile
from bvlos_sim.schemas.vehicle_enums import CalibrationStatus

_DATASET_VERSION_RE = re.compile(CALIBRATION_DATASET_VERSION_PATTERN)


class CalibrationMismatchError(ValueError):
    """Raised when a calibration profile does not match the base vehicle."""

    def __init__(self, *, base_vehicle_id: str, calibration_vehicle_id: str) -> None:
        super().__init__(
            f"calibration base_vehicle_id ({calibration_vehicle_id}) does not match "
            f"vehicle_id ({base_vehicle_id})"
        )
        self.base_vehicle_id = base_vehicle_id
        self.calibration_vehicle_id = calibration_vehicle_id


class CalibrationEvidenceError(ValueError):
    """Raised when a profile's fitted parameters are not attributable.

    The alternative — applying the values and quietly leaving the vehicle
    uncalibrated — would put unattributed power numbers into the energy model
    while the checklist reports the vehicle as uncalibrated for some *other*
    reason. A power value nobody can trace is worse than a refusal, so this is a
    hard load failure.
    """

    def __init__(self, reason: str, *, calibration_id: str) -> None:
        super().__init__(
            f"calibration profile '{calibration_id}' carries fitted parameters "
            f"that are not reproducibly attributable: {reason}"
        )
        self.reason = reason
        self.calibration_id = calibration_id


def energy_parameters(profile: CalibrationProfile) -> list[CalibratedParameter]:
    """Return ``profile``'s fitted energy coefficient records, in profile order."""
    return [
        record
        for record in profile.parameters
        if record.parameter in ENERGY_PARAMETER_NAMES
    ]


def _require_attributable_energy_fit(profile: CalibrationProfile) -> None:
    """Reject energy coefficients the profile cannot attribute to a dataset.

    Every rule here reads only the profile's own fields. They exclude documents
    that are not shaped like fitter output — a hand-written profile naming no
    traces, an invented dataset identifier, a coefficient stamped with a
    different dataset than the provenance it ships under, a "fit" over one
    reading. A forgery that copies the shape passes all of them, and the only
    thing that catches it is recomputing the dataset digest from the traces
    (``io.verify_calibration_dataset``), which needs inputs this function does
    not have.
    """
    records = energy_parameters(profile)
    if not records:
        return

    provenance = profile.provenance
    if not provenance.source_trace_ids:
        raise CalibrationEvidenceError(
            "provenance.source_trace_ids is empty, so no flight trace is named",
            calibration_id=profile.calibration_id,
        )
    if not _DATASET_VERSION_RE.match(provenance.calibration_dataset_version):
        raise CalibrationEvidenceError(
            "provenance.calibration_dataset_version "
            f"({provenance.calibration_dataset_version!r}) is not a dataset "
            "identifier the fitter emits (ds-<input count>-<sha256>)",
            calibration_id=profile.calibration_id,
        )
    for record in records:
        if record.calibration_dataset_version != provenance.calibration_dataset_version:
            raise CalibrationEvidenceError(
                f"{record.parameter.value} was fitted under dataset "
                f"{record.calibration_dataset_version!r}, which is not the "
                f"profile's {provenance.calibration_dataset_version!r}",
                calibration_id=profile.calibration_id,
            )
        if record.sample_count < MIN_ENERGY_SAMPLE_COUNT:
            raise CalibrationEvidenceError(
                f"{record.parameter.value} rests on {record.sample_count} sample(s); "
                f"an energy fit needs at least {MIN_ENERGY_SAMPLE_COUNT}",
                calibration_id=profile.calibration_id,
            )


def _require_verified_fit(
    profile: CalibrationProfile,
    verification: VerifiedCalibration | None,
) -> VerifiedCalibration:
    """Require the runtime proof minted by deterministic trace refitting."""
    if verification is None:
        raise CalibrationEvidenceError(
            "no source traces were verified; pass every source trace so the "
            "dataset digest and fitted parameters can be reproduced",
            calibration_id=profile.calibration_id,
        )
    mismatches: list[str] = []
    if verification.calibration_id != profile.calibration_id:
        mismatches.append("calibration_id")
    if verification.base_vehicle_id != profile.base_vehicle_id:
        mismatches.append("base_vehicle_id")
    if (
        verification.calibration_dataset_version
        != profile.provenance.calibration_dataset_version
    ):
        mismatches.append("calibration_dataset_version")
    if sorted(set(verification.source_trace_ids)) != sorted(
        profile.provenance.source_trace_ids
    ):
        mismatches.append("source_trace_ids")
    if verification.fitted_parameters_sha256 != fitted_parameters_sha256(
        profile.parameters
    ):
        mismatches.append("fitted parameters")
    profile_energy_values = tuple(
        sorted(
            (
                (record.parameter, record.fitted_value)
                for record in energy_parameters(profile)
            ),
            key=lambda item: item[0].value,
        )
    )
    if verification.fitted_energy_values != profile_energy_values:
        mismatches.append("fitted energy values")
    if mismatches:
        raise CalibrationEvidenceError(
            "the runtime verification does not describe this profile: "
            + ", ".join(mismatches),
            calibration_id=profile.calibration_id,
        )
    return verification


def _parameter_payload(
    vehicle: VehicleProfile, calibration: CalibrationProfile
) -> dict[str, object]:
    data = vehicle.model_dump(mode="python")
    for record in calibration.parameters:
        section = data[parameter_section(record.parameter)]
        assert isinstance(section, dict)
        section[record.parameter.value] = record.fitted_value
    return data


def apply_calibration(
    vehicle: VehicleProfile,
    calibration: CalibrationProfile,
    *,
    verification: VerifiedCalibration | None = None,
) -> VehicleProfile:
    """Return a copy of ``vehicle`` with calibrated performance fields overridden.

    The calibration must target this vehicle: ``calibration.base_vehicle_id`` has
    to equal ``vehicle.vehicle_id`` (raises ``CalibrationMismatchError`` otherwise,
    mirroring the existing vehicle-id mismatch rejection). The merged profile is
    re-validated through ``VehicleProfile``, so an override that breaks an
    invariant (for example a calibrated cruise speed above ``max_speed_mps``)
    raises a ``ValidationError`` rather than producing an invalid vehicle.

    Applying a profile stamps ``calibration_status`` as ``log_calibrated`` only
    when the profile carries *energy* coefficients covering
    ``REQUIRED_ENERGY_CALIBRATION_PARAMETERS``. That warning is about the power
    coefficients every energy figure rests on, so a profile that fits kinematics
    alone — however well — does not answer it and must leave the status
    untouched. An empty profile changes nothing either.

    The status never travels alone: it is written together with
    ``energy_calibration``, naming the profile, its dataset and its traces, so
    the stamped vehicle satisfies the same invariant a hand-written vehicle file
    has to satisfy. A profile whose energy coefficients fail
    ``_require_attributable_energy_fit`` raises ``CalibrationEvidenceError``
    instead of applying — the alternative is unattributed power values silently
    entering the energy model.
    """
    if calibration.base_vehicle_id != vehicle.vehicle_id:
        raise CalibrationMismatchError(
            base_vehicle_id=vehicle.vehicle_id,
            calibration_vehicle_id=calibration.base_vehicle_id,
        )

    if not calibration.parameters:
        return vehicle

    verified = _require_verified_fit(calibration, verification)
    _require_attributable_energy_fit(calibration)

    data = _parameter_payload(vehicle, calibration)

    fitted = {record.parameter for record in energy_parameters(calibration)}
    if fitted and not energy_calibration_gap(fitted):
        data["calibration_status"] = CalibrationStatus.LOG_CALIBRATED
        data["energy_calibration"] = EnergyCalibrationEvidence(
            calibration_id=calibration.calibration_id,
            calibration_dataset_version=(
                calibration.provenance.calibration_dataset_version
            ),
            source_trace_ids=sorted(calibration.provenance.source_trace_ids),
            fitted_energy_parameters=sorted(fitted, key=lambda name: name.value),
        )
    elif fitted and data.get("calibration_status") is CalibrationStatus.LOG_CALIBRATED:
        # A profile that overwrites energy coefficients without covering the
        # required set leaves the vehicle's previous claim describing values it
        # no longer carries. Drop the claim rather than let it go stale.
        data["calibration_status"] = CalibrationStatus.PLACEHOLDER_VALUES
        data["energy_calibration"] = None
    calibrated = VehicleProfile.model_validate(data)
    if fitted or vehicle.verified_calibration is None:
        calibrated._set_verified_calibration(verified)
    else:
        # A kinematics-only overlay does not alter the fitted power values or
        # their serialized evidence. Replacing the existing energy proof with
        # the unrelated kinematic profile's token would make a genuinely
        # calibrated vehicle fail its next readiness check.
        calibrated._copy_verified_calibration_from(vehicle)
    return calibrated


def apply_calibration_candidate(
    vehicle: VehicleProfile, calibration: CalibrationProfile
) -> VehicleProfile:
    """Apply an unverified candidate for independent validation only.

    ``validate`` must be able to compare a newly fitted candidate against a
    separate observed flight before that candidate has earned operational trust.
    This path applies the numbers but deliberately removes any log-calibrated
    claim and runtime proof whenever energy coefficients change. It must never be
    used by estimate or scenario.
    """
    if calibration.base_vehicle_id != vehicle.vehicle_id:
        raise CalibrationMismatchError(
            base_vehicle_id=vehicle.vehicle_id,
            calibration_vehicle_id=calibration.base_vehicle_id,
        )
    if not calibration.parameters:
        return vehicle

    data = _parameter_payload(vehicle, calibration)
    if energy_parameters(calibration):
        data["calibration_status"] = CalibrationStatus.PLACEHOLDER_VALUES
        data["energy_calibration"] = None
    candidate = VehicleProfile.model_validate(data)
    if not energy_parameters(calibration):
        candidate._copy_verified_calibration_from(vehicle)
    return candidate


__all__ = [
    "CalibrationEvidenceError",
    "CalibrationMismatchError",
    "apply_calibration",
    "apply_calibration_candidate",
    "energy_parameters",
]
