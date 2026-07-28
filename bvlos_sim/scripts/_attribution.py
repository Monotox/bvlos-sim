"""Licence notices for the third-party data the fetch scripts download.

The obligations travel with the data, not with this repository's MIT licence, so
whoever fetches a file has to be told at the moment they acquire it. Printing on
stderr keeps piped GeoJSON/YAML output clean.

Two sources carry non-commercial conditions. openAIP publishes its data under
CC BY-NC 4.0 and states that the data must remain free, while permitting it to
ship with a paid/commercial application that does not exclusively sell the
openAIP data. Open-Meteo's free API tier is non-commercial regardless of the CC
BY 4.0 licence on the returned data. Those conditions have to be visible at
fetch time rather than only in NOTICE.md.
"""

from __future__ import annotations

import sys

OPENSTREETMAP = (
    "Data (c) OpenStreetMap contributors, ODbL 1.0 "
    "<https://www.openstreetmap.org/copyright>. Credit OSM wherever you publish "
    "this data or anything derived from it; publishing an adapted database "
    "requires releasing it under the ODbL too."
)

OPENAIP = (
    "Airspace data (c) openAIP <https://www.openaip.net/>, CC BY-NC 4.0 "
    "<https://creativecommons.org/licenses/by-nc/4.0/>. Attribution is "
    "mandatory and openAIP data must remain free to use. openAIP's Data "
    "License permits bundling the data with paid/commercial applications so "
    "long as the application does not exclusively sell openAIP data (for "
    "example, as a paid data-update service); verify the current terms before "
    "distribution."
)

OPEN_METEO = (
    "Weather data (c) Open-Meteo <https://open-meteo.com/>, CC BY 4.0 "
    "<https://creativecommons.org/licenses/by/4.0/>. Attribution is required "
    "when you redistribute this data or a work derived from it. THE FREE API "
    "TIER IS NON-COMMERCIAL ONLY (<https://open-meteo.com/en/terms>: 'You may "
    "only use the free API services for non-commercial purposes', limits 600 "
    "per minute, 5000 per hour, 10000 per day). Commercial use needs a paid "
    "subscription; pass --api-key to route this fetcher at the customer "
    "endpoint."
)

SRTM = (
    "Elevation data from the NASA Shuttle Radar Topography Mission, public "
    "domain. No attribution required; crediting NASA/USGS is customary."
)

WORLDPOP = (
    "Population data (c) WorldPop <https://www.worldpop.org/>, CC BY 4.0 "
    "<https://creativecommons.org/licenses/by/4.0/>. Attribution is required "
    "when you redistribute this data or a work derived from it."
)

# Short machine-readable licence tags stamped into asset metadata alongside the
# human-readable notice printed to stderr. A file that outlives the terminal
# session it was fetched in still has to say what may be done with it.
OPENSTREETMAP_LICENCE = "ODbL-1.0"
OPENAIP_LICENCE = "CC-BY-NC-4.0"
OPEN_METEO_LICENCE = "CC-BY-4.0 (free API tier is non-commercial use only)"
SRTM_LICENCE = "public domain"
WORLDPOP_LICENCE = "CC-BY-4.0"


def print_attribution(notice: str) -> None:
    """Write a licence notice to stderr, so stdout stays machine-readable."""
    print(f"Attribution: {notice}", file=sys.stderr)


__all__ = [
    "OPENAIP",
    "OPENAIP_LICENCE",
    "OPENSTREETMAP",
    "OPENSTREETMAP_LICENCE",
    "OPEN_METEO",
    "OPEN_METEO_LICENCE",
    "SRTM",
    "SRTM_LICENCE",
    "WORLDPOP",
    "WORLDPOP_LICENCE",
    "print_attribution",
]
