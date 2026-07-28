"""Mission distance/time estimator orchestration.

The public estimator API stays here, while context assembly, route-item
dispatch, and leg estimation are delegated to smaller execution modules.
"""

from collections.abc import Iterable, Sequence
from math import atan2, cos, degrees, hypot, isclose, radians, sin, sqrt

from pyproj import Geod

from bvlos_sim.estimator.core.constants import EVIDENCE_RELEVANCE_BUFFER_M
from bvlos_sim.estimator.core.enums import (
    EnergyPowerSource,
    EstimateStatus,
    FailureCode,
    FailureKind,
    WarningCode,
)
from bvlos_sim.estimator.core.errors import EstimatorError
from bvlos_sim.estimator.core.geofence import GeofenceZone
from bvlos_sim.estimator.core.obstacle import Obstacle
from bvlos_sim.estimator.core.landing_zone import LandingZone
from bvlos_sim.estimator.core.options import EstimationOptions
from bvlos_sim.estimator.core.results import (
    EnergyEstimate,
    EstimatorFailure,
    EstimatorWarning,
    GeofenceEstimate,
    LandingZoneEstimate,
    LegEstimate,
    LinkEstimate,
    MissionEstimate,
    ObstacleEstimate,
    ResourceEstimate,
    WeatherEstimate,
)
from bvlos_sim.estimator.environment.obstacle import ObstacleProvider
from bvlos_sim.estimator.environment.population import GridPopulationProvider
from bvlos_sim.estimator.environment.terrain import TerrainProvider
from bvlos_sim.estimator.environment.wind import WindCoverageUnavailable, WindProvider
from bvlos_sim.estimator.execution.context_builder import build_estimation_context
from bvlos_sim.estimator.execution.energy import (
    evaluate_energy_feasibility,
    mission_isa_temperature_offset_c,
)
from bvlos_sim.estimator.execution.executors import execute_route_item
from bvlos_sim.estimator.execution.geofence import evaluate_geofence_feasibility
from bvlos_sim.estimator.execution.ground_risk import compute_ground_risk
from bvlos_sim.estimator.execution.sora import validate_ground_risk_footprint
from bvlos_sim.estimator.execution.landing_zone import evaluate_landing_zone_reachability
from bvlos_sim.estimator.execution.obstacle import evaluate_obstacle_clearance
from bvlos_sim.estimator.execution.resource_link import (
    evaluate_link_feasibility,
    evaluate_resource_feasibility,
    selected_resource_rth_is_feasible,
)
from bvlos_sim.estimator.execution.rules import validate_global_constraints
from bvlos_sim.estimator.execution.runtime import EstimationContext
from bvlos_sim.estimator.execution.weather import evaluate_weather_feasibility
from bvlos_sim.estimator.execution.runtime.failure_translation import error_from_failure
from bvlos_sim.estimator.execution.totals import sum_totals
from bvlos_sim.schemas.calibration import (
    REQUIRED_ENERGY_CALIBRATION_PARAMETERS,
    CalibratedParameterName,
    energy_calibration_coverage_gap,
    energy_calibration_gap,
)
from bvlos_sim.schemas.mission import MissionPlan
from bvlos_sim.schemas.vehicle import VehicleProfile
from bvlos_sim.schemas.vehicle_enums import CalibrationStatus


def _raise_feasibility_failure(
    failure: EstimatorFailure | None,
    context: EstimationContext,
    *,
    energy: EnergyEstimate | None = None,
    resource: ResourceEstimate | None = None,
    link: LinkEstimate | None = None,
    geofence: GeofenceEstimate | None = None,
    landing_zone: LandingZoneEstimate | None = None,
    obstacle: ObstacleEstimate | None = None,
    weather: WeatherEstimate | None = None,
) -> None:
    if failure is None:
        return
    raise error_from_failure(
        failure,
        partial_legs=context.route_legs,
        energy=energy,
        resource=resource,
        link=link,
        geofence=geofence,
        landing_zone=landing_zone,
        obstacle=obstacle,
        weather=weather,
        totals_are_partial=False,
        warnings=context.warnings,
        metadata=context.metadata,
    )


def _rth_is_feasible(
    energy: EnergyEstimate | None,
    resource: ResourceEstimate | None,
    *,
    vehicle: VehicleProfile,
    route_legs: list[LegEstimate],
    isa_temperature_offset_c: float = 0.0,
) -> bool | None:
    if resource is not None:
        return selected_resource_rth_is_feasible(
            vehicle,
            route_legs,
            energy,
            resource,
            isa_temperature_offset_c=isa_temperature_offset_c,
        )
    if energy is None or energy.rth_reserve_timeline is None:
        return None
    return all(point.is_feasible for point in energy.rth_reserve_timeline)


def run_estimation(
    context: EstimationContext,
    *,
    lz_unavailability: list[frozenset[str]] | None = None,
) -> MissionEstimate:
    """Execute the estimator against a prepared context."""

    try:
        return _run_estimation(context, lz_unavailability=lz_unavailability)
    except WindCoverageUnavailable as exc:
        # Raised at the query site rather than in the weather check on purpose:
        # transit, energy, divert and RTH all consume wind before the weather
        # gate runs, so failing here is what stops an envelope being published
        # with figures computed from a forecast for somewhere else.
        context.fail(
            kind=FailureKind.INVALID_INPUT,
            code=FailureCode.WIND_COVERAGE_MISSING,
            message=(
                f"The wind grid does not cover this mission: {exc}. Re-fetch "
                "wind for the area, altitude band and time window actually "
                "being flown."
            ),
            route_item_index=None,
            route_item_id=None,
            context={
                "axis": exc.axis,
                "value": exc.value,
                "grid_lower": exc.lower,
                "grid_upper": exc.upper,
            },
        )


def _run_estimation(
    context: EstimationContext,
    *,
    lz_unavailability: list[frozenset[str]] | None = None,
) -> MissionEstimate:
    validate_global_constraints(context)
    _check_route_structure(context)

    for route_item_index, item in enumerate(context.mission.route):
        execute_route_item(
            context,
            item,
            route_item_index=route_item_index,
        )

    totals = sum_totals(context.route_legs)
    _check_max_wind(context)
    energy_model_is_credited = _check_energy_model_calibration(context)
    explicit_resource_systems = bool(context.vehicle.resource_systems)
    energy_evaluation = evaluate_energy_feasibility(
        context,
        enforce_battery_capacity=not explicit_resource_systems,
        enforce_rth_reserve=not explicit_resource_systems,
    )
    _raise_feasibility_failure(
        energy_evaluation.failure,
        context,
        energy=energy_evaluation.energy,
    )
    # Which coefficients this mission bills against is only knowable once the
    # phases have been resolved, so the coverage half of the calibration check
    # runs here rather than beside the status half above.
    if energy_model_is_credited and energy_evaluation.energy is not None:
        _check_energy_calibration_covers_mission(context, energy_evaluation.energy)

    resource_evaluation = evaluate_resource_feasibility(
        context,
        energy_evaluation.energy,
    )
    _raise_feasibility_failure(
        resource_evaluation.failure,
        context,
        energy=energy_evaluation.energy,
        resource=resource_evaluation.resource,
    )

    link_evaluation = evaluate_link_feasibility(context)
    _raise_feasibility_failure(
        link_evaluation.failure,
        context,
        energy=energy_evaluation.energy,
        resource=resource_evaluation.resource,
        link=link_evaluation.link,
    )

    _warn_for_vacuous_geofence_evidence(context)
    if context.geofences:
        unbounded = [
            zone.id
            for zone in context.geofences
            if zone.floor_m is None and zone.ceiling_m is None
        ]
        if unbounded:
            context.warnings.append(
                EstimatorWarning(
                    code=WarningCode.GEOFENCE_EVALUATED_2D_ONLY,
                    message=(
                        "Geofence feasibility uses 2D lon/lat horizontal "
                        f"geometry for {len(unbounded)} zone(s) declaring "
                        "neither floor_m nor ceiling_m "
                        f"({', '.join(unbounded[:5])}). Zones declaring either "
                        "bound are additionally constrained by altitude."
                    ),
                    leg_index=None,
                    route_item_index=None,
                    route_item_id=None,
                )
            )
    geofence_evaluation = evaluate_geofence_feasibility(context)
    _raise_feasibility_failure(
        geofence_evaluation.failure,
        context,
        energy=energy_evaluation.energy,
        resource=resource_evaluation.resource,
        link=link_evaluation.link,
        geofence=geofence_evaluation.geofence,
    )

    landing_zone_evaluation = evaluate_landing_zone_reachability(
        context,
        energy_evaluation.energy,
        unavailable_zone_ids_by_state=lz_unavailability,
    )
    _raise_feasibility_failure(
        landing_zone_evaluation.failure,
        context,
        energy=energy_evaluation.energy,
        resource=resource_evaluation.resource,
        link=link_evaluation.link,
        geofence=geofence_evaluation.geofence,
        landing_zone=landing_zone_evaluation.landing_zone,
    )

    _warn_for_vacuous_obstacle_evidence(context)
    obstacle_evaluation = evaluate_obstacle_clearance(context)
    _raise_feasibility_failure(
        obstacle_evaluation.failure,
        context,
        energy=energy_evaluation.energy,
        resource=resource_evaluation.resource,
        link=link_evaluation.link,
        geofence=geofence_evaluation.geofence,
        landing_zone=landing_zone_evaluation.landing_zone,
        obstacle=obstacle_evaluation.obstacle,
    )

    weather_evaluation = evaluate_weather_feasibility(context)
    _raise_feasibility_failure(
        weather_evaluation.failure,
        context,
        energy=energy_evaluation.energy,
        resource=resource_evaluation.resource,
        link=link_evaluation.link,
        geofence=geofence_evaluation.geofence,
        landing_zone=landing_zone_evaluation.landing_zone,
        obstacle=obstacle_evaluation.obstacle,
        weather=weather_evaluation.weather,
    )
    _check_failsafe_thresholds(context, energy_evaluation.energy)

    result = MissionEstimate(
        status=EstimateStatus.SUCCESS,
        total_horizontal_distance_m=totals.horizontal_distance_m,
        total_vertical_distance_m=totals.vertical_distance_m,
        total_path_distance_m=totals.path_distance_m,
        total_time_s=totals.time_s,
        totals_are_partial=False,
        legs=context.route_legs,
        energy=energy_evaluation.energy,
        rth_is_feasible=_rth_is_feasible(
            energy_evaluation.energy,
            resource_evaluation.resource,
            vehicle=context.vehicle,
            route_legs=context.route_legs,
            isa_temperature_offset_c=mission_isa_temperature_offset_c(
                context.mission
            ),
        ),
        resource=resource_evaluation.resource,
        link=link_evaluation.link,
        geofence=geofence_evaluation.geofence,
        landing_zone=landing_zone_evaluation.landing_zone,
        obstacle=obstacle_evaluation.obstacle,
        weather=weather_evaluation.weather,
        ground_risk=None,
        warnings=list(context.warnings),
        failure=None,
        metadata=context.metadata,
    )
    ground_risk, ground_risk_warnings = compute_ground_risk(
        result,
        population_provider=context.population_provider,
        # The orbit radius is a vehicle property the stored leg does not carry,
        # so the sampler cannot reconstruct a fixed-wing loiter's ground track
        # without it being handed down from here.
        loiter_orbit_radius_m=context.vehicle.performance.turn_radius_m,
        characteristic_dimension_m=context.vehicle.characteristic_dimension_m,
        max_speed_mps=context.vehicle.performance.max_speed_mps,
        aircraft_mass_kg=(
            context.vehicle.mass.operating_mass_kg
            if context.vehicle.mass.operating_mass_kg is not None
            else context.vehicle.mass.max_takeoff_kg
        ),
        geod=context.geod,
        max_segment_length_m=context.resolved_options.max_segment_length_m,
        population_assessment_buffer_m=(
            context.mission.sora.ground_risk_footprint.total_buffer_m
            if context.mission.sora is not None
            and context.mission.sora.ground_risk_footprint is not None
            else 0.0
        ),
    )
    context.warnings.extend(ground_risk_warnings)
    _check_ground_risk_footprint(context, result)
    return result.model_copy(
        update={"ground_risk": ground_risk, "warnings": context.warnings}
    )


def _check_ground_risk_footprint(
    context: EstimationContext, result: MissionEstimate
) -> None:
    """Hold a declared ground-risk footprint to the invariants SORA states for it.

    ``population_assessment_buffer_m`` is copied straight out of the mission's own
    ``sora.ground_risk_footprint``, and the readiness gate accepts any positive
    value as ground-risk evidence. Without this check a mission could shrink its
    declared footprint to millimetres, sample a corridor too narrow to contain
    anything, and report a low iGRC as proven evidence — so the estimate path
    applies the same rules the ``sora`` command already enforces.
    """
    if context.mission.sora is None or context.mission.sora.ground_risk_footprint is None:
        return
    try:
        validate_ground_risk_footprint(
            context.mission, result, terrain_provider=context.terrain_provider
        )
    except ValueError as exc:
        context.warnings.append(
            EstimatorWarning(
                code=WarningCode.GROUND_RISK_FOOTPRINT_INVALID,
                message=(
                    f"Declared sora.ground_risk_footprint is not usable as "
                    f"ground-risk evidence: {exc}"
                ),
            )
        )


def _route_relevance_envelope(
    context: EstimationContext,
) -> tuple[float, float, float] | None:
    """Return the route's centre and the radius that encloses it, in metres.

    The centre is averaged over unit vectors rather than over degrees, because a
    mean of longitudes puts a route straddling the antimeridian on the opposite
    side of the planet. Returns None when there is no route to derive a centre
    from, which leaves the relevance checks silent rather than guessing.
    """

    vertices = [
        coordinate
        for leg in context.route_legs
        for coordinate in ((leg.start_lat, leg.start_lon), (leg.end_lat, leg.end_lon))
    ]
    if not vertices:
        return None
    x = y = z = 0.0
    for latitude, longitude in vertices:
        latitude_rad = radians(latitude)
        longitude_rad = radians(longitude)
        x += cos(latitude_rad) * cos(longitude_rad)
        y += cos(latitude_rad) * sin(longitude_rad)
        z += sin(latitude_rad)
    if sqrt(x * x + y * y + z * z) == 0.0:
        # Antipodal vertices cancel out and leave no meaningful centre. No route
        # a small aircraft can fly does this, and a bogus centre would be worse
        # than no check at all.
        return None
    centre_lat = degrees(atan2(z, hypot(x, y)))
    centre_lon = degrees(atan2(y, x))
    radius_m = max(
        _geodesic_distance_m(context.geod, centre_lat, centre_lon, latitude, longitude)
        for latitude, longitude in vertices
    )
    return centre_lat, centre_lon, radius_m


def _geodesic_distance_m(
    geod: Geod,
    from_lat: float,
    from_lon: float,
    to_lat: float,
    to_lon: float,
) -> float:
    _, _, distance_m = geod.inv(from_lon, from_lat, to_lon, to_lat)
    return abs(float(distance_m))


def _any_coordinate_within_envelope(
    context: EstimationContext,
    envelope: tuple[float, float, float],
    margin_m: float,
    coordinates: Iterable[tuple[float, float]],
) -> bool:
    centre_lat, centre_lon, radius_m = envelope
    limit_m = radius_m + margin_m
    return any(
        _geodesic_distance_m(context.geod, centre_lat, centre_lon, latitude, longitude)
        <= limit_m
        for latitude, longitude in coordinates
    )


def _warn_for_vacuous_geofence_evidence(context: EstimationContext) -> None:
    """Refuse to let an empty or far-away geofence check read as proven-clear.

    Counting zones proves nothing on its own. A file holding a single zone on
    the far side of the planet reports `0 conflicts across 1 zone(s)` and passes
    the checklist's geofence-evidence gate byte-identically to a file that
    actually describes the airspace being flown, so the count test alone let one
    irrelevant polygon stand in for real coverage.
    """

    if context.geofences is None:
        return
    if not context.geofences:
        context.warnings.append(
            EstimatorWarning(
                code=WarningCode.GEOFENCE_ZERO_ZONES,
                message=(
                    "A geofence file is configured but contains zero zones; "
                    "the clearance check evaluated no airspace. Verify the "
                    "fetch produced real coverage before trusting this PASS."
                ),
                leg_index=None,
                route_item_index=None,
                route_item_id=None,
            )
        )
        return
    envelope = _route_relevance_envelope(context)
    if envelope is None:
        return
    # A zone conflicts only when the route enters it, so there is no declared
    # buffer to widen the envelope with the way an obstacle's keep-out volume
    # does. The locality buffer alone decides.
    margin_m = EVIDENCE_RELEVANCE_BUFFER_M
    if any(
        _any_coordinate_within_envelope(
            context,
            envelope,
            margin_m,
            (
                (coordinate.lat, coordinate.lon)
                for polygon in zone.geometry.polygons
                for coordinate in polygon.exterior
            ),
        )
        for zone in context.geofences
    ):
        return
    context.warnings.append(
        EstimatorWarning(
            code=WarningCode.GEOFENCE_COVERAGE_MISSING,
            message=(
                f"A geofence file is configured and holds "
                f"{len(context.geofences)} zone(s), but none lies within "
                f"{margin_m / 1000.0:.1f} km of the route. The file describes "
                "somewhere else, so the clearance check evaluated no airspace "
                "for this operating area. Re-fetch geofences for the area "
                "actually being flown before trusting this PASS."
            ),
            leg_index=None,
            route_item_index=None,
            route_item_id=None,
        )
    )


def _warn_for_obstacles_outside_route_envelope(
    context: EstimationContext, obstacles: list[Obstacle]
) -> None:
    """Warn when every loaded obstacle sits beyond any distance the route reaches.

    The counterpart of the zero-feature guard: `0 violations across 1
    obstacle(s)` reads as proven-clear whether that obstacle is the mast beside
    the corridor or one 15 000 km away, so the count alone cannot be the test.
    """

    envelope = _route_relevance_envelope(context)
    if envelope is None:
        return
    clearance_m = context.mission.constraints.min_obstacle_clearance_m or 0.0
    buffer_m = EVIDENCE_RELEVANCE_BUFFER_M
    widest_margin_m = buffer_m
    for obstacle in obstacles:
        # An obstacle is capable of conflicting out to its own keep-out width,
        # so that width sets a floor on the envelope. Inert while the buffer is
        # 100 km, and deliberately kept so lowering the buffer cannot silently
        # make the envelope narrower than something that can actually conflict.
        margin_m = max(
            clearance_m + obstacle.radius_m + obstacle.uncertainty_m, buffer_m
        )
        widest_margin_m = max(widest_margin_m, margin_m)
        if _any_coordinate_within_envelope(
            context, envelope, margin_m, _obstacle_coordinates(obstacle)
        ):
            return
    context.warnings.append(
        EstimatorWarning(
            code=WarningCode.OBSTACLE_COVERAGE_MISSING,
            message=(
                f"An obstacle file is configured and holds {len(obstacles)} "
                f"obstacle(s), but none lies within "
                f"{widest_margin_m / 1000.0:.1f} km of the route. The file "
                "describes somewhere else, so the clearance check evaluated no "
                "vertical structure for this operating area. Re-fetch obstacles "
                "for the area actually being flown before trusting this PASS."
            ),
            leg_index=None,
            route_item_index=None,
            route_item_id=None,
        )
    )


def _obstacle_coordinates(obstacle: Obstacle) -> Iterable[tuple[float, float]]:
    geometry = obstacle.geometry
    if geometry.polygon is not None:
        return [(point.lat, point.lon) for point in geometry.polygon.exterior]
    return [(point.lat, point.lon) for point in geometry.points]


def _warn_for_vacuous_obstacle_evidence(context: EstimationContext) -> None:
    """Refuse to let an empty, far-away or zero-width obstacle check read as clear.

    An obstacle provider that yields nothing, obstacles that all sit outside any
    distance the route can reach, or obstacles whose whole keep-out volume is
    zero wide, produce `is_feasible=True` and satisfy the checklist's
    obstacle-evidence gate while proving nothing about masts, towers or power
    lines on the route.
    """

    provider = context.obstacle_provider
    if provider is None:
        # A terrain-clearance constraint alone still builds an obstacle estimate,
        # so the gate is satisfied with checked_obstacle_count == 0. Declaring a
        # clearance minimum and consulting no obstacle database at all is a
        # weaker claim than an empty file, not a stronger one.
        if context.mission.constraints.min_obstacle_clearance_m is not None:
            context.warnings.append(
                EstimatorWarning(
                    code=WarningCode.OBSTACLE_ZERO_FEATURES,
                    message=(
                        "constraints.min_obstacle_clearance_m is set but no "
                        "obstacle source is configured, so the clearance check "
                        "evaluated no vertical structure. Set "
                        "assets.obstacles_file before trusting this PASS."
                    ),
                    leg_index=None,
                    route_item_index=None,
                    route_item_id=None,
                )
            )
        return
    obstacles = list(provider.obstacles())
    if not obstacles:
        context.warnings.append(
            EstimatorWarning(
                code=WarningCode.OBSTACLE_ZERO_FEATURES,
                message=(
                    "An obstacle file is configured but contains zero obstacles; "
                    "the clearance check evaluated no vertical structure. Verify "
                    "the fetch produced real coverage before trusting this PASS."
                ),
                leg_index=None,
                route_item_index=None,
                route_item_id=None,
            )
        )
        return
    _warn_for_obstacles_outside_route_envelope(context, obstacles)
    clearance_m = context.mission.constraints.min_obstacle_clearance_m or 0.0
    if clearance_m > 0.0:
        return
    if all(
        (obstacle.radius_m + obstacle.uncertainty_m) <= 0.0 for obstacle in obstacles
    ):
        context.warnings.append(
            EstimatorWarning(
                code=WarningCode.OBSTACLE_KEEP_OUT_NOT_CONFIGURED,
                message=(
                    "Every obstacle has zero radius and zero uncertainty and "
                    "constraints.min_obstacle_clearance_m is unset, so the "
                    "keep-out volume has no width and only an exact overflight "
                    "could be detected. Set min_obstacle_clearance_m."
                ),
                leg_index=None,
                route_item_index=None,
                route_item_id=None,
            )
        )


def _check_energy_model_calibration(context: EstimationContext) -> bool:
    """Warn when the vehicle's power coefficients have no stated provenance.

    Returns whether the energy model earned runtime calibration credit, which is
    what makes the per-mission coverage question worth asking at all: a vehicle
    that already raises ENERGY_MODEL_UNCALIBRATED is not additionally told which
    coefficients the fit missed, because none of them are fitted evidence.

    Three outcomes, because "has a provenance" and "has evidence" are different
    questions:

    * ``log_calibrated`` is silent only when runtime trace verification matches
      the serialized evidence, current energy values, and required coefficient
      coverage.
    * ``log_calibrated`` with no matching runtime proof, or whose evidence does
      not cover the required coefficients, raises ENERGY_MODEL_UNCALIBRATED.
      The schema guarantees only that the serialized evidence exists; a vehicle
      file can carry a hand-written block.
    * ``manufacturer_derived`` raises ENERGY_MODEL_CALIBRATION_SELF_DECLARED. It
      is an operator attestation that the numbers came from published data — a
      documented and legitimate workflow (docs/cli.md), but an assertion, not a
      measurement. Silence made it the cheapest way past every rule above: one
      line, no artifact. The code is waivable, so the workflow survives; it just
      has to be acknowledged in accepted_warning_codes, which leaves the
      attestation on the record instead of in nobody's memory.
    """
    status = context.vehicle.calibration_status
    if status is CalibrationStatus.LOG_CALIBRATED:
        mismatch = _verified_calibration_mismatch(context)
        if mismatch is not None:
            context.warnings.append(
                EstimatorWarning(
                    code=WarningCode.ENERGY_MODEL_UNCALIBRATED,
                    message=(
                        "vehicle.calibration_status is log_calibrated, but this "
                        "run has no matching runtime proof reproduced from the "
                        f"source traces ({mismatch}). A serialized status or "
                        "energy_calibration block is only a claim. Supply the "
                        "calibration profile together with every source trace, "
                        "or use manufacturer_derived for published coefficients."
                    ),
                    leg_index=None,
                    route_item_index=None,
                    route_item_id=None,
                )
            )
            return False
        return _check_energy_calibration_coverage(context)
    if status is CalibrationStatus.MANUFACTURER_DERIVED:
        context.warnings.append(
            EstimatorWarning(
                code=WarningCode.ENERGY_MODEL_CALIBRATION_SELF_DECLARED,
                message=(
                    "vehicle.calibration_status is manufacturer_derived, which "
                    "attests that the power coefficients come from published "
                    "data; nothing in this run checks that against observed "
                    "flight. Accept the code to record the attestation, or fit "
                    "a calibration profile from a real flight trace "
                    "(bvlos-sim calibrate), then pass the profile with "
                    "--calibration and its traces with --calibration-traces."
                ),
                leg_index=None,
                route_item_index=None,
                route_item_id=None,
            )
        )
        return False
    declared = str(status) if status is not None else "not declared"
    context.warnings.append(
        EstimatorWarning(
            code=WarningCode.ENERGY_MODEL_UNCALIBRATED,
            message=(
                f"vehicle.calibration_status is {declared}, so every energy "
                "figure below rests on unvalidated coefficients. Fit a "
                "calibration profile from a real flight trace "
                "(bvlos-sim calibrate), then pass the profile with --calibration "
                "and its traces with --calibration-traces, or set "
                "calibration_status to manufacturer_derived once the values "
                "come from published data."
            ),
            leg_index=None,
            route_item_index=None,
            route_item_id=None,
        )
    )
    return False


def _verified_calibration_mismatch(context: EstimationContext) -> str | None:
    """Explain why the runtime refit proof does not describe this vehicle."""
    verification = context.verified_calibration
    evidence = context.vehicle.energy_calibration
    if verification is None:
        return "source traces were not verified"
    if evidence is None:  # pragma: no cover - VehicleProfile forbids this pairing
        return "energy_calibration is absent"
    if verification.base_vehicle_id != context.vehicle.vehicle_id:
        return "the verified base vehicle id differs"
    if verification.calibration_id != evidence.calibration_id:
        return "the verified calibration id differs"
    if (
        verification.calibration_dataset_version
        != evidence.calibration_dataset_version
    ):
        return "the verified dataset id differs"
    if sorted(set(verification.source_trace_ids)) != evidence.source_trace_ids:
        return "the verified source trace ids differ"
    verified_names = [name for name, _value in verification.fitted_energy_values]
    if verified_names != evidence.fitted_energy_parameters:
        return "the verified fitted-energy parameter set differs"
    for parameter, fitted_value in verification.fitted_energy_values:
        if getattr(context.vehicle.energy, parameter.value) != fitted_value:
            return f"vehicle.energy.{parameter.value} differs from the verified fit"
    return None


def _check_energy_calibration_coverage(context: EstimationContext) -> bool:
    """Raise the uncalibrated warning when the fit misses a required coefficient.

    Returns whether the fit earns runtime calibration credit.
    """
    evidence = context.vehicle.energy_calibration
    if evidence is None:  # pragma: no cover - VehicleProfile forbids this pairing
        return False
    gap = energy_calibration_gap(set(evidence.fitted_energy_parameters))
    if not gap:
        return True
    missing = ", ".join(parameter.value for parameter in gap)
    context.warnings.append(
        EstimatorWarning(
            code=WarningCode.ENERGY_MODEL_UNCALIBRATED,
            message=(
                f"vehicle.energy_calibration fits {len(evidence.fitted_energy_parameters)} "
                f"energy coefficient(s) but not {missing}, which every mission "
                "bills against, so the energy figures below still rest on "
                "unvalidated coefficients. Fit a profile from a trace that "
                "covers the missing phase."
            ),
            leg_index=None,
            route_item_index=None,
            route_item_id=None,
        )
    )
    return False


#: Which fitted coefficient a resolved phase power came out of. The estimator
#: names its power sources by vehicle field path; the calibration schema names
#: them by field. Same four numbers, two vocabularies.
_ENERGY_PARAMETER_BY_POWER_SOURCE: dict[EnergyPowerSource, CalibratedParameterName] = {
    EnergyPowerSource.CRUISE_POWER: CalibratedParameterName.CRUISE_POWER_W,
    EnergyPowerSource.HOVER_POWER: CalibratedParameterName.HOVER_POWER_W,
    EnergyPowerSource.CLIMB_POWER: CalibratedParameterName.CLIMB_POWER_W,
    EnergyPowerSource.DESCENT_POWER: CalibratedParameterName.DESCENT_POWER_W,
}


def _check_energy_calibration_covers_mission(
    context: EstimationContext,
    energy: EnergyEstimate,
) -> None:
    """Name the coefficients this mission bills against that the fit never touched.

    A verified profile clears ENERGY_MODEL_UNCALIBRATED for the *vehicle*: its
    energy model was fitted from observed flight. It says nothing about whether
    the phases this particular route flies were among the ones fitted. Fitting
    cruise alone used to silence the warning for every other coefficient,
    including ones no trace ever touched and this mission spends real energy on:
    with the shipped reference mission, the genuine fitted cruise, real traces,
    and hover_power_w and descent_power_w edited down to 1.0 W, the run printed
    ``Status: GO`` with no warnings at all and 9.93 Wh against the honest
    profile's 24.92 Wh.

    The code is waivable, so a partly-fitted profile still gets to fly — it just
    has to be acknowledged in accepted_warning_codes, which puts the operator's
    judgement of the gap on the record rather than in nobody's memory. The
    shipped reference mission is itself in this position and acknowledges it.
    """
    evidence = context.vehicle.energy_calibration
    if evidence is None:  # pragma: no cover - VehicleProfile forbids this pairing
        return
    consumed = _consumed_energy_parameters(context, energy)
    gap = energy_calibration_coverage_gap(
        set(evidence.fitted_energy_parameters),
        consumed,
    )
    if not gap:
        return
    # Name the declared value beside each unfitted coefficient. Acknowledging
    # this code is a per-code judgement, so a mission that legitimately accepts
    # an unfitted descent power also accepts whatever number the vehicle file
    # puts there — a fabricated 1 W reads exactly like an honest 900 W once the
    # waiver is in place. The waiver cannot be scoped to a value, so the value
    # goes in the message, where a reviewer reading the artifact will see it.
    missing = ", ".join(
        f"{parameter.value}={_declared_energy_value(context, parameter)}"
        for parameter in gap
    )
    context.warnings.append(
        EstimatorWarning(
            code=WarningCode.ENERGY_MODEL_PARTIALLY_CALIBRATED,
            message=(
                "vehicle.energy_calibration was verified against its source "
                f"traces, but it does not fit {missing}, which this mission "
                "bills energy against. Those phases are still costed at the "
                "declared value shown, so the energy and reserve figures "
                "below are only partly backed by observed flight. Fit a profile "
                "from a trace covering the missing phase, or accept the code to "
                "record that judgement."
            ),
            leg_index=None,
            route_item_index=None,
            route_item_id=None,
        )
    )


def _declared_energy_value(
    context: EstimationContext,
    parameter: CalibratedParameterName,
) -> str:
    """The number the vehicle file declares for an unfitted coefficient."""
    value = getattr(context.vehicle.energy, parameter.value, None)
    return "undeclared" if value is None else f"{value:g} W"


def _consumed_energy_parameters(
    context: EstimationContext,
    energy: EnergyEstimate,
) -> set[CalibratedParameterName]:
    """Energy coefficients this mission's reported figures actually depend on.

    Taken from the estimator's own resolution rather than re-derived, so the two
    cannot drift: every leg records the power source ``_resolve_leg_power``
    settled on, fallbacks included, so a hover-capable descent with no
    descent_power_w reports hover_power_w — the coefficient really billed.

    ``EnergyLegEstimate.power_source`` does undercount. ``_resolve_leg_energy``
    costs a mixed leg's vertical and horizontal shares separately and then
    reports only the vertical source, so the horizontal share is invisible here.
    What it hides is always exactly ``cruise_power_w``, because the horizontal
    share has no other resolver, and cruise is in
    REQUIRED_ENERGY_CALIBRATION_PARAMETERS already: a fit missing it never gets
    this far. Seeding the set with the required coefficients therefore closes the
    undercount completely rather than papering over it.

    The route legs are not the whole bill. The RTH reserve timeline is computed
    for every mission and gates the GO, and its terminal vertical phase climbs or
    descends to the planned home altitude whether or not any route leg does, on
    the same fallback ladder — see ``_contingency_energy_parameters``.

    Known boundary: divert paths to landing zones bill the same way but against
    landing-zone altitudes, which may be undeclared and resolved from terrain at
    the sampled point, so they cannot be derived here. They can only add a
    coefficient the route and the RTH miss when a zone sits *above* the aircraft
    while home sits below it and no leg climbs, since every other case is a
    descent this already names.
    """
    consumed = {
        _ENERGY_PARAMETER_BY_POWER_SOURCE[leg.power_source] for leg in energy.legs
    }
    consumed |= set(REQUIRED_ENERGY_CALIBRATION_PARAMETERS)
    consumed |= _contingency_energy_parameters(context)
    return consumed


def _contingency_energy_parameters(
    context: EstimationContext,
) -> set[CalibratedParameterName]:
    """Coefficients the return-to-home reserve gate bills that no leg need touch.

    ``_build_rth_reserve_timeline`` estimates an RTH from the end of every leg,
    and ``_emergency_vertical_energy`` bills the descent or climb onto the
    planned home altitude — the phase ``descent_power_fallback_w`` exists for,
    where the shipped reference profile once understated worst-case RTH energy by
    37%. A level route with a home below it consumes a descent coefficient and no
    leg records one.

    The ladder is the resolvers' own, asserted against descent_power_fallback_w
    in the tests so the two cannot drift apart silently.
    """
    energy_model = context.vehicle.energy
    home_altitude_amsl_m = context.mission.planned_home.altitude_amsl_m
    consumed: set[CalibratedParameterName] = set()
    for leg in context.route_legs:
        vertical_delta_m = home_altitude_amsl_m - leg.end_alt_amsl_m
        if isclose(vertical_delta_m, 0.0):
            continue
        if vertical_delta_m > 0.0:
            consumed.add(
                CalibratedParameterName.CLIMB_POWER_W
                if energy_model.climb_power_w is not None
                else CalibratedParameterName.CRUISE_POWER_W
            )
        elif energy_model.descent_power_w is not None:
            consumed.add(CalibratedParameterName.DESCENT_POWER_W)
        elif context.capabilities.hover:
            consumed.add(CalibratedParameterName.HOVER_POWER_W)
        else:
            consumed.add(CalibratedParameterName.CRUISE_POWER_W)
    return consumed


def _check_max_wind(context: EstimationContext) -> None:
    """Emit a warning for each leg where measured wind exceeds vehicle max_wind_mps.

    When the field is undeclared but wind was actually evaluated, the aircraft's
    own wind envelope is unverifiable rather than satisfied. Staying silent there
    let an operator delete one optional line from the vehicle file and achieve
    exactly what ``accepted_warning_codes`` refuses to allow for
    ``MAX_WIND_EXCEEDED``, so the undeclared case blocks the GO too.
    """
    max_wind = context.vehicle.performance.max_wind_mps
    if max_wind is None:
        if any(leg.wind_speed_mps is not None for leg in context.route_legs):
            context.warnings.append(
                EstimatorWarning(
                    code=WarningCode.VEHICLE_WIND_ENVELOPE_UNDECLARED,
                    message=(
                        "Wind was evaluated for this mission, but "
                        "vehicle.performance.max_wind_mps is undeclared, so the "
                        "aircraft's wind envelope cannot be checked. Declare it to "
                        "make the limit verifiable."
                    ),
                )
            )
        return
    for leg in context.route_legs:
        if leg.wind_speed_mps is not None and leg.wind_speed_mps > max_wind:
            context.warnings.append(
                EstimatorWarning(
                    code=WarningCode.MAX_WIND_EXCEEDED,
                    message=(
                        f"Wind speed {leg.wind_speed_mps:.1f} m/s exceeds "
                        f"vehicle.performance.max_wind_mps ({max_wind:.1f} m/s). "
                        "The estimator does not enforce this limit; review feasibility."
                    ),
                    leg_index=leg.leg_index,
                    route_item_index=leg.route_item_index,
                    route_item_id=leg.route_item_id,
                )
            )


def _check_failsafe_thresholds(
    context: EstimationContext,
    energy: EnergyEstimate | None,
) -> None:
    """Emit warnings when predicted reserve at landing violates failsafe thresholds."""
    if energy is None or context.vehicle.failsafe is None:
        return
    reserve_pct = energy.reserve_at_landing_percent
    failsafe = context.vehicle.failsafe
    if (
        failsafe.low_battery_abort_percent is not None
        and reserve_pct < failsafe.low_battery_abort_percent
    ):
        context.warnings.append(
            EstimatorWarning(
                code=WarningCode.RESERVE_BELOW_FAILSAFE_ABORT_THRESHOLD,
                message=(
                    f"Predicted reserve at landing ({reserve_pct:.1f}%) is below "
                    f"vehicle failsafe abort threshold "
                    f"({failsafe.low_battery_abort_percent:.1f}%). "
                    "The autopilot may trigger an emergency landing before completing the route."
                ),
                leg_index=None,
                route_item_index=None,
                route_item_id=None,
            )
        )
    elif (
        failsafe.low_battery_warn_percent is not None
        and reserve_pct < failsafe.low_battery_warn_percent
    ):
        context.warnings.append(
            EstimatorWarning(
                code=WarningCode.RESERVE_BELOW_FAILSAFE_WARN_THRESHOLD,
                message=(
                    f"Predicted reserve at landing ({reserve_pct:.1f}%) is below "
                    f"vehicle failsafe low-battery warning threshold "
                    f"({failsafe.low_battery_warn_percent:.1f}%)."
                ),
                leg_index=None,
                route_item_index=None,
                route_item_id=None,
            )
        )


def _check_route_structure(context: EstimationContext) -> None:
    """Warn when route items appear after RTL, which produces misleading results."""
    from bvlos_sim.schemas.mission import MissionAction  # local to avoid circular at module load

    rtl_index: int | None = None
    for i, item in enumerate(context.mission.route):
        if item.action == MissionAction.RTL:
            rtl_index = i
            break
    if rtl_index is not None and rtl_index < len(context.mission.route) - 1:
        trailing = [
            item.action.value for item in context.mission.route[rtl_index + 1 :]
        ]
        context.warnings.append(
            EstimatorWarning(
                code=WarningCode.ROUTE_ACTIONS_AFTER_RTL,
                message=(
                    f"RTL appears at route index {rtl_index} but is not the last item. "
                    f"Actions after RTL ({trailing}) are estimated but operationally unreachable."
                ),
                leg_index=None,
                route_item_index=rtl_index,
                route_item_id=context.mission.route[rtl_index].id,
            )
        )


def estimate_mission_distance_time(
    mission: MissionPlan,
    vehicle: VehicleProfile,
    *,
    options: EstimationOptions | None = None,
    wind_provider: WindProvider | None = None,
    terrain_provider: TerrainProvider | None = None,
    population_provider: GridPopulationProvider | None = None,
    obstacle_provider: ObstacleProvider | None = None,
    geofences: Sequence[GeofenceZone] | None = None,
    landing_zones: Sequence[LandingZone] | None = None,
    lz_unavailability: list[frozenset[str]] | None = None,
) -> MissionEstimate:
    context = build_estimation_context(
        mission,
        vehicle,
        options=options,
        wind_provider=wind_provider,
        terrain_provider=terrain_provider,
        population_provider=population_provider,
        obstacle_provider=obstacle_provider,
        geofences=geofences,
        landing_zones=landing_zones,
    )
    return run_estimation(context, lz_unavailability=lz_unavailability)


def try_estimate_mission_distance_time(
    mission: MissionPlan,
    vehicle: VehicleProfile,
    *,
    options: EstimationOptions | None = None,
    wind_provider: WindProvider | None = None,
    terrain_provider: TerrainProvider | None = None,
    population_provider: GridPopulationProvider | None = None,
    obstacle_provider: ObstacleProvider | None = None,
    geofences: Sequence[GeofenceZone] | None = None,
    landing_zones: Sequence[LandingZone] | None = None,
    lz_unavailability: list[frozenset[str]] | None = None,
) -> MissionEstimate:
    """Run the estimator and return a result without raising on infeasibility.

    Unlike ``estimate_mission_distance_time``, this function catches
    ``EstimatorError`` and converts it into a ``MissionEstimate`` with
    ``status=INFEASIBLE`` or ``status=ERROR`` and partial leg data.
    Callers must inspect ``result.status`` before using the result — a
    returned estimate is not guaranteed to represent a feasible mission.
    """
    try:
        return estimate_mission_distance_time(
            mission,
            vehicle,
            options=options,
            wind_provider=wind_provider,
            terrain_provider=terrain_provider,
            population_provider=population_provider,
            obstacle_provider=obstacle_provider,
            geofences=geofences,
            landing_zones=landing_zones,
            lz_unavailability=lz_unavailability,
        )
    except EstimatorError as exc:
        totals = sum_totals(exc.partial_legs)
        return MissionEstimate(
            status=(
                EstimateStatus.INFEASIBLE
                if exc.failure.kind == FailureKind.INFEASIBLE
                else EstimateStatus.ERROR
            ),
            total_horizontal_distance_m=totals.horizontal_distance_m,
            total_vertical_distance_m=totals.vertical_distance_m,
            total_path_distance_m=totals.path_distance_m,
            total_time_s=totals.time_s,
            totals_are_partial=exc.totals_are_partial,
            legs=exc.partial_legs,
            energy=exc.energy,
            rth_is_feasible=_rth_is_feasible(
                exc.energy,
                exc.resource,
                vehicle=vehicle,
                route_legs=exc.partial_legs,
                isa_temperature_offset_c=mission_isa_temperature_offset_c(mission),
            ),
            resource=exc.resource,
            link=exc.link,
            geofence=exc.geofence,
            landing_zone=exc.landing_zone,
            obstacle=exc.obstacle,
            weather=exc.weather,
            ground_risk=None,
            warnings=exc.warnings,
            failure=exc.failure,
            metadata=exc.metadata,
        )
