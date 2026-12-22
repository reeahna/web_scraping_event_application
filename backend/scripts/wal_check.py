"""Read-only: can a checkpoint finish on a full disk, freeing the WAL for reuse?

On a disk with 0 bytes free, a delete only works if it fits in the existing WAL
file, and SQLite reuses that file only after a checkpoint has copied every
committed frame back into the database. A checkpoint needs no new disk space
when the database it writes back is no larger than the database file already
is. This script reads the WAL file's frame headers (it never opens the
database through SQLite, so it takes no lock and writes nothing) and reports
whether that holds.

    python scripts/wal_check.py /data/app.db

This is an estimate from the file, not an authorization: readers can keep a
checkpoint from finishing, and the WAL can change after the read.
`retention.py execute` runs the actual checkpoint, prints its result and
refuses on a nearly full disk unless it finished.

Exit code 0: the checkpoint needs no growth. 1: it needs the database file to
grow (the number of bytes is printed), so freeing space by checkpoint alone
will not work. 2: no WAL, or it could not be read.
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

WAL_HEADER = 32
FRAME_HEADER = 24
MAGIC_LE = 0x377F0682
MAGIC_BE = 0x377F0683


@dataclass
class WalReport:
    page_size: int
    frames: int
    committed_frames: int
    committed_db_pages: int
    db_file_pages: int
    wal_bytes: int

    @property
    def growth_bytes(self) -> int:
        return max(0, self.committed_db_pages - self.db_file_pages) * self.page_size

    @property
    def checkpoint_needs_growth(self) -> bool:
        return self.growth_bytes > 0


def _checksum(data: bytes, s0: int, s1: int, big_endian: bool) -> tuple[int, int]:
    fmt = ">" if big_endian else "<"
    words = struct.unpack(f"{fmt}{len(data) // 4}I", data)
    for i in range(0, len(words), 2):
        s0 = (s0 + words[i] + s1) & 0xFFFFFFFF
        s1 = (s1 + words[i + 1] + s0) & 0xFFFFFFFF
    return s0, s1


def read_wal(db_path: str) -> WalReport:
    wal_path = db_path + "-wal"
    db_bytes = os.path.getsize(db_path)
    wal_bytes = os.path.getsize(wal_path)
    with open(wal_path, "rb") as wal:
        header = wal.read(WAL_HEADER)
        if len(header) < WAL_HEADER:
            raise ValueError("WAL is empty or shorter than its header")
        magic, _version, page_size, _seq, salt1, salt2, c1, c2 = struct.unpack(">8I", header)
        if magic not in (MAGIC_LE, MAGIC_BE):
            raise ValueError(f"not a WAL file (magic {magic:#x})")
        big_endian = magic == MAGIC_BE
        s0, s1 = _checksum(header[:24], 0, 0, big_endian)
        if (s0, s1) != (c1, c2):
            raise ValueError("WAL header checksum does not match")
        frames = committed = committed_pages = 0
        while True:
            frame_header = wal.read(FRAME_HEADER)
            page = wal.read(page_size)
            if len(frame_header) < FRAME_HEADER or len(page) < page_size:
                break
            pgno, commit_size, f_salt1, f_salt2, f_c1, f_c2 = struct.unpack(">6I", frame_header)
            if (f_salt1, f_salt2) != (salt1, salt2):
                break  # left over from before the WAL was last reset
            s0, s1 = _checksum(frame_header[:8], s0, s1, big_endian)
            s0, s1 = _checksum(page, s0, s1, big_endian)
            if (s0, s1) != (f_c1, f_c2):
                break  # a torn or stale frame ends the valid log
            frames += 1
            if commit_size:
                committed = frames
                committed_pages = commit_size
    return WalReport(
        page_size=page_size,
        frames=frames,
        committed_frames=committed,
        committed_db_pages=committed_pages,
        db_file_pages=db_bytes // page_size,
        wal_bytes=wal_bytes,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("db", help="path to the SQLite database, e.g. /data/app.db")
    args = parser.parse_args(argv)
    from app.core.maintenance import operator_barrier

    try:
        with operator_barrier():  # never alongside a database swap
            report = read_wal(args.db)
    except (OSError, ValueError) as exc:
        print(f"cannot read the WAL: {exc}")
        return 2
    print(f"page size              {report.page_size}")
    print(f"WAL file bytes         {report.wal_bytes}")
    print(f"valid frames           {report.frames}")
    print(f"committed frames       {report.committed_frames}")
    print(f"database pages (WAL)   {report.committed_db_pages}")
    print(f"database pages (file)  {report.db_file_pages}")
    if report.committed_frames == 0:
        print("ESTIMATE no committed frames: the WAL can be reused as it is")
        return 0
    if report.checkpoint_needs_growth:
        print(f"ESTIMATE checkpoint needs the database to grow by {report.growth_bytes} bytes")
        return 1
    print("ESTIMATE checkpoint needs no growth; execute still checks the real checkpoint")
    return 0


if __name__ == "__main__":
    sys.exit(main())
