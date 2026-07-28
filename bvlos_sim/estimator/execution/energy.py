"""Deterministic mission energy feasibility evaluation."""

from collections.abc import Callable
from dataclasses import dataclass, replace
import math

from bvlos_sim.estimator.core.constants import SECONDS_PER_HOUR
from bvlos_sim.estimator.core.enums import (
    EnergyPowerSource,
    FailureCode,
    FailureKind,
    LegPhase,
    WarningCode,
)
from bvlos_sim.estimator.core.results import (
    EnergyEstimate,
    EnergyLegEstimate,
    EstimatorContextValue,
    EstimatorFailure,
    EstimatorWarning,
    LegEstimate,
    RthReserveTimelinePoint,
)
from bvlos_sim.estimator.environment.wind import TimeVaryingWindProvider, WindProvider
from bvlos_sim.estimator.execution.runtime import EstimationContext
from bvlos_sim.estimator.math.atmosphere import isa_air_density_kgm3
from bvlos_sim.estimator.math.dubins import (
    DubinsPathSegment,
    dubins_path_to_point,
    sample_dubins_path,
)
from bvlos_sim.estimator.math.wind_triangle import solve_wind_triangle
from bvlos_sim.schemas.mission import MissionPlan
from bvlos_sim.schemas.vehicle import VehicleProfile
from bvlos_sim.schemas.vehicle_energy import EnergyModel

_TRANSIT_POWER_PHASES = frozenset(
    {
        LegPhase.TRANSIT,
        LegPhase.TURN_ARC,
        LegPhase.LOITER_TRANSIT,
        LegPhase.RTL_TRANSIT,
    }
)
_INDUCED_POWER_SOURCES = frozenset(
    {
        EnergyPowerSource.HOVER_POWER,
        EnergyPowerSource.CLIMB_POWER,
        EnergyPowerSource.DESCENT_POWER,
    }
)
# Phases flown at a sustained bank, so the wings carry more than the aircraft's
# weight for the whole leg. A TURN_ARC is a constant-radius fillet at
# performance.turn_radius_m by construction, and a fixed-wing LOITER_DWELL is a
# constant-radius orbit at the same radius (loiter.py resolves the dwell that
# way; a hover-capable dwell is billed at hover power and never reaches here).
_SUSTAINED_BANK_PHASES = frozenset({LegPhase.TURN_ARC, LegPhase.LOITER_DWELL})
_STANDARD_GRAVITY_MPS2 = 9.80665
# Steepest bank the load-factor surcharge is evaluated at. The surcharge is
# sec(phi)**2, which diverges as phi approaches 90 deg: turn_radius_m is bounded
# only by gt=0, so 18 m/s around a 5 m radius asks for an 81.4 deg bank and
# bills x44.7, and a 1 m radius bills x1092 -- 81.9 kWh for a ten-minute orbit
# from a 900 Wh pack. Those are not conservative estimates of a flyable turn;
# they are the formula being read outside the flight regime it describes.
# 60 deg is the physical end of that regime for a sustained coordinated level
# turn: load factor 2.0, stall speed up by 41 %, and the steepest bank
# conventionally certified and flown as a sustained manoeuvre. A turn tighter
# than that is not flown at cruise TAS at all, so the surcharge is held at its
# 60 deg value (1 + tan(60 deg)**2 = 4.0) rather than extrapolated past it.
_MAX_SUSTAINED_BANK_ANGLE_DEG = 60.0
_MAX_LOAD_FACTOR_POWER_MULTIPLIER = 1.0 + math.tan(
    math.radians(_MAX_SUSTAINED_BANK_ANGLE_DEG)
) ** 2
# Upper bound on emergency/RTH path sample spacing, independent of the transit
# sampling option so a coarse transit setting cannot coarsen contingency energy.
_EMERGENCY_SAMPLE_LENGTH_M = 100.0
# Threshold on the cruise-power factor an omitted reference_density_kgm3 leaves
# unapplied, presuming the omitted reference is sea-level ISA. Ten percent is
# the materiality band this estimator already uses for its advisory margins
# (GROUNDSPEED_WARNING_MARGIN, CRAB_ANGLE_WARNING_MARGIN), and it falls at
# ~982 m AMSL — the altitude ticket 099 names as where real draw is materially
# higher than the flat model predicts. Below it the unapplied correction is
# smaller than the spread of the single-point cruise-power coefficient it
# would be correcting, so a sea-level mission stays quiet.
_DENSITY_SCALING_MATERIAL_MULTIPLIER = 1.10


@dataclass(frozen=True)
class EnergyPower:
    power_w: float
    source: EnergyPowerSource
    mass_multiplier: float | None = None
    density_multiplier: float | None = None


@dataclass(frozen=True)
class EnergyEvaluation:
    energy: EnergyEstimate | None
    failure: EstimatorFailure | None


@dataclass(frozen=True)
class EmergencyPathEstimate:
    distance_m: float
    horizontal_time_s: float
    vertical_time_s: float
    horizontal_energy_wh: float
    vertical_energy_wh: float

    @property
    def total_energy_wh(self) -> float:
        return self.horizontal_energy_wh + self.vertical_energy_wh


def evaluate_energy_feasibility(
    context: EstimationContext,
    *,
    enforce_battery_capacity: bool = True,
    enforce_rth_reserve: bool = True,
) -> EnergyEvaluation:
    """Evaluate energy after kinematic route expansion is complete."""

    energy_model = context.vehicle.energy
    if energy_model is None:
        return EnergyEvaluation(
            energy=None,
            failure=_mission_energy_failure(
                kind=FailureKind.INVALID_INPUT,
                code=FailureCode.MISSING_ENERGY_MODEL,
                message="vehicle.energy is required for deterministic energy feasibility.",
                context={},
            ),
        )

    model_failure = _validate_energy_model(energy_model)
    if model_failure is not None:
        return EnergyEvaluation(energy=None, failure=model_failure)

    if context.capabilities.hover and energy_model.hover_power_w is None:
        return EnergyEvaluation(
            energy=None,
            failure=_mission_energy_failure(
                kind=FailureKind.INVALID_INPUT,
                code=FailureCode.MISSING_ENERGY_MODEL,
                message="vehicle.energy.hover_power_w is required for hover-capable vehicles.",
                context={"energy_field": "vehicle.energy.hover_power_w"},
            ),
        )

    threshold_percent, threshold_failure = _resolve_reserve_threshold_percent(context)
    if threshold_failure is not None:
        return EnergyEvaluation(energy=None, failure=threshold_failure)
    _warn_for_missing_energy_references(context, energy_model)

    hover_capable = context.capabilities.hover
    if hover_capable and energy_model.descent_power_w is None:
        context.warnings.append(
            EstimatorWarning(
                code=WarningCode.HOVER_POWER_USED_AS_DESCENT_POWER,
                message=(
                    "vehicle.energy.descent_power_w is missing, so powered "
                    "descent is billed at hover power. The substitution is "
                    "conservative but unmeasured; declare descent_power_w to "
                    "budget the descent against the aircraft's real draw."
                ),
                leg_index=None,
                route_item_index=None,
                route_item_id=None,
            )
        )
    energy_legs: list[EnergyLegEstimate] = []
    for leg in context.route_legs:
        power, failure = _resolve_leg_energy(
            context, energy_model, leg, hover_capable=hover_capable
        )
        if failure is not None:
            return EnergyEvaluation(energy=None, failure=failure)

        energy_legs.append(
            EnergyLegEstimate(
                leg_index=leg.leg_index,
                route_item_index=leg.route_item_index,
                route_item_id=leg.route_item_id,
                phase=leg.phase,
                time_s=leg.time_s,
                power_w=power.power_w,
                power_source=power.source,
                energy_wh=power.power_w * leg.time_s / SECONDS_PER_HOUR,
                mass_multiplier=power.mass_multiplier,
                density_multiplier=power.density_multiplier,
            )
        )

    energy, energy_failure = _build_energy_estimate(
        context=context,
        energy_model=energy_model,
        threshold_percent=threshold_percent,
        legs=energy_legs,
    )
    if energy_failure is not None:
        return EnergyEvaluation(energy=None, failure=energy_failure)
    if energy is None:
        raise ValueError("Energy estimate construction failed without a failure.")
    failure = _build_feasibility_failure(energy) if enforce_battery_capacity else None
    if failure is None and enforce_rth_reserve:
        failure = _build_rth_reserve_failure(context, energy)
    return EnergyEvaluation(energy=energy, failure=failure)


def _validate_energy_model(energy_model: EnergyModel) -> EstimatorFailure | None:
    checks: tuple[tuple[float | None, str], ...] = (
        (
            energy_model.battery_capacity_wh,
            "battery_capacity_wh",
        ),
        (energy_model.cruise_power_w, "cruise_power_w"),
    )
    for value, field_name in checks:
        if value is None:
            return _mission_energy_failure(
                kind=FailureKind.INVALID_INPUT,
                code=FailureCode.MISSING_ENERGY_MODEL,
                message=f"vehicle.energy.{field_name} is required.",
                context={"energy_field": f"vehicle.energy.{field_name}"},
            )
        if value <= 0:
            return _mission_energy_failure(
                kind=FailureKind.INVALID_INPUT,
                code=FailureCode.INVALID_ENERGY_MODEL,
                message=f"vehicle.energy.{field_name} must be greater than zero.",
                context={
                    "energy_field": f"vehicle.energy.{field_name}",
                    "value": value,
                },
            )

    return None


def _warn_for_missing_energy_references(
    context: EstimationContext,
    energy_model: EnergyModel,
) -> None:
    """Warn when the profile omits reference conditions the mission depends on.

    Two independent things make a reference value load-bearing. Declaring
    vehicle.mass.operating_mass_kg asks for the phase powers to be re-scaled,
    which needs the mass and the density they were measured at. Flying high
    enough for the ISA correction to bite makes reference_density_kgm3
    load-bearing on its own: without it _density_power_multiplier returns None
    and altitude has no effect on power whatsoever.

    Keying the whole check on operating_mass_kg meant no shipped profile could
    ever warn, because none declares it — so the missions the omission
    mis-scales worst were exactly the ones that stayed silent. Measured on the
    pipeline demo route flown from a 2500 m AMSL home with the shipped
    quadplane profile: 45.394 Wh, against 52.935 Wh once
    reference_density_kgm3: 1.225 is declared. A 16.6 % understatement, with
    no warning either way.
    """

    missing: list[str] = []
    reasons: list[str] = []
    if context.vehicle.mass.operating_mass_kg is not None:
        reasons.append("vehicle.mass.operating_mass_kg is configured")
        if energy_model.reference_mass_kg is None:
            missing.append("vehicle.energy.reference_mass_kg")
        if energy_model.reference_density_kgm3 is None:
            missing.append("vehicle.energy.reference_density_kgm3")
    if energy_model.reference_density_kgm3 is None and _density_scaling_is_material(
        context
    ):
        reasons.append(
            "the route reaches an altitude where the ISA density correction "
            f"exceeds {(_DENSITY_SCALING_MATERIAL_MULTIPLIER - 1.0) * 100:.0f}%"
        )
        if "vehicle.energy.reference_density_kgm3" not in missing:
            missing.append("vehicle.energy.reference_density_kgm3")
    if not missing:
        return

    context.warnings.append(
        EstimatorWarning(
            code=WarningCode.ENERGY_REFERENCE_CONDITIONS_MISSING,
            message=(
                f"{' and '.join(reasons)}, but {', '.join(missing)} "
                f"{'is' if len(missing) == 1 else 'are'} missing; energy scaling "
                "falls back to unadjusted phase power where reference data is "
                "unavailable."
            ),
            leg_index=None,
            route_item_index=None,
            route_item_id=None,
        )
    )


def _density_scaling_is_material(context: EstimationContext) -> bool:
    """Whether the route flies where the omitted ISA correction would bite.

    Measured against sea-level ISA, the density the reference power was most
    plausibly calibrated at, and evaluated at each leg's endpoints because
    those bound the mean altitudes _apply_energy_fidelity costs the legs at.
    """

    offset_c = mission_isa_temperature_offset_c(context.mission)
    sea_level_density_kgm3 = isa_air_density_kgm3(0.0)
    for leg in context.route_legs:
        for altitude_amsl_m in (leg.start_alt_amsl_m, leg.end_alt_amsl_m):
            density_ratio = sea_level_density_kgm3 / isa_air_density_kgm3(
                altitude_amsl_m, temperature_offset_c=offset_c
            )
            multiplier = max(density_ratio, 1.0 / density_ratio)
            if multiplier >= _DENSITY_SCALING_MATERIAL_MULTIPLIER:
                return True
    return False


def _resolve_reserve_threshold_percent(
    context: EstimationContext,
) -> tuple[float, EstimatorFailure | None]:
    mission_threshold = context.mission.constraints.min_landing_reserve_percent
    if mission_threshold is not None:
        return _validate_reserve_threshold_percent(
            mission_threshold,
            field_name="mission.constraints.min_landing_reserve_percent",
        )

    reserve_default = context.vehicle.energy.reserve_percent_default
    if reserve_default is None:
        return (
            0.0,
            _mission_energy_failure(
                kind=FailureKind.INVALID_INPUT,
                code=FailureCode.MISSING_ENERGY_MODEL,
                message="vehicle.energy.reserve_percent_default is required.",
                context={"energy_field": "vehicle.energy.reserve_percent_default"},
            ),
        )

    return _validate_reserve_threshold_percent(
        reserve_default,
        field_name="vehicle.energy.reserve_percent_default",
    )


def _validate_reserve_threshold_percent(
    value: float,
    *,
    field_name: str,
) -> tuple[float, EstimatorFailure | None]:
    if 0 <= value <= 100:
        return value, None

    return (
        value,
        _mission_energy_failure(
            kind=FailureKind.INVALID_INPUT,
            code=FailureCode.INVALID_ENERGY_POLICY,
            message=f"{field_name} must be between 0 and 100.",
            context={"reserve_threshold_percent": value},
        ),
    )


LegPowerResolver = Callable[
    [EnergyModel, LegEstimate], tuple[EnergyPower, EstimatorFailure | None]
]


def _resolve_vertical_takeoff_power(
    energy_model: EnergyModel,
    leg: LegEstimate,
) -> tuple[EnergyPower, EstimatorFailure | None]:
    power_w = energy_model.climb_power_w
    if power_w is not None:
        return _validate_leg_power(power_w, EnergyPowerSource.CLIMB_POWER, leg)
    return _resolve_cruise_power(energy_model, leg)


def _resolve_climb_power(
    energy_model: EnergyModel,
    leg: LegEstimate,
) -> tuple[EnergyPower, EstimatorFailure | None]:
    power_w = energy_model.climb_power_w
    if power_w is not None:
        return _validate_leg_power(power_w, EnergyPowerSource.CLIMB_POWER, leg)
    return _resolve_cruise_power(energy_model, leg)


def descent_power_fallback_w(
    energy_model: EnergyModel,
    *,
    hover_capable: bool,
) -> float | None:
    """Power to bill a powered descent against when the profile omits one.

    A hover-capable aircraft descends on its lift rotors, so cruise power — the
    cheapest number in the profile — is the wrong stand-in for one of the most
    expensive phases, and it is wrong in the optimistic direction: the shipped
    reference profile understated worst-case RTH energy by 37% this way. No
    shipped vehicle declares ``descent_power_w`` and the reference calibration
    reports it as unfittable, so the fallback is the path that runs in practice.

    ``hover_power_w`` is mandatory for hover-capable vehicles and is normally
    the bound: a powered descent on lift rotors cannot draw more than holding
    the aircraft up. Nothing in the schema requires it to exceed
    ``cruise_power_w`` though, and nothing should: a rotorcraft power curve is
    bucket-shaped, so a cruise number calibrated near Vne legitimately sits
    above hover. Returning hover alone there billed descent at 300 W where the
    old cruise-based fallback billed 450 W -- *less* conservative -- while
    HOVER_POWER_USED_AS_DESCENT_POWER told the operator the substitution was
    conservative. Taking the larger of the two makes the claim true by
    construction and can never bill below what the previous fallback billed.

    A fixed wing genuinely descends at or below cruise power, so cruise stays
    correct there.
    """
    if energy_model.descent_power_w is not None:
        return energy_model.descent_power_w
    if hover_capable:
        if energy_model.hover_power_w is None:
            # Unchanged: a hover-capable profile without hover_power_w has no
            # descent power to substitute, and the caller fails closed on None.
            return None
        return max(energy_model.hover_power_w, energy_model.cruise_power_w)
    return energy_model.cruise_power_w


def _resolve_descent_power(
    energy_model: EnergyModel,
    leg: LegEstimate,
    *,
    hover_capable: bool,
) -> tuple[EnergyPower, EstimatorFailure | None]:
    power_w = energy_model.descent_power_w
    if power_w is not None:
        return _validate_leg_power(power_w, EnergyPowerSource.DESCENT_POWER, leg)
    if hover_capable:
        hover_power_w = energy_model.hover_power_w
        if hover_power_w is None:
            return _require_leg_power(None, EnergyPowerSource.HOVER_POWER, leg)
        # descent_power_fallback_w's bound, applied per leg. Whichever number is
        # actually billed names itself, so the reported power_source and the
        # reference-condition scaling that keys off it both stay honest.
        if hover_power_w >= energy_model.cruise_power_w:
            return _validate_leg_power(
                hover_power_w, EnergyPowerSource.HOVER_POWER, leg
            )
    return _resolve_cruise_power(energy_model, leg)


def _resolve_hover_loiter_power(
    energy_model: EnergyModel,
    leg: LegEstimate,
) -> tuple[EnergyPower, EstimatorFailure | None]:
    return _require_leg_power(
        energy_model.hover_power_w, EnergyPowerSource.HOVER_POWER, leg
    )


def _resolve_fixed_wing_loiter_power(
    energy_model: EnergyModel,
    leg: LegEstimate,
) -> tuple[EnergyPower, EstimatorFailure | None]:
    return _resolve_cruise_power(energy_model, leg)


def _resolve_landing_transit_power(
    energy_model: EnergyModel,
    leg: LegEstimate,
) -> tuple[EnergyPower, EstimatorFailure | None]:
    # Reached only for a level landing transit: _resolve_leg_power routes every
    # leg with a non-zero vertical delta to the climb or descent resolver before
    # consulting the per-phase table this function sits in.
    return _resolve_cruise_power(energy_model, leg)


def _resolve_cruise_power(
    energy_model: EnergyModel,
    leg: LegEstimate,
) -> tuple[EnergyPower, EstimatorFailure | None]:
    return _validate_leg_power(
        energy_model.cruise_power_w,
        EnergyPowerSource.CRUISE_POWER,
        leg,
    )


_CRUISE_POWER_RESOLVERS: dict[LegPhase, LegPowerResolver] = {
    phase: _resolve_cruise_power for phase in _TRANSIT_POWER_PHASES
}
_HOVER_LOITER_POWER_RESOLVERS: dict[bool, LegPowerResolver] = {
    True: _resolve_hover_loiter_power,
    False: _resolve_fixed_wing_loiter_power,
}
_LEG_POWER_RESOLVERS: dict[LegPhase, LegPowerResolver] = {
    **_CRUISE_POWER_RESOLVERS,
    LegPhase.VERTICAL_TAKEOFF: _resolve_vertical_takeoff_power,
    LegPhase.LANDING_TRANSIT: _resolve_landing_transit_power,
}


def _resolve_leg_power(
    energy_model: EnergyModel,
    leg: LegEstimate,
    *,
    hover_capable: bool,
) -> tuple[EnergyPower, EstimatorFailure | None]:
    if leg.phase == LegPhase.LOITER_DWELL:
        return _HOVER_LOITER_POWER_RESOLVERS[hover_capable](energy_model, leg)

    # Resolve the power of the leg's vertical work. Route actions may combine
    # horizontal and vertical motion in one leg; _resolve_leg_energy costs the
    # two portions separately, so this covers only the climb/descent share.
    if leg.vertical_delta_m > 0.0:
        return _resolve_climb_power(energy_model, leg)
    if leg.vertical_delta_m < 0.0:
        return _resolve_descent_power(energy_model, leg, hover_capable=hover_capable)

    resolver = _LEG_POWER_RESOLVERS.get(leg.phase)
    if resolver is not None:
        return resolver(energy_model, leg)

    return _unsupported_phase_energy_failure(leg)


def _resolve_leg_energy(
    context: EstimationContext,
    energy_model: EnergyModel,
    leg: LegEstimate,
    *,
    hover_capable: bool,
) -> tuple[EnergyPower, EstimatorFailure | None]:
    """Resolve a leg's time-averaged power, splitting mixed legs by phase.

    A route action may climb or descend while also covering ground. Charging
    the whole leg at the vertical power understates energy whenever descent
    power is below cruise, so that supplying descent_power_w could *raise*
    reported endurance. The vertical and horizontal portions are therefore
    costed separately, each adjusted for its own reference conditions, and
    recombined into the effective power that the leg's duration implies.
    """

    vertical_base, failure = _resolve_leg_power(
        energy_model, leg, hover_capable=hover_capable
    )
    if failure is not None:
        return vertical_base, failure
    vertical_power = _apply_energy_fidelity(context, leg, vertical_base)

    if (
        leg.phase == LegPhase.LOITER_DWELL
        or leg.vertical_delta_m == 0.0
        or leg.horizontal_distance_m <= 0.0
        or leg.time_s <= 0.0
    ):
        return vertical_power, None

    cruise_base, cruise_failure = _resolve_cruise_power(energy_model, leg)
    if cruise_failure is not None:
        return vertical_power, cruise_failure
    cruise_power = _apply_energy_fidelity(context, leg, cruise_base)

    profile = leg.timing_profile
    if profile is None:
        # Phase durations are unknown without the estimator's timing split.
        # Never understate: charge the whole leg at the costlier phase power.
        return (
            max(vertical_power, cruise_power, key=lambda power: power.power_w),
            None,
        )

    vertical_time_s = min(max(profile.vertical_time_s, 0.0), leg.time_s)
    horizontal_time_s = leg.time_s - vertical_time_s
    if horizontal_time_s <= 0.0:
        return vertical_power, None
    if vertical_time_s <= 0.0:
        return cruise_power, None

    effective_power_w = (
        vertical_power.power_w * vertical_time_s
        + cruise_power.power_w * horizontal_time_s
    ) / leg.time_s
    return (
        EnergyPower(
            power_w=effective_power_w,
            source=vertical_power.source,
            mass_multiplier=_blend_leg_multiplier(
                vertical_power.mass_multiplier,
                cruise_power.mass_multiplier,
                vertical_time_s=vertical_time_s,
                horizontal_time_s=horizontal_time_s,
            ),
            density_multiplier=_blend_leg_multiplier(
                vertical_power.density_multiplier,
                cruise_power.density_multiplier,
                vertical_time_s=vertical_time_s,
                horizontal_time_s=horizontal_time_s,
            ),
        ),
        None,
    )


def _blend_leg_multiplier(
    vertical_multiplier: float | None,
    cruise_multiplier: float | None,
    *,
    vertical_time_s: float,
    horizontal_time_s: float,
) -> float | None:
    """Time-weight the two phases' reference-condition factors.

    Reported for diagnostics only; the effective power is already blended.
    """

    if vertical_multiplier is None and cruise_multiplier is None:
        return None
    total_time_s = vertical_time_s + horizontal_time_s
    if total_time_s <= 0.0:
        if vertical_multiplier is not None:
            return vertical_multiplier
        return cruise_multiplier
    applied_vertical = 1.0 if vertical_multiplier is None else vertical_multiplier
    applied_cruise = 1.0 if cruise_multiplier is None else cruise_multiplier
    return (
        applied_vertical * vertical_time_s + applied_cruise * horizontal_time_s
    ) / total_time_s


def _apply_energy_fidelity(
    context: EstimationContext,
    leg: LegEstimate,
    power: EnergyPower,
) -> EnergyPower:
    adjusted = _adjust_power_for_reference_conditions(
        vehicle=context.vehicle,
        source=power.source,
        base_power_w=power.power_w,
        altitude_amsl_m=(leg.start_alt_amsl_m + leg.end_alt_amsl_m) * 0.5,
        isa_temperature_offset_c=mission_isa_temperature_offset_c(context.mission),
    )
    load_factor_multiplier = _load_factor_power_multiplier(
        context.vehicle,
        leg,
        adjusted.source,
    )
    if load_factor_multiplier is None:
        return adjusted
    return replace(adjusted, power_w=adjusted.power_w * load_factor_multiplier)


def sustained_bank_power_multiplier(
    *,
    tas_mps: float | None,
    turn_radius_m: float | None,
) -> float | None:
    """Factor a constant-radius turn multiplies cruise power by.

    Split out of :func:`_load_factor_power_multiplier` because the mission's
    ``TURN_ARC`` legs are not the only constant-radius turns the estimator
    charges for: every RTH and landing-zone divert flies a Dubins entry arc at
    exactly this ``turn_radius_m``, and the emergency path bills it. Those are
    the *contingency* budgets, so having them read the optimistic number while
    the mission read the conservative one had the sign backwards.

    See :func:`_load_factor_power_multiplier` for the derivation and for why
    the induced fraction is taken as 1. Returns ``None`` when the geometry is
    unavailable, leaving the power exactly as calibrated.
    """

    if turn_radius_m is None or tas_mps is None:
        return None
    if not (math.isfinite(turn_radius_m) and math.isfinite(tas_mps)):
        return None
    if turn_radius_m <= 0.0 or tas_mps <= 0.0:
        return None
    tan_bank = tas_mps**2 / (_STANDARD_GRAVITY_MPS2 * turn_radius_m)
    return min(1.0 + tan_bank**2, _MAX_LOAD_FACTOR_POWER_MULTIPLIER)


def _load_factor_power_multiplier(
    vehicle: VehicleProfile,
    leg: LegEstimate,
    source: EnergyPowerSource,
) -> float | None:
    """Bound on what a leg's sustained bank adds to its cruise-power draw.

    A coordinated level turn of radius R at true airspeed V needs bank
    ``tan(phi) = V**2 / (g*R)`` and so a load factor ``n = sec(phi)``: the wings
    carry ``n`` times the weight for the whole leg. Induced power at fixed TAS
    grows with the square of the lift, so the induced share of cruise power is
    multiplied by ``n**2 = sec(phi)**2 = 1 + tan(phi)**2`` while the parasite
    share is unchanged. Neither was charged at all: turn_arc.py maps TURN_ARC
    straight onto the cruise resolver, and a fixed-wing circular loiter was
    billed at flat cruise power for its whole duration. For the shipped
    quadplane (turn_radius_m 80 m, TAS 18 m/s) that is a 22.44 deg bank,
    n = 1.0819, n**2 = 1.1706 — a 600 s orbit costing 75.00 Wh of a leg that
    never fell below the reference cruise condition.

    The exact correction is ``1 + f*(n**2 - 1)`` for an induced fraction f, and
    _density_power_multiplier already records why f is unavailable: one
    calibrated cruise number cannot separate parasite from induced power. The
    same module's answer to that indeterminacy is to take the directional bound
    that never reduces the power, so this takes f = 1 and returns n**2.

    f = 1 is a genuine bound rather than a plausible operating point, and the
    tighter-looking bounds are not safe. f = 0.5 holds only at or above the
    minimum-drag speed; a propeller aircraft loitering for endurance flies near
    the minimum-power speed, about 0.76 of V_md, where induced drag is three
    times parasite and f reaches 0.75. Nothing in the profile says which speed
    a declared loiter is flown at, so f = 1 is the only value that cannot be
    exceeded. For a typical f near 0.3 the true penalty on the orbit above is
    about 5 %, against the 17 % billed here: the bound overstates, which is the
    direction a preflight reserve gate has to err in.

    The surcharge is capped at the _MAX_SUSTAINED_BANK_ANGLE_DEG value, for the
    reason recorded on that constant: past it the formula is being evaluated
    outside the flight regime it describes, and an unbounded sec(phi)**2 turns
    a too-tight turn_radius_m into a four-figure multiplier with nothing in the
    result to attribute it to.

    Returns None whenever the leg is not flown at a sustained bank or the
    geometry is unavailable, leaving the power exactly as calibrated.
    """

    if source != EnergyPowerSource.CRUISE_POWER:
        return None
    if leg.phase not in _SUSTAINED_BANK_PHASES:
        return None
    return sustained_bank_power_multiplier(
        tas_mps=leg.tas_mps,
        turn_radius_m=vehicle.performance.turn_radius_m,
    )


def adjusted_cruise_power_w(
    context: EstimationContext,
    *,
    altitude_amsl_m: float,
) -> float:
    return adjusted_cruise_power_for_vehicle(
        context.vehicle,
        altitude_amsl_m=altitude_amsl_m,
        isa_temperature_offset_c=mission_isa_temperature_offset_c(context.mission),
    )


def adjusted_cruise_power_for_vehicle(
    vehicle: VehicleProfile,
    *,
    altitude_amsl_m: float,
    isa_temperature_offset_c: float = 0.0,
) -> float:
    return _adjust_power_for_reference_conditions(
        vehicle=vehicle,
        source=EnergyPowerSource.CRUISE_POWER,
        base_power_w=vehicle.energy.cruise_power_w,
        altitude_amsl_m=altitude_amsl_m,
        isa_temperature_offset_c=isa_temperature_offset_c,
    ).power_w


def _adjust_power_for_reference_conditions(
    *,
    vehicle: VehicleProfile,
    source: EnergyPowerSource,
    base_power_w: float,
    altitude_amsl_m: float,
    isa_temperature_offset_c: float = 0.0,
) -> EnergyPower:
    mass_multiplier = _mass_power_multiplier(vehicle, source)
    density_multiplier = _density_power_multiplier(
        vehicle,
        source,
        altitude_amsl_m,
        isa_temperature_offset_c=isa_temperature_offset_c,
    )
    if mass_multiplier is None and density_multiplier is None:
        return EnergyPower(power_w=base_power_w, source=source)

    applied_mass_multiplier = 1.0 if mass_multiplier is None else mass_multiplier
    applied_density_multiplier = (
        1.0 if density_multiplier is None else density_multiplier
    )
    return EnergyPower(
        power_w=base_power_w * applied_mass_multiplier * applied_density_multiplier,
        source=source,
        mass_multiplier=applied_mass_multiplier,
        density_multiplier=applied_density_multiplier,
    )


def _mass_power_multiplier(
    vehicle: VehicleProfile,
    source: EnergyPowerSource,
) -> float | None:
    operating_mass_kg = vehicle.mass.operating_mass_kg
    reference_mass_kg = vehicle.energy.reference_mass_kg
    if operating_mass_kg is None or reference_mass_kg is None:
        return None

    exponent = (
        vehicle.energy.induced_power_mass_exponent
        if source in _INDUCED_POWER_SOURCES
        else vehicle.energy.cruise_power_mass_exponent
    )
    return (operating_mass_kg / reference_mass_kg) ** exponent


def mission_isa_temperature_offset_c(mission: MissionPlan) -> float:
    """Forecast deviation from the ISA standard day, in kelvin.

    isa_air_density_kgm3 has always accepted this, and nothing ever passed it:
    every density correction in the estimator assumed a standard day. Air at
    ISA+25 is about 8% less dense than standard at sea level, and less dense
    air costs more power, so a summer mission was scaled as though it were
    flying in spring.
    """
    estimation = mission.estimation
    return 0.0 if estimation is None else estimation.isa_temperature_offset_c


def _density_power_multiplier(
    vehicle: VehicleProfile,
    source: EnergyPowerSource,
    altitude_amsl_m: float,
    *,
    isa_temperature_offset_c: float = 0.0,
) -> float | None:
    reference_density_kgm3 = vehicle.energy.reference_density_kgm3
    if reference_density_kgm3 is None:
        return None

    actual_density_kgm3 = isa_air_density_kgm3(
        altitude_amsl_m, temperature_offset_c=isa_temperature_offset_c
    )
    density_ratio = reference_density_kgm3 / actual_density_kgm3
    if source in _INDUCED_POWER_SOURCES:
        # Momentum theory: induced rotor power varies with 1/sqrt(rho).
        return density_ratio**0.5
    # The single calibrated fixed-wing cruise number cannot separate parasite
    # (proportional to rho) and induced (inverse-rho) power. Never reduce it
    # away from the reference condition: use the larger directional factor.
    return max(density_ratio, 1.0 / density_ratio)


def _unsupported_phase_energy_failure(
    leg: LegEstimate,
) -> tuple[EnergyPower, EstimatorFailure | None]:
    return (
        EnergyPower(power_w=0.0, source=EnergyPowerSource.CRUISE_POWER),
        _leg_energy_failure(
            kind=FailureKind.UNSUPPORTED,
            code=FailureCode.UNSUPPORTED_PHASE_ENERGY_MODEL,
            message="No deterministic energy model is defined for this leg phase.",
            leg=leg,
            context={"phase": leg.phase.value},
        ),
    )


def _require_leg_power(
    value: float | None,
    source: EnergyPowerSource,
    leg: LegEstimate,
) -> tuple[EnergyPower, EstimatorFailure | None]:
    if value is None:
        return (
            EnergyPower(power_w=0.0, source=source),
            _leg_energy_failure(
                kind=FailureKind.INVALID_INPUT,
                code=FailureCode.MISSING_ENERGY_MODEL,
                message=f"{source.value} is required for deterministic energy feasibility.",
                leg=leg,
                context={
                    "phase": leg.phase.value,
                    "required_power_source": source.value,
                },
            ),
        )

    return _validate_leg_power(value, source, leg)


def _validate_leg_power(
    value: float,
    source: EnergyPowerSource,
    leg: LegEstimate,
) -> tuple[EnergyPower, EstimatorFailure | None]:
    if value > 0:
        return EnergyPower(power_w=value, source=source), None

    return (
        EnergyPower(power_w=value, source=source),
        _leg_energy_failure(
            kind=FailureKind.INVALID_INPUT,
            code=FailureCode.INVALID_ENERGY_MODEL,
            message=f"{source.value} must be greater than zero.",
            leg=leg,
            context={
                "phase": leg.phase.value,
                "power_source": source.value,
                "power_w": value,
            },
        ),
    )


def _build_energy_estimate(
    *,
    context: EstimationContext,
    energy_model: EnergyModel,
    threshold_percent: float,
    legs: list[EnergyLegEstimate],
) -> tuple[EnergyEstimate | None, EstimatorFailure | None]:
    total_energy_wh = sum(leg.energy_wh for leg in legs)
    reserve_threshold_wh = energy_model.battery_capacity_wh * threshold_percent / 100.0
    usable_energy_wh = _usable_energy_wh(
        energy_model,
        reserve_threshold_wh=reserve_threshold_wh,
    )
    reserve_at_landing_wh, reserve_at_landing_percent = _reserve_at_landing(
        energy_model,
        total_energy_wh=total_energy_wh,
    )
    rth_timeline, failure = _build_rth_reserve_timeline(
        context=context,
        energy_model=energy_model,
        reserve_threshold_wh=reserve_threshold_wh,
        legs=legs,
    )
    if failure is not None:
        return None, failure
    return EnergyEstimate(
        is_feasible=(
            total_energy_wh <= energy_model.battery_capacity_wh
            and reserve_at_landing_wh >= reserve_threshold_wh
            and (
                energy_model.usable_capacity_fraction >= 1.0
                or total_energy_wh <= usable_energy_wh
            )
        ),
        total_energy_wh=total_energy_wh,
        battery_capacity_wh=energy_model.battery_capacity_wh,
        usable_energy_wh=usable_energy_wh,
        reserve_threshold_percent=threshold_percent,
        reserve_threshold_wh=reserve_threshold_wh,
        reserve_at_landing_wh=reserve_at_landing_wh,
        reserve_at_landing_percent=reserve_at_landing_percent,
        legs=legs,
        rth_reserve_timeline=rth_timeline,
    ), None


def reserve_percent_of_deliverable(
    reserve_wh: float,
    *,
    deliverable_capacity_wh: float,
) -> float:
    """Express a reserve figure as a percentage of the capacity that delivers it.

    The denominator is the deliverable capacity because ``reserve_at_landing_wh``,
    the RTH timeline, the divert legs and the landing-zone states all measure
    their *numerators* against the derated pack; dividing one of those by the
    nameplate produced a percentage of nothing in particular.

    One percentage in the result is deliberately *not* of the deliverable
    capacity: ``EnergyEstimate.reserve_threshold_percent`` is the operator's
    declared threshold, a percentage of the nameplate, kept that way so derating
    a pack cannot shrink the bar it has to clear. Anywhere that figure is
    printed beside a percentage produced here it is converted through here
    first, so no two percentages an operator reads side by side carry different
    denominators. ``LandingZoneEstimate.reserve_threshold_percent`` is one such
    conversion; renderers of ``EnergyEstimate`` are the others.

    Only the percentages move. Every Wh gate keeps the basis it already had —
    in particular ``reserve_threshold_wh`` stays a percentage of the nameplate
    capacity, so no GO/NO-GO verdict changes and a derated aircraft does not
    become easier to clear than a healthy one.

    A pack may be declared to deliver nothing. There is no fraction of zero to
    report, so the percentage is zero; the Wh figures and the reserve gates
    still fail closed on their own.
    """

    if deliverable_capacity_wh <= 0.0:
        return 0.0
    return reserve_wh / deliverable_capacity_wh * 100.0


def _reserve_at_landing(
    energy_model: EnergyModel,
    *,
    total_energy_wh: float,
) -> tuple[float, float]:
    """Energy still deliverable when the route ends, in Wh and as a percentage.

    Both are measured against the deliverable capacity, the same budget the
    RTH timeline, the divert legs and the resource path already use, and never
    against the nameplate capacity. The nameplate figure contradicted the
    verdict it was printed beside: with a 900 Wh pack on a flat 0.70 usable
    curve, 405.06 Wh consumed and a 225.00 Wh threshold, the checklist read
    "reserve 269.94 Wh below threshold (494.94 Wh at landing, 225.00 Wh
    threshold)" — a landing figure 269.94 Wh *above* the threshold it was
    declared to be below. The corrected figures are 224.94 Wh at landing,
    0.06 Wh short.

    The percentage is of the deliverable capacity too, which is what makes it
    comparable to the autopilot's state-of-charge failsafe thresholds: it
    reaches zero exactly when the pack is exhausted. Against the nameplate it
    could not fall below the derated fraction the curve removed, so a pack
    that could deliver nothing still reported reserve left.

    The same contradiction survived one level up, between this percentage and
    the *threshold* percentage printed beside it. reserve_threshold_percent is
    a percentage of the nameplate capacity — deliberately, so that derating a
    pack cannot shrink the bar it has to clear — so the two numbers never
    shared a denominator. A 126 Wh pack at usable_capacity_fraction 0.70 with
    min_landing_reserve_percent 25 printed "Reserve threshold percent: 25.00"
    directly above "Reserve at landing percent: 27.33" on a report whose
    verdict was ``Feasible: false``. Renderers therefore re-express the
    threshold against the deliverable capacity before printing it next to this
    one; see reserve_percent_of_deliverable.
    """

    deliverable_capacity_wh = _deliverable_capacity_wh(energy_model)
    reserve_at_landing_wh = deliverable_capacity_wh - total_energy_wh
    return (
        reserve_at_landing_wh,
        reserve_percent_of_deliverable(
            reserve_at_landing_wh,
            deliverable_capacity_wh=deliverable_capacity_wh,
        ),
    )


def _deliverable_capacity_wh(energy_model: EnergyModel) -> float:
    """Energy a full pack can deliver after scalar capacity derating.

    Contingency checks must budget against this rather than the nameplate
    capacity, otherwise declaring a usable-capacity fraction tightens the mission gate
    while leaving every RTH and divert margin untouched.
    """

    return energy_model.battery_capacity_wh * energy_model.usable_capacity_fraction


def _usable_energy_wh(
    energy_model: EnergyModel,
    *,
    reserve_threshold_wh: float,
) -> float:
    return _deliverable_capacity_wh(energy_model) - reserve_threshold_wh


def _build_rth_reserve_timeline(
    *,
    context: EstimationContext,
    energy_model: EnergyModel,
    reserve_threshold_wh: float,
    legs: list[EnergyLegEstimate],
) -> tuple[list[RthReserveTimelinePoint] | None, EstimatorFailure | None]:
    home = getattr(context.mission, "planned_home", None)
    if home is None:
        return None, None

    tas_mps, failure = _resolve_rth_tas(context)
    if failure is not None:
        return None, failure

    energy_used_by_leg = _energy_used_by_leg(legs)
    deliverable_capacity_wh = _deliverable_capacity_wh(energy_model)
    timeline: list[RthReserveTimelinePoint] = []
    elapsed_time_s = 0.0
    for leg in context.route_legs:
        elapsed_time_s += leg.time_s
        rth, rth_failure = estimate_emergency_path(
            context,
            leg,
            start_lat=leg.end_lat,
            start_lon=leg.end_lon,
            start_altitude_amsl_m=leg.end_alt_amsl_m,
            start_heading_deg=leg.ground_track_deg,
            target_lat=home.lat,
            target_lon=home.lon,
            target_altitude_amsl_m=home.altitude_amsl_m,
            tas_mps=tas_mps,
            elapsed_time_s=elapsed_time_s,
        )
        if rth_failure is not None:
            return None, rth_failure
        if rth is None:
            raise ValueError("RTH kinematics failed without a structured failure.")
        rth_energy_wh = rth.total_energy_wh
        energy_remaining_wh = deliverable_capacity_wh - energy_used_by_leg.get(
            leg.leg_index, 0.0
        )
        reserve_after_rth_wh = energy_remaining_wh - rth_energy_wh
        reserve_margin_wh = reserve_after_rth_wh - reserve_threshold_wh
        timeline.append(
            RthReserveTimelinePoint(
                leg_index=leg.leg_index,
                route_item_index=leg.route_item_index,
                route_item_id=leg.route_item_id,
                rth_distance_m=rth.distance_m,
                rth_energy_wh=rth_energy_wh,
                energy_remaining_before_rth_wh=energy_remaining_wh,
                reserve_after_rth_wh=reserve_after_rth_wh,
                reserve_margin_wh=reserve_margin_wh,
                is_feasible=reserve_margin_wh >= 0.0,
            )
        )
    return timeline, None


def _active_emergency_wind_provider(
    provider: WindProvider,
    *,
    elapsed_time_s: float,
) -> tuple[WindProvider, float | None]:
    next_change_s: float | None = None
    active = provider
    while isinstance(active, TimeVaryingWindProvider):
        candidate = active.next_change_after(elapsed_time_s)
        if candidate is not None and (
            next_change_s is None or candidate < next_change_s
        ):
            next_change_s = candidate
        active = active.provider_for_elapsed_time(elapsed_time_s)
    return active, next_change_s


def _emergency_wind_solution_failure(
    context: EstimationContext,
    leg: LegEstimate,
    *,
    solution,
    failure_context: dict[str, EstimatorContextValue],
    path_label: str,
) -> EstimatorFailure | None:
    if solution is None:
        return _leg_energy_failure(
            kind=FailureKind.INFEASIBLE,
            code=FailureCode.WIND_TRIANGLE_NO_SOLUTION,
            message=f"No wind-triangle solution exists along {path_label}.",
            leg=leg,
            context=failure_context,
        )
    if abs(solution.crab_angle_deg) > context.max_crab_angle_deg:
        return _leg_energy_failure(
            kind=FailureKind.INFEASIBLE,
            code=FailureCode.CRAB_ANGLE_LIMIT_EXCEEDED,
            message=f"{path_label.capitalize()} crab angle exceeds max_crab_angle_deg.",
            leg=leg,
            context=failure_context
            | {
                "crab_angle_deg": solution.crab_angle_deg,
                "max_crab_angle_deg": context.max_crab_angle_deg,
            },
        )
    if solution.groundspeed_mps <= 0.0:
        return _leg_energy_failure(
            kind=FailureKind.INFEASIBLE,
            code=FailureCode.GROUNDSPEED_NON_POSITIVE,
            message=f"{path_label.capitalize()} groundspeed is non-positive.",
            leg=leg,
            context=failure_context | {"groundspeed_mps": solution.groundspeed_mps},
        )
    if solution.groundspeed_mps < context.resolved_options.min_groundspeed_mps:
        return _leg_energy_failure(
            kind=FailureKind.INFEASIBLE,
            code=FailureCode.GROUNDSPEED_BELOW_MIN,
            message=(
                f"{path_label.capitalize()} groundspeed is below min_groundspeed_mps."
            ),
            leg=leg,
            context=failure_context
            | {
                "groundspeed_mps": solution.groundspeed_mps,
                "min_groundspeed_mps": context.resolved_options.min_groundspeed_mps,
            },
        )
    return None


def _integrate_emergency_segment_time(
    context: EstimationContext,
    leg: LegEstimate,
    *,
    segment: DubinsPathSegment,
    segment_index: int,
    n_segments: int,
    midpoint_lat: float,
    midpoint_lon: float,
    altitude_amsl_m: float,
    tas_mps: float,
    start_elapsed_time_s: float,
    total_path_distance_m: float,
    path_label: str,
) -> tuple[float | None, EstimatorFailure | None]:
    remaining_distance_m = segment.length_m
    segment_time_s = 0.0
    while remaining_distance_m > 1e-9:
        elapsed_time_s = start_elapsed_time_s + segment_time_s
        provider, next_change_s = _active_emergency_wind_provider(
            context.wind_provider,
            elapsed_time_s=elapsed_time_s,
        )
        wind = provider.wind_at(
            lat=midpoint_lat,
            lon=midpoint_lon,
            altitude_amsl_m=altitude_amsl_m,
            elapsed_time_s=elapsed_time_s,
        )
        solution = solve_wind_triangle(
            track_deg=segment.track_deg,
            tas_mps=tas_mps,
            wind_east_mps=wind.wind_east_mps,
            wind_north_mps=wind.wind_north_mps,
        )
        failure_context: dict[str, EstimatorContextValue] = {
            "track_azimuth_deg": segment.track_deg,
            "segment_index": segment_index,
            "n_segments": n_segments,
            "wind_east_mps": wind.wind_east_mps,
            "wind_north_mps": wind.wind_north_mps,
            "tas_mps": tas_mps,
            "path_distance_m": total_path_distance_m,
            "elapsed_time_s": elapsed_time_s,
        }
        failure = _emergency_wind_solution_failure(
            context,
            leg,
            solution=solution,
            failure_context=failure_context,
            path_label=path_label,
        )
        if failure is not None:
            return None, failure
        assert solution is not None
        completion_time_s = remaining_distance_m / solution.groundspeed_mps
        if next_change_s is None or elapsed_time_s + completion_time_s <= next_change_s:
            segment_time_s += completion_time_s
            remaining_distance_m = 0.0
            continue
        time_to_change_s = next_change_s - elapsed_time_s
        distance_to_change_m = solution.groundspeed_mps * time_to_change_s
        if (
            time_to_change_s <= 0.0
            or not 0.0 < distance_to_change_m < remaining_distance_m
        ):
            return None, _leg_energy_failure(
                kind=FailureKind.INVALID_INPUT,
                code=FailureCode.INVALID_GEOMETRY,
                message=f"{path_label.capitalize()} wind-event integration did not advance.",
                leg=leg,
                context=failure_context
                | {
                    "next_change_s": next_change_s,
                    "distance_to_change_m": distance_to_change_m,
                },
            )
        remaining_distance_m -= distance_to_change_m
        segment_time_s += time_to_change_s
    return segment_time_s, None


def _emergency_path_segments(
    context: EstimationContext,
    leg: LegEstimate,
    *,
    start_lat: float,
    start_lon: float,
    start_heading_deg: float | None,
    target_lat: float,
    target_lon: float,
) -> tuple[tuple[DubinsPathSegment, ...] | None, float, EstimatorFailure | None]:
    track_deg, _, geodesic_distance_m = context.geod.inv(
        start_lon,
        start_lat,
        target_lon,
        target_lat,
    )
    if geodesic_distance_m <= 0.0:
        return (), 0.0, None

    track_rad = math.radians(track_deg)
    target_east_m = geodesic_distance_m * math.sin(track_rad)
    target_north_m = geodesic_distance_m * math.cos(track_rad)
    # The contingency path is integrated at least as finely as the transit
    # default; a coarser transit setting must never coarsen the RTH estimate.
    sample_length_m = min(
        context.resolved_options.max_segment_length_m or _EMERGENCY_SAMPLE_LENGTH_M,
        _EMERGENCY_SAMPLE_LENGTH_M,
    )
    turn_radius_m = context.vehicle.performance.turn_radius_m
    if start_heading_deg is not None and turn_radius_m is not None:
        path = dubins_path_to_point(
            0.0,
            0.0,
            math.radians(start_heading_deg),
            target_east_m,
            target_north_m,
            turn_radius_m,
        )
        if path is None:
            return (
                None,
                0.0,
                _leg_energy_failure(
                    kind=FailureKind.INFEASIBLE,
                    code=FailureCode.INVALID_GEOMETRY,
                    message="No materializable Dubins emergency path exists.",
                    leg=leg,
                    context={
                        "entry_heading_deg": start_heading_deg,
                        "turn_radius_m": turn_radius_m,
                        "geodesic_distance_m": geodesic_distance_m,
                    },
                ),
            )
        return (
            sample_dubins_path(path, max_segment_length_m=sample_length_m),
            path.total_length_m,
            None,
        )

    segment_count = max(1, math.ceil(geodesic_distance_m / sample_length_m))
    return (
        tuple(
            DubinsPathSegment(
                midpoint_x=target_east_m * ((index + 0.5) / segment_count),
                midpoint_y=target_north_m * ((index + 0.5) / segment_count),
                track_deg=track_deg,
                length_m=geodesic_distance_m / segment_count,
            )
            for index in range(segment_count)
        ),
        geodesic_distance_m,
        None,
    )


def _emergency_vertical_energy(
    context: EstimationContext,
    leg: LegEstimate,
    *,
    start_altitude_amsl_m: float,
    target_altitude_amsl_m: float,
) -> tuple[float, float, EstimatorFailure | None]:
    vertical_delta_m = target_altitude_amsl_m - start_altitude_amsl_m
    if math.isclose(vertical_delta_m, 0.0):
        return 0.0, 0.0, None

    climbing = vertical_delta_m > 0.0
    rate_name = "climb_rate_mps" if climbing else "descent_rate_mps"
    rate_mps = getattr(context.vehicle.performance, rate_name)
    if rate_mps is None or not math.isfinite(rate_mps) or rate_mps <= 0.0:
        return (
            0.0,
            0.0,
            _leg_energy_failure(
                kind=FailureKind.INVALID_INPUT,
                code=(
                    FailureCode.MISSING_REQUIRED_SPEED_PROFILE
                    if rate_mps is None
                    else FailureCode.INVALID_SPEED_PROFILE
                ),
                message=f"{rate_name} must be configured and positive for emergency landing.",
                leg=leg,
                context={rate_name: rate_mps},
            ),
        )

    energy_model = context.vehicle.energy
    source = (
        EnergyPowerSource.CLIMB_POWER if climbing else EnergyPowerSource.DESCENT_POWER
    )
    if climbing:
        base_power_w = energy_model.climb_power_w or energy_model.cruise_power_w
    else:
        base_power_w = descent_power_fallback_w(
            energy_model, hover_capable=context.capabilities.hover
        )
    if base_power_w is None:
        return (
            0.0,
            0.0,
            _leg_energy_failure(
                kind=FailureKind.INVALID_INPUT,
                code=FailureCode.INVALID_ENERGY_MODEL,
                message="Emergency vertical-phase power is not configured.",
                leg=leg,
                context={"power_source": source.value},
            ),
        )
    if not math.isfinite(base_power_w) or base_power_w <= 0.0:
        return (
            0.0,
            0.0,
            _leg_energy_failure(
                kind=FailureKind.INVALID_INPUT,
                code=FailureCode.INVALID_ENERGY_MODEL,
                message="Emergency vertical-phase power must be finite and positive.",
                leg=leg,
                context={"power_source": source.value, "power_w": base_power_w},
            ),
        )
    vertical_time_s = abs(vertical_delta_m) / rate_mps
    adjusted_power = _adjust_power_for_reference_conditions(
        vehicle=context.vehicle,
        source=source,
        base_power_w=base_power_w,
        altitude_amsl_m=(start_altitude_amsl_m + target_altitude_amsl_m) * 0.5,
        isa_temperature_offset_c=mission_isa_temperature_offset_c(context.mission),
    )
    return (
        vertical_time_s,
        adjusted_power.power_w * vertical_time_s / SECONDS_PER_HOUR,
        None,
    )


def _bank_weighted_time_s(
    context: EstimationContext,
    *,
    horizontal_time_s: float,
    arc_time_s: float,
    tas_mps: float,
) -> float:
    """Time to charge at cruise power once the entry arc pays its bank penalty.

    A contingency path is a Dubins path: an entry arc at
    ``performance.turn_radius_m`` followed by a straight run. Only the arc is
    flown at a sustained bank, so only the arc's share of the elapsed time is
    scaled; the straight run keeps flat cruise power exactly. Returning an
    effective *time* rather than a blended power leaves the caller's single
    ``adjusted_cruise_power_w`` lookup, and therefore the reference-condition
    correction, untouched.
    """

    multiplier = sustained_bank_power_multiplier(
        tas_mps=tas_mps,
        turn_radius_m=context.vehicle.performance.turn_radius_m,
    )
    if multiplier is None or arc_time_s <= 0.0:
        return horizontal_time_s
    arc_time_s = min(arc_time_s, horizontal_time_s)
    return horizontal_time_s - arc_time_s + arc_time_s * multiplier


def estimate_emergency_path(
    context: EstimationContext,
    leg: LegEstimate,
    *,
    start_lat: float,
    start_lon: float,
    start_altitude_amsl_m: float,
    start_heading_deg: float | None,
    target_lat: float,
    target_lon: float,
    target_altitude_amsl_m: float,
    tas_mps: float,
    elapsed_time_s: float,
    path_label: str = "return-to-home",
) -> tuple[EmergencyPathEstimate | None, EstimatorFailure | None]:
    """Estimate a wind-aware horizontal emergency path plus terminal vertical phase."""

    segments, path_distance_m, failure = _emergency_path_segments(
        context,
        leg,
        start_lat=start_lat,
        start_lon=start_lon,
        start_heading_deg=start_heading_deg,
        target_lat=target_lat,
        target_lon=target_lon,
    )
    if failure is not None:
        return None, failure
    assert segments is not None

    horizontal_time_s = 0.0
    arc_time_s = 0.0
    for segment_index, segment in enumerate(segments):
        midpoint_distance_m = math.hypot(segment.midpoint_x, segment.midpoint_y)
        midpoint_bearing_deg = math.degrees(
            math.atan2(segment.midpoint_x, segment.midpoint_y)
        )
        midpoint_lon, midpoint_lat, _ = context.geod.fwd(
            start_lon,
            start_lat,
            midpoint_bearing_deg,
            midpoint_distance_m,
        )
        segment_time_s, failure = _integrate_emergency_segment_time(
            context,
            leg,
            segment=segment,
            segment_index=segment_index,
            n_segments=len(segments),
            midpoint_lat=midpoint_lat,
            midpoint_lon=midpoint_lon,
            altitude_amsl_m=start_altitude_amsl_m,
            tas_mps=tas_mps,
            start_elapsed_time_s=elapsed_time_s + horizontal_time_s,
            total_path_distance_m=path_distance_m,
            path_label=path_label,
        )
        if failure is not None:
            return None, failure
        assert segment_time_s is not None
        horizontal_time_s += segment_time_s
        if segment.is_arc:
            arc_time_s += segment_time_s

    vertical_time_s, vertical_energy_wh, failure = _emergency_vertical_energy(
        context,
        leg,
        start_altitude_amsl_m=start_altitude_amsl_m,
        target_altitude_amsl_m=target_altitude_amsl_m,
    )
    if failure is not None:
        return None, failure
    horizontal_energy_wh = (
        adjusted_cruise_power_w(
            context,
            altitude_amsl_m=start_altitude_amsl_m,
        )
        * _bank_weighted_time_s(
            context,
            horizontal_time_s=horizontal_time_s,
            arc_time_s=arc_time_s,
            tas_mps=tas_mps,
        )
        / SECONDS_PER_HOUR
    )
    return (
        EmergencyPathEstimate(
            distance_m=path_distance_m,
            horizontal_time_s=horizontal_time_s,
            vertical_time_s=vertical_time_s,
            horizontal_energy_wh=horizontal_energy_wh,
            vertical_energy_wh=vertical_energy_wh,
        ),
        None,
    )


def _energy_used_by_leg(legs: list[EnergyLegEstimate]) -> dict[int, float]:
    energy_used_wh = 0.0
    used_by_leg: dict[int, float] = {}
    for leg in legs:
        energy_used_wh += leg.energy_wh
        used_by_leg[leg.leg_index] = energy_used_wh
    return used_by_leg


def _resolve_rth_tas(
    context: EstimationContext,
) -> tuple[float, EstimatorFailure | None]:
    tas_mps = (
        context.mission.defaults.cruise_speed_mps
        if context.mission.defaults.cruise_speed_mps is not None
        else context.vehicle.performance.cruise_speed_mps
    )
    if tas_mps is None:
        return (
            0.0,
            _mission_energy_failure(
                kind=FailureKind.INVALID_INPUT,
                code=FailureCode.MISSING_REQUIRED_SPEED_PROFILE,
                message="A TAS source is required for RTH reserve estimation.",
                context={},
            ),
        )
    if tas_mps <= 0:
        return (
            tas_mps,
            _mission_energy_failure(
                kind=FailureKind.INVALID_INPUT,
                code=FailureCode.INVALID_SPEED_PROFILE,
                message="RTH reserve tas_mps must be greater than zero.",
                context={"tas_mps": tas_mps},
            ),
        )
    return tas_mps, None


def cruise_energy_wh(
    *,
    distance_m: float,
    tas_mps: float,
    cruise_power_w: float,
) -> float:
    return cruise_power_w * (distance_m / tas_mps) / SECONDS_PER_HOUR


def _build_feasibility_failure(energy: EnergyEstimate) -> EstimatorFailure | None:
    context: dict[str, EstimatorContextValue] = {
        "total_energy_wh": energy.total_energy_wh,
        "battery_capacity_wh": energy.battery_capacity_wh,
        "usable_energy_wh": energy.usable_energy_wh,
        "reserve_at_landing_wh": energy.reserve_at_landing_wh,
        "reserve_at_landing_percent": energy.reserve_at_landing_percent,
        "reserve_threshold_wh": energy.reserve_threshold_wh,
        "reserve_threshold_percent": energy.reserve_threshold_percent,
    }
    if energy.total_energy_wh > energy.battery_capacity_wh:
        return _mission_energy_failure(
            kind=FailureKind.INFEASIBLE,
            code=FailureCode.INSUFFICIENT_ENERGY,
            message="Estimated mission energy exceeds battery capacity.",
            context=context,
        )

    # Tested before the reserve check, and only for a route that would have
    # landed with margin on the nameplate pack: there the state-of-charge
    # curve, not the route, is what removed the margin, and naming that is
    # more actionable than the shortfall the reserve check would report. Now
    # that reserve_at_landing_wh is itself derated the reserve check would
    # otherwise absorb this case and the distinction would be lost.
    if (
        energy.usable_energy_wh
        < energy.battery_capacity_wh - energy.reserve_threshold_wh
        and energy.total_energy_wh > energy.usable_energy_wh
        and energy.total_energy_wh
        <= energy.battery_capacity_wh - energy.reserve_threshold_wh
    ):
        return _mission_energy_failure(
            kind=FailureKind.INFEASIBLE,
            code=FailureCode.INSUFFICIENT_ENERGY,
            message=(
                "Estimated mission energy exceeds usable battery energy after "
                "state-of-charge derating."
            ),
            context=context,
        )

    if energy.reserve_at_landing_wh < energy.reserve_threshold_wh:
        return _mission_energy_failure(
            kind=FailureKind.INFEASIBLE,
            code=FailureCode.RESERVE_BELOW_THRESHOLD,
            message="Estimated landing reserve is below the required reserve threshold.",
            context=context,
        )

    return None


def _build_rth_reserve_failure(
    context: EstimationContext,
    energy: EnergyEstimate,
) -> EstimatorFailure | None:
    if not context.mission.constraints.require_rth_reserve:
        return None
    timeline = energy.rth_reserve_timeline
    if timeline is None:
        return None
    failed_point = next((point for point in timeline if not point.is_feasible), None)
    if failed_point is None:
        return None
    return EstimatorFailure(
        kind=FailureKind.INFEASIBLE,
        code=FailureCode.RTH_RESERVE_BELOW_THRESHOLD,
        message=("Return-to-home reserve is below the required reserve threshold."),
        leg_index=failed_point.leg_index,
        route_item_index=failed_point.route_item_index,
        route_item_id=failed_point.route_item_id,
        context={
            "rth_distance_m": failed_point.rth_distance_m,
            "rth_energy_wh": failed_point.rth_energy_wh,
            "energy_remaining_before_rth_wh": (
                failed_point.energy_remaining_before_rth_wh
            ),
            "reserve_after_rth_wh": failed_point.reserve_after_rth_wh,
            "reserve_margin_wh": failed_point.reserve_margin_wh,
            "reserve_threshold_wh": energy.reserve_threshold_wh,
        },
    )


def _mission_energy_failure(
    *,
    kind: FailureKind,
    code: FailureCode,
    message: str,
    context: dict[str, EstimatorContextValue],
) -> EstimatorFailure:
    return EstimatorFailure(
        kind=kind,
        code=code,
        message=message,
        context=context,
    )


def _leg_energy_failure(
    *,
    kind: FailureKind,
    code: FailureCode,
    message: str,
    leg: LegEstimate,
    context: dict[str, EstimatorContextValue],
) -> EstimatorFailure:
    return EstimatorFailure(
        kind=kind,
        code=code,
        message=message,
        leg_index=leg.leg_index,
        route_item_index=leg.route_item_index,
        route_item_id=leg.route_item_id,
        context=context,
    )
