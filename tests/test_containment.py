import pytest
from pydantic import ValidationError

from bvlos_sim.estimator.execution.containment import (
    _TABLE_COLUMNS,
    _TABLE_REQUIREMENTS,
    _assembly_is_covered,
    adjacent_area_outer_limit_m,
    derive_containment_requirement,
)
from bvlos_sim.schemas.sora import (
    AdjacentAreaContainmentEvidence,
    ContainmentMethod,
    ContainmentRequirement,
    ContainmentRobustness,
    GroundRiskFootprint,
    OutdoorAssemblyCategory,
    OutdoorAssemblyOperationalLimit,
    PopulationDensityOperationalLimit,
    Sail,
)


def _footprint(*, ground_risk_buffer_m: float = 300.0) -> GroundRiskFootprint:
    return GroundRiskFootprint(
        operational_volume_margin_m=30.0,
        ground_risk_buffer_m=ground_risk_buffer_m,
        vertical_contingency_margin_m=10.0,
        maximum_height_agl_m=130.0,
        derivation="Test footprint assessment",
    )


def _evidence(
    *,
    density: float = 12.0,
    assembly: OutdoorAssemblyCategory = OutdoorAssemblyCategory.BELOW_40000,
    sheltering: bool = False,
    revalidation_reference: str | None = "TEST-GRC-RECHECK",
) -> AdjacentAreaContainmentEvidence:
    return AdjacentAreaContainmentEvidence(
        assessment_reference="TEST-CONTAINMENT",
        average_population_density_ppl_km2=density,
        largest_outdoor_assembly=assembly,
        sheltering_applicable=sheltering,
        ground_risk_buffer_revalidation_reference=revalidation_reference,
    )


@pytest.mark.parametrize(
    ("speed_mps", "expected_m"),
    [(1.0, 5_000.0), (100.0, 18_000.0), (300.0, 35_000.0)],
)
def test_adjacent_area_uses_three_minute_distance_clamped_to_5_35_km(
    speed_mps: float,
    expected_m: float,
) -> None:
    assert adjacent_area_outer_limit_m(speed_mps) == expected_m


def test_sub_250g_requires_low_containment_without_dimension_or_evidence() -> None:
    requirement = derive_containment_requirement(
        aircraft_mass_kg=0.249999,
        characteristic_dimension_m=None,
        max_speed_mps=25.0,
        sail=Sail.II,
        footprint=_footprint(),
        evidence=None,
    )
    assert requirement.method == ContainmentMethod.SUB_250G
    assert requirement.required_robustness == ContainmentRobustness.LOW
    assert requirement.adjacent_area_assessment_required is False


def test_exactly_250g_requires_adjacent_area_evidence() -> None:
    with pytest.raises(ValueError, match="at least 250 g"):
        derive_containment_requirement(
            aircraft_mass_kg=0.25,
            characteristic_dimension_m=1.0,
            max_speed_mps=24.0,
            sail=Sail.II,
            footprint=_footprint(),
            evidence=None,
        )


def test_grb_equal_to_adjacent_limit_skips_adjacent_assessment() -> None:
    requirement = derive_containment_requirement(
        aircraft_mass_kg=1.0,
        characteristic_dimension_m=1.0,
        max_speed_mps=25.0,
        sail=Sail.II,
        footprint=_footprint(ground_risk_buffer_m=5_000.0),
        evidence=None,
    )
    assert requirement.method == ContainmentMethod.GRB_COVERS_ADJACENT_AREA
    assert requirement.adjacent_area_assessment_required is False


@pytest.mark.parametrize(
    ("speed_mps", "dimension_m", "sheltering", "expected_table"),
    [
        (24.999, 1.0, True, 8),
        (25.0, 1.0, True, 9),
        (34.999, 3.0, False, 10),
        (35.0, 3.0, False, 11),
        (74.999, 8.0, False, 11),
        (75.0, 8.0, False, 12),
        (124.999, 20.0, False, 12),
        (125.0, 20.0, False, 13),
        (199.999, 39.999, False, 13),
    ],
)
def test_speed_dimension_boundaries_select_conservative_next_table(
    speed_mps: float,
    dimension_m: float,
    sheltering: bool,
    expected_table: int,
) -> None:
    requirement = derive_containment_requirement(
        aircraft_mass_kg=10.0,
        characteristic_dimension_m=dimension_m,
        max_speed_mps=speed_mps,
        sail=Sail.VI,
        footprint=_footprint(),
        evidence=_evidence(sheltering=sheltering),
    )
    assert requirement.selected_table == expected_table


@pytest.mark.parametrize(("speed_mps", "dimension_m"), [(200.0, 39.0), (199.0, 40.0)])
def test_aircraft_outside_table_13_is_out_of_scope(
    speed_mps: float,
    dimension_m: float,
) -> None:
    requirement = derive_containment_requirement(
        aircraft_mass_kg=10.0,
        characteristic_dimension_m=dimension_m,
        max_speed_mps=speed_mps,
        sail=Sail.VI,
        footprint=_footprint(),
        evidence=_evidence(),
    )
    assert requirement.required_robustness == ContainmentRobustness.OUT_OF_SCOPE
    assert requirement.within_specific_category_method_scope is False


def test_exact_density_threshold_uses_next_higher_risk_column() -> None:
    below = derive_containment_requirement(
        aircraft_mass_kg=2.0,
        characteristic_dimension_m=3.0,
        max_speed_mps=34.0,
        sail=Sail.I,
        footprint=_footprint(),
        evidence=_evidence(density=499.999, revalidation_reference=None),
    )
    at = derive_containment_requirement(
        aircraft_mass_kg=2.0,
        characteristic_dimension_m=3.0,
        max_speed_mps=34.0,
        sail=Sail.I,
        footprint=_footprint(),
        evidence=_evidence(density=500.0),
    )
    assert below.required_robustness == ContainmentRobustness.LOW
    assert at.required_robustness == ContainmentRobustness.MEDIUM


def test_assembly_assessment_becomes_inapplicable_only_above_one_km_grb() -> None:
    with pytest.raises(ValueError, match="must not be 'not_applicable'"):
        derive_containment_requirement(
            aircraft_mass_kg=2.0,
            characteristic_dimension_m=3.0,
            max_speed_mps=34.0,
            sail=Sail.VI,
            footprint=_footprint(ground_risk_buffer_m=1_000.0),
            evidence=_evidence(assembly=OutdoorAssemblyCategory.NOT_APPLICABLE),
        )
    requirement = derive_containment_requirement(
        aircraft_mass_kg=2.0,
        characteristic_dimension_m=3.0,
        max_speed_mps=34.0,
        sail=Sail.VI,
        footprint=_footprint(ground_risk_buffer_m=1_000.1),
        evidence=_evidence(assembly=OutdoorAssemblyCategory.NOT_APPLICABLE),
    )
    assert (
        requirement.outdoor_assembly_operational_limit
        == OutdoorAssemblyOperationalLimit.NOT_APPLICABLE
    )


def test_medium_or_high_containment_requires_grb_revalidation_reference() -> None:
    with pytest.raises(ValueError, match="ground_risk_buffer_revalidation_reference"):
        derive_containment_requirement(
            aircraft_mass_kg=2.0,
            characteristic_dimension_m=3.0,
            max_speed_mps=34.0,
            sail=Sail.I,
            footprint=_footprint(),
            evidence=_evidence(density=500.0, revalidation_reference=None),
        )


def test_containment_output_rejects_contradictory_scope_artifact() -> None:
    with pytest.raises(ValidationError, match="method-scope flag"):
        ContainmentRequirement(
            method=ContainmentMethod.SUB_250G,
            adjacent_area_outer_limit_m=5_000.0,
            adjacent_area_assessment_required=False,
            population_density_operational_limit=(
                PopulationDensityOperationalLimit.NOT_REQUIRED
            ),
            outdoor_assembly_operational_limit=(
                OutdoorAssemblyOperationalLimit.NOT_REQUIRED
            ),
            required_robustness=ContainmentRobustness.LOW,
            within_specific_category_method_scope=False,
        )


# --- adjacent-area coverage boundary --------------------------------------
#
# Mutation testing showed the adjacent-area limit could be scaled to 0.9x at
# the coverage test with the whole suite still green: the only test of that
# branch used a Ground Risk Buffer sitting exactly on a clamped 5 km limit, so
# nothing constrained the predicate from the permissive side. These tests use
# an unclamped limit and move the buffer across it by 0.1%, because claiming
# the buffer already covers the adjacent area is what excuses the operation
# from assessing that area at all.

_UNCLAMPED_SPEED_MPS = 30.0


@pytest.mark.parametrize(
    ("buffer_factor", "expected_method"),
    [
        (0.999, ContainmentMethod.TABLES_8_TO_13),
        (1.0, ContainmentMethod.GRB_COVERS_ADJACENT_AREA),
        (1.001, ContainmentMethod.GRB_COVERS_ADJACENT_AREA),
    ],
)
def test_adjacent_area_coverage_boundary(
    buffer_factor: float, expected_method: ContainmentMethod
) -> None:
    """A buffer 0.1% short of the limit does not cover the adjacent area.

    A limit quietly scaled down (0.9x) would let a buffer that stops 500 m
    short of the three-minute flyaway distance skip the adjacent-area
    assessment entirely.
    """
    limit_m = adjacent_area_outer_limit_m(_UNCLAMPED_SPEED_MPS)
    assert 5_000.0 < limit_m < 35_000.0, "the limit must not be clamped"

    requirement = derive_containment_requirement(
        aircraft_mass_kg=10.0,
        characteristic_dimension_m=3.0,
        max_speed_mps=_UNCLAMPED_SPEED_MPS,
        sail=Sail.II,
        footprint=_footprint(ground_risk_buffer_m=limit_m * buffer_factor),
        # Above a 1 km buffer the assembly limit is no longer applicable.
        evidence=_evidence(assembly=OutdoorAssemblyCategory.NOT_APPLICABLE),
    )

    assert requirement.method == expected_method
    covered = expected_method is ContainmentMethod.GRB_COVERS_ADJACENT_AREA
    assert requirement.adjacent_area_assessment_required is not covered


def test_population_limit_is_the_loosest_column_earning_the_same_robustness() -> None:
    """Right-to-left column scanning over-committed the operator.

    SORA 2.5 §4.8.4 (p.52) makes the population limit an operator commitment
    that "ha[s] to be adhered to when planning the operational volume", and the
    spec's own worked example -- SAIL III, 2.5 m UA at 30 m/s, sheltering
    applicable, assessed average density between 1k and 4k people/km^2 --
    documents "should not exceed 50,000 people/km^2". Scanning right to left
    filed below_5000_ppl_km2 instead: the same low containment requirement, but
    bound to the tightest limit the assessed density happened to clear, with no
    margin.
    """

    requirement = derive_containment_requirement(
        aircraft_mass_kg=12.0,
        characteristic_dimension_m=2.5,
        max_speed_mps=30.0,
        sail=Sail.III,
        footprint=_footprint(),
        evidence=_evidence(density=4_000.0, sheltering=True),
    )

    assert requirement.selected_table == 9
    assert requirement.required_robustness is ContainmentRobustness.LOW
    assert (
        requirement.population_density_operational_limit
        is PopulationDensityOperationalLimit.BELOW_50000
    )
    assert (
        requirement.outdoor_assembly_operational_limit
        is OutdoorAssemblyOperationalLimit.BELOW_40000
    )


def test_a_tighter_limit_is_still_filed_when_it_is_the_one_that_earns_the_credit() -> (
    None
):
    """Loosening must stop where the robustness requirement would rise.

    At SAIL I the same table demands medium containment at the <50,000 column
    and low only at <5,000, so the tighter limit is the one that has to be
    filed.
    """

    requirement = derive_containment_requirement(
        aircraft_mass_kg=12.0,
        characteristic_dimension_m=2.5,
        max_speed_mps=30.0,
        sail=Sail.I,
        footprint=_footprint(),
        evidence=_evidence(density=4_000.0, sheltering=True),
    )

    assert requirement.selected_table == 9
    assert requirement.required_robustness is ContainmentRobustness.LOW
    assert (
        requirement.population_density_operational_limit
        is PopulationDensityOperationalLimit.BELOW_5000
    )


def test_loosening_the_column_never_lowers_the_required_robustness() -> None:
    """The selection may only change which limit is filed, never the burden."""

    for sail in Sail:
        for density in (12.0, 400.0, 4_000.0, 40_000.0):
            evidence = _evidence(density=density, sheltering=True)
            requirement = derive_containment_requirement(
                aircraft_mass_kg=12.0,
                characteristic_dimension_m=2.5,
                max_speed_mps=30.0,
                sail=sail,
                footprint=_footprint(),
                evidence=evidence,
            )
            tightest = _select_column_right_to_left(
                requirement.selected_table, evidence
            )
            assert requirement.required_robustness is _TABLE_REQUIREMENTS[
                requirement.selected_table
            ][sail][tightest]


def _select_column_right_to_left(table: int, evidence) -> int:
    """The pre-fix selection, kept here only to compare robustness against it."""

    for index in range(len(_TABLE_COLUMNS[table]) - 1, -1, -1):
        column = _TABLE_COLUMNS[table][index]
        if (
            column.population_upper_exclusive is None
            or evidence.average_population_density_ppl_km2
            < column.population_upper_exclusive
        ) and _assembly_is_covered(
            evidence.largest_outdoor_assembly, column.assembly_limit
        ):
            return index
    raise AssertionError("unreachable")
