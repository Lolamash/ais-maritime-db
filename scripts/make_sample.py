"""Extract a small, trajectory-rich sample from a NOAA AIS daily ZIP.

HTTP range requests avoid downloading the full archive when only the remote
URL is available. A downloaded ZIP can also be supplied via ``--archive``.
"""

from __future__ import annotations

import argparse
import io
import json
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

import requests


DEFAULT_URL = (
    "https://coast.noaa.gov/htdata/CMSP/AISDataHandler/2023/"
    "AIS_2023_01_01.zip"
)


class HttpRangeFile(io.RawIOBase):
    def __init__(self, url: str, session: requests.Session, proxy: str | None):
        self.url = url
        self.session = session
        self.proxies = {"http": proxy, "https": proxy} if proxy else None
        self.position = 0
        response = session.head(
            url, timeout=60, allow_redirects=True, proxies=self.proxies
        )
        response.raise_for_status()
        self.size = int(response.headers["Content-Length"])

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self.position + offset
        elif whence == io.SEEK_END:
            target = self.size + offset
        else:
            raise ValueError(f"Unsupported whence: {whence}")
        self.position = min(max(0, target), self.size)
        return self.position

    def read(self, size: int = -1) -> bytes:
        if self.position >= self.size:
            return b""
        end = (
            self.size - 1
            if size < 0
            else min(self.position + size - 1, self.size - 1)
        )
        response = self.session.get(
            self.url,
            headers={"Range": f"bytes={self.position}-{end}"},
            timeout=120,
            proxies=self.proxies,
        )
        response.raise_for_status()
        self.position += len(response.content)
        return response.content


def _write_sample(
    archive: zipfile.ZipFile,
    output: Path,
    rows: int,
    scan_rows: int,
    balanced_vessels: int,
) -> tuple[str, int, int]:
    members = [name for name in archive.namelist() if name.lower().endswith(".csv")]
    if not members:
        raise RuntimeError("No CSV found in archive")
    member = max(members, key=lambda name: archive.getinfo(name).file_size)
    with archive.open(member) as source:
        text_stream = io.TextIOWrapper(source, encoding="utf-8-sig", newline="")
        header = text_stream.readline()
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w", encoding="utf-8", newline="") as destination:
            destination.write(header)
            if scan_rows and balanced_vessels:
                written, scanned = _write_balanced(
                    text_stream, destination, rows, scan_rows, balanced_vessels
                )
            else:
                written = 0
                for line in text_stream:
                    if written >= rows:
                        break
                    destination.write(line)
                    written += 1
                scanned = written
    return member, written, scanned


def _write_balanced(
    source,
    destination,
    rows: int,
    scan_rows: int,
    vessel_limit: int,
) -> tuple[int, int]:
    lines: dict[str, list[tuple[int, str]]] = defaultdict(list)
    counts: Counter[str] = Counter()
    scanned = 0
    for index, line in enumerate(source):
        if index >= scan_rows:
            break
        mmsi = line.split(",", 1)[0].strip()
        if mmsi:
            counts[mmsi] += 1
            lines[mmsi].append((index, line))
        scanned += 1

    selected: set[str] = set()
    projected = 0
    for mmsi, _ in counts.most_common():
        if len(selected) >= vessel_limit and projected >= rows:
            break
        selected.add(mmsi)
        projected += len(lines[mmsi])
        if projected >= rows and len(selected) >= vessel_limit:
            break

    candidates = sorted(
        (item for mmsi in selected for item in lines[mmsi]),
        key=lambda item: item[0],
    )
    written = 0
    for _, line in candidates:
        if written >= rows:
            break
        destination.write(line)
        written += 1
    return written, scanned


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--proxy")
    parser.add_argument("--rows", type=int, default=10_000)
    parser.add_argument("--scan-rows", type=int, default=200_000)
    parser.add_argument("--balanced-vessels", type=int, default=300)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("data/sample/ais_sample_10k.csv"),
    )
    args = parser.parse_args()

    source = (
        zipfile.ZipFile(args.archive)
        if args.archive
        else zipfile.ZipFile(
            HttpRangeFile(args.url, requests.Session(), args.proxy)
        )
    )
    with source as archive:
        member, written, scanned = _write_sample(
            archive,
            args.output,
            args.rows,
            args.scan_rows,
            args.balanced_vessels,
        )
    metadata = {
        "publisher": "NOAA MarineCadastre",
        "source_url": args.url,
        "source_archive": str(args.archive) if args.archive else None,
        "archive_member": member,
        "rows": written,
        "scanned_rows": scanned,
        "sampling": "balanced_vessels",
        "observer_date_utc": "2023-01-01",
        "output": str(args.output),
    }
    args.output.with_suffix(".source.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(metadata, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
