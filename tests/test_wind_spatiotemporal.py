"""Tests for SpatiotemporalWindProvider and wind grid adapter."""

import math
from pathlib import Path

import pytest

from bvlos_sim.estimator import (
    SpatiotemporalWindProvider,
    estimate_mission_distance_time,
)
from bvlos_sim.estimator.environment.wind import (
    _ALTITUDE_BELOW_FLOOR_TOLERANCE_M,
    WindCoverageUnavailable,
    wind_provider_id,
)
from tests.helpers import make_mission, make_vehicle


# --- SpatiotemporalWindProvider ---


def _uniform_values(
    east: float = 2.0, north: float = 0.0
) -> list[list[list[list[list[float]]]]]:
    cell = [east, north]
    lat_row = [cell, cell]
    alt_slice = [lat_row, lat_row]
    time_snapshot = [alt_slice, alt_slice]
    return [time_snapshot, time_snapshot]


def _uniform_provider(
    east: float = 2.0, north: float = 0.0
) -> SpatiotemporalWindProvider:
    """Minimal 2×2×2×2 grid with uniform wind.

    Structure: values[t_idx][alt_idx][lat_idx][lon_idx] = [east, north]
    """
    return SpatiotemporalWindProvider(
        time_s=[0.0, 600.0],
        altitude_m=[0.0, 200.0],
        lat=[52.0, 52.01],
        lon=[4.0, 4.01],
        values=_uniform_values(east, north),
    )


def _provider_kwargs() -> dict[str, object]:
    return {
        "time_s": [0.0, 600.0],
        "altitude_m": [0.0, 200.0],
        "lat": [52.0, 52.01],
        "lon": [4.0, 4.01],
        "values": _uniform_values(),
    }


@pytest.mark.parametrize(
    ("axis", "values"),
    [
        ("time_s", [0.0]),
        ("altitude_m", [200.0, 0.0]),
        ("lat", [52.0, float("nan")]),
        ("lon", [4.0, float("inf")]),
        ("time_s", [False, 600.0]),
    ],
)
def test_constructor_rejects_invalid_axes(axis: str, values: list[float]) -> None:
    kwargs = _provider_kwargs()
    kwargs[axis] = values
    with pytest.raises(ValueError, match="Wind grid axis"):
        SpatiotemporalWindProvider(**kwargs)  # type: ignore[arg-type]


def test_constructor_rejects_out_of_range_coordinates() -> None:
    kwargs = _provider_kwargs()
    kwargs["lat"] = [52.0, 91.0]
    with pytest.raises(ValueError, match="axis 'lat'"):
        SpatiotemporalWindProvider(**kwargs)  # type: ignore[arg-type]


def test_constructor_rejects_mismatched_grid_shape() -> None:
    kwargs = _provider_kwargs()
    kwargs["values"] = []
    with pytest.raises(ValueError, match="must contain 2 entries"):
        SpatiotemporalWindProvider(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("component", [float("nan"), float("inf"), True])
def test_constructor_rejects_invalid_wind_components(component: object) -> None:
    kwargs = _provider_kwargs()
    values = _uniform_values()
    values[0][0][0][0][0] = component  # type: ignore[assignment]
    kwargs["values"] = values
    with pytest.raises(ValueError, match="Wind grid values"):
        SpatiotemporalWindProvider(**kwargs)  # type: ignore[arg-type]


def test_uniform_grid_returns_constant_wind() -> None:
    provider = _uniform_provider(east=3.0, north=-1.0)
    wind = provider.wind_at(52.005, 4.005, 100.0, 300.0)
    assert wind.wind_east_mps == pytest.approx(3.0)
    assert wind.wind_north_mps == pytest.approx(-1.0)


def test_provider_id() -> None:
    provider = _uniform_provider()
    assert provider.provider_id == "spatiotemporal_grid"
    assert wind_provider_id(provider) == "spatiotemporal_grid"


def test_wind_interpolates_across_time() -> None:
    """Wind at time midpoint should interpolate between two time snapshots."""
    # v_t[alt][lat][lon] = [east, north]; 2 alts, 2 lats, 2 lons
    v_t0 = [
        [[[2.0, 0.0], [2.0, 0.0]], [[2.0, 0.0], [2.0, 0.0]]],
        [[[2.0, 0.0], [2.0, 0.0]], [[2.0, 0.0], [2.0, 0.0]]],
    ]
    v_t1 = [
        [[[4.0, 0.0], [4.0, 0.0]], [[4.0, 0.0], [4.0, 0.0]]],
        [[[4.0, 0.0], [4.0, 0.0]], [[4.0, 0.0], [4.0, 0.0]]],
    ]
    provider = SpatiotemporalWindProvider(
        time_s=[0.0, 600.0],
        altitude_m=[0.0, 200.0],
        lat=[52.0, 52.01],
        lon=[4.0, 4.01],
        values=[v_t0, v_t1],
    )
    wind = provider.wind_at(52.005, 4.005, 100.0, 300.0)
    assert wind.wind_east_mps == pytest.approx(3.0)


def test_wind_interpolates_across_altitude() -> None:
    """Wind should interpolate between altitude bands."""
    # v_low/v_high[lat][lon] = [east, north]; 2 lats, 2 lons
    v_low = [[[2.0, 0.0], [2.0, 0.0]], [[2.0, 0.0], [2.0, 0.0]]]
    v_high = [[[4.0, 0.0], [4.0, 0.0]], [[4.0, 0.0], [4.0, 0.0]]]
    provider = SpatiotemporalWindProvider(
        time_s=[0.0, 600.0],
        altitude_m=[0.0, 200.0],
        lat=[52.0, 52.01],
        lon=[4.0, 4.01],
        values=[[v_low, v_high], [v_low, v_high]],
    )
    wind = provider.wind_at(52.005, 4.005, 100.0, 0.0)
    assert wind.wind_east_mps == pytest.approx(3.0)


@pytest.mark.parametrize(
    ("lat", "lon", "altitude_m", "elapsed_s", "axis"),
    [
        (52.005, 4.005, 100.0, -100.0, "time_s"),
        (52.005, 4.005, 100.0, 99999.0, "time_s"),
        (53.0, 4.005, 100.0, 0.0, "lat"),
        (52.005, 5.0, 100.0, 0.0, "lon"),
        (52.005, 4.005, 99999.0, 0.0, "altitude_m"),
    ],
)
def test_wind_outside_the_grid_fails_closed(
    lat: float, lon: float, altitude_m: float, elapsed_s: float, axis: str
) -> None:
    """Clamping answered out-of-coverage queries with the nearest edge value.

    A grid covering Kansas returned wind for a route over the Netherlands, so
    the weather gate passed and the mission reported GO with no warnings.
    Terrain and population already fail closed on the same question, and wind
    is worse than either: energy, transit, divert and RTH all consume it before
    the weather check runs.
    """
    provider = _uniform_provider(east=5.0)

    with pytest.raises(WindCoverageUnavailable) as exc_info:
        provider.wind_at(lat, lon, altitude_m, elapsed_s)

    assert exc_info.value.axis == axis


def test_wind_below_the_altitude_axis_still_clamps() -> None:
    """The one axis that must not fail closed.

    A forecast's lowest band is a height above ground, so takeoff, landing and
    every ground state sit at or under altitude_m[0] by construction. Failing
    closed there would reject every mission that leaves the ground.
    """
    provider = _uniform_provider(east=5.0)

    wind = provider.wind_at(52.005, 4.005, -50.0, 0.0)

    assert wind.wind_east_mps == pytest.approx(5.0)


@pytest.mark.parametrize("depth_m", [0.0, 1.0, 179.9, _ALTITUDE_BELOW_FLOOR_TOLERANCE_M])
def test_wind_within_the_below_floor_tolerance_clamps(depth_m: float) -> None:
    """Everything the clamp's own justification covers stays covered.

    The tolerance is the deepest a ground state inside a fetched box can
    legitimately sit under altitude_m[0]: the axis floor is the highest ground
    in the box plus the 10 m lowest AGL wind level, and fetch_wind refuses a box
    with 170 m or more of relief, so 10 + 170 = 180 m.
    """
    provider = _uniform_provider(east=5.0)

    wind = provider.wind_at(52.005, 4.005, 0.0 - depth_m, 0.0)

    assert wind.wind_east_mps == pytest.approx(5.0)


def test_wind_far_below_the_altitude_axis_fails_closed() -> None:
    """The clamp was unbounded, so a grid for other airspace answered anyway.

    A grid whose bands are 3000-5000 m AMSL, applied to a route flying at
    12-132 m AMSL, returned the 3000 m edge value for every query. The mission
    printed ``Warnings NONE``, ``Status: GO`` and exited 0 on wind it had no
    forecast for — the same failure the horizontal axes already fail closed on,
    hiding behind the one axis that is allowed to clamp.
    """
    provider = SpatiotemporalWindProvider(
        time_s=[0.0, 600.0],
        altitude_m=[3000.0, 5000.0],
        lat=[52.0, 52.01],
        lon=[4.0, 4.01],
        values=_uniform_values(),
    )

    with pytest.raises(WindCoverageUnavailable) as exc_info:
        provider.wind_at(52.005, 4.005, 132.0, 0.0)

    assert exc_info.value.axis == "altitude_m"
    assert exc_info.value.lower == 3000.0


def test_the_below_floor_tolerance_is_exclusive_at_its_edge() -> None:
    """One metre past the documented allowance is out of coverage, not clamped."""
    provider = _uniform_provider()
    just_outside = 0.0 - _ALTITUDE_BELOW_FLOOR_TOLERANCE_M - 1.0

    with pytest.raises(WindCoverageUnavailable):
        provider.wind_at(52.005, 4.005, just_outside, 0.0)


def test_shipped_wind_grids_still_cover_their_own_missions() -> None:
    """The bound must not reject an asset this repository ships.

    Both shipped grids are fetched for their mission's own site, so their axis
    floor sits at or below the mission's ground: the alpine grid's floor is the
    alpine home elevation exactly, and the pipeline grid's is 12 m below it.
    """
    from bvlos_sim.adapters.wind_grid import load_wind_grid

    repo_root = Path(__file__).resolve().parents[1]
    cases = (
        (repo_root / "examples/real_world/assets/wind_grid.yaml", 47.05, 8.30, 450.0),
        (repo_root / "examples/wind/pipeline_wind_grid.yaml", 52.0, 4.0, 12.0),
    )

    for grid_path, lat, lon, ground_amsl_m in cases:
        provider, _document = load_wind_grid(grid_path)
        wind = provider.wind_at(lat, lon, ground_amsl_m, 0.0)
        assert math.isfinite(wind.wind_east_mps)
        assert math.isfinite(wind.wind_north_mps)


def test_a_query_exactly_on_an_axis_edge_is_inside_coverage() -> None:
    """A grid fetched for the mission's own bounding box lands on its edges."""
    provider = _uniform_provider(east=2.0)

    wind = provider.wind_at(52.0, 4.0, 0.0, 0.0)

    assert wind.wind_east_mps == pytest.approx(2.0)


def test_wind_interpolates_linearly_at_time_midpoint() -> None:
    """At exactly t=300s (midpoint of [0, 600]), wind should be the exact average."""
    # values[t_idx][alt_idx][lat_idx][lon_idx] = [east, north]
    cell_t0 = [2.0, 0.0]
    lat_row_t0 = [cell_t0, cell_t0]  # 2 lon entries
    alt_slice_t0 = [lat_row_t0, lat_row_t0]  # 2 lat rows
    t_snap_t0 = [alt_slice_t0, alt_slice_t0]  # 2 alt bands

    cell_t1 = [6.0, 0.0]
    lat_row_t1 = [cell_t1, cell_t1]
    alt_slice_t1 = [lat_row_t1, lat_row_t1]
    t_snap_t1 = [alt_slice_t1, alt_slice_t1]

    provider = SpatiotemporalWindProvider(
        time_s=[0.0, 600.0],
        altitude_m=[0.0, 200.0],
        lat=[52.0, 52.01],
        lon=[4.0, 4.01],
        values=[t_snap_t0, t_snap_t1],
    )
    wind = provider.wind_at(52.005, 4.005, 100.0, 300.0)
    assert wind.wind_east_mps == pytest.approx(4.0)


def test_spatiotemporal_wind_changes_estimation_time() -> None:
    """Estimation with spatiotemporal wind should differ from zero-wind baseline."""
    mission = make_mission()
    vehicle = make_vehicle()

    result_no_wind = estimate_mission_distance_time(mission, vehicle)
    provider = _uniform_provider(east=5.0, north=0.0)
    result_wind = estimate_mission_distance_time(
        mission, vehicle, wind_provider=provider
    )

    assert result_wind.total_time_s != result_no_wind.total_time_s


def test_spatiotemporal_wind_metadata_records_provider_id() -> None:
    mission = make_mission()
    provider = _uniform_provider()
    result = estimate_mission_distance_time(
        mission, make_vehicle(), wind_provider=provider
    )
    assert result.metadata.get("wind_provider_id") == "spatiotemporal_grid"


# --- load_wind_grid adapter ---


def _minimal_grid_yaml() -> str:
    return (
        "axes:\n"
        "  time_s: [0.0, 600.0]\n"
        "  altitude_m: [0.0, 200.0]\n"
        "  lat: [52.0, 52.01]\n"
        "  lon: [4.0, 4.01]\n"
        "values:\n"
        "  - - - [[2.0, 0.0], [2.0, 0.0]]\n"
        "      - [[2.0, 0.0], [2.0, 0.0]]\n"
        "    - - [[3.0, 0.0], [3.0, 0.0]]\n"
        "      - [[3.0, 0.0], [3.0, 0.0]]\n"
        "  - - - [[2.0, 0.0], [2.0, 0.0]]\n"
        "      - [[2.0, 0.0], [2.0, 0.0]]\n"
        "    - - [[3.0, 0.0], [3.0, 0.0]]\n"
        "      - [[3.0, 0.0], [3.0, 0.0]]\n"
    )


def test_load_wind_grid_from_yaml(tmp_path) -> None:
    from bvlos_sim.adapters.wind_grid import load_wind_grid

    grid_file = tmp_path / "wind.yaml"
    grid_file.write_text(_minimal_grid_yaml())
    provider, doc = load_wind_grid(grid_file)
    assert provider.provider_id == "spatiotemporal_grid"
    assert doc.format == "yaml"
    # At altitude midpoint between 0 m (east=2.0) and 200 m (east=3.0), east ≈ 2.5
    wind = provider.wind_at(52.005, 4.005, 100.0, 300.0)
    assert wind.wind_east_mps == pytest.approx(2.5)


def test_load_wind_grid_non_mapping_raises(tmp_path) -> None:
    from bvlos_sim.adapters.wind_grid import WindGridLoadError, load_wind_grid

    f = tmp_path / "wind.yaml"
    f.write_text("- 1\n- 2\n")
    with pytest.raises(WindGridLoadError):
        load_wind_grid(f)


def test_load_wind_grid_missing_axes_raises(tmp_path) -> None:
    from bvlos_sim.adapters.wind_grid import WindGridLoadError, load_wind_grid

    f = tmp_path / "wind.yaml"
    f.write_text("values: []\n")
    with pytest.raises(WindGridLoadError):
        load_wind_grid(f)


def test_load_wind_grid_non_monotonic_axis_raises(tmp_path) -> None:
    from bvlos_sim.adapters.wind_grid import WindGridLoadError, load_wind_grid

    f = tmp_path / "wind.yaml"
    f.write_text(
        "axes:\n"
        "  time_s: [0.0, 600.0]\n"
        "  altitude_m: [200.0, 0.0]\n"  # descending — invalid
        "  lat: [52.0, 52.01]\n"
        "  lon: [4.0, 4.01]\n"
        "values: []\n"
    )
    with pytest.raises(WindGridLoadError):
        load_wind_grid(f)


def test_load_wind_grid_wrong_values_shape_raises(tmp_path) -> None:
    from bvlos_sim.adapters.wind_grid import WindGridLoadError, load_wind_grid

    f = tmp_path / "wind.yaml"
    f.write_text(
        "axes:\n"
        "  time_s: [0.0, 600.0]\n"
        "  altitude_m: [0.0, 200.0]\n"
        "  lat: [52.0, 52.01]\n"
        "  lon: [4.0, 4.01]\n"
        "values:\n"
        "  - []\n"  # wrong shape
        "  - []\n"
    )
    with pytest.raises(WindGridLoadError):
        load_wind_grid(f)


def test_load_wind_grid_single_element_axis_raises(tmp_path) -> None:
    from bvlos_sim.adapters.wind_grid import WindGridLoadError, load_wind_grid

    f = tmp_path / "wind.yaml"
    f.write_text(
        "axes:\n"
        "  time_s: [0.0]\n"  # single element — invalid
        "  altitude_m: [0.0, 200.0]\n"
        "  lat: [52.0, 52.01]\n"
        "  lon: [4.0, 4.01]\n"
        "values: []\n"
    )
    with pytest.raises(WindGridLoadError):
        load_wind_grid(f)


@pytest.mark.parametrize("time_axis", ["[false, 600.0]", "[0.0, .inf]"])
def test_load_wind_grid_rejects_non_numeric_or_non_finite_axes(
    tmp_path, time_axis: str
) -> None:
    from bvlos_sim.adapters.wind_grid import WindGridLoadError, load_wind_grid

    f = tmp_path / "wind.yaml"
    f.write_text(
        "axes:\n"
        f"  time_s: {time_axis}\n"
        "  altitude_m: [0.0, 200.0]\n"
        "  lat: [52.0, 52.01]\n"
        "  lon: [4.0, 4.01]\n"
        "values: []\n"
    )
    with pytest.raises(WindGridLoadError, match="invalid values"):
        load_wind_grid(f)
