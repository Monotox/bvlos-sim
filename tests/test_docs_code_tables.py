"""The code tables in docs/cli.md must list every code the estimator can emit.

The audit found the failure taxonomy had drifted badly — 27 of 38 `FailureCode`
values appeared in no document at all — and a warning table that silently loses
an entry is worse than one that never existed: `accepted_warning_codes` is
validated against the documented set, so an operator looking up a code that
blocks their GO finds nothing and has no way to know whether it is waivable.
These tests pin both tables to their enums in both directions, so adding a code
without documenting it fails, and documenting a code that no longer exists fails
too.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from bvlos_sim.estimator.core.enums import (
    NON_WAIVABLE_WARNING_CODES,
    FailureCode,
    WarningCode,
)

_DOC = Path(__file__).resolve().parents[1] / "docs" / "cli.md"
_MISSIONS_DOC = Path(__file__).resolve().parents[1] / "docs" / "missions.md"
_DESIGN_DOC = Path(__file__).resolve().parents[1] / "docs" / "design.md"

_COUNT_WORDS = {
    2: "Two",
    3: "Three",
    4: "Four",
    5: "Five",
    6: "Six",
    7: "Seven",
    8: "Eight",
    9: "Nine",
}


def _table_codes(section_heading: str) -> set[str]:
    """Codes in the leading `Code` column of the table under a heading."""
    text = _DOC.read_text(encoding="utf-8")
    start = text.index(section_heading)
    level = len(section_heading) - len(section_heading.lstrip("#"))
    body: list[str] = []
    for line in text[start:].splitlines()[1:]:
        after_hashes = line.lstrip("#")
        depth = len(line) - len(after_hashes)
        if 0 < depth <= level and after_hashes.startswith(" "):
            break
        body.append(line)
    return set(
        re.findall(r"^\| `([A-Z0-9_]+)` \|", "\n".join(body), flags=re.MULTILINE)
    )


@pytest.fixture(scope="module")
def documented_warnings() -> set[str]:
    return _table_codes("## Warnings")


@pytest.fixture(scope="module")
def documented_failures() -> set[str]:
    return _table_codes("## Failure codes")


def test_every_warning_code_is_documented(documented_warnings: set[str]) -> None:
    undocumented = {code.value for code in WarningCode} - documented_warnings
    assert not undocumented, (
        f"docs/cli.md#warnings does not list {sorted(undocumented)}. Every "
        "WarningCode blocks GO until it is accepted, and acceptance is "
        "validated against this table."
    )


def test_no_documented_warning_code_is_invented(documented_warnings: set[str]) -> None:
    invented = documented_warnings - {code.value for code in WarningCode}
    assert not invented, (
        f"docs/cli.md#warnings lists {sorted(invented)}, which the estimator "
        "cannot emit."
    )


def test_every_failure_code_is_documented(documented_failures: set[str]) -> None:
    undocumented = {code.value for code in FailureCode} - documented_failures
    assert not undocumented, (
        f"docs/cli.md#failure-codes does not list {sorted(undocumented)}."
    )


def test_no_documented_failure_code_is_invented(documented_failures: set[str]) -> None:
    invented = documented_failures - {code.value for code in FailureCode}
    assert not invented, (
        f"docs/cli.md#failure-codes lists {sorted(invented)}, which the "
        "estimator cannot emit."
    )


def test_the_warning_table_marks_exactly_the_non_waivable_codes() -> None:
    """A code marked waivable in the doc but rejected by the schema is a trap.

    The operator writes it into `accepted_warning_codes`, the mission stops
    validating, and the page they followed is the reason.
    """
    text = _DOC.read_text(encoding="utf-8")
    marked = set(
        re.findall(
            r"^\| `([A-Z0-9_]+)` \| \*\*Non-waivable\.\*\*", text, flags=re.MULTILINE
        )
    )

    assert marked == set(NON_WAIVABLE_WARNING_CODES)


def test_the_warning_section_states_the_non_waivable_count() -> None:
    """The prose said "two" long after the set held three."""
    expected = _COUNT_WORDS[len(NON_WAIVABLE_WARNING_CODES)]
    text = _DOC.read_text(encoding="utf-8")

    assert f"\n{expected} cannot." in text, (
        f"docs/cli.md#warnings must open its non-waivable paragraph with "
        f"{expected!r}: NON_WAIVABLE_WARNING_CODES holds "
        f"{len(NON_WAIVABLE_WARNING_CODES)} codes."
    )


def test_the_missions_page_names_the_same_non_waivable_codes() -> None:
    """Two pages describing the same rule must not disagree about its size."""
    expected = _COUNT_WORDS[len(NON_WAIVABLE_WARNING_CODES)]
    text = _MISSIONS_DOC.read_text(encoding="utf-8")

    assert f'!!! warning "{expected} codes cannot be accepted"' in text
    for code in sorted(NON_WAIVABLE_WARNING_CODES):
        assert f"`{code}`" in text, (
            f"docs/missions.md never names {code}, which "
            "constraints.accepted_warning_codes rejects."
        )


def test_the_design_page_names_the_same_non_waivable_codes() -> None:
    """design.md explains the fail-closed floor and drifted to a stale count.

    It said "three" long after the set held four, because only cli.md and
    missions.md were pinned. The page a reader trusts for *why* the floor
    exists must not disagree with the two that list it.
    """
    expected = _COUNT_WORDS[len(NON_WAIVABLE_WARNING_CODES)].lower()
    raw = _DESIGN_DOC.read_text(encoding="utf-8")
    # Prose is hard-wrapped; a rewrap must not fail this test.
    text = " ".join(raw.split())

    assert f"any of the {expected} would be waiving" in text, (
        f"docs/design.md must state the non-waivable floor holds {expected} "
        f"codes: NON_WAIVABLE_WARNING_CODES holds "
        f"{len(NON_WAIVABLE_WARNING_CODES)}."
    )
    for code in sorted(NON_WAIVABLE_WARNING_CODES):
        assert f"`{code}`" in text, (
            f"docs/design.md never names {code}, which the fail-closed floor "
            "makes permanently blocking."
        )
