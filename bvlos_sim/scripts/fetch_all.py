"""Fetch terrain, wind, and landing zones for a mission area in one command.

Writes three asset files ready to paste into the `assets:` section of a
mission YAML. Install the optional helpers with `pip install 'bvlos-sim[scripts]'`.

Example:
    uv run python bvlos_sim/scripts/fetch_all.py 47.05 8.30 \
        --departure-time 14:00 --wind-single-point

`--wind-single-point` is not decoration in that example. The default 0.15-degree
radius around 47.05, 8.30 is central Switzerland, where the box holds about
1,560 m of relief; bbox sampling refuses it rather than extrapolate, so without
the flag this command writes terrain and landing zones and reports the wind
under FAILED. Low-relief areas need no flag.

Output:
    terrain.yaml, wind_grid.yaml, landing_zones.geojson (in --output-dir)
    Prints the assets: block to paste into your mission YAML.

Only files this run actually wrote appear in that block. An asset that failed
is reported again, after the block, under FAILED — a warning that scrolled past
under the progress lines used to leave `terrain_file:` advertised while the
path still held the previous run's content.

Wind uses bbox sampling by default. `--wind-single-point` is an explicit
constant-field approximation for terrain whose per-location AGL profiles have
no common AMSL interval; the output metadata and provider id disclose it.
"""

import argparse
import json
import math
import os
import sys
from datetime import date
from pathlib import Path

import yaml

# sys.path extended before sibling-script imports below.
_SCRIPTS = Path(__file__).parent
sys.path.insert(0, str(_SCRIPTS))

try:
    from fetch_terrain import _sample_grid  # noqa: E402
    from fetch_terrain import srtm as _srtm  # noqa: E402
except ImportError:
    _sample_grid = None  # srtm.py not installed; handled below
    _srtm = None

try:
    from fetch_terrain import terrain_metadata as _terrain_metadata  # noqa: E402
except ImportError:
    _terrain_metadata = None

import _overpass  # noqa: E402
from _attribution import OPENSTREETMAP_LICENCE  # noqa: E402
from _provenance import asset_metadata  # noqa: E402
from fetch_wind import _API_KEY_ENV  # noqa: E402
from fetch_wind import _COMMERCIAL_TIER, _DEFAULT_STEP_DEG, _FREE_TIER  # noqa: E402
from fetch_wind import _axis as _wind_axis  # noqa: E402
from fetch_wind import _build_grid as _build_wind_grid  # noqa: E402
from fetch_wind import _fetch as _fetch_wind  # noqa: E402
from fetch_wind import _forecast_url as _wind_forecast_url  # noqa: E402
from fetch_wind import _grid_points  # noqa: E402
from fetch_wind import _validate_grid_point_count  # noqa: E402
from fetch_wind import departure_hour as _departure_hour  # noqa: E402
from fetch_wind import requests as _requests  # noqa: E402
from fetch_landing_zones import _query as _query_lz  # noqa: E402
from fetch_landing_zones import _to_feature  # noqa: E402

# This command's name for `fetch_wind.py --single-point`. The wind fetch quotes
# it back when relief leaves no usable common AMSL band, so the remedy names a
# flag of the command that printed the message.
_WIND_SINGLE_POINT_FLAG = "--wind-single-point"


def _bbox(lat: float, lon: float, radius: float) -> tuple[float, float, float, float]:
    return (
        round(lat - radius, 6),
        round(lat + radius, 6),
        round(lon - radius, 6),
        round(lon + radius, 6),
    )


def _grown_bound(low: float, high: float, step: float) -> float:
    """Return the upper bound grown to a whole number of `step`s from `low`.

    The wind grid has to *contain* the mission area, because the estimator
    fails closed outside it, so a box the step does not divide exactly is
    widened rather than trimmed. Widening costs one extra row of samples;
    trimming would leave the far edge of the route without wind coverage.
    """
    intervals = max(1, math.ceil((high - low) / step - 1e-9))
    return round(low + intervals * step, 6)


def _spatial_model_line(grid: dict[str, object]) -> str:
    """Echo what the wind grid actually is, not just how big it is.

    `metadata.spatial_model` decides whether the estimator reports
    `wind_provider_id: spatiotemporal_grid` or `constant_field_grid`, so it is
    worth a line of output rather than being left to whoever opens the file.
    """
    metadata = grid.get("metadata")
    if not isinstance(metadata, dict):
        return "metadata.spatial_model = (absent)"
    return f"metadata.spatial_model = {metadata.get('spatial_model', '(absent)')}"


def _axis_count(grid: dict[str, object], name: str) -> int:
    axes = grid.get("axes")
    if not isinstance(axes, dict):
        return 0
    axis = axes.get(name)
    if not isinstance(axis, list):
        return 0
    return len(axis)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("lat", type=float, help="Mission area centre latitude")
    parser.add_argument("lon", type=float, help="Mission area centre longitude")
    parser.add_argument(
        "--radius-deg",
        type=float,
        default=0.15,
        metavar="DEG",
        help="Bounding box half-width in degrees (default: 0.15 ≈ 16 km)",
    )
    parser.add_argument(
        "--departure-time",
        default="00:00",
        metavar="HH:00",
        help=(
            "UTC departure time, on the hour; sets time_s=0 in wind output "
            "(default: 00:00). Open-Meteo publishes wind hourly, so a value "
            "with minutes is rejected rather than silently rounded down"
        ),
    )
    parser.add_argument(
        "--date",
        default=None,
        metavar="YYYY-MM-DD",
        help="Date to fetch wind for (default: today). Past dates use archive API.",
    )
    parser.add_argument(
        "--window-hours",
        type=int,
        default=4,
        metavar="N",
        help="Hourly wind slices from --departure-time (default: 4)",
    )
    parser.add_argument(
        "--step-deg",
        type=float,
        default=0.01,
        metavar="DEG",
        help="Terrain grid resolution in degrees (default: 0.01 ≈ 1 km)",
    )
    parser.add_argument(
        "--wind-step-deg",
        type=float,
        default=_DEFAULT_STEP_DEG,
        metavar="DEG",
        help=(
            f"Wind sampling/application step in degrees (default: "
            f"{_DEFAULT_STEP_DEG} ≈ 11 km north-south). It is not native "
            "model resolution: Open-Meteo best_match varies roughly 1-25 km, "
            "and returned source-cell centres are recorded in metadata. "
            "The fetch fails rather than vertically extrapolating if terrain "
            "relief leaves no usable AMSL interval covered by every AGL "
            f"profile; {_WIND_SINGLE_POINT_FLAG} is the explicit way through"
        ),
    )
    parser.add_argument(
        "--wind-single-point",
        action="store_true",
        help=(
            "Fetch one Open-Meteo point at the wind box centre and hold it "
            "constant over the box. This explicit approximation is labelled "
            "constant_field_grid; bbox sampling remains the default"
        ),
    )
    parser.add_argument(
        "--output-dir",
        default=".",
        metavar="DIR",
        help="Directory for output files (default: current directory)",
    )
    parser.add_argument(
        "--void-policy",
        choices=("fail", "interpolate"),
        default="fail",
        help=(
            "What to do when SRTM has no data for a terrain cell: fail "
            "(default) or interpolate from the nearest sampled elevation"
        ),
    )
    parser.add_argument(
        "--api-key",
        default=None,
        metavar="KEY",
        help=(
            "Open-Meteo commercial subscription key. Without it the wind fetch "
            "uses the free API, licensed for NON-COMMERCIAL USE ONLY "
            f"(https://open-meteo.com/en/terms). Defaults to ${_API_KEY_ENV}"
        ),
    )
    parser.add_argument(
        "--overpass-url",
        default=None,
        metavar="URL",
        help=(
            "Overpass endpoint for the landing-zone query; use a self-hosted "
            "or commercial instance instead of the public one. Defaults to "
            f"${_overpass.ENDPOINT_ENV_VAR}, then {_overpass.DEFAULT_URL}"
        ),
    )
    args = parser.parse_args()

    if _requests is None:
        sys.exit(
            "Error: 'requests' package not installed. Run: "
            "pip install 'bvlos-sim[scripts]'"
        )

    try:
        target_date = date.fromisoformat(args.date) if args.date else date.today()
    except ValueError:
        sys.exit(f"Error: invalid --date value '{args.date}'; expected YYYY-MM-DD")

    # Shared with fetch_wind.py rather than re-parsed here: this command used to
    # keep only the hour, so `--departure-time 14:30` was accepted and wrote a
    # grid whose provenance said 14:00.
    try:
        dep_hour = _departure_hour(args.departure_time)
    except ValueError as exc:
        sys.exit(f"Error: {exc}")

    if args.window_hours <= 0:
        sys.exit("Error: --window-hours must be positive")
    if args.step_deg <= 0:
        sys.exit("Error: --step-deg must be positive")
    if args.wind_step_deg <= 0:
        sys.exit("Error: --wind-step-deg must be positive")
    if args.radius_deg <= 0:
        sys.exit("Error: --radius-deg must be positive")

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    lat_min, lat_max, lon_min, lon_max = _bbox(args.lat, args.lon, args.radius_deg)

    api_key = args.api_key or os.environ.get(_API_KEY_ENV, "")
    endpoint = args.overpass_url or _overpass.default_endpoint()
    bbox = {
        "lat_min": lat_min,
        "lat_max": lat_max,
        "lon_min": lon_min,
        "lon_max": lon_max,
    }

    terrain_available = _sample_grid is not None and _srtm is not None
    total = 3
    # Assets this run actually produced, and why the others did not. Only the
    # first list reaches the pasteable `assets:` block: advertising a path that
    # still holds the previous run's content is worse than admitting the gap.
    written: dict[str, Path] = {}
    failures: list[str] = []

    # --- terrain ---
    terrain_path = out_dir / "terrain.yaml"
    print(
        f"[1/{total}] Terrain  lat [{lat_min}, {lat_max}] "
        f"lon [{lon_min}, {lon_max}] step {args.step_deg}° …"
    )
    if not terrain_available:
        failures.append(
            "terrain: 'srtm.py' not installed. Run: pip install 'bvlos-sim[scripts]'"
        )
        print("       skipped - 'srtm.py' not installed", file=sys.stderr)
    else:
        print("       (SRTM tiles downloaded and cached on first run)")
        try:
            lats, lons, rows, voids = _sample_grid(
                lat_min,
                lat_max,
                lon_min,
                lon_max,
                args.step_deg,
                void_policy=args.void_policy,
            )
        except Exception as exc:  # noqa: BLE001 - see comment
            # One unavailable asset must not discard the ones already fetched.
            # It must not be advertised as fetched either, so it is recorded
            # here and repeated in the summary rather than only warned about.
            #
            # Deliberately broad. `srtm.py` raises a bare `Exception` when a
            # tile download fails ("Cannot retrieve %s" / "Connection to %s
            # failed (timeout)", srtm/data.py), which is the single most likely
            # terrain failure there is and the one this summary exists for.
            # Catching (RuntimeError, ValueError) let a flaky mirror abort the
            # whole run with a traceback: no assets: block, no FAILED list, and
            # wind and landing zones never attempted. A wrong exception type in
            # a third-party download helper must not cost the operator the two
            # assets that would have succeeded.
            failures.append(f"terrain: {exc}")
            print(f"Warning: terrain skipped - {exc}", file=sys.stderr)
        else:
            terrain_grid: dict[str, object] = {
                "origin_lat": lats[0],
                "origin_lon": lons[0],
                "step_lat_deg": args.step_deg,
                "step_lon_deg": args.step_deg,
                "elevations_m": rows,
            }
            if _terrain_metadata is not None:
                terrain_grid["metadata"] = _terrain_metadata(
                    lat_min=lat_min,
                    lat_max=lat_max,
                    lon_min=lon_min,
                    lon_max=lon_max,
                    step_deg=args.step_deg,
                    void_policy=args.void_policy,
                    void_cells_filled=voids,
                    cell_count=len(lats) * len(lons),
                )
            terrain_path.write_text(
                yaml.dump(terrain_grid, default_flow_style=None, sort_keys=False),
                encoding="utf-8",
            )
            written["terrain_file"] = terrain_path
            print(f"       -> {terrain_path} ({len(lats)} rows x {len(lons)} cols)")
            if voids:
                print(
                    f"       {voids} of {len(lats) * len(lons)} cells are "
                    "interpolated, not measured (metadata.void_cells_filled)",
                    file=sys.stderr,
                )

    # --- wind ---
    # The wind box is the terrain box, grown to whole wind steps. It is the
    # same area for the same reason terrain is: the estimator fails closed
    # outside a wind grid's declared extent, so a grid that does not span the
    # route stops the mission being estimated at all.
    wind_lat_max = _grown_bound(lat_min, lat_max, args.wind_step_deg)
    wind_lon_max = _grown_bound(lon_min, lon_max, args.wind_step_deg)
    n_wind_lat = round((wind_lat_max - lat_min) / args.wind_step_deg) + 1
    n_wind_lon = round((wind_lon_max - lon_min) / args.wind_step_deg) + 1
    wind_path = out_dir / "wind_grid.yaml"
    wind_shape = (
        "1 centre sample held constant over the box"
        if args.wind_single_point
        else f"{n_wind_lat}x{n_wind_lon} = {n_wind_lat * n_wind_lon} points"
    )
    print(
        f"[2/{total}] Wind     lat [{lat_min}, {wind_lat_max}] "
        f"lon [{lon_min}, {wind_lon_max}] step {args.wind_step_deg}° "
        f"({wind_shape}), "
        f"date={target_date}, departure={dep_hour:02d}:00 UTC, "
        f"window={args.window_hours}h …"
    )
    wind_lats: list[float] = []
    wind_lons: list[float] = []
    try:
        wind_lats = _wind_axis(lat_min, wind_lat_max, args.wind_step_deg)
        wind_lons = _wind_axis(lon_min, wind_lon_max, args.wind_step_deg)
        if args.wind_single_point:
            wind_points = [
                (
                    (wind_lats[0] + wind_lats[-1]) / 2.0,
                    (wind_lons[0] + wind_lons[-1]) / 2.0,
                )
            ]
        else:
            _validate_grid_point_count(
                len(wind_lats), len(wind_lons), api_key=api_key or None
            )
            wind_points = _grid_points(wind_lats, wind_lons)
        wind_data = _fetch_wind(
            wind_points,
            target_date,
            end_hour=dep_hour + args.window_hours,
            api_key=api_key or None,
        )
        wind_grid = _build_wind_grid(
            wind_data,
            wind_lats,
            wind_lons,
            dep_hour,
            args.window_hours,
            step_deg=args.wind_step_deg,
            api_tier=_COMMERCIAL_TIER if api_key else _FREE_TIER,
            source_url=_wind_forecast_url(target_date, api_key=api_key or None),
            single_point=args.wind_single_point,
            single_point_flag=_WIND_SINGLE_POINT_FLAG,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        failures.append(f"wind: {exc}")
        print(f"Warning: wind skipped - {exc}", file=sys.stderr)
    else:
        wind_path.write_text(
            yaml.dump(wind_grid, default_flow_style=None, sort_keys=False),
            encoding="utf-8",
        )
        written["wind_grid_file"] = wind_path
        n_times = _axis_count(wind_grid, "time_s")
        n_altitudes = _axis_count(wind_grid, "altitude_m")
        print(
            f"       → {wind_path} ({n_times} time steps × "
            f"{n_altitudes} altitude bands × "
            f"{len(wind_lats)}×{len(wind_lons)} cells)"
        )
        print(f"       {_spatial_model_line(wind_grid)}")

    # --- landing zones ---
    lz_path = out_dir / "landing_zones.geojson"
    print(
        f"[3/{total}] Landing zones  lat [{lat_min}, {lat_max}] "
        f"lon [{lon_min}, {lon_max}] …"
    )
    try:
        elements = _query_lz(lat_min, lat_max, lon_min, lon_max, url=endpoint)
    except (_overpass.OverpassError, OSError, RuntimeError) as exc:
        failures.append(f"landing zones: {exc}")
        print(f"Warning: landing zones skipped - {exc}", file=sys.stderr)
    else:
        features = [f for e in elements if (f := _to_feature(e)) is not None]
        lz_path.write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "metadata": asset_metadata(
                        source="OpenStreetMap via Overpass",
                        source_url=endpoint,
                        licence=OPENSTREETMAP_LICENCE,
                        extra={"bbox": bbox},
                    ),
                    "features": features,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        written["landing_zones_file"] = lz_path
        print(f"       → {lz_path} ({len(features)} features)")

    # --- summary ---
    cwd = Path.cwd()

    def _rel(p: Path) -> str:
        try:
            return str(p.relative_to(cwd))
        except ValueError:
            return str(p)

    print()
    if written:
        print("Done. Add this to your mission YAML:")
        print()
        print("assets:")
        for key, path in written.items():
            print(f"  {key}: {_rel(path)}")
    else:
        print("No assets were fetched.")

    if failures:
        print()
        print(f"FAILED ({len(failures)} of {total} assets, not written this run):")
        for failure in failures:
            print(f"  - {failure}")
        print(
            "  Any file already at those paths is left over from an earlier "
            "run; it is not what was requested here."
        )
        if not written:
            sys.exit(1)


if __name__ == "__main__":
    main()
