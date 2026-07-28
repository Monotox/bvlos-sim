"""BVLOS mission validation and simulation tooling.

Everything ships under this single distribution-unique package. Publishing the
subpackages as top-level ``adapters``/``estimator``/``schemas``/``scripts``
names would collide with any other distribution using them, in both directions
and without warning, because pip does not detect file conflicts.

The curated APIs live one level down — ``bvlos_sim.estimator`` for the
estimator entry points and result types, ``bvlos_sim.schemas`` for the input
models, ``bvlos_sim.adapters`` for rendering and export. They resolve as
attributes of this package, so ``dir(bvlos_sim)``, ``help(bvlos_sim)`` and
editor completion find them without the caller first having to guess a
submodule path.
"""

from importlib import import_module
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - resolved by type checkers only
    from bvlos_sim import adapters, estimator, schemas, scripts

__all__ = ["adapters", "estimator", "schemas", "scripts"]


def __getattr__(name: str) -> ModuleType:
    """Import a subpackage on first access (PEP 562).

    Lazily rather than as plain ``from bvlos_sim import estimator`` re-exports,
    because ``import bvlos_sim`` sits on the path of every CLI invocation — the
    console entry point is ``bvlos_sim.__main__`` — and eager re-exports would
    pull pydantic, shapely, pyproj, typer and rich into the process before
    argument parsing, to populate names a given run may never touch. This is a
    re-export inside the one distribution-unique package, not a second
    top-level name, so the collision rationale above is unaffected.
    """
    if name in __all__:
        module = import_module(f"{__name__}.{name}")
        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
