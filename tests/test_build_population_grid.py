"""build_population_grid.py must emit loader-accepted population-grid.v2."""

from pathlib import Path

import pytest
import yaml

from bvlos_sim.adapters.assets.population_grid import (
    PopulationGridLoadError,
    load_population_grid,
)
from bvlos_sim.estimator.environment.population import grid_cell_extent_m
from bvlos_sim.scripts import build_population_grid


_METADATA_ARGS = [
    "--source",
    "Authority-approved conservative population map",
    "--population-year",
    "2026",
    "--native-resolution-m",
    "100",
    "--authority-assessment-reference",
    "POP-2026-014",
    "--valid-from",
    "2026-01-01T00:00:00Z",
    "--valid-until",
    "2026-12-31T23:59:59Z",
    "--transient-population-assessment-reference",
    "EVENTS-2026-008",
    "--assemblies-present",
    "false",
]


def _write_yaml(path: Path, payload: dict) -> None:
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def _run(argv: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["build_population_grid.py", *argv])
    build_population_grid.main()


def _asc(path: Path) -> Path:
    path.write_text(
        "\n".join(
            [
                "ncols 4",
                "nrows 4",
                "xllcorner 4.0",
                "yllcorner 52.0",
                "cellsize 0.005",
                "NODATA_value -9999",
                "10 20 30 40",
                "50 900 70 80",
                "90 100 110 120",
                "130 140 150 160",
            ]
        ),
        encoding="utf-8",
    )
    return path


def test_asc_max_pooling_and_loader_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _asc(tmp_path / "population.asc")
    output = tmp_path / "grid.yaml"
    _run(
        [
            "52.0",
            "52.02",
            "4.0",
            "4.02",
            "--step-deg",
            "0.01",
            "--input",
            str(source),
            "--output",
            str(output),
            *_METADATA_ARGS,
        ],
        monkeypatch,
    )

    provider, document = load_population_grid(output)
    assert document.path == output
    # ESRI row 2 holds 900 at the grid's north-west quadrant; max pooling
    # must surface it in the corresponding output cell.
    text = output.read_text(encoding="utf-8")
    assert "900.0" in text
    assert "value_semantics: conservative_cell_maximum" in text
    assert provider is not None


def test_csv_input_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each CSV sample must land on its own node and come back out unchanged.

    This test used to write four densities, build the grid, reload it, and
    assert nothing at all - it passed for any output the loader accepted,
    including one with the rows or columns transposed.
    """
    source = tmp_path / "population.csv"
    source.write_text(
        "lat,lon,density\n"
        "52.0,4.0,12\n52.0,4.005,44\n52.0,4.01,5\n"
        "52.005,4.0,7\n52.005,4.005,3\n52.005,4.01,9\n"
        "52.01,4.0,2\n52.01,4.005,8\n52.01,4.01,6\n",
        encoding="utf-8",
    )
    output = tmp_path / "grid.yaml"
    _run(
        [
            "52.0",
            "52.01",
            "4.0",
            "4.01",
            "--step-deg",
            "0.005",
            "--input",
            str(source),
            "--output",
            str(output),
            *_METADATA_ARGS,
        ],
        monkeypatch,
    )

    document = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert document["origin_lat"] == 52.0
    assert document["origin_lon"] == 4.0
    assert document["step_lat_deg"] == 0.005
    assert document["step_lon_deg"] == 0.005
    # Row index grows with latitude, column index with longitude.
    assert document["density_ppl_km2"] == [
        [12.0, 44.0, 5.0],
        [7.0, 3.0, 9.0],
        [2.0, 8.0, 6.0],
    ]

    provider, loaded = load_population_grid(output)

    assert loaded.path == output
    # The loaded provider carries the evidence, so it reads a position as the
    # conservative maximum of the four surrounding nodes rather than
    # interpolating.
    assert provider.density_at(52.0, 4.0) == 44.0
    assert provider.density_at(51.99, 4.002) is None


def test_built_grid_covers_the_whole_requested_extent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The builder wrote bin edges under a header the loader reads as nodes.

    ``origin_lat`` was set to ``lat_min`` while samples were binned by the
    floor of their offset, so cell [0][0] held the bin *starting* at lat_min
    while GridPopulationProvider reads origin_lat as that cell's *position*.
    A grid requested for [52.0, 52.01] at step 0.005 came back with two rows
    spanning [52.0, 52.005]: half the requested latitude span was silently
    outside coverage. Ground risk fails closed on uncovered ground
    (POPULATION_COVERAGE_MISSING), so the operator saw an unexplained refusal
    over terrain they had just built evidence for.
    """

    source = tmp_path / "population.csv"
    rows = ["lat,lon,density"]
    for i in range(21):
        for j in range(21):
            rows.append(f"{52.0 + 0.0005 * i},{4.0 + 0.0005 * j},{10.0 + i}")
    source.write_text("\n".join(rows) + "\n", encoding="utf-8")
    output = tmp_path / "grid.yaml"
    _run(
        [
            "52.0",
            "52.01",
            "4.0",
            "4.01",
            "--step-deg",
            "0.005",
            "--input",
            str(source),
            "--output",
            str(output),
            *_METADATA_ARGS,
        ],
        monkeypatch,
    )

    document = yaml.safe_load(output.read_text(encoding="utf-8"))
    # Three nodes per axis at 52.000 / 52.005 / 52.010, not two bins.
    assert len(document["density_ppl_km2"]) == 3
    assert len(document["density_ppl_km2"][0]) == 3

    provider, _ = load_population_grid(output)

    for lat in (52.0, 52.0025, 52.005, 52.0075, 52.01):
        for lon in (4.0, 4.0025, 4.005, 4.0075, 4.01):
            assert provider.density_at(lat, lon) is not None, (lat, lon)
    assert provider.density_at(52.0101, 4.0) is None


def test_declared_effective_resolution_must_match_the_emitted_grid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 0.01 degree grid is not a 100 m map, whatever its metadata says.

    ``metadata.effective_resolution_m`` was validated only as positive, so the
    shipped example declared 100 m for cells that are 1113 m x 685 m at
    latitude 52, and the report's Provenance block repeated the 11x
    understatement to the authority. SORA 2.5 p.37 Table 4 makes the grid size
    a stated property of the designated map.
    """

    source = _asc(tmp_path / "population.asc")
    output = tmp_path / "grid.yaml"
    _run(
        [
            "52.0",
            "52.02",
            "4.0",
            "4.02",
            "--step-deg",
            "0.01",
            "--input",
            str(source),
            "--output",
            str(output),
            *_METADATA_ARGS,
        ],
        monkeypatch,
    )

    document = yaml.safe_load(output.read_text(encoding="utf-8"))
    # A 0.01 deg cell at latitude 52.01 is 1113 m north-south by 685 m
    # east-west, and neither is the 100 m the --native-resolution-m flag
    # describes for the source raster. The coarser dimension is the one filed:
    # see test_effective_resolution_declares_the_coarser_cell_dimension.
    assert document["metadata"]["effective_resolution_m"] == pytest.approx(
        1113.2, abs=0.5
    )
    assert document["metadata"]["native_resolution_m"] == 100.0
    load_population_grid(output)

    document["metadata"]["effective_resolution_m"] = 100.0
    _write_yaml(output, document)
    with pytest.raises(PopulationGridLoadError, match="does not describe this grid"):
        load_population_grid(output)


def test_native_resolution_coarser_than_the_cell_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-cell maxima cannot resolve detail the source raster never had."""

    source = _asc(tmp_path / "population.asc")
    output = tmp_path / "grid.yaml"
    _run(
        [
            "52.0",
            "52.02",
            "4.0",
            "4.02",
            "--step-deg",
            "0.01",
            "--input",
            str(source),
            "--output",
            str(output),
            *_METADATA_ARGS,
        ],
        monkeypatch,
    )

    document = yaml.safe_load(output.read_text(encoding="utf-8"))
    document["metadata"]["native_resolution_m"] = 10_000.0
    _write_yaml(output, document)

    with pytest.raises(PopulationGridLoadError, match="coarser than"):
        load_population_grid(output)


def test_uncovered_cell_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "population.csv"
    source.write_text("52.002,4.002,12\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        _run(
            [
                "52.0",
                "52.01",
                "4.0",
                "4.01",
                "--step-deg",
                "0.005",
                "--input",
                str(source),
                "--output",
                str(tmp_path / "grid.yaml"),
                *_METADATA_ARGS,
            ],
            monkeypatch,
        )


def test_missing_metadata_flag_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _asc(tmp_path / "population.asc")
    with pytest.raises(SystemExit):
        _run(
            [
                "52.0",
                "52.02",
                "4.0",
                "4.02",
                "--step-deg",
                "0.01",
                "--input",
                str(source),
            ],
            monkeypatch,
        )


def test_metadata_with_quotes_survives_the_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Evidence metadata was emitted with repr(), which is Python, not YAML."""

    source_csv = tmp_path / "pop.csv"
    rows = ["lat,lon,density_ppl_km2"]
    for i in range(5):
        for j in range(5):
            rows.append(f"{52.0 + 0.0005 * i},{4.0 + 0.0005 * j},{10.0 + i + j}")
    source_csv.write_text("\n".join(rows) + "\n", encoding="utf-8")
    out = tmp_path / "population.yaml"

    _run(
        [
            "52.0",
            "52.002",
            "4.0",
            "4.002",
            "--step-deg",
            "0.001",
            "--input",
            str(source_csv),
            "--output",
            str(out),
            "--source",
            'Agency "official" map, v2',
            "--population-year",
            "2026",
            "--native-resolution-m",
            "100",
            "--authority-assessment-reference",
            "REF-1: it's fine",
            "--valid-from",
            "2026-01-01T00:00:00Z",
            "--valid-until",
            "2026-12-31T23:59:59Z",
            "--transient-population-assessment-reference",
            "TR-1",
            "--assemblies-present",
            "false",
        ],
        monkeypatch,
    )

    document = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert document["metadata"]["source"] == 'Agency "official" map, v2'
    assert document["metadata"]["authority_assessment_reference"] == "REF-1: it's fine"
    # And the emitted evidence still loads through the real asset loader.
    load_population_grid(out)


def test_effective_resolution_declares_the_coarser_cell_dimension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tool and the shipped example asset must file the same number.

    A lat/lon cell is not square: 0.01 degrees at latitude 52 is 1113 m
    north-south by 685 m east-west. The loader's tolerance band spans both, so
    it accepted either, and the builder wrote the east-west figure while
    ``examples/missions/assets/pipeline_population_grid.yaml`` declares the
    north-south one -- the same grid filed to an authority as two different
    resolutions depending on who produced the file.

    The coarser dimension wins: it is the detail the aggregation smoothed away,
    and a cell 1113 m tall resolves nothing finer than that along its long axis,
    so declaring 685 m would overstate the evidence's resolution.
    """

    source = _asc(tmp_path / "population.asc")
    output = tmp_path / "grid.yaml"
    _run(
        [
            "52.0",
            "52.02",
            "4.0",
            "4.02",
            "--step-deg",
            "0.01",
            "--input",
            str(source),
            "--output",
            str(output),
            *_METADATA_ARGS,
        ],
        monkeypatch,
    )

    document = yaml.safe_load(output.read_text(encoding="utf-8"))
    north_south_m, east_west_m = grid_cell_extent_m(
        centre_lat=52.01,
        step_lat_deg=0.01,
        step_lon_deg=0.01,
    )
    assert east_west_m < north_south_m
    assert document["metadata"]["effective_resolution_m"] == pytest.approx(
        round(max(north_south_m, east_west_m), 1)
    )
    load_population_grid(output)

    shipped = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1]
            / "examples/missions/assets/pipeline_population_grid.yaml"
        ).read_text(encoding="utf-8")
    )
    assert shipped["step_lat_deg"] == 0.01
    assert shipped["step_lon_deg"] == 0.01
    assert shipped["metadata"]["effective_resolution_m"] == pytest.approx(
        document["metadata"]["effective_resolution_m"], abs=0.5
    )
