"""Tests for the `verify` evidence checksum re-verification command."""

import json
from pathlib import Path

from typer.testing import CliRunner

from bvlos_sim.adapters.cli import CliExitCode, VerifyExitCode, app

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "golden"

runner = CliRunner()


def _write_fixture_tree(tmp_path: Path) -> Path:
    """Copy the golden passed scenario and its inputs into a flat tmp tree."""
    scenario_text = (
        (FIXTURE_ROOT / "scenarios" / "passed" / "scenario.yaml")
        .read_text(encoding="utf-8")
        .replace("../../success/mission.yaml", "mission.yaml")
        .replace("../../success/vehicle.yaml", "vehicle.yaml")
    )
    scenario_path = tmp_path / "scenario.yaml"
    scenario_path.write_text(scenario_text, encoding="utf-8")
    for name in ("mission.yaml", "vehicle.yaml"):
        (tmp_path / name).write_bytes((FIXTURE_ROOT / "success" / name).read_bytes())
    return scenario_path


def _write_evidence_bundle(tmp_path: Path) -> Path:
    """Produce a contract-only sitl-evidence.v1 bundle referencing tmp inputs."""
    scenario_path = _write_fixture_tree(tmp_path)
    bundle_path = tmp_path / "out" / "evidence.json"
    bundle_path.parent.mkdir()
    result = runner.invoke(
        app, ["sitl", str(scenario_path), "--output", str(bundle_path)]
    )
    assert result.exit_code == int(CliExitCode.SUCCESS)
    return bundle_path


def test_verify_passes_on_untampered_bundle(tmp_path: Path) -> None:
    bundle_path = _write_evidence_bundle(tmp_path)

    result = runner.invoke(app, ["verify", str(bundle_path)])

    assert result.exit_code == int(VerifyExitCode.PASSED)
    for role in ("scenario", "mission", "vehicle"):
        assert f"OK       {role}" in result.output
    assert "verify: PASS" in result.output


def _strip_checksums(bundle_path: Path, *, roles: set[str] | None = None) -> None:
    """Remove recorded sha256 digests from a bundle, as a tamperer would.

    With `roles` omitted every digest goes, which is the case that used to slip
    through verification entirely; naming roles leaves the rest of the chain of
    custody intact so the knowingly-partial bundle can be exercised too.
    """
    payload = json.loads(bundle_path.read_text(encoding="utf-8"))
    for reference in payload["inputs"]:
        if roles is None or reference["role"] in roles:
            reference.pop("sha256", None)
    bundle_path.write_text(json.dumps(payload), encoding="utf-8")


def test_verify_skips_references_without_recorded_checksum(tmp_path: Path) -> None:
    bundle_path = _write_evidence_bundle(tmp_path)

    result = runner.invoke(app, ["verify", str(bundle_path)])

    # The embedded scenario-report reference carries no sha256; it names no
    # file on disk, so it must be reported but must not fail the verdict.
    assert result.exit_code == int(VerifyExitCode.PASSED)
    assert "SKIPPED" in result.output
    assert "no recorded sha256" in result.output


def test_verify_fails_when_every_checksum_is_stripped(tmp_path: Path) -> None:
    """A bundle that verified nothing at all must not report success.

    Stripping every digest is what a tamperer or a broken producer leaves
    behind, and it once turned the whole chain-of-custody check into a
    six-line PASS with exit 0.
    """
    bundle_path = _write_evidence_bundle(tmp_path)
    _strip_checksums(bundle_path)

    result = runner.invoke(app, ["verify", str(bundle_path)])

    assert result.exit_code == int(VerifyExitCode.FAILED)
    assert "verify: FAIL (0 ok," in result.output
    assert "no recorded checksum could be verified" in result.output
    assert "--allow-unchecksummed" in result.output


def test_verify_stripped_bundle_fails_even_with_allow_unchecksummed(
    tmp_path: Path,
) -> None:
    bundle_path = _write_evidence_bundle(tmp_path)
    _strip_checksums(bundle_path)

    result = runner.invoke(app, ["verify", str(bundle_path), "--allow-unchecksummed"])

    # The flag waives missing digests, never the requirement that something
    # was actually verified.
    assert result.exit_code == int(VerifyExitCode.FAILED)
    assert "no recorded checksum could be verified" in result.output


def test_verify_fails_when_one_local_artifact_has_no_checksum(tmp_path: Path) -> None:
    bundle_path = _write_evidence_bundle(tmp_path)
    _strip_checksums(bundle_path, roles={"vehicle"})

    result = runner.invoke(app, ["verify", str(bundle_path)])

    assert result.exit_code == int(VerifyExitCode.FAILED)
    assert "1 artifact file carries no recorded sha256" in result.output


def test_verify_allow_unchecksummed_passes_a_knowingly_partial_bundle(
    tmp_path: Path,
) -> None:
    bundle_path = _write_evidence_bundle(tmp_path)
    _strip_checksums(bundle_path, roles={"vehicle"})

    result = runner.invoke(app, ["verify", str(bundle_path), "--allow-unchecksummed"])

    assert result.exit_code == int(VerifyExitCode.PASSED)
    assert "verify: PASS" in result.output


def test_verify_verdict_names_every_failure_reason(tmp_path: Path) -> None:
    bundle_path = _write_evidence_bundle(tmp_path)
    _strip_checksums(bundle_path, roles={"vehicle"})
    (tmp_path / "mission.yaml").unlink()

    result = runner.invoke(app, ["verify", str(bundle_path)])

    assert result.exit_code == int(VerifyExitCode.FAILED)
    assert "referenced artifact files could not be read" in result.output
    assert "1 artifact file carries no recorded sha256" in result.output


def test_verify_detects_tampered_artifact_byte(tmp_path: Path) -> None:
    bundle_path = _write_evidence_bundle(tmp_path)
    mission_path = tmp_path / "mission.yaml"
    original = bytearray(mission_path.read_bytes())
    original[-1] ^= 0x01
    mission_path.write_bytes(bytes(original))

    result = runner.invoke(app, ["verify", str(bundle_path)])

    assert result.exit_code == int(VerifyExitCode.FAILED)
    assert "MISMATCH mission" in result.output
    assert "recorded" in result.output
    assert "computed" in result.output
    assert "verify: FAIL" in result.output


def test_verify_reports_missing_artifact_file(tmp_path: Path) -> None:
    bundle_path = _write_evidence_bundle(tmp_path)
    (tmp_path / "vehicle.yaml").unlink()

    result = runner.invoke(app, ["verify", str(bundle_path)])

    assert result.exit_code == int(VerifyExitCode.FAILED)
    assert "MISSING  vehicle" in result.output
    assert "verify: FAIL" in result.output


def test_verify_resolves_relative_artifact_paths_from_bundle_directory(
    tmp_path: Path,
) -> None:
    bundle_path = _write_evidence_bundle(tmp_path)
    payload = json.loads(bundle_path.read_text(encoding="utf-8"))

    # The bundle written with --output records portable relative input paths;
    # verify must resolve them against the bundle file's directory, not cwd.
    assert all(
        not Path(reference["path"]).is_absolute() for reference in payload["inputs"]
    )
    result = runner.invoke(app, ["verify", str(bundle_path)])
    assert result.exit_code == int(VerifyExitCode.PASSED)


def test_verify_invalid_bundle_exits_invalid_input(tmp_path: Path) -> None:
    bad_bundle = tmp_path / "bad-evidence.json"
    bad_bundle.write_text("{bad json", encoding="utf-8")

    result = runner.invoke(app, ["verify", str(bad_bundle)])

    assert result.exit_code == int(VerifyExitCode.INVALID_INPUT)
    payload = json.loads(result.output)
    assert payload["command"] == "verify"
    assert payload["status"] == "error"


def test_verify_unreadable_bundle_path_exits_invalid_input(tmp_path: Path) -> None:
    result = runner.invoke(app, ["verify", str(tmp_path / "does-not-exist.json")])

    assert result.exit_code == int(VerifyExitCode.INVALID_INPUT)
    payload = json.loads(result.output)
    assert payload["command"] == "verify"
    assert payload["status"] == "error"


def test_verify_schema_invalid_bundle_exits_invalid_input(tmp_path: Path) -> None:
    bundle_path = _write_evidence_bundle(tmp_path)
    payload = json.loads(bundle_path.read_text(encoding="utf-8"))
    payload["schema_version"] = "sitl-evidence.v999"
    bundle_path.write_text(json.dumps(payload), encoding="utf-8")

    result = runner.invoke(app, ["verify", str(bundle_path)])

    assert result.exit_code == int(VerifyExitCode.INVALID_INPUT)
    payload = json.loads(result.output)
    assert payload["command"] == "verify"
    assert payload["status"] == "error"
