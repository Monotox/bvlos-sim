"""Calibration profile fitting and apply adapters."""

from bvlos_sim.adapters.calibration.apply import (
    CalibrationMismatchError,
    apply_calibration,
    apply_calibration_candidate,
)
from bvlos_sim.adapters.calibration.fitter import (
    CalibrationInput,
    DuplicateCalibrationTraceError,
    fit_calibration_profile,
    require_unique_trace_ids,
)
from bvlos_sim.adapters.calibration.io import (
    load_and_apply_calibration,
    load_and_apply_calibration_candidate,
    load_calibration_profile,
    load_verify_and_apply_calibration,
    verify_calibration_dataset,
    write_calibration_profile,
)

__all__ = [
    "CalibrationInput",
    "CalibrationMismatchError",
    "DuplicateCalibrationTraceError",
    "apply_calibration",
    "apply_calibration_candidate",
    "fit_calibration_profile",
    "load_and_apply_calibration",
    "load_and_apply_calibration_candidate",
    "load_calibration_profile",
    "load_verify_and_apply_calibration",
    "require_unique_trace_ids",
    "verify_calibration_dataset",
    "write_calibration_profile",
]
