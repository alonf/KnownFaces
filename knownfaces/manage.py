"""Local operator commands run inside the service container."""

import argparse
import json
import os
import sqlite3
from pathlib import Path
from uuid import UUID, uuid4

from .store import timestamp, label
from .remote_policy import RemotePolicy
from .photo_store import owner_id

from .auth import Access
from .retention import maintain


def main():
    cli = argparse.ArgumentParser()
    commands = cli.add_subparsers(dest="command", required=True)
    credential = commands.add_parser("token")
    credential.add_argument("role", choices=["admin", "ingest", "read"])
    backup = commands.add_parser("backup")
    backup.add_argument("path", type=Path)
    prune = commands.add_parser(
        "prune", help="Preview expired captures and remote records"
    )
    prune.add_argument("--apply", action="store_true")
    forget = commands.add_parser(
        "forget", help="Preview deletion of an identity and its shared frames"
    )
    forget.add_argument("person_id", type=UUID)
    forget.add_argument("--apply", action="store_true")
    delete = commands.add_parser(
        "delete-ring-snapshot",
        help="Delete an event original, observations and face evidence",
    )
    delete.add_argument("snapshot", type=UUID)
    delete.add_argument("--apply", action="store_true")
    participant = commands.add_parser(
        "matching-consent",
        help="Record the owner's per-person authorization on this home host",
    )
    participant.add_argument("--name", required=True)
    participant.add_argument("--identity", type=UUID)
    participant.add_argument(
        "--enable", choices=["face", "body"], nargs="*", required=True
    )
    participant.add_argument("--subject-opted-in", action="store_true")
    participant.add_argument("--owner-approved", action="store_true", required=True)
    args = cli.parse_args()
    folder = Path(os.getenv("KF_DATA", "data"))
    if args.command == "token":
        print(Access(folder).keys[args.role])
        return
    source = folder / "knownfaces.db"
    if args.command == "matching-consent":
        if args.enable and not args.subject_opted_in:
            cli.error("Record participant opt-in for the selected matching types")
        path = os.getenv("KF_REMOTE_POLICY") or os.getenv("KF_REVIEW_POLICY")
        if not source.is_file() or not path:
            cli.error("Run in the installed home service with its policy")
        policy = RemotePolicy.load(path)
        owner = owner_id(policy)
        name = label(args.name)
        with sqlite3.connect(source) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT id FROM people WHERE full_name=?", (name,)
            ).fetchall()
            if args.identity:
                person = str(args.identity)
                if (person,) not in rows:
                    cli.error("Identity and name do not agree")
            elif len(rows) > 1:
                cli.error("Supply the exact identity ID")
            elif rows:
                person = rows[0][0]
            elif args.enable:
                person = str(uuid4())
                db.execute("INSERT INTO people VALUES(?,?)", (person, name))
            else:
                cli.error("Unknown identity")
            prior = db.execute(
                "SELECT owner FROM photo_reference_people WHERE person=?", (person,)
            ).fetchone()
            if prior and prior[0] != owner:
                cli.error("Identity belongs to another owner")
            db.execute(
                "INSERT OR IGNORE INTO photo_reference_people VALUES(?,?)",
                (person, owner),
            )
            db.execute(
                """INSERT INTO matching_participants VALUES(?,?,?,?,?) ON CONFLICT(person) DO UPDATE SET
                face=excluded.face,body=excluded.body,approved_at=excluded.approved_at WHERE owner=excluded.owner""",
                (
                    person,
                    owner,
                    int("face" in args.enable),
                    int("body" in args.enable),
                    timestamp(),
                ),
            )
            if "body" not in args.enable:
                db.execute("DELETE FROM person_body_samples WHERE person=?", (person,))
            if "face" not in args.enable:
                db.execute(
                    "DELETE FROM samples WHERE id IN (SELECT sample FROM ring_refs WHERE person=? AND owner=?)",
                    (person, owner),
                )
                db.execute("UPDATE metadata SET gallery_revision=gallery_revision+1")
            db.execute(
                "INSERT INTO matching_consent_events VALUES(?,?,?,?,?)",
                (
                    person,
                    owner,
                    timestamp(),
                    int("face" in args.enable),
                    int("body" in args.enable),
                ),
            )
        print(json.dumps({"personId": person, "enabled": args.enable}))
        return
    if args.command in {"prune", "forget", "delete-ring-snapshot"}:
        print(
            json.dumps(
                maintain(
                    source,
                    forget=getattr(args, "person_id", None),
                    apply=args.apply,
                    ring_snapshot=getattr(args, "snapshot", None),
                )
            )
        )
        return
    if not source.is_file() or args.path.exists():
        cli.error("Source must exist and backup destination must be a new file")
    with sqlite3.connect(source) as db, sqlite3.connect(args.path) as target:
        db.backup(target)
        if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Backup failed integrity check")
    print(json.dumps({"path": str(args.path), "bytes": args.path.stat().st_size}))


if __name__ == "__main__":
    main()
