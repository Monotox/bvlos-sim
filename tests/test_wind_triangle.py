import math

from bvlos_sim.estimator.math.wind_triangle import solve_wind_triangle


def test_no_wind_matches_track_and_tas() -> None:
    solution = solve_wind_triangle(
        track_deg=90.0,
        tas_mps=20.0,
        wind_east_mps=0.0,
        wind_north_mps=0.0,
    )

    assert solution is not None
    assert math.isclose(solution.groundspeed_mps, 20.0, rel_tol=1e-9)
    assert math.isclose(solution.required_heading_deg, 90.0, rel_tol=1e-9)
    assert math.isclose(solution.crab_angle_deg, 0.0, abs_tol=1e-9)


def test_eastbound_east_wind_is_tailwind() -> None:
    solution = solve_wind_triangle(
        track_deg=90.0,
        tas_mps=20.0,
        wind_east_mps=5.0,
        wind_north_mps=0.0,
    )

    assert solution is not None
    assert math.isclose(solution.groundspeed_mps, 25.0, rel_tol=1e-9)
    assert math.isclose(solution.wind_along_track_mps, 5.0, rel_tol=1e-9)


def test_eastbound_west_wind_is_headwind() -> None:
    solution = solve_wind_triangle(
        track_deg=90.0,
        tas_mps=20.0,
        wind_east_mps=-5.0,
        wind_north_mps=0.0,
    )

    assert solution is not None
    assert math.isclose(solution.groundspeed_mps, 15.0, rel_tol=1e-9)
    assert math.isclose(solution.wind_along_track_mps, -5.0, rel_tol=1e-9)


def test_crosswind_no_solution_when_exceeds_tas() -> None:
    solution = solve_wind_triangle(
        track_deg=0.0,
        tas_mps=10.0,
        wind_east_mps=12.0,
        wind_north_mps=0.0,
    )
    assert solution is None


def test_headwind_above_tas_returns_none() -> None:
    """A headwind stronger than TAS closes no triangle and must not report one.

    Only the crosswind component was guarded, so a 20 m/s northerly against a
    15 m/s northbound track returned groundspeed_mps = -5.0: an aircraft
    flying backwards along its own track, which the docstring's "returns None
    when no triangle solution exists" already excluded.
    """

    solution = solve_wind_triangle(
        track_deg=0.0,
        tas_mps=15.0,
        wind_east_mps=0.0,
        wind_north_mps=-20.0,
    )

    assert solution is None


def test_headwind_exactly_cancelling_tas_returns_none() -> None:
    solution = solve_wind_triangle(
        track_deg=0.0,
        tas_mps=15.0,
        wind_east_mps=0.0,
        wind_north_mps=-15.0,
    )

    assert solution is None


def test_every_returned_solution_has_a_positive_groundspeed() -> None:
    """The invariant four separate call sites used to re-derive by convention.

    energy.py, transit.py (twice) and divert.py each rejected a non-positive
    groundspeed before dividing by it. The guarantee belongs to the solver, so
    a fifth call site cannot be written without it.
    """

    for track_deg in range(0, 360, 15):
        for wind_east_mps in (-25.0, -12.0, 0.0, 12.0, 25.0):
            for wind_north_mps in (-25.0, -12.0, 0.0, 12.0, 25.0):
                solution = solve_wind_triangle(
                    track_deg=float(track_deg),
                    tas_mps=15.0,
                    wind_east_mps=wind_east_mps,
                    wind_north_mps=wind_north_mps,
                )
                assert solution is None or solution.groundspeed_mps > 0.0


def test_zero_tas_returns_none() -> None:
    solution = solve_wind_triangle(
        track_deg=90.0,
        tas_mps=0.0,
        wind_east_mps=0.0,
        wind_north_mps=0.0,
    )
    assert solution is None


def test_zero_tas_with_headwind_returns_none() -> None:
    solution = solve_wind_triangle(
        track_deg=90.0,
        tas_mps=0.0,
        wind_east_mps=5.0,
        wind_north_mps=0.0,
    )
    assert solution is None


def test_negative_tas_returns_none() -> None:
    solution = solve_wind_triangle(
        track_deg=90.0,
        tas_mps=-5.0,
        wind_east_mps=0.0,
        wind_north_mps=0.0,
    )
    assert solution is None
