"""File I/O helpers for calibration profile artifacts.

This module also holds the one check in the codebase that *verifies* a
calibration rather than inspecting its shape. ``apply``'s rules read the
profile's own text; ``verify_calibration_dataset`` re-derives the profile's
dataset identifier from flight traces the caller supplies and refuses the run
when it does not reproduce. The two are not interchangeable and the wording
here keeps them apart.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from bvlos_sim.adapters.atomic_write import atomic_write_text
from bvlos_sim.adapters.calibration.apply import (
    CalibrationEvidenceError,
    CalibrationMismatchError,
    apply_calibration,
    apply_calibration_candidate,
)
from bvlos_sim.adapters.calibration.fitter import (
    CalibrationInput,
    dataset_version,
    fit_calibration_profile,
    fitted_parameters_sha256,
)
from bvlos_sim.adapters.canonical_json import render_canonical_json
from bvlos_sim.adapters.flight_log import load_flight_trace
from bvlos_sim.adapters.io import (
    InputDocument,
    InputLoadError,
    InputLoadStage,
    read_and_parse_document,
    validate_mapping_root,
    validation_error_summary,
)
from bvlos_sim.adapters.phase_segmentation import segment_trace
from bvlos_sim.schemas.calibration import (
    CALIBRATION_PROFILE_SCHEMA_VERSION,
    ENERGY_PARAMETER_NAMES,
    CalibrationLineage,
    CalibrationLineageState,
    CalibrationProfile,
    VerifiedCalibration,
)
from bvlos_sim.schemas.vehicle import VehicleProfile

#: Input name the trace files supplied for verification report under, so an
#: error envelope distinguishes "the profile is bad" from "the traces are bad".
CALIBRATION_TRACES_INPUT_NAME = "calibration_traces"


def write_calibration_profile(profile: CalibrationProfile, path: Path) -> None:
    """Write a calibration profile to a JSON file with canonical formatting."""
    payload = profile.model_dump(mode="json")
    atomic_write_text(path, render_canonical_json(payload))


def _upgraded_payload(payload: dict[str, object]) -> dict[str, object]:
    """Accept a v1 profile by renaming its schema version.

    v1's parameter set is a strict subset of v2's, so the upgrade changes nothing
    else. A v1 profile carries no energy coefficients and therefore still leaves
    the energy model uncalibrated — which is what it always meant.
    """
    if payload.get("schema_version") == "calibration-profile.v1":
        return {**payload, "schema_version": CALIBRATION_PROFILE_SCHEMA_VERSION}
    return payload


def load_calibration_profile(
    path: Path,
) -> tuple[CalibrationProfile, InputDocument]:
    """Load a calibration profile, returning the model and its InputDocument.

    Raises InputLoadError on read, parse, or validation failure.
    """
    parsed, document = read_and_parse_document(path, input_name="calibration")
    payload = _upgraded_payload(
        validate_mapping_root(parsed, input_name="calibration", path=path)
    )
    try:
        return CalibrationProfile.model_validate(payload), document
    except ValidationError as exc:
        raise InputLoadError(
            "Calibration profile file failed schema validation.",
            input_name="calibration",
            path=path,
            stage=InputLoadStage.SCHEMA_VALIDATION,
            details=validation_error_summary(exc),
            document=document,
        ) from exc


def _apply(
    vehicle: VehicleProfile,
    calibration: CalibrationProfile,
    *,
    path: Path,
    document: InputDocument,
    verification: VerifiedCalibration,
) -> VehicleProfile:
    """Apply ``calibration``, mapping its refusals onto ``InputLoadError``."""
    try:
        return apply_calibration(vehicle, calibration, verification=verification)
    except CalibrationEvidenceError as exc:
        raise InputLoadError(
            str(exc),
            input_name="calibration",
            path=path,
            stage=InputLoadStage.SCHEMA_VALIDATION,
            details={
                "calibration_id": exc.calibration_id,
                "reason": exc.reason,
            },
            document=document,
        ) from exc
    except CalibrationMismatchError as exc:
        raise InputLoadError(
            str(exc),
            input_name="calibration",
            path=path,
            stage=InputLoadStage.SCHEMA_VALIDATION,
            details={
                "base_vehicle_id": exc.base_vehicle_id,
                "calibration_vehicle_id": exc.calibration_vehicle_id,
            },
            document=document,
        ) from exc
    except ValidationError as exc:
        raise InputLoadError(
            "Calibrated vehicle profile failed schema validation.",
            input_name="calibration",
            path=path,
            stage=InputLoadStage.SCHEMA_VALIDATION,
            details=validation_error_summary(exc),
            document=document,
        ) from exc


def _recomputed_dataset(
    trace_paths: Sequence[Path],
) -> tuple[list[CalibrationInput], tuple[tuple[str, str, str], ...]]:
    """Re-derive the dataset identifier and trace ids of ``trace_paths``.

    Loads and segments each trace exactly the way ``bvlos-sim calibrate`` does,
    then hands the pairs to the fitter's own ``dataset_version``. Anything else
    would be a second implementation of the canonicalisation, and the moment the
    two disagreed this check would start rejecting honest profiles.

    Propagates ``InputLoadError`` from ``load_flight_trace`` unchanged: a trace
    file that will not parse is its own problem, reported against its own path,
    and dressing it up as a calibration failure would send the operator to the
    wrong file.
    """
    inputs: list[CalibrationInput] = []
    source_traces: list[tuple[str, str, str]] = []
    trace_sources: dict[str, Path] = {}
    for trace_path in trace_paths:
        trace, trace_document = load_flight_trace(trace_path)
        first_path = trace_sources.get(trace.trace_id)
        if first_path is not None:
            raise InputLoadError(
                f"flight trace_id {trace.trace_id!r} was supplied more than once "
                f"({first_path} and {trace_path}); counting one flight repeatedly "
                "would inflate sample_count and silently overweight it in the fit.",
                input_name=CALIBRATION_TRACES_INPUT_NAME,
                path=trace_path,
                stage=InputLoadStage.SCHEMA_VALIDATION,
                details={
                    "duplicate_trace_id": trace.trace_id,
                    "first_path": str(first_path),
                    "duplicate_path": str(trace_path),
                },
                document=trace_document,
            )
        trace_sources[trace.trace_id] = trace_path
        inputs.append(CalibrationInput(trace=trace, segments=segment_trace(trace)))
        source_traces.append(
            (
                trace.trace_id,
                trace_document.sha256.lower(),
                trace.provenance.raw_log_sha256.lower(),
            )
        )
    return inputs, tuple(sorted(source_traces))


def verify_calibration_dataset(
    calibration: CalibrationProfile,
    *,
    vehicle: VehicleProfile,
    path: Path,
    trace_paths: Sequence[Path],
    document: InputDocument | None = None,
) -> VerifiedCalibration:
    """Reproduce ``calibration`` from supplied normalized trace documents.

    Matching the dataset identifier is necessary but insufficient: it proves
    which traces a profile names, not that its coefficients came from the
    fitter. This function therefore runs the deterministic fitter again and
    compares the canonical digest of every parameter record before minting the
    runtime-only ``VerifiedCalibration`` fact.

    Raises ``InputLoadError`` when the traces do not reproduce the profile's
    dataset identifier, or when they do but the profile's ``source_trace_ids``
    names a different set of flights. Both are the operator's to resolve, so
    they surface as invalid input.
    """
    if calibration.base_vehicle_id != vehicle.vehicle_id:
        raise InputLoadError(
            f"calibration base_vehicle_id ({calibration.base_vehicle_id}) does not "
            f"match vehicle_id ({vehicle.vehicle_id})",
            input_name="calibration",
            path=path,
            stage=InputLoadStage.SCHEMA_VALIDATION,
            details={
                "base_vehicle_id": vehicle.vehicle_id,
                "calibration_vehicle_id": calibration.base_vehicle_id,
            },
            document=document,
        )

    claimed = calibration.provenance.calibration_dataset_version
    inputs, source_traces = _recomputed_dataset(trace_paths)
    recomputed = dataset_version(inputs)
    if recomputed != claimed:
        raise InputLoadError(
            f"calibration profile '{calibration.calibration_id}' was not fitted "
            f"from the supplied trace(s): the profile claims dataset "
            f"{claimed!r}, but the {len(trace_paths)} supplied trace(s) hash to "
            f"{recomputed!r}.",
            input_name=CALIBRATION_TRACES_INPUT_NAME,
            path=path,
            stage=InputLoadStage.SCHEMA_VALIDATION,
            details={
                "calibration_id": calibration.calibration_id,
                "claimed_calibration_dataset_version": claimed,
                "recomputed_calibration_dataset_version": recomputed,
                "supplied_trace_count": len(trace_paths),
            },
            document=document,
        )

    trace_ids = sorted({item.trace.trace_id for item in inputs})
    declared_trace_ids = sorted(calibration.provenance.source_trace_ids)
    if declared_trace_ids != trace_ids:
        raise InputLoadError(
            f"calibration profile '{calibration.calibration_id}' names source "
            f"traces {declared_trace_ids} but the supplied traces are "
            f"{trace_ids}, so its provenance does not describe the flights it "
            "was fitted from.",
            input_name=CALIBRATION_TRACES_INPUT_NAME,
            path=path,
            stage=InputLoadStage.SCHEMA_VALIDATION,
            details={
                "calibration_id": calibration.calibration_id,
                "declared_source_trace_ids": ", ".join(declared_trace_ids),
                "supplied_source_trace_ids": ", ".join(trace_ids),
            },
            document=document,
        )

    reproduced = fit_calibration_profile(
        vehicle=vehicle,
        inputs=inputs,
        calibration_id=calibration.calibration_id,
        tool_version=calibration.provenance.tool_version,
        validation_report_ids=calibration.provenance.validation_report_ids,
    )
    claimed_parameters_sha256 = fitted_parameters_sha256(calibration.parameters)
    reproduced_parameters_sha256 = fitted_parameters_sha256(reproduced.parameters)
    if claimed_parameters_sha256 != reproduced_parameters_sha256:
        raise InputLoadError(
            f"calibration profile '{calibration.calibration_id}' does not contain "
            "the parameters the deterministic fitter reproduces from the supplied "
            f"traces: the profile hashes to {claimed_parameters_sha256!r}, but the "
            f"refit hashes to {reproduced_parameters_sha256!r}.",
            input_name=CALIBRATION_TRACES_INPUT_NAME,
            path=path,
            stage=InputLoadStage.SCHEMA_VALIDATION,
            details={
                "calibration_id": calibration.calibration_id,
                "claimed_fitted_parameters_sha256": claimed_parameters_sha256,
                "reproduced_fitted_parameters_sha256": reproduced_parameters_sha256,
            },
            document=document,
        )

    fitted_energy_values = tuple(
        sorted(
            (
                (record.parameter, record.fitted_value)
                for record in reproduced.parameters
                if record.parameter in ENERGY_PARAMETER_NAMES
            ),
            key=lambda item: item[0].value,
        )
    )
    return VerifiedCalibration(
        calibration_id=calibration.calibration_id,
        base_vehicle_id=calibration.base_vehicle_id,
        calibration_dataset_version=claimed,
        fitted_parameters_sha256=reproduced_parameters_sha256,
        source_traces=source_traces,
        fitted_energy_values=fitted_energy_values,
    )


def load_verify_and_apply_calibration(
    vehicle: VehicleProfile,
    path: Path,
    *,
    trace_paths: Sequence[Path] = (),
) -> tuple[VehicleProfile, InputDocument, CalibrationLineage | None]:
    """Load a calibration profile, check its lineage, and apply it to ``vehicle``.

    Every non-empty profile requires all source traces. Verification happens
    before application, and the runtime proof is attached to the returned
    vehicle without becoming part of its serialized schema.
    """
    calibration, document = load_calibration_profile(path)
    if not calibration.parameters:
        return vehicle, document, None
    if not trace_paths:
        # Applied, but nothing reproduced it. Refusing to load would have used
        # exit 11 for input that is schema-valid and merely unproven, and would
        # have made unreachable the engine's own answer to an unprovable claim:
        # the vehicle never reaches log_calibrated, so ENERGY_MODEL_UNCALIBRATED
        # blocks the operational verdict until the traces arrive or the operator
        # acknowledges the code.
        # A profile for a different aircraft, or one that breaks a vehicle
        # invariant, is wrong whether or not traces were supplied: those stay
        # invalid input rather than degrading to an unverified application.
        try:
            candidate = apply_calibration_candidate(vehicle, calibration)
        except CalibrationMismatchError as exc:
            raise InputLoadError(
                str(exc),
                input_name="calibration",
                path=path,
                stage=InputLoadStage.SCHEMA_VALIDATION,
                details={
                    "base_vehicle_id": exc.base_vehicle_id,
                    "calibration_vehicle_id": exc.calibration_vehicle_id,
                },
                document=document,
            ) from exc
        except ValidationError as exc:
            raise InputLoadError(
                "Calibrated vehicle profile failed schema validation.",
                input_name="calibration",
                path=path,
                stage=InputLoadStage.SCHEMA_VALIDATION,
                details=validation_error_summary(exc),
                document=document,
            ) from exc
        return (
            candidate,
            document,
            CalibrationLineage(
                state=CalibrationLineageState.UNVERIFIED,
                calibration_dataset_version=(
                    calibration.provenance.calibration_dataset_version
                ),
            ),
        )
    verification = verify_calibration_dataset(
        calibration,
        vehicle=vehicle,
        path=path,
        trace_paths=trace_paths,
        document=document,
    )
    calibrated = _apply(
        vehicle,
        calibration,
        path=path,
        document=document,
        verification=verification,
    )
    return calibrated, document, verification.public_lineage()


def load_and_apply_calibration(
    vehicle: VehicleProfile,
    path: Path,
    *,
    trace_paths: Sequence[Path] = (),
) -> tuple[VehicleProfile, InputDocument]:
    """Load a calibration profile and apply it to ``vehicle``.

    Operational seam retained for API compatibility and used by callers that
    supply source traces. It maps a vehicle mismatch, unattributable energy
    coefficients, or an override that breaks a vehicle invariant onto an
    ``InputLoadError``. ``validate`` deliberately uses
    ``load_and_apply_calibration_candidate`` instead. Returns the calibrated
    vehicle copy and loaded document so callers can record the calibration in
    provenance.

    This compatibility wrapper discards the public lineage record, not the
    verification requirement. A non-empty profile still needs ``trace_paths``.
    """
    calibrated, document, _lineage = load_verify_and_apply_calibration(
        vehicle, path, trace_paths=trace_paths
    )
    return calibrated, document


def load_and_apply_calibration_candidate(
    vehicle: VehicleProfile, path: Path
) -> tuple[VehicleProfile, InputDocument]:
    """Load an untrusted profile for independent validation, without trust credit."""
    calibration, document = load_calibration_profile(path)
    try:
        return apply_calibration_candidate(vehicle, calibration), document
    except CalibrationMismatchError as exc:
        raise InputLoadError(
            str(exc),
            input_name="calibration",
            path=path,
            stage=InputLoadStage.SCHEMA_VALIDATION,
            details={
                "base_vehicle_id": exc.base_vehicle_id,
                "calibration_vehicle_id": exc.calibration_vehicle_id,
            },
            document=document,
        ) from exc
    except ValidationError as exc:
        raise InputLoadError(
            "Candidate calibrated vehicle profile failed schema validation.",
            input_name="calibration",
            path=path,
            stage=InputLoadStage.SCHEMA_VALIDATION,
            details=validation_error_summary(exc),
            document=document,
        ) from exc


__all__ = [
    "CALIBRATION_TRACES_INPUT_NAME",
    "load_and_apply_calibration",
    "load_and_apply_calibration_candidate",
    "load_calibration_profile",
    "load_verify_and_apply_calibration",
    "verify_calibration_dataset",
    "write_calibration_profile",
]
