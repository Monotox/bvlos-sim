# Ticket 109: Wind Coverage Must Fail Closed

## Status

Planned (deferred). Adding a coverage failure would turn some currently-passing
missions into `NO-GO`, and the documented `fetch_wind.py` workflow produces
grids that every such check would reject — so the fetch fix and the estimator
fix have to land together, with a migration note.

## Goal

Give the wind provider the same coverage contract terrain and population
already have: a query outside the grid is missing evidence, not a silently
extrapolated value.

## Why This Matters

`docs/design.md` states the central design rule as "the tool never converts
absence of evidence into permission." Wind is the one environmental provider
that does exactly that. Weather is also the single most common reason a BVLOS
flight is cancelled, and the `weather` evidence category is one of the gated
checks a `GO` depends on — so a wind grid that silently answers for the wrong
continent is a fail-open hole in the middle of the fail-closed gate.

## Current gap

### 1. Out-of-coverage queries clamp to the nearest edge, silently

`_interp_index` (`bvlos_sim/estimator/environment/wind.py:104-113`) is explicit
about it:

```python
    Clamps: lower_index stays in [0, len-2] and fraction stays in [0.0, 1.0]
    so out-of-bounds queries extrapolate from the nearest edge cell.
```

Every axis — time, altitude, lat, lon — clamps. There is no warning, no
diagnostic, and no failure code: `grep -n "COVERAGE" bvlos_sim/estimator/core/enums.py`
returns `TERRAIN_COVERAGE_MISSING` and `POPULATION_COVERAGE_MISSING` and
nothing for wind.

The asymmetry is directly observable. Take
`examples/missions/pipeline_demo_001_go.yaml` (route near 52.0 N, 4.0 E) and
swap one asset for a synthetic grid covering Kansas (lat 38–39, lon −99 to −98),
roughly 7,400 km away:

| Swapped asset | Result |
|---|---|
| `wind_grid_file` | `✓ Weather limits PASS worst wind 2.24 m/s at leg 0` · `Warnings NONE` · **`Status: GO`, exit `0`** |
| `terrain_file` | `ERROR ... obstacle FAIL [TERRAIN_COVERAGE_MISSING]`, exit `11` |

Same mission, same distance out of coverage, opposite verdicts. The wind case
also passes `constraints.max_wind_mps: 10.0` on the strength of a number
measured over Kansas.

### 2. The documented fetch workflow produces single-point grids

`bvlos_sim/scripts/fetch_wind.py:27` sets:

```python
_SPATIAL_EPSILON_DEG = 1e-6
```

and builds the `lat`/`lon` axes as `centre ± _SPATIAL_EPSILON_DEG`
(`fetch_wind.py:171-176`). The wind-grid schema requires at least two strictly
increasing entries per axis, and this satisfies that requirement with a grid
about 0.2 m across. The script is honest about it — `fetch_wind.py:185` writes
`"spatial_model": "single-point constant field"` into the metadata — but
nothing reads that key:

```console
$ grep -rn "spatial_model" bvlos_sim/ | grep -v scripts
$
```

So every grid produced by the documented workflow (`fetch_all.py`,
`fetch_wind.py`, and the `examples/real_world/` recipe) is a point sample that
the estimator clamps across the entire mission area and reports as
`wind_provider_id: spatiotemporal_grid`. The provider id claims a spatial model
the data does not have.

The demo asset shipped in the repository is one of these:

```yaml
# examples/real_world/assets/wind_grid.yaml
axes:
  lat: [47.049999, 47.050001]     # 2e-6 deg ≈ 0.22 m across
  lon: [8.299999, 8.300001]
metadata:
  spatial_model: single-point constant field
```

The alpine route spans several kilometres. Every wind value in the flagship
real-data demo is the clamped edge of a 0.22 m box.

These two compound: without a coverage check, a single-point grid is
indistinguishable from real spatial coverage; with a coverage check, every grid
the tooling currently produces would fail. Neither half is shippable alone.

## Scope

- Add `WIND_COVERAGE_MISSING` to `FailureCode`, matching the terrain and
  population codes in kind and in fail-closed behaviour.
- Make `SpatiotemporalWindProvider` return an out-of-coverage signal instead of
  clamping the lat/lon (and optionally altitude/time) axes, and surface it as a
  structured failure at the query site rather than a bare exception.
- Decide the per-axis policy explicitly and document it: horizontal coverage
  should fail closed; altitude and time clamping may be defensible for a
  forecast that brackets the departure window, but the decision must be written
  down rather than inherited from an interpolation helper.
- Give `fetch_wind.py` a real spatial extent: a bounding box and step, like
  `fetch_terrain.py` already takes, so the produced grid covers the mission
  area. Keep a single-point mode only if it stamps something the estimator acts
  on.
- Either honour `metadata.spatial_model` in the provider (a single-point field
  is a constant field, and should report `wind_provider_id` accordingly) or
  stop writing a key nothing reads.
- Give `fetch_all.py` the same extent handling, and refresh
  `examples/real_world/assets/wind_grid.yaml` and the `examples/real_world/`
  recipe.

## Integration Requirements

- The change composes through the existing `WindProvider` protocol; no new
  asset schema version unless the extent fields require one.
- Constant and layered wind providers are unaffected — they declare no spatial
  extent and make no coverage claim.
- Scenario, Monte Carlo, and stochastic paths share the provider, so the
  coverage outcome must be representable in all three result contracts.
- Golden fixtures built on the current single-point demo grid change when the
  demo asset is refetched; that is a fixture update reviewed as a contract
  change.

## Acceptance Criteria

1. A mission whose route leaves the wind grid's horizontal extent reports
   `WIND_COVERAGE_MISSING` and cannot reach `GO`, matching the terrain
   behaviour above.
2. The Kansas-grid reproduction returns a non-`GO` verdict with a named
   coverage code instead of `Weather limits PASS`.
3. `fetch_wind.py` and `fetch_all.py` produce a grid whose lat/lon axes span the
   requested area, and a mission using a freshly fetched grid still passes.
4. `wind_provider_id` distinguishes a genuine spatiotemporal grid from a
   constant field, so the metadata cannot claim spatial fidelity the asset does
   not carry.
5. `docs/missions.md` documents the wind coverage contract next to the terrain
   one, and `examples/real_world/README.md` documents the new fetch extent
   arguments.

## Out of Scope

- Interpolating or synthesising wind outside the supplied grid.
- Live weather providers (Ticket 058 territory).
- Gust, visibility, and precipitation observations, which already fail closed
  through `WEATHER_DATA_UNAVAILABLE`.
