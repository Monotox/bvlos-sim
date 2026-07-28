"""Deterministic scenario command."""

import functools
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import typer

import bvlos_sim.adapters.cli_contract as cli
from bvlos_sim.adapters.calibration import (
    load_calibration_profile,
    load_verify_and_apply_calibration,
)
from bvlos_sim.adapters.cli_support import (
    GENERATED_AT_OPTION,
    NO_CLOBBER_OPTION,
    OPERATOR_ID_OPTION,
    MissionAssetBundle,
    OutputWriteError,
    _build_scenario_result_envelope,
    _envelope_output_format,
    _input_error_for_geojson_asset_error,
    _populate_mission_assets,
    _provenance_metadata,
    _refuse_output_clobber,
    _render_scenario_output,
    _resolve_scenario_input_paths,
    _run_scenario_with_assets,
    _write_output,
)
from bvlos_sim.adapters.envelope import OutputFormat
from bvlos_sim.adapters.assets.geofence_geojson import GeofenceLoadError
from bvlos_sim.adapters.assets.obstacle_geojson import ObstacleLoadError
from bvlos_sim.adapters.geojson_export import build_geojson_export
from bvlos_sim.adapters.flight_log import load_flight_trace
from bvlos_sim.adapters.io import InputDocument, InputLoadError, load_mission, load_vehicle
from bvlos_sim.adapters.kml_export import build_kml_export
from bvlos_sim.adapters.assets.landing_zone_geojson import LandingZoneLoadError
from bvlos_sim.adapters.preflight import (
    check_file,
    emit_preflight,
    format_note_suffix,
    is_json_format,
    mission_asset_checks,
    mission_block_notes,
)
from bvlos_sim.adapters.profile_markdown import render_profile_markdown_from_scenario
from bvlos_sim.adapters.scenario_envelope import (
    ScenarioResultEnvelope,
    build_scenario_internal_error_envelope,
    build_scenario_invalid_input_envelope,
    scenario_readiness,
)
from bvlos_sim.adapters.scenario_io import load_scenario
from bvlos_sim.adapters.summary import readiness_is_acceptable
from bvlos_sim.estimator import (
    GeofenceZone,
    LandingZone,
    MissionEstimate,
    ScenarioResult,
    ScenarioStatus,
)


class RouteExportBuilder(Protocol):
    def __call__(
        self,
        estimate: MissionEstimate,
        *,
        geofence_zones: list[GeofenceZone] | None = None,
        landing_zones: list[LandingZone] | None = None,
    ) -> str: ...


ScenarioOutputRenderer = Callable[
    [ScenarioResultEnvelope, ScenarioResult, MissionAssetBundle], str
]


def _render_scenario_profile_output(
    envelope: ScenarioResultEnvelope,
    _result: ScenarioResult,
    mission_assets: MissionAssetBundle,
) -> str:
    return render_profile_markdown_from_scenario(
        envelope, terrain_provider=mission_assets.terrain_provider
    )


def _render_scenario_route_export(
    envelope: ScenarioResultEnvelope,
    result: ScenarioResult,
    mission_assets: MissionAssetBundle,
    builder: RouteExportBuilder,
) -> str:
    if result.estimate is None:
        return _render_scenario_output(OutputFormat.JSON, envelope)
    return builder(
        result.estimate,
        geofence_zones=mission_assets.geofences,
        landing_zones=mission_assets.landing_zones,
    )


def _render_scenario_geojson_output(
    envelope: ScenarioResultEnvelope,
    result: ScenarioResult,
    mission_assets: MissionAssetBundle,
) -> str:
    if result.estimate is None:
        return _render_scenario_output(OutputFormat.JSON, envelope)
    return build_geojson_export(
        result.estimate,
        geofence_zones=mission_assets.geofences,
        landing_zones=mission_assets.landing_zones,
        obstacles=mission_assets.obstacle_provider.obstacles()
        if mission_assets.obstacle_provider is not None
        else None,
    )


def _render_scenario_kml_output(
    envelope: ScenarioResultEnvelope,
    result: ScenarioResult,
    mission_assets: MissionAssetBundle,
) -> str:
    return _render_scenario_route_export(
        envelope, result, mission_assets, build_kml_export
    )


_SCENARIO_OUTPUT_RENDERERS: dict[OutputFormat, ScenarioOutputRenderer] = {
    OutputFormat.PROFILE: _render_scenario_profile_output,
    OutputFormat.GEOJSON: _render_scenario_geojson_output,
    OutputFormat.KML: _render_scenario_kml_output,
}


def _render_scenario_command_output(
    output_format: OutputFormat,
    envelope: ScenarioResultEnvelope,
    result: ScenarioResult,
    mission_assets: MissionAssetBundle,
) -> str:
    renderer = _SCENARIO_OUTPUT_RENDERERS.get(output_format)
    if renderer is None:
        return _render_scenario_output(output_format, envelope)
    return renderer(envelope, result, mission_assets)


def _render_scenario_error_output(
    output_format: OutputFormat,
    envelope: ScenarioResultEnvelope,
) -> str:
    return _render_scenario_output(_envelope_output_format(output_format), envelope)


def _emit_scenario_internal_error(
    *,
    output_format: OutputFormat,
    scenario_id: str,
    scenario_document: InputDocument | None,
    mission_document: InputDocument | None,
    vehicle_document: InputDocument | None,
) -> None:
    internal_envelope = build_scenario_internal_error_envelope(
        scenario_id=scenario_id,
        known_documents={
            "scenario": scenario_document,
            "mission": mission_document,
            "vehicle": vehicle_document,
        },
    )
    _write_output(_render_scenario_error_output(output_format, internal_envelope), None)


def _scenario_exit_code_for_result(
    result: ScenarioResult,
    *,
    engineering_only: bool = False,
) -> cli.ScenarioExitCode:
    if result.status == ScenarioStatus.PASSED:
        # Grade on the same readiness the envelope publishes: the estimate alone
        # does not know whether the scenario's own assertions were evaluated.
        #
        # --engineering-only relaxes that readiness to the floor estimate
        # applies (see summary.engineering_only_blockers), not past it.
        # Bypassing it entirely exited 0 both on a mission carrying a
        # non-waivable warning code and on one whose energy and RTH checks had
        # already failed — the same inputs estimate --engineering-only exits 10
        # for, which made the flag a way to launder a NO-GO through a scenario.
        if not readiness_is_acceptable(
            scenario_readiness(result), engineering_only=engineering_only
        ):
            return cli.ScenarioExitCode.FAILED
        return cli.ScenarioExitCode.PASSED
    return cli.ScenarioExitCode.FAILED


def _run_scenario_preflight(
    *,
    scenario_file: Path,
    calibration: Path | None,
    calibration_traces: list[Path],
    as_json: bool,
) -> None:
    """Validate scenario, mission, vehicle, calibration, and assets, no run."""
    files = []
    text_lines = []

    scenario_check, scenario_loaded = check_file(
        role="scenario",
        path_str=scenario_file.name,
        loader=lambda: load_scenario(scenario_file),
    )
    files.append(scenario_check)
    if scenario_check.ok and scenario_loaded is not None:
        text_lines.append(f"scenario: {scenario_file.name}: OK")
        scenario_plan = scenario_loaded[0]
        mission_path, vehicle_path = _resolve_scenario_input_paths(
            scenario_plan, scenario_file=scenario_file
        )
        mission_check, mission_result = check_file(
            role="mission",
            path_str=mission_path.name,
            loader=lambda: load_mission(mission_path),
        )
        if mission_check.ok and mission_result is not None:
            mission_check = mission_check.model_copy(
                update={"notes": mission_block_notes(mission_result[0])}
            )
        files.append(mission_check)
        if mission_check.ok:
            text_lines.append(
                f"mission: {mission_path.name}: OK"
                f"{format_note_suffix(mission_check.notes)}"
            )
        vehicle_check, vehicle_result = check_file(
            role="vehicle",
            path_str=vehicle_path.name,
            loader=lambda: load_vehicle(vehicle_path),
        )
        files.append(vehicle_check)
        if vehicle_check.ok:
            text_lines.append(f"vehicle: {vehicle_path.name}: OK")
        if calibration is not None:
            calibration_loader = (
                (lambda: load_calibration_profile(calibration))
                if vehicle_result is None
                else (
                    lambda: load_verify_and_apply_calibration(
                        vehicle_result[0],
                        calibration,
                        trace_paths=calibration_traces,
                    )
                )
            )
            calibration_check, _ = check_file(
                role="calibration",
                path_str=calibration.name,
                loader=calibration_loader,
            )
            files.append(calibration_check)
            if calibration_check.ok:
                text_lines.append(f"calibration: {calibration.name}: OK")
        for trace_path in calibration_traces:
            trace_check, _ = check_file(
                role="calibration-trace",
                path_str=trace_path.name,
                loader=functools.partial(load_flight_trace, trace_path),
            )
            files.append(trace_check)
            if trace_check.ok:
                text_lines.append(f"calibration-trace: {trace_path.name}: OK")
        if mission_result is not None:
            files.extend(
                mission_asset_checks(mission_result[0], mission_path=mission_path)
            )

    emit_preflight(
        command="scenario", files=files, as_json=as_json, text_ok_lines=text_lines
    )


def scenario(
    scenario_file: Path = typer.Argument(
        ...,
        resolve_path=True,
        help="Path to scenario.v1 YAML file.",
    ),
    format: OutputFormat = typer.Option(
        OutputFormat.JSON,
        "--format",
        help="Output format. Use summary for a one-line result, checklist for pre-flight go/no-go.",
    ),
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Write output to file instead of stdout."
    ),
    no_clobber: bool = NO_CLOBBER_OPTION,
    operator_id: str | None = OPERATOR_ID_OPTION,
    generated_at: str | None = GENERATED_AT_OPTION,
    engineering_only: bool = typer.Option(
        False,
        "--engineering-only",
        help=(
            "Return success for a computationally passing scenario even when "
            "operational evidence is missing. A check that ran and failed, and "
            "any non-waivable warning code, still exit FAILED. Default behavior "
            "is fail-closed GO/NO-GO evaluation for every output format."
        ),
    ),
    calibration: Path | None = typer.Option(
        None,
        "--calibration",
        resolve_path=True,
        help=(
            "Optional calibration-profile.v2 JSON to layer on the vehicle. "
            "Overrides matching performance fields; must reference this vehicle_id "
            "and be supplied with every source trace."
        ),
    ),
    calibration_traces: list[Path] | None = typer.Option(
        None,
        "--calibration-traces",
        resolve_path=True,
        help=(
            "Flight-trace.v1 JSON files the --calibration profile was fitted "
            "from; repeat for each. The scenario is refused unless the traces "
            "reproduce both its dataset id and fitted parameters."
        ),
    ),
    validate_only: bool = typer.Option(
        False,
        "--validate-only",
        help=(
            "Validate scenario, mission, and vehicle files (and referenced assets) "
            "against their schemas and exit without running the scenario. "
            "Exits 0 when all files are valid, INVALID_INPUT otherwise."
        ),
    ),
    validate_format: cli.PreflightFormat = typer.Option(
        cli.PreflightFormat.TEXT,
        "--validate-format",
        help="Validate-only output: text (default) or json for a preflight-validation.v1 envelope.",
    ),
) -> None:
    """Run the deterministic scenario runner and emit a scenario result envelope."""

    trace_paths = list(calibration_traces or [])
    if calibration is None and trace_paths:
        cli._exit_with_cli_error(
            "--calibration-traces needs --calibration: there is no profile to verify.",
            command="scenario",
            code=cli.CliExitCode.INVALID_INPUT,
        )

    if validate_only:
        _run_scenario_preflight(
            scenario_file=scenario_file,
            calibration=calibration,
            calibration_traces=trace_paths,
            as_json=is_json_format(validate_format),
        )

    if format == OutputFormat.SENSITIVITY:
        cli._exit_with_cli_error(
            "--format sensitivity is only supported by estimate.",
            command="scenario",
            code=cli.CliExitCode.INVALID_INPUT,
        )

    _refuse_output_clobber(output, no_clobber=no_clobber, command="scenario")

    scenario_document: InputDocument | None = None
    mission_document: InputDocument | None = None
    vehicle_document: InputDocument | None = None
    mission_assets = MissionAssetBundle()
    scenario_id = "<unknown>"

    try:
        provenance_metadata = _provenance_metadata(operator_id, generated_at)
        scenario_plan, scenario_document = load_scenario(scenario_file)
        scenario_id = scenario_plan.scenario_id

        mission_path, vehicle_path = _resolve_scenario_input_paths(
            scenario_plan,
            scenario_file=scenario_file,
        )
        mission_model, mission_document = load_mission(mission_path)
        vehicle_model, vehicle_document = load_vehicle(vehicle_path)
        if calibration is not None:
            (
                vehicle_model,
                calibration_document,
                calibration_lineage,
            ) = load_verify_and_apply_calibration(
                vehicle_model, calibration, trace_paths=trace_paths
            )
            mission_assets.calibration_document = calibration_document
            mission_assets.calibration_lineage = calibration_lineage

        _populate_mission_assets(
            mission_assets,
            mission_model=mission_model,
            mission_document=mission_document,
        )

        result = _run_scenario_with_assets(
            scenario_plan=scenario_plan,
            mission_model=mission_model,
            vehicle_model=vehicle_model,
            mission_assets=mission_assets,
        )
        if provenance_metadata and result.estimate is not None:
            result = result.model_copy(
                update={
                    "estimate": result.estimate.model_copy(
                        update={
                            "metadata": {
                                **result.estimate.metadata,
                                **provenance_metadata,
                            }
                        }
                    )
                }
            )
        envelope = _build_scenario_result_envelope(
            result=result,
            scenario_document=scenario_document,
            mission_document=mission_document,
            vehicle_document=vehicle_document,
            mission_assets=mission_assets,
        )
        _write_output(
            _render_scenario_command_output(format, envelope, result, mission_assets),
            output,
        )
        raise typer.Exit(
            code=int(
                _scenario_exit_code_for_result(
                    result,
                    engineering_only=engineering_only,
                )
            )
        )
    except InputLoadError as exc:
        envelope = build_scenario_invalid_input_envelope(
            scenario_id=scenario_id,
            error=exc,
            scenario_document=scenario_document,
            mission_document=mission_document,
            vehicle_document=vehicle_document,
            known_documents=mission_assets.known_documents(),
        )
        try:
            _write_output(_render_scenario_error_output(format, envelope), output)
        except OutputWriteError as write_exc:
            _emit_scenario_internal_error(
                output_format=format,
                scenario_id=scenario_id,
                scenario_document=scenario_document,
                mission_document=mission_document,
                vehicle_document=vehicle_document,
            )
            raise typer.Exit(
                code=int(cli.ScenarioExitCode.INTERNAL_ERROR)
            ) from write_exc
        raise typer.Exit(code=int(cli.ScenarioExitCode.INVALID_INPUT)) from exc
    except (GeofenceLoadError, LandingZoneLoadError, ObstacleLoadError) as exc:
        envelope = build_scenario_invalid_input_envelope(
            scenario_id=scenario_id,
            error=_input_error_for_geojson_asset_error(exc),
            scenario_document=scenario_document,
            mission_document=mission_document,
            vehicle_document=vehicle_document,
            known_documents=mission_assets.known_documents(),
        )
        try:
            _write_output(_render_scenario_error_output(format, envelope), output)
        except OutputWriteError as write_exc:
            _emit_scenario_internal_error(
                output_format=format,
                scenario_id=scenario_id,
                scenario_document=scenario_document,
                mission_document=mission_document,
                vehicle_document=vehicle_document,
            )
            raise typer.Exit(
                code=int(cli.ScenarioExitCode.INTERNAL_ERROR)
            ) from write_exc
        raise typer.Exit(code=int(cli.ScenarioExitCode.INVALID_INPUT)) from exc
    except typer.Exit:
        raise
    except Exception as exc:
        _emit_scenario_internal_error(
            output_format=format,
            scenario_id=scenario_id,
            scenario_document=scenario_document,
            mission_document=mission_document,
            vehicle_document=vehicle_document,
        )
        raise typer.Exit(code=int(cli.ScenarioExitCode.INTERNAL_ERROR)) from exc
