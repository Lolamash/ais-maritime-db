from __future__ import annotations

import pandas as pd

from src.overview.cleaning import _filter_speed_jumps, clean_ais_dataframe
from src.overview.ingest import ingest_csv


def test_cleaning_maps_noaa_and_rejects_invalid_rows():
    source = pd.DataFrame(
        [
            {
                "MMSI": "123456789",
                "BaseDateTime": "2023-01-01T00:00:00",
                "LAT": "37.8",
                "LON": "-122.4",
                "SOG": "12.3",
                "VesselName": " ALPHA ",
                "VesselType": "70",
            },
            {
                "MMSI": "123456789",
                "BaseDateTime": "2023-01-01T00:01:00",
                "LAT": "37.81",
                "LON": "-122.39",
                "SOG": "12.0",
                "VesselName": "ALPHA",
                "VesselType": "70",
            },
            {
                "MMSI": "123456789",
                "BaseDateTime": "2023-01-01T00:01:00",
                "LAT": "37.811",
                "LON": "-122.391",
                "SOG": "11.9",
            },
            {
                "MMSI": "123456789",
                "BaseDateTime": "not-a-date",
                "LAT": "37.81",
                "LON": "-122.39",
            },
            {
                "MMSI": "987654321",
                "BaseDateTime": "2023-01-01T00:02:00",
                "LAT": "999",
                "LON": "-122.39",
            },
            {
                "MMSI": "1234",
                "BaseDateTime": "2023-01-01T00:03:00",
                "LAT": "37.82",
                "LON": "-122.38",
            },
        ]
    )

    cleaned, stats = clean_ais_dataframe(source)

    assert len(cleaned) == 2
    assert stats.input_rows == 6
    assert stats.invalid_time == 1
    assert stats.invalid_coordinate == 1
    assert stats.invalid_mmsi == 1
    assert stats.duplicate_rows == 1
    assert cleaned["mmsi"].tolist() == [123456789, 123456789]
    assert cleaned["vessel_name"].iloc[0] == "ALPHA"
    assert cleaned["base_datetime"].dt.tz is not None
    assert cleaned["lat"].iloc[-1] == 37.811


def test_cleaning_nulls_ais_sentinel_values_for_cog_heading_sog():
    source = pd.DataFrame(
        [
            {
                "MMSI": "123456789",
                "BaseDateTime": "2023-01-01T00:00:00",
                "LAT": "37.8",
                "LON": "-122.4",
                "SOG": "102.3",
                "COG": "360.0",
                "Heading": "511",
            },
            {
                "MMSI": "123456789",
                "BaseDateTime": "2023-01-01T00:01:00",
                "LAT": "37.801",
                "LON": "-122.4",
                "SOG": "12.5",
                "COG": "359.9",
                "Heading": "359",
            },
        ]
    )

    cleaned, _ = clean_ais_dataframe(source)

    assert len(cleaned) == 2
    assert pd.isna(cleaned["sog"].iloc[0])
    assert pd.isna(cleaned["cog"].iloc[0])
    assert pd.isna(cleaned["heading"].iloc[0])
    assert cleaned["sog"].iloc[1] == 12.5
    assert cleaned["cog"].iloc[1] == 359.9
    assert cleaned["heading"].iloc[1] == 359.0


def test_cleaning_filters_impossible_gps_speed_jump():
    source = pd.DataFrame(
        [
            {
                "MMSI": "123456789",
                "BaseDateTime": "2023-01-01T00:00:00",
                "LAT": "37.800",
                "LON": "-122.400",
            },
            # Impossible teleport jump (~500 km in 1 minute)
            {
                "MMSI": "123456789",
                "BaseDateTime": "2023-01-01T00:01:00",
                "LAT": "42.000",
                "LON": "-122.400",
            },
            {
                "MMSI": "123456789",
                "BaseDateTime": "2023-01-01T00:02:00",
                "LAT": "37.802",
                "LON": "-122.400",
            },
        ]
    )

    cleaned, stats = clean_ais_dataframe(source, max_implied_speed_knots=60.0)

    assert len(cleaned) == 2
    assert stats.speed_jump_rows == 1
    assert cleaned["lat"].tolist() == [37.800, 37.802]


def test_streaming_ingest_filters_speed_jump_across_chunk_boundary(tmp_path):
    csv_file = tmp_path / "cross_chunk.csv"
    pd.DataFrame(
        [
            {"MMSI": "123456789", "BaseDateTime": "2023-01-01T00:00:00", "LAT": "37.800", "LON": "-122.400"},
            {"MMSI": "123456789", "BaseDateTime": "2023-01-01T00:01:00", "LAT": "37.801", "LON": "-122.400"},
            # Chunk 2 starts with an impossible jump from 37.801 -> 42.000 in 1 minute
            {"MMSI": "123456789", "BaseDateTime": "2023-01-01T00:02:00", "LAT": "42.000", "LON": "-122.400"},
            {"MMSI": "123456789", "BaseDateTime": "2023-01-01T00:03:00", "LAT": "37.802", "LON": "-122.400"},
        ]
    ).to_csv(csv_file, index=False)

    summary = ingest_csv(csv_file, chunk_size=2, dry_run=True)

    assert summary["input_rows"] == 4
    assert summary["speed_jump_rows"] == 1
    assert summary["valid_rows"] == 3


def test_speed_jump_filter_handles_microsecond_timestamps():
    # Pandas 3 returns datetime64[us, UTC] by default. Time-unit conversion
    # must therefore use wall-clock duration rather than raw integer + 1e9.
    data = pd.DataFrame(
        {
            "mmsi": [123456789, 123456789, 123456789],
            "base_datetime": pd.to_datetime(
                [
                    "2023-01-01T00:00:00",
                    "2023-01-01T00:01:00",
                    "2023-01-01T00:02:00",
                ],
                utc=True,
            ).astype("datetime64[us, UTC]"),
            "lat": [37.800, 42.000, 37.802],
            "lon": [-122.400, -122.400, -122.400],
        }
    )

    filtered, dropped = _filter_speed_jumps(data, max_implied_speed_knots=60.0)

    assert dropped == 1
    assert filtered["lat"].tolist() == [37.800, 37.802]


def test_speed_jump_filter_handles_microseconds_across_chunk_boundary():
    data = pd.DataFrame(
        {
            "mmsi": [123456789, 123456789],
            "base_datetime": pd.to_datetime(
                ["2023-01-01T00:02:00", "2023-01-01T00:03:00"], utc=True
            ).astype("datetime64[us, UTC]"),
            "lat": [42.000, 37.802],
            "lon": [-122.400, -122.400],
        }
    )
    last_kept_state = {
        123456789: (
            -122.400,
            37.801,
            pd.Timestamp("2023-01-01T00:01:00", tz="UTC").timestamp(),
        )
    }

    filtered, dropped = _filter_speed_jumps(
        data,
        max_implied_speed_knots=60.0,
        last_kept_state=last_kept_state,
    )

    assert dropped == 1
    assert filtered["lat"].tolist() == [37.802]
