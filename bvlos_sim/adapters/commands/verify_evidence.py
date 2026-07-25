"""SITL evidence checksum verification command."""

from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path

import typer

import bvlos_sim.adapters.cli_contract as cli
from bvlos_sim.adapters.io import InputLoadError
from bvlos_sim.adapters.sitl.evidence_io import load_sitl_evidence_bundle
from bvlos_sim.schemas import SitlArtifactReference, SitlEvidenceBundle

_READ_CHUNK_BYTES = 1 << 20


class ArtifactCheckStatus(StrEnum):
    OK = "OK"
    MISMATCH = "MISMATCH"
    MISSING = "MISSING"
    SKIPPED = "SKIPPED"


@dataclass(frozen=True)
class ArtifactCheck:
    """Outcome of re-verifying one recorded artifact checksum.

    `unchecksummed_file` marks the case that matters to the chain of custody:
    a reference to a real file on disk that the bundle never recorded a digest
    for. A skipped reference that names no local file at all — an embedded
    report payload, say — is not such a gap, because there is nothing outside
    the bundle that a checksum could have pinned down.
    """

    status: ArtifactCheckStatus
    role: str
    path: str
    note: str | None = None
    unchecksummed_file: bool = False


def _bundle_artifact_references(
    bundle: SitlEvidenceBundle,
) -> list[SitlArtifactReference]:
    return [
        *bundle.inputs,
        *bundle.expected.reports,
        *bundle.observed.telemetry,
        *bundle.observed.command_logs,
        *bundle.observed.simulator_logs,
        *bundle.observed.adapter_logs,
    ]


def _file_sha256(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(_READ_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _names_local_file(path: str) -> bool:
    """Return whether an artifact reference points at a file on disk.

    `load_sitl_evidence_bundle` resolves relative artifact paths against the
    bundle's directory but leaves anything carrying a URI scheme alone — the
    `embedded:<scenario-id>` report reference every bundle contains, for one.
    The scheme test here mirrors the loader's so both agree on which references
    can be opened and hashed at all.
    """
    return ":" not in path.split("/", maxsplit=1)[0]


def _check_artifact(reference: SitlArtifactReference) -> ArtifactCheck:
    role = reference.role.value
    if reference.sha256 is None:
        local_file = _names_local_file(reference.path)
        return ArtifactCheck(
            status=ArtifactCheckStatus.SKIPPED,
            role=role,
            path=reference.path,
            note=(
                "no recorded sha256"
                if local_file
                else "no recorded sha256; not a local file"
            ),
            unchecksummed_file=local_file,
        )
    # load_sitl_evidence_bundle already resolved relative paths against the
    # bundle file's directory; URI references cannot be re-read locally.
    artifact_path = Path(reference.path)
    try:
        computed = _file_sha256(artifact_path)
    except OSError as exc:
        return ArtifactCheck(
            status=ArtifactCheckStatus.MISSING,
            role=role,
            path=reference.path,
            note=f"unreadable artifact file ({type(exc).__name__})",
        )
    if computed != reference.sha256.lower():
        return ArtifactCheck(
            status=ArtifactCheckStatus.MISMATCH,
            role=role,
            path=reference.path,
            note=f"recorded {reference.sha256.lower()}, computed {computed}",
        )
    return ArtifactCheck(status=ArtifactCheckStatus.OK, role=role, path=reference.path)


def _render_check_line(check: ArtifactCheck) -> str:
    line = f"{check.status.value:<8} {check.role:<15} {check.path}"
    if check.note is not None:
        line += f" ({check.note})"
    return line


def _verdict_reasons(
    checks: list[ArtifactCheck],
    counts: dict[ArtifactCheckStatus, int],
    *,
    allow_unchecksummed: bool,
) -> list[str]:
    """Return every reason this bundle fails verification, in severity order.

    Counting only mismatches and missing files would let the emptiest possible
    bundle pass: strip every `sha256` field — which is what a tamperer or a
    broken producer leaves behind — and every artifact is skipped, nothing is
    compared, and the command reports success. Verification that verified
    nothing is not a pass, so an absence of confirmed checksums fails on its
    own, as does any local artifact file the bundle never checksummed.
    """
    reasons: list[str] = []
    if counts[ArtifactCheckStatus.MISMATCH]:
        reasons.append("recorded checksums do not match the artifact files")
    if counts[ArtifactCheckStatus.MISSING]:
        reasons.append("referenced artifact files could not be read")
    if not counts[ArtifactCheckStatus.OK]:
        reasons.append("no recorded checksum could be verified")
    unchecksummed = sum(1 for check in checks if check.unchecksummed_file)
    if unchecksummed and not allow_unchecksummed:
        noun = "file" if unchecksummed == 1 else "files"
        verb = "carries" if unchecksummed == 1 else "carry"
        reasons.append(
            f"{unchecksummed} artifact {noun} {verb} no recorded sha256; "
            "pass --allow-unchecksummed to accept an unverifiable reference"
        )
    return reasons


def _render_verdict(
    checks: list[ArtifactCheck],
    *,
    allow_unchecksummed: bool,
) -> tuple[str, cli.VerifyExitCode]:
    counts = {
        status: sum(1 for check in checks if check.status is status)
        for status in ArtifactCheckStatus
    }
    summary = (
        f"{counts[ArtifactCheckStatus.OK]} ok, "
        f"{counts[ArtifactCheckStatus.MISMATCH]} mismatch, "
        f"{counts[ArtifactCheckStatus.MISSING]} missing, "
        f"{counts[ArtifactCheckStatus.SKIPPED]} skipped"
    )
    reasons = _verdict_reasons(
        checks, counts, allow_unchecksummed=allow_unchecksummed
    )
    if reasons:
        return (
            f"verify: FAIL ({summary}): {'; '.join(reasons)}",
            cli.VerifyExitCode.FAILED,
        )
    return f"verify: PASS ({summary})", cli.VerifyExitCode.PASSED


def verify(
    evidence: Path = typer.Argument(
        ...,
        help="Path to a sitl-evidence.v1 JSON or YAML bundle.",
    ),
    allow_unchecksummed: bool = typer.Option(
        False,
        "--allow-unchecksummed",
        help=(
            "Accept artifact files the bundle never checksummed. "
            "At least one recorded checksum must still verify."
        ),
    ),
) -> None:
    """Re-verify the recorded artifact checksums of a SITL evidence bundle.

    Loads the bundle, recomputes the SHA-256 of every referenced artifact file
    (relative artifact paths resolve against the bundle file's directory), and
    compares each digest against the checksum recorded in the bundle. One line
    is printed per artifact — OK, MISMATCH, MISSING (file absent or
    unreadable), or SKIPPED when the reference carries no recorded sha256 —
    followed by a verdict line that names every reason a bundle failed.

    Passing requires that at least one recorded checksum verified and that
    every reference to a local file carries a checksum; --allow-unchecksummed
    waives the second requirement for bundles that are knowingly partial. A
    reference that names no local file, such as the `embedded:` scenario
    report every bundle carries, is skipped without counting against either
    requirement — its payload lives inside the bundle, so no external checksum
    could pin it down.

    Exits 0 when the bundle verifies, 10 when it does not, and 11 when the
    bundle itself is unreadable or fails schema validation.
    """

    try:
        bundle, _document = load_sitl_evidence_bundle(evidence)
        checks = [
            _check_artifact(reference)
            for reference in _bundle_artifact_references(bundle)
        ]
        for check in checks:
            typer.echo(_render_check_line(check))
        verdict, exit_code = _render_verdict(
            checks, allow_unchecksummed=allow_unchecksummed
        )
        typer.echo(verdict)
        raise typer.Exit(code=int(exit_code))
    except InputLoadError as exc:
        cli._exit_with_cli_error(
            str(exc),
            command="verify",
            code=cli.CliExitCode.INVALID_INPUT,
            details=exc.to_context(),
        )
    except typer.Exit:
        raise
    except Exception as exc:
        cli._exit_with_cli_error(
            str(exc),
            command="verify",
            code=cli.CliExitCode.INTERNAL_ERROR,
        )
