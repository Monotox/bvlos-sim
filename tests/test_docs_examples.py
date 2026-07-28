"""The examples printed in the docs must be the examples the code produces.

Two failure modes are covered here.

*Inputs*: a new user without the repository's ``examples/`` directory authors
their first mission from the YAML blocks in ``docs/missions.md``. A block that
fails schema validation is a broken front door — but schema validity is a low
bar. A block can validate perfectly and still be unusable, because it trips a
GO-blocking warning the page never mentions. ``docs/missions.md`` promises that
every YAML example on it passes ``--validate-only`` exactly as written; these
tests hold it to the stronger promise it implies, which is that following the
page gets you to a ``GO``.

*Outputs*: ``examples/real_world/README.md`` and ``docs/getting-started.md``
quote command output verbatim. Those numbers rotted once already — the reserve
percentage, the flight time, the failure code, the energy total and the sized
battery capacity were all stale. The tests at the bottom re-run the commands and
pin what each page claims to what the CLI prints.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner
import yaml

from bvlos_sim.adapters.cli import app
from bvlos_sim.schemas.mission import MissionPlan
from bvlos_sim.schemas.vehicle import VehicleProfile

REPO_ROOT = Path(__file__).resolve().parents[1]
_DOC = REPO_ROOT / "docs" / "missions.md"
_REAL_WORLD_README = REPO_ROOT / "examples" / "real_world" / "README.md"
_GETTING_STARTED = REPO_ROOT / "docs" / "getting-started.md"
_CALIBRATION = REPO_ROOT / "examples/calibration/quadplane_v1_calibration.json"
_CALIBRATION_TRACE = REPO_ROOT / "examples/flight_logs/pipeline_demo_001_trace.json"

runner = CliRunner()

# The vehicle block in docs/missions.md is a template: it declares
# `calibration_status: placeholder_values` on purpose, and the page explains
# exactly why that blocks GO. Every *other* warning the doc example raises is a
# defect in the example, not a lesson — an author who copies the page cannot
# know to fix something the page never mentions.
DELIBERATE_DOC_WARNINGS = frozenset({"ENERGY_MODEL_UNCALIBRATED"})


def _yaml_blocks(section_heading: str) -> list[str]:
    """YAML fences inside one section, stopping at the next same-or-higher one.

    ``### Constraints`` must not swallow ``### Estimation settings``: a section
    ends at the next heading whose level is less than or equal to its own.
    ``#`` inside a fenced block is a YAML comment, not a heading, so fences are
    tracked while scanning.
    """
    text = _DOC.read_text(encoding="utf-8")
    start = text.index(section_heading)
    level = len(section_heading) - len(section_heading.lstrip("#"))
    lines = text[start:].splitlines(keepends=True)
    body = [lines[0]]
    in_fence = False
    for line in lines[1:]:
        if line.startswith("```"):
            in_fence = not in_fence
        elif not in_fence:
            after_hashes = line.lstrip("#")
            depth = len(line) - len(after_hashes)
            if 0 < depth <= level and after_hashes.startswith(" "):
                break
        body.append(line)
    return re.findall(r"```yaml\n(.*?)```", "".join(body), flags=re.DOTALL)


def _estimate(mission: Path, vehicle: Path, *extra: str) -> dict:
    result = runner.invoke(
        app,
        ["estimate", str(mission), str(vehicle), "--format", "json", *extra],
    )
    assert result.stdout, result.output
    return json.loads(result.stdout)


def test_minimal_mission_example_validates() -> None:
    blocks = _yaml_blocks("## Mission (`mission.v7`)")
    assert blocks, "missions.md lost its minimal mission example"
    MissionPlan.model_validate(yaml.safe_load(blocks[0]))


def test_vehicle_example_validates() -> None:
    blocks = _yaml_blocks("## Vehicle (`vehicle.v6`)")
    assert blocks, "missions.md lost its vehicle example"
    VehicleProfile.model_validate(yaml.safe_load(blocks[0]))


def test_constraints_example_validates_inside_minimal_mission() -> None:
    mission = yaml.safe_load(_yaml_blocks("## Mission (`mission.v7`)")[0])
    constraint_blocks = _yaml_blocks("### Constraints")
    assert constraint_blocks
    mission.update(yaml.safe_load(constraint_blocks[0]))
    MissionPlan.model_validate(mission)


def test_resource_systems_example_validates_on_the_vehicle_example() -> None:
    """The page documents `resource_systems`; the field names are unforgiving.

    `battery_capacity_wh` is not `capacity_wh`, `resource_id` is required, and
    `continuous_power_w` is mandatory for external_power. Authoring the block
    from prose alone took several rounds of trial and error, so the page now
    carries a worked example and this pins it.
    """
    blocks = _yaml_blocks("### Resource systems")
    assert blocks, "missions.md lost its resource_systems example"
    vehicle = yaml.safe_load(_yaml_blocks("## Vehicle (`vehicle.v6`)")[0])
    vehicle.update(yaml.safe_load(blocks[0]))
    profile = VehicleProfile.model_validate(vehicle)
    assert [system.resource_id for system in profile.resource_systems] == [
        "fiber-power-primary",
        "onboard-battery-backup",
    ]


# --- the doc examples must actually run, not merely validate ---------------


@pytest.fixture(scope="module")
def doc_pair(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """The minimal mission and vehicle blocks, written out exactly as printed."""
    directory = tmp_path_factory.mktemp("doc_example")
    mission = directory / "mission.yaml"
    vehicle = directory / "vehicle.yaml"
    mission.write_text(_yaml_blocks("## Mission (`mission.v7`)")[0], encoding="utf-8")
    vehicle.write_text(_yaml_blocks("## Vehicle (`vehicle.v6`)")[0], encoding="utf-8")
    return mission, vehicle


def test_doc_example_pair_estimates_successfully(
    doc_pair: tuple[Path, Path],
) -> None:
    envelope = _estimate(*doc_pair)
    assert envelope["result"]["status"] == "success", envelope["result"].get("failure")


def test_doc_example_pair_raises_no_undocumented_warning(
    doc_pair: tuple[Path, Path],
) -> None:
    """A GO-blocking warning the page never explains is a broken example.

    The vehicle block once set `mass.operating_mass_kg` without the reference
    conditions it requires, which raised ENERGY_REFERENCE_CONDITIONS_MISSING
    and put the page's own example permanently out of reach of a GO. Schema
    validation passed the whole time.
    """
    envelope = _estimate(*doc_pair)
    codes = {warning["code"] for warning in envelope["result"]["warnings"]}
    unexpected = codes - DELIBERATE_DOC_WARNINGS
    assert not unexpected, (
        f"docs/missions.md examples raise {sorted(unexpected)}, which blocks GO "
        "and is not explained on the page. Either fix the example or document "
        "the warning and add it to DELIBERATE_DOC_WARNINGS."
    )


def test_doc_example_pair_is_blocked_only_by_what_the_page_declares(
    doc_pair: tuple[Path, Path],
) -> None:
    """The minimal example is NO-GO for exactly two documented reasons.

    It supplies no assets, so every evidence category except energy and rth is
    missing; and it ships placeholder coefficients on purpose. Nothing else may
    stand between the page's example and a GO.
    """
    readiness = _estimate(*doc_pair)["operational_readiness"]
    assert readiness["failed_checks"] == ["warnings"]
    assert set(readiness["warning_codes"]) == DELIBERATE_DOC_WARNINGS
    assert set(readiness["missing_evidence"]) == {
        "geofence",
        "landing_zone",
        "resource",
        "link",
        "obstacle",
        "weather",
        "ground_risk",
    }


def test_doc_blocks_compose_into_a_go(tmp_path: Path) -> None:
    """Follow the page and you reach a GO.

    Every block is taken from docs/missions.md verbatim — the minimal mission,
    the constraints, the link systems, the SORA evidence, the vehicle, and the
    resource systems — with only the asset *paths* pointed at the repository's
    reference data, because the page cannot ship files. If this fails, the page
    documents a route to GO that does not exist.
    """
    mission = yaml.safe_load(_yaml_blocks("## Mission (`mission.v7`)")[0])
    mission.update(yaml.safe_load(_yaml_blocks("### Constraints")[0]))
    mission.update(yaml.safe_load(_yaml_blocks("### Link systems")[0]))
    for block in _yaml_blocks("## SORA evidence"):
        mission.update(yaml.safe_load(block))
    mission["departure_time"] = "2026-07-21T12:00:00Z"
    mission["assets"] = {
        "geofences_file": str(REPO_ROOT / "data/geofences/demo.geojson"),
        "landing_zones_file": str(REPO_ROOT / "data/landing_zones/demo.geojson"),
        "obstacles_file": str(REPO_ROOT / "data/obstacles/demo.geojson"),
        "terrain_file": str(
            REPO_ROOT / "examples/missions/assets/pipeline_terrain_grid.yaml"
        ),
        "population_grid_file": str(
            REPO_ROOT / "examples/missions/assets/pipeline_population_grid.yaml"
        ),
        "wind_grid_file": str(REPO_ROOT / "examples/wind/pipeline_wind_grid.yaml"),
    }

    vehicle_blocks = _yaml_blocks("## Vehicle (`vehicle.v6`)")
    vehicle = yaml.safe_load(vehicle_blocks[0])
    vehicle.update(yaml.safe_load(_yaml_blocks("### Resource systems")[0]))

    mission_path = tmp_path / "mission.yaml"
    vehicle_path = tmp_path / "vehicle.yaml"
    mission_path.write_text(yaml.safe_dump(mission), encoding="utf-8")
    vehicle_path.write_text(yaml.safe_dump(vehicle), encoding="utf-8")

    readiness = _estimate(
        mission_path,
        vehicle_path,
        "--calibration",
        str(_CALIBRATION),
        "--calibration-traces",
        str(_CALIBRATION_TRACE),
    )["operational_readiness"]
    assert readiness["missing_evidence"] == []
    assert readiness["failed_checks"] == []
    assert readiness["is_go"] is True


# --- assets shipped with the alpine demo ------------------------------------


def test_alpine_terrain_asset_has_no_sea_level_voids() -> None:
    """SRTM voids were written as 0.0, claiming sea level in the Alps."""

    asset = REPO_ROOT / "examples/real_world/assets/terrain.yaml"
    elevations = yaml.safe_load(asset.read_text(encoding="utf-8"))["elevations_m"]
    values = [value for row in elevations for value in row]

    assert 0.0 not in values
    assert min(values) > 100.0


def test_alpine_wind_asset_covers_the_altitudes_the_route_flies() -> None:
    """The demo shipped a wind grid that was zero everywhere the route flew.

    Its altitude axis was height above ground while the provider queries metres
    AMSL, and only the 10 m band held real values, so the flagship example
    demonstrated the wind model on a null input and reported 0.00 m/s.
    """

    asset = REPO_ROOT / "examples/real_world/assets/wind_grid.yaml"
    grid = yaml.safe_load(asset.read_text(encoding="utf-8"))

    assert grid["metadata"]["vertical_reference"] == "AMSL"
    # The route cruises around 550 m AMSL, so the axis has to bracket it.
    altitudes = grid["axes"]["altitude_m"]
    assert min(altitudes) < 550.0 < max(altitudes)

    speeds = [
        (east**2 + north**2) ** 0.5
        for time_slice in grid["values"]
        for band in time_slice
        for row in band
        for east, north in row
    ]
    assert min(speeds) > 0.0, "every cell must carry a real forecast value"


def test_alpine_demo_reports_non_zero_wind() -> None:
    """End to end: the checklist must not claim a calm flight on real data."""

    result = runner.invoke(
        app,
        [
            "estimate",
            str(REPO_ROOT / "examples/real_world/alpine_mission.yaml"),
            str(REPO_ROOT / "examples/real_world/quadplane_v1.yaml"),
            "--format",
            "checklist",
        ],
    )

    assert "worst wind 0.00 m/s" not in result.stdout
    assert "Weather limits" in result.stdout


# --- examples/real_world/README.md quotes real output -----------------------

_ALPINE_INFEASIBLE = REPO_ROOT / "examples/real_world/alpine_infeasible.yaml"
_SMALL_BATTERY = REPO_ROOT / "examples/real_world/quadplane_small_battery.yaml"
_SMALL_BATTERY_SIZING = (
    REPO_ROOT / "examples/real_world/quadplane_small_battery_sizing.yaml"
)


@pytest.fixture(scope="module")
def real_world_readme() -> str:
    return _REAL_WORLD_README.read_text(encoding="utf-8")


def test_readme_quotes_the_infeasible_summary_line(real_world_readme: str) -> None:
    result = runner.invoke(
        app,
        [
            "estimate",
            str(_ALPINE_INFEASIBLE),
            str(_SMALL_BATTERY),
            "--format",
            "summary",
            "--engineering-only",
        ],
    )
    line = result.stdout.strip()
    assert line, result.output
    assert line in real_world_readme, (
        f"examples/real_world/README.md does not quote the current summary line.\n"
        f"CLI prints: {line!r}"
    )


def test_readme_quotes_the_infeasible_energy_figures(real_world_readme: str) -> None:
    energy = _estimate(_ALPINE_INFEASIBLE, _SMALL_BATTERY)["result"]["energy"]
    for label, value in (
        ("consumed", energy["total_energy_wh"]),
        ("at landing", energy["reserve_at_landing_wh"]),
        ("reserve threshold", energy["reserve_threshold_wh"]),
    ):
        rendered = f"{value:.2f}".rstrip("0").rstrip(".")
        assert rendered in real_world_readme, (
            f"README no longer quotes the {label} figure {rendered} Wh"
        )
    assert f"{energy['battery_capacity_wh']:.0f} Wh" in real_world_readme


def test_readme_quotes_the_battery_sizing_line(real_world_readme: str) -> None:
    result = runner.invoke(
        app,
        [
            "size-battery",
            str(_ALPINE_INFEASIBLE),
            str(_SMALL_BATTERY_SIZING),
            "--format",
            "summary",
        ],
    )
    line = result.stdout.strip()
    assert line, result.output
    assert line in real_world_readme, (
        f"examples/real_world/README.md does not quote the current sizing line.\n"
        f"CLI prints: {line!r}"
    )


def test_readme_names_a_size_battery_pair_that_works() -> None:
    """The tutorial named a pair that exits 11; the README must not repeat it.

    `size-battery` needs battery_specific_energy_wh_per_kg and
    battery_excluded_operating_mass_kg. The demo profile carries neither, so
    only the `_sizing` sibling works — and the README has to say so.
    """
    without = runner.invoke(
        app, ["size-battery", str(_ALPINE_INFEASIBLE), str(_SMALL_BATTERY)]
    )
    assert without.exit_code == 11
    assert "capacity-mass feedback inputs" in without.stdout

    with_fields = runner.invoke(
        app, ["size-battery", str(_ALPINE_INFEASIBLE), str(_SMALL_BATTERY_SIZING)]
    )
    assert with_fields.exit_code == 0
    assert "quadplane_small_battery_sizing.yaml" in _REAL_WORLD_README.read_text(
        encoding="utf-8"
    )


# --- docs/getting-started.md quotes real output -----------------------------
#
# The tutorial is the page that carries the numbers, and it was the only major
# user-facing page no test covered — which is exactly why drift landed there.
# Its step-4 GO block quoted a reserve figure that two separate changes had
# moved (billing powered descent at hover power, and the n^2 load-factor
# penalty on fixed-wing arcs), and nothing failed. These tests re-run each
# tutorial step and pin both halves of what the page promises: the headline
# figures it prints, and the exit code it tells you to expect.

_ALPINE_MISSION = REPO_ROOT / "examples/real_world/alpine_mission.yaml"
_QUADPLANE_V1 = REPO_ROOT / "examples/real_world/quadplane_v1.yaml"
_GO_MISSION = REPO_ROOT / "examples/missions/pipeline_demo_001_go.yaml"
_GO_VEHICLE = REPO_ROOT / "examples/vehicles/quadplane_v1_complete.yaml"

_RESERVE_LINE = re.compile(
    r"reserve [\d.]+ Wh above threshold "
    r"\([\d.]+ Wh at landing, [\d.]+ Wh threshold\)"
)


@pytest.fixture(scope="module")
def getting_started() -> str:
    return _GETTING_STARTED.read_text(encoding="utf-8")


def _energy_line(stdout: str) -> str:
    """The `reserve N Wh above threshold (...)` clause of a checklist run."""
    match = _RESERVE_LINE.search(stdout)
    assert match, f"checklist printed no energy line:\n{stdout}"
    return match.group(0)


def test_getting_started_step_1_checklist_is_current(getting_started: str) -> None:
    """Step 1's energy figures and its NO-GO exit code.

    The page quotes the reserve, the energy at landing and the threshold in one
    line. Pinning the whole clause means any of the three moving fails here.
    """
    result = runner.invoke(
        app,
        [
            "estimate",
            str(_ALPINE_MISSION),
            str(_QUADPLANE_V1),
            "--format",
            "checklist",
        ],
    )
    assert result.exit_code == 10, result.output
    assert "The exit code is `10`" in getting_started

    line = _energy_line(result.stdout)
    assert line in getting_started, (
        f"docs/getting-started.md step 1 is stale.\nCLI prints: {line!r}"
    )


def test_getting_started_step_1_names_every_warning(getting_started: str) -> None:
    """A warning the tutorial does not name is a warning it does not explain.

    The page went from one warning to two when powered descent started being
    billed at hover power, and the `Warnings` count and `Blocked by:` line it
    quotes both went stale silently.
    """
    envelope = _estimate(_ALPINE_MISSION, _QUADPLANE_V1)
    codes = {warning["code"] for warning in envelope["result"]["warnings"]}
    assert codes, "the alpine demo is expected to raise warnings"
    missing = {code for code in codes if code not in getting_started}
    assert not missing, (
        f"docs/getting-started.md never mentions {sorted(missing)}, which the "
        "step-1 checklist prints and which blocks the GO it explains."
    )


def test_getting_started_step_2_summary_line_is_current(getting_started: str) -> None:
    """`--engineering-only` prints FEASIBLE and exits 0, exactly as quoted."""
    result = runner.invoke(
        app,
        [
            "estimate",
            str(_ALPINE_MISSION),
            str(_QUADPLANE_V1),
            "--format",
            "summary",
            "--engineering-only",
        ],
    )
    assert result.exit_code == 0, result.output
    line = result.stdout.strip()
    assert line.startswith("FEASIBLE"), line
    assert line in getting_started, (
        f"docs/getting-started.md step 2 is stale.\nCLI prints: {line!r}"
    )


def test_getting_started_step_2_claim_about_dropping_the_flag() -> None:
    """The page says the same run without the flag is INFEASIBLE at exit 10.

    The summary's status token follows the readiness gate, so a mission that is
    computationally fine still reads INFEASIBLE when evidence is missing. That
    is the sentence the tutorial uses to explain why the flag exists.
    """
    gated = runner.invoke(
        app,
        ["estimate", str(_ALPINE_MISSION), str(_QUADPLANE_V1), "--format", "summary"],
    )
    assert gated.exit_code == 10, gated.output
    assert gated.stdout.strip().startswith("INFEASIBLE")

    engineering = runner.invoke(
        app,
        [
            "estimate",
            str(_ALPINE_MISSION),
            str(_QUADPLANE_V1),
            "--format",
            "summary",
            "--engineering-only",
        ],
    )
    # Same reserve percentage on both sides; only the verdict word differs.
    reserve = re.search(r"reserve [-−\d.]+ %", gated.stdout)
    assert reserve and reserve.group(0) in engineering.stdout


def test_getting_started_step_3_summary_line_is_current(getting_started: str) -> None:
    """The infeasible counter-example, with its failure code."""
    result = runner.invoke(
        app,
        [
            "estimate",
            str(_ALPINE_INFEASIBLE),
            str(_SMALL_BATTERY),
            "--format",
            "summary",
        ],
    )
    assert result.exit_code == 10, result.output
    line = result.stdout.strip()
    assert "[RESERVE_BELOW_THRESHOLD]" in line, line
    assert line in getting_started, (
        f"docs/getting-started.md step 3 is stale.\nCLI prints: {line!r}"
    )


def test_getting_started_step_3_size_battery_figures_are_current(
    getting_started: str,
) -> None:
    """Every figure the page quotes from the elided `size-battery` block.

    The block is an excerpt, so this pins the lines it does show rather than the
    whole stdout — including the `## Battery Sizing:` header the page used to
    drop silently.
    """
    result = runner.invoke(
        app,
        ["size-battery", str(_ALPINE_INFEASIBLE), str(_SMALL_BATTERY_SIZING)],
    )
    assert result.exit_code == 0, result.output

    quoted = [
        line.strip()
        for line in result.stdout.splitlines()
        if line.startswith(
            (
                "## Battery Sizing:",
                "Mission energy required:",
                "Reserve threshold",
                "Minimum feasible capacity:",
                "Maximum feasible capacity:",
                "Recommendation:",
                "Status:",
            )
        )
    ]
    assert len(quoted) == 7, result.stdout
    for line in quoted:
        assert line in getting_started, (
            f"docs/getting-started.md no longer quotes {line!r} from size-battery"
        )


def test_getting_started_step_4_go_block_is_current(getting_started: str) -> None:
    """The tutorial's climax: the screen that proves the numbers are real.

    This is the assertion the page most needs. Its reserve figure moved twice in
    one day with nothing failing, because no test read this page.
    """
    result = runner.invoke(
        app,
        [
            "estimate",
            str(_GO_MISSION),
            str(_GO_VEHICLE),
            "--calibration",
            str(_CALIBRATION),
            "--calibration-traces",
            str(_CALIBRATION_TRACE),
            "--format",
            "checklist",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Status: GO" in result.stdout, result.stdout
    assert (
            "Acknowledged warnings     1      ENERGY_MODEL_PARTIALLY_CALIBRATED"
        ) in result.stdout, result.stdout

    line = _energy_line(result.stdout)
    assert line in getting_started, (
        f"docs/getting-started.md step 4 (the GO block) is stale.\n"
        f"CLI prints: {line!r}"
    )


def test_getting_started_step_4_every_quoted_checklist_row_is_current(
    getting_started: str,
) -> None:
    """The GO block is quoted whole, so every row of it has to match."""
    result = runner.invoke(
        app,
        [
            "estimate",
            str(_GO_MISSION),
            str(_GO_VEHICLE),
            "--calibration",
            str(_CALIBRATION),
            "--calibration-traces",
            str(_CALIBRATION_TRACE),
            "--format",
            "checklist",
        ],
    )
    rows = [
        line.rstrip()
        for line in result.stdout.splitlines()
        if line.startswith(("✓", "✗", "◌"))
    ]
    assert rows, result.stdout
    for row in rows:
        assert row in getting_started, (
            f"docs/getting-started.md step 4 no longer quotes {row!r}"
        )


def test_getting_started_step_4_claim_that_dropping_calibration_blocks_it() -> None:
    """"Drop the `--calibration` flag and run it again: ... back to NO-GO." """
    result = runner.invoke(
        app,
        ["estimate", str(_GO_MISSION), str(_GO_VEHICLE), "--format", "checklist"],
    )
    assert result.exit_code == 10, result.output
    assert "Status: NO-GO" in result.stdout
    assert "ENERGY_MODEL_UNCALIBRATED" in result.stdout


def test_getting_started_step_5_validate_only_exit_codes(getting_started: str) -> None:
    """`--validate-only` exits 0 on a good pair, and the page quotes its output."""
    result = runner.invoke(
        app,
        [
            "estimate",
            str(_ALPINE_MISSION),
            str(_QUADPLANE_V1),
            "--validate-only",
        ],
    )
    assert result.exit_code == 0, result.output
    for line in result.stdout.strip().splitlines():
        assert line.strip() in getting_started, (
            f"docs/getting-started.md no longer quotes {line.strip()!r}"
        )


def test_getting_started_links_to_a_heading_that_exists(getting_started: str) -> None:
    """The page deep-links into missions.md; the schema version is in the anchor.

    `vehicle.v5` became `vehicle.v6` and the anchor rotted into a 404 that no
    link checker in this repo would catch.
    """
    anchors = set(re.findall(r"missions\.md#([\w-]+)", getting_started))
    assert anchors, "step 3 lost its link into missions.md"

    headings = _DOC.read_text(encoding="utf-8").splitlines()
    slugs = {
        re.sub(r"[^\w\s-]", "", heading.lstrip("# ").lower()).strip().replace(" ", "-")
        for heading in headings
        if heading.startswith("#")
    }
    assert anchors <= slugs, f"dead anchors into missions.md: {sorted(anchors - slugs)}"
