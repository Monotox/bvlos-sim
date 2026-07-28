# Example Wind Grids

Spatiotemporal wind grids for use with `assets.wind_grid_file` in mission YAMLs.

| File | Coverage | Description |
|---|---|---|
| `pipeline_wind_grid.yaml` | 3×3 lat/lon, 2 alt bands, 2 time snapshots | Light easterly wind for the pipeline demo area. |

## Format (`wind-grid.v1`)

```yaml
axes:
  time_s: [0.0, 600.0]        # time snapshots in seconds from departure
  altitude_m: [0.0, 200.0]    # altitude bands in metres AMSL
  lat: [51.99, 52.00, 52.01]
  lon: [3.99, 4.00, 4.01]
values:                        # [time][alt][lat][lon] = [east_mps, north_mps]
  - - - - [2.0, 0.0]
      ...
```

Values are quadrilinearly interpolated in time, altitude, latitude, and longitude.

## Real-world wind

Use `bvlos_sim/scripts/fetch_wind.py` to download an Open-Meteo forecast:

```bash
uv sync --extra scripts   # installs requests (once)

uv run python bvlos_sim/scripts/fetch_wind.py 51.9 52.1 3.9 4.1 0.1 \
  --output examples/wind/forecast.yaml
```

The four coordinates are `lat_min lat_max lon_min lon_max`; the optional final
positional is the requested sampling step in degrees. The default is `0.1`.
That step is the asset's application lattice, not a claim about Open-Meteo's
native `best_match` resolution, which varies by model and region. The generated
metadata keeps the returned source-grid-cell centres separately. Add
`--single-point` only when you intentionally want one centre sample held
constant over the whole box; the provider then reports `constant_field_grid`.

The API's 10/80/120/180 m levels are AGL at each sampled location. Generated
grids interpolate those profiles to their shared, covered AMSL interval and
record that interval in metadata; they never substitute a mean terrain
elevation or extrapolate vertically. A box with 170 m or more of relief has no
shared interval and is rejected. Reduce the operating area, assess terrain
bands separately, use a common-AMSL source product, or choose `--single-point`
only as an explicit constant-field approximation; one mission does not mosaic
multiple wind-grid files.

See `examples/real_world/` for a pre-fetched Alpine example with real forecast data.
