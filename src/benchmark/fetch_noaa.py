"""以 4 MB 缓冲 HTTP Range 从 NOAA 官方日包快速流式提取百万级真实 AIS CSV。

无需下载完整 300 MB ZIP，仅拉取所需压缩块（提取 105 万行约下载 40 MB，耗时 ~25 秒）。
原始 CSV 请输出到 data/raw/ 或其他本地磁盘目录（已加入 .gitignore，禁止提交大文件）。
"""

from __future__ import annotations

import argparse
import io
import time
import zipfile
from pathlib import Path

import requests

DEFAULT_NOAA_URL = (
    "https://coast.noaa.gov/htdata/CMSP/AISDataHandler/2023/AIS_2023_01_01.zip"
)


class BufferedHttpRangeFile(io.RawIOBase):
    """带分块预读缓冲的 HTTP Range 随机读文件，避免 zipfile 小块读取触发大量往返请求。"""

    def __init__(
        self,
        url: str,
        *,
        chunk_bytes: int = 4 * 1024 * 1024,
        proxy: str | None = None,
    ) -> None:
        self.url = url
        self.session = requests.Session()
        self.proxies = {"http": proxy, "https": proxy} if proxy else None
        self.chunk_bytes = max(int(chunk_bytes), 64 * 1024)
        self.pos = 0
        self.buf = b""
        self.buf_start = 0
        self.bytes_downloaded = 0

        resp = self.session.head(
            url, timeout=30, allow_redirects=True, proxies=self.proxies
        )
        resp.raise_for_status()
        self.size = int(resp.headers["Content-Length"])

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self.pos + offset
        elif whence == io.SEEK_END:
            target = self.size + offset
        else:
            raise ValueError(f"Unsupported whence: {whence}")
        self.pos = min(max(0, target), self.size)
        return self.pos

    def read(self, size: int = -1) -> bytes:
        if self.pos >= self.size:
            return b""
        if size < 0:
            size = self.size - self.pos
        buf_end = self.buf_start + len(self.buf)
        if not (self.buf_start <= self.pos < buf_end):
            fetch_end = min(
                self.pos + max(self.chunk_bytes, size) - 1,
                self.size - 1,
            )
            resp = self.session.get(
                self.url,
                headers={"Range": f"bytes={self.pos}-{fetch_end}"},
                timeout=120,
                proxies=self.proxies,
            )
            resp.raise_for_status()
            self.buf = resp.content
            self.buf_start = self.pos
            self.bytes_downloaded += len(self.buf)
        offset = self.pos - self.buf_start
        chunk = self.buf[offset : offset + size]
        self.pos += len(chunk)
        return chunk


def fetch_noaa_rows(
    *,
    url: str = DEFAULT_NOAA_URL,
    output: Path = Path("data/raw/ais_noaa_1m.csv"),
    rows: int = 1_050_000,
    chunk_mb: int = 4,
    proxy: str | None = None,
) -> dict[str, object]:
    """流式提取前 N 行真实 NOAA AIS 记录到本地 CSV。"""
    t0 = time.perf_counter()
    output.parent.mkdir(parents=True, exist_ok=True)
    rf = BufferedHttpRangeFile(url, chunk_bytes=chunk_mb * 1024 * 1024, proxy=proxy)

    with zipfile.ZipFile(rf) as zf:
        csv_members = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if not csv_members:
            raise RuntimeError("No CSV member found in NOAA archive")
        member = max(csv_members, key=lambda name: zf.getinfo(name).file_size)
        with zf.open(member) as src, output.open("w", encoding="utf-8", newline="") as dst:
            stream = io.TextIOWrapper(src, encoding="utf-8-sig", newline="")
            dst.write(stream.readline())
            written = 0
            for line in stream:
                dst.write(line)
                written += 1
                if written % 250_000 == 0:
                    print(
                        f"Extracted {written:,} rows | downloaded "
                        f"{rf.bytes_downloaded / (1024 * 1024):.1f} MB | "
                        f"{time.perf_counter() - t0:.1f}s",
                        flush=True,
                    )
                if written >= rows:
                    break

    elapsed = round(time.perf_counter() - t0, 2)
    return {
        "source_url": url,
        "archive_member": member,
        "output": str(output),
        "rows_written": written,
        "csv_mb": round(output.stat().st_size / (1024 * 1024), 2),
        "downloaded_mb": round(rf.bytes_downloaded / (1024 * 1024), 2),
        "elapsed_seconds": elapsed,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_NOAA_URL, help="NOAA AIS ZIP 官方地址")
    parser.add_argument("--rows", type=int, default=1_050_000, help="提取原始记录行数")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("data/raw/ais_noaa_1m.csv"),
        help="输出 CSV 路径（建议位于 data/raw/ 或其他大容量磁盘）",
    )
    parser.add_argument("--chunk-mb", type=int, default=4, help="HTTP Range 分块大小 (MB)")
    parser.add_argument("--proxy", default=None, help="可选 HTTP 代理，如 http://127.0.0.1:7897")
    return parser.parse_args()


def main() -> None:
    import json

    args = parse_args()
    summary = fetch_noaa_rows(
        url=args.url,
        output=args.output,
        rows=args.rows,
        chunk_mb=args.chunk_mb,
        proxy=args.proxy,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
