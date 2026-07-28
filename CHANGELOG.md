# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to semantic versioning once public releases begin.

## [Unreleased]

### Added

- A complete-evidence reference mission that actually reaches `GO`:
  `examples/missions/pipeline_demo_001_go.yaml` with
  `examples/vehicles/quadplane_v1_complete.yaml` and the bundled calibration
  profile plus its normalized source trace. The project previously contained no
  `GO` verdict anywhere — not in a golden fixture, an example, or a doc — so the
  passing branch of the readiness gate was never exercised end to end and teams
  had no reference for what complete evidence looks like.
  `tests/test_go_reference_mission.py` pins it, including that dropping any
  single asset, the calibration, or its source trace returns it to `NO-GO`.
- `data/obstacles/demo.geojson`, the first obstacle asset outside
  `tests/fixtures/`. Obstacle clearance is a gated evidence category and had no
  worked example.
- `NOTICE.md` recording the ODbL 1.0 (OpenStreetMap), CC BY-NC 4.0 (openAIP),
  and CC BY 4.0 plus API-tier terms (Open-Meteo) that apply to bundled example
  assets and fetched data. Each fetch script now prints the applicable
  attribution to stderr. MIT never covered this data.
- `.github/workflows/release.yml` publishing to PyPI from a version tag via
  Trusted Publishing, plus `.github/dependabot.yml`. CI built and smoke-tested a
  wheel but nothing ever published it, so the only way to install was a git
  clone.
- macOS to the CI test matrix, so the `OS Independent` classifier has a
  non-Linux runner behind it.
- A `mypy` gate, wired into CI and shipped as `bvlos_sim/py.typed` so downstream
  importers get the annotations the code already carried. The gate is a
  ratchet: every module is checked by default and the 46 still carrying
  findings are listed as exclusions, so a new module is covered the moment it
  exists. Run it with
  `uv run --with mypy --with types-PyYAML mypy bvlos_sim`.
- Provenance metadata on every fetched asset — `fetched_at`, source, licence,
  and per-asset detail (bbox, void counts, wind validity window, obstacle base
  altitude sources). Nothing had a fetch timestamp before, so a geofence
  fetched before an AIRAC cycle read exactly like one fetched an hour ago, and
  the flagship demo runs a 13-month-stale forecast without a murmur. The
  estimator does not enforce these yet; the fields are the precondition.
- `--api-key` / `$OPENAIP_API_KEY` and `$OPEN_METEO_API_KEY`, `--overpass-url`
  / `$BVLOS_SIM_OVERPASS_URL`, and `--terrain-file` on `fetch_obstacles.py`.

### Changed

- **Output contract versions bumped: `estimator-envelope.v10` → `v11`,
  `scenario-report.v3` → `v4`, `sora-envelope.v3` → `v4`,
  `sora-assessment.v3` → `v4`.** These envelopes gained
  `provenance.calibration_lineage`, new `WarningCode`/`FailureCode` members and
  a changed `vehicle_schema_version` Literal while their version strings stood
  still. The models are `extra="forbid"` with strict enums, so a consumer
  pinned on the old version could not parse an envelope after the upgrade —
  including an uncalibrated run, where the new field is simply `null`.

- **`vehicle.v5` is now `vehicle.v6`.** `energy.usable_capacity_curve` is
  replaced by `energy.usable_capacity_fraction`, a single float in `(0, 1]`
  defaulting to `1.0`. The curve looked like a state-of-charge model but the
  estimator only ever evaluated it at `soc = 1.0`, which the ordering validator
  made its maximum, so every physically natural sag curve was an exact no-op:
  declaring `0.0 -> 0.50, 1.0 -> 1.00` produced the same `usable_energy_wh` as
  declaring nothing. The scalar applies to the mission budget, the reserve
  threshold, and the RTH and divert budgets alike; declaring `0.7` moves
  `usable_energy_wh` from 675.0 Wh to 405.0 Wh on the reference pack. A file
  still carrying the old key is rejected with a message naming the replacement.
  Vehicle files carry no `schema_version`, so no migration is needed. Resolves
  ticket 110 as Option B.

  The same version also carries the calibration invariant below: a vehicle
  declaring `calibration_status: log_calibrated` without an `energy_calibration`
  block no longer loads. That is a second document-rejecting change, which
  would ordinarily earn its own bump — but `vehicle.v6` has not been released,
  so folding both into it keeps the published version history honest rather
  than minting a `v7` nobody could ever have depended on.
- `SECURITY.md` now names GitHub private vulnerability reporting as an
  unconditional channel — it is enabled on the repository — and puts
  malformed-input crashes explicitly in scope, since the tool parses
  third-party GeoJSON and forecast grids.
- **`vehicle.v4` is now `vehicle.v5`.** `calibration_status`
  (`manufacturer_derived` | `placeholder_values` | `log_calibrated`) is a typed
  top-level field instead of a free-form `metadata` convention the estimator
  ignored. A profile that is `placeholder_values` or declares nothing raises the
  new `ENERGY_MODEL_UNCALIBRATED` warning, which blocks `GO`. `--calibration`
  plus every normalized source trace stamps `log_calibrated` only after the
  runtime verifier reproduces the dataset digest and fitted parameters.
  Previously a `GO` computed from invented power coefficients was
  indistinguishable from one backed by flight data.
- **`constraints.accepted_warning_codes` now rejects nine codes**, up from
  four: `MAX_WIND_EXCEEDED`, `RESERVE_BELOW_FAILSAFE_ABORT_THRESHOLD`,
  `GROUND_RISK_FOOTPRINT_INVALID`, `VEHICLE_WIND_ENVELOPE_UNDECLARED`,
  `GEOFENCE_ZERO_ZONES`, `GEOFENCE_COVERAGE_MISSING`, `OBSTACLE_ZERO_FEATURES`,
  `OBSTACLE_COVERAGE_MISSING` and `OBSTACLE_KEEP_OUT_NOT_CONFIGURED`. Each
  reports an exceedance of a limit the vehicle profile declares, a mission
  declaration that fails its own invariants, or a gated evidence category that
  was configured and consulted nothing — so a mission file could previously
  waive the aircraft's own envelope, or the check on evidence it supplied
  itself, and still print `GO`. **This is a breaking change for mission files**:
  a `mission.v7` file listing any of the five new entries no longer loads, and
  `migrate` refuses a `mission.v6` file that lists one rather than silently
  deleting the operator's record of that judgement. The checklist row is now
  `Warnings`, not `Advisory warnings`, because not all of them are advisory.

### Fixed

- **The document nesting guard reached the estimator's loaders and nothing
  else.** A QGroundControl `.plan` arrives from a third party and a legacy
  mission comes from wherever the operator kept it, but both parsed raw, so a
  deeply nested file surfaced as an internal error (exit 13) instead of the bad
  input it is (exit 11).
- **A legacy waiver of a now non-waivable code had no upgrade path and the
  wrong explanation.** A `mission.v6` file accepting `GEOFENCE_ZERO_ZONES` was
  valid against the released tool; `migrate` failed it through `mission.v7`
  validation, whose message says the entry "reports an exceedance of a declared
  vehicle limit" — untrue of five of the nine codes, and it sends the operator
  to the wrong fix. The migration refuses it directly now, naming the codes and
  the remedy, and each non-waivable code carries its own reason rather than one
  borrowed sentence.

- **The SORA footprint terrain check never reconstructed a fixed-wing loiter
  orbit.** It measured the orbit centre, so terrain under the flown ring was
  never queried and the 1:1 ground-risk buffer filed to an authority could be
  hundreds of metres too small. A gorge under the ring moved the reported
  maximum AGL from 132 m to 432 m.
- **Return-to-home and divert paths flew Dubins arcs at the vehicle's turn
  radius but were billed flat cruise power**, while the mission's own turn arcs
  paid the bank load factor — so the contingency budget was the optimistic one.
  On a route whose worst return path is 86 % arc, charging the arcs flipped the
  reserve margin negative. Only arc time is scaled; the straight run is
  unchanged.
- **ICAO Class A and B never became keep-out geofences.** An uncoordinated
  route through Class B got no forbidden zone at all and the file looked
  complete. Both fetch paths now write them, on the same reasoning the comment
  already gave for C and D — 14 CFR 91.131, 91.135 and 107.41 all require a
  clearance the flight has not obtained.
- **Fetched geofences no longer carry a binding activation window.** openAIP's
  `activeFrom`/`activeUntil` were written into the fields that remove a zone
  from conflict checks while the same record declared its time scope
  unresolved, so a lapsed window silently stopped a restricted area blocking
  the route. The window is kept for audit and never disarms a keep-out.
- Landing-zone states printed a divert reserve against the deliverable capacity
  beside a threshold against nameplate; on a derated pack 156 of 601 states
  read above a bar they had just failed.
- The descent fallback now takes the greater of hover and cruise power, so the
  claim that hover bounds powered descent from above is true rather than
  assumed; the bank load factor is capped at a 60° sustained bank instead of
  running to ×1092 on a 1 m declared turn radius; GeoJSON assets get the same
  nesting guard as every other input instead of crashing to an internal error;
  and a tile-download failure inside `fetch_all` is summarised rather than
  aborting the run before wind and landing zones are attempted.

- **A calibration profile fitting `cruise_power_w` alone vouched for the
  coefficients it never fitted.** Clearing `ENERGY_MODEL_UNCALIBRATED` said the
  vehicle's energy model came from observed flight; it was read as saying every
  phase did. With the reference mission, real traces, and
  `hover_power_w`/`descent_power_w` edited down to 1 W, the run printed
  `Status: GO` with no warnings at all and 9.93 Wh against an honest 24.92 Wh.
  The estimator now derives the coefficients each mission actually bills
  against and raises the waivable `ENERGY_MODEL_PARTIALLY_CALIBRATED`, naming
  each one and the value the vehicle file declares for it. The bundled profile
  cannot fit `descent_power_w` from the example trace, so the reference mission
  acknowledges the code rather than the threshold being kept wide enough to
  keep the example green.
- **`batch` and `scenario` dropped the non-waivable floor under
  `--engineering-only`.** `estimate` exited 10 on a mission carrying
  `GEOFENCE_ZERO_ZONES`; `batch` exited 0 and called it feasible, against a
  contract `docs/cli.md` states twice. The floor now lives in one place all
  three commands share.
- **The wind grid's below-floor altitude clamp was unbounded.** A forecast
  covering 3000-5000 m AMSL answered every query for a route at 12-132 m and
  reported a clean GO. The clamp survives for 180 m below the lowest band —
  derived from the fetcher's own contract, a 10 m axis floor above the highest
  ground plus its 170 m relief limit — and fails closed beyond it.
- `OBSTACLE_KEEP_OUT_NOT_CONFIGURED` joins the non-waivable set, which now
  holds nine. Every loaded obstacle having zero width with no clearance
  configured is the same "configured but consulted nothing" state as the four
  zero/coverage codes, and the file declaring the clearance is the file that
  would waive it.
- Geofence altitude bounds must lie between -500 m and 18 300 m AMSL. Rejecting
  `NaN` left the finite sentinels — `999999`, `FL999`, a ft/m mix-up — which
  disarm a zone at every altitude exactly as `NaN` did.
- `batch --engineering-only --format summary --output-dir` printed opposite
  verdicts on stdout and in the per-run file, and `--engineering-only` printed
  `FEASIBLE` beside exit 10.
- Refusing a `BVLOS_SIM_TOOL_VERSION` override no longer raises under
  `-W error`, which crashed the CLI with an exit code outside the documented
  set purely because of a stale environment variable.

- **Calibration provenance was self-asserted, and either path cleared the
  warning that blocks a `GO`.** Adding one line — `calibration_status:
  log_calibrated` — to a vehicle YAML whose `cruise_power_w` was the
  placeholder 450 produced `Warnings NONE`, `Status: GO`, with no flight log
  and no `--calibration`; the shipped example even carried the line
  pre-written as a comment. Separately, a hand-typed profile with 1 W
  coefficients, dataset string `"i-made-this-up"` and no trace ids flipped a
  NO-GO into a GO. Operational `log_calibrated` credit now requires every
  normalized source trace alongside the profile. The verifier recomputes the
  content-addressed dataset and trace ids, reruns the deterministic fitter, and
  compares the canonical digest of every fitted parameter before minting a
  runtime-only proof. That proof is never serialized into a vehicle file, so a
  copied `log_calibrated` plus `energy_calibration` block remains uncalibrated;
  copying a genuine dataset digest while substituting 1 W is rejected too.
  `manufacturer_derived` remains a legitimate operator attestation but raises
  the separate waivable `ENERGY_MODEL_CALIBRATION_SELF_DECLARED`. The remaining
  boundary is trace authenticity: hashes prove reproducibility and integrity,
  not that a normalized trace describes a flight that actually occurred or that
  its asserted `raw_log_sha256` was checked against raw log bytes.
- **A fixed-wing orbit was sampled for population at a single point — its
  centre.** An 80 m-radius loiter contributed one sample while the report
  claimed a 160 m corridor, so up to 80 m of the footprint SORA 2.5 §4.2.4
  requires was never assessed. On a worked case the filed iGRC was 3 where
  sampling the orbit gives 6 — three bands. The orbit's ground track is now
  walked, and a missing turn radius fails closed rather than silently
  collapsing to the centre.
- **`effective_resolution_m` was inert metadata.** The shipped example filed
  "100 m" for cells that are 1113 m × 685 m at latitude 52 — an 11x
  misstatement to the authority. The loader now checks the declaration against
  the grid's own step, and the example states its real cell size.
- **`build_population_grid.py` wrote bin edges under a node-grid header**, so a
  grid built for a requested span covered only half of it once loaded. Builder
  and loader now share one convention and one derivation.
- The 1:1 ground-risk buffer now takes the lowest terrain anywhere inside the
  full operational/contingency-volume plus Ground Risk Buffer corridor; a grid
  that covers the centreline but not that width fails closed. The
  `over_urban_area` air-volume descriptor remains operator evidence because
  ground-population density does not establish aircraft encounter probability;
  the containment column is the leftmost that achieves the required robustness,
  matching the spec's worked example. An ICAO label with explicit altitude/time
  scope refutes the declared worst case only when it implies a higher initial
  ARC. Equal/lower-risk, unbounded, matching or absent labels do not verify it:
  SORA permits multiple classifications across the operational volume, the
  geofence asset contains keep-outs only, and NOTAM/TFR/UAS geo-zone currency
  remains unassessed. The filed artifact states each of those boundaries.
- **`--source openaip` never worked for anyone.** `api.openaip.net` does not
  resolve; the live host is `api.core.openaip.net`. Fixing the host alone was
  not enough — the Core API returns an `items` envelope, not `features`, its
  records are flat rather than GeoJSON, and `icaoClass`/`type` are integer
  enums that the string comparison could never match, so a corrected host would
  still have written zero keep-out zones. Pagination was also unhandled. Stable
  source record IDs and raw datum-aware vertical-limit objects are now retained;
  unsupported AGL/flight-level conversion remains explicitly unresolved rather
  than being mislabeled as AMSL.
  openAIP supplies broader structured CTR/TMA coverage than the only working
  alternative, which skips relation-based zones, but remains a
  community-contributed static source rather than a complete/current briefing.
- **openAIP airspace was attributed to OpenStreetMap under ODbL.** It is CC
  BY-NC 4.0, and the attribution call sat outside both source branches. The
  notice now matches openAIP's published allowance for bundling its free data
  with a paid application that does not exclusively sell the data, rather than
  inventing a share-alike term or a blanket commercial-use ban. Open-Meteo's
  free API tier remains non-commercial and is stated separately.
- **Obstacle clearance was quadratic and rebuilt pyproj transformers per
  (obstacle, segment) pair** although the projection depends only on the
  segment. 92% of runtime was transformer construction. A 100-obstacle mission
  went from 94.0 s to 1.9 s (50x); 500 waypoints with 10 obstacles from 65 s to
  7.6 s. Results are unchanged — verified by comparing full `MissionEstimate`
  trees at full float precision, including a 29-violation conflict mission.
- **One mission printed `FEASIBLE` through `--format summary` and `INFEASIBLE`
  through `batch`**, against `docs/design.md`'s "no renderer-dependent
  verdicts". Both now derive the label from one implementation, and
  `--engineering-only` renders the verdict its own exit code reports rather
  than contradicting it. The status token is the first whitespace-delimited
  field: compare it for equality, never with `grep`, because `FEASIBLE` is a
  substring of `INFEASIBLE`.
- **`BVLOS_SIM_TOOL_VERSION` silently rewrote `tool_version`** in every
  envelope, so the one field identifying which code produced a regulatory
  artifact was forgeable by an environment variable. It is honoured only under
  pytest now, where golden fixtures need it, and refused loudly elsewhere.
- **`fetch_all.py` advertised assets it never wrote**, keying the pasteable
  `assets:` block on whether the SRTM library was importable rather than on
  whether the fetch succeeded — so a failed terrain fetch silently adopted
  whatever file was already at that path.
- **The reserve percentage and the reserve threshold were computed against
  different capacity bases**, so a report could print a landing reserve above
  its threshold on the line above `Feasible: false`. The printed percentages
  now share the deliverable-capacity denominator; every Wh gate keeps the basis
  it had, so no verdict moves.
- **Sustained turns and fixed-wing orbits were billed at level-cruise power.**
  A coordinated turn needs load factor `n = sec(atan(V²/gR))` and induced power
  grows with lift squared, so such legs are now billed at `n²` times cruise —
  an upper bound, because one calibrated cruise number cannot separate parasite
  from induced power.
- **GPS measurement noise was driving dead-reckoning drift.** `propagator_ekf`
  used a deg² quantity as deg²/s, taking process noise from the measurement
  parameter: a receiver with `availability: 0` and a 50 m accuracy figure
  produced 1453 m of unaided drift where a 2.5 m figure produced 73 m. Affects
  the stochastic diagnostic only, never the deterministic verdict, and no
  shipped profile changes.
- Output-write failures name the path and the OS reason instead of reporting
  "Unexpected internal error"; `--format summary` no longer drops the
  diagnostic message on an asset-load failure, so the one line an operator
  reads at the flight line says which file was missing.
- `ListObstacleProvider.provider_id` was never set — `slots=True` plus a custom
  `__init__` left the declared default off the instance — so provenance
  recorded the class name instead of `static_list`.
- Non-retryable Overpass HTTP errors escaped as an uncaught `HTTPError`
  traceback rather than the clean message every other failure produced.
- All six runtime dependencies were unbounded `>=`; a future pydantic 3 or
  shapely 3 would install cleanly into a fresh `pip install` and break at
  runtime. Now capped at the next major, matching the reasoning already applied
  to the pinned ruff rule set.
- **Four more paths reached `GO` without the evidence the `GO` claimed**, all
  reproduced end to end through the shipped CLI before being closed:
  - `constraints.accepted_warning_codes` could waive `GEOFENCE_ZERO_ZONES`,
    `OBSTACLE_ZERO_FEATURES` and both `*_COVERAGE_MISSING` codes, so the file
    supplying an asset was the file waiving the check on it. Two empty
    `FeatureCollection`s plus two acknowledged codes reproduced the reference
    `GO` exactly, printing `0 conflicts across 0 zone(s)`. All four join
    `NON_WAIVABLE_WARNING_CODES`, which now holds eight. `docs/missions.md`
    already said these codes "block `GO`" and that the mechanism waives
    "never missing evidence"; the code now agrees with the page.
  - A `NaN` in a geofence `floor_m`/`ceiling_m` disarmed the zone instead of
    failing. Every comparison against `NaN` is false, so the ordering validator
    passed it and the activity test read the zone as inactive at every
    altitude: one edited property turned `INFEASIBLE
    [ROUTE_ENTERS_FORBIDDEN_ZONE]` into `FEASIBLE`. Rejected now at both the
    GeoJSON loader and the domain model.
  - The evidence-relevance envelope was
    `battery_capacity_wh / cruise_power_w * cruise_speed_mps`, so the operator
    whose evidence was being audited set the auditor's threshold. Declaring 3 W
    of cruise power stretched it to 19 440 km and Antarctic assets certified a
    Netherlands route with no warnings; a 40 Wh pack shrank it to 5.76 km and
    rejected a real mast 6.45 km away. It is a fixed 100 km locality buffer
    (`EVIDENCE_RELEVANCE_BUFFER_M`), matching how terrain and population
    coverage already work.
  - Out-of-coverage wind queries clamped to the nearest edge, so a forecast
    grid covering Kansas answered every query for a route over the Netherlands
    and the weather row read `PASS`. Queries outside `time_s`, `lat` or `lon`,
    or above the top of `altitude_m`, now fail with `WIND_COVERAGE_MISSING`;
    below the lowest altitude band they still clamp, because a forecast's
    lowest band sits above ground level and every mission starts underneath it.
    Closes ticket 109.
- **A malformed YAML asset crashed the process with `SIGSEGV`.** libyaml's
  parser recurses in C, so ~50 000 levels of nesting overran the stack before
  any Python handler ran: no envelope, no diagnostic, an exit status outside the
  documented contract, and one hostile file in a batch destroyed every other run
  in the job. Document nesting is bounded before the parser sees it, using the
  scanner (which tokenises iteratively and costs less than the load it guards).
  The deepest asset this repository ships is 7 levels; the limit is 64. Deeply
  nested JSON now reports the same input error instead of exit `13`.
- **Powered descent was billed at cruise power.** An omitted
  `energy.descent_power_w` fell back to `cruise_power_w` for every vehicle,
  substituting the cheapest number in the profile for one of the most expensive
  phases on an aircraft that descends on its lift rotors. No shipped vehicle
  declares the field and the reference calibration reports it as unfittable, so
  the fallback was the path that ran: it understated worst-case RTH energy on
  the reference profile by 37%. Hover-capable vehicles now fall back to
  `hover_power_w`, which bounds the work from above, and raise
  `HOVER_POWER_USED_AS_DESCENT_POWER` so the substitution is visible. Fixed
  wings keep the cruise fallback, which is conservative for them.
- **Air temperature never reached the density model.** `isa_air_density_kgm3`
  had always accepted a `temperature_offset_c` that no caller passed, so every
  density correction assumed a standard day. `estimation.isa_temperature_offset_c`
  now feeds the mission, RTH, divert and resource-power budgets alike: ISA+25
  raises the reference mission's energy about 4%.
- **Four paths reached `GO` without the evidence the `GO` claimed.** Each was a
  one-line edit to a file the operator authors, and each is now closed:
  - `--calibration` stamped `log_calibrated` — clearing
    `ENERGY_MODEL_UNCALIBRATED` — from any non-empty profile, but the schema
    could not express an energy coefficient at all, so a hand-typed profile
    carrying one kinematic value identical to the base vehicle flipped NO-GO to
    `GO` with no power coefficient behind it. The fitter now derives
    `hover_power_w`, `cruise_power_w`, `climb_power_w` and `descent_power_w`
    from observed `battery_current_a` x `battery_voltage_v`
    (`calibration-profile.v2`; v1 artifacts still load), and only a profile
    carrying energy coefficients clears the warning.
  - `sora.ground_risk_footprint` is gating evidence, but the gate tested only
    that its total buffer was positive. Shrinking the declared footprint to
    millimetres hid a dense population cluster beside the route and dropped the
    reported iGRC. The estimate path now enforces the same invariants the `sora`
    command already applied, via the new non-waivable
    `GROUND_RISK_FOOTPRINT_INVALID`.
  - Deleting the optional `performance.max_wind_mps` from the vehicle file
    voided the non-waivable `MAX_WIND_EXCEEDED` gate entirely. An undeclared
    wind envelope now raises the non-waivable
    `VEHICLE_WIND_ENVELOPE_UNDECLARED` whenever wind was actually evaluated.
  - The geofence and obstacle anti-vacuity guards tested feature *count*, so a
    single feature on the far side of the planet read as proven-clear. They now
    test relevance against a route envelope bounded by the aircraft's own
    contingency reach, reporting `GEOFENCE_COVERAGE_MISSING` /
    `OBSTACLE_COVERAGE_MISSING`.
- A `BrokenPipeError` on stdout exited `0`, so `estimate ... | head -1` reported
  success for a NO-GO — and only for outputs large enough to fill the pipe
  buffer, so it passed on small missions and inverted silently on large ones.
  The computed verdict is now preserved.
- `verify` counted `SKIPPED` artifacts as passing, so an evidence bundle with
  every checksum stripped returned `PASS` and exit `0`. A bundle where nothing
  could be verified now fails; `--allow-unchecksummed` covers the legitimate
  partial case.
- `bvlos_sim/scripts/fetch_geofences.py` emitted `kind: "caution"`, which
  `GeofenceKind` rejects, so `geofence` evidence was unreachable with the
  shipped tooling for the ICAO class C/D airspace its own query selects. It now
  emits keep-out zones and preserves the source class in `airspace_class`.
- `reserve_at_landing_wh` was computed from nameplate capacity while feasibility
  was judged against derated deliverable capacity, so a checklist could report a
  reserve *above* the threshold on the same line as a `FAIL`.
- `--engineering-only` bypassed the whole readiness verdict, including
  non-waivable warnings. It now forgives missing evidence and nothing else.
- The CLI resolved its version from whatever `pyproject.toml` sat two directories
  above the package, reporting a host application's version under a vendored
  layout and crashing with `KeyError: 'project'` against a poetry-style file.
- `solve_wind_triangle` returned a negative groundspeed instead of `None` when
  the headwind exceeded true airspeed.
- Divert distances were minimised in raw lon/lat degrees before being measured
  geodesically, over-reporting by up to 23% at high latitude.
- Schema errors printed one opaque line; the offending field path and message
  are now shown. YAML syntax errors now report line and column.
- The checklist could raise `IndexError` on an infeasible estimate with no
  violation records, replacing the real diagnostic with an internal error and a
  different exit code than every other format. It also rendered green rows
  beside a hard estimator failure without naming the failure.

- `GEOFENCE_EVALUATED_2D_ONLY` is emitted only for zones declaring neither
  `floor_m` nor `ceiling_m`. It previously fired whenever any geofence was
  loaded, so every geofence-checked mission was structurally `NO-GO` until the
  operator waived a warning that often did not apply — training operators to
  treat waivers as boilerplate.
- `min_terrain_clearance_m` no longer fails at the takeoff leg. Vertical-takeoff
  and landing-transit legs are flown at the landing surface by definition and
  are exempt; the RTL leg is exempt only on its final touchdown segment, so the
  cruise home stays checked. Any clearance above the home's height over terrain
  previously made every mission `INFEASIBLE` at leg 0, and the one test covering
  it placed home 100 m above the terrain grid, hiding the case. Obstacle
  clearance is still evaluated on every leg.
- `OBSTACLE_ZERO_FEATURES` now also fires when `min_obstacle_clearance_m` is set
  with no obstacle source configured at all. That path reported
  `Obstacle clearance PASS` with `checked_obstacle_count: 0` and no warning.
- Geofence predicates no longer turn floating-point noise into a verdict. A
  materialized path sample meant to land on a zone boundary lands within a few
  ULP of it, and which side differs by platform, so a required zone could report
  a spurious excursion and a forbidden zone could miss a real touch. Zones are
  now grown by 1e-9 deg (~0.11 mm) before any predicate runs, which is
  fail-closed for both kinds. Caught by the new macOS CI job.
- `--format summary` names the offending file and reason on an input error
  instead of only `ERROR [INPUT_LOAD_ERROR: mission read]`.
- Alpine demo figures in `README.md` and the getting-started tutorial, stale
  since the demo assets were regenerated.

## [0.33.0] - 2026-07-24

### Added

- The ground-risk report now states its SORA version, the population assessment
  buffer, and the numerical dilation that was applied. When the buffer is zero
  the report carries an explicit **"Centerline-only figure — not a SORA iGRC"**
  warning: density sampled along the centerline understates the operational
  volume, and on the same route can report a materially lower iGRC than the
  buffered assessment. Previously the unqualified number was rendered as
  "Mission iGRC" with nothing to distinguish the two.
- Regression tests pinning four safety margins that no test previously
  protected. Each was verified by deleting the term and confirming the whole
  suite still passed: the obstacle `uncertainty_m` contribution to required
  clearance, the half-sample-gap dilation of the ground-risk population query
  radius, the half-sample-gap widening of the landing-zone distance check, and
  the RTH abort when return groundspeed falls between zero and
  `min_groundspeed_mps`. Every one of these only ever makes a verdict *more*
  permissive when removed, so they were the likeliest source of a future silent
  false `GO`.

- Machine-readable preflight validation report (Ticket 107). Every command with
  `--validate-only` (`estimate`, `scenario`, `sample`, `propagate`, `batch`,
  `sora`, `convert`, `export`) gains a `--validate-format json` opt-in that emits
  a `preflight-validation.v1` envelope: per-file ok/error with a stable failure
  `stage` (`schema`/`asset-load`/`reference`) and `code`, plus an overall `ok`
  flag, exiting `0` (all valid) or `11` (any failure). Validate-only now also
  loads referenced mission assets (geofence, landing-zone, terrain, population,
  obstacle, wind-grid), so a broken asset path fails preflight instead of at run
  time, and all asset failures are collected in one pass. `calibrate`, `compare`,
  and `size-battery` gain `--validate-only` for parity. Plain-text output stays
  the default; the envelope carries no wall clock and is deterministic.
- Machine-readable run progress for long commands (Ticket 106). `sample`,
  `propagate`, and `batch` can now stream structured JSONL progress so a
  non-interactive worker can show live progress instead of a flat "running"
  until exit. Two opt-in flags select it: `--progress-format jsonl` writes one
  compact JSON record per interval to stderr, and `--progress-file PATH` writes
  the same stream to a sidecar file. Each record is
  `{"event":"progress","command":...,"completed":...,"total":...,"elapsed_s":...}`
  with monotonically increasing `completed` and a guaranteed final record where
  `completed == total` (sample count for `sample`/`propagate`, run count for
  `batch`); `elapsed_s` is monotonic wall-clock. Progress is a stderr/sidecar
  side-channel only — it never appears in the `--output` stream, adds no schema
  or envelope version, and leaves the result envelope, deterministic results,
  and exit codes unchanged. Off by default: a run with no progress flag behaves
  byte-for-byte as before. A progress callback is threaded through
  `run_monte_carlo`, `run_stochastic_propagation`, and `run_batch_manifest`.
- Contract-version discovery command (Ticket 105). A new read-only `bvlos-sim
  schema-versions` command (alias `contracts`) prints the resolved `tool_version`
  plus every supported output-envelope and input-schema version as canonical JSON
  and exits `0` without loading any mission, vehicle, or asset file. A backend can
  call it at startup to pin and check contract compatibility instead of running a
  full job to read versions off an envelope. Every printed version is sourced from
  the same module constant the envelopes emit (a drift test asserts this), so the
  map cannot silently diverge from a real run. `--version` is unchanged.
- Atomic output writes and clean cancellation (Ticket 104). Every `--output`
  write and every on-disk artifact writer (flight trace, phase segments,
  validation report, calibration profile, SITL artifacts) now writes to a sibling
  temp file, `fsync`s, and `os.replace`s it onto the target, so a killed or
  interrupted run never leaves a truncated file — the destination is either the
  prior content or absent. A new `CliExitCode.CANCELLED` (`14`) is returned when a
  run receives `SIGTERM`/`SIGINT`, installed by the console-script entrypoint, in
  place of the shell defaults (`143`/`130`). The cancellation contract is
  documented in the [CLI reference](docs/cli.md#exit-codes) exit-code table and
  in [Design → Contracts](docs/design.md#contracts).
- Calibration profiles and parameter fitting (Ticket 083). A new `bvlos-sim
  calibrate VEHICLE TRACE [TRACE ...]` command fits a narrow set of vehicle
  performance parameters from observed flights and emits a versioned,
  deterministic `calibration-profile.v2` artifact that *layers on* a base vehicle
  (it references `base_vehicle_id`, never replacing the profile). It fits
  `cruise_speed_mps` (mean transit-phase groundspeed), `climb_rate_mps` /
  `descent_rate_mps` (mean vertical rate over climbing/descending records), and
  `max_station_keep_wind_mps` (strongest wind held against in loiter dwell),
  reusing Ticket 081 segmentation as the phase bridge and touching no core
  estimator formula. Each fitted record carries the value, observed range, sample
  spread, sample count, applicable conditions, and provenance (source trace IDs,
  validation-report links, tool version); parameters with no samples are reported
  in `notes`, never fabricated. Calibrations are opt-in. `estimate` and
  `scenario` require `--calibration PATH` plus one repeatable
  `--calibration-traces TRACE` per source trace and reproduce the fit before
  granting operational credit. `validate` applies a profile only as an
  untrusted candidate against an independent trace. The apply seam overrides
  only fitted fields on a re-validated vehicle copy, leaves behaviour unchanged
  when absent, and rejects a `base_vehicle_id` mismatch as invalid input.
  Output is a Markdown report or the `calibration-profile.v2` envelope
  (`--format json`); the fit is deterministic. New public API:
  `adapters.calibration.fit_calibration_profile`, `apply_calibration`,
  `load_and_apply_calibration`, `write_calibration_profile`,
  `load_calibration_profile`, `CalibrationInput`, `CalibrationMismatchError`. New
  schemas exported from `schemas`: `CalibrationProfile`, `CalibratedParameter`,
  `CalibratedParameterName`, `CalibrationProvenance`,
  `CALIBRATION_PROFILE_SCHEMA_VERSION`. Adds a worked example under
  `examples/calibration/`. Energy-coefficient fitting and online auto-tuning remain
  out of scope.

- Version bump and release tooling (Ticket 098). A new `bvlos-sim bump
  <major|minor|patch>` command performs a release-ready version bump atomically:
  it updates `pyproject.toml` and rolls `CHANGELOG.md` (renaming `[Unreleased]`
  to the dated release section and opening a fresh `[Unreleased]`), then prints
  the suggested `git tag`/`push` follow-ups without ever tagging, pushing, or
  publishing. `--dry-run` previews the edits without writing; `--check` (for CI)
  fails when `pyproject.toml` is behind the latest git tag, preventing the
  version drift seen before v0.32.0. Golden fixtures are now version-agnostic:
  `tool_version()` honours a `BVLOS_SIM_TOOL_VERSION` override that `conftest.py`
  pins to `0.0.0-test`, so a version bump no longer churns the 16 golden fixtures
  and a release can no longer break the golden suite. New module
  `adapters.release` exposes the reusable semver/changelog/consistency helpers.

- Predicted-vs-observed validation metrics (Ticket 082). The new `bvlos-sim
  validate MISSION VEHICLE TRACE` command compares a deterministic mission
  estimate against an observed flight trace (`flight-trace.v1` from flight-log
  ingestion). It segments the trace into flight phases and lines predicted legs
  up with observed segments on their shared estimator leg-phase, then reports
  predicted-vs-observed time, horizontal distance (WGS-84 geodesic), mean
  groundspeed, and reserve at landing — at mission and per-phase level, each with
  absolute and percent error. Observed phases with no estimator counterpart and
  missing observed fields are reported in `notes`, never silently dropped. Output
  is a Markdown report or the versioned `validation-report.v1` envelope
  (`--format json`); the comparison is deterministic. New public API:
  `adapters.validation.build_validation_report`, `write_validation_report`,
  `load_validation_report`. New schemas exported from `schemas`: `ValidationReport`,
  `MissionValidationMetrics`, `PhaseValidation`, `MetricComparison`,
  `VALIDATION_REPORT_SCHEMA_VERSION`. Adds an example flight log and ingested trace
  under `examples/flight_logs/`. No changes to existing estimate, scenario, SITL,
  or SORA surfaces.

- Flight phase segmentation (Ticket 081). A `NormalizedFlightTrace` can now be
  deterministically segmented into contiguous `PhaseSegment` blocks using a
  mode-first algorithm: ArduPilot flight mode strings (TAKEOFF, RTL, LAND, LOITER,
  etc.) are mapped directly to `TracePhase` values; records in AUTO/GUIDED mode or
  without mode data fall back to kinematic rules derived from vertical rate and
  groundspeed. A single-record smoothing pass absorbs sensor-noise blips. Each segment
  carries the nearest estimator `LegPhase` string where a mapping exists (takeoff →
  `vertical_takeoff`, transit → `transit`, loiter → `loiter_dwell`, landing →
  `landing_transit`, rtl → `rtl_transit`). Climb, descent, divert, and unknown have no
  estimator counterpart and report `estimator_leg_phase: null`. Segmentation metadata
  records the algorithm identifier, which trace fields were available, and how many
  records could not be classified. Public API:
  `adapters.phase_segmentation.segment_trace`, `write_phase_segments`,
  `load_phase_segments`. Kinematic thresholds
  (`CLIMB_VERT_RATE_MPS`, `LOITER_SPEED_MPS`, `TRANSIT_SPEED_MPS`) are exported for
  downstream calibration use. New schemas exported from `schemas` package root:
  `TracePhase`, `PhaseSegment`, `PhaseSegmentResult`, `SegmentationMetadata`,
  `PHASE_SEGMENT_SCHEMA_VERSION`. No changes to existing estimate, scenario, or SITL
  surfaces.

- Flight log ingestion and trace normalization (Ticket 080). ArduPilot DataFlash text
  (`.log`) files can now be ingested into a versioned `NormalizedFlightTrace` artifact
  (`flight-trace.v1`). The adapter extracts GPS position, groundspeed, ground course,
  battery voltage/current/remaining, flight mode, and EKF wind estimate (NKF6/XKF6),
  merges auxiliary channels into GPS records by carry-forward timestamp, and records
  parsing assumptions and missing fields in a `FlightTraceProvenance` block. Traces can
  optionally reference a paired mission and vehicle YAML via `FlightTraceMissionRef`.
  Public API: `adapters.flight_log.ingest_dataflash_log`, `write_flight_trace`,
  `load_flight_trace`. New schemas exported from `schemas` package root:
  `NormalizedFlightTrace`, `FlightTraceRecord`, `FlightTraceProvenance`,
  `FlightTraceMissionRef`, `FLIGHT_TRACE_SCHEMA_VERSION`. No changes to existing
  estimate, scenario, or SITL surfaces.

- SORA mitigation depth: the `sora` command now applies operator-declared ground-risk mitigations (M1 strategic, M2 impact reduction, M3 ERP) and a tactical air-risk mitigation, declared in an optional `sora` block on the mission. The assessment reports the full credit ladder (iGRC → credits → final GRC), the residual ARC, and both the intrinsic and mitigated SAIL. Mitigation/credit tables are versioned data keyed by SORA revision; an unrecognised version is reported with a `MITIGATION_VERSION_UNSUPPORTED` advisory and no credits are applied. With no `sora` block the result is unchanged. The output remains a pre-assessment aid, not a certified determination.

- Opt-in return-to-home reserve gate via `constraints.require_rth_reserve`, returning `RTH_RESERVE_BELOW_THRESHOLD` and a checklist `NO-GO` when a route leg cannot preserve reserve after RTH.

- Altitude-aware geofence bounds via GeoJSON `floor_m` and `ceiling_m` properties. Forbidden zones now require both horizontal intersection and altitude-band overlap, while required zones must contain the full leg altitude band.

### Changed

- **Breaking:** everything moved under a single `bvlos_sim` package. The
  distribution installed five generic top-level names — `main`, `adapters`,
  `estimator`, `schemas`, `scripts` — and pip does not detect file conflicts,
  so any co-installed distribution shipping one of them silently overwrote ours
  and ours overwrote theirs. Installing a second package that ships `schemas/`
  broke `bvlos-sim` outright, and uninstalling it did not repair the install.
  Imports gain a prefix: `from estimator import …` becomes
  `from bvlos_sim.estimator import …`, and the bundled scripts move to
  `bvlos_sim/scripts/`. Console entrypoints are unchanged, and
  `python -m bvlos_sim` now works. CI asserts the wheel exposes exactly one
  top-level name.

- Output envelopes are now `estimator-envelope.v10`. `provenance.inputs` gains
  a `calibration` entry, so a run made under `--calibration` no longer has
  byte-identical provenance to the base vehicle it overrode.
  `input_schema_versions` gains `obstacles` and `calibration`, and `population`
  is corrected to `population-grid.v2` — the only version the loader accepts.
  `schema-versions` prints the same set.

- `max_segment_length_m` now defaults to `500.0` instead of being unset, and
  every straight leg is sampled at its sub-segment midpoints. Leaving it unset
  previously selected a zeroth-order rule that sampled the leg once at its
  **departure end**, so a leg flying into building wind was billed at the wind
  it left home in: measured 30 % low in energy and 33 % low in time on a 13.7 km
  leg through a routine gradient. Legs shorter than the interval still resolve
  to a single midpoint sample, and the 500 m default tracks 100 m sampling
  within 1 %. Estimates report `metadata.applied_default_max_segment_length_m`
  when the default was applied, mirroring the existing minimum-groundspeed
  metadata. This changes default numeric output: golden fixtures were
  regenerated, and wind-triangle failures now name the sub-segment that failed
  (`No wind-triangle solution in sub-segment 1/3`) with `segment_index` and
  `n_segments` context. Set `max_segment_length_m` explicitly to pin the
  integration interval.

### Fixed

- Command modules can be imported on their own again. `adapters.cli` registers
  every command at import time, so importing one command first left the module
  half-initialised and raised `ImportError` — 18 command modules and
  `adapters.preflight` were affected. The exit codes, output formats and error
  helpers moved to a leaf `adapters.cli_contract`, which commands import
  instead; `adapters.cli` re-exports them unchanged.
- `validate` refuses a calibration that was fitted from the trace being
  validated. A model tuned on a flight reproduces that flight, so reporting the
  agreement as validation evidence proved nothing; the circular case is now an
  explicit error instead of a silent pass.
- `fetch_terrain.py` and `fetch_all.py` gain `--void-policy {fail,interpolate}`.
  A single SRTM void aborted the whole fetch, so the documented "fetch your own
  area" command died on the project's own coordinates and left the output
  directory empty. `fetch_all` now also warns and continues instead of
  discarding the assets it already wrote.
- The bundled Alpine demo assets were regenerated. The terrain grid had SRTM
  voids over the lakes written as `0.0` — sea level in the Alps — and the wind
  grid held real values only in its 10 m band, on an axis expressed above
  ground while the provider queries metres AMSL. The route flies near 550 m
  AMSL, so every sample clamped to the grid edge and the flagship example
  demonstrated the wind model on a null input, reporting `worst wind
  0.00 m/s`; it now reports `3.55 m/s`. The README's coverage table (the
  terrain grid spans lon 8.15–8.45, not 8.1–8.4) and peak elevation are
  corrected, and the reproduce commands match the shipped assets.
- `population-grid.v2` evidence is emitted with a YAML serializer instead of
  Python `repr()`, so metadata containing quotes or other special characters no
  longer corrupts the file.
- Forward-flight mass scaling is configurable via
  `energy.cruise_power_mass_exponent`. Transit power scaled by a hardcoded
  `0.5`, so `induced_power_mass_exponent` never reached cruise and the
  forward-flight exponent could not be set at all. The default preserves
  existing results.
- The SORA report now carries provenance. `render_sora_markdown` discarded
  everything but the assessment, so the filed artifact named neither the tool
  version, the SORA edition, the population data vintage, nor the input
  digests. The SORA envelope also omitted the terrain asset that gates the
  maximum-AGL verification, so the assessment was not reproducible from its own
  provenance.
- A batch no longer discards every completed run when one run cannot load.
  Missions are preloaded to enumerate their assets, so a single unreadable
  mission aborted the batch before any run executed. The failing run is now an
  `ERROR` row naming both the run id and the file, and the exit code still
  follows the documented contract.
- A leftover atomic-write temp file no longer blocks a rerun into the same
  `--output-dir`. An interrupted run left `.<name>.<rand>.tmp` behind, which the
  directory guard treated as a foreign file forever; the tool's own scratch
  files are now cleaned up.
- `migrate` exits `13` with a message instead of a bare traceback on an
  unexpected error, and rejects a non-string `airspace.class` as invalid input
  (`11`) rather than raising `TypeError`.
- `dt_s` is bounded below, so a tiny propagation step can no longer make the
  timeline consume unbounded time and memory.
- A centerline-only ground-risk assessment no longer satisfies the `GO` gate.
  The readiness check only rejected `mission_igrc > 7` and never looked at
  `population_assessment_buffer_m`, which is `0.0` whenever the mission omits
  the optional footprint block — so a figure that says nothing about the
  operational volume counted as ground-risk evidence. An unbuffered assessment
  is now reported as `ground_risk_footprint` missing evidence, matching the
  report warning added alongside it.
- A `landing_zone_unavailable` event naming a zone that is not configured now
  fails closed. The schedule was built from the declared ids without checking
  them against the loaded zones, so a stale or misspelled id removed nothing:
  the re-estimate came back bit-identical to the unperturbed mission, the
  contingency was never exercised, and the report echoed the id back as taken
  out of service. Unmatched ids now produce
  `UNKNOWN_LANDING_ZONE_REFERENCE` on the estimate.
- Divert feasibility now applies the gates and costs the rest of the estimator
  already does. `compute_divert_estimate` was the only wind-aware solver that
  never gated its wind triangle, so a divert needing a 70.8° crab against a 35°
  vehicle limit, or crawling at 2 m/s against a 3 m/s minimum, was reported
  feasible; both gates now fire. Divert energy also charged horizontal transit
  only — the target zone's `altitude_amsl_m` was never read — so descending
  400 m to the landing surface cost nothing; the terminal descent is now
  budgeted, and an unknown surface altitude fails closed exactly as
  landing-zone reachability already does. Finally the whole Dubins path was
  charged at the single straight-line bearing's groundspeed, understating any
  divert whose entry arc turns into wind; the path is now bounded by the
  harshest heading the turn sweeps, which is conservative by construction.
- Obstacle clearance no longer misses three whole categories of conflict.
  Proximity was decided by intersecting the route line with the obstacle
  footprint, which is empty unless the geometries actually cross: a zero-radius
  point obstacle under the default (unset) `min_obstacle_clearance_m` was
  invisible, and a purely vertical leg — every `vtol_takeoff`, vertical landing,
  and vertical-completion tail — built a zero-length line that intersects
  nothing, so a 75 m mast 18 m from the pad reported feasible. Proximity is now
  a distance test. Vertical clearance also re-derived altitude linearly between
  samples, which sits *above* the flown profile inside the segment holding the
  climb/descent kink and overstated height by up to 25 m; it now takes the
  conservative lower endpoint, as the terrain check already did.
- Vacuous obstacle evidence no longer reads as proven-clear. Two new blocking
  advisory warnings mirror `GEOFENCE_ZERO_ZONES`: `OBSTACLE_ZERO_FEATURES` when
  a configured obstacle file yields no obstacles (exactly what
  `scripts/fetch_obstacles.py` writes when Overpass returns nothing), and
  `OBSTACLE_KEEP_OUT_NOT_CONFIGURED` when every obstacle has zero radius and
  uncertainty and no clearance is configured, so the keep-out volume has no
  width.
- Declaring any resource system no longer voids `usable_capacity_curve`
  derating. A non-empty `vehicle.resource_systems` hands both the battery gate
  and the RTH gate to `resource_link.py`, which budgeted against the nameplate
  pack — so the moment an operator declared a resource system, the derating
  curve stopped derating anything. A 170 Wh pack that can only deliver 93.5 Wh
  was budgeted at 170 Wh, turning `INFEASIBLE / RTH_RESERVE_BELOW_THRESHOLD`
  into `SUCCESS` with RTH reported feasible. Resource capacity is now derated
  (including a pack declared on the resource system itself), while the reserve
  threshold stays sized on rated capacity so a derated aircraft is not easier to
  clear than a healthy one.
- Wind limits are now evaluated over each leg's full duration and altitude band.
  A leg's stored wind comes from the horizontal integration, whose elapsed time
  runs out early whenever the climb or descent outlasts the ground track — an
  ordinary close-but-much-higher waypoint. The altitudes past that point were
  never queried, and `_legs_with_weather_observations` trusted the stored value,
  so `max_wind_mps` and `max_crosswind_mps` were checked against the
  departure-end wind: a leg climbing into a 10 m/s band under an 8 m/s limit
  reported `success` at `worst_wind 2.0`. Each leg is now sampled across its
  whole span and the harsher of stored and sampled observation is used.
- Every surface that grades a scenario now publishes the same operational
  verdict, via a single `scenario_readiness()` helper. The verdict was computed
  in the envelope but recomputed — or ignored — everywhere else, so the same run
  could report `no_go` in JSON while the CLI exited `0` and the checklist printed
  `Status: GO`. Three surfaces were fail-open: the `scenario` exit gate graded
  `checklist_is_go(result.estimate)`, discarding the scenario's own evidence;
  `render_checklist_markdown_from_scenario` recomputed readiness from the
  estimate, so a **failed** assertion still printed `GO` on the card an operator
  signs; and batch `run_type: scenario` graded only `ScenarioStatus`, never
  consulting readiness at all — a mission the estimator called `INFEASIBLE` at
  −305 % reserve reported `PASSED` and exited `0`. `--engineering-only` was also
  never threaded into batch scenario/propagate dispatch, so those runs behaved as
  if it were permanently on; it is now honoured as the documented escape hatch.
- A scenario whose safety assertions never ran no longer reads as a verified
  contingency. `determine_scenario_status` only returns `FAILED` when an
  assertion actively fails, so `SKIPPED` and `UNSUPPORTED` outcomes left the
  scenario `PASSED` and contributed nothing to the readiness verdict. A
  `policy_divert_feasible` assertion — the tool's headline "inject a lost link
  and assert the divert still lands with reserve" check — is skipped whenever the
  event does not fire, the mission declares no `lost_link_policy`, or the policy
  action is not `divert`. A mission with no `lost_link_policy` therefore reported
  `PASSED` with the divert check silently unevaluated. Inconclusive assertions
  are now reported as `scenario_assertions` **missing evidence**, which blocks
  `GO` exactly like any other absent evidence. `evaluate_operational_readiness`
  gains an `additional_missing_evidence` parameter; scenario status and the
  result contract are unchanged.
- Geofence checks now follow the flown path instead of a planar endpoint chord.
  `_leg_geometry` built a two-point `LineString` in degree space with no
  densification and no longitude normalisation, while every other spatial check
  walks the leg geodesically via `route_leg_samples`. Three consequences, all
  silent: a 40 km leg at 60 °N bows ~54 m poleward of its chord, so a forbidden
  zone sitting in that gap was flown through and reported `conflicts: []`; a
  route leaving a ±30 m **required** corridor was reported fully covered; and a
  leg crossing the antimeridian produced a 359.98°-wide line that flagged a zone
  16 000 km away while missing one 500 m along the actual path. The check now
  builds each leg from the shared sampler — including materialized turn arcs —
  unwraps longitudes so an antimeridian crossing stays continuous, and lifts
  zones onto the same axis. A route that cannot be sampled now fails closed with
  `INVALID_GEOMETRY` instead of silently passing.
- Out-of-window required geofence zones no longer gate the verdict. The active
  set was computed for the coverage union but the *unfiltered* list was passed to
  the altitude check, so a night-only low-ceiling required zone forced
  `ROUTE_EXITS_REQUIRED_ZONE` on a mid-afternoon flight. This was fail-safe in
  direction (false NO-GO) but the only workaround was hand-editing the
  authority's zone file, destroying the audit trail.
- The SORA route-AGL check no longer transposes latitude and longitude on
  materialized turn arcs. `path_coordinates` are stored `(lon, lat)` and consumed
  in that order everywhere else, but `_conservative_route_max_agl_m` unpacked
  them as `(lat, lon)`, matching only its fallback tuple. On a `fidelity: v2`
  route with a real turn, 18 of 20 terrain queries went to a different continent
  — aborting with "terrain coverage cannot prove maximum AGL" on a tight grid,
  or verifying height over the wrong ground on a wide one.
- Mixed climb/descent legs are no longer billed entirely at the vertical phase
  power. A route action that changes altitude while covering ground is now
  costed by phase time — the climb or descent portion at `climb_power_w` /
  `descent_power_w`, the remainder at `cruise_power_w` — and the leg reports the
  time-weighted effective power, so `energy_wh == power_w * time_s / 3600` still
  holds. Previously the sign of `vertical_delta_m` alone selected one power for
  the whole leg, which **understated** energy whenever `descent_power_w` was
  below cruise: on a 10 km leg ending one metre lower, supplying the documented
  optional `descent_power_w` cut reported mission energy by 36 % and turned
  `INFEASIBLE reserve −64.2 %` into `FEASIBLE reserve 66.5 %` on otherwise
  identical inputs. The same defect **overstated** energy on climb legs by up to
  2.2×, rejecting missions that were in fact feasible. Both directions are now
  correct; expect climb-heavy missions to report materially lower energy.
- Return-to-home and landing-zone divert margins now budget against the derated
  pack. `usable_capacity_curve` reached only the mission-level gate, leaving
  every contingency margin computed against nameplate `battery_capacity_wh` — a
  declared derating had literally no effect on the RTH timeline. A 300 Wh pack
  with a `0.55` curve reported a `+59.5 Wh` worst-case RTH margin where the
  derated arithmetic gives `−75.5 Wh`. Emergency-path sampling keeps its own
  100 m bound, so a coarser transit setting cannot coarsen contingency energy.

## [0.32.0] - 2026-05-29

### Changed

- Moved SITL adapter modules into `adapters/sitl/` subpackage. Module paths
  changed: `adapters.ardupilot_sitl` → `adapters.sitl.ardupilot`,
  `adapters.sitl_evidence` → `adapters.sitl.evidence`,
  `adapters.sitl_comparison` → `adapters.sitl.comparison`, and so on for all
  18 SITL-related files. The public schema contracts and CLI behaviour are
  unchanged.

### Added

- Dubins path solver (`estimator.math.dubins`) for bank-angle-constrained 2D path planning; evaluates RS (right arc + straight) and LS (left arc + straight) path types with unconstrained exit heading.
- Divert route estimates now use Dubins path distance (bank-angle-constrained arc + straight) when entry heading and `vehicle.performance.turn_radius_m` are available, replacing the previous straight-line geodesic approximation. Falls back to straight-line when heading or turn radius is unavailable.
- Fidelity v2 now subtracts the tangent-point offset (`turn_radius_m * tan(|Δθ|/2)`) from `path_distance_m` of both transit legs adjacent to each TURN_ARC, so total path distance reflects the true Dubins-path length through waypoints.
- Takeoff and landing-transit legs now report `path_distance_m` equal to `vertical_distance_m` (3D slant path distance for purely vertical legs), replacing the previous value of zero.
- `DivertRouteEstimate.warnings` field added; `DUBINS_DIVERT_PLANAR_APPROXIMATION_LIMIT` is emitted when the geodesic distance to the target zone exceeds 50 km and the planar East-North approximation may accumulate meaningful error.

- Initial `v0.2.0` release.
- Deterministic estimator v1 with fidelity v1 and fidelity v2 modes.
- Deterministic energy feasibility with reserve-at-landing outputs.
- Static GeoJSON geofence conflict checks.
- Static GeoJSON landing-zone reachability checks.
- Scenario runner with deterministic events, assertions, and comms-link lost-link policy outcomes.
- Layered altitude-band wind provider.
- Optional sub-segment wind sampling for long transit legs.
- Turn-arc dynamics in fidelity v2.
- Fixed-wing circular loiter in fidelity v2.
- Full YAML configurability for mission estimation and scenario initial conditions.
- Terrain-referenced altitude execution using an offline uniform elevation grid (`assets.terrain_file`).
- Spatiotemporal wind grid with quadrilinear interpolation (`assets.wind_grid_file`).
- Integrated example combining terrain, wind-grid, geofences, landing zones, energy, and fidelity v2.
- Dynamic landing-zone availability via scenario `landing_zone_unavailable` events; zones can be marked unavailable from a trigger point onward with `ALL_LANDING_ZONES_UNAVAILABLE` failure diagnostics.
- `LandingZoneEstimate.unavailable_zone_ids` and `LandingZoneStateReachability.available_zone_count` output fields for availability tracing.
- `lz_unavailability` parameter on `estimate_mission_distance_time` and `try_estimate_mission_distance_time` for library callers.
- Computed divert route estimates on `CommsLinkPolicyOutcome.divert_estimate` when a `lost_link` event fires with a `divert` policy and landing zones are configured; estimate includes geodesic distance, TAS-based transit time, cruise-power energy, reserve after divert, and feasibility flag.
- `DivertRouteEstimate` model exported from `estimator` package root.
- `estimator/execution/divert.py` with `compute_divert_estimate` as the deterministic divert route computation function.
- Monte Carlo uncertainty analysis via new `sample` CLI command and `run_monte_carlo` Python API; configurable via `uncertainty.v1` YAML with seeded reproducibility and per-parameter distributions (`normal`, `uniform`) for wind, cruise speed, cruise power, and battery capacity.
- `uncertainty-report.v1` JSON envelope and Markdown rendering for uncertainty run outputs.
- `MonteCarloResult` and `SampledOutputStats` result models exported from `estimator` package root.
- `UncertaintyPlan`, `UncertaintyParameters`, `NormalDistribution`, `UniformDistribution` schemas exported from `schemas` package root.
- Resource-system feasibility abstractions on vehicle YAML via `resource_systems`, including onboard battery, external power, hybrid, and reserved future resource kinds.
- Communication-link feasibility abstractions on mission and scenario YAML via `link_systems`, including direct radio, mesh, cellular, satellite, Starlink-class, and hybrid link families.
- `result.resource` and `result.link` outputs in estimator and scenario reports, with structured diagnostics for resource and link infeasibility.
- Scenario assertions for `estimate.resource.is_feasible` and `estimate.link.is_feasible`.
- Integrated resource/link examples combining terrain, wind-grid, geofence, landing-zone, fidelity v2, scenario policies, and existing CLI paths.
- `sitl-evidence.v1` evidence bundle schema for SITL adapter runs, including input artifacts, expected deterministic outputs, simulator metadata, and observed telemetry/command-log artifact references.
- Contract-only `sitl` CLI command that builds a no-op SITL evidence bundle from existing scenario YAML without launching a live simulator.
- ArduPilot SITL artifact recorder for telemetry, command logs, simulator events, and adapter events, with completed `sitl-evidence.v1` bundles when observed artifacts are present.
