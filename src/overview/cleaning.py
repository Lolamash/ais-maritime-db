"""Normalize and validate MarineCadastre/NOAA AIS CSV records."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

import numpy as np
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
    speed_jump_rows: int = 0

    @property
    def rejected_rows(self) -> int:
        return self.input_rows - self.valid_rows


def _haversine_km_scalar(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    rlon1, rlat1, rlon2, rlat2 = map(math.radians, (lon1, lat1, lon2, lat2))
    dlon = rlon2 - rlon1
    dlat = rlat2 - rlat1
    a = math.sin(dlat / 2) ** 2 + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2) ** 2
    return 2.0 * 6_371.0088 * math.asin(min(1.0, math.sqrt(a)))


def _is_speed_jump(
    lon1: float,
    lat1: float,
    t1_sec: float,
    lon2: float,
    lat2: float,
    t2_sec: float,
    max_knots: float,
    min_jump_km: float = 0.2,
) -> bool:
    dist_km = _haversine_km_scalar(lon1, lat1, lon2, lat2)
    if dist_km <= min_jump_km:
        return False
    dt_hours = (t2_sec - t1_sec) / 3600.0
    if dt_hours <= 0:
        return True
    implied_knots = (dist_km / 1.852) / dt_hours
    return implied_knots > max_knots


def _filter_speed_jumps(
    data: pd.DataFrame,
    max_implied_speed_knots: float,
    last_kept_state: dict[int, tuple[float, float, float]] | None = None,
) -> tuple[pd.DataFrame, int]:
    """Drop physically impossible GPS teleportation jumps per vessel (supports cross-chunk state)."""
    if data.empty:
        return data, 0

    suspect_mmsis: set[int] = set()

    if len(data) > 1:
        # Vectorized intra-chunk pre-screen.
        same_vessel = data["mmsi"].eq(data["mmsi"].shift(1))
        lat1 = np.radians(data["lat"].shift(1).to_numpy(dtype=float))
        lon1 = np.radians(data["lon"].shift(1).to_numpy(dtype=float))
        lat2 = np.radians(data["lat"].to_numpy(dtype=float))
        lon2 = np.radians(data["lon"].to_numpy(dtype=float))
        dlat = lat2 - lat1
        dlon = lon2 - lon1
        a = np.sin(dlat / 2.0) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin(dlon / 2.0) ** 2
        dist_km = 2.0 * 6_371.0088 * np.arcsin(np.minimum(1.0, np.sqrt(np.maximum(0.0, a))))
        dt_hours = data["base_datetime"].diff().dt.total_seconds().to_numpy(dtype=float) / 3600.0
        with np.errstate(divide="ignore", invalid="ignore"):
            implied_knots = (dist_km / 1.852) / dt_hours
        suspect_mask = (
            same_vessel.to_numpy(dtype=bool, na_value=False)
            & (dist_km > 0.2)
            & ((dt_hours <= 0) | (implied_knots > max_implied_speed_knots))
        )
        if suspect_mask.any():
            suspect_mmsis.update(int(v) for v in data.loc[suspect_mask, "mmsi"].tolist())

    # Cross-chunk boundary pre-screen: check each vessel's first row in this chunk
    # against the last kept point from previous chunks.
    if last_kept_state:
        first_rows = data.groupby("mmsi", sort=False).head(1)
        for row in first_rows.itertuples(index=False):
            vessel_id = int(row.mmsi)
            prev = last_kept_state.get(vessel_id)
            if prev is None:
                continue
            prev_lon, prev_lat, prev_ts = prev
            curr_ts = row.base_datetime.timestamp()
            if curr_ts >= prev_ts and _is_speed_jump(
                prev_lon,
                prev_lat,
                prev_ts,
                float(row.lon),
                float(row.lat),
                curr_ts,
                max_implied_speed_knots,
            ):
                suspect_mmsis.add(vessel_id)

    keep_mask = np.ones(len(data), dtype=bool)
    if suspect_mmsis:
        for mmsi, group in data.loc[data["mmsi"].isin(suspect_mmsis)].groupby("mmsi", sort=False):
            vessel_id = int(mmsi)
            idx_arr = group.index.to_numpy()
            lons = group["lon"].to_numpy(dtype=float)
            lats = group["lat"].to_numpy(dtype=float)
            ts_arr = (
                (group["base_datetime"] - pd.Timestamp("1970-01-01", tz="UTC"))
                .dt.total_seconds()
                .to_numpy(dtype=float)
            )
            n = len(idx_arr)
            if n == 0:
                continue

            prev = last_kept_state.get(vessel_id) if last_kept_state else None
            if prev is not None:
                prev_lon, prev_lat, prev_ts = prev
                for pos in range(n):
                    if ts_arr[pos] >= prev_ts:
                        if _is_speed_jump(
                            prev_lon,
                            prev_lat,
                            prev_ts,
                            lons[pos],
                            lats[pos],
                            ts_arr[pos],
                            max_implied_speed_knots,
                        ):
                            keep_mask[idx_arr[pos]] = False
                        else:
                            prev_lon, prev_lat, prev_ts = lons[pos], lats[pos], ts_arr[pos]
                continue

            if n <= 1:
                continue

            # Handle outlier at the very first point of a vessel: if 0->1 is a jump
            # but 1->2 is physically normal, drop point 0 instead of point 1.
            start_pos = 0
            if (
                n >= 3
                and _is_speed_jump(
                    lons[0], lats[0], ts_arr[0], lons[1], lats[1], ts_arr[1], max_implied_speed_knots
                )
                and not _is_speed_jump(
                    lons[1], lats[1], ts_arr[1], lons[2], lats[2], ts_arr[2], max_implied_speed_knots
                )
            ):
                keep_mask[idx_arr[0]] = False
                start_pos = 1

            last_kept = start_pos
            for pos in range(start_pos + 1, n):
                if _is_speed_jump(
                    lons[last_kept],
                    lats[last_kept],
                    ts_arr[last_kept],
                    lons[pos],
                    lats[pos],
                    ts_arr[pos],
                    max_implied_speed_knots,
                ):
                    keep_mask[idx_arr[pos]] = False
                else:
                    last_kept = pos

    dropped = int((~keep_mask).sum())
    result = data if dropped == 0 else data.loc[keep_mask].reset_index(drop=True)

    if last_kept_state is not None and not result.empty:
        tail_rows = result.groupby("mmsi", sort=False).tail(1)
        for row in tail_rows.itertuples(index=False):
            vessel_id = int(row.mmsi)
            curr_ts = row.base_datetime.timestamp()
            existing = last_kept_state.get(vessel_id)
            if existing is None or curr_ts >= existing[2]:
                last_kept_state[vessel_id] = (float(row.lon), float(row.lat), curr_ts)

    return result, dropped


def clean_ais_dataframe(
    frame: pd.DataFrame,
    *,
    max_implied_speed_knots: float | None = 60.0,
    last_kept_state: dict[int, tuple[float, float, float]] | None = None,
) -> tuple[pd.DataFrame, CleaningStats]:
    """Map NOAA columns and return valid, de-duplicated AIS positions."""
    if frame.empty:
        return pd.DataFrame(columns=CANONICAL_COLUMNS), CleaningStats(0, 0, 0, 0, 0, 0, 0)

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
    # AIS sentinel values: COG == 360.0 and heading == 511 indicate unavailable.
    valid_cog = data["cog"].isna() | ((data["cog"] >= 0) & (data["cog"] < 360))
    data.loc[~valid_cog, "cog"] = pd.NA
    valid_heading = data["heading"].isna() | data["heading"].between(0, 359, inclusive="both")
    data.loc[~valid_heading, "heading"] = pd.NA

    before_dedup = len(data)
    data = data.drop_duplicates(subset=["mmsi", "base_datetime"], keep="last")
    duplicate_rows = before_dedup - len(data)
    data = data.sort_values(["mmsi", "base_datetime"], kind="stable").reset_index(drop=True)

    speed_jump_rows = 0
    if max_implied_speed_knots is not None and not data.empty:
        data, speed_jump_rows = _filter_speed_jumps(
            data, max_implied_speed_knots, last_kept_state=last_kept_state
        )

    stats = CleaningStats(
        input_rows=input_rows,
        valid_rows=len(data),
        invalid_coordinate=int(coordinate_invalid.sum()),
        invalid_time=int(time_invalid.sum()),
        invalid_mmsi=int(mmsi_invalid.sum()),
        duplicate_rows=duplicate_rows,
        speed_jump_rows=speed_jump_rows,
    )
    return data, stats


def clean_ais_csv(
    path: str,
    chunksize: int = 200_000,
    *,
    max_implied_speed_knots: float | None = 60.0,
) -> tuple[pd.DataFrame, CleaningStats]:
    """Clean a CSV in chunks and perform a final global de-duplication."""
    frames: list[pd.DataFrame] = []
    input_rows = invalid_coord = invalid_time = invalid_mmsi = duplicates = 0
    for chunk in pd.read_csv(path, chunksize=chunksize, low_memory=False):
        cleaned, stats = clean_ais_dataframe(chunk, max_implied_speed_knots=None)
        frames.append(cleaned)
        input_rows += stats.input_rows
        invalid_coord += stats.invalid_coordinate
        invalid_time += stats.invalid_time
        invalid_mmsi += stats.invalid_mmsi
        duplicates += stats.duplicate_rows

    if not frames:
        return pd.DataFrame(columns=CANONICAL_COLUMNS), CleaningStats(0, 0, 0, 0, 0, 0, 0)

    combined = pd.concat(frames, ignore_index=True)
    before_dedup = len(combined)
    combined = combined.drop_duplicates(
        subset=["mmsi", "base_datetime"], keep="last"
    ).sort_values(["mmsi", "base_datetime"], kind="stable").reset_index(drop=True)
    duplicates += before_dedup - len(combined)

    speed_jump_rows = 0
    if max_implied_speed_knots is not None and not combined.empty:
        combined, speed_jump_rows = _filter_speed_jumps(combined, max_implied_speed_knots)

    return combined, CleaningStats(
        input_rows=input_rows,
        valid_rows=len(combined),
        invalid_coordinate=invalid_coord,
        invalid_time=invalid_time,
        invalid_mmsi=invalid_mmsi,
        duplicate_rows=duplicates,
        speed_jump_rows=speed_jump_rows,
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
