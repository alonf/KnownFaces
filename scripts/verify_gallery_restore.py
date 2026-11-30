"""Restore a standalone KnownFaces SQLite backup to private scratch space on its host."""

import argparse
from contextlib import closing
import hashlib
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory


def checksum(path):
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.digest()


def verify_restore(backup):
    backup = backup.resolve(strict=True)
    if any(Path(str(backup) + suffix).exists() for suffix in ("-wal", "-journal")):
        raise ValueError("Expected a closed, standalone SQLite backup")
    with TemporaryDirectory(dir=backup.parent, prefix=".restore-check-") as directory:
        restored = Path(directory) / "knownfaces.db"
        shutil.copyfile(backup, restored)
        if checksum(restored) != checksum(backup):
            raise ValueError("Restored bytes differ from the backup")
        with closing(sqlite3.connect(restored.as_uri() + "?mode=rw", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Restored database failed SQLite integrity check")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Restored database has a broken foreign key")
            tables = {
                r[0]
                for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            if not {"people", "samples", "snapshots"} <= tables:
                raise ValueError("Restored database is missing gallery tables")
            if "ring_sightings" in tables:
                before = db.execute("SELECT count(*) FROM ring_sightings").fetchone()
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM ring_sightings")
                db.rollback()
                if (
                    db.execute("SELECT count(*) FROM ring_sightings").fetchone()
                    != before
                ):
                    raise ValueError("Restored sighting index failed transaction check")
    print(
        "Isolated gallery restore passed byte comparison, SQLite integrity and foreign-key checks."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    verify_restore(parser.parse_args().backup)
