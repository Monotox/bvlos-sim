"""Shared Overpass API POST helper with bounded retries for transient failures.

The public instance at overpass-api.de is a donated community resource whose
operators explicitly discourage using it as an application backend
(<https://dev.overpass-api.de/overpass-doc/en/preface/commons.html>: roughly
10000 requests per day, app backends listed as problematic). Every caller
therefore resolves its endpoint through `default_endpoint()`, so an operator can
point the fetchers at a self-hosted or commercial instance with the
`BVLOS_SIM_OVERPASS_URL` environment variable or a `--overpass-url` flag,
without editing source.
"""

import os
import time
from typing import Protocol

try:
    import requests
except ImportError:
    requests = None  # type: ignore[assignment]

_MISSING_REQUESTS = (
    "'requests' package not installed; run: pip install 'bvlos-sim[scripts]'"
)

DEFAULT_URL = "https://overpass-api.de/api/interpreter"
ENDPOINT_ENV_VAR = "BVLOS_SIM_OVERPASS_URL"

_ATTEMPTS = 3
_BACKOFF_S = (2.0, 8.0)
_RETRY_STATUS_CODES = frozenset({429, 504})


class OverpassError(RuntimeError):
    """Raised when an Overpass request fails in a way the caller must report."""


def default_endpoint() -> str:
    """Return the Overpass endpoint to query.

    `BVLOS_SIM_OVERPASS_URL` wins over the public instance so an operator can
    redirect every fetcher at once; an explicit `--overpass-url` overrides both
    by being passed straight to the query helpers.
    """
    return os.environ.get(ENDPOINT_ENV_VAR) or DEFAULT_URL


class _Response(Protocol):
    status_code: int

    def json(self) -> object: ...


def post_with_retry(
    url: str,
    *,
    data: dict[str, str],
    headers: dict[str, str],
    timeout: float,
) -> _Response:
    """POST to an Overpass endpoint, retrying transient failures.

    Retries HTTP 429/504 responses and connection errors up to three attempts
    with exponential backoff (2 s, then 8 s). Any other error status raises
    immediately rather than retrying — that part was always deliberate, but the
    raise used to come from `raise_for_status()` placed outside the try block,
    so it surfaced as a `requests.exceptions.HTTPError` that no caller catches
    and a routine 502/503 printed a traceback instead of the `Error: ...` line
    these scripts emit everywhere else. Non-retryable statuses now raise
    `OverpassError`, like every other failure in this helper.
    """
    if requests is None:
        raise RuntimeError(_MISSING_REQUESTS)
    last_failure = "unknown failure"
    for attempt in range(_ATTEMPTS):
        if attempt > 0:
            time.sleep(_BACKOFF_S[attempt - 1])
        try:
            response = requests.post(url, data=data, headers=headers, timeout=timeout)
        except OSError as exc:  # requests connection errors and timeouts
            last_failure = str(exc) or exc.__class__.__name__
            continue
        if response.status_code in _RETRY_STATUS_CODES:
            last_failure = f"HTTP {response.status_code}"
            continue
        if response.status_code >= 400:
            raise OverpassError(
                f"Overpass request to {url} failed with HTTP "
                f"{response.status_code} (not retryable)"
            )
        return response
    raise OverpassError(
        f"Overpass request to {url} failed after {_ATTEMPTS} attempts "
        f"(last failure: {last_failure})"
    )
