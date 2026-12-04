"""Paired backup-recording dispatch (成对补录派单).

Each scene may have at most one recording-pair group that is not fully signed
(both seats adopted). A group is created on the current formal revision and
registers two candidate original windows per seat (``A`` / 甲 and ``B`` / 乙).

The service publishes one fixed caliber, ``policy = 'choice'``: an unclaimed
seat may claim any registered candidate that still belongs to a feasible
pairing of two pairwise-disjoint original windows. The first claim fixes that
seat's original window (registered coordinates on the group's base revision)
and its ordinary take; the other seat's offer set narrows immediately.

Eligibility on a later revision is strict: every original dialogue frame of
the candidate must survive through the *same* original occurrence
(``occurrence_id`` plus asset), and the surviving frames must be complete,
contiguous in current scene coordinates and in the original order. A complete
move keeps eligibility; a copied occurrence (new occurrence id), even with
identical samples and position, cannot replace a missing original frame.
"""

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass

from edit.revisions import Revision, get_revision
from edit.scenes import read_scene_head
from takes.assignments import insert_assignment

SEATS = ('A', 'B')
POLICY = 'choice'


class PairConflict(Exception):
    """A pair request or edit conflicts with the current pair state (HTTP 409)."""


@dataclass(frozen=True)
class PairRecord:
    pair_id: int
    scene: str
    revision_id: int
    policy: str
    candidates: dict[str, dict[str, tuple[int, int]]]


@dataclass(frozen=True)
class ClaimRecord:
    pair_id: int
    seat: str
    candidate_id: str
    query_revision_id: int
    take_id: int
    take_state: str


def initialize_pairs(db: sqlite3.Connection) -> None:
    db.execute('''
        CREATE TABLE IF NOT EXISTS recording_pairs (
            id INTEGER PRIMARY KEY,
            scene TEXT NOT NULL,
            revision_id INTEGER NOT NULL REFERENCES revisions(id),
            policy TEXT NOT NULL,
            candidates TEXT NOT NULL
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS pair_claims (
            pair_id INTEGER NOT NULL REFERENCES recording_pairs(id),
            seat TEXT NOT NULL CHECK (seat IN ('A', 'B')),
            candidate_id TEXT NOT NULL,
            query_revision_id INTEGER NOT NULL,
            take_id INTEGER NOT NULL REFERENCES take_assignments(id),
            PRIMARY KEY (pair_id, seat)
        )
    ''')


def _positive_int(value: object, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f'{name} must be a positive integer')
    return value


def _pair_tables_present(db: sqlite3.Connection) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'recording_pairs'"
    ).fetchone()
    return row is not None


def _load_pair(db: sqlite3.Connection, pair_id: int) -> PairRecord | None:
    row = db.execute(
        'SELECT scene, revision_id, policy, candidates FROM recording_pairs WHERE id = ?',
        (pair_id,),
    ).fetchone()
    if row is None:
        return None
    scene, revision_id, policy, candidates_json = row
    raw = json.loads(candidates_json)
    candidates = {
        seat: {cid: (int(window[0]), int(window[1])) for cid, window in seat_map.items()}
        for seat, seat_map in raw.items()
    }
    return PairRecord(pair_id, scene, revision_id, policy, candidates)


def _require_pair(db: sqlite3.Connection, pair_id: int) -> PairRecord:
    record = _load_pair(db, pair_id)
    if record is None:
        raise KeyError(f'unknown recording pair {pair_id}')
    return record


def _load_claims(db: sqlite3.Connection, pair_id: int) -> dict[str, ClaimRecord]:
    rows = db.execute('''
        SELECT pc.seat, pc.candidate_id, pc.query_revision_id, pc.take_id, t.state
        FROM pair_claims AS pc
        JOIN take_assignments AS t ON t.id = pc.take_id
        WHERE pc.pair_id = ?
    ''', (pair_id,)).fetchall()
    return {
        seat: ClaimRecord(pair_id, seat, candidate_id, query_revision_id, take_id, state)
        for seat, candidate_id, query_revision_id, take_id, state in rows
    }


def _both_seats_signed(claims: dict[str, ClaimRecord]) -> bool:
    return all(
        claims.get(seat) is not None and claims[seat].take_state == 'adopted'
        for seat in SEATS
    )


def _dialogue_frame_owners(layout) -> dict[int, object]:
    """Map every dialogue scene frame to its unique current placement."""
    owners: dict[int, object] = {}
    for placement in layout.placements:
        if placement.track != 'dialogue':
            continue
        for frame in range(placement.start, placement.end):
            owners[frame] = placement
    return owners


def evaluate_qualification(base_layout, candidates: dict, current_layout) -> dict[str, dict[str, bool]]:
    """Return ``qualified[seat][candidate_id]`` for every registered candidate.

    A candidate is qualified exactly when its original dialogue frame chain
    (identity ``(occurrence_id, asset_id, source_frame)`` taken from the group
    base revision) survives in the current layout as one complete, contiguous,
    order-preserving run of the *same* occurrences.
    """
    base_owners = _dialogue_frame_owners(base_layout)
    current_by_identity: dict[tuple[int, int], list] = defaultdict(list)
    for placement in current_layout.placements:
        if placement.track == 'dialogue':
            current_by_identity[(placement.occurrence_id, placement.asset_id)].append(placement)

    qualified: dict[str, dict[str, bool]] = {}
    for seat, seat_candidates in candidates.items():
        qualified[seat] = {}
        for candidate_id, window in seat_candidates.items():
            start, end = window
            positions: list[int] = []
            intact = True
            for frame in range(start, end):
                owner = base_owners.get(frame)
                if owner is None:
                    intact = False
                    break
                source_frame = owner.source_start + (frame - owner.start)
                mapped_position: int | None = None
                for current in current_by_identity.get((owner.occurrence_id, owner.asset_id), ()):
                    if current.source_start <= source_frame < current.source_end:
                        position = current.start + (source_frame - current.source_start)
                        if mapped_position is not None and mapped_position != position:
                            intact = False
                            break
                        mapped_position = position
                if not intact or mapped_position is None:
                    intact = False
                    break
                positions.append(mapped_position)
            if not intact or not positions:
                qualified[seat][candidate_id] = False
                continue
            # Complete (every frame mapped), continuous and original order:
            # the mapped positions must be a consecutive increasing run.
            qualified[seat][candidate_id] = all(
                positions[k] == positions[0] + k for k in range(len(positions))
            )
    return qualified


def windows_disjoint(first: tuple[int, int], second: tuple[int, int]) -> bool:
    """Half-open intervals are disjoint when one ends at or before the other starts."""
    return first[1] <= second[0] or second[1] <= first[0]


def compute_offered(candidates: dict, qualified: dict,
                    claims: dict[str, ClaimRecord]) -> dict[str, list[str]]:
    """Choice policy: every unclaimed seat's candidates that can still finish a pair."""
    offered: dict[str, list[str]] = {}
    for seat in SEATS:
        if seat in claims:
            offered[seat] = []
            continue
        other = 'B' if seat == 'A' else 'A'
        claimable: list[str] = []
        for candidate_id, window in candidates[seat].items():
            if not qualified[seat].get(candidate_id, False):
                continue
            other_claim = claims.get(other)
            if other_claim is not None:
                # The other seat's fixed registered window is the exclusivity bound.
                fixed_window = candidates[other][other_claim.candidate_id]
                completable = windows_disjoint(window, fixed_window)
            else:
                completable = any(
                    qualified[other].get(other_id, False)
                    and windows_disjoint(window, other_window)
                    for other_id, other_window in candidates[other].items()
                )
            if completable:
                claimable.append(candidate_id)
        offered[seat] = sorted(claimable)
    return offered


def completion_exists(candidates: dict, qualified: dict,
                      claims: dict[str, ClaimRecord]) -> bool:
    """Whether both seats still have a mutually disjoint redeemable arrangement.

    Claimed seats are fixed to their registered candidate. A claimed but not yet
    adopted (unsigned) window must still be fully qualified; an adopted window
    may already have been cut but its registered interval still binds
    exclusivity. Unclaimed seats may choose any qualified candidate.
    """
    options: dict[str, tuple[str, ...]] = {}
    for seat in SEATS:
        claim = claims.get(seat)
        if claim is not None:
            if claim.take_state != 'adopted' and not qualified[seat].get(claim.candidate_id, False):
                return False
            options[seat] = (claim.candidate_id,)
        else:
            options[seat] = tuple(
                candidate_id for candidate_id in candidates[seat]
                if qualified[seat].get(candidate_id, False)
            )
    for candidate_a in options['A']:
        window_a = candidates['A'][candidate_a]
        for candidate_b in options['B']:
            window_b = candidates['B'][candidate_b]
            if windows_disjoint(window_a, window_b):
                return True
    return False


def normalize_candidates(value: object, base: Revision) -> dict[str, dict[str, tuple[int, int]]]:
    if not isinstance(value, dict) or set(value.keys()) != set(SEATS):
        raise ValueError("candidates must be an object with exactly the 'A' and 'B' keys")
    normalized: dict[str, dict[str, tuple[int, int]]] = {}
    frame_owners = _dialogue_frame_owners(base.layout)
    for seat in SEATS:
        seat_map = value[seat]
        if not isinstance(seat_map, dict) or len(seat_map) != 2:
            raise ValueError(f'candidates.{seat} must register exactly two candidate windows')
        entries: dict[str, tuple[int, int]] = {}
        for candidate_id, window in seat_map.items():
            if not isinstance(candidate_id, str) or not candidate_id:
                raise ValueError(f'candidate id for seat {seat} must be a non-empty string')
            if not isinstance(window, (list, tuple)) or len(window) != 2:
                raise ValueError(f'candidate {seat}.{candidate_id} must be a [start, end] array')
            start, end = window
            if type(start) is not int or type(end) is not int:
                raise ValueError(f'candidate {seat}.{candidate_id} coordinates must be integers')
            if not 0 <= start < end <= base.length:
                raise ValueError(
                    f'candidate {seat}.{candidate_id} window must be a non-empty interval '
                    'within the scene'
                )
            if any(frame_owners.get(frame) is None for frame in range(start, end)):
                raise ValueError(
                    f'candidate {seat}.{candidate_id} window must have dialogue on every frame'
                )
            entries[candidate_id] = (start, end)
        normalized[seat] = entries
    return normalized


def pair_view(db: sqlite3.Connection, pair_id: int) -> dict:
    record = _require_pair(db, pair_id)
    head = read_scene_head(db, record.scene)
    if head is None:
        raise PairConflict(f'scene {record.scene!r} has no current revision head')
    current = get_revision(db, head.revision_id)
    base = get_revision(db, record.revision_id)
    claims = _load_claims(db, pair_id)
    qualified = evaluate_qualification(base.layout, record.candidates, current.layout)
    offered = compute_offered(record.candidates, qualified, claims)
    seats: dict[str, dict] = {}
    for seat in SEATS:
        claim = claims.get(seat)
        if claim is None:
            seats[seat] = {'offered': offered[seat], 'claim': None}
        else:
            seats[seat] = {
                'offered': [],
                'claim': {
                    'candidate_id': claim.candidate_id,
                    'revision_id': claim.query_revision_id,
                    'take_id': claim.take_id,
                },
            }
    return {
        'pair_id': record.pair_id,
        'revision_id': current.revision_id,
        'policy': record.policy,
        'seats': seats,
    }


def create_recording_pair(db: sqlite3.Connection, pair_id: object, revision_id: object,
                          candidates: object) -> int:
    _positive_int(pair_id, 'pair_id')
    # get_revision validates the id type (400) and existence (404).
    with db:
        db.execute('BEGIN IMMEDIATE')
        base = get_revision(db, revision_id)
        normalized = normalize_candidates(candidates, base)
        head = read_scene_head(db, base.scene)
        if head is None or head.revision_id != base.revision_id:
            raise PairConflict(
                f'revision {base.revision_id} is not the current formal revision of '
                f'scene {base.scene!r}'
            )
        if db.execute('SELECT 1 FROM recording_pairs WHERE id = ?', (pair_id,)).fetchone():
            raise PairConflict(f'recording pair {pair_id} already exists')
        for (existing_id,) in db.execute(
            'SELECT id FROM recording_pairs WHERE scene = ? ORDER BY id', (base.scene,)
        ):
            if not _both_seats_signed(_load_claims(db, existing_id)):
                raise PairConflict(
                    f'scene {base.scene!r} already has an unfinished recording pair {existing_id}'
                )
        # Every registered window already carries full dialogue on the base
        # revision; creation still requires one pairwise-disjoint arrangement.
        all_qualified = {seat: {cid: True for cid in seat_map}
                         for seat, seat_map in normalized.items()}
        if not completion_exists(normalized, all_qualified, {}):
            raise PairConflict(
                'the registered candidates have no pairwise-disjoint feasible arrangement '
                'for seats A and B'
            )
        try:
            db.execute(
                'INSERT INTO recording_pairs(id, scene, revision_id, policy, candidates) '
                'VALUES (?, ?, ?, ?, ?)',
                (pair_id, base.scene, base.revision_id, POLICY, json.dumps(normalized)),
            )
        except sqlite3.IntegrityError as exc:
            raise PairConflict(f'recording pair {pair_id} already exists') from exc
    return pair_id


def claim_pair(db: sqlite3.Connection, pair_id: object, seat: object,
               candidate_id: object, revision_id: object) -> int:
    _positive_int(pair_id, 'pair_id')
    if seat not in SEATS:
        raise ValueError("seat must be 'A' or 'B'")
    if not isinstance(candidate_id, str) or not candidate_id:
        raise ValueError('candidate_id must be a non-empty string')
    _positive_int(revision_id, 'revision_id')

    with db:
        db.execute('BEGIN IMMEDIATE')
        record = _load_pair(db, pair_id)
        if record is None:
            raise KeyError(f'unknown recording pair {pair_id}')

        existing = _load_claims(db, pair_id).get(seat)
        if existing is not None:
            # Idempotent re-claim of the original successful parameters, even
            # after new revisions, adoption or process/database restart.
            if (existing.candidate_id == candidate_id
                    and existing.query_revision_id == revision_id):
                return existing.take_id
            raise PairConflict(
                f'seat {seat} already claimed with different candidate_id/revision_id parameters'
            )

        head = read_scene_head(db, record.scene)
        if head is None:
            raise PairConflict(f'scene {record.scene!r} has no current revision head')
        if revision_id != head.revision_id:
            raise PairConflict(
                'claim revision_id is expired; re-query GET /recording-pairs/{id} and '
                'submit the current revision_id'
            )
        if candidate_id not in record.candidates[seat]:
            raise ValueError(f'unknown candidate_id {candidate_id!r} for seat {seat}')

        current = get_revision(db, head.revision_id)
        base = get_revision(db, record.revision_id)
        claims = _load_claims(db, pair_id)
        qualified = evaluate_qualification(base.layout, record.candidates, current.layout)
        offered = compute_offered(record.candidates, qualified, claims)
        if candidate_id not in offered[seat]:
            raise PairConflict(
                f'candidate {candidate_id!r} is not currently claimable for seat {seat}'
            )

        start, end = record.candidates[seat][candidate_id]
        assignment = insert_assignment(db, record.revision_id, start, end)
        db.execute('''
            INSERT INTO pair_claims(pair_id, seat, candidate_id, query_revision_id, take_id)
            VALUES (?, ?, ?, ?, ?)
        ''', (pair_id, seat, candidate_id, revision_id, assignment.take_id))
        return assignment.take_id


def guard_edit_for_pairs(db: sqlite3.Connection, scene: str, new_layout) -> None:
    """Reject an ordinary edit that would destroy the last redeemable pair group.

    Runs inside the edit transaction after the whole instruction batch has been
    applied to the candidate layout and before the revision row/head are written.
    A scene without pair tables (e.g. a manually initialised direct-dispatch DB)
    is untouched.
    """
    if not _pair_tables_present(db):
        return
    pair_ids = [
        row[0]
        for row in db.execute(
            'SELECT id FROM recording_pairs WHERE scene = ? ORDER BY id', (scene,)
        )
    ]
    for pair_id in pair_ids:
        claims = _load_claims(db, pair_id)
        if _both_seats_signed(claims):
            continue
        record = _load_pair(db, pair_id)
        if record is None:
            continue
        base = get_revision(db, record.revision_id)
        qualified = evaluate_qualification(base.layout, record.candidates, new_layout)
        if not completion_exists(record.candidates, qualified, claims):
            raise PairConflict(
                f'edit would leave recording pair {pair_id} in scene {scene!r} without a '
                'disjoint redeemable candidate pair for both seats; revision header unchanged'
            )
