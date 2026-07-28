"""Obstacle providers for deterministic clearance checks."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol

from bvlos_sim.estimator.core.obstacle import Obstacle


class ObstacleProvider(Protocol):
    @property
    def provider_id(self) -> str:
        """Stable identifier for the source of these obstacles.

        Declared read-only rather than as a mutable attribute so a frozen
        dataclass provider satisfies the Protocol: ListObstacleProvider is
        frozen, so its provider_id is not assignable and could not match
        ``provider_id: str``. Nothing reassigns it.
        """

    def obstacles(self) -> tuple[Obstacle, ...]:
        """Return static obstacles available to the estimator."""


@dataclass(frozen=True, slots=True)
class ListObstacleProvider:
    """In-memory obstacle provider backed by an immutable obstacle list."""

    items: tuple[Obstacle, ...]
    provider_id: str = field(init=False, default="static_list")

    def __init__(self, items: Sequence[Obstacle]) -> None:
        object.__setattr__(self, "items", tuple(items))
        # The custom __init__ replaces the dataclass-generated one, and
        # slots=True keeps the field default off the class, so provider_id was
        # never actually set: obstacle_provider_id() fell through to its
        # class-name fallback and recorded "ListObstacleProvider" as
        # provenance instead of the declared "static_list".
        object.__setattr__(self, "provider_id", "static_list")

    def obstacles(self) -> tuple[Obstacle, ...]:
        return self.items


def obstacle_provider_id(provider: ObstacleProvider) -> str:
    return getattr(provider, "provider_id", provider.__class__.__name__)


__all__ = [
    "ListObstacleProvider",
    "ObstacleProvider",
    "obstacle_provider_id",
]
