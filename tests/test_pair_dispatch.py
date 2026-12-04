"""Tests for paired backup-recording dispatch (RECORDING_PAIRS.md).

The service under test publishes policy 'choice'. These tests pin the
policy-neutral worked examples from the contract plus the choice-specific
narrowing, the edit gate, the strict original-occurrence eligibility,
idempotent re-claim and the ordinary take/apply hand-off.
"""

from edit.placements import Placement
from edit.splices import SceneLayout
from mix.levels import TrackLevel
from takes.pairs import evaluate_qualification

from tests.support import StudioCase, insert

PAIR_CANDIDATES = {
    'A': {'U': [0, 1], 'V': [1, 2]},
    'B': {'U': [0, 1], 'W': [2, 3]},
}


class RecordingPairsTests(StudioCase):
    def _three_frame_scene(self, scene='pair-example'):
        asset = self.asset([10, 20, 30], source='pair-example')
        first = self.edit([
            insert('dialogue', asset, index, index + 1, at=index)
            for index in range(3)
        ], scene=scene)
        return asset, first

    def _create_pair(self, pair_id, first, candidates=None, scene_note=None):
        return self.post('/recording-pairs', {
            'pair_id': pair_id,
            'revision_id': first['revision_id'],
            'candidates': PAIR_CANDIDATES if candidates is None else candidates,
        })

    def test_worked_example_remove_b_unique_window(self):
        _, first = self._three_frame_scene()
        created = self._create_pair(7, first)
        self.assertEqual(created['pair_id'], 7)
        self.assertEqual(created['revision_id'], first['revision_id'])
        self.assertEqual(created['policy'], 'choice')
        self.assertEqual(set(created['seats']), {'A', 'B'})
        # Choice policy at the intact first revision: every candidate that can
        # still join a disjoint pair is offered.
        self.assertEqual(created['seats']['A']['offered'], ['U', 'V'])
        self.assertEqual(created['seats']['B']['offered'], ['U', 'W'])
        self.assertIsNone(created['seats']['A']['claim'])
        self.assertIsNone(created['seats']['B']['claim'])

        second = self.edit([
            {'op': 'remove', 'track': 'dialogue', 'start': 2, 'end': 3},
        ], parent=first['revision_id'], scene='pair-example')
        self.assertEqual(second['revision_id'], first['revision_id'] + 1)

        view = self.get('/recording-pairs/7')
        self.assertEqual(view['revision_id'], second['revision_id'])
        self.assertEqual(view['policy'], 'choice')
        self.assertEqual(view['seats']['A']['offered'], ['V'])
        self.assertEqual(view['seats']['B']['offered'], ['U'])
        self.assertIsNone(view['seats']['A']['claim'])
        self.assertIsNone(view['seats']['B']['claim'])

        claim_a = self.post('/recording-pairs/7/claim', {
            'seat': 'A', 'candidate_id': 'V', 'revision_id': second['revision_id'],
        })
        take_a = claim_a['take_id']
        self.assertIsInstance(take_a, int)
        claim_b = self.post('/recording-pairs/7/claim', {
            'seat': 'B', 'candidate_id': 'U', 'revision_id': second['revision_id'],
        })
        take_b = claim_b['take_id']

        view = self.get('/recording-pairs/7')
        self.assertEqual(view['seats']['A']['offered'], [])
        self.assertEqual(view['seats']['B']['offered'], [])
        self.assertEqual(view['seats']['A']['claim'], {
            'candidate_id': 'V', 'revision_id': second['revision_id'], 'take_id': take_a,
        })
        self.assertEqual(view['seats']['B']['claim'], {
            'candidate_id': 'U', 'revision_id': second['revision_id'], 'take_id': take_b,
        })

        # Repeating the original successful parameters re-claims the same take.
        replay = self.post('/recording-pairs/7/claim', {
            'seat': 'A', 'candidate_id': 'V', 'revision_id': second['revision_id'],
        })
        self.assertEqual(replay['take_id'], take_a)
        # Changing either parameter on an existing claim is a 409.
        self.post('/recording-pairs/7/claim', {
            'seat': 'A', 'candidate_id': 'U', 'revision_id': second['revision_id'],
        }, 409)
        self.post('/recording-pairs/7/claim', {
            'seat': 'A', 'candidate_id': 'V', 'revision_id': first['revision_id'],
        }, 409)

        # Actors return the full registered window through the ordinary API.
        self.returned(take_a, [71])
        applied_a = self.apply(take_a)
        master_a = self.get(f"/masters/{applied_a['master_id']}")
        self.assertEqual(master_a['frames'], [10, 71])
        self.assertEqual(master_a['revision_id'], second['revision_id'])
        self.assertEqual(master_a['take']['take_id'], take_a)
        self.assertEqual(master_a['take']['issued_revision_id'], first['revision_id'])
        self.assertEqual(master_a['take']['window'], [1, 2])
        self.assertEqual(master_a['coverage'], [[1, 2]])

        self.returned(take_b, [82])
        applied_b = self.apply(take_b)
        master_b = self.get(f"/masters/{applied_b['master_id']}")
        self.assertEqual(master_b['frames'], [82, 20])
        self.assertEqual(master_b['revision_id'], second['revision_id'])
        self.assertEqual(master_b['take']['issued_revision_id'], first['revision_id'])
        self.assertEqual(master_b['take']['window'], [0, 1])
        self.assertEqual(master_b['coverage'], [[0, 1]])

        # A later ordinary version advances the header; the original claim
        # parameters still re-claim the same take (re-claim across versions).
        third = self.edit([
            {'op': 'level', 'track': 'dialogue', 'percent': 100, 'muted': False},
        ], parent=second['revision_id'], scene='pair-example')
        self.assertEqual(third['revision_id'], second['revision_id'] + 1)
        replay_across_version = self.post('/recording-pairs/7/claim', {
            'seat': 'A', 'candidate_id': 'V', 'revision_id': second['revision_id'],
        })
        self.assertEqual(replay_across_version['take_id'], take_a)
        # Replaying with the NEW version token is a changed parameter -> 409.
        self.post('/recording-pairs/7/claim', {
            'seat': 'A', 'candidate_id': 'V', 'revision_id': third['revision_id'],
        }, 409)

        # Restarting the service keeps the group, claims and idempotent replay.
        self.studio.restart()
        replay_after_restart = self.post('/recording-pairs/7/claim', {
            'seat': 'A', 'candidate_id': 'V', 'revision_id': second['revision_id'],
        })
        self.assertEqual(replay_after_restart['take_id'], take_a)
        self.assertEqual(self.get(f'/takes/{take_a}')['state'], 'adopted')
        self.assertEqual(self.get('/recording-pairs/7')['seats']['B']['claim']['take_id'], take_b)

    def test_remove_common_window_only_blocks_edit_and_keeps_header(self):
        _, first = self._three_frame_scene(scene='pair-common')
        self._create_pair(8, first)

        error = self.edit([
            {'op': 'remove', 'track': 'dialogue', 'start': 1, 'end': 3},
        ], parent=first['revision_id'], scene='pair-common', status=409)
        self.assertEqual(error['error'], 'conflict')

        self.assertEqual(self.get('/scenes/pair-common')['revision_id'], first['revision_id'])
        self.get(f"/revisions/{first['revision_id'] + 1}", 404)
        view = self.get('/recording-pairs/8')
        self.assertEqual(view['revision_id'], first['revision_id'])
        self.assertEqual(view['seats']['A']['offered'], ['U', 'V'])
        self.assertEqual(view['seats']['B']['offered'], ['U', 'W'])

    def test_equal_copy_replacement_cannot_keep_pair_feasible(self):
        asset, first = self._three_frame_scene(scene='pair-copy')
        self._create_pair(9, first)

        second = self.edit([
            {'op': 'remove', 'track': 'dialogue', 'start': 2, 'end': 3},
        ], parent=first['revision_id'], scene='pair-copy')
        self.assertEqual(second['revision_id'], first['revision_id'] + 1)

        # Remove the original V occurrence and replace it with a brand-new
        # occurrence of the same material at the same coordinate.
        replacement = [
            {'op': 'remove', 'track': 'dialogue', 'start': 1, 'end': 2},
            insert('dialogue', asset, 1, 2, at=1),
        ]
        error = self.edit(replacement, parent=second['revision_id'],
                          scene='pair-copy', status=409)
        self.assertEqual(error['error'], 'conflict')
        self.assertEqual(self.get('/scenes/pair-copy')['revision_id'], second['revision_id'])

        view = self.get('/recording-pairs/9')
        self.assertEqual(view['revision_id'], second['revision_id'])
        self.assertEqual(view['seats']['A']['offered'], ['V'])
        self.assertEqual(view['seats']['B']['offered'], ['U'])

    def test_complete_move_of_original_v_preserves_claim_and_provenance(self):
        _, first = self._three_frame_scene(scene='pair-move')
        self._create_pair(10, first)

        second = self.edit([
            {'op': 'remove', 'track': 'dialogue', 'start': 2, 'end': 3},
        ], parent=first['revision_id'], scene='pair-move')
        v_occurrence = next(
            item['occurrence_id'] for item in first['placements']
            if item['track'] == 'dialogue' and item['start'] == 1
        )
        third = self.edit([
            {'op': 'move', 'occurrence_id': v_occurrence, 'at': 2},
        ], parent=second['revision_id'], scene='pair-move')
        self.assertEqual(third['revision_id'], second['revision_id'] + 1)

        view = self.get('/recording-pairs/10')
        self.assertEqual(view['revision_id'], third['revision_id'])
        self.assertEqual(view['seats']['A']['offered'], ['V'])
        self.assertEqual(view['seats']['B']['offered'], ['U'])

        claim_a = self.post('/recording-pairs/10/claim', {
            'seat': 'A', 'candidate_id': 'V', 'revision_id': view['revision_id'],
        })
        self.returned(claim_a['take_id'], [71])
        applied = self.apply(claim_a['take_id'])
        master = self.get(f"/masters/{applied['master_id']}")
        # The moved original frame now sits at scene frame 2; frame 1 is a gap.
        self.assertEqual(master['frames'], [10, 0, 71])
        self.assertEqual(master['revision_id'], third['revision_id'])
        self.assertEqual(master['take']['issued_revision_id'], first['revision_id'])
        self.assertEqual(master['take']['window'], [1, 2])
        self.assertEqual(master['coverage'], [[2, 3]])
        span = master['take']['spans'][0]
        self.assertEqual(
            (span['occurrence_id'], span['start'], span['end'],
             span['take_start'], span['take_end']),
            (v_occurrence, 2, 3, 0, 1),
        )

    def test_first_claim_narrows_other_seat_without_new_version(self):
        _, first = self._three_frame_scene(scene='pair-narrow')
        self._create_pair(11, first)

        # At the creation version A may take U (paired with B's W).
        claim_a = self.post('/recording-pairs/11/claim', {
            'seat': 'A', 'candidate_id': 'U', 'revision_id': first['revision_id'],
        })
        view = self.get('/recording-pairs/11')
        self.assertEqual(view['revision_id'], first['revision_id'])
        self.assertEqual(view['seats']['A']['offered'], [])
        self.assertEqual(view['seats']['A']['claim']['candidate_id'], 'U')
        # B's U now intersects A's fixed U; only W survives.
        self.assertEqual(view['seats']['B']['offered'], ['W'])
        self.post('/recording-pairs/11/claim', {
            'seat': 'B', 'candidate_id': 'U', 'revision_id': first['revision_id'],
        }, 409)

        claim_b = self.post('/recording-pairs/11/claim', {
            'seat': 'B', 'candidate_id': 'W', 'revision_id': first['revision_id'],
        })
        self.returned(claim_a['take_id'], [71])
        master_a = self.get(f"/masters/{self.apply(claim_a['take_id'])['master_id']}")
        self.assertEqual(master_a['frames'], [71, 20, 30])
        self.returned(claim_b['take_id'], [82])
        master_b = self.get(f"/masters/{self.apply(claim_b['take_id'])['master_id']}")
        self.assertEqual(master_b['frames'], [10, 20, 82])

        # Duplicate group id is rejected.
        self.post('/recording-pairs', {
            'pair_id': 11, 'revision_id': first['revision_id'], 'candidates': PAIR_CANDIDATES,
        }, 409)
        # The scene is now fully signed, so a new group may be registered.
        new_candidates = {
            'A': {'X': [0, 1], 'Y': [1, 2]},
            'B': {'X': [0, 1], 'Z': [2, 3]},
        }
        created = self.post('/recording-pairs', {
            'pair_id': 12, 'revision_id': first['revision_id'], 'candidates': new_candidates,
        })
        self.assertEqual(created['pair_id'], 12)
        # A second open group in the same scene is still forbidden.
        self.post('/recording-pairs', {
            'pair_id': 13, 'revision_id': first['revision_id'], 'candidates': new_candidates,
        }, 409)
        # The completed old group remains queryable with its original claims.
        old = self.get('/recording-pairs/11')
        self.assertEqual(old['seats']['A']['claim']['take_id'], claim_a['take_id'])
        self.assertEqual(old['seats']['B']['claim']['take_id'], claim_b['take_id'])

    def test_claimed_window_is_protected_before_signing_and_cut_after(self):
        _, first = self._three_frame_scene(scene='pair-guard')
        self._create_pair(50, first)

        claim_a = self.post('/recording-pairs/50/claim', {
            'seat': 'A', 'candidate_id': 'V', 'revision_id': first['revision_id'],
        })
        # Cutting A's claimed-but-unsigned original window is rejected and the
        # header stays at the first revision.
        self.edit([{'op': 'remove', 'track': 'dialogue', 'start': 1, 'end': 2}],
                  parent=first['revision_id'], scene='pair-guard', status=409)
        self.assertEqual(self.get('/scenes/pair-guard')['revision_id'], first['revision_id'])

        # Cutting B's unique W is still publishable: A's V is intact and U
        # remains a disjoint option for B.
        second = self.edit([
            {'op': 'remove', 'track': 'dialogue', 'start': 2, 'end': 3},
        ], parent=first['revision_id'], scene='pair-guard')
        self.returned(claim_a['take_id'], [71])
        applied_a = self.apply(claim_a['take_id'])
        self.assertEqual(applied_a['revision_id'], second['revision_id'])

        # After signing, A's original V may be cut; its registered interval
        # still excludes B's U? No: U=[0,1) is adjacent/disjoint to V=[1,2),
        # so B keeps U as a redeemable candidate.
        third = self.edit([
            {'op': 'remove', 'track': 'dialogue', 'start': 1, 'end': 2},
        ], parent=second['revision_id'], scene='pair-guard')
        view = self.get('/recording-pairs/50')
        self.assertEqual(view['revision_id'], third['revision_id'])
        self.assertEqual(view['seats']['B']['offered'], ['U'])
        claim_b = self.post('/recording-pairs/50/claim', {
            'seat': 'B', 'candidate_id': 'U', 'revision_id': view['revision_id'],
        })
        self.returned(claim_b['take_id'], [82])
        master_b = self.get(f"/masters/{self.apply(claim_b['take_id'])['master_id']}")
        self.assertEqual(master_b['frames'], [82])

    def test_multi_frame_complete_move_keeps_take_offsets(self):
        asset = self.asset([10, 20, 30, 40], source='long-line')
        first = self.edit([insert('dialogue', asset, 0, 4)], scene='pair-long')
        occurrence = first['placements'][0]['occurrence_id']
        candidates = {
            'A': {'full': [0, 4], 'left': [0, 2]},
            'B': {'right': [2, 4], 'mid': [1, 3]},
        }
        self.post('/recording-pairs', {
            'pair_id': 60, 'revision_id': first['revision_id'], 'candidates': candidates,
        })
        moved = self.edit([
            {'op': 'move', 'occurrence_id': occurrence, 'at': 4},
        ], parent=first['revision_id'], scene='pair-long')
        view = self.get('/recording-pairs/60')
        self.assertEqual(view['revision_id'], moved['revision_id'])
        self.assertEqual(view['seats']['A']['offered'], ['left'])
        self.assertEqual(view['seats']['B']['offered'], ['right'])

        claim_a = self.post('/recording-pairs/60/claim', {
            'seat': 'A', 'candidate_id': 'left', 'revision_id': view['revision_id'],
        })
        self.returned(claim_a['take_id'], [71, 72])
        applied = self.apply(claim_a['take_id'])
        master = self.get(f"/masters/{applied['master_id']}")
        self.assertEqual(master['frames'], [0, 0, 0, 0, 71, 72, 30, 40])
        self.assertEqual(master['take']['window'], [0, 2])
        self.assertEqual([
            (span['start'], span['end'], span['take_start'], span['take_end'])
            for span in master['take']['spans']
        ], [(4, 6, 0, 2)])

    def test_creation_and_claim_error_statuses(self):
        _, first = self._three_frame_scene(scene='pair-errors')
        # Unknown base revision at creation is 404.
        self.post('/recording-pairs', {
            'pair_id': 20, 'revision_id': 999, 'candidates': PAIR_CANDIDATES,
        }, 404)

        malformed = [
            {'pair_id': 21, 'revision_id': first['revision_id'],
             'candidates': {'A': {'U': [0, 1], 'V': [1, 2]}, 'B': {'U': [0, 1]}}},
            {'pair_id': 22, 'revision_id': first['revision_id'],
             'candidates': {'A': {'U': [0, 1], 'V': [1, 2], 'X': [0, 1]},
                            'B': {'U': [0, 1], 'W': [2, 3]}}},
            {'pair_id': 23, 'revision_id': first['revision_id'],
             'candidates': {'A': {'': [0, 1], 'V': [1, 2]},
                            'B': {'U': [0, 1], 'W': [2, 3]}}},
            {'pair_id': 24, 'revision_id': first['revision_id'],
             'candidates': {'A': {'U': [0], 'V': [1, 2]},
                            'B': {'U': [0, 1], 'W': [2, 3]}}},
            {'pair_id': 25, 'revision_id': first['revision_id'],
             'candidates': {'A': {'U': [0, 4], 'V': [1, 2]},
                            'B': {'U': [0, 1], 'W': [2, 3]}}},
            {'pair_id': 26, 'revision_id': first['revision_id'],
             'candidates': {'A': {'U': [0, True], 'V': [1, 2]},
                            'B': {'U': [0, 1], 'W': [2, 3]}}},
            {'pair_id': 27, 'revision_id': first['revision_id'], 'candidates': []},
            {'pair_id': 'x', 'revision_id': first['revision_id'],
             'candidates': PAIR_CANDIDATES},
        ]
        for body in malformed:
            self.post('/recording-pairs', body, 400)

        # A window crossing a dialogue gap is invalid even inside scene bounds.
        gap_asset = self.asset([10, 20], source='gap-line')
        gap_revision = self.edit([
            insert('dialogue', gap_asset, 0, 1, at=0),
            insert('dialogue', gap_asset, 1, 2, at=2),
        ], scene='pair-gap')
        self.post('/recording-pairs', {
            'pair_id': 30, 'revision_id': gap_revision['revision_id'],
            'candidates': {
                'A': {'U': [0, 3], 'V': [0, 1]},
                'B': {'U': [0, 1], 'W': [2, 3]},
            },
        }, 400)

        # Publish a newer version, then creating on the stale base is 409.
        second = self.edit([
            {'op': 'level', 'track': 'dialogue', 'percent': 100, 'muted': False},
        ], parent=first['revision_id'], scene='pair-errors')
        self.post('/recording-pairs', {
            'pair_id': 40, 'revision_id': first['revision_id'], 'candidates': PAIR_CANDIDATES,
        }, 409)
        created = self._create_pair(40, second)

        self.get('/recording-pairs/999', 404)
        self.post('/recording-pairs/999/claim', {
            'seat': 'A', 'candidate_id': 'U', 'revision_id': second['revision_id'],
        }, 404)
        self.post('/recording-pairs/40/claim', {
            'seat': 'C', 'candidate_id': 'U', 'revision_id': second['revision_id'],
        }, 400)
        self.post('/recording-pairs/40/claim', {
            'seat': 'A', 'candidate_id': 7, 'revision_id': second['revision_id'],
        }, 400)
        # Expired query version token.
        self.post('/recording-pairs/40/claim', {
            'seat': 'A', 'candidate_id': 'U', 'revision_id': first['revision_id'],
        }, 409)
        # A well-formed but unregistered candidate id is an invalid request.
        self.post('/recording-pairs/40/claim', {
            'seat': 'A', 'candidate_id': 'GHOST', 'revision_id': second['revision_id'],
        }, 400)
        # The valid claim against the current version succeeds.
        claim = self.post('/recording-pairs/40/claim', {
            'seat': 'A', 'candidate_id': 'U', 'revision_id': second['revision_id'],
        })
        self.assertGreater(claim['take_id'], 0)


class EligibilityWhiteBoxTests(StudioCase):
    """Direct checks of the strict original-frame chain rules."""

    def _layout(self, placements):
        return SceneLayout(48000, tuple(placements), {}, 100)

    def _candidates(self, window=(0, 6)):
        return {'A': {'C': window}, 'B': {'D': (0, 1)}}

    def test_complete_move_is_qualified(self):
        base = self._layout([Placement(1, 'dialogue', 1, 0, 6, 0)])
        moved = self._layout([Placement(1, 'dialogue', 1, 0, 6, 4)])
        qualified = evaluate_qualification(base, self._candidates(), moved)
        self.assertTrue(qualified['A']['C'])

    def test_identical_copy_with_new_occurrence_does_not_count(self):
        base = self._layout([Placement(1, 'dialogue', 1, 0, 6, 0)])
        copied = self._layout([Placement(9, 'dialogue', 1, 0, 6, 0)])
        qualified = evaluate_qualification(base, self._candidates(), copied)
        self.assertFalse(qualified['A']['C'])

    def test_removed_middle_frames_are_incomplete(self):
        base = self._layout([Placement(1, 'dialogue', 1, 0, 6, 0)])
        clipped = self._layout([
            Placement(1, 'dialogue', 1, 0, 2, 0),
            Placement(1, 'dialogue', 1, 4, 6, 4),
        ])
        qualified = evaluate_qualification(base, self._candidates(), clipped)
        self.assertFalse(qualified['A']['C'])

    def test_reordered_original_pieces_fail_order(self):
        base = self._layout([
            Placement(1, 'dialogue', 1, 0, 2, 0),
            Placement(2, 'dialogue', 1, 0, 2, 2),
        ])
        reordered = self._layout([
            Placement(2, 'dialogue', 1, 0, 2, 0),
            Placement(1, 'dialogue', 1, 0, 2, 2),
        ])
        candidates = {'A': {'C': (0, 4)}, 'B': {'D': (0, 1)}}
        qualified = evaluate_qualification(base, candidates, reordered)
        self.assertFalse(qualified['A']['C'])

    def test_adjacent_disjoint_windows_are_disjoint(self):
        from takes.pairs import windows_disjoint
        self.assertTrue(windows_disjoint((0, 1), (1, 2)))
        self.assertFalse(windows_disjoint((0, 2), (1, 3)))
