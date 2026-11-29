from __future__ import annotations

import pandas as pd

from src.overview.cleaning import clean_ais_dataframe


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
