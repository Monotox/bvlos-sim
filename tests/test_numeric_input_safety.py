import json
import math
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from bvlos_sim.adapters.assets.geofence_geojson import (
    GeofenceLoadError,
    load_geofences,
)
from bvlos_sim.adapters.assets.landing_zone_geojson import (
    LandingZoneLoadError,
    load_landing_zones,
)
from bvlos_sim.adapters.assets.obstacle_geojson import (
    ObstacleLoadError,
    load_obstacles,
)
from bvlos_sim.adapters.assets.population_grid import (
    PopulationGridLoadError,
    load_population_grid,
)
from bvlos_sim.adapters.io import InputLoadError, read_and_parse_document
from bvlos_sim.estimator.core.geofence import GeofenceZone
from bvlos_sim.schemas.mission import MissionPlan
from bvlos_sim.schemas.sora import GroundRiskFootprint
from bvlos_sim.schemas.vehicle import VehicleProfile
from tests.helpers import make_mission_payload, make_vehicle_payload

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("section", "field", "invalid"),
    [
        ("energy", "battery_capacity_wh", math.inf),
        ("energy", "battery_capacity_wh", math.nan),
        ("energy", "battery_capacity_wh", True),
        ("performance", "max_speed_mps", True),
        ("mass", "max_takeoff_kg", True),
    ],
)
def test_vehicle_rejects_nonfinite_and_boolean_safety_numbers(
    section: str,
    field: str,
    invalid: object,
) -> None:
    payload = make_vehicle_payload()
    payload[section][field] = invalid
    with pytest.raises(ValidationError, match=field):
        VehicleProfile.model_validate(payload)


@pytest.mark.parametrize(
    ("path", "invalid"),
    [
        (("planned_home", "lat"), True),
        (("planned_home", "altitude_amsl_m"), False),
        (("route", 0, "altitude_m"), True),
        (("constraints", "max_wind_mps"), True),
    ],
)
def test_mission_rejects_boolean_numeric_fields(
    path: tuple[object, ...],
    invalid: object,
) -> None:
    payload = make_mission_payload()
    target: object = payload
    for key in path[:-1]:
        target = target[key]  # type: ignore[index]
    target[path[-1]] = invalid  # type: ignore[index]
    with pytest.raises(ValidationError):
        MissionPlan.model_validate(payload)


def test_sora_footprint_rejects_boolean_distances() -> None:
    with pytest.raises(ValidationError, match="operational_volume_margin_m"):
        GroundRiskFootprint(
            operational_volume_margin_m=True,
            ground_risk_buffer_m=130.0,
            vertical_contingency_margin_m=10.0,
            maximum_height_agl_m=130.0,
            derivation="Test footprint",
        )


@pytest.mark.parametrize("invalid", [True, False, math.inf, math.nan])
def test_population_grid_rejects_boolean_or_nonfinite_cells(
    tmp_path: Path,
    invalid: object,
) -> None:
    path = tmp_path / "population.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "origin_lat": 52.0,
                "origin_lon": 4.0,
                "step_lat_deg": 0.01,
                "step_lon_deg": 0.01,
                "density_ppl_km2": [[0.0, invalid], [0.0, 0.0]],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(PopulationGridLoadError, match="density_ppl_km2"):
        load_population_grid(path)


def _geofence_feature(ceiling: object) -> dict:
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "id": "zone",
                "properties": {
                    "kind": "forbidden",
                    "floor_m": 0.0,
                    "ceiling_m": ceiling,
                },
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [[4.0, 52.0], [4.01, 52.0], [4.01, 52.01], [4.0, 52.01], [4.0, 52.0]]
                    ],
                },
            }
        ],
    }


@pytest.mark.parametrize("bound", ["NaN", "Infinity", "-Infinity"])
def test_geofence_rejects_nonfinite_altitude_bounds(tmp_path: Path, bound: str) -> None:
    """A non-finite bound used to disarm the zone instead of failing.

    Every altitude comparison against NaN is False, so the zone loaded, the
    ordering validator passed it, and the activity test then read it as
    inactive at every altitude: a forbidden zone straddling the route stopped
    producing ROUTE_ENTERS_FORBIDDEN_ZONE and the mission went from INFEASIBLE
    to FEASIBLE on one edited property.
    """
    path = tmp_path / "geofences.geojson"
    # json.dumps emits bare NaN/Infinity, which is what a real producer writes.
    path.write_text(
        json.dumps(_geofence_feature(0.0)).replace("0.0}", f"{bound}}}"),
        encoding="utf-8",
    )

    with pytest.raises(GeofenceLoadError, match="finite"):
        load_geofences(path)


@pytest.mark.parametrize("bound", [math.nan, math.inf, -math.inf])
def test_geofence_zone_model_rejects_nonfinite_bounds(bound: float) -> None:
    """The domain model holds the invariant too, not only the GeoJSON adapter."""
    with pytest.raises(ValidationError, match="finite"):
        GeofenceZone.model_validate(
            {
                "id": "zone",
                "kind": "forbidden",
                "geometry": {
                    "polygons": [
                        {
                            "exterior": [
                                {"lat": 52.0, "lon": 4.0},
                                {"lat": 52.0, "lon": 4.01},
                                {"lat": 52.01, "lon": 4.01},
                                {"lat": 52.0, "lon": 4.0},
                            ]
                        }
                    ]
                },
                "ceiling_m": bound,
            }
        )


def _zone_payload(**bounds: float) -> dict:
    return {
        "id": "zone",
        "kind": "forbidden",
        "geometry": {
            "polygons": [
                {
                    "exterior": [
                        {"lat": 52.0, "lon": 4.0},
                        {"lat": 52.0, "lon": 4.01},
                        {"lat": 52.01, "lon": 4.01},
                        {"lat": 52.0, "lon": 4.0},
                    ]
                }
            ]
        },
        **bounds,
    }


@pytest.mark.parametrize(
    ("bounds", "offender"),
    [
        ({"floor_m": 999999.0}, "floor_m"),
        ({"floor_m": 45000.0}, "floor_m"),
        ({"ceiling_m": 99900.0}, "ceiling_m"),
        ({"floor_m": -9999.0, "ceiling_m": 300.0}, "floor_m"),
    ],
)
def test_geofence_rejects_finite_but_implausible_altitude_bounds(
    bounds: dict[str, float], offender: str
) -> None:
    """Finite was necessary and not sufficient; the range closes the same hole.

    A forbidden zone directly over the route with ``floor_m: 999999`` — the
    "unlimited" sentinel AIXM and openAIP records carry, and the shape a ft/m
    mix-up takes — read as inactive at every altitude, exactly as a NaN bound
    once did: the mission came back FEASIBLE with zero warnings and a GO
    checklist. ``45000`` is FL450 recorded in feet and read as metres;
    ``99900`` is FL999, the other common "unlimited" encoding.
    """
    with pytest.raises(ValidationError, match=offender):
        GeofenceZone.model_validate(_zone_payload(**bounds))


@pytest.mark.parametrize(
    "bounds",
    [
        {"floor_m": 0.0, "ceiling_m": 300.0},
        # The lowest exposed land on Earth, and FL600 — the range's own edges.
        {"floor_m": -430.0, "ceiling_m": 120.0},
        {"floor_m": 3000.0, "ceiling_m": 18288.0},
    ],
)
def test_geofence_accepts_the_altitudes_a_real_zone_declares(
    bounds: dict[str, float],
) -> None:
    """The bound must not reject airspace this tool exists to represent."""
    zone = GeofenceZone.model_validate(_zone_payload(**bounds))

    assert zone.floor_m == bounds["floor_m"]
    assert zone.ceiling_m == bounds["ceiling_m"]


def test_geofence_geojson_refuses_a_sentinel_ceiling(tmp_path: Path) -> None:
    """The adapter surfaces it as a load error, like every other schema failure."""
    path = tmp_path / "geofences.geojson"
    path.write_text(json.dumps(_geofence_feature(999999.0)), encoding="utf-8")

    with pytest.raises(GeofenceLoadError, match="schema validation"):
        load_geofences(path)


@pytest.mark.parametrize("suffix", [".yaml", ".json"])
def test_deeply_nested_documents_are_rejected_before_they_crash(
    tmp_path: Path,
    suffix: str,
) -> None:
    """libyaml's parser recurses in C: 50 000 levels took the process down.

    A SIGSEGV produces no envelope, no diagnostic and an exit status outside
    the documented contract, and one hostile asset in a batch destroys every
    other run in the job. Assets arrive from third parties, so depth is bounded
    before the parser sees the document.
    """
    path = tmp_path / f"hostile{suffix}"
    nested = "[" * 60_000 + "]" * 60_000
    path.write_text(
        nested if suffix == ".json" else f"cells: {nested}", encoding="utf-8"
    )

    with pytest.raises(InputLoadError, match="deep"):
        read_and_parse_document(path, input_name="wind_grid")


def test_the_nesting_guard_leaves_real_assets_alone() -> None:
    """The deepest asset this repository ships is far below the limit."""
    repo_root = Path(__file__).resolve().parents[1]
    grid = repo_root / "examples/wind/pipeline_wind_grid.yaml"

    payload, _document = read_and_parse_document(grid, input_name="wind_grid")

    assert "axes" in payload


@pytest.mark.parametrize(
    ("loader", "error_type", "asset"),
    [
        (load_geofences, GeofenceLoadError, "geofence"),
        (load_obstacles, ObstacleLoadError, "obstacle"),
        (load_landing_zones, LandingZoneLoadError, "landing-zone"),
    ],
)
def test_deeply_nested_geojson_assets_are_input_errors_not_crashes(
    tmp_path: Path,
    loader,
    error_type: type[Exception],
    asset: str,
) -> None:
    """The GeoJSON loaders called json.loads bare and skipped the depth guard.

    adapters/io.py bounds nesting before parsing and names "fetched GeoJSON" as
    the motivation, yet the three gated-evidence GeoJSON assets went straight to
    json.loads. json's scanner raises RecursionError rather than crashing, so
    the failure escaped as an unhandled internal error: the CLI exited 13
    INTERNAL_ERROR with code INTERNAL_ERROR instead of the 11 INVALID_INPUT the
    guarded path produces for the identical document.
    """

    path = tmp_path / f"hostile_{asset}.geojson"
    path.write_text("[" * 60_000 + "]" * 60_000, encoding="utf-8")

    with pytest.raises(error_type, match="deep"):
        loader(path)


def test_the_geojson_and_document_guards_agree_on_the_same_bytes(
    tmp_path: Path,
) -> None:
    """One hostile document, one classification: a bad input, never a crash."""

    nested = "[" * 60_000 + "]" * 60_000
    document_path = tmp_path / "hostile.json"
    document_path.write_text(nested, encoding="utf-8")
    geojson_path = tmp_path / "hostile.geojson"
    geojson_path.write_text(nested, encoding="utf-8")

    with pytest.raises(InputLoadError, match="deep"):
        read_and_parse_document(document_path, input_name="wind_grid")
    with pytest.raises(GeofenceLoadError, match="deep"):
        load_geofences(geojson_path)


def test_the_geojson_nesting_guard_leaves_real_assets_alone() -> None:
    """The shipped GeoJSON asset is nowhere near the depth that trips it."""

    repo_root = Path(__file__).resolve().parents[1]
    zones, document = load_landing_zones(
        repo_root / "examples/real_world/assets/landing_zones.geojson"
    )

    assert zones
    assert document.format == "geojson"


@pytest.mark.parametrize(
    ("command", "suffix", "body"),
    [
        ("convert", ".plan", '{{"fileType":"Plan","mission":{nest}}}'),
        ("migrate", ".yaml", "schema_version: mission.v6\nroute: {nest}"),
    ],
)
def test_untrusted_documents_report_depth_as_bad_input(
    tmp_path: Path, command: str, suffix: str, body: str
) -> None:
    """The nesting guard reached the estimator's loaders and nothing else.

    A QGroundControl `.plan` arrives from a third party and a legacy mission
    comes from wherever the operator kept it, but both parsed raw: json's
    scanner raised RecursionError, nothing caught it, and the CLI reported an
    internal error (exit 13) for what is a bad input (exit 11).
    """
    from typer.testing import CliRunner

    from bvlos_sim.adapters.cli import CliExitCode, app

    path = tmp_path / f"hostile{suffix}"
    nest = "[" * 60_000 + "]" * 60_000
    path.write_text(body.format(nest=nest), encoding="utf-8")

    args = [command, str(path)]
    if command == "convert":
        args += ["--vehicle-profile", str(REPO_ROOT / "examples/vehicles/quadplane_v1.yaml")]
        args += ["-o", str(tmp_path / "out.yaml")]
    else:
        args += ["--dry-run"]

    result = CliRunner().invoke(app, args)

    assert result.exit_code == int(CliExitCode.INVALID_INPUT)
