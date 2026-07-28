"""Fetch SRTM terrain elevation and write a terrain.yaml for GridTerrainProvider.

The written grid carries a `metadata` block recording when it was fetched, the
bounding box and step it covers, and — when `--void-policy interpolate` filled
SRTM holes — how many of its cells hold a synthesised elevation rather than a
measured one. Every asset loader ignores unknown top-level keys, so grids
written before that block existed keep loading unchanged.
"""

import argparse
import math
import sys
from pathlib import Path

import yaml

try:
    import srtm
except ImportError:
    srtm = None  # type: ignore[assignment]

try:  # package import
    from ._attribution import SRTM, SRTM_LICENCE, print_attribution
    from ._provenance import asset_metadata
except ImportError:  # executed as a script
    from _attribution import (  # type: ignore[no-redef]
        SRTM,
        SRTM_LICENCE,
        print_attribution,
    )
    from _provenance import asset_metadata  # type: ignore[no-redef]

# SRTM tiles exist between 56 degrees south and 60 degrees north only.
_SRTM_LAT_MIN = -56.0
_SRTM_LAT_MAX = 60.0


def _axis(start: float, stop: float, step: float) -> list[float]:
    if not all(math.isfinite(value) for value in (start, stop, step)):
        raise ValueError("grid bounds and step must be finite")
    if start >= stop or step <= 0.0:
        raise ValueError("grid bounds must increase and step must be positive")
    intervals = (stop - start) / step
    rounded_intervals = round(intervals)
    if not math.isclose(intervals, rounded_intervals, rel_tol=0.0, abs_tol=1e-9):
        raise ValueError("grid step must divide the requested bounds exactly")
    return [round(start + i * step, 8) for i in range(rounded_intervals + 1)]


VOID_POLICIES = ("fail", "interpolate")


def _sample_grid(
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
    step: float,
    void_policy: str = "fail",
) -> tuple[list[float], list[float], list[list[float]], int]:
    """Sample SRTM over a grid, returning (lats, lons, rows, filled_void_count).

    The void count leaves this function because the caller writes it into the
    asset metadata: a fetch that synthesised 49 of 961 elevations produces a
    file indistinguishable from a fully measured one once the stderr line has
    scrolled away.
    """
    if not -90.0 <= lat_min < lat_max <= 90.0:
        raise ValueError("latitude bounds must lie between -90 and 90")
    if not -180.0 <= lon_min < lon_max <= 180.0:
        raise ValueError("longitude bounds must lie between -180 and 180")
    if lat_max > _SRTM_LAT_MAX:
        raise ValueError(
            f"SRTM has no coverage north of {_SRTM_LAT_MAX} degrees latitude; "
            f"requested lat_max={lat_max}"
        )
    if lat_min < _SRTM_LAT_MIN:
        raise ValueError(
            f"SRTM has no coverage south of {_SRTM_LAT_MIN} degrees latitude; "
            f"requested lat_min={lat_min}"
        )
    if srtm is None:
        raise RuntimeError(
            "'srtm.py' package not installed; run: pip install 'bvlos-sim[scripts]' "
            "or uv sync --extra scripts"
        )
    elevation_data = srtm.get_data()

    lats = _axis(lat_min, lat_max, step)
    lons = _axis(lon_min, lon_max, step)
    n_lat = len(lats)

    rows: list[list[float]] = []
    for i, row_lat in enumerate(lats):
        print(f"\r  row {i + 1}/{n_lat}", end="", flush=True)
        row: list[float] = []
        for col_lon in lons:
            elev = elevation_data.get_elevation(row_lat, col_lon)
            if elev is None:
                if void_policy != "interpolate":
                    raise ValueError(
                        f"SRTM coverage missing at lat={row_lat}, lon={col_lon}; "
                        "re-run with --void-policy interpolate to fill voids "
                        "from surrounding samples"
                    )
                row.append(None)
                continue
            try:
                value = float(elev)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"SRTM returned a non-numeric elevation at "
                    f"lat={row_lat}, lon={col_lon}"
                ) from exc
            if not math.isfinite(value):
                raise ValueError(
                    f"SRTM returned a non-finite elevation at "
                    f"lat={row_lat}, lon={col_lon}"
                )
            row.append(value)
        rows.append(row)
    print()

    voids = 0
    if void_policy == "interpolate":
        rows, voids = _fill_voids(rows)

    return lats, lons, rows, voids


def _fill_voids(
    rows: list[list[float | None]],
) -> tuple[list[list[float]], int]:
    """Fill SRTM voids from the nearest sampled elevation.

    A void is missing data, not sea level: writing 0.0 would silently claim the
    ground is at the datum. Filling from the nearest real sample keeps the grid
    usable while staying honest about where the number came from.

    "Honest" only held for as long as the terminal scrollback did, so the count
    is returned as well as printed and the caller records it in the asset.
    """

    known = [
        (i, j, value)
        for i, row in enumerate(rows)
        for j, value in enumerate(row)
        if value is not None
    ]
    if not known:
        raise ValueError("SRTM returned no elevations for the requested area")
    filled: list[list[float]] = []
    voids = 0
    for i, row in enumerate(rows):
        out_row: list[float] = []
        for j, value in enumerate(row):
            if value is not None:
                out_row.append(value)
                continue
            voids += 1
            _, _, nearest = min(
                known, key=lambda k: (k[0] - i) ** 2 + (k[1] - j) ** 2
            )
            out_row.append(nearest)
        filled.append(out_row)
    if voids:
        print(
            f"  filled {voids} SRTM void(s) from the nearest sampled elevation",
            file=sys.stderr,
        )
    return filled, voids


def terrain_metadata(
    *,
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
    step_deg: float,
    void_policy: str,
    void_cells_filled: int,
    cell_count: int,
) -> dict[str, object]:
    """Return the provenance block written alongside the elevation grid.

    `void_cells_filled` is the part that has to survive the run:
    `--void-policy interpolate` writes fabricated elevations that are
    indistinguishable from measured ones once the stderr line is gone, and
    `examples/real_world/README.md` recommends that flag for the demo.
    """
    return asset_metadata(
        source="NASA SRTM via srtm.py",
        licence=SRTM_LICENCE,
        extra={
            "bbox": {
                "lat_min": lat_min,
                "lat_max": lat_max,
                "lon_min": lon_min,
                "lon_max": lon_max,
            },
            "step_deg": step_deg,
            "vertical_reference": "AMSL",
            "void_policy": void_policy,
            "void_cells_filled": void_cells_filled,
            "cell_count": cell_count,
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lat_min", type=float)
    parser.add_argument("lat_max", type=float)
    parser.add_argument("lon_min", type=float)
    parser.add_argument("lon_max", type=float)
    parser.add_argument("step_deg", type=float, help="Grid step in degrees")
    parser.add_argument("--output", default="terrain.yaml", metavar="PATH")
    parser.add_argument(
        "--void-policy",
        choices=VOID_POLICIES,
        default="fail",
        help=(
            "What to do when SRTM has no data for a cell: fail (default) or "
            "interpolate from the nearest sampled elevation"
        ),
    )
    args = parser.parse_args()

    if srtm is None:
        sys.exit(
            "Error: 'srtm.py' package not installed. Run: "
            "pip install 'bvlos-sim[scripts]'"
        )

    if args.lat_min >= args.lat_max:
        sys.exit("Error: lat_min must be less than lat_max")
    if args.lon_min >= args.lon_max:
        sys.exit("Error: lon_min must be less than lon_max")
    if args.step_deg <= 0:
        sys.exit("Error: step_deg must be positive")
    if args.lat_min < -90.0 or args.lat_max > 90.0:
        sys.exit("Error: latitude bounds must lie between -90 and 90")
    if args.lon_min < -180.0 or args.lon_max > 180.0:
        sys.exit("Error: longitude bounds must lie between -180 and 180")

    print(
        f"Sampling SRTM elevation for "
        f"lat [{args.lat_min}, {args.lat_max}] "
        f"lon [{args.lon_min}, {args.lon_max}] "
        f"step {args.step_deg}° …"
    )
    print("(SRTM tiles will be downloaded and cached on first run)")

    try:
        lats, lons, rows, voids = _sample_grid(
            args.lat_min,
            args.lat_max,
            args.lon_min,
            args.lon_max,
            args.step_deg,
            void_policy=args.void_policy,
        )
    except Exception as exc:  # noqa: BLE001 - see comment
        # Deliberately broad, for the same reason as the handler in
        # `fetch_all.py`: `srtm.py` signals a failed tile download with a bare
        # `Exception` ("Cannot retrieve %s" / "Connection to %s failed
        # (timeout)", srtm/data.py), so a narrower clause turns the most
        # ordinary terrain failure into a traceback instead of an error line.
        sys.exit(f"Error: {exc}")

    grid = {
        "origin_lat": lats[0],
        "origin_lon": lons[0],
        "step_lat_deg": args.step_deg,
        "step_lon_deg": args.step_deg,
        "elevations_m": rows,
        "metadata": terrain_metadata(
            lat_min=args.lat_min,
            lat_max=args.lat_max,
            lon_min=args.lon_min,
            lon_max=args.lon_max,
            step_deg=args.step_deg,
            void_policy=args.void_policy,
            void_cells_filled=voids,
            cell_count=len(lats) * len(lons),
        ),
    }

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        yaml.dump(grid, default_flow_style=None, sort_keys=False), encoding="utf-8"
    )
    print(f"Wrote {out} ({len(lats)} rows × {len(lons)} cols)")
    if voids:
        print(
            f"       metadata.void_cells_filled = {voids} of {len(lats) * len(lons)} "
            "cells hold an interpolated elevation, not a measured one",
            file=sys.stderr,
        )
    print_attribution(SRTM)


if __name__ == "__main__":
    main()
