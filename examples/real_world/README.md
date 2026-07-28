# Real-World Data Demo

This example runs a BVLOS estimate over the Lucerne/Zug area of Switzerland
using real terrain from SRTM, a real wind forecast from Open-Meteo, and real
aeroway landing zones and airspace geofences from OpenStreetMap via Overpass.

Pre-fetched assets are committed to `assets/` so the estimate runs offline
with no network calls.

## Run the estimate (offline, no setup needed)

```bash
uv run bvlos-sim estimate \
  examples/real_world/alpine_mission.yaml \
  examples/real_world/quadplane_v1.yaml \
  --engineering-only
```

This is an engineering data demo, not an operational GO case. The mission omits
some mandatory readiness evidence, so the default command still writes its
result but exits `10`; `--engineering-only` makes computational feasibility the
shell-success criterion.

The output includes `terrain_provider_id: uniform_grid` and
`wind_provider_id: constant_field_grid` in result metadata, confirming which
real terrain and wind are active. Terrain elevations in this grid range from
393 to 2025 m (Pilatus area), well above the flat polder used in the pipeline
demo, and the checklist reports a non-zero worst wind drawn from the forecast
bands the route actually flies through.

`constant_field_grid` rather than `spatiotemporal_grid` is deliberate and it
matters: this committed asset is a **single centre sample** held over the box,
and its `metadata` records `spatial_model: single-point constant field`. Its
`lat`/`lon` axes declare the area that sample is applied over — they have to
enclose the route and every reachable landing zone, or the mission fails with
`WIND_COVERAGE_MISSING` — but the asset's wind values do not vary across the box.
The provider id is the only thing that tells you so; a coverage check cannot,
because the box does cover the route.

New `fetch_wind.py` runs default to a real bounding-box sampling lattice. The
legacy behaviour remains available explicitly as `--single-point`; it is never
reported as a resolved spatial field. This Alpine box spans more than the
170 m vertical range shared by Open-Meteo's per-location 10--180 m AGL wind
profiles, while `wind-grid.v1` has one AMSL axis. A default bbox fetch therefore
fails safely instead of combining height-misaligned samples. The committed demo
uses the explicit constant-field mode; use smaller, low-relief wind boxes when
a resolved bbox field is required.

## What a failing mission looks like

This variant uses a smaller battery and fails the reserve check.

```bash
uv run bvlos-sim estimate \
  examples/real_world/alpine_infeasible.yaml \
  examples/real_world/quadplane_small_battery.yaml \
  --format summary \
  --engineering-only
```

Output:

```text
INFEASIBLE   reserve −95.0 %   flight 7m 58s   RTH infeasible   warnings 2   [RESERVE_BELOW_THRESHOLD]
```

The mission consumes 83.94 Wh of the 85 Wh battery, leaving 1.06 Wh at
landing. That is positive but under the 21.25 Wh the 25 % reserve requires,
which is what `RESERVE_BELOW_THRESHOLD` names. `reserve −95.0 %` is the
shortfall *against that threshold*, not the state of charge. The hard RTH
reserve check fails from `wp_ridge` onward (margin −2.81 Wh there, −29.78 Wh
at `wp_valley`).

This profile declares no `energy.descent_power_w`, so the second warning is
`HOVER_POWER_USED_AS_DESCENT_POWER`: a VTOL descends on its lift rotors, and
billing that at cruise power understated the descent.

## What battery would fix it

`size-battery` needs `energy.battery_specific_energy_wh_per_kg` and
`energy.battery_excluded_operating_mass_kg` to feed a candidate pack's mass back
into the power model. `quadplane_small_battery.yaml` carries neither and the
command exits `11`; the sibling `quadplane_small_battery_sizing.yaml` is the
same profile with both fields added.

```bash
uv run bvlos-sim size-battery \
  examples/real_world/alpine_infeasible.yaml \
  examples/real_world/quadplane_small_battery_sizing.yaml \
  --format summary
```

```text
SIZED   minimum 153.9 Wh   maximum 900.0 Wh   current 85.0 Wh   recommendation 169.3 Wh
```

Reducing route demand is the alternative.

## Re-fetch the assets yourself

### One command (recommended)

`fetch_all.py` fetches terrain, wind, and landing zones for a centre point
in one go and prints the `assets:` block to paste into your mission YAML.
Fetch geofences separately with `fetch_geofences.py` (see the "Fetch
geofences" section below).

`--void-policy interpolate` is not optional for this area: SRTM has holes over
the lakes, and the default `fail` policy aborts the terrain fetch with
`SRTM coverage missing at lat=46.93, lon=8.32`. Wind and landing zones still
succeed, and the run reports the terrain failure under `FAILED` rather than
advertising a `terrain_file:` it did not write.

`--wind-single-point` is likewise deliberate for this mountainous box. Its
relief leaves no AMSL interval shared by every Open-Meteo 10--180 m AGL
profile, so bbox mode refuses to extrapolate. The flag opts into the same
clearly labelled constant-field approximation used by the committed asset;
omit it for low-relief areas where bbox sampling can be represented safely.

```bash
uv sync --extra scripts   # installs srtm.py (once)
uv run python bvlos_sim/scripts/fetch_all.py 47.05 8.30 \
  --departure-time 14:00 --date 2025-06-15 \
  --wind-single-point \
  --void-policy interpolate \
  --output-dir examples/real_world/assets
```

Output (progress lines abbreviated):

```
[1/3] Terrain  lat [46.9, 47.2] lon [8.15, 8.45] step 0.01° …
       row 1/31 … row 31/31  filled 5 SRTM void(s) from the nearest sampled elevation
       5 of 961 cells are interpolated, not measured (metadata.void_cells_filled)

       -> examples/real_world/assets/terrain.yaml (31 rows x 31 cols)
[2/3] Wind     lat [46.9, 47.2] lon [8.15, 8.45] (1 centre sample held constant over the box) …
       → examples/real_world/assets/wind_grid.yaml (4 time steps × 4 altitude bands × 4×4 cells)
[3/3] Landing zones  lat [46.9, 47.2] lon [8.15, 8.45] …
       → examples/real_world/assets/landing_zones.geojson (13 features)

Done. Add this to your mission YAML:

assets:
  terrain_file: examples/real_world/assets/terrain.yaml
  wind_grid_file: examples/real_world/assets/wind_grid.yaml
  landing_zones_file: examples/real_world/assets/landing_zones.geojson
```

Each written asset carries a `metadata` block recording `fetched_at`, `source`,
`licence`, and the bounding box or source point it covers, so a stale grid stops
looking like this morning's.

### Individual scripts

Run the individual scripts if you need finer control (different bounding box
for terrain vs. landing zones, specific step size, etc.).

```bash
uv sync --extra scripts   # installs srtm.py (once)

uv run python bvlos_sim/scripts/fetch_terrain.py 46.9 47.2 8.15 8.45 0.01 \
  --void-policy interpolate \
  --output terrain.yaml

uv run python bvlos_sim/scripts/fetch_wind.py 46.9 47.2 8.19 8.41 \
  --single-point \
  --departure-time 14:00 --date 2025-06-15 --window-hours 4 \
  --output wind_grid.yaml

uv run python bvlos_sim/scripts/fetch_landing_zones.py 46.9 47.2 8.1 8.4 \
  --output landing_zones.geojson
```

All scripts write files that wire directly into the `assets:` section of any
mission YAML without manual editing.

### Fetch geofences

OpenAIP provides broader structured CTR/TMA and special-use coverage than the
Overpass fallback and requires a free account at https://www.openaip.net. It is
a community-contributed static source, not an authoritative or complete
day-of-flight airspace briefing.

```bash
uv run python bvlos_sim/scripts/fetch_geofences.py 46.9 47.2 8.1 8.4 \
  --source openaip \
  --api-key $OPENAIP_KEY \
  --output geofences.geojson
```

Overpass is the keyless fallback. It returns way-based airspace only;
relation-based zones, including most CTR/TMA areas, are skipped. Prefer OpenAIP
for broader structured coverage, but verify either result against current AIP,
NOTAM/TFR and applicable UAS geo-zone sources. When a fetch yields zero features
the script refuses to write the file and exits with an error; pass
`--allow-empty` only when independent evidence confirms the area genuinely has
no applicable keep-out airspace.

```bash
uv run python bvlos_sim/scripts/fetch_geofences.py 46.9 47.2 8.1 8.4 \
  --source overpass \
  --output geofences.geojson
```

The demo ships no geofence file: the Overpass fallback returned zero zones
for this area (its CTR/TMA coverage is relation-based), and an empty airspace
file would render a meaningless green "0 conflicts across 0 zone(s)" check.
The checklist therefore reports geofence evidence as missing — fetch real
coverage via OpenAIP before flying here.

## Area and data sources

| Asset | Source | Licence | Coverage |
|---|---|---|---|
| `terrain.yaml` | SRTM via `srtm.py` | Public domain | lat 46.9–47.2, lon 8.15–8.45, 31×31 grid |
| `wind_grid.yaml` | Open-Meteo historical forecast (2025-06-15 14:00 UTC) | CC BY 4.0 | One centre sample applied over lat 46.90–47.20, lon 8.20–8.41; 4 altitude bands (AMSL), 4 hourly samples |
| `landing_zones.geojson` | OpenStreetMap via Overpass | ODbL 1.0 | 13 helipads/aerodromes/runways |

These three are **not** covered by this repository's MIT licence. Redistributing
them, or data you fetch yourself, carries the attribution and share-alike
obligations in [NOTICE.md](../../NOTICE.md).

The area covers the Lucerne basin and surrounding pre-Alps, including the
Pilatus massif (peak elevation 2025 m in the SRTM grid). SRTM has voids over
the lakes, so the grid is fetched with `--void-policy interpolate`; the wind
grid's `altitude_m` axis is metres AMSL, matching the ~550 m the route flies.
