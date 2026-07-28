"""Fetch Open-Meteo wind over a bounding box and write a wind_grid.yaml.

Takes the same `lat_min lat_max lon_min lon_max step_deg` positionals as
`fetch_terrain.py` and samples every grid point in one batched request, so the
written `lat`/`lon` axes span the area the mission is flown in. That matters
because `SpatiotemporalWindProvider` fails closed outside a grid's declared
extent (`WIND_COVERAGE_MISSING`): a grid narrower than the route is not a
conservative approximation, it is a mission that cannot be estimated.

Resolution is not free. Open-Meteo's generic endpoint uses a location-dependent
"best match" assembled from regional and global models. Its current
documentation spans roughly 1--25 km by model and region, and its JSON response
does not identify a native resolution. A 0.1-degree lattice can therefore
under-sample a 1--2 km regional model or repeat a coarser source grid cell. The
default is a practical global-scale sampling interval, not a resolution claim:
every asset records it separately from the grid-cell centres Open-Meteo actually
returned. `metadata.step_deg` is an application/sampling step, never a claim
about native model resolution.

The four API wind heights are AGL at each requested location, but the asset
schema has one shared AMSL altitude axis. Each location's profile is therefore
linearly interpolated onto the intersection of the AMSL ranges covered by all
locations. No vertical extrapolation is permitted; a box with 160 m or more of
relief leaves no shared interval worth writing and is rejected. The operator
must reduce the operating area, assess distinct areas separately, or
deliberately choose the single-point constant-field approximation.

Open-Meteo's free API tier is non-commercial only
(<https://open-meteo.com/en/terms>: "You may only use the free API services for
non-commercial purposes", 600/min, 5000/hour, 10000/day). Preflight for a
commercial BVLOS operation is a commercial purpose, so `--api-key` (or
$OPEN_METEO_API_KEY) routes the request at the paid customer endpoint instead.
The CC BY 4.0 licence on the data itself is unaffected either way.

The written grid records when it was fetched and the wall-clock window the
forecast covers, so a thirteen-month-old forecast stops looking like this
morning's.
"""

import argparse
import math
import os
import sys
from collections.abc import Sequence
from datetime import date
from datetime import datetime
from datetime import timedelta
from pathlib import Path

import yaml

try:
    import requests
except ImportError:
    requests = None  # type: ignore[assignment]

try:  # package import
    from ._attribution import OPEN_METEO, OPEN_METEO_LICENCE, print_attribution
    from ._provenance import asset_metadata
except ImportError:  # executed as a script
    from _attribution import (  # type: ignore[no-redef]
        OPEN_METEO,
        OPEN_METEO_LICENCE,
        print_attribution,
    )
    from _provenance import asset_metadata  # type: ignore[no-redef]

_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
_HISTORICAL_FORECAST_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"
# Paid subscribers get the same API on a "customer-" prefixed host, keyed with
# an `apikey` query parameter: https://open-meteo.com/en/docs, /en/pricing.
_CUSTOMER_FORECAST_URL = "https://customer-api.open-meteo.com/v1/forecast"
_CUSTOMER_HISTORICAL_FORECAST_URL = (
    "https://customer-historical-forecast-api.open-meteo.com/v1/forecast"
)
_API_KEY_ENV = "OPEN_METEO_API_KEY"
_FREE_TIER = "free (non-commercial use only)"
_COMMERCIAL_TIER = "commercial subscription (customer endpoint)"
_HISTORICAL_FORECAST_START = date(2022, 1, 1)
_ALTITUDES_M = [10, 80, 120, 180]
_MODEL_SELECTION = "best_match (Open-Meteo automatic model selection)"
_CELL_SELECTION = "nearest"

# Smallest common AMSL band worth writing an altitude axis for, in metres.
#
# Rejecting only a mathematically empty interval was not enough: 169.999 m of
# relief left `[179.999, 180.0]`, a 1 mm-tall axis. That grid loads, reports
# success and gets listed as an asset, but its ceiling is min(elevation)+180 by
# construction, so over the high ground in its own box every query at a real
# operating height fails closed — 30, 60 and 120 m AGL over the 169.999 m
# corner all raise WindCoverageUnavailable. It is also a constant field wearing
# a profile's label: both ends interpolate the same pair of source levels.
#
# The floor is the lowest level Open-Meteo publishes, 10 m AGL, rather than a
# round number: that is the finest height this product resolves, so a common
# interval thinner than it cannot carry vertical structure the source contains.
# It tightens the refusal threshold from 170 m of relief to 160 m, which is
# strictly more conservative than the 170 m figure
# `bvlos_sim/estimator/environment/wind.py` derives its below-floor clamp
# tolerance from, so that derivation stays a safe over-estimate.
_MIN_COMMON_ALTITUDE_BAND_M = float(_ALTITUDES_M[0])

# The `--single-point` escape hatch is not called `--single-point` everywhere:
# `fetch_all.py` exposes the same behaviour as `--wind-single-point`. The
# relief refusal names a remedy, so it has to name the flag of the command the
# operator actually ran; `fetch_all` printing "use --single-point" handed them
# a flag that errors out.
_SINGLE_POINT_FLAG = "--single-point"

# Open-Meteo documents model resolution across roughly 1--25 km. A 0.1-degree
# sampling lattice is a practical global-scale default, but it under-samples
# fine regional models and may repeat coarser cells. It is not a native
# model-grid declaration (especially for longitude at high latitude), which is
# why the returned source-cell centres are persisted separately in metadata.
_DEFAULT_STEP_DEG = 0.1

# Coordinates per request. The wall is the URI, not the API. Measured against
# api.open-meteo.com on 2026-07-26 with this hourly variable list: 300
# coordinates is a 7.3 kB URL and succeeds, 350 is 8.5 kB and nginx answers
# "414 Request-URI Too Large". 100 keeps a batch near 2.6 kB, leaving room for
# an apikey and for coordinates that print longer than these did.
_MAX_COORDS_PER_REQUEST = 100

# Keep a hostile or accidental world-sized 0.01-degree box from allocating
# hundreds of millions of coordinate tuples before the API can reject it. The
# free endpoint has a stricter per-minute bound below; this absolute cap also
# applies to paid requests so a single authoring command remains bounded.
_MAX_GRID_POINTS = 10_000

# Open-Meteo weights a multi-coordinate request per location, so batching alone
# does not buy quota. Measured on 2026-07-26: 748 coordinates spread over four
# free-tier requests began answering "429 Too Many Requests" against the
# documented "600 per minute" (https://open-meteo.com/en/terms).
_FREE_TIER_CALLS_PER_MINUTE = 600

# Regridding is bounded by the supplied AGL samples, but relief narrows their
# common AMSL interval. Above this spread, make that loss of vertical coverage
# visible even when an intersection still remains.
_ELEVATION_SPREAD_WARN_M = 100.0


def _warn(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr)


def departure_hour(value: str) -> int:
    """Parse an `HH:MM` departure time into the UTC hour it names, or raise.

    Public because `fetch_all.py` must not have its own, looser copy. It did:
    `int(value.split(":")[0])` accepted `14:30` and silently used 14:00, so the
    written grid stamped `valid_from: ...T14:00:00Z` — and `time_s = 0`, the
    instant every wind sample is anchored to — while the operator's mission
    said `departure_time: 14:30`. Every sample was then up to 59 minutes stale
    and the asset's own provenance contradicted the mission it was fetched for.

    Open-Meteo publishes wind hourly, so a sub-hour departure cannot be honored
    by rounding it away in silence. Rejecting it is the only honest option, and
    both entry points must reject it identically.
    """
    try:
        departure = datetime.strptime(value, "%H:%M")
    except ValueError as exc:
        raise ValueError(_departure_time_error(value)) from exc
    if departure.minute != 0:
        raise ValueError(_departure_time_error(value))
    return departure.hour


def _departure_time_error(value: str) -> str:
    return (
        f"invalid --departure-time '{value}'; expected an exact UTC hour as "
        "HH:00 (Open-Meteo publishes wind hourly, and time_s=0 in the written "
        "grid means exactly that hour)"
    )


def _decompose(speed: float, direction_deg: float) -> tuple[float, float]:
    """Meteorological convention: direction is FROM. Returns (east, north) m/s."""
    d = math.radians(direction_deg)
    return -speed * math.sin(d), -speed * math.cos(d)


def _object_dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items()}


def _axis(start: float, stop: float, step: float) -> list[float]:
    """Return the sample coordinates along one axis of the requested box.

    Same contract as `fetch_terrain._axis`, including the requirement that the
    step divide the bounds exactly: a wind grid that silently stopped short of
    `stop` would leave the far edge of the mission outside coverage, and the
    estimator would refuse the flight rather than the fetch.
    """
    if not all(math.isfinite(value) for value in (start, stop, step)):
        raise ValueError("grid bounds and step must be finite")
    if start >= stop or step <= 0.0:
        raise ValueError("grid bounds must increase and step must be positive")
    intervals = (stop - start) / step
    if not math.isfinite(intervals) or intervals > _MAX_GRID_POINTS - 1:
        raise ValueError(
            f"wind axis would exceed the {_MAX_GRID_POINTS}-point authoring "
            "limit. Use a coarser step or split the area."
        )
    rounded_intervals = round(intervals)
    if not math.isclose(intervals, rounded_intervals, rel_tol=0.0, abs_tol=1e-9):
        raise ValueError("grid step must divide the requested bounds exactly")
    axis_points = rounded_intervals + 1
    # Check before constructing the list. The two-axis product is bounded
    # separately, but an adversarially tiny step must not allocate a
    # billion-entry latitude axis before that product check can run.
    if axis_points > _MAX_GRID_POINTS:  # defensive against future tolerance changes
        raise ValueError(f"wind axis exceeds the {_MAX_GRID_POINTS}-point limit")
    return [round(start + i * step, 8) for i in range(axis_points)]


def _grid_points(
    lats: Sequence[float], lons: Sequence[float]
) -> list[tuple[float, float]]:
    """Flatten the axes into request order, row-major over lat then lon.

    This ordering is the contract between `_fetch` and `_build_grid`: point
    `ilat * len(lons) + ilon` fills `values[t][alt][ilat][ilon]`.
    """
    return [(lat, lon) for lat in lats for lon in lons]


def _validate_grid_point_count(n_lat: int, n_lon: int, *, api_key: str | None) -> int:
    """Return the bounded point count before a Cartesian product is allocated."""
    count = n_lat * n_lon
    if count > _MAX_GRID_POINTS:
        raise ValueError(
            f"wind grid would request {count} points; the authoring limit is "
            f"{_MAX_GRID_POINTS}. Use a coarser step or split the area into "
            "separate mission assets."
        )
    if not api_key and count > _FREE_TIER_CALLS_PER_MINUTE:
        raise ValueError(
            f"wind grid would request {count} points, above the free API's "
            f"{_FREE_TIER_CALLS_PER_MINUTE}-call per-minute limit. Open-Meteo "
            "weights a multi-location request by location; use a coarser step "
            f"or pass --api-key (or ${_API_KEY_ENV})."
        )
    return count


def _forecast_url(target_date: date, *, api_key: str | None) -> str:
    """Return the endpoint for this date and subscription tier."""
    historical = target_date < date.today()
    if api_key:
        return (
            _CUSTOMER_HISTORICAL_FORECAST_URL if historical else _CUSTOMER_FORECAST_URL
        )
    return _HISTORICAL_FORECAST_URL if historical else _FORECAST_URL


def _location_id(location: dict[str, object]) -> int | None:
    value = location.get("location_id")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _ordered_locations(payload: object, expected: int) -> list[dict[str, object]]:
    """Return one response object per requested coordinate, in request order.

    Open-Meteo answers a single coordinate with an object and several with a
    list — "To return data for multiple locations the JSON output changes to a
    list of structures" (https://open-meteo.com/en/docs) — so both roots are
    accepted. The documented JSON shape is ordered and does not require
    `location_id`; if a response does include identifiers, they anchor those
    entries and any unlabelled entries fill the remaining request slots in
    arrival order. A response holding fewer locations than were asked for is an
    error, never a smaller grid.
    """
    if isinstance(payload, dict):
        entries: list[object] = [payload]
    elif isinstance(payload, list):
        entries = list(payload)
    else:
        raise ValueError("Open-Meteo response root must be an object or a list")
    if len(entries) != expected:
        raise ValueError(
            f"Open-Meteo returned {len(entries)} location(s) for {expected} "
            "requested coordinate(s)"
        )
    locations = []
    for position, entry in enumerate(entries):
        location = _object_dict(entry)
        if not location:
            raise ValueError(f"Open-Meteo location[{position}] is not an object")
        if location.get("error") is True:
            reason = location.get("reason")
            detail = (
                reason if isinstance(reason, str) and reason else "unspecified error"
            )
            raise ValueError(f"Open-Meteo location[{position}] error: {detail}")
        locations.append(location)
    slots: list[dict[str, object] | None] = [None] * expected
    unlabelled: list[dict[str, object]] = []
    for position, location in enumerate(locations):
        raw_id = _location_id(location)
        if "location_id" in location and raw_id is None:
            raise ValueError(
                f"Open-Meteo location[{position}].location_id must be an integer"
            )
        if raw_id is None:
            unlabelled.append(location)
            continue
        index = raw_id
        if not 0 <= index < expected:
            raise ValueError(
                f"Open-Meteo returned location_id {index}, outside the "
                f"{expected} coordinate(s) requested"
            )
        if slots[index] is not None:
            raise ValueError(f"Open-Meteo returned location {index} twice")
        slots[index] = location

    missing = [index for index, slot in enumerate(slots) if slot is None]
    if len(missing) != len(unlabelled):  # guarded by root length, defensive
        raise ValueError(f"Open-Meteo omitted requested location(s) {missing}")
    for index, location in zip(missing, unlabelled, strict=True):
        slots[index] = location
    return [slot for slot in slots if slot is not None]


def _request_batch(
    url: str, params: dict[str, object], expected: int
) -> list[dict[str, object]]:
    if requests is None:  # pragma: no cover - guarded by callers
        raise RuntimeError("'requests' package not installed")
    resp = requests.get(url, params=params, timeout=60)
    status_code = getattr(resp, "status_code", None)
    try:
        payload: object = resp.json()
    except (TypeError, ValueError) as exc:
        # Preserve the HTTP client's status-bearing exception when the error
        # page is HTML, but name a malformed success response ourselves.
        resp.raise_for_status()
        raise ValueError("Open-Meteo response was not valid JSON") from exc

    error = _object_dict(payload)
    is_error = error.get("error") is True
    reason = error.get("reason") if is_error else None
    reason_text = reason if isinstance(reason, str) and reason else None

    if status_code == 429:
        detail = f" API reason: {reason_text}" if reason_text else ""
        raise ValueError(
            "Open-Meteo answered HTTP 429 (rate limited). Every coordinate in "
            "a multi-location request counts against the free tier's "
            f"{_FREE_TIER_CALLS_PER_MINUTE} calls per minute "
            "(https://open-meteo.com/en/terms), so a large box exhausts the "
            "budget in a few requests. Use a coarser step, wait a minute, or "
            f"subscribe and pass --api-key (or ${_API_KEY_ENV}).{detail}"
        )
    if isinstance(status_code, int) and status_code >= 400:
        if reason_text:
            raise ValueError(f"Open-Meteo answered HTTP {status_code}: {reason_text}")
        resp.raise_for_status()
    resp.raise_for_status()
    # Open-Meteo documents errors as HTTP 400, but fail closed if a proxy or
    # future endpoint returns the same error object with a successful status.
    if is_error:
        detail = reason_text or "unspecified API error"
        raise ValueError(f"Open-Meteo returned an error: {detail}")
    return _ordered_locations(payload, expected)


def _fetch(
    points: Sequence[tuple[float, float]],
    target_date: date,
    *,
    end_hour: int = 24,
    api_key: str | None = None,
) -> list[dict[str, object]]:
    """Fetch hourly wind at every point, covering hours [0, end_hour).

    Coordinates go out comma-joined, which Open-Meteo answers with one
    structure per location in one round trip. The JSON API has no continuation
    or pagination token: requests are split client-side at
    `_MAX_COORDS_PER_REQUEST` because the query string, not the documented
    location limit, is the practical bound. Complete batches are reassembled in
    request order; a batch that comes back short raises rather than yielding a
    smaller grid.

    A window crossing UTC midnight (end_hour > 24) extends the request's
    end_date so the response covers the following day(s) in one hourly series.

    Passing `api_key` moves the request to Open-Meteo's paid customer endpoint,
    which is what a commercial operator needs: the free hosts are licensed for
    non-commercial use only.
    """
    if target_date < _HISTORICAL_FORECAST_START:
        raise ValueError(
            "80/120/180 m historical forecast levels are unavailable before "
            f"{_HISTORICAL_FORECAST_START.isoformat()}"
        )
    if requests is None:
        raise RuntimeError(
            "'requests' package not installed; run: "
            "pip install 'bvlos-sim[scripts]' or uv sync --extra scripts"
        )
    if not points:
        raise ValueError("wind fetch requires at least one coordinate")
    _validate_grid_point_count(len(points), 1, api_key=api_key)
    hourly_vars = ",".join(f"wind_speed_{a}m,wind_direction_{a}m" for a in _ALTITUDES_M)
    end_date = target_date + timedelta(days=max(0, end_hour - 1) // 24)
    url = _forecast_url(target_date, api_key=api_key)

    locations: list[dict[str, object]] = []
    batches = range(0, len(points), _MAX_COORDS_PER_REQUEST)
    for batch_index, start in enumerate(batches):
        batch = points[start : start + _MAX_COORDS_PER_REQUEST]
        params: dict[str, object] = {
            "latitude": ",".join(f"{lat:.6f}" for lat, _lon in batch),
            "longitude": ",".join(f"{lon:.6f}" for _lat, lon in batch),
            "hourly": hourly_vars,
            "wind_speed_unit": "ms",
            # Aviation coverage needs the nearest source cell, including over
            # water. Open-Meteo's default `land` selection can move a query to
            # a land cell with similar elevation instead.
            "cell_selection": _CELL_SELECTION,
            "timezone": "GMT",
            "start_date": target_date.isoformat(),
            "end_date": end_date.isoformat(),
        }
        if api_key:
            params["apikey"] = api_key
        if len(points) > _MAX_COORDS_PER_REQUEST:
            print(f"\r  batch {batch_index + 1}/{len(batches)}", end="", flush=True)
        locations.extend(_request_batch(url, params, len(batch)))
    if len(points) > _MAX_COORDS_PER_REQUEST:
        print()

    if len(locations) != len(points):  # pragma: no cover - batches are checked
        raise ValueError(
            f"Open-Meteo returned {len(locations)} location(s) for "
            f"{len(points)} requested coordinate(s)"
        )
    return locations


def _location_series(
    payload: dict[str, object], *, index: int
) -> dict[str, list[object]]:
    """Pull and length-check every hourly series one location has to supply."""
    hourly = _object_dict(payload.get("hourly"))
    if not hourly:
        raise ValueError(
            f"Open-Meteo location[{index}] response missing hourly wind data"
        )
    series: dict[str, list[object]] = {"time": _required_hourly_series(hourly, "time")}
    for alt in _ALTITUDES_M:
        for prefix in ("wind_speed", "wind_direction"):
            key = f"{prefix}_{alt}m"
            values = _required_hourly_series(hourly, key)
            if len(values) != len(series["time"]):
                raise ValueError(
                    f"Open-Meteo hourly series {key!r} length does not match time"
                )
            series[key] = values
    return series


def _vector(
    series: dict[str, list[object]], alt: int, idx: int, *, where: str
) -> list[float]:
    speed = _finite_number(
        series[f"wind_speed_{alt}m"][idx], field=f"wind_speed_{alt}m[{idx}]{where}"
    )
    direction = _finite_number(
        series[f"wind_direction_{alt}m"][idx],
        field=f"wind_direction_{alt}m[{idx}]{where}",
    )
    if speed < 0.0:
        raise ValueError(f"wind_speed_{alt}m[{idx}]{where} must be non-negative")
    if not 0.0 <= direction <= 360.0:
        raise ValueError(
            f"wind_direction_{alt}m[{idx}]{where} must be between 0 and 360 degrees"
        )
    east, north = _decompose(speed, direction)
    return [round(east, 4), round(north, 4)]


def _common_altitude_axis(
    elevations: Sequence[float],
    *,
    single_point_flag: str = _SINGLE_POINT_FLAG,
) -> list[float]:
    """Build an AMSL axis covered by every location's AGL wind profile.

    Each Open-Meteo location supplies 10/80/120/180 m *above its own ground
    elevation*, while `wind-grid.v1` has one shared AMSL altitude axis. The only
    representation that does not mislabel or extrapolate a corner is the
    intersection of those per-location AMSL intervals. Mean-elevation source
    levels that lie inside the intersection are retained, with both exact
    intersection bounds added so flat terrain preserves the original four
    levels.

    An intersection thinner than `_MIN_COMMON_ALTITUDE_BAND_M` is refused as
    well as an empty one: it is unusable rather than merely small, and it was
    being written and advertised as a successful fetch.
    """
    lower = max(elevation + _ALTITUDES_M[0] for elevation in elevations)
    upper = min(elevation + _ALTITUDES_M[-1] for elevation in elevations)
    band = upper - lower
    if band < _MIN_COMMON_ALTITUDE_BAND_M:
        spread = max(elevations) - min(elevations)
        found = (
            "leaving no common AMSL interval"
            if band <= 0.0
            else f"leaving only {band:g} m of common AMSL interval"
        )
        raise ValueError(
            f"surface elevation spans {spread:g} m, {found} covered by every "
            f"10-180 m AGL wind profile; at least "
            f"{_MIN_COMMON_ALTITUDE_BAND_M:g} m is required for the axis to be "
            "usable. Reduce the operating area, assess distinct terrain bands "
            f"separately, or use {single_point_flag} only as an explicit "
            "constant-field approximation; the fetcher will not vertically "
            "extrapolate missing wind."
        )

    mean_elevation = sum(elevations) / len(elevations)
    candidates = [lower, upper]
    candidates.extend(
        mean_elevation + altitude_m
        for altitude_m in _ALTITUDES_M
        if lower <= mean_elevation + altitude_m <= upper
    )
    return sorted({round(value, 6) for value in candidates})


def _interpolated_vector(
    series: dict[str, list[object]],
    *,
    elevation_amsl_m: float,
    altitude_amsl_m: float,
    idx: int,
    where: str,
) -> list[float]:
    """Interpolate one AGL profile to a covered common AMSL altitude."""
    altitude_agl_m = altitude_amsl_m - elevation_amsl_m
    for source_altitude_m in _ALTITUDES_M:
        if math.isclose(altitude_agl_m, source_altitude_m, rel_tol=0.0, abs_tol=1e-6):
            return _vector(series, source_altitude_m, idx, where=where)

    for lower_m, upper_m in zip(_ALTITUDES_M, _ALTITUDES_M[1:], strict=False):
        if lower_m < altitude_agl_m < upper_m:
            lower = _vector(series, lower_m, idx, where=where)
            upper = _vector(series, upper_m, idx, where=where)
            fraction = (altitude_agl_m - lower_m) / (upper_m - lower_m)
            return [
                round(low + fraction * (high - low), 4)
                for low, high in zip(lower, upper, strict=True)
            ]

    # `_common_altitude_axis` makes this unreachable. Keep it explicit so a
    # future axis change fails instead of silently clamping/extrapolating.
    raise ValueError(
        f"altitude {altitude_amsl_m:g} m AMSL is outside the Open-Meteo "
        f"10-180 m AGL profile{where}"
    )


def _source_grid_cells(
    payloads: Sequence[dict[str, object]],
) -> list[tuple[float, float]]:
    """Return the source-cell centres echoed by Open-Meteo, in request order.

    The response coordinates are not the coordinates sent in the request. The
    API documents them as the centres of the weather grid cells used to produce
    each forecast, potentially kilometres away. Persisting the complete
    row-major sequence keeps that distinction auditable; silently dropping only
    some malformed/missing coordinates would make the provenance ambiguous.
    """
    cells: list[tuple[float, float]] = []
    missing = 0
    for index, payload in enumerate(payloads):
        lat = payload.get("latitude")
        lon = payload.get("longitude")
        if lat is None and lon is None:
            missing += 1
            continue
        if lat is None or lon is None:
            raise ValueError(
                f"Open-Meteo location[{index}] returned only one source-cell coordinate"
            )
        cell_lat = _finite_number(lat, field=f"latitude[{index}]")
        cell_lon = _finite_number(lon, field=f"longitude[{index}]")
        if not -90.0 <= cell_lat <= 90.0:
            raise ValueError(
                f"Open-Meteo latitude[{index}] must lie between -90 and 90"
            )
        if not -180.0 <= cell_lon <= 180.0:
            raise ValueError(
                f"Open-Meteo longitude[{index}] must lie between -180 and 180"
            )
        # These are provenance, not axis coordinates. Preserve the API echo at
        # its supplied float precision instead of rounding it to the request's
        # six-decimal wire format.
        cells.append((cell_lat, cell_lon))
    if missing:
        scope = "every" if missing == len(payloads) else "some"
        raise ValueError(
            f"Open-Meteo omitted source-cell coordinates for {scope} location(s)"
        )
    return cells


def _spatially_uniform_source_field(
    series: Sequence[dict[str, list[object]]],
    elevations: Sequence[float],
    altitude_axis: Sequence[float],
    dep_hour: int,
    end_hour: int,
) -> bool:
    """Whether the common-AMSL output is spatially uniform."""
    if len(series) < 2:
        return True
    for idx in range(dep_hour, end_hour):
        for altitude_amsl_m in altitude_axis:
            reference = _interpolated_vector(
                series[0],
                elevation_amsl_m=elevations[0],
                altitude_amsl_m=altitude_amsl_m,
                idx=idx,
                where=" at point 0",
            )
            for point, location in enumerate(series[1:], start=1):
                if (
                    _interpolated_vector(
                        location,
                        elevation_amsl_m=elevations[point],
                        altitude_amsl_m=altitude_amsl_m,
                        idx=idx,
                        where=f" at point {point}",
                    )
                    != reference
                ):
                    return False
    return True


def _spatial_model(
    *,
    single_point: bool,
    n_lat: int,
    n_lon: int,
    step_deg: float | None,
    cells: int,
    spatially_uniform: bool,
) -> str:
    """Describe what the written field actually is.

    `SpatiotemporalWindProvider` reports `wind_provider_id: constant_field_grid`
    for anything starting `single-point`, so this string is load-bearing in both
    directions: mislabel a sampled field and it under-claims, mislabel a
    constant field and the estimator reports spatial fidelity that is not there.
    """
    if single_point:
        return "single-point constant field"
    step_text = (
        "an unspecified requested lattice"
        if step_deg is None
        else f"a requested {step_deg:g}-degree sampling lattice"
    )
    resolution_note = (
        "the requested lattice is not the native model resolution, which "
        "best_match varies by location and does not report in JSON"
    )
    if cells == 1 and spatially_uniform:
        return (
            f"single-point constant field ({n_lat}x{n_lon} samples on "
            f"{step_text} returned one Open-Meteo source grid cell with "
            f"identical values; {resolution_note})"
        )
    label = f"Open-Meteo best_match sampled grid: {n_lat}x{n_lon} points on {step_text}"
    label += f", {cells} distinct returned source grid-cell centre(s)"
    return f"{label}; {resolution_note}"


def _report_resolution(
    *,
    single_point: bool,
    points: int,
    cells: int,
    spatially_uniform: bool,
) -> None:
    if single_point or cells >= points:
        return
    if cells == 1 and spatially_uniform:
        _warn(
            f"all {points} sampled points fell inside a single Open-Meteo "
            "source grid cell and returned identical wind vectors, so this "
            "asset is a constant field, not a resolved native grid. "
            "It is labelled single-point in metadata.spatial_model and the "
            "estimator will report wind_provider_id: constant_field_grid. Use "
            "a coarser area or accept the constant field."
        )
        return
    if cells == 1:
        _warn(
            f"all {points} requested points reuse one Open-Meteo source grid "
            "cell, although the returned vectors vary (for example through "
            "Open-Meteo's downscaling). The field remains spatially varying, "
            "but the requested lattice is not native model resolution; inspect "
            "metadata.source_grid_cell_centres."
        )
        return
    _warn(
        f"{points - cells} of {points} sampled points repeat a neighbour's "
        "Open-Meteo source grid-cell centre. The requested application lattice "
        "is not native model resolution; repeated cells may still differ after "
        "Open-Meteo downscaling "
        f"(metadata.model_cells_distinct = {cells})."
    )


def _report_relief(elevations: Sequence[float], altitude_axis: Sequence[float]) -> None:
    spread = max(elevations) - min(elevations)
    if spread <= _ELEVATION_SPREAD_WARN_M:
        return
    _warn(
        f"surface elevation spans {spread:.0f} m across this box "
        f"({min(elevations):.0f}-{max(elevations):.0f} m AMSL). Open-Meteo's "
        "10/80/120/180 m AGL profiles were vertically interpolated, without "
        f"extrapolation, onto their common {altitude_axis[0]:g}-"
        f"{altitude_axis[-1]:g} m AMSL interval. Split the area if the mission "
        "needs wind outside that interval; strict provider coverage will reject "
        "it rather than use a height-misaligned band."
    )


def _time_window(
    series: Sequence[dict[str, list[object]]], dep_hour: int, end_hour: int
) -> list[datetime]:
    """Validate the hourly axis and return the datetimes the window selects."""
    time_values = series[0]["time"]
    if len(time_values) < end_hour:
        raise ValueError(
            "Open-Meteo response does not cover the complete requested time window"
        )
    for index, location in enumerate(series[1:], start=1):
        if location["time"] != time_values:
            raise ValueError(
                f"Open-Meteo location[{index}] returned a different hourly "
                "time axis than location[0]"
            )
    selected = [
        _hourly_datetime(time_values[index], index=index)
        for index in range(dep_hour, end_hour)
    ]
    if selected[0].hour != dep_hour or selected[0].minute != 0:
        raise ValueError(
            "Open-Meteo hourly timestamps do not align with departure time"
        )
    if any(
        (later - earlier).total_seconds() != 3600.0
        for earlier, later in zip(selected, selected[1:], strict=False)
    ):
        raise ValueError("Open-Meteo hourly timestamps are not consecutive")
    return selected


def _build_grid(
    payloads: Sequence[dict[str, object]],
    lats: Sequence[float],
    lons: Sequence[float],
    dep_hour: int,
    window_hours: int,
    *,
    step_deg: float | None = None,
    api_tier: str = _FREE_TIER,
    source_url: str = _FORECAST_URL,
    single_point: bool = False,
    single_point_flag: str = _SINGLE_POINT_FLAG,
) -> dict[str, object]:
    """Assemble the wind grid asset from one Open-Meteo response per point.

    `single_point` keeps the old behaviour available and honest: one sample is
    fetched at the centre of the box and held constant over it, the axes still
    declare the area that sample is being applied to — a 2e-6 degree box was
    0.22 m wide and outside every real route's coverage — and the metadata says
    `single-point constant field` so nothing downstream reads it as resolved.
    For bbox sampling, every location's AGL profile is interpolated to a shared
    AMSL axis over its common covered interval; no location is extrapolated.

    `single_point_flag` names the CLI flag the caller exposes for that escape
    hatch, so the relief refusal quotes a flag the operator's own command has.
    """
    n_lat, n_lon = len(lats), len(lons)
    if n_lat < 2 or n_lon < 2:
        raise ValueError("wind grids require at least two lat and two lon axis entries")
    if not -90.0 <= lats[0] < lats[-1] <= 90.0:
        raise ValueError("latitude bounds must lie between -90 and 90")
    if not -180.0 <= lons[0] < lons[-1] <= 180.0:
        raise ValueError("longitude bounds must lie between -180 and 180")
    expected = 1 if single_point else n_lat * n_lon
    if len(payloads) != expected:
        raise ValueError(
            f"wind grid needs {expected} sampled point(s); got {len(payloads)}"
        )

    end_hour = dep_hour + window_hours
    n = end_hour - dep_hour
    if n < 2:
        raise ValueError("wind grids require at least two consecutive hourly samples")

    elevations = [
        _finite_number(payload.get("elevation"), field=f"elevation[{index}]")
        for index, payload in enumerate(payloads)
    ]
    mean_elevation = round(sum(elevations) / len(elevations), 1)
    altitude_axis = _common_altitude_axis(
        elevations, single_point_flag=single_point_flag
    )
    series = [
        _location_series(payload, index=index) for index, payload in enumerate(payloads)
    ]
    selected_datetimes = _time_window(series, dep_hour, end_hour)
    source_grid_cells = _source_grid_cells(payloads)
    cells = len(set(source_grid_cells))
    spatially_uniform = _spatially_uniform_source_field(
        series, elevations, altitude_axis, dep_hour, end_hour
    )

    values: list[object] = []
    for i in range(n):
        idx = dep_hour + i
        alt_blocks: list[object] = []
        for altitude_amsl_m in altitude_axis:
            rows: list[object] = []
            for ilat in range(n_lat):
                row: list[object] = []
                for ilon in range(n_lon):
                    point = 0 if single_point else ilat * n_lon + ilon
                    where = "" if single_point else f" at point {point}"
                    row.append(
                        _interpolated_vector(
                            series[point],
                            elevation_amsl_m=elevations[point],
                            altitude_amsl_m=altitude_amsl_m,
                            idx=idx,
                            where=where,
                        )
                    )
                rows.append(row)
            alt_blocks.append(rows)
        values.append(alt_blocks)

    _report_resolution(
        single_point=single_point,
        points=expected,
        cells=cells,
        spatially_uniform=spatially_uniform,
    )
    _report_relief(elevations, altitude_axis)

    extra: dict[str, object] = {
        "api_tier": api_tier,
        "bbox": {
            "lat_min": lats[0],
            "lat_max": lats[-1],
            "lon_min": lons[0],
            "lon_max": lons[-1],
        },
        "bbox_semantics": (
            "application/interpolation extent on the requested lattice; "
            "not the native weather-model grid extent"
        ),
        "model_selection": _MODEL_SELECTION,
        "cell_selection": _CELL_SELECTION,
        "source_elevation_amsl_m": mean_elevation,
        "source_elevation_amsl_m_semantics": (
            "arithmetic mean for summary and target-axis knot placement only; "
            "per-location elevations define the vertical interpolation"
        ),
        "source_elevation_range_amsl_m": {
            "min": min(elevations),
            "max": max(elevations),
        },
        "vertical_reference": "AMSL",
        "source_altitude_levels_agl_m": list(_ALTITUDES_M),
        "vertical_model": (
            "per-location AGL profiles linearly interpolated to the common "
            "AMSL interval; no vertical extrapolation"
        ),
        "common_altitude_range_amsl_m": {
            "min": altitude_axis[0],
            "max": altitude_axis[-1],
        },
        "spatial_model": _spatial_model(
            single_point=single_point,
            n_lat=n_lat,
            n_lon=n_lon,
            step_deg=step_deg,
            cells=cells,
            spatially_uniform=spatially_uniform,
        ),
        "sampled_points": expected,
    }
    if step_deg is not None and not single_point:
        extra["step_deg"] = step_deg
        extra["step_deg_semantics"] = (
            "requested sampling/application lattice; not native model resolution"
        )
    # This count describes returned source-cell identity, not a native
    # resolution. It has to outlive terminal scrollback, so it is recorded as
    # well as warned about.
    extra["model_cells_distinct"] = cells
    extra["model_cells_distinct_semantics"] = (
        "count of distinct returned source grid-cell centres; not a native "
        "resolution or model-cell size"
    )
    extra["source_grid_cell_centres"] = [[lat, lon] for lat, lon in source_grid_cells]
    extra["source_grid_cell_order"] = (
        "one centre sample" if single_point else "row-major over axes.lat then axes.lon"
    )
    if single_point:
        extra["source_point"] = {
            "lat": round((lats[0] + lats[-1]) / 2.0, 6),
            "lon": round((lons[0] + lons[-1]) / 2.0, 6),
        }
    # The wall-clock window this forecast describes. A wind grid with no window
    # reads the same the hour it was fetched and thirteen months later; the
    # demo asset is a 2025-06-15 forecast and nothing in the file said so.
    extra["valid_from"] = _iso_z(selected_datetimes[0])
    # The provider fails closed above the last time-axis value. Do not claim
    # coverage through the following hour: with four samples at 03,04,05,06,
    # valid_until is 06:00 and elapsed_time_s=14_400 is intentionally outside.
    extra["valid_until"] = _iso_z(selected_datetimes[-1])

    return {
        "axes": {
            "time_s": [i * 3600 for i in range(n)],
            # Open-Meteo levels are per-location AGL. Values above have been
            # interpolated to this common AMSL axis without extrapolation.
            "altitude_m": altitude_axis,
            "lat": list(lats),
            "lon": list(lons),
        },
        "values": values,
        "metadata": asset_metadata(
            source="Open-Meteo",
            source_url=source_url,
            licence=OPEN_METEO_LICENCE,
            extra=extra,
        ),
    }


def _iso_z(value: datetime) -> str:
    """Format an Open-Meteo hourly timestamp as an explicit UTC instant."""
    return value.replace(tzinfo=None).isoformat() + "Z"


def _required_hourly_series(hourly: dict[str, object], key: str) -> list[object]:
    value = hourly.get(key)
    if not isinstance(value, list):
        raise ValueError(f"Open-Meteo response missing hourly series {key!r}")
    return value


def _finite_number(value: object, *, field: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Open-Meteo value {field} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"Open-Meteo value {field} must be finite")
    return number


def _hourly_datetime(value: object, *, index: int) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"Open-Meteo time[{index}] must be an ISO-8601 string")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(
            f"Open-Meteo time[{index}] must be a valid ISO-8601 timestamp"
        ) from exc


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lat_min", type=float)
    parser.add_argument("lat_max", type=float)
    parser.add_argument("lon_min", type=float)
    parser.add_argument("lon_max", type=float)
    parser.add_argument(
        "step_deg",
        type=float,
        nargs="?",
        default=_DEFAULT_STEP_DEG,
        help=(
            f"Requested sampling/application step in degrees (default: "
            f"{_DEFAULT_STEP_DEG}). It is not native model resolution: "
            "Open-Meteo best_match varies roughly 1-25 km by model and region, "
            "so 0.1 degrees can under-sample a regional model or repeat a "
            "coarser cell. Returned source-cell centres are recorded in "
            "metadata"
        ),
    )
    parser.add_argument(
        "--single-point",
        action="store_true",
        help=(
            "Sample one point at the centre of the box and hold it constant "
            "over the whole box, as this script used to. step_deg is ignored. "
            "The grid is labelled 'single-point constant field', which makes "
            "the estimator report wind_provider_id: constant_field_grid"
        ),
    )
    parser.add_argument(
        "--departure-time",
        default="00:00",
        metavar="HH:00",
        help=(
            "UTC departure time, on the hour; sets time_s=0 in output "
            "(default: 00:00). Open-Meteo publishes wind hourly, so a value "
            "with minutes is rejected rather than silently rounded down"
        ),
    )
    parser.add_argument(
        "--date",
        default=None,
        metavar="YYYY-MM-DD",
        help=(
            "Date to fetch (default: today). Past dates from 2022 onward use "
            "the historical forecast API."
        ),
    )
    parser.add_argument(
        "--window-hours",
        type=int,
        default=4,
        metavar="N",
        help=(
            "Number of hourly samples starting from --departure-time "
            "(default: 4). Strict coverage ends at sample N-1"
        ),
    )
    parser.add_argument("--output", default="wind_grid.yaml", metavar="PATH")
    parser.add_argument(
        "--api-key",
        default=None,
        metavar="KEY",
        help=(
            "Open-Meteo commercial subscription key. Without it the request "
            "goes to the free API, which is licensed for NON-COMMERCIAL USE "
            "ONLY (https://open-meteo.com/en/terms). With it the request goes "
            f"to the paid customer endpoint. Defaults to ${_API_KEY_ENV}"
        ),
    )
    return parser.parse_args()


def _validated_bounds(args: argparse.Namespace) -> None:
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


def main() -> None:
    args = _parse_args()

    if requests is None:
        sys.exit(
            "Error: 'requests' package not installed. Run: "
            "pip install 'bvlos-sim[scripts]'"
        )

    if args.window_hours < 2:
        sys.exit("Error: --window-hours must provide at least two hourly samples")

    try:
        target_date = date.fromisoformat(args.date) if args.date else date.today()
    except ValueError:
        sys.exit(f"Error: invalid --date value '{args.date}'; expected YYYY-MM-DD")

    try:
        dep_hour = departure_hour(args.departure_time)
    except ValueError as exc:
        sys.exit(f"Error: {exc}")

    _validated_bounds(args)

    api_key = args.api_key or os.environ.get(_API_KEY_ENV, "")
    source_url = _forecast_url(target_date, api_key=api_key or None)

    if args.single_point:
        lats = [args.lat_min, args.lat_max]
        lons = [args.lon_min, args.lon_max]
        points = [
            (
                (args.lat_min + args.lat_max) / 2.0,
                (args.lon_min + args.lon_max) / 2.0,
            )
        ]
    else:
        try:
            lats = _axis(args.lat_min, args.lat_max, args.step_deg)
            lons = _axis(args.lon_min, args.lon_max, args.step_deg)
        except ValueError as exc:
            sys.exit(f"Error: {exc}")
        try:
            _validate_grid_point_count(len(lats), len(lons), api_key=api_key or None)
        except ValueError as exc:
            sys.exit(f"Error: {exc}")
        points = _grid_points(lats, lons)

    api_tier = _COMMERCIAL_TIER if api_key else _FREE_TIER

    extent = (
        f"lat [{args.lat_min}, {args.lat_max}] lon [{args.lon_min}, {args.lon_max}]"
    )
    shape = (
        "1 centre sample held constant"
        if args.single_point
        else f"step {args.step_deg}°, {len(lats)}×{len(lons)} = {len(points)} points"
    )
    print(
        f"Fetching wind for {extent} ({shape}), "
        f"date={target_date}, departure={dep_hour:02d}:00 UTC, "
        f"window={args.window_hours}h …"
    )
    print(f"       endpoint {source_url}")

    try:
        payloads = _fetch(
            points,
            target_date,
            end_hour=dep_hour + args.window_hours,
            api_key=api_key or None,
        )
        grid = _build_grid(
            payloads,
            lats,
            lons,
            dep_hour,
            args.window_hours,
            step_deg=args.step_deg,
            api_tier=api_tier,
            source_url=source_url,
            single_point=args.single_point,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f"Error: {exc}")

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        yaml.dump(grid, default_flow_style=None, sort_keys=False), encoding="utf-8"
    )
    n_times = len(grid["axes"]["time_s"])
    n_altitudes = len(grid["axes"]["altitude_m"])
    print(
        f"Wrote {out} ({n_times} time steps × {n_altitudes} altitude "
        f"bands × {len(lats)}×{len(lons)} cells)"
    )
    print(f"       metadata.spatial_model = {grid['metadata']['spatial_model']}")
    if not api_key:
        print(
            "Warning: fetched from Open-Meteo's FREE API, which its terms "
            "licence for non-commercial purposes only "
            "(https://open-meteo.com/en/terms). Preflight for a commercial "
            "BVLOS operation is a commercial purpose — subscribe and pass "
            f"--api-key (or ${_API_KEY_ENV}) to use the customer endpoint.",
            file=sys.stderr,
        )
    print_attribution(OPEN_METEO)


if __name__ == "__main__":
    main()
