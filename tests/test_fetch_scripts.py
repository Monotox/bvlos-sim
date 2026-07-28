from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
import json
import math
from pathlib import Path
import sys
from types import ModuleType

from types import SimpleNamespace

import pytest

from bvlos_sim.adapters.assets.geofence_geojson import GeofenceLoadError, load_geofences
from bvlos_sim.adapters.assets.terrain_grid import load_terrain_grid
from bvlos_sim.adapters.assets.wind_grid import load_wind_grid
from bvlos_sim.estimator.core.enums import GeofenceKind
from bvlos_sim.estimator.execution.geofence import zone_active_for_interval
from bvlos_sim.scripts import (
    _overpass,
    fetch_all,
    fetch_geofences,
    fetch_landing_zones,
    fetch_obstacles,
    fetch_population,
    fetch_terrain,
    fetch_wind,
)


_FETCH_ENTRYPOINTS: tuple[tuple[ModuleType, str, list[str]], ...] = (
    (fetch_all, "_requests", ["fetch-all", "0", "0"]),
    (fetch_geofences, "requests", ["fetch-geofences", "0", "1", "0", "1"]),
    (
        fetch_landing_zones,
        "requests",
        ["fetch-landing-zones", "0", "1", "0", "1"],
    ),
    (
        fetch_obstacles,
        "requests",
        ["fetch-obstacles", "0", "1", "0", "1", "--base-altitude-amsl-m", "450"],
    ),
    (
        fetch_population,
        "requests",
        ["fetch-population", "0", "1", "0", "1", "1"],
    ),
    (fetch_terrain, "srtm", ["fetch-terrain", "0", "1", "0", "1", "1"]),
    (fetch_wind, "requests", ["fetch-wind", "0", "1", "0", "1", "1"]),
)


@pytest.mark.parametrize(("module", "dependency", "argv"), _FETCH_ENTRYPOINTS)
def test_fetch_entrypoint_help_works_without_optional_dependencies(
    module: ModuleType,
    dependency: str,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, dependency, None)
    monkeypatch.setattr(sys, "argv", [argv[0], "--help"])

    with pytest.raises(SystemExit) as exc_info:
        module.main()

    assert exc_info.value.code == 0


@pytest.mark.parametrize(("module", "dependency", "argv"), _FETCH_ENTRYPOINTS)
def test_fetch_entrypoint_missing_dependency_has_wheel_install_guidance(
    module: ModuleType,
    dependency: str,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, dependency, None)
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as exc_info:
        module.main()

    assert "pip install 'bvlos-sim[scripts]'" in str(exc_info.value.code)


@pytest.mark.parametrize(
    "sample",
    [None, {"value": "bad"}, {"value": -1}, {"value": math.nan}],
)
def test_worldpop_malformed_samples_are_rejected(sample: object) -> None:
    with pytest.raises(ValueError):
        fetch_population._sample_value(sample)


@pytest.mark.parametrize("sample", [{}, {"value": None}, {"value": "NoData"}])
def test_worldpop_no_data_samples_are_detected(sample: object) -> None:
    assert fetch_population._sample_value(sample) is None


def test_worldpop_nondivisible_axis_is_rejected() -> None:
    with pytest.raises(ValueError, match="divide"):
        fetch_population._axis(0.0, 1.0, 0.3)


def test_worldpop_partial_batch_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"samples": [{"value": 1.0}]}

    class _Requests:
        @staticmethod
        def get(*args, **kwargs) -> _Response:
            return _Response()

    monkeypatch.setattr(fetch_population, "requests", _Requests())
    with pytest.raises(ValueError, match="partial coverage"):
        fetch_population._sample_density([(0.0, 0.0), (0.0, 1.0)])


def _worldpop_requests(samples: list[object]) -> object:
    class _Response:
        @staticmethod
        def raise_for_status() -> None:
            return None

        @staticmethod
        def json() -> dict[str, object]:
            return {"samples": samples}

    class _Requests:
        @staticmethod
        def get(*args: object, **kwargs: object) -> _Response:
            return _Response()

    return _Requests()


def test_worldpop_water_cells_sample_as_zero_with_summary_warning(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    samples: list[object] = [{"value": None}, {"value": 2.5}, {"value": "NoData"}]
    monkeypatch.setattr(fetch_population, "requests", _worldpop_requests(samples))

    densities = fetch_population._sample_density([(0.0, 0.0), (0.0, 1.0), (1.0, 0.0)])

    assert densities == [0.0, 2.5, 0.0]
    assert "2 water/no-data cells" in capsys.readouterr().err


def test_worldpop_fail_on_missing_keeps_strict_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    samples: list[object] = [{"value": None}]
    monkeypatch.setattr(fetch_population, "requests", _worldpop_requests(samples))

    with pytest.raises(ValueError, match="no-data"):
        fetch_population._sample_density([(0.0, 0.0)], fail_on_missing=True)


def test_worldpop_requests_explicit_annual_slice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_params: dict[str, object] = {}

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"samples": [{"value": 1.0}]}

    class _Requests:
        @staticmethod
        def get(*args, **kwargs) -> _Response:
            captured_params.update(kwargs["params"])
            return _Response()

    monkeypatch.setattr(fetch_population, "requests", _Requests())
    fetch_population._sample_density([(0.0, 0.0)], year=2020)

    assert captured_params["time"] == "1577836800000"


@pytest.mark.parametrize("year", [1999, 2021])
def test_worldpop_rejects_unavailable_year(year: int) -> None:
    with pytest.raises(ValueError, match="between 2000 and 2020"):
        fetch_population._year_epoch_ms(year)


def test_srtm_missing_elevation_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    class _ElevationData:
        @staticmethod
        def get_elevation(lat: float, lon: float) -> None:
            return None

    class _Srtm:
        @staticmethod
        def get_data() -> _ElevationData:
            return _ElevationData()

    monkeypatch.setattr(fetch_terrain, "srtm", _Srtm())
    with pytest.raises(ValueError, match="coverage missing"):
        fetch_terrain._sample_grid(0.0, 1.0, 0.0, 1.0, 1.0)


@pytest.mark.parametrize(
    ("lat_min", "lat_max", "bound"),
    [(59.0, 61.0, "north of 60.0"), (-58.0, -56.5, "south of -56.0")],
)
def test_srtm_out_of_coverage_latitudes_are_rejected(
    lat_min: float, lat_max: float, bound: str
) -> None:
    with pytest.raises(ValueError, match=f"SRTM has no coverage {bound}"):
        fetch_terrain._sample_grid(lat_min, lat_max, 0.0, 1.0, 0.5)


def _wind_payload(
    hours: int = 24,
    *,
    lat: float = 52.0,
    lon: float = 4.0,
    speed: float = 5.0,
    direction: float = 270.0,
    elevation: float = 100.0,
) -> dict[str, object]:
    """One location's entry in an Open-Meteo forecast response.

    `latitude`/`longitude` are the model cell the API answered from, not the
    coordinate that was asked for; the fetcher counts distinct values of that
    pair to tell a resolved grid from one cell copied into every corner.
    """
    start = datetime(2026, 1, 1)
    hourly: dict[str, object] = {
        "time": [
            (start + timedelta(hours=index)).isoformat(timespec="minutes")
            for index in range(hours)
        ]
    }
    for altitude_m in fetch_wind._ALTITUDES_M:
        hourly[f"wind_speed_{altitude_m}m"] = [speed] * hours
        hourly[f"wind_direction_{altitude_m}m"] = [direction] * hours
    return {
        "latitude": lat,
        "longitude": lon,
        "elevation": elevation,
        "hourly": hourly,
    }


_WIND_LATS = [52.0, 52.1]
_WIND_LONS = [4.0, 4.1]


def _wind_box(hours: int = 24, **kwargs: object) -> list[dict[str, object]]:
    """Four distinct model cells over the 2x2 box the tests fetch."""
    return [
        _wind_payload(hours, lat=lat, lon=lon, **kwargs)  # type: ignore[arg-type]
        for lat in _WIND_LATS
        for lon in _WIND_LONS
    ]


def _build_box(
    payloads: list[dict[str, object]],
    dep_hour: int,
    window_hours: int,
    **kwargs: object,
) -> dict[str, object]:
    return fetch_wind._build_grid(
        payloads,
        _WIND_LATS,
        _WIND_LONS,
        dep_hour,
        window_hours,
        step_deg=0.1,
        **kwargs,  # type: ignore[arg-type]
    )


def test_open_meteo_missing_series_is_rejected() -> None:
    payloads = _wind_box()
    hourly = payloads[0]["hourly"]
    assert isinstance(hourly, dict)
    del hourly["wind_speed_10m"]
    with pytest.raises(ValueError, match="missing hourly series"):
        _build_box(payloads, 0, 4)


def test_past_wind_uses_historical_forecast_vertical_levels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_url = ""

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return _wind_payload()

    class _Requests:
        @staticmethod
        def get(url: str, **kwargs) -> _Response:
            nonlocal captured_url
            captured_url = url
            return _Response()

    monkeypatch.setattr(fetch_wind, "requests", _Requests())
    fetch_wind._fetch([(52.0, 4.0)], datetime.now().date() - timedelta(days=1))

    assert captured_url == fetch_wind._HISTORICAL_FORECAST_URL


def test_wind_before_historical_forecast_vertical_coverage_is_rejected() -> None:
    with pytest.raises(ValueError, match="unavailable before 2022-01-01"):
        fetch_wind._fetch([(52.0, 4.0)], datetime(2021, 12, 31).date())


@pytest.mark.parametrize("invalid_speed", [None, "bad", -1.0, math.inf])
def test_open_meteo_invalid_wind_value_is_rejected(invalid_speed: object) -> None:
    payloads = _wind_box()
    hourly = payloads[0]["hourly"]
    assert isinstance(hourly, dict)
    speeds = hourly["wind_speed_10m"]
    assert isinstance(speeds, list)
    speeds[0] = invalid_speed
    with pytest.raises(ValueError):
        _build_box(payloads, 0, 4)


def test_open_meteo_midnight_crossing_window_builds_grid() -> None:
    grid = _build_box(_wind_box(hours=48), 23, 4)
    axes = grid["axes"]
    assert isinstance(axes, dict)
    assert axes["time_s"] == [0, 3600, 7200, 10800]


def test_open_meteo_short_response_for_midnight_window_is_rejected() -> None:
    with pytest.raises(ValueError, match="does not cover"):
        _build_box(_wind_box(), 23, 2)


@pytest.mark.parametrize(
    ("end_hour", "expected_end_date"),
    [(24, "2026-03-01"), (27, "2026-03-02"), (49, "2026-03-03")],
)
def test_midnight_crossing_fetch_requests_following_days(
    end_hour: int,
    expected_end_date: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_params: dict[str, object] = {}

    class _Response:
        @staticmethod
        def raise_for_status() -> None:
            return None

        @staticmethod
        def json() -> dict[str, object]:
            return _wind_payload(hours=72)

    class _Requests:
        @staticmethod
        def get(url: str, **kwargs: object) -> _Response:
            params = kwargs["params"]
            assert isinstance(params, dict)
            captured_params.update(params)
            return _Response()

    monkeypatch.setattr(fetch_wind, "requests", _Requests())
    fetch_wind._fetch([(52.0, 4.0)], date(2026, 3, 1), end_hour=end_hour)

    assert captured_params["start_date"] == "2026-03-01"
    assert captured_params["end_date"] == expected_end_date


def test_open_meteo_single_sample_grid_is_rejected() -> None:
    with pytest.raises(ValueError, match="at least two"):
        _build_box(_wind_box(), 3, 1)


def test_fetchers_reject_out_of_range_grid_coordinates() -> None:
    with pytest.raises(ValueError, match="latitude bounds"):
        fetch_terrain._sample_grid(-91.0, -90.0, 0.0, 1.0, 1.0)
    with pytest.raises(ValueError, match="longitude bounds"):
        fetch_population._sample_grid(0.0, 1.0, 179.5, 180.5, 0.5)
    with pytest.raises(ValueError, match="latitude bounds"):
        fetch_wind._build_grid(
            _wind_box(), [89.5, 90.5], _WIND_LONS, 0, 4, step_deg=1.0
        )
    with pytest.raises(ValueError, match="longitude bounds"):
        fetch_wind._build_grid(
            _wind_box(), _WIND_LATS, [179.5, 180.5], 0, 4, step_deg=1.0
        )


def test_open_meteo_complete_valid_window_builds_grid() -> None:
    grid = _build_box(_wind_box(), 3, 4)
    axes = grid["axes"]
    assert isinstance(axes, dict)
    assert axes["time_s"] == [0, 3600, 7200, 10800]
    assert axes["altitude_m"] == [110.0, 180.0, 220.0, 280.0]
    # The axes span the requested box, not a 2e-6 degree point.
    assert axes["lat"] == _WIND_LATS
    assert axes["lon"] == _WIND_LONS


def test_open_meteo_missing_surface_elevation_is_rejected() -> None:
    payloads = _wind_box()
    del payloads[0]["elevation"]
    with pytest.raises(ValueError, match="elevation"):
        _build_box(payloads, 0, 4)


class _OverpassResponse:
    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    @staticmethod
    def json() -> dict[str, object]:
        return {"elements": []}


def test_overpass_retry_recovers_from_transient_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    attempts: list[str] = []

    class _Requests:
        @staticmethod
        def post(url: str, **kwargs: object) -> _OverpassResponse:
            attempts.append(url)
            if len(attempts) == 1:
                raise ConnectionError("connection reset")
            if len(attempts) == 2:
                return _OverpassResponse(status_code=504)
            return _OverpassResponse()

    monkeypatch.setattr(_overpass.time, "sleep", sleeps.append)
    monkeypatch.setattr(_overpass, "requests", _Requests())

    response = _overpass.post_with_retry(
        "https://overpass.test/api", data={}, headers={}, timeout=1
    )

    assert response.status_code == 200
    assert len(attempts) == 3
    assert sleeps == [2.0, 8.0]


def test_overpass_retry_exhaustion_names_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Requests:
        @staticmethod
        def post(url: str, **kwargs: object) -> _OverpassResponse:
            return _OverpassResponse(status_code=429)

    monkeypatch.setattr(_overpass.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(_overpass, "requests", _Requests())

    with pytest.raises(_overpass.OverpassError, match="3 attempts") as exc_info:
        _overpass.post_with_retry(
            "https://overpass.test/api", data={}, headers={}, timeout=1
        )

    assert "https://overpass.test/api" in str(exc_info.value)
    assert "HTTP 429" in str(exc_info.value)


def test_overpass_non_retryable_http_error_raises_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: list[str] = []

    class _Requests:
        @staticmethod
        def post(url: str, **kwargs: object) -> _OverpassResponse:
            attempts.append(url)
            return _OverpassResponse(status_code=400)

    monkeypatch.setattr(_overpass.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(_overpass, "requests", _Requests())

    with pytest.raises(_overpass.OverpassError, match="HTTP 400"):
        _overpass.post_with_retry(
            "https://overpass.test/api", data={}, headers={}, timeout=1
        )

    assert len(attempts) == 1


@pytest.mark.parametrize(
    ("module", "query"),
    [
        (
            fetch_geofences,
            lambda: fetch_geofences._overpass_elements(0.0, 1.0, 0.0, 1.0),
        ),
        (
            fetch_landing_zones,
            lambda: fetch_landing_zones._query(0.0, 1.0, 0.0, 1.0),
        ),
        (
            fetch_obstacles,
            lambda: fetch_obstacles._query_overpass(
                lat_min=0.0, lat_max=1.0, lon_min=0.0, lon_max=1.0
            ),
        ),
    ],
)
def test_overpass_queries_use_shared_retry_helper(
    module: ModuleType,
    query: Callable[[], list[dict[str, object]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def _post_with_retry(url: str, **kwargs: object) -> _OverpassResponse:
        captured["url"] = url
        return _OverpassResponse()

    monkeypatch.delenv(_overpass.ENDPOINT_ENV_VAR, raising=False)
    monkeypatch.setattr(module, "requests", object())
    monkeypatch.setattr(_overpass, "post_with_retry", _post_with_retry)

    assert query() == []
    assert captured["url"] == module._OVERPASS_URL


_CTR_RING = (
    {"lat": 50.90, "lon": 4.48},
    {"lat": 50.90, "lon": 4.52},
    {"lat": 50.94, "lon": 4.52},
    {"lat": 50.94, "lon": 4.48},
)


def _overpass_airspace_way(icao_class: str) -> dict[str, object]:
    """Build the Overpass element shape the airspace query returns."""
    return {
        "type": "way",
        "id": 12345,
        "tags": {"icao:class": icao_class, "name": f"Test {icao_class} zone"},
        "geometry": [dict(node) for node in _CTR_RING],
    }


def _load_written_geofences(
    features: list[dict[str, object]], tmp_path: Path
) -> list[object]:
    """Write features the way the fetcher does and load them for real.

    The fetcher's output is only useful if the estimator's own loader accepts
    it, so these tests go through `load_geofences` rather than asserting on the
    emitted string.
    """
    output = tmp_path / "geofences.geojson"
    output.write_text(
        json.dumps({"type": "FeatureCollection", "features": features}),
        encoding="utf-8",
    )
    zones, _document = load_geofences(output)
    return zones


def test_overpass_geofence_feature_loads_as_a_keep_out_zone(tmp_path: Path) -> None:
    """A class C control zone must survive the round trip to the estimator.

    The fetcher used to label every class C and D zone `caution`, a kind
    `GeofenceKind` has never had, so the file it wrote for the airspace its own
    query selects could not be loaded at all.
    """
    feature = fetch_geofences._way_to_feature(_overpass_airspace_way("C"))
    assert feature is not None

    zones = _load_written_geofences([feature], tmp_path)

    assert len(zones) == 1
    assert zones[0].kind is GeofenceKind.FORBIDDEN
    assert zones[0].id == "osm-way-12345"


@pytest.mark.parametrize("icao_class", ["A", "B", "C", "D", "R", "P"])
def test_every_queried_airspace_class_maps_to_a_loadable_kind(
    icao_class: str, tmp_path: Path
) -> None:
    """The Overpass query selects A, B, C, D, R and P; all six must load."""
    feature = fetch_geofences._way_to_feature(_overpass_airspace_way(icao_class))
    assert feature is not None
    assert feature["properties"]["kind"] == GeofenceKind.FORBIDDEN.value

    assert len(_load_written_geofences([feature], tmp_path)) == 1


def test_overpass_query_asks_for_the_classes_needing_a_clearance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A and B were absent from the query, so nothing downstream saw them.

    A mapping that accepts a class is worthless if the query never asks for it:
    `^(C|D|R|P)$` meant an Overpass fetch over the busiest airspace there is
    returned nothing, and the file still looked complete.
    """
    captured: dict[str, object] = {}

    class _Response:
        @staticmethod
        def json() -> dict[str, object]:
            return {"elements": []}

    def _post_with_retry(url: str, **kwargs: object) -> _Response:
        data = kwargs.get("data")
        assert isinstance(data, dict)
        captured["query"] = data["data"]
        return _Response()

    monkeypatch.setattr(_overpass, "post_with_retry", _post_with_retry)
    # The module guards on its own `requests` import, which the scripts extra
    # supplies and the default CI job does not install. Every other test here
    # patches it for the same reason; without this the test fails on the guard
    # rather than exercising the query.
    monkeypatch.setattr(fetch_geofences, "requests", object())

    fetch_geofences._overpass_elements(46.9, 47.2, 8.1, 8.4)

    query = captured["query"]
    assert isinstance(query, str)
    assert '"icao:class"~"^(A|B|C|D|R|P)$"' in query
    # And the bbox stays Overpass's own (south,west,north,east) order.
    assert "(46.9,8.1,47.2,8.4)" in query


@pytest.mark.parametrize(
    ("icao_class", "expected_label"),
    [(0, "A"), (1, "B")],
)
def test_openaip_class_a_and_b_are_keep_outs(
    icao_class: int, expected_label: str, tmp_path: Path
) -> None:
    """Class A and B need an ATC clearance an uncoordinated flight lacks.

    Exactly the argument the keep-out list already made for C and D: Class A
    "only under an ATC clearance received prior to entering the airspace"
    (14 CFR 91.135(a)), Class B only after "an ATC clearance from the ATC
    facility having jurisdiction" (14 CFR 91.131(a)(1)), and for a small UAS
    specifically, prior ATC authorization in Class B (14 CFR 107.41). openAIP
    codes them `icaoClass` 0 and 1
    (https://api.core.openaip.net/api/schemas/response/airspace/airspace-schema.json).
    Omitting them wrote no forbidden zone at all for a route through the
    surface-to-10,000 ft Class B around a major airport.
    """
    feature = fetch_geofences._openaip_feature(
        _openaip_core_item(icao_class=icao_class, name=f"Class {expected_label}")
    )

    assert feature is not None
    assert feature["properties"]["kind"] == GeofenceKind.FORBIDDEN.value
    assert feature["properties"]["airspace_class"] == expected_label
    zones = _load_written_geofences([feature], tmp_path)
    assert len(zones) == 1
    assert zones[0].kind is GeofenceKind.FORBIDDEN


@pytest.mark.parametrize("source", ["openaip", "overpass"])
def test_keep_out_policy_metadata_names_every_class_written(source: str) -> None:
    """The shipped provenance has to match what the fetch actually keeps out.

    A policy block listing C and D beside a file that now also holds A and B —
    or the reverse — is the kind of drift an auditor reads and believes.
    """
    args = SimpleNamespace(
        source=source, lat_min=46.9, lat_max=47.2, lon_min=8.1, lon_max=8.4
    )

    metadata = fetch_geofences._geofence_metadata(args, endpoint="https://example.test")

    policy = metadata["keep_out_policy"]
    assert isinstance(policy, list)
    assert {"A", "B", "C", "D"} <= set(policy)
    assert "E" not in policy and "G" not in policy
    # The absent class an operator would otherwise assume is covered.
    assert "Class E" in str(metadata["coverage_caveat"])


def test_geofence_feature_preserves_the_source_airspace_class(tmp_path: Path) -> None:
    """Mapping C and D onto `forbidden` must not erase what the zone was.

    A prohibited area and a class D control zone are both keep-outs for an
    uncoordinated BVLOS flight, but an operator reviewing the file still needs
    to see which one it is.
    """
    feature = fetch_geofences._way_to_feature(_overpass_airspace_way("D"))

    assert feature is not None
    assert feature["properties"]["airspace_class"] == "D"
    zones = _load_written_geofences([feature], tmp_path)
    assert zones[0].airspace_class == "D"


def test_overpass_geofence_skips_airspace_that_is_not_a_keep_out() -> None:
    """Uncontrolled airspace must never be written as a forbidden zone."""
    assert fetch_geofences._way_to_feature(_overpass_airspace_way("G")) is None


def test_openaip_geofence_feature_loads_as_a_keep_out_zone(tmp_path: Path) -> None:
    feature = fetch_geofences._openaip_feature(
        {
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [[node["lon"], node["lat"]] for node in _CTR_RING]
                    + [[_CTR_RING[0]["lon"], _CTR_RING[0]["lat"]]]
                ],
            },
            "properties": {
                "_id": "custom-test-id",
                "icaoClass": "C",
                "name": "Test CTR",
            },
        }
    )
    assert feature is not None
    assert feature["properties"]["airspace_class"] == "C"

    zones = _load_written_geofences([feature], tmp_path)

    assert len(zones) == 1
    assert zones[0].kind is GeofenceKind.FORBIDDEN
    assert zones[0].id == "openaip-custom-test-id"


def test_openaip_geofence_skips_airspace_that_is_not_a_keep_out() -> None:
    """The OpenAIP query is not class-filtered, so the mapping must filter."""
    assert (
        fetch_geofences._openaip_feature(
            {
                "geometry": {"type": "Polygon", "coordinates": []},
                "properties": {"icaoClass": "G", "name": "Open country"},
            }
        )
        is None
    )


def test_no_fetched_geofence_kind_is_rejected_by_the_loader(tmp_path: Path) -> None:
    """Every kind the fetcher can emit must be a real `GeofenceKind` member."""
    elements = [
        _overpass_airspace_way(icao_class)
        for icao_class in ("C", "D", "R", "P", "E", "G", "")
    ]
    features = [
        feature
        for element in elements
        if (feature := fetch_geofences._way_to_feature(element)) is not None
    ]

    try:
        zones = _load_written_geofences(features, tmp_path)
    except GeofenceLoadError as exc:  # pragma: no cover - regression guard
        pytest.fail(f"fetcher wrote a geofence the loader rejects: {exc}")

    assert len(zones) == 4


def test_geofences_refuses_to_write_empty_airspace_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    output = tmp_path / "geofences.geojson"
    monkeypatch.setattr(fetch_geofences, "requests", object())
    monkeypatch.setattr(
        fetch_geofences, "_overpass_elements", lambda *args, **kwargs: []
    )
    monkeypatch.setattr(
        sys, "argv", ["fetch-geofences", "0", "1", "0", "1", "--output", str(output)]
    )

    with pytest.raises(SystemExit) as exc_info:
        fetch_geofences.main()

    message = str(exc_info.value.code)
    assert "relation-based" in message
    assert "--source openaip" in message
    assert not output.exists()


def test_geofences_allow_empty_writes_empty_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    output = tmp_path / "geofences.geojson"
    monkeypatch.setattr(fetch_geofences, "requests", object())
    monkeypatch.setattr(
        fetch_geofences, "_overpass_elements", lambda *args, **kwargs: []
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fetch-geofences",
            "0",
            "1",
            "0",
            "1",
            "--allow-empty",
            "--output",
            str(output),
        ],
    )

    fetch_geofences.main()

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["type"] == "FeatureCollection"
    assert payload["features"] == []
    # Even an empty airspace file has to say when and where it came from.
    assert payload["metadata"]["source"] == "OpenStreetMap via Overpass"
    assert payload["metadata"]["fetched_at"].endswith("Z")


def test_obstacles_base_altitude_flag_is_required(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["fetch-obstacles", "0", "1", "0", "1"])

    with pytest.raises(SystemExit) as exc_info:
        fetch_obstacles.main()

    assert exc_info.value.code == 2
    assert "--base-altitude-amsl-m" in capsys.readouterr().err


def test_terrain_void_policy_interpolates_instead_of_aborting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A single SRTM void aborted the whole fetch and left nothing behind."""

    class _Voids:
        def get_elevation(self, lat: float, lon: float):
            # One hole in the middle of otherwise good coverage.
            if abs(lat - 52.001) < 1e-9 and abs(lon - 4.001) < 1e-9:
                return None
            return 100.0

    monkeypatch.setattr(fetch_terrain, "srtm", SimpleNamespace(get_data=_Voids))

    with pytest.raises(ValueError, match="SRTM coverage missing"):
        fetch_terrain._sample_grid(52.0, 52.002, 4.0, 4.002, 0.001)

    _lats, _lons, rows, voids = fetch_terrain._sample_grid(
        52.0, 52.002, 4.0, 4.002, 0.001, void_policy="interpolate"
    )

    values = [value for row in rows for value in row]
    assert all(value == 100.0 for value in values)
    # A void must never be written as sea level.
    assert 0.0 not in values
    # ...and the fabricated cell has to leave a trace the artefact can carry.
    assert voids == 1


class _OpenAipResponse:
    """Stub of the JSON response the openAIP Core API returns."""

    def __init__(self, payload: object, status_code: int = 200) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> object:
        return self._payload


def _openaip_requests(
    pages: list[object], captured: dict[str, object] | None = None
) -> object:
    class _Requests:
        @staticmethod
        def get(url: str, **kwargs: object) -> _OpenAipResponse:
            params = kwargs.get("params")
            assert isinstance(params, dict)
            if captured is not None:
                captured.setdefault("urls", []).append(url)  # type: ignore[union-attr]
                captured.setdefault("params", []).append(dict(params))  # type: ignore[union-attr]
                captured["headers"] = kwargs.get("headers")
            page = int(params.get("page", 1))
            return _OpenAipResponse(pages[page - 1])

    return _Requests()


def _openaip_core_item(
    *,
    icao_class: int,
    airspace_type: int = 4,
    name: str = "Test zone",
) -> dict[str, object]:
    """One `items` entry in the shape the Core API documents.

    Flat, not a GeoJSON Feature: geometry sits beside integer-coded `type` and
    `icaoClass`. Transcribed from
    https://api.core.openaip.net/api/schemas/response/airspace/airspace-schema.json
    """
    return {
        "_id": "60085dd4268e90000eb327ce",
        "name": name,
        "type": airspace_type,
        "icaoClass": icao_class,
        "lowerLimit": {"value": 0, "unit": 1, "referenceDatum": 0},
        "upperLimit": {"value": 2500, "unit": 1, "referenceDatum": 1},
        "geometry": {
            "type": "Polygon",
            "coordinates": [
                [[node["lon"], node["lat"]] for node in _CTR_RING]
                + [[_CTR_RING[0]["lon"], _CTR_RING[0]["lat"]]]
            ],
        },
    }


def test_openaip_endpoint_is_the_host_that_resolves() -> None:
    """api.openaip.net has no DNS record; the live service is the Core API.

    Verified: socket.gethostbyname('api.openaip.net') raises "No address
    associated with hostname", while api.core.openaip.net resolves and answers
    403 without a key. The Core API's own OpenAPI document names
    https://api.core.openaip.net/api as its only production server.
    """
    assert fetch_geofences._OPENAIP_URL.startswith("https://api.core.openaip.net/")


def test_openaip_core_items_envelope_yields_loadable_keep_out_zones(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The Core API answers with `items`, not GeoJSON `features`.

    Reading `features` off that envelope returned zero airspace for every
    bounding box on earth, and the script then steered the operator at
    --allow-empty and an empty airspace file.
    """
    page = {
        "page": 1,
        "limit": 1000,
        "totalCount": 1,
        "totalPages": 1,
        "items": [_openaip_core_item(icao_class=3, name="Test CTR")],
    }
    monkeypatch.setattr(fetch_geofences, "requests", _openaip_requests([page]))

    features = fetch_geofences._openaip_features(46.9, 47.2, 8.1, 8.4, "key")

    assert len(features) == 1
    zones = _load_written_geofences(features, tmp_path)
    assert len(zones) == 1
    assert zones[0].kind is GeofenceKind.FORBIDDEN
    assert zones[0].id == "openaip-60085dd4268e90000eb327ce"
    assert zones[0].floor_m is None
    assert zones[0].ceiling_m is None
    assert zones[0].metadata["airspace_class_source_scope"] == {
        "vertical_scope_resolved": False,
        "time_scope_resolved": False,
        "lower_limit": {"value": 0, "unit": 1, "referenceDatum": 0},
        "upper_limit": {"value": 2500, "unit": 1, "referenceDatum": 1},
    }


def _lapsed_window_item() -> dict[str, object]:
    """A restricted area whose openAIP activation window closed months ago."""
    item = _openaip_core_item(icao_class=8, airspace_type=1, name="LS-R Restricted")
    item["activeFrom"] = "2026-01-01T00:00:00Z"
    item["activeUntil"] = "2026-01-02T00:00:00Z"
    return item


def test_openaip_time_window_never_disarms_a_keep_out(tmp_path: Path) -> None:
    """A lapsed source window must not delete the zone from conflict checks.

    `active_from`/`active_until` are binding: `zone_active_for_interval` drops
    a zone whose window misses the flight, so copying openAIP's `activeFrom`/
    `activeUntil` into them let a restricted area silently stop blocking the
    route — while the very same feature recorded `time_scope_resolved: false`
    and the SORA layer, reading one file, kept treating the scope as
    unresolved. Two subsystems, one file, opposite conclusions, and the
    disagreement failed open. It fails closed now.
    """
    feature = fetch_geofences._openaip_feature(_lapsed_window_item())
    assert feature is not None

    zones = _load_written_geofences([feature], tmp_path)

    assert len(zones) == 1
    zone = zones[0]
    assert zone.active_from is None
    assert zone.active_until is None
    assert zone.recurrence is None
    # Seven months after the window closed, the keep-out still keeps out.
    assert (
        zone_active_for_interval(
            zone,
            departure_time=datetime(2026, 7, 28, 10, 0, tzinfo=UTC),
            elapsed_start_s=0.0,
            elapsed_end_s=600.0,
        )
        is True
    )
    # And the window is not lost: it is recorded where nothing binds it.
    scope = zone.metadata["airspace_class_source_scope"]
    assert isinstance(scope, dict)
    assert scope["time_scope_resolved"] is False
    assert scope["source_time_window"] == {
        "active_from": "2026-01-01T00:00:00Z",
        "active_until": "2026-01-02T00:00:00Z",
    }


def test_overpass_time_window_never_disarms_a_keep_out(tmp_path: Path) -> None:
    """The OSM path carried the same binding fields and the same failure."""
    element = _overpass_airspace_way("R")
    tags = element["tags"]
    assert isinstance(tags, dict)
    tags["active_from"] = "2026-01-01T00:00:00Z"
    tags["active_until"] = "2026-01-02T00:00:00Z"
    tags["recurrence"] = "daily"

    feature = fetch_geofences._way_to_feature(element)
    assert feature is not None
    zones = _load_written_geofences([feature], tmp_path)

    zone = zones[0]
    assert zone.active_from is None
    assert zone.active_until is None
    assert zone.recurrence is None
    scope = zone.metadata["airspace_class_source_scope"]
    assert isinstance(scope, dict)
    assert scope["time_scope_resolved"] is False
    assert scope["source_time_window"]["recurrence"] == "daily"


@pytest.mark.parametrize(
    ("icao_class", "airspace_type", "expected_label"),
    [
        (2, 4, "C"),  # class C control zone
        (3, 4, "D"),  # class D control zone
        (8, 1, "RESTRICTED"),
        (8, 2, "DANGER"),
        (8, 3, "PROHIBITED"),
    ],
)
def test_openaip_integer_enums_decode_to_keep_out_labels(
    icao_class: int, airspace_type: int, expected_label: str
) -> None:
    """openAIP codes class and type as integers, not names.

    Comparing the raw integer against a set of strings never matched, so a
    corrected host on its own would still have written zero keep-out zones.
    """
    feature = fetch_geofences._openaip_feature(
        _openaip_core_item(icao_class=icao_class, airspace_type=airspace_type)
    )

    assert feature is not None
    assert feature["properties"]["kind"] == GeofenceKind.FORBIDDEN.value
    assert feature["properties"]["airspace_class"] == expected_label


@pytest.mark.parametrize(
    ("icao_class", "airspace_type"),
    [(6, 4), (4, 7), (6, 21)],  # class G CTR, class E TMA, class G gliding sector
)
def test_openaip_integer_enums_skip_airspace_that_is_not_a_keep_out(
    icao_class: int, airspace_type: int
) -> None:
    assert (
        fetch_geofences._openaip_feature(
            _openaip_core_item(icao_class=icao_class, airspace_type=airspace_type)
        )
        is None
    )


def test_openaip_pagination_walks_every_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading page 1 only would drop airspace without saying so."""
    captured: dict[str, object] = {}
    pages: list[object] = [
        {
            "page": 1,
            "limit": 1000,
            "totalCount": 3,
            "totalPages": 3,
            "nextPage": 2,
            "items": [_openaip_core_item(icao_class=2, name="one")],
        },
        {
            "page": 2,
            "limit": 1000,
            "totalCount": 3,
            "totalPages": 3,
            "nextPage": 3,
            "items": [_openaip_core_item(icao_class=2, name="two")],
        },
        {
            "page": 3,
            "limit": 1000,
            "totalCount": 3,
            "totalPages": 3,
            "items": [_openaip_core_item(icao_class=2, name="three")],
        },
    ]
    monkeypatch.setattr(fetch_geofences, "requests", _openaip_requests(pages, captured))

    features = fetch_geofences._openaip_features(46.9, 47.2, 8.1, 8.4, "key")

    assert [feature["properties"]["name"] for feature in features] == [
        "one",
        "two",
        "three",
    ]
    assert [params["page"] for params in captured["params"]] == [1, 2, 3]
    headers = captured["headers"]
    assert isinstance(headers, dict)
    assert headers["x-openaip-api-key"] == "key"


def test_openaip_bbox_is_sent_as_minx_miny_maxx_maxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing asserted the query's bbox, so a lat/lon swap stayed green.

    The Core API documents the parameter as "a comma separated list of lat/lon
    values … defined as 'minx,miny,maxx,maxy'", with the example
    `7.803258324701744,48.94584024337291,10.583009555132634,49.77589256829904`
    — longitude first (https://api.core.openaip.net/api/system/specs/v1/schema.json,
    components.parameters.bbox). Swapping the pair fetches airspace for a
    different place on earth and still writes a plausible-looking file.
    """
    captured: dict[str, object] = {}
    page = {"page": 1, "totalPages": 1, "items": []}
    monkeypatch.setattr(fetch_geofences, "requests", _openaip_requests([page], captured))

    fetch_geofences._openaip_features(46.9, 47.2, 8.1, 8.4, "key")

    params = captured["params"]
    assert isinstance(params, list)
    assert params[0]["bbox"] == "8.1,46.9,8.4,47.2"


def test_openaip_full_page_without_pagination_fields_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full page and no cursor could be a silent truncation; say so."""
    page = {
        "items": [
            _openaip_core_item(icao_class=2)
            for _ in range(fetch_geofences._OPENAIP_PAGE_LIMIT)
        ]
    }
    monkeypatch.setattr(fetch_geofences, "requests", _openaip_requests([page]))

    with pytest.raises(fetch_geofences.OpenAipError, match="truncated"):
        fetch_geofences._openaip_features(46.9, 47.2, 8.1, 8.4, "key")


def test_openaip_unknown_envelope_is_not_read_as_empty_airspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fetch_geofences, "requests", _openaip_requests([{"data": []}]))

    with pytest.raises(fetch_geofences.OpenAipError, match="neither"):
        fetch_geofences._openaip_features(46.9, 47.2, 8.1, 8.4, "key")


def test_openaip_geojson_features_envelope_still_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both response shapes are handled, so a proxy or export keeps working."""
    ring = [[node["lon"], node["lat"]] for node in _CTR_RING]
    page = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Polygon", "coordinates": [ring + [ring[0]]]},
                "properties": {"icaoClass": "C", "name": "Legacy CTR"},
            }
        ],
    }
    monkeypatch.setattr(fetch_geofences, "requests", _openaip_requests([page]))

    features = fetch_geofences._openaip_features(46.9, 47.2, 8.1, 8.4, "key")

    assert len(features) == 1
    assert features[0]["properties"]["airspace_class"] == "C"


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, "API key"), (403, "API key"), (400, "bbox"), (429, "rate limit")],
)
def test_openaip_error_statuses_are_actionable(
    status: int, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Requests:
        @staticmethod
        def get(url: str, **kwargs: object) -> _OpenAipResponse:
            return _OpenAipResponse({"message": "no"}, status_code=status)

    monkeypatch.setattr(fetch_geofences, "requests", _Requests())

    with pytest.raises(fetch_geofences.OpenAipError, match=expected):
        fetch_geofences._openaip_features(46.9, 47.2, 8.1, 8.4, "key")


def test_openaip_api_key_can_come_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output = tmp_path / "geofences.geojson"
    monkeypatch.setenv(fetch_geofences._OPENAIP_KEY_ENV, "env-key")
    monkeypatch.setattr(fetch_geofences, "requests", object())
    captured: dict[str, object] = {}

    def _features(*args: object, **kwargs: object) -> list[dict[str, object]]:
        captured["api_key"] = args[4]
        return []

    monkeypatch.setattr(fetch_geofences, "_openaip_features", _features)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fetch-geofences",
            "46.9",
            "47.2",
            "8.1",
            "8.4",
            "--source",
            "openaip",
            "--allow-empty",
            "--output",
            str(output),
        ],
    )

    fetch_geofences.main()

    assert captured["api_key"] == "env-key"


def test_openaip_without_a_key_names_both_ways_to_supply_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(fetch_geofences._OPENAIP_KEY_ENV, raising=False)
    monkeypatch.setattr(fetch_geofences, "requests", object())
    monkeypatch.setattr(
        sys,
        "argv",
        ["fetch-geofences", "0", "1", "0", "1", "--source", "openaip"],
    )

    with pytest.raises(SystemExit) as exc_info:
        fetch_geofences.main()

    message = str(exc_info.value.code)
    assert "--api-key" in message
    assert fetch_geofences._OPENAIP_KEY_ENV in message


def test_openaip_geofences_are_not_attributed_to_openstreetmap(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """openAIP is CC BY-NC 4.0, not ODbL.

    print_attribution(OPENSTREETMAP) ran unconditionally, outside both source
    branches, so an operator fetching the highest-stakes data in the tool was
    told the wrong licence and never shown openAIP's own distribution terms.
    """
    output = tmp_path / "geofences.geojson"
    monkeypatch.setattr(fetch_geofences, "requests", object())
    monkeypatch.setattr(
        fetch_geofences, "_openaip_features", lambda *args, **kwargs: []
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fetch-geofences",
            "46.9",
            "47.2",
            "8.1",
            "8.4",
            "--source",
            "openaip",
            "--api-key",
            "key",
            "--allow-empty",
            "--output",
            str(output),
        ],
    )

    fetch_geofences.main()

    stderr = capsys.readouterr().err
    assert "CC BY-NC 4.0" in stderr
    assert "paid/commercial applications" in stderr
    assert "ODbL" not in stderr
    assert "OpenStreetMap" not in stderr
    metadata = json.loads(output.read_text(encoding="utf-8"))["metadata"]
    assert metadata["source"] == "openAIP"
    assert metadata["licence"] == "CC-BY-NC-4.0"


def test_overpass_geofences_keep_the_openstreetmap_attribution(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    output = tmp_path / "geofences.geojson"
    monkeypatch.setattr(fetch_geofences, "requests", object())
    monkeypatch.setattr(
        fetch_geofences, "_overpass_elements", lambda *args, **kwargs: []
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fetch-geofences",
            "0",
            "1",
            "0",
            "1",
            "--allow-empty",
            "--output",
            str(output),
        ],
    )

    fetch_geofences.main()

    stderr = capsys.readouterr().err
    assert "ODbL" in stderr
    assert "CC BY-NC" not in stderr


def test_overpass_server_error_reaches_callers_as_an_overpass_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503 used to escape as requests.exceptions.HTTPError.

    `raise_for_status()` sat outside the try block, and every caller catches
    only OverpassError, so a routine 502/503 printed a traceback instead of the
    `Error: ...` line these scripts emit everywhere else.
    """

    class _Requests:
        @staticmethod
        def post(url: str, **kwargs: object) -> _OverpassResponse:
            return _OverpassResponse(status_code=503)

    monkeypatch.setattr(_overpass.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(_overpass, "requests", _Requests())

    with pytest.raises(_overpass.OverpassError, match="HTTP 503"):
        _overpass.post_with_retry(
            "https://overpass.test/api", data={}, headers={}, timeout=1
        )


@pytest.mark.parametrize(
    ("module", "query"),
    [
        (
            fetch_geofences,
            lambda url: fetch_geofences._overpass_elements(0.0, 1.0, 0.0, 1.0, url=url),
        ),
        (
            fetch_landing_zones,
            lambda url: fetch_landing_zones._query(0.0, 1.0, 0.0, 1.0, url=url),
        ),
        (
            fetch_obstacles,
            lambda url: fetch_obstacles._query_overpass(
                lat_min=0.0, lat_max=1.0, lon_min=0.0, lon_max=1.0, url=url
            ),
        ),
    ],
)
def test_overpass_endpoint_can_be_overridden_per_call(
    module: ModuleType,
    query: Callable[[str], list[dict[str, object]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The public instance discourages this use; self-hosting must not need a fork."""
    captured: dict[str, object] = {}

    def _post_with_retry(url: str, **kwargs: object) -> _OverpassResponse:
        captured["url"] = url
        return _OverpassResponse()

    monkeypatch.setattr(module, "requests", object())
    monkeypatch.setattr(_overpass, "post_with_retry", _post_with_retry)

    query("https://overpass.internal/api/interpreter")

    assert captured["url"] == "https://overpass.internal/api/interpreter"


def test_overpass_endpoint_can_be_overridden_by_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_overpass.ENDPOINT_ENV_VAR, "https://overpass.internal/api")

    assert _overpass.default_endpoint() == "https://overpass.internal/api"

    monkeypatch.delenv(_overpass.ENDPOINT_ENV_VAR)

    assert _overpass.default_endpoint() == _overpass.DEFAULT_URL


def test_wind_api_key_routes_to_the_commercial_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The free API forbids commercial use; a paying operator needs the other host."""
    captured: dict[str, object] = {}

    class _Response:
        @staticmethod
        def raise_for_status() -> None:
            return None

        @staticmethod
        def json() -> dict[str, object]:
            return _wind_payload()

    class _Requests:
        @staticmethod
        def get(url: str, **kwargs: object) -> _Response:
            captured["url"] = url
            captured["params"] = kwargs["params"]
            return _Response()

    monkeypatch.setattr(fetch_wind, "requests", _Requests())
    fetch_wind._fetch([(52.0, 4.0)], date.today(), api_key="secret")

    assert captured["url"] == fetch_wind._CUSTOMER_FORECAST_URL
    params = captured["params"]
    assert isinstance(params, dict)
    assert params["apikey"] == "secret"

    fetch_wind._fetch([(52.0, 4.0)], date.today())

    assert captured["url"] == fetch_wind._FORECAST_URL
    params = captured["params"]
    assert isinstance(params, dict)
    assert "apikey" not in params


def test_past_wind_with_a_key_uses_the_customer_historical_endpoint() -> None:
    yesterday = date.today() - timedelta(days=1)

    assert (
        fetch_wind._forecast_url(yesterday, api_key="secret")
        == fetch_wind._CUSTOMER_HISTORICAL_FORECAST_URL
    )
    assert (
        fetch_wind._forecast_url(yesterday, api_key=None)
        == fetch_wind._HISTORICAL_FORECAST_URL
    )


def test_wind_grid_records_when_it_was_fetched_and_what_it_covers() -> None:
    """A 2025 forecast used to read exactly like this morning's."""
    grid = _build_box(_wind_box(), 3, 4)

    metadata = grid["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["fetched_at"].endswith("Z")
    assert metadata["source"] == "Open-Meteo"
    assert metadata["valid_from"] == "2026-01-01T03:00:00Z"
    # Four samples at 03,04,05,06 cover through the last instant on the strict
    # provider time axis, not through an invented 07:00 interval.
    assert metadata["valid_until"] == "2026-01-01T06:00:00Z"
    assert metadata["api_tier"] == fetch_wind._FREE_TIER
    # Fields the estimator and the docs already rely on must survive.
    assert metadata["source_elevation_amsl_m"] == 100.0
    assert metadata["source_elevation_amsl_m_semantics"].startswith(
        "arithmetic mean for summary"
    )
    assert metadata["vertical_reference"] == "AMSL"
    assert metadata["bbox"] == {
        "lat_min": 52.0,
        "lat_max": 52.1,
        "lon_min": 4.0,
        "lon_max": 4.1,
    }
    assert metadata["step_deg"] == 0.1
    assert metadata["step_deg_semantics"].startswith("requested sampling")
    assert metadata["model_selection"] == fetch_wind._MODEL_SELECTION
    assert metadata["cell_selection"] == "nearest"
    assert metadata["source_grid_cell_centres"] == [
        [52.0, 4.0],
        [52.0, 4.1],
        [52.1, 4.0],
        [52.1, 4.1],
    ]
    assert metadata["source_grid_cell_order"] == (
        "row-major over axes.lat then axes.lon"
    )
    assert metadata["model_cells_distinct_semantics"].endswith(
        "not a native resolution or model-cell size"
    )


def test_wind_grid_records_the_commercial_tier_when_a_key_is_used() -> None:
    grid = _build_box(
        _wind_box(),
        3,
        4,
        api_tier=fetch_wind._COMMERCIAL_TIER,
        source_url=fetch_wind._CUSTOMER_HISTORICAL_FORECAST_URL,
    )

    metadata = grid["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["api_tier"] == fetch_wind._COMMERCIAL_TIER
    assert metadata["source_url"] == fetch_wind._CUSTOMER_HISTORICAL_FORECAST_URL


def _load_wind_grid(grid: dict[str, object], tmp_path: Path):
    import yaml

    from bvlos_sim.adapters.assets.wind_grid import load_wind_grid

    path = tmp_path / "wind_grid.yaml"
    path.write_text(yaml.safe_dump(grid), encoding="utf-8")
    provider, _document = load_wind_grid(path)
    return provider


def test_single_point_wind_grid_still_loads_as_a_constant_field(
    tmp_path: Path,
) -> None:
    """The old behaviour stays available, and stays labelled as what it is."""
    grid = fetch_wind._build_grid(
        [_wind_payload()], _WIND_LATS, _WIND_LONS, 3, 4, single_point=True
    )

    metadata = grid["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["spatial_model"] == "single-point constant field"
    assert metadata["source_point"] == {"lat": 52.05, "lon": 4.05}
    # A single sample is still applied over the whole requested box, not a
    # 0.22 m one, so it can at least satisfy the coverage check.
    axes = grid["axes"]
    assert isinstance(axes, dict)
    assert axes["lat"] == _WIND_LATS
    assert axes["lon"] == _WIND_LONS

    assert _load_wind_grid(grid, tmp_path).provider_id == "constant_field_grid"


def test_sampled_wind_grid_reports_a_spatiotemporal_provider_without_claiming_resolution(
    tmp_path: Path,
) -> None:
    """The point of the bbox fetch: the estimator must stop calling it constant.

    `SpatiotemporalWindProvider` downgrades anything whose `spatial_model`
    starts with `single-point`, so a grid built from four distinct model cells
    has to be labelled in a way that does not trip that prefix.
    """
    grid = _build_box(_wind_box(), 3, 4)

    metadata = grid["metadata"]
    assert isinstance(metadata, dict)
    spatial_model = metadata["spatial_model"]
    assert isinstance(spatial_model, str)
    assert spatial_model.startswith("Open-Meteo best_match sampled grid")
    assert "requested 0.1-degree sampling lattice" in spatial_model
    assert "2x2 points" in spatial_model
    assert "not the native model resolution" in spatial_model
    assert metadata["model_cells_distinct"] == 4
    assert metadata["sampled_points"] == 4

    assert _load_wind_grid(grid, tmp_path).provider_id == "spatiotemporal_grid"


def test_each_grid_cell_carries_its_own_location_sample() -> None:
    """`_build_grid` used to copy one sampled pair into all four corners.

    Four locations were never fetched, so this is the defect and not merely a
    labelling one: a grid spanning the mission area whose cells are all the
    same vector interpolates to that vector everywhere.
    """
    payloads = [
        _wind_payload(lat=52.0, lon=4.0, speed=1.0, direction=270.0),
        _wind_payload(lat=52.0, lon=4.1, speed=2.0, direction=270.0),
        _wind_payload(lat=52.1, lon=4.0, speed=3.0, direction=270.0),
        _wind_payload(lat=52.1, lon=4.1, speed=4.0, direction=270.0),
    ]

    grid = _build_box(payloads, 0, 2)

    values = grid["values"]
    assert isinstance(values, list)
    # values[time][altitude][ilat][ilon]; wind FROM 270 is +east.
    first_slice = values[0][0]
    assert first_slice == [[[1.0, 0.0], [2.0, 0.0]], [[3.0, 0.0], [4.0, 0.0]]]


def test_grid_points_flatten_row_major_to_match_the_values_layout() -> None:
    assert fetch_wind._grid_points([52.0, 52.1], [4.0, 4.1]) == [
        (52.0, 4.0),
        (52.0, 4.1),
        (52.1, 4.0),
        (52.1, 4.1),
    ]


def test_wind_step_must_divide_the_requested_bounds() -> None:
    """Same contract as fetch_terrain: a short axis is missing coverage."""
    assert fetch_wind._axis(52.0, 52.3, 0.1) == [52.0, 52.1, 52.2, 52.3]
    with pytest.raises(ValueError, match="divide"):
        fetch_wind._axis(52.0, 52.25, 0.1)


class _WindResponse:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> object:
        return self._payload


def _wind_requests(
    responder: Callable[[dict[str, object]], object],
    captured: list[dict[str, object]] | None = None,
) -> object:
    class _Requests:
        @staticmethod
        def get(url: str, **kwargs: object) -> _WindResponse:
            params = kwargs["params"]
            assert isinstance(params, dict)
            if captured is not None:
                captured.append(dict(params))
            result = responder(params)
            if isinstance(result, _WindResponse):
                return result
            return _WindResponse(result)

    return _Requests()


def test_fetch_sends_comma_joined_coordinates_and_reads_a_list_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One request for the whole box, and the root is a list, not an object.

    Open-Meteo switches the JSON root to a list as soon as more than one
    coordinate is asked for; the previous `isinstance(payload, dict)` guard
    rejected exactly the response this fetcher now depends on.
    """
    captured: list[dict[str, object]] = []
    points = fetch_wind._grid_points(_WIND_LATS, _WIND_LONS)
    monkeypatch.setattr(
        fetch_wind,
        "requests",
        _wind_requests(lambda params: _wind_box(), captured),
    )

    locations = fetch_wind._fetch(points, date(2026, 6, 1))

    assert len(captured) == 1
    assert captured[0]["latitude"] == "52.000000,52.000000,52.100000,52.100000"
    assert captured[0]["longitude"] == "4.000000,4.100000,4.000000,4.100000"
    assert captured[0]["cell_selection"] == "nearest"
    assert captured[0]["timezone"] == "GMT"
    assert len(locations) == 4


def test_fetch_batches_large_boxes_and_keeps_request_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A box past the URI limit is split, not truncated and not refused."""
    points = [(52.0 + index * 0.01, 4.0) for index in range(250)]
    captured: list[dict[str, object]] = []

    def _respond(params: dict[str, object]) -> object:
        latitudes = str(params["latitude"]).split(",")
        return [
            _wind_payload(lat=float(value), lon=4.0, speed=float(value))
            for value in latitudes
        ]

    monkeypatch.setattr(fetch_wind, "requests", _wind_requests(_respond, captured))

    locations = fetch_wind._fetch(points, date(2026, 6, 1))

    assert len(locations) == 250
    assert [len(str(params["latitude"]).split(",")) for params in captured] == [
        100,
        100,
        50,
    ]
    assert [location["latitude"] for location in locations] == [
        round(lat, 6) for lat, _lon in points
    ]


def test_fetch_refuses_a_batch_that_comes_back_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A response holding fewer locations is an error, never a smaller grid."""
    monkeypatch.setattr(
        fetch_wind,
        "requests",
        _wind_requests(lambda params: _wind_box()[:3]),
    )

    with pytest.raises(ValueError, match="3 location\\(s\\) for 4"):
        fetch_wind._fetch(
            fetch_wind._grid_points(_WIND_LATS, _WIND_LONS), date(2026, 6, 1)
        )


def test_fetch_places_locations_by_location_id_not_arrival_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If an endpoint supplies identifiers, use them without requiring id 0."""
    shuffled = [
        dict(_wind_payload(lat=52.1, lon=4.1, speed=4.0), location_id=3),
        _wind_payload(lat=52.0, lon=4.0, speed=1.0),
        dict(_wind_payload(lat=52.1, lon=4.0, speed=3.0), location_id=2),
        dict(_wind_payload(lat=52.0, lon=4.1, speed=2.0), location_id=1),
    ]
    monkeypatch.setattr(fetch_wind, "requests", _wind_requests(lambda params: shuffled))

    locations = fetch_wind._fetch(
        fetch_wind._grid_points(_WIND_LATS, _WIND_LONS), date(2026, 6, 1)
    )

    assert [location["latitude"] for location in locations] == [52.0, 52.0, 52.1, 52.1]
    assert [location["longitude"] for location in locations] == [4.0, 4.1, 4.0, 4.1]


def test_fetch_rejects_a_malformed_location_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = [
        _wind_payload(lat=52.0, lon=4.0),
        dict(_wind_payload(lat=52.1, lon=4.1), location_id="1"),
    ]
    monkeypatch.setattr(fetch_wind, "requests", _wind_requests(lambda params: payload))

    with pytest.raises(ValueError, match="location_id must be an integer"):
        fetch_wind._fetch([(52.0, 4.0), (52.1, 4.1)], date(2026, 6, 1))


def test_wind_rate_limit_is_reported_as_an_actionable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """429 is the expected free-tier failure: each coordinate is billed."""
    monkeypatch.setattr(
        fetch_wind,
        "requests",
        _wind_requests(
            lambda params: _WindResponse(
                {"error": True, "reason": "Minutely API request limit exceeded"},
                status_code=429,
            )
        ),
    )

    with pytest.raises(ValueError, match="429") as exc_info:
        fetch_wind._fetch([(52.0, 4.0)], date(2026, 6, 1))

    message = str(exc_info.value)
    assert "600 calls per minute" in message
    assert "--api-key" in message
    assert "Minutely API request limit exceeded" in message


def test_wind_api_error_reason_survives_the_http_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        fetch_wind,
        "requests",
        _wind_requests(
            lambda params: _WindResponse(
                {"error": True, "reason": "latitude and longitude length mismatch"},
                status_code=400,
            )
        ),
    )

    with pytest.raises(ValueError, match="latitude and longitude length mismatch"):
        fetch_wind._fetch([(52.0, 4.0)], date(2026, 6, 1))


def test_wind_grid_point_limits_are_checked_before_network_or_cartesian_product() -> (
    None
):
    with pytest.raises(ValueError, match="wind axis.*authoring limit"):
        fetch_wind._axis(0.0, 1.0, 1e-9)
    with pytest.raises(ValueError, match="above the free API"):
        fetch_wind._validate_grid_point_count(601, 1, api_key=None)
    with pytest.raises(ValueError, match="authoring limit"):
        fetch_wind._validate_grid_point_count(101, 100, api_key="paid")


def test_oversampled_box_is_labelled_a_constant_field_not_a_resolved_grid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Sampling an 11 km model at 1 km spacing manufactures nothing.

    Open-Meteo echoes the model cell it answered from, so four points that all
    land in one cell are detectable — and that grid is a constant field however
    many rows its axes have.
    """
    payloads = [_wind_payload(lat=52.05, lon=4.05) for _ in range(4)]

    grid = fetch_wind._build_grid(
        payloads, _WIND_LATS, _WIND_LONS, 0, 4, step_deg=0.001
    )

    metadata = grid["metadata"]
    assert isinstance(metadata, dict)
    spatial_model = metadata["spatial_model"]
    assert isinstance(spatial_model, str)
    assert spatial_model.startswith("single-point constant field")
    assert metadata["model_cells_distinct"] == 1
    assert "single Open-Meteo source grid cell" in capsys.readouterr().err

    assert _load_wind_grid(grid, tmp_path).provider_id == "constant_field_grid"


def test_one_source_cell_with_downscaled_variation_is_not_called_constant(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A duplicate source centre does not prove identical returned values."""
    payloads = [
        _wind_payload(lat=52.05, lon=4.05, speed=speed)
        for speed in (1.0, 2.0, 3.0, 4.0)
    ]

    grid = _build_box(payloads, 0, 4)

    metadata = grid["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["model_cells_distinct"] == 1
    spatial_model = metadata["spatial_model"]
    assert isinstance(spatial_model, str)
    assert spatial_model.startswith("Open-Meteo best_match sampled grid")
    assert "not the native model resolution" in spatial_model
    assert "returned vectors vary" in capsys.readouterr().err
    assert _load_wind_grid(grid, tmp_path).provider_id == "spatiotemporal_grid"


def test_wind_grid_rejects_missing_source_cell_provenance() -> None:
    payloads = _wind_box()
    del payloads[2]["longitude"]

    with pytest.raises(ValueError, match="only one source-cell coordinate"):
        _build_box(payloads, 0, 4)


def test_partly_oversampled_box_warns_and_records_the_duplicate_cells(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Three source cells behind four samples stays spatial — but says so."""
    payloads = [
        _wind_payload(lat=52.0, lon=4.0),
        _wind_payload(lat=52.0, lon=4.0),  # snapped onto its neighbour's cell
        _wind_payload(lat=52.1, lon=4.0),
        _wind_payload(lat=52.1, lon=4.1),
    ]

    grid = _build_box(payloads, 0, 4)

    metadata = grid["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["model_cells_distinct"] == 3
    assert metadata["sampled_points"] == 4
    spatial_model = metadata["spatial_model"]
    assert isinstance(spatial_model, str)
    assert spatial_model.startswith("Open-Meteo best_match sampled grid")
    assert "not the native model resolution" in spatial_model
    stderr = capsys.readouterr().err
    assert "1 of 4 sampled points repeat" in stderr


def test_wind_grid_rejects_relief_with_no_common_amsl_interval() -> None:
    """A shared axis cannot represent disjoint per-location AGL profiles."""
    payloads = [
        _wind_payload(lat=52.0, lon=4.0, elevation=440.0),
        _wind_payload(lat=52.0, lon=4.1, elevation=640.0),
        _wind_payload(lat=52.1, lon=4.0, elevation=1240.0),
        _wind_payload(lat=52.1, lon=4.1, elevation=1640.0),
    ]

    with pytest.raises(ValueError, match="no common AMSL interval") as exc_info:
        _build_box(payloads, 0, 4)

    assert "surface elevation spans 1200 m" in str(exc_info.value)
    assert "will not vertically extrapolate" in str(exc_info.value)


def test_wind_grid_rejects_a_common_amsl_band_too_thin_to_use() -> None:
    """A non-empty interval is not automatically a usable one.

    Rejecting only `upper - lower <= 1e-6` let 169.999 m of relief write a
    1 mm-tall altitude axis: `[179.999, 180.0]`. That grid loads, reports
    success and gets listed in the `assets:` block, but its ceiling is
    min(elevation)+180 by construction, so over the 169.999 m corner of its own
    box a query at 30, 60 or 120 m AGL raises WindCoverageUnavailable. Both
    ends of the band also interpolate the same pair of source levels, so it is
    a constant field wearing a profile's label.
    """
    payloads = [
        _wind_payload(lat=52.0, lon=4.0, elevation=0.0),
        _wind_payload(lat=52.0, lon=4.1, elevation=56.0),
        _wind_payload(lat=52.1, lon=4.0, elevation=113.0),
        _wind_payload(lat=52.1, lon=4.1, elevation=169.999),
    ]

    with pytest.raises(ValueError, match="0.001 m of common AMSL interval"):
        _build_box(payloads, 0, 4)


def test_wind_grid_accepts_a_band_at_the_floor() -> None:
    """The floor is a floor, not a ban on modest relief.

    160 m of relief leaves exactly `_MIN_COMMON_ALTITUDE_BAND_M`, which is the
    lowest level Open-Meteo publishes (10 m AGL) and so the finest vertical
    granularity the source has.
    """
    spread = 180.0 - fetch_wind._ALTITUDES_M[0] - fetch_wind._MIN_COMMON_ALTITUDE_BAND_M
    payloads = [
        _wind_payload(lat=52.0, lon=4.0, elevation=0.0),
        _wind_payload(lat=52.0, lon=4.1, elevation=spread / 3.0),
        _wind_payload(lat=52.1, lon=4.0, elevation=2.0 * spread / 3.0),
        _wind_payload(lat=52.1, lon=4.1, elevation=spread),
    ]

    grid = _build_box(payloads, 0, 4)

    axes = grid["axes"]
    assert isinstance(axes, dict)
    altitudes = axes["altitude_m"]
    assert isinstance(altitudes, list)
    assert altitudes[-1] - altitudes[0] == pytest.approx(
        fetch_wind._MIN_COMMON_ALTITUDE_BAND_M
    )


@pytest.mark.parametrize(
    ("flag", "kwargs"),
    [("--single-point", {}), ("--wind-single-point", {"single_point_flag": "--wind-single-point"})],
)
def test_relief_refusal_names_the_flag_of_the_calling_command(
    flag: str, kwargs: dict[str, object]
) -> None:
    """`fetch_all` has no `--single-point`; it has `--wind-single-point`.

    The refusal names a remedy, so it has to name a flag the operator's own
    command accepts. `fetch_all` printing "use --single-point" handed them an
    argparse error.
    """
    payloads = [
        _wind_payload(lat=52.0, lon=4.0, elevation=0.0),
        _wind_payload(lat=52.0, lon=4.1, elevation=200.0),
        _wind_payload(lat=52.1, lon=4.0, elevation=400.0),
        _wind_payload(lat=52.1, lon=4.1, elevation=600.0),
    ]

    with pytest.raises(ValueError) as exc_info:
        _build_box(payloads, 0, 4, **kwargs)

    message = str(exc_info.value)
    assert f"use {flag} only as an explicit" in message


def test_wind_grid_regrids_agl_profiles_to_a_common_amsl_axis() -> None:
    """Every cell on one altitude plane must describe the same AMSL height."""
    payloads = [
        _wind_payload(lat=lat, lon=lon, elevation=elevation)
        for (lat, lon), elevation in zip(
            fetch_wind._grid_points(_WIND_LATS, _WIND_LONS),
            (100.0, 120.0, 140.0, 160.0),
            strict=True,
        )
    ]
    for payload in payloads:
        hourly = payload["hourly"]
        assert isinstance(hourly, dict)
        for altitude_m in fetch_wind._ALTITUDES_M:
            hourly[f"wind_speed_{altitude_m}m"] = [altitude_m / 10.0] * 24

    grid = _build_box(payloads, 0, 4)

    axes = grid["axes"]
    assert isinstance(axes, dict)
    # Intersection of [elevation+10, elevation+180] for every point, with
    # mean-elevation source levels retained inside it.
    assert axes["altitude_m"] == [170.0, 210.0, 250.0, 280.0]
    first_plane = grid["values"][0][0]
    # At 170 m AMSL, point 0 samples 70 m AGL (interpolated to 7 m/s), while
    # point 3 samples 10 m AGL (1 m/s). The values share AMSL, not AGL.
    assert first_plane[0][0] == [7.0, 0.0]
    assert first_plane[1][1] == [1.0, 0.0]
    metadata = grid["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["source_altitude_levels_agl_m"] == [10, 80, 120, 180]
    assert metadata["common_altitude_range_amsl_m"] == {
        "min": 170.0,
        "max": 280.0,
    }
    assert metadata["vertical_model"].endswith("no vertical extrapolation")


def test_fetched_grid_answers_inside_the_box_it_declares(tmp_path: Path) -> None:
    """The whole point of the change, checked against the estimator's own rule.

    The 2e-6 degree grid this script used to write covered no real route, so
    every mission query raised `WindCoverageUnavailable`. A box-shaped grid
    answers inside its extent and still fails closed outside it.
    """
    from bvlos_sim.estimator.environment.wind import WindCoverageUnavailable

    provider = _load_wind_grid(_build_box(_wind_box(), 0, 4), tmp_path)

    wind = provider.wind_at(
        lat=52.05, lon=4.05, altitude_amsl_m=180.0, elapsed_time_s=1800.0
    )
    assert math.isclose(wind.wind_east_mps, 5.0, abs_tol=1e-9)

    with pytest.raises(WindCoverageUnavailable):
        provider.wind_at(lat=52.5, lon=4.05, altitude_amsl_m=180.0, elapsed_time_s=0.0)


def test_wind_cli_writes_a_box_shaped_grid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """End to end through main(), with the network stubbed out."""
    output = tmp_path / "wind_grid.yaml"

    def _respond(params: dict[str, object]) -> object:
        pairs = list(
            zip(
                str(params["latitude"]).split(","),
                str(params["longitude"]).split(","),
                strict=True,
            )
        )
        return [_wind_payload(lat=float(lat), lon=float(lon)) for lat, lon in pairs]

    monkeypatch.setattr(fetch_wind, "requests", _wind_requests(_respond))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fetch-wind",
            "52.0",
            "52.2",
            "4.0",
            "4.2",
            "0.1",
            "--date",
            "2026-01-01",
            "--output",
            str(output),
        ],
    )

    fetch_wind.main()

    import yaml

    grid = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert grid["axes"]["lat"] == [52.0, 52.1, 52.2]
    assert grid["axes"]["lon"] == [4.0, 4.1, 4.2]
    assert len(grid["values"][0][0]) == 3
    assert len(grid["values"][0][0][0]) == 3
    assert grid["metadata"]["spatial_model"].startswith(
        "Open-Meteo best_match sampled grid"
    )
    assert grid["metadata"]["source_url"] == fetch_wind._HISTORICAL_FORECAST_URL


def test_wind_cli_single_point_mode_keeps_the_old_field_honestly_labelled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output = tmp_path / "wind_grid.yaml"
    captured: list[dict[str, object]] = []
    monkeypatch.setattr(
        fetch_wind,
        "requests",
        _wind_requests(lambda params: _wind_payload(), captured),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fetch-wind",
            "52.0",
            "52.2",
            "4.0",
            "4.2",
            "--single-point",
            "--date",
            "2026-01-01",
            "--output",
            str(output),
        ],
    )

    fetch_wind.main()

    # One coordinate, at the centre of the box.
    assert captured[0]["latitude"] == "52.100000"
    assert captured[0]["longitude"] == "4.100000"
    import yaml

    grid = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert grid["axes"]["lat"] == [52.0, 52.2]
    assert grid["metadata"]["spatial_model"] == "single-point constant field"


@pytest.mark.parametrize(
    ("argv_tail", "expected"),
    [
        (["52.2", "52.0", "4.0", "4.2", "0.1"], "lat_min must be less than lat_max"),
        (["52.0", "52.2", "4.2", "4.0", "0.1"], "lon_min must be less than lon_max"),
        (["52.0", "52.2", "4.0", "4.2", "-1"], "step_deg must be positive"),
        (["52.0", "92.0", "4.0", "4.2", "0.1"], "latitude bounds"),
        (["52.0", "52.2", "4.0", "184.0", "0.1"], "longitude bounds"),
        (["52.0", "52.2", "4.0", "4.2", "0.001"], "authoring limit"),
        (["52.0", "52.25", "4.0", "4.2", "0.1"], "divide the requested bounds"),
    ],
)
def test_wind_cli_rejects_unusable_boxes(
    argv_tail: list[str],
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid geometry and unbounded point products fail before the network."""
    monkeypatch.setattr(fetch_wind, "requests", object())
    monkeypatch.setattr(sys, "argv", ["fetch-wind", *argv_tail])

    with pytest.raises(SystemExit) as exc_info:
        fetch_wind.main()

    assert expected in str(exc_info.value.code)


def test_fetch_all_asks_for_the_bounding_box_not_the_centre_point(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """fetch_all already computes a bbox for terrain; wind now shares it.

    A centre point produced a grid the estimator refuses to answer from over
    the very area fetch_all just downloaded terrain and landing zones for.
    """
    captured: dict[str, object] = {}

    def _fetch(points: object, *args: object, **kwargs: object) -> list[object]:
        captured["points"] = points
        assert isinstance(points, list)
        return [{} for _ in points]

    def _build(
        payloads: object, lats: object, lons: object, *args: object, **kwargs: object
    ) -> dict[str, object]:
        captured["lats"] = lats
        captured["lons"] = lons
        captured["step_deg"] = kwargs.get("step_deg")
        captured["source_url"] = kwargs.get("source_url")
        captured["single_point"] = kwargs.get("single_point")
        return {"axes": {"time_s": [0, 3600]}, "values": [], "metadata": {}}

    _stub_fetch_all(monkeypatch, terrain_fails=False)
    monkeypatch.setattr(fetch_all, "_fetch_wind", _fetch)
    monkeypatch.setattr(fetch_all, "_build_wind_grid", _build)
    monkeypatch.setattr(
        sys,
        "argv",
        ["fetch-all", "47.05", "8.30", "--output-dir", str(tmp_path)],
    )

    fetch_all.main()

    assert captured["lats"] == [46.9, 47.0, 47.1, 47.2]
    assert captured["lons"] == [8.15, 8.25, 8.35, 8.45]
    assert captured["step_deg"] == fetch_wind._DEFAULT_STEP_DEG
    assert captured["source_url"] == fetch_wind._FORECAST_URL
    assert captured["single_point"] is False
    points = captured["points"]
    assert isinstance(points, list)
    assert len(points) == 16
    assert points[0] == (46.9, 8.15)
    assert points[-1] == (47.2, 8.45)


def test_fetch_all_single_point_mode_is_explicit_and_keeps_bbox_axes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, object] = {}

    def _fetch(points: object, *args: object, **kwargs: object) -> list[object]:
        captured["points"] = points
        return [{}]

    def _build(
        payloads: object, lats: object, lons: object, *args: object, **kwargs: object
    ) -> dict[str, object]:
        captured["lats"] = lats
        captured["lons"] = lons
        captured["single_point"] = kwargs.get("single_point")
        return {"axes": {"time_s": [0, 3600]}, "values": [], "metadata": {}}

    _stub_fetch_all(monkeypatch, terrain_fails=False)
    monkeypatch.setattr(fetch_all, "_fetch_wind", _fetch)
    monkeypatch.setattr(fetch_all, "_build_wind_grid", _build)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fetch-all",
            "47.05",
            "8.30",
            "--wind-single-point",
            "--output-dir",
            str(tmp_path),
        ],
    )

    fetch_all.main()

    assert captured["points"] == [(47.05, 8.3)]
    assert captured["lats"] == [46.9, 47.0, 47.1, 47.2]
    assert captured["lons"] == [8.15, 8.25, 8.35, 8.45]
    assert captured["single_point"] is True


def test_fetch_all_grows_the_wind_box_rather_than_trimming_it() -> None:
    """A step that does not divide the box must widen it, never shorten it.

    Trimming would leave the far edge of the mission outside wind coverage,
    which the estimator reports as WIND_COVERAGE_MISSING.
    """
    assert fetch_all._grown_bound(46.9, 47.2, 0.1) == 47.2
    assert fetch_all._grown_bound(46.9, 47.04, 0.1) == 47.1
    assert fetch_all._grown_bound(46.9, 46.91, 0.1) == 47.0


def test_terrain_metadata_records_the_synthesised_cells() -> None:
    """--void-policy interpolate writes fabricated elevations; the file must say so."""
    metadata = fetch_terrain.terrain_metadata(
        lat_min=46.9,
        lat_max=47.2,
        lon_min=8.15,
        lon_max=8.45,
        step_deg=0.01,
        void_policy="interpolate",
        void_cells_filled=49,
        cell_count=961,
    )

    assert metadata["void_policy"] == "interpolate"
    assert metadata["void_cells_filled"] == 49
    assert metadata["cell_count"] == 961
    assert metadata["source"] == "NASA SRTM via srtm.py"
    assert metadata["fetched_at"].endswith("Z")


def test_stamped_terrain_grid_still_loads_through_the_real_adapter(
    tmp_path: Path,
) -> None:
    import yaml

    from bvlos_sim.adapters.assets.terrain_grid import load_terrain_grid

    grid = {
        "origin_lat": 52.0,
        "origin_lon": 4.0,
        "step_lat_deg": 0.01,
        "step_lon_deg": 0.01,
        "elevations_m": [[1.0, 2.0], [3.0, 4.0]],
        "metadata": fetch_terrain.terrain_metadata(
            lat_min=52.0,
            lat_max=52.01,
            lon_min=4.0,
            lon_max=4.01,
            step_deg=0.01,
            void_policy="fail",
            void_cells_filled=0,
            cell_count=4,
        ),
    }
    path = tmp_path / "terrain.yaml"
    path.write_text(yaml.safe_dump(grid), encoding="utf-8")

    provider, _document = load_terrain_grid(path)

    assert provider is not None


def test_terrain_grid_without_metadata_still_loads(tmp_path: Path) -> None:
    """Assets fetched before the stamp existed must keep working."""
    import yaml

    from bvlos_sim.adapters.assets.terrain_grid import load_terrain_grid

    path = tmp_path / "terrain.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "origin_lat": 52.0,
                "origin_lon": 4.0,
                "step_lat_deg": 0.01,
                "step_lon_deg": 0.01,
                "elevations_m": [[1.0, 2.0], [3.0, 4.0]],
            }
        ),
        encoding="utf-8",
    )

    provider, _document = load_terrain_grid(path)

    assert provider is not None


_TERRAIN_YAML = """
origin_lat: 46.9
origin_lon: 8.15
step_lat_deg: 0.1
step_lon_deg: 0.1
elevations_m:
  - [440.0, 440.0]
  - [440.0, 1500.0]
"""


def _mast_element(lat: float, lon: float) -> dict[str, object]:
    return {
        "type": "node",
        "id": 1,
        "lat": lat,
        "lon": lon,
        "tags": {"man_made": "mast", "height": "30"},
    }


def test_obstacle_heights_follow_the_terrain_when_a_grid_is_supplied(
    tmp_path: Path,
) -> None:
    """One scalar base over 1632 m of relief buries ridge-top obstacles.

    A 30 m mast on a 1500 m ridge fetched with the 440 m valley base was
    written at 470 m AMSL — 1060 m below its real top — and a clearance check
    then declared a route clear of it.
    """
    terrain_file = tmp_path / "terrain.yaml"
    terrain_file.write_text(_TERRAIN_YAML, encoding="utf-8")
    terrain = fetch_obstacles._load_terrain_grid(terrain_file)
    ridge = _mast_element(lat=47.0, lon=8.25)

    scalar_only = fetch_obstacles._BaseAltitudes(scalar_m=440.0, terrain=None)
    with_terrain = fetch_obstacles._BaseAltitudes(scalar_m=440.0, terrain=terrain)

    scalar_feature = fetch_obstacles._features(
        [ridge],
        default_height_m=30.0,
        default_radius_m=10.0,
        default_uncertainty_m=10.0,
        base_altitudes=scalar_only,
    )[0]
    terrain_feature = fetch_obstacles._features(
        [ridge],
        default_height_m=30.0,
        default_radius_m=10.0,
        default_uncertainty_m=10.0,
        base_altitudes=with_terrain,
    )[0]

    assert scalar_feature["properties"]["height_m"] == 470.0
    assert terrain_feature["properties"]["height_m"] == 1530.0
    assert terrain_feature["properties"]["base_altitude_source"] == "terrain_grid"
    assert scalar_feature["properties"]["base_altitude_source"] == (
        "scalar_base_altitude"
    )
    assert terrain.relief_m == 1060.0


def test_obstacle_ele_tag_still_wins_over_every_other_base(tmp_path: Path) -> None:
    terrain_file = tmp_path / "terrain.yaml"
    terrain_file.write_text(_TERRAIN_YAML, encoding="utf-8")
    element = _mast_element(lat=47.0, lon=8.25)
    tags = element["tags"]
    assert isinstance(tags, dict)
    tags["ele"] = "1477"

    features = fetch_obstacles._features(
        [element],
        default_height_m=30.0,
        default_radius_m=10.0,
        default_uncertainty_m=10.0,
        base_altitudes=fetch_obstacles._BaseAltitudes(
            scalar_m=440.0,
            terrain=fetch_obstacles._load_terrain_grid(terrain_file),
        ),
    )

    assert features[0]["properties"]["height_m"] == 1507.0
    assert features[0]["properties"]["base_altitude_source"] == "osm_ele"


def test_obstacles_outside_the_terrain_grid_fall_back_and_are_counted(
    tmp_path: Path,
) -> None:
    terrain_file = tmp_path / "terrain.yaml"
    terrain_file.write_text(_TERRAIN_YAML, encoding="utf-8")
    base_altitudes = fetch_obstacles._BaseAltitudes(
        scalar_m=440.0, terrain=fetch_obstacles._load_terrain_grid(terrain_file)
    )

    fetch_obstacles._features(
        [_mast_element(lat=10.0, lon=10.0)],
        default_height_m=30.0,
        default_radius_m=10.0,
        default_uncertainty_m=10.0,
        base_altitudes=base_altitudes,
    )

    assert base_altitudes.counts["scalar_base_altitude"] == 1


def test_scalar_base_altitude_warns_loudly_when_no_terrain_is_supplied() -> None:
    """The mechanism was documented; the hazard was not, and nothing warned."""
    base_altitudes = fetch_obstacles._BaseAltitudes(scalar_m=440.0, terrain=None)
    fetch_obstacles._features(
        [_mast_element(lat=47.0, lon=8.25)],
        default_height_m=30.0,
        default_radius_m=10.0,
        default_uncertainty_m=10.0,
        base_altitudes=base_altitudes,
    )

    messages = fetch_obstacles._base_altitude_warnings(
        base_altitudes, scalar_m=440.0, terrain=None
    )

    assert len(messages) == 1
    assert "--terrain-file" in messages[0]
    assert "1 obstacle(s)" in messages[0]


def test_high_relief_terrain_grid_warns_about_the_remaining_scalar_bases(
    tmp_path: Path,
) -> None:
    terrain_file = tmp_path / "terrain.yaml"
    terrain_file.write_text(_TERRAIN_YAML, encoding="utf-8")
    terrain = fetch_obstacles._load_terrain_grid(terrain_file)
    base_altitudes = fetch_obstacles._BaseAltitudes(scalar_m=440.0, terrain=terrain)
    fetch_obstacles._features(
        [_mast_element(lat=10.0, lon=10.0)],
        default_height_m=30.0,
        default_radius_m=10.0,
        default_uncertainty_m=10.0,
        base_altitudes=base_altitudes,
    )

    messages = fetch_obstacles._base_altitude_warnings(
        base_altitudes, scalar_m=440.0, terrain=terrain
    )

    assert any("1060 m of relief" in message for message in messages)


def test_stamped_obstacles_still_load_through_the_real_adapter(
    tmp_path: Path,
) -> None:
    from bvlos_sim.adapters.assets.obstacle_geojson import load_obstacles

    features = fetch_obstacles._features(
        [_mast_element(lat=47.0, lon=8.25)],
        default_height_m=30.0,
        default_radius_m=10.0,
        default_uncertainty_m=10.0,
        base_altitudes=fetch_obstacles._BaseAltitudes(scalar_m=440.0, terrain=None),
    )
    path = tmp_path / "obstacles.geojson"
    path.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "metadata": {"fetched_at": "2026-07-26T00:00:00Z"},
                "features": features,
            }
        ),
        encoding="utf-8",
    )

    provider, _document = load_obstacles(path)

    assert provider is not None


def _stub_fetch_all(
    monkeypatch: pytest.MonkeyPatch,
    *,
    terrain_fails: bool,
    terrain_error: Exception | None = None,
    elevations: Sequence[float] | None = None,
) -> None:
    """Cut the network out of `fetch_all`, and nothing else.

    `_build_wind_grid` used to be replaced with the constant
    `{"axes": {"time_s": [0, 3600]}, "values": []}`, which is not a loadable
    wind grid: the tests could then assert `wind_grid_file:` was advertised
    without anything ever checking the advertised file was valid — the exact
    class of bug the FAILED summary exists to prevent. Only `_fetch_wind` is
    stubbed now, with real Open-Meteo response shapes, so the genuine builder,
    the genuine YAML and the estimator's own loader all run.
    """
    monkeypatch.setattr(fetch_all, "_requests", object())
    monkeypatch.setattr(fetch_all, "_srtm", object())
    monkeypatch.setattr(fetch_all, "_query_lz", lambda *args, **kwargs: [])

    def _fetch_wind(
        points: Sequence[tuple[float, float]], *args: object, **kwargs: object
    ) -> list[dict[str, object]]:
        heights = list(elevations) if elevations else [100.0]
        return [
            _wind_payload(
                hours=48, lat=lat, lon=lon, elevation=heights[index % len(heights)]
            )
            for index, (lat, lon) in enumerate(points)
        ]

    monkeypatch.setattr(fetch_all, "_fetch_wind", _fetch_wind)

    def _sample_grid(*args: object, **kwargs: object):
        if terrain_error is not None:
            raise terrain_error
        if terrain_fails:
            raise ValueError(
                "SRTM has no coverage north of 60.0 degrees latitude; "
                "requested lat_max=61.15"
            )
        return [46.9, 47.0], [8.15, 8.25], [[1.0, 2.0], [3.0, 4.0]], 0

    monkeypatch.setattr(fetch_all, "_sample_grid", _sample_grid)


def test_fetch_all_does_not_advertise_terrain_it_never_wrote(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """`terrain_file:` was printed whenever srtm.py merely imported.

    Planting a stale file at the output path and fetching north of SRTM's 60°
    limit printed a warning that scrolls past under the progress lines, then
    emitted `assets:\\n  terrain_file: terrain.yaml` while the file still held
    the previous run's content.
    """
    stale = tmp_path / "terrain.yaml"
    stale.write_text("origin_lat: 0.0\n", encoding="utf-8")
    _stub_fetch_all(monkeypatch, terrain_fails=True)
    monkeypatch.setattr(
        sys,
        "argv",
        ["fetch-all", "61.0", "8.30", "--output-dir", str(tmp_path)],
    )

    fetch_all.main()

    stdout = capsys.readouterr().out
    assert "terrain_file:" not in stdout
    assert "wind_grid_file:" in stdout
    assert "landing_zones_file:" in stdout
    # The failure is repeated after the block, where it cannot scroll past.
    assert "FAILED (1 of 3 assets" in stdout
    assert "SRTM has no coverage" in stdout
    # And the stale file is untouched, not silently re-advertised.
    assert stale.read_text(encoding="utf-8") == "origin_lat: 0.0\n"


def test_fetch_all_lists_terrain_when_it_was_actually_written(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Every path in the `assets:` block must load in the estimator.

    Asserting only that a key was printed is what let a stub that produced an
    unloadable wind grid keep this test green: `assets:` is a paste-ready
    instruction, so "advertised" has to mean "loads".
    """
    _stub_fetch_all(monkeypatch, terrain_fails=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["fetch-all", "47.05", "8.30", "--output-dir", str(tmp_path)],
    )

    fetch_all.main()

    stdout = capsys.readouterr().out
    assert "terrain_file:" in stdout
    assert "wind_grid_file:" in stdout
    assert "FAILED" not in stdout
    written = (tmp_path / "terrain.yaml").read_text(encoding="utf-8")
    assert "fetched_at" in written
    terrain_provider, _terrain_doc = load_terrain_grid(tmp_path / "terrain.yaml")
    assert terrain_provider is not None
    wind_provider, _wind_doc = load_wind_grid(tmp_path / "wind_grid.yaml")
    # Not just loadable: it answers inside the box it was fetched for.
    assert wind_provider.wind_at(47.05, 8.30, 150.0, 0.0) is not None
    landing_zones = json.loads(
        (tmp_path / "landing_zones.geojson").read_text(encoding="utf-8")
    )
    assert landing_zones["metadata"]["source"] == "OpenStreetMap via Overpass"


def test_fetch_all_summarises_the_exception_srtm_actually_raises(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """srtm.py signals a failed tile download with a bare `Exception`.

    `raise Exception('Cannot retrieve %s' % url)` and `raise Exception(
    'Connection to %s failed (timeout)' % url)` — srtm/data.py. Catching only
    (RuntimeError, ValueError) meant a flaky mirror, the single most likely
    terrain failure there is, aborted the whole run with a traceback: no
    `assets:` block, no FAILED list, and wind and landing zones never
    attempted. The tests stubbed a ValueError, so they never saw the real type.
    """
    _stub_fetch_all(
        monkeypatch,
        terrain_fails=True,
        terrain_error=Exception(
            "Cannot retrieve https://example.invalid/N47E008.hgt.zip"
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["fetch-all", "47.05", "8.30", "--output-dir", str(tmp_path)],
    )

    fetch_all.main()

    stdout = capsys.readouterr().out
    assert "terrain_file:" not in stdout
    assert "FAILED (1 of 3 assets" in stdout
    assert "Cannot retrieve" in stdout
    # The point of the summary: the other two assets still got fetched.
    assert "wind_grid_file:" in stdout
    assert "landing_zones_file:" in stdout
    assert (tmp_path / "wind_grid.yaml").exists()


@pytest.mark.parametrize("departure_time", ["14:30", "14", "25:00", "", "noon"])
def test_fetch_all_rejects_a_departure_time_it_cannot_honour(
    departure_time: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`14:30` was accepted and used as 14:00, and the provenance said so.

    The written grid stamps `valid_from: ...T14:00:00Z` and `time_s = 0` means
    that instant, while the operator's mission says `departure_time: 14:30`:
    every sample up to 59 minutes stale, and the asset contradicting the
    mission it was fetched for. `fetch_wind.py` rejected the same value.
    """
    _stub_fetch_all(monkeypatch, terrain_fails=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fetch-all",
            "47.05",
            "8.30",
            "--departure-time",
            departure_time,
            "--output-dir",
            str(tmp_path),
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        fetch_all.main()

    assert "expected an exact UTC hour as HH:00" in str(exc_info.value.code)
    assert not (tmp_path / "wind_grid.yaml").exists()


@pytest.mark.parametrize(
    ("value", "expected"),
    [("00:00", 0), ("14:00", 14), ("23:00", 23), ("14:30", None), ("24:00", None)],
)
def test_both_wind_entrypoints_agree_on_what_a_departure_time_is(
    value: str, expected: int | None
) -> None:
    """Two parsers is how they drifted; they must answer identically.

    `fetch_all.py` cannot be compared by identity — it imports its siblings as
    top-level modules off `sys.path`, so `fetch_all._departure_hour` and
    `fetch_wind.departure_hour` are different objects for the same source.
    Behaviour is what has to match, on the accepted values and the rejected
    ones.
    """
    parsers = (fetch_all._departure_hour, fetch_wind.departure_hour)
    if expected is None:
        for parse in parsers:
            with pytest.raises(ValueError, match="exact UTC hour as HH:00"):
                parse(value)
        return
    assert [parse(value) for parse in parsers] == [expected, expected]


def test_fetch_all_relief_failure_names_a_flag_fetch_all_accepts(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The remedy has to be a flag of the command that printed it.

    `fetch_all.py 47.05 8.30` at the default radius fails the wind fetch over
    that terrain (central Switzerland, ~1,560 m of relief), and the message
    told the operator to "use --single-point" — which only `fetch_wind.py` has,
    so `fetch_all --single-point` is an argparse error.
    """
    _stub_fetch_all(
        monkeypatch,
        terrain_fails=False,
        elevations=[400.0 + 50.0 * index for index in range(16)],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["fetch-all", "47.05", "8.30", "--output-dir", str(tmp_path)],
    )

    fetch_all.main()

    stdout = capsys.readouterr().out
    assert "FAILED (1 of 3 assets" in stdout
    assert "--wind-single-point" in stdout
    assert "use --single-point" not in stdout
    # And the flag it names is really this command's.
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fetch-all",
            "47.05",
            "8.30",
            fetch_all._WIND_SINGLE_POINT_FLAG,
            "--output-dir",
            str(tmp_path),
        ],
    )
    fetch_all.main()
    assert (tmp_path / "wind_grid.yaml").exists()
