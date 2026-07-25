"""Tool version lookup for adapter outputs."""

import os
import re
import tomllib
from importlib import metadata as importlib_metadata
from pathlib import Path

# When set, overrides the resolved tool version everywhere outputs embed it.
# The test suite pins this to a placeholder so golden fixtures stay version-agnostic
# and a release version bump never churns them (Ticket 098, strategy B).
TOOL_VERSION_ENV = "BVLOS_SIM_TOOL_VERSION"

# Name of this distribution as declared in pyproject.toml and recorded in
# installed metadata.
DISTRIBUTION_NAME = "bvlos-sim"

# Reported when neither the source checkout nor installed metadata can name a
# version. It is a valid PEP 440 local version, so consumers can still parse it.
UNKNOWN_VERSION = "0+unknown"

# The checkout root of a source tree: bvlos_sim/adapters/version.py -> repo root.
# In a vendored deployment this is the *host application's* directory instead,
# which is why the file found there must identify itself before it is trusted.
_CHECKOUT_ROOT = Path(__file__).resolve().parents[2]


def tool_version() -> str:
    """Return the bvlos-sim version embedded in generated outputs.

    Honors the ``BVLOS_SIM_TOOL_VERSION`` override first, then the resolved
    package version.
    """
    override = os.environ.get(TOOL_VERSION_ENV)
    if override:
        return override
    return resolved_package_version()


def _normalized_project_name(name: str) -> str:
    """Normalize a project name per PEP 503 so ``bvlos_sim`` matches ``bvlos-sim``."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _checkout_pyproject_version() -> str | None:
    """Return the version declared by this package's own ``pyproject.toml``.

    A source checkout keeps ``pyproject.toml`` next to the package and must
    report the version it declares, including right after a bump and before the
    environment is reinstalled.

    Nothing else may be read from that path. In a vendored layout — ``pip
    install --target``, a Lambda layer, a PEX, any bundle that unpacks
    dependencies into the host application's tree — the file sitting there
    belongs to the *host*: reading it stamped the host's version into every
    envelope's provenance, and a Poetry-style file (``[tool.poetry]``, no
    ``[project]`` table) killed the CLI with a ``KeyError`` before it could
    print anything. So the file is used only when it names this distribution,
    and any read, parse, or shape failure yields ``None`` for installed
    metadata to answer instead.
    """
    pyproject_path = _CHECKOUT_ROOT / "pyproject.toml"
    try:
        with pyproject_path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    project = data.get("project")
    if not isinstance(project, dict):
        return None
    name = project.get("name")
    if (
        not isinstance(name, str)
        or _normalized_project_name(name) != DISTRIBUTION_NAME
    ):
        return None
    version = project.get("version")
    if not isinstance(version, str) or not version:
        return None
    return version


def _installed_distribution_version() -> str | None:
    """Return the version recorded in installed metadata, or ``None``."""
    try:
        version = importlib_metadata.version(DISTRIBUTION_NAME)
    except importlib_metadata.PackageNotFoundError:
        return None
    return version or None


def resolved_package_version() -> str:
    """Return this package's version, ignoring the environment override.

    Checks the checkout's own ``pyproject.toml`` first so a source tree reports
    the version in the tree rather than the one last installed, then installed
    distribution metadata, which is the only source a wheel or a vendored copy
    carries with it.
    """
    for resolver in (_checkout_pyproject_version, _installed_distribution_version):
        version = resolver()
        if version is not None:
            return version
    return UNKNOWN_VERSION
