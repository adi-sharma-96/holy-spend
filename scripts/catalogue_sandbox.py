"""In-memory rehearsal only. No connection, filesystem or live writer."""

import sqlite3
from collections.abc import Sequence

from scripts.catalogue_audit import digest
from scripts.catalogue_replay import Row


class Sandbox:
    def __init__(self, owner: str, rows: list[Row]):
        self.owner = owner
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("""
        create table records(id text primary key, revision integer, fingerprint text, product text);
        create table events(seq integer primary key, change_id text, item text, reversal integer,
          before_key text, after_key text, revision integer, unique(change_id,reversal));
        """)
        with self.db:
            for r in rows:
                if r["user_id"] != owner:
                    raise ValueError("wrong owner")
                self.db.execute(
                    "insert into records values(?,?,?,?)",
                    (r["id"], r["evidence_revision"], digest(r), r["product_identity_key"]),
                )

    def rehearse(
        self,
        manifest: list[Row],
        selected: Sequence[str],
        *,
        reverse: bool = False,
        commit: bool = False,
        approvals: frozenset[str] = frozenset(),
    ) -> int:
        chosen = {c["change_id"]: c for c in manifest}
        if not selected or len(set(selected)) != len(selected) or len(chosen) != len(manifest):
            raise ValueError("explicit, unique selection required")
        changed = 0
        with self.db:
            for key in selected:
                if key not in chosen:
                    raise ValueError("unknown selection")
                c = chosen[key]
                if (
                    c.get("approval") != "approved"
                    or c.get("hypothetical_only")
                    or not c.get("supporting_evidence_available")
                    or digest((c, reverse)) not in approvals
                ):
                    raise ValueError("explicit approval required")
                if c["owner"] != self.owner or c["action"] not in {"proposed link", "proposed split"}:
                    raise ValueError("unsupported change")
                item = c["item"]
                old, new = c["previous"], c["proposed"]
                if digest((self.owner, item, c["action"], old, new, c["revision"], c["precondition"])) != key:
                    raise ValueError("changed manifest")
                events = self.db.execute("select reversal from events where change_id=?", (key,)).fetchall()
                if (int(reverse),) in events:
                    continue
                if reverse:
                    if not events:
                        raise ValueError("missing application")
                    old, new = new, old
                revision = c["revision"] + int(reverse)
                result = self.db.execute(
                    """update records set product=?, revision=revision+1
                    where id=? and revision=? and fingerprint=? and product is ?""",
                    (new, item, revision, c["precondition"], old),
                )
                if result.rowcount != 1:
                    raise ValueError("stale revision")
                self.db.execute(
                    "insert into events(change_id,item,reversal,before_key,after_key,revision) values(?,?,?,?,?,?)",
                    (key, item, reverse, old, new, revision + 1),
                )
                changed += 1
            if not commit:
                self.db.rollback()
        return changed
