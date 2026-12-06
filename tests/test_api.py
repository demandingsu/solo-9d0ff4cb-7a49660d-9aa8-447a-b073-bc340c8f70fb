"""Behavioural tests for the handoff-disk verification API."""

from __future__ import annotations

import hashlib
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import create_app  # noqa: E402


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


FILES = {
    "DCIM/100CANON/IMG_0001.CR3": sha("clip one"),
    "DCIM/100CANON/IMG_0002.CR3": sha("clip two"),
    "DCIM/100CANON/IMG_0003.CR3": sha("clip three"),
    "AUDIO/TAKE_01.WAV": sha("take one"),
}


@pytest.fixture()
def client(tmp_path):
    db_path = tmp_path / "test.sqlite3"
    test_app = create_app(str(db_path))
    with TestClient(test_app) as c:
        yield c


def register(client, round_no=1, card="CARD-A01", files=None):
    payload = files if files is not None else FILES
    resp = client.post(
        "/rounds",
        json={
            "card_number": card,
            "round_no": round_no,
            "files": [{"rel_path": p, "sha256": s} for p, s in payload.items()],
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def ticket(client, disk, round_no=1, card="CARD-A01"):
    resp = client.post(
        "/tickets", json={"card_number": card, "round_no": round_no, "disk_id": disk}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def submit(client, ticket_id, files):
    return client.post(
        "/tickets/{}/manifest".format(ticket_id),
        json={"files": [{"rel_path": p, "sha256": s} for p, s in files.items()]},
    )


def verify_complete(client, disk, card="CARD-A01", round_no=1, files=None):
    files = files if files is not None else FILES
    tk = ticket(client, disk, round_no=round_no, card=card)
    resp = submit(client, tk["ticket_id"], files)
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "verified_complete", resp.json()
    return tk


def test_register_and_duplicate_round(client):
    register(client)
    resp = client.post(
        "/rounds",
        json={
            "card_number": "CARD-A01",
            "round_no": 1,
            "files": [{"rel_path": "a.bin", "sha256": sha("a")}],
        },
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "round_exists"


def test_ticket_is_per_disk_and_one_live_per_generation(client):
    register(client)
    a = ticket(client, "A")
    b = ticket(client, "B")
    assert a["ticket_id"] != b["ticket_id"]
    assert a["expected_file_count"] == len(FILES)
    again = client.post(
        "/tickets", json={"card_number": "CARD-A01", "round_no": 1, "disk_id": "A"}
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "ticket_exists"


def test_manifest_detects_missing_and_mismatch_per_disk(client):
    register(client)
    a_files = dict(FILES)
    a_missing = "AUDIO/TAKE_01.WAV"
    a_files.pop(a_missing)
    b_files = dict(FILES)
    b_mismatch = "DCIM/100CANON/IMG_0002.CR3"
    b_files[b_mismatch] = sha("corrupted copy")
    b_missing = "DCIM/100CANON/IMG_0003.CR3"
    b_files.pop(b_missing)

    ta = ticket(client, "A")
    tb = ticket(client, "B")
    va = submit(client, ta["ticket_id"], a_files).json()
    vb = submit(client, tb["ticket_id"], b_files).json()

    assert va["state"] == "verified_incomplete"
    assert va["missing"] == [a_missing]
    assert va["mismatched"] == []
    assert va["unexpected"] == []

    assert vb["state"] == "verified_incomplete"
    assert vb["missing"] == [b_missing]
    assert vb["mismatched"][0]["rel_path"] == b_mismatch
    assert vb["mismatched"][0]["expected_sha256"] == FILES[b_mismatch]
    assert vb["mismatched"][0]["submitted_sha256"] == b_files[b_mismatch]

    card = client.get("/cards/CARD-A01").json()
    round1 = card["rounds"][0]
    disks = {d["disk_id"]: d for d in round1["disks"]}
    assert disks["A"]["missing"] == [a_missing]
    assert disks["B"]["missing"] == [b_missing]
    assert disks["B"]["mismatched"][0]["rel_path"] == b_mismatch
    assert disks["A"]["complete"] is False and disks["B"]["complete"] is False

    permit = client.post(
        "/permits", json={"card_number": "CARD-A01", "round_no": 1}
    )
    assert permit.status_code == 409
    assert permit.json()["error"]["code"] == "not_enough_verified_disks"


def test_permit_requires_two_distinct_complete_disks(client):
    register(client)
    ta = verify_complete(client, "A")
    resp = client.post("/permits", json={"card_number": "CARD-A01", "round_no": 1})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "not_enough_verified_disks"

    tb = verify_complete(client, "B")
    resp = client.post("/permits", json={"card_number": "CARD-A01", "round_no": 1})
    assert resp.status_code == 201, resp.text
    permit = resp.json()
    assert sorted(permit["disks"]) == ["A", "B"]
    assert sorted(permit["tickets"]) == sorted([ta["ticket_id"], tb["ticket_id"]])

    # A second permit for the same round is refused.
    again = client.post("/permits", json={"card_number": "CARD-A01", "round_no": 1})
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "permit_exists"

    # The permit retains both verification sheets verbatim.
    detail = client.get("/permits/{}".format(permit["permit_id"]))
    assert detail.status_code == 200
    evidence = detail.json()["evidence"]
    assert [d["disk_id"] for d in evidence["disks"]] == ["A", "B"]
    for snap in evidence["disks"]:
        manifest = {f["rel_path"]: f["sha256"] for f in snap["manifest"]}
        assert manifest == FILES
        assert snap["file_count"] == len(FILES)
        assert snap["generation"] == 0


def test_return_revokes_old_ticket_and_late_submission_is_rejected(client):
    register(client)
    old_ticket = ticket(client, "A")
    submit(client, old_ticket["ticket_id"], FILES)  # complete on generation 0
    returned = client.post(
        "/returns",
        json={"card_number": "CARD-A01", "round_no": 1, "disk_id": "A", "note": "重拷"},
    )
    assert returned.status_code == 200
    body = returned.json()
    assert body["new_generation"] == 1
    assert old_ticket["ticket_id"] in body["revoked_ticket_ids"]

    # A late clerk submits the old sheet after the disk was returned.
    late = submit(client, old_ticket["ticket_id"], FILES)
    assert late.status_code == 409
    assert late.json()["error"]["code"] == "ticket_revoked"

    # The revoked verification no longer counts toward a permit.
    verify_complete(client, "B")
    permit = client.post("/permits", json={"card_number": "CARD-A01", "round_no": 1})
    assert permit.status_code == 409
    assert permit.json()["error"]["code"] == "not_enough_verified_disks"

    # A new sheet for the recopied disk must be re-verified from scratch.
    fresh = ticket(client, "A")
    assert fresh["generation"] == 1
    assert fresh["ticket_id"] != old_ticket["ticket_id"]
    only_one = {"DCIM/100CANON/IMG_0001.CR3": FILES["DCIM/100CANON/IMG_0001.CR3"]}
    incomplete = submit(client, fresh["ticket_id"], only_one).json()
    assert incomplete["state"] == "verified_incomplete"

    card = client.get("/cards/CARD-A01").json()
    disk_a = [d for d in card["rounds"][0]["disks"] if d["disk_id"] == "A"][0]
    assert disk_a["generation"] == 1
    assert disk_a["state"] == "verified_incomplete"
    assert "AUDIO/TAKE_01.WAV" in disk_a["missing"]


def test_explicit_disk_pair_and_ambiguity(client):
    register(client)
    for disk in ("A", "B", "C"):
        verify_complete(client, disk)
    # Without naming a pair, three complete disks are ambiguous.
    resp = client.post("/permits", json={"card_number": "CARD-A01", "round_no": 1})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "ambiguous_disk_pair"
    # Same disk named twice is not a valid pair.
    resp = client.post(
        "/permits", json={"card_number": "CARD-A01", "round_no": 1, "disks": ["A", "A"]}
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "invalid_disk_pair"
    # A valid explicit pair is accepted.
    resp = client.post(
        "/permits", json={"card_number": "CARD-A01", "round_no": 1, "disks": ["A", "C"]}
    )
    assert resp.status_code == 201
    assert sorted(resp.json()["disks"]) == ["A", "C"]


def test_manifest_validation_rejects_empty_duplicate_and_bad_paths(client):
    register(client)
    tk = ticket(client, "A")
    assert submit(client, tk["ticket_id"], {}).status_code == 422
    dup = client.post(
        "/tickets/{}/manifest".format(tk["ticket_id"]),
        json={
            "files": [
                {"rel_path": "a.bin", "sha256": sha("a")},
                {"rel_path": "a.bin", "sha256": sha("b")},
            ]
        },
    )
    assert dup.status_code == 422
    assert dup.json()["error"]["code"] == "duplicate_rel_path"
    bad = client.post(
        "/tickets/{}/manifest".format(tk["ticket_id"]),
        json={"files": [{"rel_path": "/abs/a.bin", "sha256": sha("a")}]},
    )
    assert bad.status_code == 422


def test_permit_blocks_late_resubmission_of_evidence_ticket(client):
    register(client)
    ta = verify_complete(client, "A")
    verify_complete(client, "B")
    permit = client.post("/permits", json={"card_number": "CARD-A01", "round_no": 1})
    assert permit.status_code == 201

    # Original verification result stays visible on the card.
    card = client.get("/cards/CARD-A01").json()
    disks = {d["disk_id"]: d for d in card["rounds"][0]["disks"]}
    assert disks["A"]["complete"] is True and disks["B"]["complete"] is True

    # A resubmission of an already-submitted evidence sheet is refused; the
    # permit's retained snapshot is what counts, not a later resubmission.
    again = submit(client, ta["ticket_id"], FILES)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "ticket_already_submitted"


def test_permit_snapshot_survives_subsequent_return(client):
    register(client)
    verify_complete(client, "A")
    verify_complete(client, "B")
    permit = client.post(
        "/permits", json={"card_number": "CARD-A01", "round_no": 1, "disks": ["A", "B"]}
    )
    assert permit.status_code == 201
    client.post(
        "/returns", json={"card_number": "CARD-A01", "round_no": 1, "disk_id": "A"}
    )
    detail = client.get("/permits/{}".format(permit.json()["permit_id"]))
    assert detail.status_code == 200
    evidence = detail.json()["evidence"]
    assert [d["disk_id"] for d in evidence["disks"]] == ["A", "B"]
    for snap in evidence["disks"]:
        manifest = {f["rel_path"]: f["sha256"] for f in snap["manifest"]}
        assert manifest == FILES


def test_card_number_reuse_requires_new_round_verification(client):
    register(client, round_no=1)
    verify_complete(client, "A", round_no=1)
    verify_complete(client, "B", round_no=1)
    permit1 = client.post("/permits", json={"card_number": "CARD-A01", "round_no": 1})
    assert permit1.status_code == 201

    # Card is wiped and reused for a new round with different content.
    new_files = {
        "DCIM/101CANON/IMG_0101.CR3": sha("round two clip"),
        "DCIM/101CANON/IMG_0102.CR3": sha("round two clip two"),
    }
    register(client, round_no=2, files=new_files)
    verify_complete(client, "A", round_no=2, files=new_files)
    # Round 2 needs its own second-disk verification even though round 1 had both.
    permit2 = client.post("/permits", json={"card_number": "CARD-A01", "round_no": 2})
    assert permit2.status_code == 409
    assert permit2.json()["error"]["code"] == "not_enough_verified_disks"
    verify_complete(client, "B", round_no=2, files=new_files)
    permit2 = client.post("/permits", json={"card_number": "CARD-A01", "round_no": 2})
    assert permit2.status_code == 201

    card = client.get("/cards/CARD-A01").json()
    assert [r["round_no"] for r in card["rounds"]] == [1, 2]
    # Round 1's permit evidence survives.
    detail = client.get("/permits/{}".format(permit1.json()["permit_id"]))
    assert detail.status_code == 200
    assert detail.json()["round_no"] == 1


def test_return_before_permit_blocks_issuance(client):
    register(client)
    verify_complete(client, "A")
    verify_complete(client, "B")
    # Return commits first, so the old evidence is revoked and issuance fails.
    client.post(
        "/returns",
        json={"card_number": "CARD-A01", "round_no": 1, "disk_id": "A"},
    )
    resp = client.post("/permits", json={"card_number": "CARD-A01", "round_no": 1})
    assert resp.status_code == 409


def test_permit_before_return_survives_return(client):
    register(client)
    verify_complete(client, "A")
    verify_complete(client, "B")
    permit = client.post(
        "/permits", json={"card_number": "CARD-A01", "round_no": 1, "disks": ["A", "B"]}
    )
    assert permit.status_code == 201
    # A return that happens after issuance does not retract the permit.
    client.post(
        "/returns",
        json={"card_number": "CARD-A01", "round_no": 1, "disk_id": "A"},
    )
    detail = client.get("/permits/{}".format(permit.json()["permit_id"]))
    assert detail.status_code == 200
    assert sorted(detail.json()["disks"]) == ["A", "B"]


def test_concurrent_permit_and_return_are_ordered_by_commit(client):
    """Race a permit issuance against a disk return.

    Whichever transaction acquires SQLite's writer lock first commits first:
    exactly one of the two orderings is observed, and state stays consistent.
    """
    register(client)
    verify_complete(client, "A")
    verify_complete(client, "B")

    barrier = threading.Barrier(2)
    results: dict[str, object] = {}

    def do_permit():
        barrier.wait()
        results["permit"] = client.post(
            "/permits", json={"card_number": "CARD-A01", "round_no": 1}
        )

    def do_return():
        barrier.wait()
        results["return"] = client.post(
            "/returns", json={"card_number": "CARD-A01", "round_no": 1, "disk_id": "A"}
        )

    threads = [threading.Thread(target=do_permit), threading.Thread(target=do_return)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    permit_resp = results["permit"]
    return_resp = results["return"]
    assert return_resp.status_code == 200
    assert permit_resp.status_code in (201, 409)

    card = client.get("/cards/CARD-A01").json()
    disk_a = [d for d in card["rounds"][0]["disks"] if d["disk_id"] == "A"][0]
    assert disk_a["generation"] == 1
    assert disk_a["state"] == "no_live_ticket"

    if permit_resp.status_code == 201:
        # Permit committed first; its evidence is generation 0.
        detail = client.get("/permits/{}".format(permit_resp.json()["permit_id"]))
        assert all(d["generation"] == 0 for d in detail.json()["evidence"]["disks"])
    else:
        assert permit_resp.json()["error"]["code"] == "not_enough_verified_disks"


def test_checksum_validation_and_path_traversal(client):
    resp = client.post(
        "/rounds",
        json={
            "card_number": "CARD-X",
            "round_no": 1,
            "files": [{"rel_path": "ok.bin", "sha256": "NOT-A-HASH"}],
        },
    )
    assert resp.status_code == 422
    resp = client.post(
        "/rounds",
        json={
            "card_number": "CARD-X",
            "round_no": 1,
            "files": [{"rel_path": "../escape.bin", "sha256": sha("x")}],
        },
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "invalid_file_entry"
