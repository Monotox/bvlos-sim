"""YAML/JSON input loading adapters for CLI surfaces."""

import json
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from bvlos_sim.estimator.core.results import EstimatorContextValue
from bvlos_sim.schemas import MissionPlan, VehicleProfile
from bvlos_sim.schemas.mission import MISSION_SCHEMA_VERSION

# libyaml parses identical YAML ~8x faster; large terrain/population grids
# make the difference operationally visible.
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


@dataclass(frozen=True)
class InputDocument:
    path: Path
    format: str
    sha256: str


class InputLoadStage(StrEnum):
    FORMAT_DETECTION = "format_detection"
    READ = "read"
    PARSE = "parse"
    ROOT_TYPE = "root_type"
    SCHEMA_VALIDATION = "schema_validation"


class InputLoadError(ValueError):
    """Raised when an input file cannot be parsed or validated."""

    def __init__(
        self,
        message: str,
        *,
        input_name: str,
        path: Path,
        stage: InputLoadStage,
        details: dict[str, EstimatorContextValue] | None = None,
        document: InputDocument | None = None,
    ) -> None:
        super().__init__(message)
        self.input_name = input_name
        self.path = path
        self.stage = stage
        self.details = details or {}
        self.document = document

    def to_context(self) -> dict[str, EstimatorContextValue]:
        return {
            "input_name": self.input_name,
            "path": str(self.path),
            "stage": self.stage.value,
            **self.details,
        }


def validation_error_summary(
    exc: ValidationError,
) -> dict[str, EstimatorContextValue]:
    errors = exc.errors(include_url=False)
    first_error = errors[0] if errors else None
    first_error_path = None
    first_error_type = None
    first_error_message = None
    if first_error is not None:
        first_error_path = ".".join(str(part) for part in first_error["loc"])
        first_error_type = str(first_error["type"])
        first_error_message = first_error.get("msg")

    return {
        "validation_error_count": len(errors),
        "first_error_path": first_error_path or None,
        "first_error_type": first_error_type,
        "first_error_message": first_error_message,
    }


def validation_error_lines(exc: ValidationError) -> list[str]:
    """Return every schema error as one compact ``path: message`` line.

    :func:`validation_error_summary` reports only the first error because its
    result has to fit the scalar ``EstimatorContextValue`` union that diagnostic
    contexts accept. A renderer that can afford a list wants all of them: a
    mission carrying four authoring mistakes otherwise costs four
    validate-fix-revalidate rounds, one error revealed per round.
    """
    lines: list[str] = []
    for error in exc.errors(include_url=False):
        path = ".".join(str(part) for part in error["loc"]) or "<root>"
        lines.append(f"{path}: {error.get('msg') or error['type']}")
    return lines


def _yaml_parse_location(
    exc: Exception,
) -> tuple[str, dict[str, EstimatorContextValue]]:
    """Return the message suffix and detail keys for a PyYAML error's position.

    PyYAML already knows the offending text and the line/column it sits on;
    keeping only ``type(exc).__name__`` leaves the operator to find a stray
    indent by eye in a file the tool has already pinpointed. Marks are 0-based,
    and are reported 1-based so they match what an editor shows.

    Returns empty values for a :class:`yaml.YAMLError` that carries no mark at
    all — ``ReaderError`` for undecodable bytes is one — so the caller falls
    back to the plain message rather than inventing a position.
    """
    problem = getattr(exc, "problem", None)
    if not isinstance(exc, yaml.MarkedYAMLError) or not problem:
        return "", {}
    mark = exc.problem_mark
    if mark is None:
        return f" YAML parser reported: {problem}.", {"parse_error_problem": problem}
    line = mark.line + 1
    column = mark.column + 1
    return (
        f" Line {line}, column {column}: {problem}.",
        {
            "parse_error_problem": problem,
            "parse_error_line": line,
            "parse_error_column": column,
        },
    )


# libyaml's parser recurses once per nesting level in C, so a deeply nested
# document overruns the C stack and takes the process down with SIGSEGV before
# any Python handler runs — no envelope, no diagnostic, and an exit status
# outside the documented contract. Assets arrive from third parties (fetched
# GeoJSON, forecast grids, a mission file from another operator), so the depth
# has to be bounded before the parser sees it.
#
# The scanner is the right place to measure: libyaml tokenises iteratively, so
# it survives inputs that crash the parser, and scanning costs less than the
# full load it guards. The deepest asset this repository ships is 7 levels;
# the observed crash threshold is between 20,000 and 50,000.
_MAX_DOCUMENT_NESTING_DEPTH = 64

_NESTING_START_TOKENS = (
    yaml.tokens.BlockSequenceStartToken,
    yaml.tokens.BlockMappingStartToken,
    yaml.tokens.FlowSequenceStartToken,
    yaml.tokens.FlowMappingStartToken,
)
_NESTING_END_TOKENS = (
    yaml.tokens.BlockEndToken,
    yaml.tokens.FlowSequenceEndToken,
    yaml.tokens.FlowMappingEndToken,
)


def _reject_excessive_nesting(
    text: str,
    *,
    input_name: str,
    path: Path,
    document: InputDocument,
) -> None:
    """Raise before a document deep enough to crash the YAML parser is parsed."""
    depth = 0
    for token in yaml.scan(text, Loader=_YAML_LOADER):
        if isinstance(token, _NESTING_START_TOKENS):
            depth += 1
            if depth > _MAX_DOCUMENT_NESTING_DEPTH:
                raise InputLoadError(
                    f"Unable to parse {input_name} file: nesting is deeper than "
                    f"{_MAX_DOCUMENT_NESTING_DEPTH} levels.",
                    input_name=input_name,
                    path=path,
                    stage=InputLoadStage.PARSE,
                    details={
                        "format": document.format,
                        "max_nesting_depth": _MAX_DOCUMENT_NESTING_DEPTH,
                    },
                    document=document,
                )
        elif isinstance(token, _NESTING_END_TOKENS):
            depth -= 1


def _detect_format(path: Path, *, input_name: str) -> str:
    suffix = path.suffix.lower()
    if suffix == ".json":
        return "json"
    if suffix in {".yaml", ".yml"}:
        return "yaml"
    raise InputLoadError(
        "Unsupported input file format. Use .json, .yaml, or .yml.",
        input_name=input_name,
        path=path,
        stage=InputLoadStage.FORMAT_DETECTION,
        details={"suffix": suffix or None},
    )


def read_and_parse_document(
    path: Path, *, input_name: str
) -> tuple[Any, InputDocument]:
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise InputLoadError(
            f"Unable to read {input_name} file.",
            input_name=input_name,
            path=path,
            stage=InputLoadStage.READ,
            details={"read_error_type": type(exc).__name__},
        ) from exc

    format_name = _detect_format(path, input_name=input_name)
    document = InputDocument(
        path=path,
        format=format_name,
        sha256=sha256(raw_bytes).hexdigest(),
    )

    try:
        text = raw_bytes.decode("utf-8")
        if format_name == "json":
            return json.loads(text), document
        _reject_excessive_nesting(
            text, input_name=input_name, path=path, document=document
        )
        return yaml.load(text, Loader=_YAML_LOADER), document
    except RecursionError as exc:
        # json's scanner recurses per nesting level too, but raises rather than
        # crashing. Reported as a parse error so a hostile asset stays a bad
        # input rather than an internal error.
        raise InputLoadError(
            f"Unable to parse {input_name} file: nesting is too deep.",
            input_name=input_name,
            path=path,
            stage=InputLoadStage.PARSE,
            details={"format": format_name, "parse_error_type": type(exc).__name__},
            document=document,
        ) from exc
    except (UnicodeDecodeError, json.JSONDecodeError, yaml.YAMLError) as exc:
        location_suffix, location_details = _yaml_parse_location(exc)
        raise InputLoadError(
            f"Unable to parse {input_name} file.{location_suffix}",
            input_name=input_name,
            path=path,
            stage=InputLoadStage.PARSE,
            details={
                "format": format_name,
                "parse_error_type": type(exc).__name__,
                **location_details,
            },
            document=document,
        ) from exc


def validate_mapping_root(value: Any, *, input_name: str, path: Path) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    raise InputLoadError(
        f"{input_name.capitalize()} file must contain a mapping/object at the root.",
        input_name=input_name,
        path=path,
        stage=InputLoadStage.ROOT_TYPE,
        details={"root_type": type(value).__name__},
    )


def load_mission(path: Path) -> tuple[MissionPlan, InputDocument]:
    parsed, document = read_and_parse_document(path, input_name="mission")
    payload = validate_mapping_root(parsed, input_name="mission", path=path)
    if "schema_version" not in payload:
        raise InputLoadError(
            "Mission file must declare schema_version; run 'bvlos-sim migrate' "
            "for legacy mission inputs.",
            input_name="mission",
            path=path,
            stage=InputLoadStage.SCHEMA_VALIDATION,
            details={
                "expected_schema_version": MISSION_SCHEMA_VERSION,
                "first_error_path": "schema_version",
                "first_error_type": "missing",
            },
            document=document,
        )
    try:
        return MissionPlan.model_validate(payload), document
    except ValidationError as exc:
        raise InputLoadError(
            "Mission file failed schema validation.",
            input_name="mission",
            path=path,
            stage=InputLoadStage.SCHEMA_VALIDATION,
            details=validation_error_summary(exc),
            document=document,
        ) from exc


def load_vehicle(path: Path) -> tuple[VehicleProfile, InputDocument]:
    parsed, document = read_and_parse_document(path, input_name="vehicle")
    payload = validate_mapping_root(parsed, input_name="vehicle", path=path)
    try:
        return VehicleProfile.model_validate(payload), document
    except ValidationError as exc:
        raise InputLoadError(
            "Vehicle file failed schema validation.",
            input_name="vehicle",
            path=path,
            stage=InputLoadStage.SCHEMA_VALIDATION,
            details=validation_error_summary(exc),
            document=document,
        ) from exc
