"""Normalize and validate MarineCadastre/NOAA AIS CSV records."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

import pandas as pd


CANONICAL_COLUMNS = [
    "mmsi",
    "base_datetime",
    "lon",
    "lat",
    "sog",
    "cog",
    "heading",
    "vessel_name",
    "imo",
    "call_sign",
    "vessel_type",
    "status",
    "length",
    "width",
    "draft",
    "cargo",
    "transceiver_class",
]


@dataclass(frozen=True)
class CleaningStats:
    input_rows: int
    valid_rows: int
    invalid_coordinate: int
    invalid_time: int
    invalid_mmsi: int
    duplicate_rows: int

    @property
    def rejected_rows(self) -> int:
        return self.input_rows - self.valid_rows


def clean_ais_dataframe(frame: pd.DataFrame) -> tuple[pd.DataFrame, CleaningStats]:
    """Map NOAA columns and return valid, de-duplicated AIS positions."""
    if frame.empty:
        return pd.DataFrame(columns=CANONICAL_COLUMNS), CleaningStats(0, 0, 0, 0, 0, 0)

    input_rows = len(frame)
    data = frame.copy()
    data.columns = [str(column).strip() for column in data.columns]
    normalized_names = {str(column).strip().lower(): column for column in data.columns}
    aliases = {
        "mmsi": ("mmsi",),
        "base_datetime": (
            "basedatetime",
            "base_date_time",
            "timestamp",
            "observed_at",
            "base_datetime",
        ),
        "lon": ("lon", "longitude"),
        "lat": ("lat", "latitude"),
        "sog": ("sog", "speed"),
        "cog": ("cog", "course"),
        "heading": ("heading",),
        "vessel_name": ("vesselname", "vessel_name"),
        "imo": ("imo",),
        "call_sign": ("callsign", "call_sign"),
        "vessel_type": ("vesseltype", "vessel_type"),
        "status": ("status",),
        "length": ("length",),
        "width": ("width",),
        "draft": ("draft",),
        "cargo": ("cargo",),
        "transceiver_class": ("transceiverclass", "transceiver_class"),
    }
    renamed: dict[str, str] = {}
    for target, candidates in aliases.items():
        for candidate in candidates:
            if candidate in normalized_names:
                renamed[normalized_names[candidate]] = target
                break
    data = data.rename(columns=renamed)

    required = ("mmsi", "base_datetime", "lat", "lon")
    missing = [column for column in required if column not in data]
    if missing:
        raise ValueError(f"AIS CSV is missing required columns: {', '.join(missing)}")

    for column in CANONICAL_COLUMNS:
        if column not in data:
            data[column] = None
    data = data[CANONICAL_COLUMNS]

    numeric_mmsi = pd.to_numeric(data["mmsi"], errors="coerce")
    data["base_datetime"] = pd.to_datetime(
        data["base_datetime"], errors="coerce", utc=True
    )
    for column in (
        "lon",
        "lat",
        "sog",
        "cog",
        "heading",
        "vessel_type",
        "status",
        "length",
        "width",
        "draft",
    ):
        data[column] = pd.to_numeric(data[column], errors="coerce")
    data["mmsi"] = numeric_mmsi.astype("Int64")

    for column in (
        "vessel_name",
        "imo",
        "call_sign",
        "cargo",
        "transceiver_class",
    ):
        data[column] = data[column].astype("string").str.strip()
        data[column] = data[column].mask(data[column].eq(""))
    for column in ("vessel_type", "status"):
        data[column] = data[column].astype("Int64")

    time_invalid = data["base_datetime"].isna()
    coordinate_invalid = (
        data["lat"].isna()
        | data["lon"].isna()
        | ~data["lat"].between(-90, 90)
        | ~data["lon"].between(-180, 180)
    )
    mmsi_invalid = (
        data["mmsi"].isna()
        | ~data["mmsi"].between(100_000_000, 999_999_999)
    )
    valid = ~(time_invalid | coordinate_invalid | mmsi_invalid)
    data = data.loc[valid].copy()

    valid_sog = data["sog"].isna() | data["sog"].between(0, 102.2, inclusive="both")
    data.loc[~valid_sog, "sog"] = pd.NA
    valid_cog = data["cog"].isna() | data["cog"].between(0, 360, inclusive="both")
    data.loc[~valid_cog, "cog"] = pd.NA

    before_dedup = len(data)
    data = data.drop_duplicates(subset=["mmsi", "base_datetime"], keep="last")
    duplicate_rows = before_dedup - len(data)
    data = data.sort_values(["mmsi", "base_datetime"], kind="stable").reset_index(drop=True)
    stats = CleaningStats(
        input_rows=input_rows,
        valid_rows=len(data),
        invalid_coordinate=int(coordinate_invalid.sum()),
        invalid_time=int(time_invalid.sum()),
        invalid_mmsi=int(mmsi_invalid.sum()),
        duplicate_rows=duplicate_rows,
    )
    return data, stats


def clean_ais_csv(
    path: str, chunksize: int = 200_000
) -> tuple[pd.DataFrame, CleaningStats]:
    """Clean a CSV in chunks and perform a final global de-duplication."""
    frames: list[pd.DataFrame] = []
    input_rows = invalid_coord = invalid_time = invalid_mmsi = duplicates = 0
    for chunk in pd.read_csv(path, chunksize=chunksize, low_memory=False):
        cleaned, stats = clean_ais_dataframe(chunk)
        frames.append(cleaned)
        input_rows += stats.input_rows
        invalid_coord += stats.invalid_coordinate
        invalid_time += stats.invalid_time
        invalid_mmsi += stats.invalid_mmsi
        duplicates += stats.duplicate_rows

    if not frames:
        return pd.DataFrame(columns=CANONICAL_COLUMNS), CleaningStats(0, 0, 0, 0, 0, 0)

    combined = pd.concat(frames, ignore_index=True)
    before_dedup = len(combined)
    combined = combined.drop_duplicates(
        subset=["mmsi", "base_datetime"], keep="last"
    ).sort_values(["mmsi", "base_datetime"], kind="stable").reset_index(drop=True)
    duplicates += before_dedup - len(combined)
    return combined, CleaningStats(
        input_rows=input_rows,
        valid_rows=len(combined),
        invalid_coordinate=invalid_coord,
        invalid_time=invalid_time,
        invalid_mmsi=invalid_mmsi,
        duplicate_rows=duplicates,
    )


def iter_clean(cleaned: pd.DataFrame) -> Iterable[tuple]:
    """Yield tuples matching the ingestion staging table."""
    for row in cleaned.itertuples(index=False):
        yield (
            int(row.mmsi),
            row.base_datetime.to_pydatetime(),
            _optional_float(row.lon),
            _optional_float(row.lat),
            _optional_float(row.sog),
            _optional_float(row.cog),
            _optional_float(row.heading),
            _optional_text(row.vessel_name),
            _optional_text(row.imo),
            _optional_text(row.call_sign),
            _optional_int(row.vessel_type),
            _optional_int(row.status),
            _optional_float(row.length),
            _optional_float(row.width),
            _optional_float(row.draft),
            _optional_text(row.cargo),
            _optional_text(row.transceiver_class),
        )


def _optional_float(value):
    return None if pd.isna(value) else float(value)


def _optional_int(value):
    return None if pd.isna(value) else int(value)


def _optional_text(value):
    return None if pd.isna(value) else str(value)
