"""Tool version lookup for adapter outputs."""

import os
import re
import sys
import tomllib
from importlib import metadata as importlib_metadata
from pathlib import Path

# When set *and the process is a test run*, overrides the resolved tool version
# everywhere outputs embed it. The test suite pins this to a placeholder so
# golden fixtures stay version-agnostic and a release version bump never churns
# them (Ticket 098, strategy B). It is refused anywhere else: see tool_version.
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


# One refusal per process: tool_version() is consulted for every envelope that
# is built, and repeating the notice per field would bury it in its own noise.
_override_refusal_reported = False


def _refuse_override(override: str) -> None:
    """Say the override was ignored, on a path that cannot abort the run.

    This was a ``warnings.warn(..., RuntimeWarning)``. Under ``-W error`` /
    ``PYTHONWARNINGS=error`` — standard CI hardening, and what a caller sets to
    make a library's own deprecations fatal — that raises, so a stale
    ``BVLOS_SIM_TOOL_VERSION`` left in a shell profile killed every command with
    exit 1, a code outside the documented set, for an input the tool had already
    decided to ignore. A refusal must never be more destructive than the thing
    it refuses.

    stderr keeps the notice where an operator and a CI log both see it while
    leaving stdout — the artifact — untouched. It is emitted once per process
    because ``tool_version()`` is called per envelope field, and a write that
    fails (closed or full stderr) is dropped rather than escalated, for the
    same reason the warning is gone.
    """
    global _override_refusal_reported
    if _override_refusal_reported:
        return
    _override_refusal_reported = True
    try:
        print(
            f"Warning: ignoring {TOOL_VERSION_ENV}={override!r}. The tool "
            "version recorded in an output envelope is provenance, not "
            "configuration, and is overridable only under the test suite.",
            file=sys.stderr,
        )
    except (OSError, ValueError):
        pass


def _running_under_pytest() -> bool:
    """Whether this process is a test run, and so may pin its own tool version.

    Reads ``sys.modules`` rather than a marker variable such as
    ``PYTEST_CURRENT_TEST`` deliberately: the entire point of the check is that
    the ambient environment must not get to choose the answer. Nothing an
    operator can export from a shell profile puts pytest in this process.
    """
    return "pytest" in sys.modules


def tool_version() -> str:
    """Return the bvlos-sim version embedded in generated outputs.

    ``tool_version`` is the one field in an evidence bundle that says which
    code produced it, and the sha256 provenance carried alongside it for
    regulatory audit is worth nothing if that field can be dictated by the
    ambient environment. So the ``BVLOS_SIM_TOOL_VERSION`` override applies
    only to a test run, which is the one context that needs it: it exists so
    golden fixtures stay version-agnostic across a release bump (Ticket 098).

    Anywhere else the resolved package version wins and the override is
    refused out loud — on stderr, see :func:`_refuse_override`, because a
    refusal that can itself abort the CLI is worse than the misconfiguration.
    It used to be honored unconditionally and silently, so
    ``BVLOS_SIM_TOOL_VERSION=99.99.99-EVIL`` relabelled every envelope, and a
    stale value left exported in a batch worker's shell profile mislabelled
    every artifact that worker produced — a trap ``docs/tickets/103`` already
    had to warn operators about in prose, having no way to enforce it here.
    """
    override = os.environ.get(TOOL_VERSION_ENV)
    if override:
        if _running_under_pytest():
            return override
        _refuse_override(override)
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
