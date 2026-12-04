"""Replay the three ordinary-take outcomes for the paired-recording example."""
import json
import sqlite3
from contextlib import closing

from takes import workbench
from takes.assignments import TakeConflict


def check(condition, evidence):
    if not condition:
        raise AssertionError(evidence)


def request(db, method, path, body=None):
    status, result = workbench.dispatch_json(db, method, path, body)
    check(status == (200 if method == "GET" else 201), (path, status, result))
    return json.loads(json.dumps(result))


def run(windows):
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA foreign_keys = ON")
        with db:
            workbench.initialize_assets(db)
            workbench.initialize_revisions(db)
            workbench.initialize_scenes(db)
            workbench.initialize_masters(db)
            workbench.initialize_assignments(db)
            workbench.initialize_receipts(db)
        asset = request(db, "POST", "/assets", {
            "source": "pair-example", "sample_rate": 48000, "frames": [10, 20, 30],
        })["asset_id"]
        first = request(db, "POST", "/edits", {
            "scene": "pair-example", "parent_revision_id": None,
            "instructions": [
                {"op": "insert", "track": "dialogue", "asset_id": asset,
                 "source_start": index, "source_end": index + 1, "at": index}
                for index in range(3)
            ],
        })["revision_id"]
        take_ids = [
            request(db, "POST", "/takes", {"revision_id": first, "start": start, "end": end})["take_id"]
            for start, end in windows
        ]
        second = request(db, "POST", "/edits", {
            "scene": "pair-example", "parent_revision_id": first,
            "instructions": [{"op": "remove", "track": "dialogue", "start": 2, "end": 3}],
        })["revision_id"]
        check(request(db, "GET", "/scenes/pair-example")["revision_id"] == second, second)
        outcomes = []
        for take_id, frame in zip(take_ids, (71, 82)):
            request(db, "POST", "/takes/return", {"take_id": take_id, "frames": [frame]})
            try:
                signed = request(db, "POST", "/takes/apply", {"take_id": take_id})
            except TakeConflict:
                saved = request(db, "GET", f"/takes/{take_id}")
                check(saved["state"] == "received" and saved["master_id"] is None, saved)
                outcomes.append({"state": saved["state"]})
                continue
            master = request(db, "GET", "/masters/{}".format(signed["master_id"]))
            check(master["revision_id"] == second and master["take"]["issued_revision_id"] == first, master)
            check(master["take"]["take_id"] == take_id, master)
            outcomes.append({"window": master["take"]["window"], "frames": master["frames"]})
        return outcomes


def main():
    cases = (
        ("both_U", ((0, 1), (0, 1)), [
            {"window": [0, 1], "frames": [71, 20]}, {"window": [0, 1], "frames": [82, 20]},
        ]),
        ("preassigned_U_W", ((0, 1), (2, 3)), [
            {"window": [0, 1], "frames": [71, 20]}, {"state": "received"},
        ]),
        ("manual_V_U", ((1, 2), (0, 1)), [
            {"window": [1, 2], "frames": [10, 71]}, {"window": [0, 1], "frames": [82, 20]},
        ]),
    )
    for label, windows, expected in cases:
        actual = run(windows)
        check(actual == expected, (label, actual, expected))
        print(json.dumps({"case": label, "takes": actual}))


if __name__ == "__main__":
    main()
