"""Deterministic estimate command."""

from collections.abc import Callable
from functools import partial
from pathlib import Path

import typer

import bvlos_sim.adapters.cli_contract as cli
from bvlos_sim.adapters.calibration import load_calibration_profile
from bvlos_sim.adapters.calibration.io import load_verify_and_apply_calibration
from bvlos_sim.adapters.flight_log import load_flight_trace
from bvlos_sim.adapters.checklist_markdown import checklist_is_go
from bvlos_sim.adapters.cli_support import (
    GENERATED_AT_OPTION,
    NO_CLOBBER_OPTION,
    OPERATOR_ID_OPTION,
    MissionAssetBundle,
    OutputWriteError,
    _build_estimation_options,
    _empty_failed_result,
    _envelope_inputs_for_static_asset_error,
    _envelope_output_format,
    _parse_wind_layers,
    _populate_mission_assets,
    _provenance_metadata,
    _refuse_output_clobber,
    _render_output,
    _write_output,
)
from bvlos_sim.adapters.envelope import (
    EnvelopeInputs,
    EstimatorResultEnvelope,
    OutputFormat,
    build_estimator_envelope,
    build_internal_error_envelope,
    build_invalid_input_envelope,
)
from bvlos_sim.adapters.assets.geofence_geojson import GeofenceLoadError
from bvlos_sim.adapters.assets.obstacle_geojson import ObstacleLoadError
from bvlos_sim.adapters.geojson_export import build_geojson_export
from bvlos_sim.adapters.io import InputDocument, InputLoadError, load_mission, load_vehicle
from bvlos_sim.adapters.kml_export import build_kml_export
from bvlos_sim.adapters.assets.landing_zone_geojson import LandingZoneLoadError
from bvlos_sim.adapters.operational_readiness import evaluate_operational_readiness
from bvlos_sim.adapters.preflight import (
    check_file,
    emit_preflight,
    format_note_suffix,
    is_json_format,
    mission_asset_checks,
    mission_block_notes,
)
from bvlos_sim.adapters.profile_markdown import render_profile_markdown
from bvlos_sim.adapters.sensitivity import render_sensitivity_markdown, run_sensitivity_sweep
from bvlos_sim.estimator import (
    EstimateStatus,
    EstimationOptions,
    FailureKind,
    FidelityMode,
    LayeredWindProvider,
    MissionEstimate,
    WindProvider,
)
from bvlos_sim.estimator.core.enums import NON_WAIVABLE_WARNING_CODES
from bvlos_sim.schemas.mission import MissionPlan
from bvlos_sim.schemas.vehicle import VehicleProfile

_FAILURE_KIND_EXIT_CODES = {
    FailureKind.INFEASIBLE: cli.CliExitCode.INFEASIBLE,
    FailureKind.UNSUPPORTED: cli.CliExitCode.UNSUPPORTED,
}

# Name evaluate_operational_readiness() gives the roll-up of every warning the
# mission has not accepted. It is the one failed check --engineering-only may
# relax, and only down to the codes that cannot be waived at all.
_WARNINGS_READINESS_CHECK = "warnings"


def _split_sensitivity_steps(raw: str, option_name: str) -> list[str]:
    steps = [part.strip() for part in raw.split(",") if part.strip()]
    if not steps:
        raise ValueError(f"{option_name} must contain at least one numeric step.")
    return steps


def _parse_sensitivity_int_steps(raw: str, option_name: str) -> list[int]:
    values: list[int] = []
    for part in _split_sensitivity_steps(raw, option_name):
        try:
            value = int(part)
        except ValueError as exc:
            raise ValueError(
                f"{option_name} step {part!r} must be an integer."
            ) from exc
        if value < 0:
            raise ValueError(f"{option_name} steps must be non-negative.")
        values.append(value)
    return values


def _parse_sensitivity_float_steps(raw: str, option_name: str) -> list[float]:
    values: list[float] = []
    for part in _split_sensitivity_steps(raw, option_name):
        try:
            value = float(part)
        except ValueError as exc:
            raise ValueError(f"{option_name} step {part!r} must be numeric.") from exc
        if value < 0.0:
            raise ValueError(f"{option_name} steps must be non-negative.")
        values.append(value)
    return values


SensitivitySteps = tuple[list[int], list[float], list[int]]


def _parse_sensitivity_step_options(
    *,
    power_steps_raw: str,
    wind_steps_raw: str,
    battery_steps_raw: str,
) -> SensitivitySteps:
    return (
        _parse_sensitivity_int_steps(
            power_steps_raw,
            "--sensitivity-power-steps",
        ),
        _parse_sensitivity_float_steps(
            wind_steps_raw,
            "--sensitivity-wind-steps",
        ),
        _parse_sensitivity_int_steps(
            battery_steps_raw,
            "--sensitivity-battery-steps",
        ),
    )


def _render_estimate_sensitivity_output(
    *,
    mission_model: MissionPlan,
    vehicle_model: VehicleProfile,
    result: MissionEstimate,
    mission_assets: MissionAssetBundle,
    mission_stem: str,
    wind_provider: WindProvider | None,
    options: EstimationOptions | None,
    power_steps_raw: str,
    wind_steps_raw: str,
    battery_steps_raw: str,
) -> str:
    try:
        power_steps, wind_steps, battery_steps = _parse_sensitivity_step_options(
            power_steps_raw=power_steps_raw,
            wind_steps_raw=wind_steps_raw,
            battery_steps_raw=battery_steps_raw,
        )
    except ValueError as exc:
        cli._exit_with_cli_error(
            str(exc),
            command="estimate",
            code=cli.CliExitCode.INVALID_INPUT,
        )

    levels = run_sensitivity_sweep(
        mission_model,
        vehicle_model,
        power_steps=power_steps,
        wind_steps=wind_steps,
        battery_steps=battery_steps,
        wind_provider=wind_provider,
        terrain_provider=mission_assets.terrain_provider,
        population_provider=mission_assets.population_provider,
        obstacle_provider=mission_assets.obstacle_provider,
        geofences=mission_assets.geofences,
        landing_zones=mission_assets.landing_zones,
        options=options,
    )
    return render_sensitivity_markdown(
        result,
        levels,
        mission_id=mission_assets.mission_id or mission_stem,
    )


EstimateOutputRenderer = Callable[
    [EstimatorResultEnvelope, MissionEstimate, MissionAssetBundle], str
]


def _render_estimate_profile_output(
    envelope: EstimatorResultEnvelope,
    _result: MissionEstimate,
    mission_assets: MissionAssetBundle,
) -> str:
    return render_profile_markdown(
        envelope, terrain_provider=mission_assets.terrain_provider
    )


def _render_estimate_geojson_output(
    _envelope: EstimatorResultEnvelope,
    result: MissionEstimate,
    mission_assets: MissionAssetBundle,
) -> str:
    return build_geojson_export(
        result,
        geofence_zones=mission_assets.geofences,
        landing_zones=mission_assets.landing_zones,
        obstacles=mission_assets.obstacle_provider.obstacles()
        if mission_assets.obstacle_provider is not None
        else None,
    )


def _render_estimate_kml_output(
    _envelope: EstimatorResultEnvelope,
    result: MissionEstimate,
    mission_assets: MissionAssetBundle,
) -> str:
    return build_kml_export(
        result,
        geofence_zones=mission_assets.geofences,
        landing_zones=mission_assets.landing_zones,
    )


_ESTIMATE_OUTPUT_RENDERERS: dict[OutputFormat, EstimateOutputRenderer] = {
    OutputFormat.PROFILE: _render_estimate_profile_output,
    OutputFormat.GEOJSON: _render_estimate_geojson_output,
    OutputFormat.KML: _render_estimate_kml_output,
}


def _render_estimate_command_output(
    output_format: OutputFormat,
    envelope: EstimatorResultEnvelope,
    result: MissionEstimate,
    mission_assets: MissionAssetBundle,
    *,
    engineering_only: bool = False,
) -> str:
    renderer = _ESTIMATE_OUTPUT_RENDERERS.get(output_format)
    if renderer is None:
        return _render_output(
            output_format,
            envelope,
            mission_id=mission_assets.mission_id,
            engineering_only=engineering_only,
        )
    return renderer(envelope, result, mission_assets)


def _render_estimate_error_output(
    output_format: OutputFormat,
    envelope: EstimatorResultEnvelope,
) -> str:
    if output_format == OutputFormat.SENSITIVITY:
        return _render_output(OutputFormat.JSON, envelope)
    return _render_output(_envelope_output_format(output_format), envelope)


def _engineering_only_blockers(result: MissionEstimate) -> list[str]:
    """Return what still blocks success once missing evidence is forgiven.

    ``--engineering-only`` exists to analyse a mission whose operational
    evidence has not been assembled yet, so it forgives missing evidence and
    the warnings it is expected to produce along the way. It cannot forgive a
    check that ran and failed, and it cannot forgive a non-waivable warning
    code: those report the aircraft exceeding a limit its own profile declares,
    or evidence failing its own invariants, which is why the mission schema
    refuses to let an operator accept them either. Bypassing the whole verdict
    made the flag a way to exit ``0`` on a mission the checklist prints as
    NO-GO.
    """
    readiness = evaluate_operational_readiness(result)
    blockers = [
        check
        for check in readiness.failed_checks
        if check != _WARNINGS_READINESS_CHECK
    ]
    blockers.extend(
        code
        for code in readiness.warning_codes
        if code in NON_WAIVABLE_WARNING_CODES
    )
    return blockers


def _exit_code_for_result(
    result: MissionEstimate,
    *,
    engineering_only: bool = False,
) -> cli.CliExitCode:
    if result.status == EstimateStatus.SUCCESS:
        is_acceptable = (
            not _engineering_only_blockers(result)
            if engineering_only
            else checklist_is_go(result)
        )
        if not is_acceptable:
            return cli.CliExitCode.INFEASIBLE
        return cli.CliExitCode.SUCCESS
    failure = result.failure
    if failure is None:
        return cli.CliExitCode.INTERNAL_ERROR
    return _FAILURE_KIND_EXIT_CODES.get(failure.kind, cli.CliExitCode.INVALID_INPUT)


def _build_error_envelope(
    error: Exception,
    inputs: EnvelopeInputs | None,
) -> EstimatorResultEnvelope:
    """Envelope for an exception the estimator run did not model itself.

    ``build_internal_error_envelope`` reports every exception as "Unexpected
    internal error while running estimator CLI" with nothing but the class name
    for context. That is the right message for a bug and the wrong one for a
    mistyped ``--output`` directory, a read-only mount or a full disk, which
    the operator can fix once told which path and what the OS said. The envelope
    module stays the authority on structure; only the diagnostic naming the
    cause is supplied here.
    """
    envelope = build_internal_error_envelope(error=error, inputs=inputs)
    if not isinstance(error, OutputWriteError):
        return envelope
    diagnostic = envelope.diagnostics[0].model_copy(
        update={"message": str(error), "context": error.to_context()}
    )
    return envelope.model_copy(update={"diagnostics": [diagnostic]})


def _exit_code_for_output_write_error(error: OutputWriteError) -> cli.CliExitCode:
    """Exit code for a failed output write.

    A destination the CLI was told to use and could not is the operator's to
    correct, which is what ``INVALID_INPUT`` means everywhere else in this
    command — ``--no-clobber`` already exits it for the neighbouring "this
    ``--output`` path is unusable" case. Reporting it as ``INTERNAL_ERROR``
    told an automated runner the estimator had broken when the disk was full.
    A write that landed but could not be confirmed durable is genuinely an
    adapter runtime failure and stays ``INTERNAL_ERROR``.

    Both are borrowed codes. An output-write failure warrants its own entry in
    ``cli_contract.CliExitCode`` and its own row in the docs/cli.md table, which
    would also let the envelope stop reporting the diagnostic code as
    ``INTERNAL_ERROR``.
    """
    if error.destination_is_unusable:
        return cli.CliExitCode.INVALID_INPUT
    return cli.CliExitCode.INTERNAL_ERROR


def _write_error_envelope(
    *,
    error: Exception,
    output_format: OutputFormat,
    output: Path | None,
    inputs: EnvelopeInputs | None,
    retry_requested_output: bool,
) -> None:
    envelope = _build_error_envelope(error, inputs)
    rendered = _render_estimate_error_output(output_format, envelope)

    if retry_requested_output and output is not None:
        try:
            _write_output(rendered, output)
            return
        except OutputWriteError:
            pass

    if retry_requested_output or output is not None:
        try:
            _write_output(rendered, None)
            return
        except OutputWriteError:
            pass

    typer.echo("Failed to write estimator output.", err=True)


def _require_calibration_for_traces(
    *, calibration: Path | None, calibration_traces: list[Path]
) -> None:
    """Refuse ``--calibration-traces`` with no profile to check them against.

    Silently ignoring them would be the worst outcome: the operator asked for
    the lineage check, got no error, and got an artifact reporting no
    calibration at all.
    """
    if calibration_traces and calibration is None:
        cli._exit_with_cli_error(
            "--calibration-traces needs --calibration: the traces are checked "
            "against a profile's dataset identifier, and no profile was given.",
            command="estimate",
            code=cli.CliExitCode.INVALID_INPUT,
        )


def _run_estimate_preflight(
    *,
    mission: Path,
    vehicle: Path,
    calibration: Path | None,
    calibration_traces: list[Path],
    as_json: bool,
) -> None:
    """Validate inputs and referenced assets without running the estimator."""
    files = []
    text_lines = []

    mission_check, mission_result = check_file(
        role="mission", path_str=mission.name, loader=lambda: load_mission(mission)
    )
    if mission_check.ok and mission_result is not None:
        mission_check = mission_check.model_copy(
            update={"notes": mission_block_notes(mission_result[0])}
        )
    files.append(mission_check)
    if mission_check.ok:
        text_lines.append(
            f"mission: {mission.name}: OK{format_note_suffix(mission_check.notes)}"
        )

    vehicle_check, vehicle_result = check_file(
        role="vehicle", path_str=vehicle.name, loader=lambda: load_vehicle(vehicle)
    )
    files.append(vehicle_check)
    if vehicle_check.ok:
        text_lines.append(f"vehicle: {vehicle.name}: OK")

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

    # Keep one row per trace as well as the cross-file calibration check above,
    # so a malformed trace is named against its own path in the report.
    for trace_path in calibration_traces:
        trace_check, _ = check_file(
            role="calibration-trace",
            path_str=trace_path.name,
            loader=partial(load_flight_trace, trace_path),
        )
        files.append(trace_check)
        if trace_check.ok:
            text_lines.append(f"calibration-trace: {trace_path.name}: OK")

    if mission_result is not None:
        files.extend(mission_asset_checks(mission_result[0], mission_path=mission))

    emit_preflight(
        command="estimate", files=files, as_json=as_json, text_ok_lines=text_lines
    )


def estimate(
    # Deliberately not resolve_path=True: the path reaches the error envelope's
    # diagnostic context, and an absolute one made two CI checkouts of identical
    # inputs produce different canonical-JSON digests. Relative paths still open
    # correctly, and mission assets still resolve against the mission's own
    # directory.
    mission: Path = typer.Argument(
        ...,
        help="Path to mission.v7 YAML file.",
    ),
    vehicle: Path = typer.Argument(
        ...,
        help="Path to vehicle profile YAML file.",
    ),
    format: OutputFormat = typer.Option(
        OutputFormat.JSON,
        "--format",
        help="Output format. Use summary for a one-line result, checklist for pre-flight go/no-go, sensitivity for a reserve sweep, or ground-risk for SORA iGRC.",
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
            "Return success for a computationally feasible estimate even when "
            "operational evidence is missing. A check that ran and failed, and "
            "any non-waivable warning code, still exit INFEASIBLE. Default "
            "behavior is fail-closed GO/NO-GO evaluation for every output format."
        ),
    ),
    calibration: Path | None = typer.Option(
        None,
        "--calibration",
        # Left unresolved for the same reason as the mission and vehicle
        # arguments: a failed load reports this path in the error envelope.
        help=(
            "Optional calibration-profile.v2 JSON to layer on the vehicle. "
            "Overrides matching performance fields; must reference this vehicle_id "
            "and be supplied with every source trace."
        ),
    ),
    calibration_traces: list[Path] | None = typer.Option(
        None,
        "--calibration-traces",
        # Unresolved for the same reason as the other input paths.
        help=(
            "Flight-trace.v1 JSON files the --calibration profile was fitted "
            "from; repeat for each. The run is refused unless the traces "
            "reproduce its dataset id and deterministic fitted parameters."
        ),
    ),
    wind_layer: list[str] | None = typer.Option(
        None,
        "--wind-layer",
        help=(
            "Wind layer as ALT_M:EAST_MPS:NORTH_MPS. "
            "Repeat to specify multiple layers. "
            "Overrides mission estimation wind."
        ),
    ),
    max_segment_length_m: float | None = typer.Option(
        None,
        "--max-segment-length-m",
        help="Sub-segment wind sampling interval in metres (must be > 0).",
    ),
    fidelity: FidelityMode | None = typer.Option(
        None,
        "--fidelity",
        help=(
            "Estimator fidelity mode: v1 or v2. "
            "Overrides mission estimation fidelity when provided."
        ),
    ),
    sensitivity_power_steps: str = typer.Option(
        "10,20,30",
        "--sensitivity-power-steps",
        help="Comma-separated cruise-power percent steps for --format sensitivity.",
    ),
    sensitivity_wind_steps: str = typer.Option(
        "1,2,3",
        "--sensitivity-wind-steps",
        help="Comma-separated headwind m/s steps for --format sensitivity.",
    ),
    sensitivity_battery_steps: str = typer.Option(
        "10,20,30",
        "--sensitivity-battery-steps",
        help="Comma-separated battery-capacity percent steps for --format sensitivity.",
    ),
    validate_only: bool = typer.Option(
        False,
        "--validate-only",
        help=(
            "Validate mission and vehicle files (and referenced assets) against "
            "their schemas and exit without running the estimator. "
            "Exits 0 when all files are valid, INVALID_INPUT otherwise."
        ),
    ),
    validate_format: cli.PreflightFormat = typer.Option(
        cli.PreflightFormat.TEXT,
        "--validate-format",
        help="Validate-only output: text (default) or json for a preflight-validation.v1 envelope.",
    ),
) -> None:
    """Run deterministic mission estimation and static feasibility checks."""

    trace_paths = list(calibration_traces or [])
    _require_calibration_for_traces(
        calibration=calibration, calibration_traces=trace_paths
    )

    if validate_only:
        _run_estimate_preflight(
            mission=mission,
            vehicle=vehicle,
            calibration=calibration,
            calibration_traces=trace_paths,
            as_json=is_json_format(validate_format),
        )

    _refuse_output_clobber(output, no_clobber=no_clobber, command="estimate")

    mission_document: InputDocument | None = None
    vehicle_document: InputDocument | None = None
    mission_assets = MissionAssetBundle()
    envelope_inputs: EnvelopeInputs | None = None
    try:
        provenance_metadata = _provenance_metadata(operator_id, generated_at)
        options = _build_estimation_options(fidelity, max_segment_length_m)
        # Widened to the protocol on purpose: without --wind-layer this falls
        # back to the mission's own SpatiotemporalWindProvider below, which a
        # LayeredWindProvider annotation silently mistyped.
        wind_provider: WindProvider | None = (
            LayeredWindProvider(_parse_wind_layers(wind_layer)) if wind_layer else None
        )
        mission_model, mission_document = load_mission(mission)
        vehicle_model, vehicle_document = load_vehicle(vehicle)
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
        mission_assets.mission_id = mission_model.mission_id
        _populate_mission_assets(
            mission_assets,
            mission_model=mission_model,
            mission_document=mission_document,
        )
        if wind_provider is None:
            wind_provider = mission_assets.wind_provider
        envelope_inputs = mission_assets.envelope_inputs(
            mission_document=mission_document,
            vehicle_document=vehicle_document,
        )
        result = cli.try_estimate_mission_distance_time(
            mission_model,
            vehicle_model,
            options=options,
            wind_provider=wind_provider,
            terrain_provider=mission_assets.terrain_provider,
            population_provider=mission_assets.population_provider,
            obstacle_provider=mission_assets.obstacle_provider,
            geofences=mission_assets.geofences,
            landing_zones=mission_assets.landing_zones,
        )
        if provenance_metadata:
            result = result.model_copy(
                update={"metadata": {**result.metadata, **provenance_metadata}}
            )
        envelope = build_estimator_envelope(
            result=result,
            inputs=envelope_inputs,
        )
        if format == OutputFormat.SENSITIVITY:
            rendered = _render_estimate_sensitivity_output(
                mission_model=mission_model,
                vehicle_model=vehicle_model,
                result=result,
                mission_assets=mission_assets,
                mission_stem=mission.stem,
                wind_provider=wind_provider,
                options=options,
                power_steps_raw=sensitivity_power_steps,
                wind_steps_raw=sensitivity_wind_steps,
                battery_steps_raw=sensitivity_battery_steps,
            )
        else:
            rendered = _render_estimate_command_output(
                format,
                envelope,
                result,
                mission_assets,
                engineering_only=engineering_only,
            )
        _write_output(rendered, output)
        raise typer.Exit(
            code=int(_exit_code_for_result(result, engineering_only=engineering_only))
        )
    except InputLoadError as exc:
        envelope = build_invalid_input_envelope(
            error=exc,
            mission_document=mission_document,
            vehicle_document=vehicle_document,
        )
        try:
            _write_output(_render_estimate_error_output(format, envelope), output)
        except OutputWriteError as write_exc:
            _write_error_envelope(
                error=write_exc,
                output_format=format,
                output=output,
                inputs=envelope_inputs,
                retry_requested_output=False,
            )
            raise typer.Exit(
                code=int(_exit_code_for_output_write_error(write_exc))
            ) from write_exc
        raise typer.Exit(code=int(cli.CliExitCode.INVALID_INPUT)) from exc
    except (GeofenceLoadError, LandingZoneLoadError, ObstacleLoadError) as exc:
        result = _empty_failed_result(exc.failure)
        asset_error_inputs = _envelope_inputs_for_static_asset_error(
            exc,
            mission_document=mission_document,
            vehicle_document=vehicle_document,
            mission_assets=mission_assets,
        )
        if asset_error_inputs is not None:
            envelope_inputs = asset_error_inputs
            envelope = build_estimator_envelope(
                result=result,
                inputs=envelope_inputs,
            )
        else:
            envelope = build_internal_error_envelope(error=exc, inputs=envelope_inputs)
        try:
            _write_output(_render_estimate_error_output(format, envelope), output)
        except OutputWriteError as write_exc:
            _write_error_envelope(
                error=write_exc,
                output_format=format,
                output=output,
                inputs=envelope_inputs,
                retry_requested_output=False,
            )
            raise typer.Exit(
                code=int(_exit_code_for_output_write_error(write_exc))
            ) from write_exc
        raise typer.Exit(code=int(_exit_code_for_result(result))) from exc
    except OutputWriteError as exc:
        _write_error_envelope(
            error=exc,
            output_format=format,
            output=output,
            inputs=envelope_inputs,
            retry_requested_output=False,
        )
        raise typer.Exit(code=int(_exit_code_for_output_write_error(exc))) from exc
    except typer.Exit:
        raise
    except Exception as exc:
        _write_error_envelope(
            error=exc,
            output_format=format,
            output=output,
            inputs=envelope_inputs,
            retry_requested_output=True,
        )
        raise typer.Exit(code=int(cli.CliExitCode.INTERNAL_ERROR)) from exc
