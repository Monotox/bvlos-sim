# Calibration example

Pairs a base vehicle profile with a calibration artifact fitted from an observed
flight, demonstrating the full ingestion → segmentation → fitting → apply path
with no manual data translation.

| File | Role |
|------|------|
| [`../vehicles/quadplane_v1.yaml`](../vehicles/quadplane_v1.yaml) | Base vehicle profile (placeholder/spec-sheet values) |
| [`../flight_logs/pipeline_demo_001_trace.json`](../flight_logs/pipeline_demo_001_trace.json) | Observed `flight-trace.v1` (from flight-log ingestion) |
| [`quadplane_v1_calibration.json`](quadplane_v1_calibration.json) | Fitted `calibration-profile.v2` artifact |

`calibrate` writes `calibration-profile.v2`. Legacy v1 files still parse for
inspection and candidate validation, but only a profile reproduced from all of
its source traces can be applied to an operational estimate or scenario.

## Reproduce the artifact

The committed artifact is generated deterministically — the same vehicle and
trace always produce byte-identical output (the embedded `tool_version` aside):

```bash
uv run bvlos-sim calibrate \
  examples/vehicles/quadplane_v1.yaml \
  examples/flight_logs/pipeline_demo_001_trace.json \
  --format json -o examples/calibration/quadplane_v1_calibration.json
```

The demo flight climbs, cruises, and holds a loiter dwell, so the fitter
calibrates five parameters: `climb_power_w` and `cruise_power_w` from observed
`battery_current_a` × `battery_voltage_v`, plus `climb_rate_mps`,
`cruise_speed_mps`, and `max_station_keep_wind_mps`. It never descends under
power and its loiter records carry no battery telemetry, so `descent_rate_mps`,
`hover_power_w`, and `descent_power_w` have no supporting samples; each is
reported in the artifact's `notes` rather than fabricated.

The trace fits `cruise_power_w` — the minimum energy coefficient the gate
requires — plus `climb_power_w`, and reproduces their dataset id and exact fitter
output. That clears `ENERGY_MODEL_UNCALIBRATED`; a kinematics-only profile would
not, because the warning is about the power numbers.

## Apply it

The calibration layers on the base vehicle — it overrides only the fitted fields
and is opt-in everywhere:

```bash
# Estimate with calibrated performance
uv run bvlos-sim estimate \
  examples/missions/pipeline_demo_001.yaml \
  examples/vehicles/quadplane_v1.yaml \
  --calibration examples/calibration/quadplane_v1_calibration.json \
  --calibration-traces examples/flight_logs/pipeline_demo_001_trace.json

# Measure the *base* model's error against the observed flight
uv run bvlos-sim validate \
  examples/missions/pipeline_demo_001.yaml \
  examples/vehicles/quadplane_v1.yaml \
  examples/flight_logs/pipeline_demo_001_trace.json
```

Passing `--calibration` to that `validate` call is refused with exit `13`:
this artifact was fitted from `pipeline-demo-001-obs`, and scoring it against
the same trace measures the fit, not the model. Validating a calibrated profile
needs a trace the fitter never saw, and the repository ships only the one — so
this example stops at the base-model error. Held-out validation reports are
[ticket 084](../../docs/tickets/084-holdout-validation-reports.md).

The calibration's `base_vehicle_id` must match the vehicle's `vehicle_id`;
a mismatch is rejected as invalid input.

The verification establishes reproducibility, not authenticity. The trace
document contains a `raw_log_sha256`, but this command does not receive the raw
log bytes and therefore cannot prove that the normalized trace describes a
flight that occurred.
