"""Core geofence domain models.

These models intentionally use lat/lon domain coordinates. External formats
such as GeoJSON are converted in adapters before reaching the estimator core.
"""

from datetime import datetime
from enum import StrEnum
from math import isfinite
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from bvlos_sim.estimator.core.enums import GeofenceKind
from bvlos_sim.estimator.core.spatial import validate_closed_ring


class GeofenceCoordinate(BaseModel):
    """Geodetic coordinate in decimal degrees."""

    model_config = ConfigDict(extra="forbid")

    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class GeofencePolygon(BaseModel):
    """Polygon rings in domain coordinate order.

    Rings must be closed. The exterior ring is followed by zero or more holes.
    """

    model_config = ConfigDict(extra="forbid")

    exterior: list[GeofenceCoordinate] = Field(min_length=4)
    holes: list[list[GeofenceCoordinate]] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_rings(self) -> "GeofencePolygon":
        validate_closed_ring(self.exterior, "exterior")
        for hole_index, hole in enumerate(self.holes):
            validate_closed_ring(hole, f"holes.{hole_index}")
        return self


class GeofenceGeometry(BaseModel):
    """Supported static geofence geometry.

    A single polygon and a multipolygon are both represented as one or more
    polygons. GeoJSON geometry type details are adapter concerns.
    """

    model_config = ConfigDict(extra="forbid")

    polygons: list[GeofencePolygon] = Field(min_length=1)


class GeofenceRecurrence(StrEnum):
    DAILY = "daily"
    WEEKDAYS = "weekdays"


# Plausible range for an AMSL geofence altitude bound, in metres.
#
# A finite bound needs a range for the same reason a NaN one needed rejecting:
# outside it the number does not describe an altitude, and a zone whose floor no
# aircraft can reach is disarmed exactly as thoroughly as one whose comparisons
# all return False. `floor_m: 999999` — the "unlimited" sentinel AIXM and
# openAIP records carry, and the shape a ft/m mix-up takes — put a forbidden
# zone directly over a route and the mission came back FEASIBLE with zero
# warnings.
#
# The ceiling is FL600, 60 000 ft = 18 288 m, the top of ICAO/EASA controlled
# airspace and the highest altitude distinction this tool itself draws:
# `mission.airspace.entirely_above_flight_level_600` is the only field that
# looks higher, and it is a boolean about the whole operation rather than a zone
# bound. Rounded up to 18 300 m so a zone converted from exactly FL600 is
# comfortably inside. Every "unlimited" encoding in use — 999999, FL999
# (30 449 m), 100000 — sits above it and is refused as the non-altitude it is.
#
# The floor is -500 m, below the lowest exposed land on Earth (the Dead Sea
# shore, about -430 m AMSL), so every real terrain-referenced bound survives
# while a negative sentinel does not.
GEOFENCE_ALTITUDE_MIN_M = -500.0
GEOFENCE_ALTITUDE_MAX_M = 18_300.0


class GeofenceZone(BaseModel):
    """A named static geofence zone."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    kind: GeofenceKind
    geometry: GeofenceGeometry
    floor_m: float | None = Field(
        default=None,
        description="AMSL lower bound; below this altitude the zone is inactive.",
    )
    ceiling_m: float | None = Field(
        default=None,
        description="AMSL upper bound; above this altitude the zone is inactive.",
    )
    active_from: datetime | None = None
    active_until: datetime | None = None
    recurrence: GeofenceRecurrence | None = None
    airspace_class: str | None = Field(
        default=None,
        max_length=64,
        description=(
            "Airspace class or area type label as the airspace source recorded "
            "it for this zone, e.g. 'D' for a Class D control zone or "
            "'RESTRICTED' for special-use airspace. In SORA this is incomplete, "
            "refutation-only evidence: a scoped label refuses the declared worst "
            "case only if it implies a higher ARC. Equal/lower-risk, unbounded "
            "or absent labels confirm nothing because fetched files hold "
            "keep-out airspace only."
        ),
    )
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_airspace_class(self) -> "GeofenceZone":
        # A blank label is not a recorded class; keeping it would let a zone
        # read as "the source told us something" when it told us nothing.
        if self.airspace_class is not None and not self.airspace_class.strip():
            raise ValueError("airspace_class must not be blank when present")
        return self

    @model_validator(mode="after")
    def validate_altitude_bounds(self) -> "GeofenceZone":
        # Checked before the ordering rule below, which a NaN bound would pass:
        # every comparison against NaN is False, so a non-finite bound would
        # both survive validation and read as inactive at every altitude,
        # silently disarming the zone instead of blocking the route.
        #
        # Finite is necessary and not sufficient. A finite bound outside the
        # altitudes an aircraft can occupy disarms the zone the same way, and
        # arrives the same way too — as a source's "unlimited" sentinel or a
        # unit mix-up — so the range is checked here as well, before the
        # ordering rule that a disarmed pair would also satisfy.
        for name, bound in (("floor_m", self.floor_m), ("ceiling_m", self.ceiling_m)):
            if bound is None:
                continue
            if not isfinite(bound):
                raise ValueError(f"{name} must be finite")
            if not GEOFENCE_ALTITUDE_MIN_M <= bound <= GEOFENCE_ALTITUDE_MAX_M:
                raise ValueError(
                    f"{name} must be between {GEOFENCE_ALTITUDE_MIN_M:g} and "
                    f"{GEOFENCE_ALTITUDE_MAX_M:g} m AMSL; got {bound:g}. A bound "
                    "outside the altitudes an aircraft can occupy — an "
                    "'unlimited' sentinel such as 999999, or a ft/m mix-up — "
                    "would leave the zone inactive at every altitude instead of "
                    "blocking the route."
                )
        if (
            self.floor_m is not None
            and self.ceiling_m is not None
            and self.ceiling_m <= self.floor_m
        ):
            raise ValueError("ceiling_m must be greater than floor_m")
        return self


__all__ = [
    "GEOFENCE_ALTITUDE_MAX_M",
    "GEOFENCE_ALTITUDE_MIN_M",
    "GeofenceCoordinate",
    "GeofenceGeometry",
    "GeofencePolygon",
    "GeofenceRecurrence",
    "GeofenceZone",
]
