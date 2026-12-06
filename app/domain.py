"""Domain rules for handoff-disk verification permits.

Vocabulary
----------
Round     one shooting round for one camera card (card_number + round_no).
Disk      physical medium (e.g. A/B) that should hold a copy of the round.
Ticket    verification sheet issued per (round, disk, generation).
          Returning a disk (退盘/重拷) bumps its generation and revokes every
          ticket issued for the old generation.
Manifest  the file list the material clerk submits against a ticket.
Permit    wipe authorisation, issued only when two distinct disks each hold a
          complete, checksum-clean copy of the same round.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def normalise_rel_path(raw: str) -> str:
    """Accept POSIX-style relative paths only; reject traversal and absolutes."""
    if not isinstance(raw, str):
        raise ValueError("rel_path must be a string")
    path = raw.strip()
    if not path:
        raise ValueError("rel_path must not be empty")
    if "\\" in path:
        raise ValueError(f"rel_path must use '/' separators: {raw!r}")
    if path.startswith("/"):
        raise ValueError(f"rel_path must be relative: {raw!r}")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"rel_path contains an empty, '.' or '..' segment: {raw!r}")
    return path


def normalise_sha(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError("sha256 must be a string")
    value = raw.strip().lower()
    if not SHA256_RE.match(value):
        raise ValueError("sha256 must be 64 lowercase hex characters")
    return value


def prepare_files(files: list[dict]) -> dict[str, str]:
    if not isinstance(files, list):
        raise DomainError(422, "invalid_files", "'files' must be a list")
    prepared: dict[str, str] = {}
    for item in files:
        if not isinstance(item, dict):
            raise DomainError(422, "invalid_file_entry", "each file entry must be an object")
        try:
            rel = normalise_rel_path(item["rel_path"])
            sha = normalise_sha(item["sha256"])
        except KeyError as exc:
            raise DomainError(422, "invalid_file_entry", f"missing field {exc}") from exc
        except ValueError as exc:
            raise DomainError(422, "invalid_file_entry", str(exc)) from exc
        if rel in prepared:
            raise DomainError(422, "duplicate_rel_path", f"rel_path {rel!r} listed twice")
        prepared[rel] = sha
    if not prepared:
        raise DomainError(422, "empty_manifest", "at least one file is required")
    return prepared


class DomainError(Exception):
    def __init__(self, status_code: int, code: str, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail


class Service:
    def __init__(self, db):
        self.db = db

    # -- rounds ---------------------------------------------------------
    def register_round(self, card_number: str, round_no: int, files: list[dict]) -> dict:
        card_number = card_number.strip()
        if not card_number:
            raise DomainError(422, "invalid_card_number", "card_number must not be empty")
        if round_no < 1:
            raise DomainError(422, "invalid_round_no", "round_no must be >= 1")
        prepared = prepare_files(files)

        with self.db.write() as conn:
            existing = conn.execute(
                "SELECT id FROM rounds WHERE card_number=? AND round_no=?",
                (card_number, round_no),
            ).fetchone()
            if existing:
                raise DomainError(
                    409, "round_exists",
                    f"card {card_number!r} round {round_no} is already registered",
                )
            cur = conn.execute(
                "INSERT INTO rounds (card_number, round_no, created_at) VALUES (?,?,?)",
                (card_number, round_no, utcnow()),
            )
            round_id = cur.lastrowid
            conn.executemany(
                "INSERT INTO source_files (round_id, rel_path, sha256) VALUES (?,?,?)",
                [(round_id, rel, sha) for rel, sha in prepared.items()],
            )
        return {
            "round_id": round_id,
            "card_number": card_number,
            "round_no": round_no,
            "source_file_count": len(prepared),
        }

    # -- tickets --------------------------------------------------------
    def issue_ticket(self, card_number: str, round_no: int, disk_id: str) -> dict:
        disk_id = disk_id.strip()
        if not disk_id:
            raise DomainError(422, "invalid_disk_id", "disk_id must not be empty")

        with self.db.write() as conn:
            rnd = self._round(conn, card_number, round_no)
            state = self._disk_state(conn, rnd["id"], disk_id, create=True)
            existing = conn.execute(
                "SELECT * FROM tickets WHERE round_id=? AND disk_id=? AND generation=?",
                (rnd["id"], disk_id, state["generation"]),
            ).fetchone()
            if existing:
                raise DomainError(
                    409, "ticket_exists",
                    f"disk {disk_id!r} already has ticket {existing['id']} "
                    f"({existing['state']}) for generation {state['generation']}; "
                    f"return the disk to reissue",
                )
            ticket_id = new_id("tk")
            conn.execute(
                "INSERT INTO tickets (id, round_id, disk_id, generation, state, created_at) "
                "VALUES (?,?,?,?, 'open', ?)",
                (ticket_id, rnd["id"], disk_id, state["generation"], utcnow()),
            )
            expected_count = conn.execute(
                "SELECT COUNT(*) AS n FROM source_files WHERE round_id=?", (rnd["id"],)
            ).fetchone()["n"]
        return {
            "ticket_id": ticket_id,
            "round_id": rnd["id"],
            "card_number": card_number,
            "round_no": round_no,
            "disk_id": disk_id,
            "generation": state["generation"],
            "state": "open",
            "expected_file_count": expected_count,
        }

    # -- manifests ------------------------------------------------------
    def submit_manifest(self, ticket_id: str, files: list[dict]) -> dict:
        prepared = prepare_files(files)

        with self.db.write() as conn:
            ticket = conn.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
            if not ticket:
                raise DomainError(404, "ticket_not_found", f"no ticket {ticket_id!r}")
            if ticket["state"] == "revoked":
                raise DomainError(
                    409,
                    "ticket_revoked",
                    f"ticket {ticket_id} was revoked at {ticket['revoked_at']} "
                    f"({ticket['revoke_reason']}); obtain a new sheet",
                )
            state = conn.execute(
                "SELECT * FROM disk_states WHERE round_id=? AND disk_id=?",
                (ticket["round_id"], ticket["disk_id"]),
            ).fetchone()
            if ticket["generation"] != state["generation"]:
                raise DomainError(
                    409,
                    "stale_ticket",
                    f"ticket {ticket_id} belongs to generation {ticket['generation']} "
                    f"but disk {ticket['disk_id']} is now at generation {state['generation']}",
                )
            if ticket["state"] != "open":
                raise DomainError(
                    409,
                    "ticket_already_submitted",
                    f"ticket {ticket_id} was already submitted at {ticket['submitted_at']}",
                )

            conn.executemany(
                "INSERT INTO manifest_files (ticket_id, rel_path, sha256) VALUES (?,?,?)",
                [(ticket_id, rel, sha) for rel, sha in prepared.items()],
            )
            checked_at = utcnow()
            conn.execute(
                "UPDATE tickets SET submitted_at=? WHERE id=?", (checked_at, ticket_id),
            )
            verdict = self._evaluate(conn, ticket["round_id"], ticket_id)
            conn.execute(
                "UPDATE tickets SET state=?, missing_count=?, mismatch_count=?, extra_count=? "
                "WHERE id=?",
                (
                    verdict["state"],
                    verdict["missing_count"],
                    verdict["mismatch_count"],
                    verdict["extra_count"],
                    ticket_id,
                ),
            )
        verdict.update(
            {
                "ticket_id": ticket_id,
                "disk_id": ticket["disk_id"],
                "generation": ticket["generation"],
                "checked_at": checked_at,
            }
        )
        return verdict

    def _evaluate(self, conn, round_id: int, ticket_id: str) -> dict:
        expected = {
            r["rel_path"]: r["sha256"]
            for r in conn.execute(
                "SELECT rel_path, sha256 FROM source_files WHERE round_id=?", (round_id,)
            )
        }
        submitted = {
            r["rel_path"]: r["sha256"]
            for r in conn.execute(
                "SELECT rel_path, sha256 FROM manifest_files WHERE ticket_id=?", (ticket_id,)
            )
        }
        missing = sorted(set(expected) - set(submitted))
        extra = sorted(set(submitted) - set(expected))
        mismatch = sorted(
            p for p in set(expected) & set(submitted) if expected[p] != submitted[p]
        )
        complete = not missing and not mismatch and not extra
        return {
            "state": "verified_complete" if complete else "verified_incomplete",
            "complete": complete,
            "missing": missing,
            "mismatched": [
                {
                    "rel_path": p,
                    "expected_sha256": expected[p],
                    "submitted_sha256": submitted[p],
                }
                for p in mismatch
            ],
            "unexpected": extra,
            "missing_count": len(missing),
            "mismatch_count": len(mismatch),
            "extra_count": len(extra),
        }

    # -- disk return ----------------------------------------------------
    def return_disk(
        self, card_number: str, round_no: int, disk_id: str, note: str | None = None
    ) -> dict:
        disk_id = disk_id.strip()
        if not disk_id:
            raise DomainError(422, "invalid_disk_id", "disk_id must not be empty")

        with self.db.write() as conn:
            rnd = self._round(conn, card_number, round_no)
            state = self._disk_state(conn, rnd["id"], disk_id, create=False)
            if state is None:
                raise DomainError(
                    404, "disk_not_seen",
                    f"disk {disk_id!r} has no ticket history for this round",
                )
            old_gen = state["generation"]
            new_gen = old_gen + 1
            returned_at = utcnow()
            conn.execute(
                "UPDATE disk_states SET generation=?, returned_at=?, last_return_note=? "
                "WHERE round_id=? AND disk_id=?",
                (new_gen, returned_at, note, rnd["id"], disk_id),
            )
            doomed = conn.execute(
                "SELECT id FROM tickets WHERE round_id=? AND disk_id=? AND generation=? "
                "AND state != 'revoked'",
                (rnd["id"], disk_id, old_gen),
            ).fetchall()
            reason = f"disk returned for recopy (generation {old_gen} -> {new_gen})"
            conn.executemany(
                "UPDATE tickets SET state='revoked', revoked_at=?, revoke_reason=? WHERE id=?",
                [(returned_at, reason, row["id"]) for row in doomed],
            )
        return {
            "round_id": rnd["id"],
            "disk_id": disk_id,
            "revoked_ticket_ids": [row["id"] for row in doomed],
            "new_generation": new_gen,
            "returned_at": returned_at,
        }

    # -- card inspection ------------------------------------------------
    def inspect_card(self, card_number: str) -> dict:
        with self.db.read() as conn:
            rounds = conn.execute(
                "SELECT * FROM rounds WHERE card_number=? ORDER BY round_no", (card_number,)
            ).fetchall()
            if not rounds:
                raise DomainError(404, "card_not_found", f"no rounds for card {card_number!r}")
            return self._inspect(conn, rounds)

    def inspect_round(self, card_number: str, round_no: int) -> dict:
        with self.db.read() as conn:
            rnd = self._round(conn, card_number, round_no)
            return self._inspect(conn, [rnd])

    def _inspect(self, conn, rounds) -> dict:
        out = []
        for rnd in rounds:
            expected = {
                r["rel_path"]: r["sha256"]
                for r in conn.execute(
                    "SELECT rel_path, sha256 FROM source_files WHERE round_id=?", (rnd["id"],)
                )
            }
            permit_row = conn.execute(
                "SELECT id FROM permits WHERE round_id=?", (rnd["id"],)
            ).fetchone()
            states = conn.execute(
                "SELECT * FROM disk_states WHERE round_id=? ORDER BY disk_id", (rnd["id"],)
            ).fetchall()
            disks = []
            for st in states:
                live = conn.execute(
                    "SELECT * FROM tickets WHERE round_id=? AND disk_id=? "
                    "AND generation=? AND state != 'revoked'",
                    (rnd["id"], st["disk_id"], st["generation"]),
                ).fetchone()
                disk: dict[str, Any] = {
                    "disk_id": st["disk_id"],
                    "generation": st["generation"],
                    "returned_at": st["returned_at"],
                    "ticket_id": live["id"] if live else None,
                    "state": live["state"] if live else "no_live_ticket",
                    "verified": False,
                    "complete": False,
                    "missing": [],
                    "mismatched": [],
                    "unexpected": [],
                }
                if live is None:
                    disk["note"] = (
                        "no live verification sheet for the current generation "
                        "(not yet issued, or disk was returned and recopied)"
                    )
                elif live["state"] == "open":
                    disk["note"] = "sheet issued; no manifest submitted yet"
                else:
                    verdict = self._evaluate(conn, rnd["id"], live["id"])
                    disk.update(
                        {
                            "verified": True,
                            "complete": verdict["complete"],
                            "missing": verdict["missing"],
                            "mismatched": verdict["mismatched"],
                            "unexpected": verdict["unexpected"],
                            "checked_at": live["submitted_at"],
                        }
                    )
                disks.append(disk)
            out.append(
                {
                    "round_id": rnd["id"],
                    "card_number": rnd["card_number"],
                    "round_no": rnd["round_no"],
                    "source_file_count": len(expected),
                    "permit_id": permit_row["id"] if permit_row else None,
                    "disks": disks,
                }
            )
        return {"card_number": rounds[0]["card_number"], "rounds": out}

    # -- permits --------------------------------------------------------
    def issue_permit(
        self, card_number: str, round_no: int, disks: list[str] | None = None
    ) -> dict:
        with self.db.write() as conn:
            rnd = self._round(conn, card_number, round_no)
            existing = conn.execute(
                "SELECT * FROM permits WHERE round_id=?", (rnd["id"],)
            ).fetchone()
            if existing:
                raise DomainError(
                    409,
                    "permit_exists",
                    f"permit {existing['id']} was already issued for this round "
                    f"at {existing['issued_at']}",
                )

            eligible: dict[str, sqlite3.Row] = {}
            for row in conn.execute(
                """
                SELECT t.* FROM tickets t
                JOIN disk_states d
                  ON d.round_id = t.round_id AND d.disk_id = t.disk_id
                 AND d.generation = t.generation
                WHERE t.round_id = ? AND t.state = 'verified_complete'
                ORDER BY t.disk_id, t.submitted_at
                """,
                (rnd["id"],),
            ).fetchall():
                eligible.setdefault(row["disk_id"], row)

            if disks is not None:
                wanted = sorted(d.strip() for d in disks if d and d.strip())
                if len(wanted) != 2 or wanted[0] == wanted[1]:
                    raise DomainError(
                        422, "invalid_disk_pair", "exactly two distinct disk ids are required"
                    )
                lacking = [d for d in wanted if d not in eligible]
                if lacking:
                    raise DomainError(
                        409,
                        "disk_not_verified_complete",
                        f"disks not verified complete: {', '.join(lacking)}",
                    )
                chosen = wanted
            else:
                if len(eligible) < 2:
                    raise DomainError(
                        409,
                        "not_enough_verified_disks",
                        f"need two distinct disks verified complete; have {len(eligible)} "
                        f"({', '.join(sorted(eligible)) or 'none'})",
                    )
                if len(eligible) > 2:
                    raise DomainError(
                        409,
                        "ambiguous_disk_pair",
                        f"{len(eligible)} disks are verified complete; name the pair "
                        f"explicitly with 'disks'",
                    )
                chosen = sorted(eligible)

            a, b = chosen
            tk_a, tk_b = eligible[a], eligible[b]
            snapshot = {
                "round_id": rnd["id"],
                "card_number": rnd["card_number"],
                "round_no": rnd["round_no"],
                "disks": [
                    self._ticket_snapshot(conn, row) for row in (tk_a, tk_b)
                ],
            }
            permit_id = new_id("pm")
            issued_at = utcnow()
            conn.execute(
                "INSERT INTO permits (id, round_id, disk_a, disk_b, ticket_a, ticket_b, "
                "issued_at, snapshot_json) VALUES (?,?,?,?,?,?,?,?)",
                (
                    permit_id,
                    rnd["id"],
                    a,
                    b,
                    tk_a["id"],
                    tk_b["id"],
                    issued_at,
                    json.dumps(snapshot, sort_keys=True),
                ),
            )
        return {
            "permit_id": permit_id,
            "round_id": rnd["id"],
            "card_number": card_number,
            "round_no": round_no,
            "disks": [a, b],
            "tickets": [tk_a["id"], tk_b["id"]],
            "issued_at": issued_at,
        }

    def _ticket_snapshot(self, conn, tk: sqlite3.Row) -> dict:
        manifest = [
            dict(r)
            for r in conn.execute(
                "SELECT rel_path, sha256 FROM manifest_files WHERE ticket_id=? ORDER BY rel_path",
                (tk["id"],),
            )
        ]
        return {
            "disk_id": tk["disk_id"],
            "ticket_id": tk["id"],
            "generation": tk["generation"],
            "submitted_at": tk["submitted_at"],
            "file_count": len(manifest),
            "manifest": manifest,
        }

    def get_permit(self, permit_id: str) -> dict:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM permits WHERE id=?", (permit_id,)).fetchone()
        if not row:
            raise DomainError(404, "permit_not_found", f"no permit {permit_id!r}")
        evidence = json.loads(row["snapshot_json"])
        return {
            "permit_id": row["id"],
            "round_id": row["round_id"],
            "card_number": evidence["card_number"],
            "round_no": evidence["round_no"],
            "disks": [row["disk_a"], row["disk_b"]],
            "tickets": [row["ticket_a"], row["ticket_b"]],
            "issued_at": row["issued_at"],
            "evidence": evidence,
        }

    # -- helpers --------------------------------------------------------
    def _round(self, conn, card_number: str, round_no: int) -> sqlite3.Row:
        card_number = card_number.strip()
        rnd = conn.execute(
            "SELECT * FROM rounds WHERE card_number=? AND round_no=?", (card_number, round_no)
        ).fetchone()
        if not rnd:
            raise DomainError(
                404,
                "round_not_found",
                f"no round registered for card {card_number!r} round {round_no}",
            )
        return rnd

    def _disk_state(self, conn, round_id: int, disk_id: str, create: bool):
        state = conn.execute(
            "SELECT * FROM disk_states WHERE round_id=? AND disk_id=?", (round_id, disk_id)
        ).fetchone()
        if state is None and create:
            conn.execute(
                "INSERT INTO disk_states (round_id, disk_id, generation) VALUES (?,?,0)",
                (round_id, disk_id),
            )
            state = conn.execute(
                "SELECT * FROM disk_states WHERE round_id=? AND disk_id=?", (round_id, disk_id)
            ).fetchone()
        return state
