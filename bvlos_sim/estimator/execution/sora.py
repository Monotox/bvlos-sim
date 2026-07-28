"""SORA pre-assessment orchestration.

Combines the SORA 2.5 Ground Risk Class with the initial/residual Air Risk Class
and SAIL determination. Ground mitigation declarations fail closed until Annex B
criteria can be evaluated: they earn no GRC credit and are recorded in the
assessment as ``credit_rejected_pending_annex_b``. Tactical air-risk mitigations
are represented as TMPR requirements and never lower residual ARC.
"""

from collections.abc import Sequence
import inspect
import math

from pyproj import Geod, Transformer
from shapely.geometry import LineString, Point
from shapely.geometry.base import BaseGeometry
from shapely.ops import transform as transform_geometry

from bvlos_sim.estimator.core.enums import GeofenceKind, LegPhase
from bvlos_sim.estimator.core.geofence import GeofenceZone
from bvlos_sim.estimator.core.results import LegEstimate, MissionEstimate
from bvlos_sim.estimator.environment.population import PopulationEvidence
from bvlos_sim.estimator.environment.terrain import TerrainProvider
from bvlos_sim.estimator.execution.air_risk import (
    AirRiskAssessment,
    compute_air_risk,
    initial_air_risk_class,
)
from bvlos_sim.estimator.execution.containment import derive_containment_requirement
from bvlos_sim.estimator.execution.geofence import (
    zone_active_for_interval,
    zone_overlaps_altitude_band,
)
from bvlos_sim.estimator.execution.ground_risk import apply_grc_mitigations
from bvlos_sim.estimator.execution.sail import applicable_osos, determine_sail
from bvlos_sim.estimator.execution.spatial import polygon_set_to_shapely
from bvlos_sim.estimator.execution.spatial_sampling import (
    SpatialSample,
    SpatialSamplingError,
    route_leg_samples,
)
from bvlos_sim.schemas.mission import IcaoAirspaceClass, MissionPlan
from bvlos_sim.schemas.sora import (
    DEFAULT_SORA_VERSION,
    AirRiskClass,
    GrcMitigationCredit,
    GroundRiskFootprint,
    Sail,
    PopulationEvidenceSummary,
    SoraAdvisory,
    SoraAdvisoryCode,
    SoraAssessment,
    TacticalMitigationRequirement,
)
from bvlos_sim.schemas.vehicle import VehicleProfile

_ICAO_AIRSPACE_CLASS_LABELS = frozenset(
    airspace_class.value for airspace_class in IcaoAirspaceClass
)
_AIR_RISK_RANK = {
    AirRiskClass.A: 0,
    AirRiskClass.B: 1,
    AirRiskClass.C: 2,
    AirRiskClass.D: 3,
}
_METRIC_INTERSECTION_TOLERANCE_M = 1e-6


def build_sora_assessment(
    mission: MissionPlan,
    vehicle: VehicleProfile,
    estimate: MissionEstimate,
    *,
    population_evidence: PopulationEvidence | None,
    terrain_provider: TerrainProvider | None,
    geofences: Sequence[GeofenceZone] | None = None,
) -> SoraAssessment:
    """Assemble the SORA pre-assessment from estimator outputs and airspace."""
    advisories: list[SoraAdvisory] = []
    mitigations = mission.sora
    sora_version = (
        mitigations.version if mitigations is not None else DEFAULT_SORA_VERSION
    )
    footprint = _validated_ground_risk_footprint(
        mission,
        estimate,
        terrain_provider=terrain_provider,
        loiter_orbit_radius_m=vehicle.performance.turn_radius_m,
    )
    population_summary = _validated_population_evidence(mission, population_evidence)
    advisories.append(
        _validate_airspace_class_evidence(
            mission,
            vehicle,
            estimate,
            footprint=footprint,
            geofences=geofences,
        )
    )

    intrinsic_grc, final_grc, grc_credits = _ground_risk(
        estimate, mitigations, sora_version, advisories
    )

    air_risk = _air_risk(mission, mitigations, sora_version, advisories)
    initial_arc = air_risk.initial_arc if air_risk is not None else None
    residual_arc = air_risk.residual_arc if air_risk is not None else None

    intrinsic_sail = _sail_or_none(intrinsic_grc, initial_arc)
    sail = _sail_or_none(final_grc, residual_arc)
    osos = []
    if sail is None and final_grc is not None and final_grc > 7:
        advisories.append(
            SoraAdvisory(
                code=SoraAdvisoryCode.OPERATION_OUTSIDE_SPECIFIC_CATEGORY,
                message=(
                    "Final GRC exceeds 7; the operation falls outside the "
                    "specific category and requires the certified category."
                ),
            )
        )
    elif sail is not None:
        osos = applicable_osos(sail)

    if mission.airspace is None:
        raise AssertionError("validated SORA assessment unexpectedly lacks airspace")

    aircraft_mass_kg = (
        vehicle.mass.operating_mass_kg
        if vehicle.mass.operating_mass_kg is not None
        else vehicle.mass.max_takeoff_kg
    )
    containment = derive_containment_requirement(
        aircraft_mass_kg=aircraft_mass_kg,
        characteristic_dimension_m=vehicle.characteristic_dimension_m,
        max_speed_mps=vehicle.performance.max_speed_mps,
        sail=sail,
        footprint=footprint,
        evidence=(
            mitigations.containment_evidence if mitigations is not None else None
        ),
    )
    advisories.append(
        SoraAdvisory(
            code=SoraAdvisoryCode.CONTAINMENT_COMPLIANCE_NOT_ASSESSED,
            message=(
                "Step 8 operational limits and required robustness were derived, "
                "but Annex E containment compliance was not assessed."
            ),
        )
    )
    if not containment.within_specific_category_method_scope:
        advisories.append(
            SoraAdvisory(
                code=SoraAdvisoryCode.CONTAINMENT_OUT_OF_SCOPE,
                message=(
                    "The Step 8 result is outside the SORA 2.5 specific-category "
                    "containment tables for the declared operation."
                ),
            )
        )
    if osos:
        advisories.append(
            SoraAdvisory(
                code=SoraAdvisoryCode.OSO_COMPLIANCE_NOT_ASSESSED,
                message=(
                    "Table 14 identifies applicable OSO robustness only; OSO "
                    "compliance and supporting evidence were not assessed."
                ),
            )
        )

    within_specific_category_method_scope = (
        sail is not None and containment.within_specific_category_method_scope
    )

    if sail is None:
        category_outcome = "certified"
    elif containment.within_specific_category_method_scope:
        category_outcome = "specific"
    else:
        category_outcome = "specific_method_out_of_scope"

    return SoraAssessment(
        mission_id=mission.mission_id,
        sora_version=sora_version,
        characteristic_dimension_m=vehicle.characteristic_dimension_m,
        max_speed_mps=vehicle.performance.max_speed_mps,
        aircraft_mass_kg=aircraft_mass_kg,
        ground_risk_footprint=footprint,
        population_evidence=population_summary,
        population_numerical_dilation_m=(
            estimate.ground_risk.population_numerical_dilation_m
            if estimate.ground_risk is not None
            else 0.0
        ),
        intrinsic_grc=intrinsic_grc,
        final_grc=final_grc,
        ground_risk_mitigations=grc_credits,
        operational_and_contingency_volume_assessment_reference=(
            mission.airspace.operational_and_contingency_volume_assessment_reference
        ),
        worst_case_arc_declared=mission.airspace.worst_case_arc_declared,
        initial_air_risk_class=initial_arc,
        air_risk_class=residual_arc,
        air_risk_rationale=(air_risk.rationale if air_risk is not None else None),
        strategic_mitigation_applied=(
            air_risk.strategic_mitigation_applied if air_risk is not None else False
        ),
        tactical_mitigation_requirement=_tactical_requirement(air_risk),
        intrinsic_sail=intrinsic_sail,
        sail=sail,
        category_outcome=category_outcome,
        containment_requirement=containment,
        applicable_osos=osos,
        within_specific_category_method_scope=(within_specific_category_method_scope),
        advisories=advisories,
    )


def _validated_population_evidence(
    mission: MissionPlan,
    evidence: PopulationEvidence | None,
) -> PopulationEvidenceSummary:
    if evidence is None:
        raise ValueError(
            "the sora command requires a population-grid.v2 asset with "
            "conservative-cell values, source/resolution provenance, validity "
            "dates, and a transient-population assessment"
        )
    departure = mission.departure_time
    if departure is None:
        raise ValueError(
            "mission.departure_time is required to verify SORA population-evidence "
            "validity"
        )
    if departure.tzinfo is None or departure.utcoffset() is None:
        raise ValueError("mission.departure_time must include a UTC offset")
    if not evidence.valid_from <= departure <= evidence.valid_until:
        raise ValueError(
            "mission.departure_time falls outside the population evidence validity "
            "interval"
        )
    return PopulationEvidenceSummary(
        source=evidence.source,
        population_year=evidence.population_year,
        native_resolution_m=evidence.native_resolution_m,
        effective_resolution_m=evidence.effective_resolution_m,
        value_semantics=evidence.value_semantics,
        authority_assessment_reference=evidence.authority_assessment_reference,
        valid_from=evidence.valid_from,
        valid_until=evidence.valid_until,
        transient_population_assessment_reference=(
            evidence.transient_population_assessment_reference
        ),
        operational_footprint_assemblies_present=(
            evidence.operational_footprint_assemblies_present
        ),
    )


def validate_ground_risk_footprint(
    mission: MissionPlan,
    estimate: MissionEstimate,
    *,
    terrain_provider: TerrainProvider | None,
    loiter_orbit_radius_m: float | None = None,
) -> GroundRiskFootprint:
    """Public seam over the SORA footprint invariants.

    The estimate path gates a `GO` on the same declared footprint the `sora`
    command assesses, so both must judge it by one set of rules. Raises
    ``ValueError`` describing the first invariant the footprint fails.

    ``loiter_orbit_radius_m`` is ``vehicle.performance.turn_radius_m``. A
    fixed-wing loiter dwell is stored as a zero-displacement leg at the orbit
    centre, so without the radius the terrain under the ring the aircraft
    actually flies cannot be reached. A caller that has no vehicle to hand may
    omit it; the check then refuses a route containing such an orbit rather
    than measuring the height above the centre point.
    """
    return _validated_ground_risk_footprint(
        mission,
        estimate,
        terrain_provider=terrain_provider,
        loiter_orbit_radius_m=loiter_orbit_radius_m,
    )


def _validated_ground_risk_footprint(
    mission: MissionPlan,
    estimate: MissionEstimate,
    *,
    terrain_provider: TerrainProvider | None,
    loiter_orbit_radius_m: float | None = None,
) -> GroundRiskFootprint:
    if mission.sora is None or mission.sora.ground_risk_footprint is None:
        raise ValueError(
            "SORA 2.5 requires an explicit assessed ground_risk_footprint "
            "covering the operational/contingency volume plus Ground Risk Buffer; "
            "centerline-only population output is diagnostic and cannot be used."
        )
    footprint = mission.sora.ground_risk_footprint
    # SORA 2.5 section 2.2.4(d) (p.23): "The footprint of the operational volume
    # plus the ground risk buffer is the area used to determine the Ground Risk
    # Class". That whole footprint -- not the track under it -- is the ground the
    # aircraft can reach, so it is the ground the height driving the 1:1 buffer
    # has to be measured above.
    resolved_route_max_agl_m = _conservative_route_max_agl_m(
        estimate,
        terrain_provider=terrain_provider,
        corridor_half_width_m=footprint.total_buffer_m,
        loiter_orbit_radius_m=loiter_orbit_radius_m,
    )
    required_maximum_height_agl_m = (
        resolved_route_max_agl_m + footprint.vertical_contingency_margin_m
    )
    if footprint.maximum_height_agl_m < required_maximum_height_agl_m:
        raise ValueError(
            "ground-risk footprint maximum_height_agl_m must cover the resolved "
            "route maximum AGL over the declared "
            f"{footprint.total_buffer_m:.3f} m footprint corridor plus "
            "vertical_contingency_margin_m "
            f"({required_maximum_height_agl_m:.3f} m required)"
        )
    if (
        mission.airspace is not None
        and mission.airspace.max_altitude_agl_m < footprint.maximum_height_agl_m
    ):
        raise ValueError(
            "airspace.max_altitude_agl_m must cover the declared ground-risk "
            "footprint maximum_height_agl_m"
        )
    if footprint.ground_risk_buffer_m < footprint.maximum_height_agl_m:
        raise ValueError(
            "initial_1_to_1 ground_risk_buffer_m must be at least the declared "
            "maximum_height_agl_m, which is checked against the lowest terrain "
            "anywhere inside the declared footprint corridor"
        )
    if (
        estimate.ground_risk is not None
        and estimate.ground_risk.population_assessment_buffer_m
        != footprint.total_buffer_m
    ):
        raise ValueError(
            "ground-risk estimate was not computed over the declared SORA footprint"
        )
    return footprint


def _accepts_corridor_half_width(method: object) -> bool:
    """Report whether a terrain query can be asked for a corridor at all.

    A provider written against the older segment-only Protocol answers for the
    centreline whatever it is asked. Passing it a corridor width would raise
    ``TypeError`` deep inside the loop, or -- worse, if it took ``**kwargs`` --
    be swallowed. Deciding up front lets the caller refuse the assessment with
    a reason instead of silently validating a footprint against a line.
    """

    try:
        signature = inspect.signature(method)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    parameter = signature.parameters.get("corridor_half_width_m")
    return parameter is not None and parameter.kind in {
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    }


def _leg_footprint_coordinates(
    leg: LegEstimate,
    *,
    geod: Geod,
    loiter_orbit_radius_m: float | None,
) -> tuple[tuple[float, float], ...]:
    """Return the (lon, lat) ground track this leg has to be measured over.

    A materialized leg already stores its own path. A fixed-wing loiter dwell
    does not: it is stored as a zero-displacement leg at the orbit *centre*
    carrying the flown arc length, so the start/end fallback collapses it to a
    point the aircraft never overflies and never asks about the ground under
    the ring at ``turn_radius_m``. ``route_leg_samples`` is the sampler that
    already reconstructs that ring for the airspace-class check in this module,
    and it is reused here rather than re-derived, so the two checks cannot
    disagree about where the aircraft goes.

    Sampling one leg at a time keeps every other leg's terrain queries exactly
    as they were: only the loiter dwells change.
    """

    if leg.path_coordinates is not None:
        return leg.path_coordinates
    if leg.phase == LegPhase.LOITER_DWELL:
        try:
            samples = route_leg_samples(
                (leg,),
                geod=geod,
                max_segment_length_m=None,
                loiter_orbit_radius_m=loiter_orbit_radius_m,
            )[0]
        except SpatialSamplingError as exc:
            raise ValueError(
                "the declared ground-risk footprint cannot be checked against "
                f"the terrain under the loiter the route flies: {exc}"
            ) from exc
        return tuple((sample.lon, sample.lat) for sample in samples)
    return (
        (leg.start_lon, leg.start_lat),
        (leg.end_lon, leg.end_lat),
    )


def _conservative_route_max_agl_m(
    estimate: MissionEstimate,
    *,
    terrain_provider: TerrainProvider | None,
    corridor_half_width_m: float = 0.0,
    loiter_orbit_radius_m: float | None = None,
) -> float:
    """Return the maximum height AGL over the terrain beneath the footprint.

    ``corridor_half_width_m`` is the lateral half-width of the assessed
    footprint. The caller passes the declared operational-volume margin plus
    Ground Risk Buffer, because SORA 2.5 section 2.2.4(d) (p.23) makes "the
    footprint of the operational volume plus the ground risk buffer" the area
    the ground risk is determined over, and section 2.2.4(b) expects a UA that
    leaves the contingency volume to "end its flight within the ground risk
    buffer". Terrain that falls away inside that footprint is ground the
    aircraft reaches, so the height above it is the height the 1:1 buffer
    (section 4.2.3, p.36) has to cover.

    The default of zero keeps the old segment-only behaviour for callers that
    genuinely want a centreline figure; it is not what the SORA footprint check
    uses. Where the widened corridor leaves terrain coverage the provider
    returns ``None`` and this raises, rather than falling back to the
    centreline: an unproven footprint is not a validated one.

    ``loiter_orbit_radius_m`` is ``vehicle.performance.turn_radius_m``, needed
    to reconstruct a fixed-wing loiter's orbit ring. Omitting it refuses a
    route containing such an orbit for the same reason: the ground under the
    ring is ground the aircraft overflies, and the orbit centre does not prove
    anything about it.
    """

    if terrain_provider is None:
        raise ValueError(
            "the sora command requires terrain coverage to verify the declared "
            "maximum height AGL"
        )
    minimum_method = getattr(
        terrain_provider,
        "conservative_min_elevation_along_segment",
        None,
    )
    if not callable(minimum_method):
        raise ValueError(
            "the configured terrain provider cannot prove conservative minimum "
            "elevation along route segments"
        )
    if not _accepts_corridor_half_width(minimum_method):
        raise ValueError(
            "the configured terrain provider cannot prove conservative minimum "
            "elevation over a corridor, so the declared ground-risk footprint "
            "cannot be checked against the terrain beside the route"
        )
    geod = Geod(ellps="WGS84")
    maximum_agl_m = float("-inf")
    for leg in estimate.legs:
        # path_coordinates are stored (lon, lat); every fallback keeps that
        # order so the unpacking below cannot transpose a materialized turn arc
        # or a reconstructed loiter orbit.
        coordinates = _leg_footprint_coordinates(
            leg,
            geod=geod,
            loiter_orbit_radius_m=loiter_orbit_radius_m,
        )
        if len(coordinates) == 1:
            coordinates = (coordinates[0], coordinates[0])
        leg_max_altitude_m = max(leg.start_alt_amsl_m, leg.end_alt_amsl_m)
        for start, end in zip(coordinates, coordinates[1:]):
            start_lon, start_lat = start
            end_lon, end_lat = end
            terrain_min_m = minimum_method(
                start_lat,
                start_lon,
                end_lat,
                end_lon,
                geod=geod,
                corridor_half_width_m=corridor_half_width_m,
            )
            if (
                terrain_min_m is None
                or isinstance(terrain_min_m, bool)
                or not isinstance(terrain_min_m, int | float)
                or not math.isfinite(float(terrain_min_m))
            ):
                raise ValueError(
                    "terrain coverage cannot prove maximum AGL over the declared "
                    f"{corridor_half_width_m:.3f} m footprint corridor around the "
                    "full route"
                )
            maximum_agl_m = max(
                maximum_agl_m,
                leg_max_altitude_m - float(terrain_min_m),
            )
    if maximum_agl_m == float("-inf"):
        raise ValueError("the sora command requires at least one resolved route leg")
    return maximum_agl_m


def _ground_risk(
    estimate: MissionEstimate,
    mitigations,
    sora_version: str,
    advisories: list[SoraAdvisory],
) -> tuple[int | None, int | None, list[GrcMitigationCredit]]:
    ground_risk = estimate.ground_risk
    if ground_risk is None:
        raise ValueError(
            "Ground Risk Class was not computed; provide complete population "
            "coverage and vehicle characteristic dimension / maximum speed."
        )
    if ground_risk.sora_version != sora_version:
        raise ValueError(
            "ground-risk estimate and requested SORA assessment use different "
            "methodology versions"
        )

    intrinsic_grc = ground_risk.mission_igrc
    declared = mitigations.ground_risk_mitigations if mitigations is not None else None
    result = apply_grc_mitigations(
        intrinsic_grc,
        declared,
        sora_version=sora_version,
    )
    advisories.extend(result.advisories)
    return intrinsic_grc, result.final_grc, result.credits


def _validate_airspace_class_evidence(
    mission: MissionPlan,
    vehicle: VehicleProfile,
    estimate: MissionEstimate,
    *,
    footprint: GroundRiskFootprint,
    geofences: Sequence[GeofenceZone] | None,
) -> SoraAdvisory:
    """Reject only class evidence that implies a higher initial ARC.

    The geofence fetch workflow intentionally retains keep-out airspace only.
    Different ICAO letters are not themselves contradictions: SORA 2.5 permits
    multiple environments and some letters map to the same AEC/ARC row. A label
    refutes the mission's declared worst case only when, under the same other
    airspace descriptors, it produces a higher initial ARC and the zone carries
    explicit vertical and temporal scope that overlaps the flight. Unbounded or
    timeless static records remain advisory because their relevance is unknown.

    Neither a matching/lower-risk label nor the absence of a label proves that
    the declaration is exclusive, complete, or current, so every successful
    result records the limitation as an advisory.
    """

    if mission.airspace is None:
        raise ValueError("Airspace descriptor is required for a SORA 2.5 assessment.")
    declared_class = mission.airspace.airspace_class.value
    if not geofences:
        return SoraAdvisory(
            code=SoraAdvisoryCode.AIRSPACE_CLASS_EVIDENCE_INCOMPLETE,
            message=(
                "No geofence airspace-class evidence was loaded. The single "
                f"declared Class {declared_class} remains operator evidence; "
                "airspace exclusivity, completeness, aerodrome environment, "
                "dynamic restrictions, and currency were not verified."
            ),
        )

    classified_zones: list[tuple[GeofenceZone, str, BaseGeometry]] = []
    for zone in geofences:
        if zone.kind is not GeofenceKind.FORBIDDEN or zone.airspace_class is None:
            continue
        label = zone.airspace_class.strip().upper()
        # Restricted/prohibited/danger labels describe a special-use area, not
        # an ICAO class. They remain useful keep-out evidence but cannot be
        # compared to mission.airspace.class.
        if label not in _ICAO_AIRSPACE_CLASS_LABELS:
            continue
        geometry = polygon_set_to_shapely(zone.geometry.polygons)
        if geometry.is_empty or not geometry.is_valid:
            raise ValueError(
                f"geofence zone {zone.id!r} has invalid geometry and cannot be "
                "used as airspace-class evidence"
            )
        classified_zones.append((zone, label, geometry))

    geod = Geod(ellps="WGS84")
    try:
        sampled_legs = route_leg_samples(
            estimate.legs,
            geod=geod,
            max_segment_length_m=None,
            hazard_footprint_m=footprint.operational_volume_margin_m,
            loiter_orbit_radius_m=vehicle.performance.turn_radius_m,
        )
    except SpatialSamplingError as exc:
        raise ValueError(
            "airspace-class evidence cannot be checked over the full modeled "
            f"route footprint: {exc}"
        ) from exc

    declared_arc, _ = initial_air_risk_class(mission.airspace)
    observations: set[tuple[str, str, AirRiskClass]] = set()
    unresolved_scope: set[tuple[str, str, AirRiskClass]] = set()
    higher_risk: set[tuple[str, str, AirRiskClass]] = set()
    elapsed_start_s = 0.0
    for leg, samples in zip(estimate.legs, sampled_legs, strict=True):
        elapsed_end_s = elapsed_start_s + leg.time_s
        if not samples:
            raise ValueError(
                "airspace-class evidence cannot be checked because a modeled "
                "route leg produced no spatial samples"
            )
        altitude_low_m = min(sample.altitude_amsl_m for sample in samples)
        altitude_high_m = (
            max(sample.altitude_amsl_m for sample in samples)
            + footprint.vertical_contingency_margin_m
        )
        for zone, label, geometry in classified_zones:
            if not zone_active_for_interval(
                zone,
                departure_time=mission.departure_time,
                elapsed_start_s=elapsed_start_s,
                elapsed_end_s=elapsed_end_s,
            ):
                continue
            if not zone_overlaps_altitude_band(
                zone,
                low_m=altitude_low_m,
                high_m=altitude_high_m,
            ):
                continue
            if not _zone_intersects_sampled_corridor(
                geometry,
                samples,
                half_width_m=footprint.operational_volume_margin_m,
                geod=geod,
            ):
                continue
            observed_airspace = mission.airspace.model_copy(
                update={"airspace_class": IcaoAirspaceClass(label)}
            )
            observed_arc, _ = initial_air_risk_class(observed_airspace)
            observation = (zone.id, label, observed_arc)
            observations.add(observation)
            scope_is_explicit = (
                zone.floor_m is not None
                and zone.ceiling_m is not None
                and (
                    zone.active_from is not None
                    or zone.active_until is not None
                    or zone.recurrence is not None
                )
            )
            if not scope_is_explicit:
                unresolved_scope.add(observation)
            elif _AIR_RISK_RANK[observed_arc] > _AIR_RISK_RANK[declared_arc]:
                higher_risk.add(observation)
        elapsed_start_s = elapsed_end_s

    if higher_risk:
        details = ", ".join(
            f"{zone_id!r}=Class {label} (ARC-{arc.value.lower()})"
            for zone_id, label, arc in sorted(higher_risk)
        )
        raise ValueError(
            f"mission.airspace.class declares Class {declared_class} with "
            f"initial ARC-{declared_arc.value.lower()}, but loaded geofence "
            f"metadata records {details} intersecting the modeled "
            "operational/contingency corridor within explicit altitude and time "
            "bounds. The observed environment implies greater air risk than the "
            "declared worst case."
        )

    observed_summary = (
        ", ".join(
            f"{zone_id!r}=Class {label} (ARC-{arc.value.lower()})"
            for zone_id, label, arc in sorted(observations)
        )
        if observations
        else "none"
    )
    unresolved_summary = (
        ", ".join(
            f"{zone_id!r}=Class {label}"
            for zone_id, label, _arc in sorted(unresolved_scope)
        )
        if unresolved_scope
        else "none"
    )
    return SoraAdvisory(
        code=SoraAdvisoryCode.AIRSPACE_CLASS_EVIDENCE_INCOMPLETE,
        message=(
            "Loaded geofence class labels were checked for contradictions within "
            "the modeled operational/contingency corridor; relevant labels: "
            f"{observed_summary}. Labels whose altitude/time scope is not "
            f"explicit: {unresolved_summary}. Different class letters that map "
            "to an equal or lower initial ARC are not contradictions. The asset "
            "contains keep-out airspace only, and "
            "SORA 2.5 permits multiple classifications across the volume, so a "
            "match or absence does not verify the declaration's exclusivity, "
            "completeness, aerodrome environment, dynamic restrictions, or currency."
        ),
    )


def _zone_intersects_sampled_corridor(
    geometry: BaseGeometry,
    samples: Sequence[SpatialSample],
    *,
    half_width_m: float,
    geod: Geod,
) -> bool:
    """Return whether a zone intersects a metric corridor around route samples."""

    coordinates = [(sample.lon, sample.lat) for sample in samples]
    if len(coordinates) == 1:
        return _zone_distance_to_segment_m(
            geometry,
            coordinates[0],
            coordinates[0],
            geod=geod,
        ) <= half_width_m + _METRIC_INTERSECTION_TOLERANCE_M
    return any(
        _zone_distance_to_segment_m(geometry, start, end, geod=geod)
        <= half_width_m + _METRIC_INTERSECTION_TOLERANCE_M
        for start, end in zip(coordinates, coordinates[1:])
    )


def _zone_distance_to_segment_m(
    geometry: BaseGeometry,
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    geod: Geod,
) -> float:
    """Measure a zone-to-segment distance in a local azimuthal metric frame."""

    start_lon, start_lat = start
    end_lon, end_lat = end
    forward_azimuth_deg, _, distance_m = geod.inv(
        start_lon,
        start_lat,
        end_lon,
        end_lat,
    )
    distance_m = abs(float(distance_m))
    if distance_m == 0.0:
        centre_lon, centre_lat = start_lon, start_lat
        route_geometry: BaseGeometry = Point(start_lon, start_lat)
    else:
        centre_lon, centre_lat, _ = geod.fwd(
            start_lon,
            start_lat,
            forward_azimuth_deg,
            distance_m / 2.0,
        )
        route_geometry = LineString([start, end])
    local_crs = (
        f"+proj=aeqd +lat_0={centre_lat:.12f} +lon_0={centre_lon:.12f} "
        "+datum=WGS84 +units=m +no_defs"
    )
    to_metres = Transformer.from_crs(
        "EPSG:4326",
        local_crs,
        always_xy=True,
    )
    metric_zone = transform_geometry(to_metres.transform, geometry)
    metric_route = transform_geometry(to_metres.transform, route_geometry)
    distance = float(metric_zone.distance(metric_route))
    if not math.isfinite(distance):
        raise ValueError(
            "airspace-class evidence cannot be projected into the route's local "
            "metric frame"
        )
    return distance


def _air_risk(
    mission: MissionPlan,
    mitigations,
    sora_version: str,
    advisories: list[SoraAdvisory],
) -> AirRiskAssessment | None:
    if mission.airspace is None:
        raise ValueError("Airspace descriptor is required for a SORA 2.5 assessment.")
    tactical = (
        mitigations.air_risk.tactical_mitigation if mitigations is not None else None
    )
    return compute_air_risk(
        mission.airspace,
        tactical=tactical,
        sora_version=sora_version,
    )


def _tactical_requirement(
    air_risk: AirRiskAssessment | None,
) -> TacticalMitigationRequirement | None:
    if air_risk is None:
        return None
    return TacticalMitigationRequirement(
        required_robustness=air_risk.tmpr_required_robustness,
    )


def _sail_or_none(grc: int | None, arc: AirRiskClass | None) -> Sail | None:
    if grc is None or arc is None:
        return None
    return determine_sail(grc, arc)


__all__ = [
    "build_sora_assessment",
]
