"""Provenance metadata stamped into every asset the fetch scripts write.

A fetched asset that carries no timestamp reads exactly the same an hour after
download and thirteen months later. A geofence file fetched before an AIRAC
cycle is indistinguishable from one fetched this morning, and the wind grid in
`examples/real_world/assets/` is a 2025-06-15 forecast that still estimates
FEASIBLE today.

`build_population_grid.py` already writes a mandatory `valid_from`/`valid_until`
window that `bvlos_sim/estimator/execution/sora.py` enforces against
`mission.departure_time`. These helpers are the same idea reduced to the
minimum that applies to data that is *fetched* rather than *built*: when it was
acquired, and from where.

Stamping is deliberately non-enforcing. Every asset loader in
`bvlos_sim/adapters/assets/` reads the fields it needs by name and ignores an
unknown top-level `metadata` key, so a stamped asset loads into an estimator
that knows nothing about the stamp, and an asset fetched before this module
existed keeps loading unchanged.
"""

from __future__ import annotations

from datetime import UTC, datetime

__all__ = ["asset_metadata", "utc_now_iso"]


def utc_now_iso() -> str:
    """Return the current UTC instant as a second-resolution ISO 8601 string."""
    stamp = datetime.now(UTC).replace(microsecond=0)
    return stamp.isoformat().replace("+00:00", "Z")


def asset_metadata(
    *,
    source: str,
    source_url: str | None = None,
    licence: str | None = None,
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build the `metadata` block stamped into a freshly fetched asset.

    `fetched_at` and `source` are always present; everything else is optional
    detail the individual fetcher knows about (the bounding box it asked for,
    the void policy it applied, the forecast window the data covers).
    """
    metadata: dict[str, object] = {
        "fetched_at": utc_now_iso(),
        "source": source,
    }
    if source_url is not None:
        metadata["source_url"] = source_url
    if licence is not None:
        metadata["licence"] = licence
    if extra:
        metadata.update(extra)
    return metadata
