"""Apply a calibration profile to a base vehicle.

Opt-in and non-destructive: a calibration overrides only the fields it carries,
on a copy of the base vehicle. With no calibration the base vehicle is used
unchanged — callers simply skip this seam.
"""

from __future__ import annotations

from bvlos_sim.schemas.calibration import (
    ENERGY_PARAMETER_NAMES,
    CalibrationProfile,
    parameter_section,
)
from bvlos_sim.schemas.vehicle import VehicleProfile
from bvlos_sim.schemas.vehicle_enums import CalibrationStatus


class CalibrationMismatchError(ValueError):
    """Raised when a calibration profile does not match the base vehicle."""

    def __init__(self, *, base_vehicle_id: str, calibration_vehicle_id: str) -> None:
        super().__init__(
            f"calibration base_vehicle_id ({calibration_vehicle_id}) does not match "
            f"vehicle_id ({base_vehicle_id})"
        )
        self.base_vehicle_id = base_vehicle_id
        self.calibration_vehicle_id = calibration_vehicle_id


def apply_calibration(
    vehicle: VehicleProfile, calibration: CalibrationProfile
) -> VehicleProfile:
    """Return a copy of ``vehicle`` with calibrated performance fields overridden.

    The calibration must target this vehicle: ``calibration.base_vehicle_id`` has
    to equal ``vehicle.vehicle_id`` (raises ``CalibrationMismatchError`` otherwise,
    mirroring the existing vehicle-id mismatch rejection). The merged profile is
    re-validated through ``VehicleProfile``, so an override that breaks an
    invariant (for example a calibrated cruise speed above ``max_speed_mps``)
    raises a ``ValidationError`` rather than producing an invalid vehicle.

    Applying a profile stamps ``calibration_status`` as ``log_calibrated`` only
    when the profile carries at least one *energy* coefficient. That warning is
    about the power coefficients every energy figure rests on, so a profile that
    fits kinematics alone — however well — does not answer it and must leave the
    status untouched. An empty profile changes nothing either.
    """
    if calibration.base_vehicle_id != vehicle.vehicle_id:
        raise CalibrationMismatchError(
            base_vehicle_id=vehicle.vehicle_id,
            calibration_vehicle_id=calibration.base_vehicle_id,
        )

    if not calibration.parameters:
        return vehicle

    data = vehicle.model_dump(mode="python")
    for record in calibration.parameters:
        data[parameter_section(record.parameter)][record.parameter.value] = (
            record.fitted_value
        )
    if any(record.parameter in ENERGY_PARAMETER_NAMES for record in calibration.parameters):
        data["calibration_status"] = CalibrationStatus.LOG_CALIBRATED
    return VehicleProfile.model_validate(data)


__all__ = [
    "CalibrationMismatchError",
    "apply_calibration",
]
