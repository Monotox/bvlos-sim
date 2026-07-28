"""Fetch airspace geofences and write a geofences.geojson for the estimator.

Primary source: openAIP Core API (needs a free API key: `--source openaip
--api-key KEY`, or set OPENAIP_API_KEY).
Fallback: Overpass API (keyless, way-based airspace only).

The estimator's geofence kinds are `forbidden` (keep out) and `required` (stay
in) — there is no advisory kind. This fetcher therefore writes keep-out zones
only: airspace an uncoordinated BVLOS flight must not enter without a clearance
it does not have. Airspace that is not a keep-out is skipped rather than written
under a kind that would misstate it.

openAIP data is CC BY-NC 4.0, not the ODbL this fetcher once printed for both
sources. openAIP's published Data License says the data must remain free and
may be bundled with a paid/commercial application provided the application does
not exclusively sell openAIP data; see NOTICE.md.
"""

import argparse
import json
import os
import sys
from pathlib import Path

try:
    import requests
except ImportError:
    requests = None  # type: ignore[assignment]

try:
    from . import _overpass
except ImportError:
    import _overpass  # type: ignore[no-redef]  # executed as a script

try:  # package import
    from ._attribution import (
        OPENAIP,
        OPENAIP_LICENCE,
        OPENSTREETMAP,
        OPENSTREETMAP_LICENCE,
        print_attribution,
    )
    from ._provenance import asset_metadata
except ImportError:  # executed as a script
    from _attribution import (  # type: ignore[no-redef]
        OPENAIP,
        OPENAIP_LICENCE,
        OPENSTREETMAP,
        OPENSTREETMAP_LICENCE,
        print_attribution,
    )
    from _provenance import asset_metadata  # type: ignore[no-redef]

_MISSING_REQUESTS = (
    "'requests' package not installed; run: pip install 'bvlos-sim[scripts]'"
)

# api.openaip.net does not resolve (verified: "No address associated with
# hostname" from several resolvers). The live service is the Core API, whose
# own OpenAPI document declares https://api.core.openaip.net/api as the only
# production server:
# https://api.core.openaip.net/api/system/specs/v1/schema.json
_OPENAIP_URL = "https://api.core.openaip.net/api/airspaces"
_OPENAIP_KEY_ENV = "OPENAIP_API_KEY"
# The Core API's airspace list is paginated; `limit` defaults to 1000 server
# side. Asking for it explicitly keeps the page count predictable.
_OPENAIP_PAGE_LIMIT = 1000
# A guard against an endpoint that never stops advertising a next page. Hitting
# it aborts rather than writing the pages fetched so far: a silently truncated
# airspace file is worse than no airspace file.
_OPENAIP_MAX_PAGES = 100

_OVERPASS_URL = _overpass.DEFAULT_URL

# Airspace an uncoordinated BVLOS flight must stay out of. Class A, B, C and D
# all need an ATC clearance the flight has not obtained, so they are keep-outs
# in exactly the same operational sense as restricted, prohibited and danger
# areas:
#
#   * Class A — "Operations may be conducted only under an ATC clearance
#     received prior to entering the airspace" (14 CFR 91.135(a),
#     https://www.ecfr.gov/current/title-14/section-91.135);
#   * Class B — "The operator must receive an ATC clearance from the ATC
#     facility having jurisdiction for that area before operating an aircraft
#     in that area" (14 CFR 91.131(a)(1),
#     https://www.ecfr.gov/current/title-14/section-91.131);
#   * and for a small UAS specifically, "No person may operate a small unmanned
#     aircraft in Class B, Class C, or Class D airspace … unless that person has
#     prior authorization from Air Traffic Control" (14 CFR 107.41,
#     https://www.ecfr.gov/current/title-14/section-107.41).
#
# That argument is the same one this list already made for C and D, so leaving
# A and B out wrote no forbidden zone at all for the busiest airspace there is —
# in the US, Class B runs from the surface to 10,000 ft around the primary
# airports — while the file still looked complete.
#
# Class E is deliberately not here. 14 CFR 107.41 covers only the *surface
# area* of Class E designated for an airport, which neither source labels
# distinguishably from the Class E that blankets everything above 1,200 ft AGL;
# writing all of Class E as `forbidden` would ground missions in ordinary
# airspace. See the coverage caveat in the written metadata.
#
# openAIP records the ICAO class under `icaoClass` and the area type under
# `type`, both as integer enums; Overpass tags both as `icao:class`, where R
# and P are restricted and prohibited areas.
_KEEP_OUT_LABELS = {"A", "B", "C", "D", "RESTRICTED", "PROHIBITED", "DANGER"}
_OVERPASS_KEEP_OUT_CLASSES = {"A", "B", "C", "D", "R", "P"}
_KEEP_OUT_KIND = "forbidden"
_SUPPORTED_GEOMETRY_TYPES = {"Polygon", "MultiPolygon"}

# openAIP transmits `icaoClass` and `type` as integers, not names. Decoding
# them here is what makes the keep-out test above fire at all: comparing the
# raw integer against a set of strings never matches, so a corrected host on
# its own would have written an empty airspace file for every area on earth.
# Both tables are transcribed from the Core API schema linked above.
_OPENAIP_ICAO_CLASSES = {
    0: "A",
    1: "B",
    2: "C",
    3: "D",
    4: "E",
    5: "F",
    6: "G",
    8: "SUA",
}
_OPENAIP_TYPES = {
    0: "OTHER",
    1: "RESTRICTED",
    2: "DANGER",
    3: "PROHIBITED",
    4: "CTR",
    5: "TMZ",
    6: "RMZ",
    7: "TMA",
    8: "TRA",
    9: "TSA",
    10: "FIR",
    11: "UIR",
    12: "ADIZ",
    13: "ATZ",
    14: "MATZ",
    15: "AIRWAY",
    16: "MTR",
    17: "ALERT",
    18: "WARNING",
    19: "PROTECTED",
    20: "HTZ",
    21: "GLIDING_SECTOR",
    22: "TRP",
    23: "TIZ",
    24: "TIA",
    25: "MTA",
    26: "CTA",
    27: "ACC",
    28: "SPORT_RECREATION",
    29: "LOW_ALTITUDE_OVERFLIGHT_RESTRICTION",
    30: "MRT",
    31: "TFR",
    32: "VFR_SECTOR",
    33: "FIS_SECTOR",
    34: "LTA",
    35: "UTA",
    36: "MCTR",
}

_SOURCE_TIME_WINDOW_KEYS = {
    "active_from": ("active_from", "activeFrom", "valid_from", "validFrom"),
    "active_until": ("active_until", "activeUntil", "valid_until", "validUntil"),
    "recurrence": ("recurrence",),
}


class OpenAipError(RuntimeError):
    """Raised when an openAIP request fails or returns an unusable payload."""


def _object_dict(value: object) -> dict[str, object]:
    """Return a string-keyed dict when value is object-like."""
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items()}


def _object_list(value: object) -> list[object]:
    """Return value when it is a list."""
    if not isinstance(value, list):
        return []
    return value


def _source_time_window(source: dict[str, object]) -> dict[str, str]:
    """Return the source's own activation window, for audit only.

    These values used to be written as the estimator's `active_from`,
    `active_until` and `recurrence` properties, which are *binding*: a zone
    whose window does not overlap the flight is dropped from route conflict
    checks entirely. That failed open. A restricted area whose openAIP
    `activeUntil` had lapsed silently stopped blocking the route, while the
    very same feature recorded `time_scope_resolved: false` and the SORA layer
    — reading one file, reaching the opposite conclusion — correctly kept
    treating the zone's scope as unresolved and advisory.

    Fail closed instead: the fetcher no longer manufactures a binding exemption
    out of source metadata it cannot verify. It has no ground to. openAIP's
    schema documents `activeFrom`/`activeUntil` as bare date-times with no
    stated semantics, and puts the actual recurring schedule in a separate
    `hoursOfOperation` object plus a `byNotam` flag that this fetcher does not
    read at all (https://api.core.openaip.net/api/schemas/response/airspace/
    airspace-schema.json). A lapsed `activeUntil` in a crowd-sourced dataset
    with no currency guarantee is evidence the record may be stale, which is a
    reason to keep the keep-out, not to drop it. The window is preserved
    verbatim under `airspace_class_source_scope` so a reviewer still sees it,
    exactly as the unconvertible vertical limits are.

    Hand-authored geofence files can still set the binding properties; the
    estimator's support for them is unchanged. Only this fetcher stops
    inventing them.
    """
    window: dict[str, str] = {}
    for target_key, source_keys in _SOURCE_TIME_WINDOW_KEYS.items():
        raw_value = next(
            (source[key] for key in source_keys if key in source),
            None,
        )
        if raw_value is not None:
            window[target_key] = str(raw_value)
    return window


def _openaip_records(payload: dict[str, object]) -> list[object]:
    """Return the airspace records from either response envelope.

    The Core API answers a list query with a paginated envelope whose records
    live under `items`; a GeoJSON export answers with `features`. Both are
    accepted so a proxy or a future GeoJSON endpoint keeps working, and a
    payload with neither raises rather than being read as "no airspace here".
    """
    for key in ("items", "features"):
        records = payload.get(key)
        if isinstance(records, list):
            return records
    raise OpenAipError(
        "openAIP response contained neither an 'items' nor a 'features' list; "
        f"got keys {sorted(payload)}. Refusing to read that as empty airspace."
    )


def _openaip_page(
    url: str,
    *,
    bbox: str,
    api_key: str,
    page: int,
) -> dict[str, object]:
    """Fetch one page of the openAIP airspace list."""
    if requests is None:
        raise RuntimeError(_MISSING_REQUESTS)
    params = {"bbox": bbox, "page": page, "limit": _OPENAIP_PAGE_LIMIT}
    headers = {
        "x-openaip-api-key": api_key,
        "User-Agent": "bvlos-sim/fetch_geofences (github.com/Monotox/bvlos-sim)",
    }
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=60)
    except OSError as exc:  # requests connection errors and timeouts
        raise OpenAipError(f"openAIP request to {url} failed: {exc}") from exc
    status = int(getattr(resp, "status_code", 200))
    if status >= 400:
        raise OpenAipError(_openaip_status_message(url, status, _server_message(resp)))
    payload = _object_dict(resp.json())
    if not payload:
        raise OpenAipError(f"openAIP response from {url} was not a JSON object")
    return payload


def _server_message(resp: object) -> str:
    """Return openAIP's own error text, when the body carries one."""
    json_method = getattr(resp, "json", None)
    if json_method is None:
        return ""
    try:
        message = _object_dict(json_method()).get("message")
    except (TypeError, ValueError):  # non-JSON body, e.g. a CDN error page
        return ""
    return "" if message is None else str(message)


def _openaip_status_message(url: str, status: int, server_message: str = "") -> str:
    """Return an actionable message for an openAIP error status."""
    suffix = f" openAIP said: {server_message}" if server_message else ""
    if status in (401, 403):
        return (
            f"openAIP rejected the API key (HTTP {status}). Create a key on "
            "your profile page at https://www.openaip.net and pass it with "
            f"--api-key or ${_OPENAIP_KEY_ENV}.{suffix}"
        )
    if status == 400:
        return (
            "openAIP rejected the request (HTTP 400). The bbox endpoint caps "
            "the width, height and area it will serve — narrow the bounding "
            f"box and fetch the area in parts.{suffix}"
        )
    if status == 429:
        return (
            "openAIP rate limit reached (HTTP 429); the bbox endpoint is rate "
            f"limited. Retry later or narrow the bounding box.{suffix}"
        )
    return f"openAIP request to {url} failed with HTTP {status}.{suffix}"


def _openaip_features(
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
    api_key: str,
    *,
    url: str | None = None,
) -> list[dict[str, object]]:
    """Fetch every page of openAIP airspace in the bbox as geofence Features.

    The list endpoint is paginated. Reading page 1 only would silently drop
    airspace, so this walks `nextPage`/`totalPages` to the end and aborts if
    the endpoint keeps advertising more pages than `_OPENAIP_MAX_PAGES`.
    """
    if requests is None:
        raise RuntimeError(_MISSING_REQUESTS)
    endpoint = url or _OPENAIP_URL
    bbox = f"{lon_min},{lat_min},{lon_max},{lat_max}"
    features: list[dict[str, object]] = []
    page = 1
    while True:
        payload = _openaip_page(endpoint, bbox=bbox, api_key=api_key, page=page)
        records = _openaip_records(payload)
        features.extend(
            feature
            for record in records
            if (feature := _openaip_feature(_object_dict(record))) is not None
        )
        next_page = _openaip_next_page(payload, page=page, records=len(records))
        if next_page is None:
            return features
        if next_page > _OPENAIP_MAX_PAGES:
            raise OpenAipError(
                f"openAIP paginated past {_OPENAIP_MAX_PAGES} pages for this "
                "bbox; refusing to write a partial airspace file. Narrow the "
                "bounding box and fetch the area in parts."
            )
        page = next_page


def _openaip_next_page(
    payload: dict[str, object], *, page: int, records: int
) -> int | None:
    """Return the next page to request, or None when the list is exhausted."""
    next_page = payload.get("nextPage")
    if isinstance(next_page, int) and not isinstance(next_page, bool):
        return next_page if next_page > page else None
    total_pages = payload.get("totalPages")
    if isinstance(total_pages, int) and not isinstance(total_pages, bool):
        return page + 1 if page < total_pages else None
    # No pagination fields at all (a plain GeoJSON body): one page is all
    # there is. A full page with no cursor would be a silent truncation, so
    # say so rather than guessing.
    if records >= _OPENAIP_PAGE_LIMIT:
        raise OpenAipError(
            "openAIP returned a full page with no pagination fields; cannot "
            "tell whether airspace was truncated. Narrow the bounding box."
        )
    return None


def _openaip_feature(record: dict[str, object]) -> dict[str, object] | None:
    """Convert a single openAIP airspace record to estimator geofence GeoJSON."""
    geometry, properties = _openaip_record_parts(record)
    if geometry.get("type") not in _SUPPORTED_GEOMETRY_TYPES:
        return None

    kind = _openaip_kind(properties)
    if kind is None:
        return None

    name_value = properties.get("name")
    name = "Unknown" if name_value is None else str(name_value)
    output_properties = {
        "kind": kind,
        "name": name,
        "airspace_class": _openaip_airspace_class(properties),
    }
    source_scope = _openaip_source_scope(properties)
    if source_scope:
        output_properties["airspace_class_source_scope"] = source_scope
    feature: dict[str, object] = {
        "type": "Feature",
        "geometry": geometry,
        "properties": output_properties,
    }
    source_id = properties.get("_id", record.get("id"))
    if not isinstance(source_id, bool) and isinstance(source_id, str | int):
        normalized_id = str(source_id).strip()
        if normalized_id:
            feature["id"] = f"openaip-{normalized_id}"
    return feature


def _openaip_source_scope(properties: dict[str, object]) -> dict[str, object]:
    """Preserve source scope that cannot safely become estimator AMSL/time bounds.

    openAIP vertical limits combine a value, unit and reference datum. MSL,
    AGL and flight-level records cannot all be converted to the estimator's
    AMSL fields without terrain or pressure context. Retain the exact objects
    for audit instead of dropping them or guessing; SORA class evidence treats
    the resulting altitude/time relevance as unresolved and advisory.

    The source activation window is retained here for the same reason and on
    the same terms — see `_source_time_window`. Keeping it inside this object
    is what makes `time_scope_resolved: false` true of the whole feature: no
    binding time property is written anywhere else in it.
    """

    scope: dict[str, object] = {
        "vertical_scope_resolved": False,
        "time_scope_resolved": False,
    }
    for source_key, target_key in (
        ("lowerLimit", "lower_limit"),
        ("upperLimit", "upper_limit"),
    ):
        if source_key in properties:
            scope[target_key] = properties[source_key]
    time_window = _source_time_window(properties)
    if time_window:
        scope["source_time_window"] = time_window
    return scope


def _openaip_record_parts(
    record: dict[str, object],
) -> tuple[dict[str, object], dict[str, object]]:
    """Split an openAIP record into (geometry, attributes).

    A Core API `items` entry is flat: `geometry` sits beside `name`, `type` and
    `icaoClass`. A GeoJSON `features` entry nests the same attributes under
    `properties`. Both shapes reduce to the same pair here.
    """
    geometry = _object_dict(record.get("geometry"))
    properties = _object_dict(record.get("properties"))
    return geometry, properties or record


def _openaip_icao_class(properties: dict[str, object]) -> str:
    """Return the openAIP ICAO class as a letter, decoding the integer enum."""
    raw_class = properties.get("icaoClass")
    if raw_class is None or isinstance(raw_class, bool):
        return ""
    if isinstance(raw_class, int):
        return _OPENAIP_ICAO_CLASSES.get(raw_class, "")
    return str(raw_class).strip().upper()


def _openaip_type(properties: dict[str, object]) -> str:
    """Return the openAIP area type as a name, decoding the integer enum."""
    raw_type = properties.get("type")
    if raw_type is None or isinstance(raw_type, bool):
        return ""
    if isinstance(raw_type, int):
        return _OPENAIP_TYPES.get(raw_type, "")
    return str(raw_type).strip().upper()


def _overpass_airspace_class(tags: dict[str, object]) -> str:
    """Return the Overpass icao:class tag exactly as the source recorded it."""
    raw_class = tags.get("icao:class")
    return "" if raw_class is None else str(raw_class)


def _openaip_airspace_class(properties: dict[str, object]) -> str:
    """Return the airspace class label kept alongside the geofence kind.

    The original intent — "an operator reading the geofence file can still tell
    a class D control zone from a prohibited area after both were mapped to the
    same kind" — is preserved, but copying the source value verbatim no longer
    serves it: openAIP transmits `icaoClass` and `type` as integers, so
    "exactly as the source recorded it" would write `airspace_class: 3` and
    leave the reviewer to guess between class D and a prohibited area. The
    enums are decoded to their documented names instead.

    An airspace with a real ICAO class reports that letter. Restricted,
    prohibited and danger areas carry `icaoClass: 8` (Unclassified / SUA), so
    they report their area type, which is the informative half.
    """
    icao_class = _openaip_icao_class(properties)
    if icao_class and icao_class != "SUA":
        return icao_class
    return _openaip_type(properties) or icao_class


def _openaip_kind(properties: dict[str, object]) -> str | None:
    """Map an openAIP airspace record to a geofence kind, or None to skip it.

    The openAIP query is not class-filtered, so it returns everything in the
    bounding box down to uncontrolled class G. Only keep-out airspace becomes a
    `forbidden` zone; the rest is skipped, because writing it as `forbidden`
    would ground missions in ordinary airspace and there is no other kind that
    means "fly here with care".
    """
    if _openaip_icao_class(properties) in _KEEP_OUT_LABELS:
        return _KEEP_OUT_KIND
    if _openaip_type(properties) in _KEEP_OUT_LABELS:
        return _KEEP_OUT_KIND
    return None


def _overpass_elements(
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
    *,
    url: str | None = None,
) -> list[dict[str, object]]:
    """Call Overpass API and return raw element list."""
    if requests is None:
        raise RuntimeError(_MISSING_REQUESTS)
    bbox = f"{lat_min},{lon_min},{lat_max},{lon_max}"
    query = (
        "[out:json];\n"
        "(\n"
        f'  way["boundary"="aeronautical"]["icao:class"~"^(A|B|C|D|R|P)$"]({bbox});\n'
        ");\n"
        "out geom;\n"
    )
    headers = {"User-Agent": "bvlos-sim/fetch_geofences (github.com/Monotox/bvlos-sim)"}
    resp = _overpass.post_with_retry(
        url or _overpass.default_endpoint(),
        data={"data": query},
        headers=headers,
        timeout=60,
    )
    payload: object = resp.json()
    elements = _object_list(_object_dict(payload).get("elements"))
    return [_object_dict(element) for element in elements if isinstance(element, dict)]


def _way_to_feature(element: dict[str, object]) -> dict[str, object] | None:
    """Convert a single Overpass way element to a GeoJSON Feature or None."""
    if element.get("type") != "way":
        return None

    tags = _object_dict(element.get("tags"))
    kind = _overpass_kind(tags)
    if kind is None:
        return None

    geometry = _object_list(element.get("geometry"))
    coordinates = [_node_coordinate(node) for node in geometry]
    non_null: list[list[float]] = [c for c in coordinates if c is not None]
    if len(non_null) < 3:
        return None

    ring = non_null
    if ring[0] != ring[-1]:
        ring.append(ring[0])

    properties: dict[str, object] = {
        "kind": kind,
        "name": _overpass_name(tags),
        "airspace_class": _overpass_airspace_class(tags),
    }
    # Same fail-closed rule as the openAIP path: an OSM activation tag is
    # recorded, never turned into a binding exemption from conflict checks.
    time_window = _source_time_window(tags)
    if time_window:
        properties["airspace_class_source_scope"] = {
            "vertical_scope_resolved": False,
            "time_scope_resolved": False,
            "source_time_window": time_window,
        }
    feature: dict[str, object] = {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [ring]},
        "properties": properties,
    }
    source_id = element.get("id")
    if not isinstance(source_id, bool) and isinstance(source_id, str | int):
        normalized_id = str(source_id).strip()
        if normalized_id:
            feature["id"] = f"osm-way-{normalized_id}"
    return feature


def _node_coordinate(node: object) -> list[float] | None:
    """Convert an Overpass geometry node to a lon-lat coordinate."""
    node_dict = _object_dict(node)
    lat = node_dict.get("lat")
    lon = node_dict.get("lon")
    if not isinstance(lat, int | float) or isinstance(lat, bool):
        return None
    if not isinstance(lon, int | float) or isinstance(lon, bool):
        return None
    return [float(lon), float(lat)]


def _overpass_kind(tags: dict[str, object]) -> str | None:
    """Map an Overpass icao:class tag to a geofence kind, or None to skip it.

    The Overpass query already restricts the result to classes A, B, C, D, R
    and P, so every element that reaches this function is normally a keep-out.
    The membership test is still applied so a hand-built or future query cannot
    smuggle uncontrolled airspace into the file as a keep-out zone.
    """
    if _overpass_airspace_class(tags).upper() in _OVERPASS_KEEP_OUT_CLASSES:
        return _KEEP_OUT_KIND
    return None


def _overpass_name(tags: dict[str, object]) -> str:
    """Return Overpass display name for a geofence."""
    name = tags.get("name")
    if name is not None:
        return str(name)
    class_name = tags.get("icao:class")
    if class_name is not None:
        return str(class_name)
    return "Unknown"


def _empty_features_error(source: str) -> str:
    """Return the refusal message for a fetch that produced zero features."""
    message = (
        "Error: no geofence features found; refusing to write an empty "
        "airspace file. "
    )
    if source == "overpass":
        message += (
            "Overpass returns way-based airspace only and skips relation-based "
            "zones (most CTR/TMA); retry with --source openaip for complete "
            "coverage, or pass "
        )
    else:
        message += "Pass "
    return message + "--allow-empty if the area genuinely has no keep-out airspace."


def _geofence_metadata(args: argparse.Namespace, *, endpoint: str) -> dict[str, object]:
    """Return the provenance block stamped into the written FeatureCollection."""
    openaip = args.source == "openaip"
    return asset_metadata(
        source="openAIP" if openaip else "OpenStreetMap via Overpass",
        source_url=endpoint,
        licence=OPENAIP_LICENCE if openaip else OPENSTREETMAP_LICENCE,
        extra={
            "bbox": {
                "lat_min": args.lat_min,
                "lat_max": args.lat_max,
                "lon_min": args.lon_min,
                "lon_max": args.lon_max,
            },
            "keep_out_policy": sorted(_KEEP_OUT_LABELS)
            if openaip
            else sorted(_OVERPASS_KEEP_OUT_CLASSES),
            "coverage_caveat": (
                (
                    "openAIP airspace within the requested bbox; only the "
                    "classes and area types in keep_out_policy are written"
                    if openaip
                    else "Overpass way-based airspace only; relation-based "
                    "zones (most CTR/TMA) are not present, and only the "
                    "classes in keep_out_policy are written"
                )
                # Named because its absence is otherwise invisible: neither
                # source labels the surface area of Class E designated for an
                # airport (14 CFR 107.41) distinguishably from the Class E
                # that blankets everything above 1,200 ft AGL, so no Class E
                # is written and that one keep-out has to be checked by hand.
                + ". Class E is not written at all, so a Class E surface area "
                "around an airport is absent from this file"
            ),
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lat_min", type=float)
    parser.add_argument("lat_max", type=float)
    parser.add_argument("lon_min", type=float)
    parser.add_argument("lon_max", type=float)
    parser.add_argument("--source", choices=["openaip", "overpass"], default="overpass")
    parser.add_argument(
        "--api-key",
        default=None,
        metavar="KEY",
        help=(
            "openAIP API key (required with --source openaip). Defaults to "
            f"${_OPENAIP_KEY_ENV}."
        ),
    )
    parser.add_argument(
        "--openaip-url",
        default=None,
        metavar="URL",
        help=f"openAIP airspace endpoint (default: {_OPENAIP_URL})",
    )
    parser.add_argument(
        "--overpass-url",
        default=None,
        metavar="URL",
        help=(
            "Overpass endpoint to query; use a self-hosted or commercial "
            f"instance instead of the public one. Defaults to "
            f"${_overpass.ENDPOINT_ENV_VAR}, then {_overpass.DEFAULT_URL}"
        ),
    )
    parser.add_argument("--output", default="geofences.geojson", metavar="PATH")
    parser.add_argument(
        "--allow-empty",
        action="store_true",
        help="Write the output file even when zero geofence features are found",
    )
    args = parser.parse_args()

    if requests is None:
        sys.exit(f"Error: {_MISSING_REQUESTS}")

    if args.lat_min >= args.lat_max:
        sys.exit("Error: lat_min must be less than lat_max")
    if args.lon_min >= args.lon_max:
        sys.exit("Error: lon_min must be less than lon_max")

    api_key = args.api_key or os.environ.get(_OPENAIP_KEY_ENV, "")
    if args.source == "openaip" and not api_key:
        sys.exit(
            "Error: --source=openaip needs an API key; pass --api-key or set "
            f"${_OPENAIP_KEY_ENV}. Free keys are created on your profile page "
            "at https://www.openaip.net."
        )

    if args.source == "openaip":
        endpoint = args.openaip_url or _OPENAIP_URL
        print(
            f"Querying openAIP for airspace geofences in "
            f"lat [{args.lat_min}, {args.lat_max}] "
            f"lon [{args.lon_min}, {args.lon_max}] …"
        )
        try:
            features = _openaip_features(
                args.lat_min,
                args.lat_max,
                args.lon_min,
                args.lon_max,
                api_key,
                url=endpoint,
            )
        except (OpenAipError, RuntimeError, ValueError) as exc:
            sys.exit(f"Error: {exc}")
    else:
        endpoint = args.overpass_url or _overpass.default_endpoint()
        print(
            f"Querying Overpass for airspace geofences in "
            f"lat [{args.lat_min}, {args.lat_max}] "
            f"lon [{args.lon_min}, {args.lon_max}] …"
        )
        try:
            elements = _overpass_elements(
                args.lat_min,
                args.lat_max,
                args.lon_min,
                args.lon_max,
                url=endpoint,
            )
        except _overpass.OverpassError as exc:
            sys.exit(f"Error: {exc}")
        print(
            "Warning: Overpass path returns way-based airspace only; "
            "relation-based zones (most CTR/TMA) are skipped. "
            "Use --source openaip for broader structured coverage, then verify "
            "the result against current authoritative AIP, NOTAM/TFR and UAS "
            "geo-zone sources; neither fetch path is complete or current.",
            file=sys.stderr,
        )
        features = [
            feature
            for element in elements
            if (feature := _way_to_feature(element)) is not None
        ]

    if not features and not args.allow_empty:
        sys.exit(_empty_features_error(args.source))

    geojson = {
        "type": "FeatureCollection",
        "metadata": _geofence_metadata(args, endpoint=endpoint),
        "features": features,
    }

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(geojson, indent=2), encoding="utf-8")
    print(f"Wrote {out} ({len(features)} features)")
    print_attribution(OPENAIP if args.source == "openaip" else OPENSTREETMAP)


if __name__ == "__main__":
    main()
