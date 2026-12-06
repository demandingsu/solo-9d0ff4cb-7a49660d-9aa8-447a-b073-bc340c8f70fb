"""End-to-end demonstration of the handoff-disk verification API.

Runs against a live server (``API_BASE`` default http://localhost:8000).
Demonstrates, in order:

1. registering a camera-card round with four source files,
2. disk A's sheet missing one file and disk B's sheet with one bad checksum,
3. the card inspection showing exactly what is missing / mismatched,
4. a disk return, followed by a late submission on the old sheet,
5. a fresh sheet per disk, both verifying complete, and permit issuance,
6. the permit retaining both verification manifests,
7. reusing the card number for a new round, which must be re-verified.

Only the Python standard library is used, so it can run anywhere.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("API_BASE", "http://localhost:8000").rstrip("/")
CARD = os.environ.get("DEMO_CARD", "CARD-DEMO-01")


def request(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def step(title: str) -> None:
    print(f"\n== {title} ==")


def show(status: int, body: dict, keys: tuple[str, ...] | None = None) -> None:
    label = "HTTP {}".format(status)
    if keys:
        body = {k: body.get(k) for k in keys}
    print(label, json.dumps(body, ensure_ascii=False, indent=2))


def main() -> int:
    sources = {
        "DCIM/100CANON/IMG_0001.CR3": sha("demo clip 1"),
        "DCIM/100CANON/IMG_0002.CR3": sha("demo clip 2"),
        "DCIM/100CANON/IMG_0003.CR3": sha("demo clip 3"),
        "AUDIO/TAKE_01.WAV": sha("demo audio"),
    }
    files_body = [{"rel_path": p, "sha256": s} for p, s in sources.items()]

    step("0. health")
    status, body = request("GET", "/healthz")
    show(status, body)

    step("1. register round 1 for card " + CARD)
    status, body = request(
        "POST", "/rounds",
        {"card_number": CARD, "round_no": 1, "files": files_body},
    )
    show(status, body)
    if status != 201:
        print("Round already exists from an earlier demo run; picking a new card id.")
        return main_variation()

    step("2. take a verification sheet per disk")
    tickets = {}
    for disk in ("A", "B"):
        status, body = request(
            "POST", "/tickets",
            {"card_number": CARD, "round_no": 1, "disk_id": disk},
        )
        show(status, body)
        tickets[disk] = body["ticket_id"]

    step("3. submit disk A (missing one file) and disk B (missing one + one checksum wrong)")
    a_files = [f for f in files_body if f["rel_path"] != "AUDIO/TAKE_01.WAV"]
    b_missing = "DCIM/100CANON/IMG_0003.CR3"
    b_files = [dict(f) for f in files_body if f["rel_path"] != b_missing]
    for f in b_files:
        if f["rel_path"] == "DCIM/100CANON/IMG_0002.CR3":
            f["sha256"] = sha("disk B bad copy")
    status_a, va = request("POST", f"/tickets/{tickets['A']}/manifest", {"files": a_files})
    show(status_a, va)
    status_b, vb = request("POST", f"/tickets/{tickets['B']}/manifest", {"files": b_files})
    show(status_b, vb)

    step("4. inspect the card: what each disk lacks / mismatches")
    status, card = request("GET", "/cards/" + CARD)
    show(status, card)

    step("5. return both disks for recopy; late old sheets are refused")
    for disk, old_ticket in tickets.items():
        status, body = request(
            "POST", "/returns",
            {"card_number": CARD, "round_no": 1, "disk_id": disk,
             "note": "重拷 {}".format(disk)},
        )
        show(status, body)
        status, body = request(
            "POST", f"/tickets/{old_ticket}/manifest", {"files": files_body},
        )
        show(status, body, keys=("error",))

    step("6. fresh sheets after the returns; both disks verify complete")
    fresh = {}
    for disk in ("A", "B"):
        status, body = request(
            "POST", "/tickets",
            {"card_number": CARD, "round_no": 1, "disk_id": disk},
        )
        show(status, body, keys=("ticket_id", "disk_id", "generation", "state"))
        fresh[disk] = body["ticket_id"]
        status, verdict = request(
            "POST", f"/tickets/{fresh[disk]}/manifest", {"files": files_body},
        )
        show(status, verdict, keys=("ticket_id", "disk_id", "state", "complete"))

    step("7. issue the wipe permit")
    status, permit = request(
        "POST", "/permits", {"card_number": CARD, "round_no": 1},
    )
    show(status, permit)

    step("8. fetch the permit; both evidence manifests are retained")
    status, detail = request("GET", "/permits/" + permit["permit_id"])
    print("HTTP", status, "evidence disk ids:",
          [d["disk_id"] for d in detail["evidence"]["disks"]],
          "file counts:", [d["file_count"] for d in detail["evidence"]["disks"]])
    for ev in detail["evidence"]["disks"]:
        stored = {f["rel_path"]: f["sha256"] for f in ev["manifest"]}
        print("  disk", ev["disk_id"], "matches source:", stored == sources)

    step("9. reuse the card number for round 2: it must be verified anew")
    round2 = {
        "DCIM/101CANON/IMG_0101.CR3": sha("round 2 clip 1"),
        "DCIM/101CANON/IMG_0102.CR3": sha("round 2 clip 2"),
    }
    status, body = request(
        "POST", "/rounds",
        {"card_number": CARD, "round_no": 2,
         "files": [{"rel_path": p, "sha256": s} for p, s in round2.items()]},
    )
    show(status, body)
    status, body = request(
        "POST", "/permits", {"card_number": CARD, "round_no": 2},
    )
    show(status, body, keys=("error",))
    print("\nDEMO COMPLETE")
    return 0


def main_variation() -> int:
    """Run again after a prior demo by moving the demo to a timestamped card."""
    import time

    global CARD
    CARD = "CARD-DEMO-{}".format(int(time.time()))
    print("Using card", CARD)
    return main()


if __name__ == "__main__":
    sys.exit(main())
