# Data Assets

Static GeoJSON assets used by the pipeline demo missions.

| Path | Description |
|---|---|
| `geofences/demo.geojson` | One forbidden no-fly zone polygon north-east of the demo route. |
| `landing_zones/demo.geojson` | One grass landing zone point at the first waypoint. |
| `obstacles/demo.geojson` | One 45 m communications mast, clear of the demo route. |

All of it is synthetic and MIT-licensed. It describes no real airspace or
structure and must never be flown against. Data you fetch yourself carries the
third-party terms in [NOTICE.md](../NOTICE.md).

These files are referenced from mission YAMLs via relative paths such as:

```yaml
assets:
  geofences_file: ../../data/geofences/demo.geojson
  landing_zones_file: ../../data/landing_zones/demo.geojson
```

## Real-world assets

For real-world operations use the fetch scripts to download live data. Each
takes a bounding box as four positional arguments — `lat_min lat_max lon_min
lon_max` — not a centre point and radius:

```bash
uv sync --extra scripts

uv run python bvlos_sim/scripts/fetch_geofences.py 51.9 52.1 3.9 4.1 \
  --source overpass \
  --output data/geofences/my_area.geojson

uv run python bvlos_sim/scripts/fetch_landing_zones.py 51.9 52.1 3.9 4.1 \
  --output data/landing_zones/my_area.geojson
```

`fetch_geofences.py --source openaip` needs an API key
(`--api-key KEY`, or `$OPENAIP_API_KEY`) and returns data licensed CC BY-NC
4.0; openAIP permits bundling it with a paid application when the application
does not exclusively sell the data. The default keyless `--source overpass`
path shown above returns
way-based airspace only and skips relation-based zones, which is most CTR/TMA
coverage. When a fetch finds zero features the script refuses to write the file
and exits `1`; pass `--allow-empty` only for an area that genuinely has no
keep-out airspace.

Both scripts accept `--overpass-url` to target a self-hosted or commercial
Overpass instance instead of the public one, and record where the data came
from in the written file's provenance metadata.

See `examples/real_world/` for a pre-fetched Alpine example, and its
[README](../examples/real_world/README.md) for the terrain and wind fetchers.
