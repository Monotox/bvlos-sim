"""Vehicle energy and failsafe schema models."""

from pydantic import BaseModel, ConfigDict, Field, model_validator

from bvlos_sim.schemas.numeric import FiniteFloat


class EnergyModel(BaseModel):
    """Deterministic phase-power energy model used by estimator feasibility."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    battery_capacity_wh: FiniteFloat = Field(
        gt=0,
        description="Battery capacity in watt-hours before landing reserve is held back.",
    )
    battery_specific_energy_wh_per_kg: FiniteFloat | None = Field(
        default=None,
        gt=0,
        description=(
            "Pack-level battery specific energy used to convert capacity changes "
            "to operating-mass changes during battery sizing."
        ),
    )
    battery_excluded_operating_mass_kg: FiniteFloat | None = Field(
        default=None,
        gt=0,
        description=(
            "All-up mission mass excluding the swappable battery pack. Combined "
            "with pack specific energy during battery sizing."
        ),
    )
    reserve_percent_default: FiniteFloat = Field(
        ge=0,
        le=100,
        description=(
            "Default minimum landing reserve used when a mission does not override it."
        ),
    )
    cruise_power_w: FiniteFloat = Field(
        gt=0,
        description="Nominal power draw during cruise.",
    )
    hover_power_w: FiniteFloat | None = Field(
        default=None,
        gt=0,
        description="Nominal power draw while hovering. Required for multirotor and VTOL.",
    )
    climb_power_w: FiniteFloat | None = Field(
        default=None,
        gt=0,
        description="Nominal power draw during climb. Falls back to cruise_power_w if omitted.",
    )
    descent_power_w: FiniteFloat | None = Field(
        default=None,
        gt=0,
        description=(
            "Nominal power draw during descent. When omitted, a hover-capable "
            "vehicle is billed at the greater of hover_power_w and "
            "cruise_power_w and a fixed wing at cruise_power_w. The greater of "
            "the two is used because a bucket-shaped rotorcraft power curve "
            "lets a cruise value calibrated near Vne exceed hover, and the "
            "substitution has to stay conservative in that case too."
        ),
    )
    reference_mass_kg: FiniteFloat | None = Field(
        default=None,
        gt=0,
        description="All-up mass at which phase power values were calibrated.",
    )
    reference_density_kgm3: FiniteFloat | None = Field(
        default=None,
        gt=0,
        description="Air density at which phase power values were calibrated.",
    )
    induced_power_mass_exponent: FiniteFloat = Field(
        default=1.5,
        gt=0,
        description="Mass-scaling exponent for induced hover and climb power.",
    )
    cruise_power_mass_exponent: FiniteFloat = Field(
        default=0.5,
        gt=0,
        description=(
            "Mass-scaling exponent for cruise and transit power. The hover "
            "exponent does not apply in forward flight, so it is configured "
            "separately; the conservative default keeps existing results."
        ),
    )
    usable_capacity_fraction: FiniteFloat = Field(
        default=1.0,
        gt=0.0,
        le=1.0,
        description=(
            "Fraction of nameplate capacity the pack can actually deliver, "
            "covering voltage sag and Peukert-style losses. Applied to the "
            "mission budget, the reserve threshold, and the RTH and divert "
            "budgets alike. Defaults to 1.0 (no derating)."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def reject_the_replaced_capacity_curve(cls, data: object) -> object:
        """Name the replacement rather than emitting "extra inputs not permitted".

        `usable_capacity_curve` was a piecewise-linear interpolator that the
        estimator only ever evaluated at soc=1.0, and the schema required the
        fraction to be non-decreasing in soc, so soc=1.0 was by construction the
        curve's maximum. Every physically natural sag curve was therefore an
        exact no-op: an operator who declared derating got the un-derated
        answer. See docs/tickets/110.
        """
        if isinstance(data, dict) and "usable_capacity_curve" in data:
            raise ValueError(
                "usable_capacity_curve was removed in vehicle.v6 because the "
                "estimator only ever read its value at soc=1.0, so a sag curve "
                "changed nothing. Use usable_capacity_fraction: <float> with "
                "the lowest usable fraction the pack is trusted to deliver."
            )
        return data


class FailsafeProfile(BaseModel):
    """Failsafe thresholds used for advisory warnings.

    The estimator emits RESERVE_BELOW_FAILSAFE_ABORT_THRESHOLD or
    RESERVE_BELOW_FAILSAFE_WARN_THRESHOLD warnings when the predicted
    landing reserve falls below the corresponding threshold. These are
    advisory only — the estimator does not abort the route.
    """

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    low_battery_warn_percent: FiniteFloat = Field(
        default=30,
        ge=0,
        le=100,
        description="Warn threshold. Source: PX4/ArduPilot battery failsafe concepts.",
    )
    low_battery_abort_percent: FiniteFloat = Field(
        default=25,
        ge=0,
        le=100,
        description="Abort/RTL threshold used by the validator.",
    )
    emergency_land_percent: FiniteFloat = Field(
        default=10,
        ge=0,
        le=100,
        description="Emergency landing threshold used by the validator.",
    )

    @model_validator(mode="after")
    def validate_threshold_order(self) -> "FailsafeProfile":
        if not (
            self.low_battery_warn_percent
            >= self.low_battery_abort_percent
            >= self.emergency_land_percent
        ):
            raise ValueError(
                "battery thresholds must be ordered as warn >= abort >= emergency land"
            )
        return self


__all__ = [
    "EnergyModel",
    "FailsafeProfile",
]
