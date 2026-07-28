# Notice

bvlos-sim's own source code, documentation, and synthetic example data are
licensed under the [MIT License](./LICENSE).

Some files in this repository are **derived from third-party databases that
carry their own licence terms**. MIT does not and cannot relicense them. If you
redistribute this repository, a fork of it, or any output derived from these
files, the obligations below travel with you.

> **Two of the sources below carry conditions beyond attribution.** openAIP's
> data must remain free, but its published Data License permits bundling it in
> a paid application that does not exclusively sell the data. Open-Meteo's free
> API tier is non-commercial, so paid BVLOS preflight must use its customer API.
> Read [openAIP](#openaip--cc-by-nc-40) and
> [Open-Meteo](#open-meteo--cc-by-40-data-non-commercial-free-api) before
> putting either into a commercial workflow.

## OpenStreetMap — ODbL 1.0

| File | Retrieved via |
|---|---|
| `examples/real_world/assets/landing_zones.geojson` | Overpass API (`overpass-api.de`) |

Data © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors,
available under the
[Open Database License 1.0](https://opendatacommons.org/licenses/odbl/1-0/).

The ODbL is a share-alike licence for the *database*. In practice:

- Credit OpenStreetMap contributors wherever you show or publish the data or a
  work produced from it.
- If you publicly use an adapted version of the database, you must offer that
  adapted database under the ODbL as well.
- A map, report, or verdict produced *from* the data is a Produced Work: it
  needs the attribution, not the share-alike.

The same obligations apply to anything you fetch yourself with
`bvlos-sim/scripts/fetch_landing_zones.py`, `fetch_geofences.py --source
overpass`, or `fetch_obstacles.py` — all three query Overpass.

## openAIP — CC BY-NC 4.0

| File | Retrieved via |
|---|---|
| *(no openAIP data is committed to this repository)* | `fetch_geofences.py --source openaip` |

Airspace data © [openAIP](https://www.openaip.net/), available under a
[Creative Commons Attribution-NonCommercial 4.0 licence](https://creativecommons.org/licenses/by-nc/4.0/).
This is **not** the ODbL that covers the Overpass sources above.

- **Attribution is mandatory.** It must be clear to any user that the data is
  openAIP data or derived from it.
- **The data must remain free.** openAIP's published Data License permits
  shipping the data with paid/commercial applications so long as the
  application does not exclusively sell openAIP data (for example, as a paid
  monthly data update). Check the current openAIP terms for the intended use.

`bvlos_sim/scripts/fetch_geofences.py --source openaip` queries the openAIP
Core API (`api.core.openaip.net`) and needs a free key from your openAIP
profile page. The script prints this notice at fetch time and records
`licence: CC-BY-NC-4.0` in the written file's
`metadata`.

## Open-Meteo — CC BY 4.0 data, non-commercial free API

| File | Retrieved via |
|---|---|
| `examples/real_world/assets/wind_grid.yaml` | Open-Meteo historical forecast API (free tier) |

Weather data © [Open-Meteo](https://open-meteo.com/), available under the
[Creative Commons Attribution 4.0 International licence](https://creativecommons.org/licenses/by/4.0/).
Attribution is required when you redistribute the data or a work derived from
it. `bvlos_sim/scripts/fetch_wind.py` queries the same API.

**The free API is licensed for non-commercial use only, whatever the data
licence says.** From [Open-Meteo's terms](https://open-meteo.com/en/terms):
"You may only use the free API services for non-commercial purposes." The free
tier is additionally capped at 600 calls per minute, 5.000 per hour and 10.000
per day. CC BY 4.0 governs the *data* once you have it; the terms of service
govern your *access to the API*, and the two are separate obligations.

Preflight for a paid BVLOS operation is a commercial purpose. Subscribe to an
Open-Meteo plan and pass `--api-key` (or set `OPEN_METEO_API_KEY`) to
`fetch_wind.py` or `fetch_all.py`; the request then goes to the customer
endpoint (`customer-api.open-meteo.com`) and the written file records
`api_tier: commercial subscription (customer endpoint)` in its `metadata`. The
committed `wind_grid.yaml` above was fetched from the free tier.

## SRTM — public domain

| File | Retrieved via |
|---|---|
| `examples/real_world/assets/terrain.yaml` | `srtm.py`, from NASA SRTM tiles |

NASA Shuttle Radar Topography Mission elevation data is in the public domain.
No attribution is required, though crediting NASA/USGS is customary.
`bvlos_sim/scripts/fetch_terrain.py` uses the same source.

## Synthetic data

Everything under `data/` and the remaining files under `examples/` is synthetic,
authored for this repository, and covered by the MIT licence. It describes no
real airspace, aerodrome, or terrain, and must never be flown against.
