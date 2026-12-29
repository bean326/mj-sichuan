import copy
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from app import create_app


HANDS = [[1, -3, 5, -3], [-1, 5, -2, -2], [2, 7, -8, -1], [10, -1, 5, -14],
         [-1, 4, -6, 3], [-1, 5, 2, -6], [-2, 9, -12, 5], [3, -3, 0, 0]]


def running_totals(hands):
    return [[sum(row[seat] for row in hands[:end]) for seat in range(4)] for end in range(1, len(hands) + 1)]


class ScoringTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = create_app(Path(directory.name) / 'scores.db').test_client()
        self.result = {'round': 1, 'table': 3, 'confirmed': True, 'hands': copy.deepcopy(HANDS),
                       'cumulative': running_totals(HANDS), 'paperTotals': [11, 23, -16, -18],
                       'penalties': [[None] * 4 for row in range(3)], 'penaltiesReviewed': True,
                       'players': [{'code': str(seat), 'name': ''} for seat in range(1, 5)]}

    def test_rank_and_revision(self):
        with self.client.get('/') as page:
            self.assertEqual(page.status_code, 200)
        self.assertEqual(self.client.post('/api/results', json=self.result).status_code, 201)
        ranking = self.client.get('/api/standings').json['ranking']
        self.assertEqual([(player['code'], player['net']) for player in ranking], [('2', 4), ('1', 3), ('3', 2), ('4', 1)])
        self.assertEqual(self.client.post('/api/results', json=self.result).status_code, 409)
        self.result['revision'] = 1
        self.result['penalties'][0][1] = -12
        updated = self.client.post('/api/results', json=self.result).json
        self.assertEqual(updated['revision'], 2)
        self.assertEqual([player['adjustedTotal'] for player in updated['players']], [11, 11, -16, -18])
        self.assertEqual([player['points'] for player in updated['players']], [3.5, 3.5, 2, 1])
        self.assertEqual(self.client.post('/api/results', json=self.result).status_code, 409)
        ranking = self.client.get('/api/standings').json['ranking']
        self.assertEqual([player['rank'] for player in ranking], [1, 1, 3, 4])

    def test_rejects_unconfirmed_missing_and_bad_totals(self):
        for fields in ({'confirmed': False}, {'paperTotals': [1, 23, -16, -18]}, {'hands': [[None] * 4] * 8},
                       {'penaltiesReviewed': False}, {'cumulative': [[None] * 4] * 8}):
            self.assertEqual(self.client.post('/api/results', json={**self.result, **fields}).status_code, 422)
        self.assertEqual(self.client.get('/api/standings').json['ranking'], [])

    def test_blank_paper_totals_follow_last_played_cumulative(self):
        payload = {**self.result, 'hands': HANDS[:2], 'handNumbers': [1, 5],
                   'paperTotals': [None] * 4, 'cumulative': [[None] * 4, [0, 2, 3, -5]]}
        for fields in ({'paperTotals': [None, 0, None, None]}, {'paperTotals': [None] * 3},
                       {'cumulative': [[None] * 4, [0, 3, 2, -5]]},
                       {'cumulative': [[None] * 4, [0, 2, None, -5]]}):
            self.assertEqual(self.client.post('/api/results', json={**payload, **fields}).status_code, 422)
        for index, values in enumerate(([None] * 4, [0, None, None, -5], None), 1):
            result = self.client.post('/api/results', json={**payload, 'round': index, 'paperTotals': values})
            self.assertEqual(result.status_code, 201)
            self.assertEqual(result.json['paperTotals'], [0, 2, 3, -5])
            self.assertEqual(result.json['cumulative'][0], [None] * 4)
        self.assertTrue(all(record['paperTotals'] == [0, 2, 3, -5]
                            for record in self.client.get('/api/standings').json['records']))

    def test_optional_first_cumulative_stays_null_and_filled_cells_still_checked(self):
        for n, first in enumerate(([None]*4, [None, -3, None, -3]), 1):
            payload = copy.deepcopy(self.result)
            payload['round'] = n
            payload['cumulative'][0] = first
            result = self.client.post('/api/results', json=payload)
            self.assertEqual(result.status_code, 201)
            self.assertEqual(result.json['cumulative'][0], first)
            stored = next(r for r in self.client.get('/api/standings').json['records'] if r['round'] == n)
            self.assertEqual(stored['cumulative'][0], first)
        for hand, value in ((1, 0), (1, '无效'), (2, 1), (2, None)):
            payload = copy.deepcopy(self.result)
            payload['cumulative'][0] = [None]*4
            payload['cumulative'][hand-1][0] = value
            self.assertEqual(self.client.post('/api/results', json=payload).status_code, 422)
        payload = {**self.result, 'hands': [HANDS[0]], 'handNumbers': [2],
                   'cumulative': [[None]*4], 'paperTotals': HANDS[0]}
        self.assertEqual(self.client.post('/api/results', json=payload).status_code, 422)
        zero = {**payload, 'round': 3, 'hands': [[0, 1, -1, 0]], 'handNumbers': [1],
                'cumulative': [[0, None, None, None]], 'paperTotals': [0, 1, -1, 0]}
        self.assertEqual(self.client.post('/api/results', json=zero).json['cumulative'][0], [0, None, None, None])

    def test_replacement_requires_the_version_shown_in_the_conflict(self):
        def submit(payload):
            return self.client.post('/api/results', json=payload)

        self.assertEqual(submit(self.result).status_code, 201)
        first = self.client.get('/api/standings').json
        incoming = {**self.result, 'penalties': [[-27, None, None, None], [None] * 4, [None] * 4]}
        duplicate = submit(incoming)
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.json['code'], 'existing_score')
        self.assertEqual(duplicate.json['current'], {'round': 1, 'table': 3, 'revision': 1, 'adjustedTotals': [11, 23, -16, -18]})
        self.assertEqual(self.client.get('/api/standings').json, first)

        other = {**self.result, 'revision': 1, 'penalties': [[None, -12, None, None], [None] * 4, [None] * 4]}
        self.assertEqual(submit(other).status_code, 201)
        conflict = submit({**incoming, 'revision': duplicate.json['current']['revision']})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json['current'], {'round': 1, 'table': 3, 'revision': 2, 'adjustedTotals': [11, 11, -16, -18]})
        self.assertEqual(self.client.get('/api/standings').json['records'][0]['revision'], 2)
        self.assertEqual(submit({**incoming, 'revision': conflict.json['current']['revision']}).status_code, 201)
        final = self.client.get('/api/standings').json
        self.assertEqual([record['revision'] for record in final['records']], [3])
        self.assertEqual([(player['code'], player['rank'], player['net'], player['games']) for player in final['ranking']],
                         [('2', 1, 4, 1), ('1', 2, 2.5, 1), ('3', 2, 2.5, 1), ('4', 4, 1, 1)])

    def test_strictly_checks_hands_and_cumulative(self):
        inputs = copy.deepcopy(self.result)
        inputs['hands'][2][0] = -2
        failure = self.client.post('/api/results', json=inputs)
        self.assertEqual(failure.status_code, 422)
        self.assertIn('正分合计', failure.json['error'])

        inputs = copy.deepcopy(self.result)
        inputs['cumulative'][2][0] += 1
        failure = self.client.post('/api/results', json=inputs)
        self.assertEqual(failure.status_code, 422)
        self.assertIn('累计副分合计', failure.json['error'])

        inputs['cumulative'][2][1] -= 1
        failure = self.client.post('/api/results', json=inputs)
        self.assertEqual(failure.status_code, 422)
        self.assertIn('逐副加总应为', failure.json['error'])

    def test_offsetting_hand_errors_still_fail_cumulative_check(self):
        for hand, shift in ((2, 1), (3, -1)):
            self.result['hands'][hand][0] += shift
            self.result['hands'][hand][1] -= shift
        self.assertTrue(all(sum(row) == 0 for row in self.result['hands']))
        self.assertEqual(running_totals(self.result['hands'])[-1], self.result['paperTotals'])
        failure = self.client.post('/api/results', json=self.result)
        self.assertEqual(failure.status_code, 422)
        self.assertIn('第 3 副东家', failure.json['error'])

    def test_saves_only_played_hands_and_preserves_paper_row_numbers(self):
        for round_no, selected in enumerate(([1], [1, 2, 4, 5, 6], [1, 2, 3, 4, 5, 6], list(range(1, 9))), 1):
            hands = [HANDS[number - 1] for number in selected]
            cumulative = running_totals(hands)
            payload = {**self.result, 'round': round_no, 'handNumbers': selected, 'hands': hands,
                       'cumulative': cumulative, 'paperTotals': cumulative[-1]}
            response = self.client.post('/api/results', json=payload)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json['handNumbers'], selected)
        records = self.client.get('/api/standings').json['records']
        self.assertEqual([len(record['hands']) for record in records], [8, 6, 5, 1])

    def test_checks_row_number_mapping_and_reports_original_hand(self):
        for hand_numbers in ([], [1, 1], [8, 2], [1, 9], [True, 7]):
            response = self.client.post('/api/results', json={**self.result, 'handNumbers': hand_numbers,
                                        'hands': HANDS[:2], 'cumulative': running_totals(HANDS[:2])})
            self.assertEqual(response.status_code, 422)
            self.assertIn('实打副号', response.json['error'])
        response = self.client.post('/api/results', json={**self.result, 'handNumbers': [2, 7],
                                    'hands': [HANDS[0], [0, None, 0, 0]], 'cumulative': running_totals(HANDS[:2])})
        self.assertEqual(response.status_code, 422)
        self.assertIn('第 7 副南家', response.json['error'])

    def test_duplicate_identity_does_not_block_another_table_or_merge_scores(self):
        self.assertEqual(self.client.post('/api/results', json=self.result).status_code, 201)
        other = self.client.post('/api/results', json={**self.result, 'table': 4})
        self.assertEqual(other.status_code, 201)
        self.assertTrue(all(not player['code'] for player in other.json['players']))
        ranking = self.client.get('/api/standings').json['ranking']
        self.assertEqual([player['games'] for player in ranking], [1] * 8)
        self.assertEqual([player['rank'] for player in ranking], [1, 1, 3, 3, 5, 5, 7, 7])
        self.assertEqual({player['unlinkedSeat']['table'] for player in ranking if not player['code']}, {4})
        self.assertEqual(self.client.post('/api/results', json={**self.result, 'round': 2}).status_code, 201)

    def test_accepts_missing_identity_and_keeps_table_scores(self):
        self.result.pop('players')
        response = self.client.post('/api/results', json=self.result)
        self.assertEqual(response.status_code, 201)
        self.assertEqual([player['total'] for player in response.json['players']], [11, 23, -16, -18])
        ranking = self.client.get('/api/standings').json['ranking']
        self.assertEqual([(player['unlinkedSeat']['seat'], player['net']) for player in ranking],
                         [('南', 4), ('东', 3), ('西', 2), ('北', 1)])
        corrected = {**self.result, 'revision': response.json['revision'], 'players': [{'code': '007'}]}
        self.assertEqual(self.client.post('/api/results', json=corrected).status_code, 201)
        ranking = self.client.get('/api/standings').json['ranking']
        self.assertEqual([(player['code'], player['net']) for player in ranking], [('', 4), ('007', 3), ('', 2), ('', 1)])
        self.assertNotIn('unlinkedSeat', ranking[1])

    def test_incremental_ranking_updates_on_every_submission_and_correction(self):
        read = lambda version: self.client.get('/api/standings', query_string={'since': version}).json
        version = self.client.get('/api/standings').json['version']
        self.assertEqual(read(version), {'version': version, 'unchanged': True})
        anonymous = {**self.result, 'players': [{'name': '同名'}] * 4}
        for round_no in (1, 2):
            self.assertEqual(self.client.post('/api/results', json={**anonymous, 'round': round_no}).status_code, 201)
            state = read(version)
            self.assertNotEqual(state['version'], version)
            self.assertEqual(len(state['ranking']), 4 * round_no)
            self.assertEqual(sum(player['net'] for player in state['ranking']), 10 * round_no)
            version = state['version']
        for round_no in (1, 2):
            amended = {**anonymous, 'round': round_no, 'revision': 1, 'players': [{'code': 'A'}]}
            self.assertEqual(self.client.post('/api/results', json=amended).status_code, 201)
            state = read(version)
            self.assertEqual(sum(player['games'] for player in state['ranking']), 8)
            self.assertEqual(sum(player['net'] for player in state['ranking']), 20)
            version = state['version']
        self.assertEqual(len(state['ranking']), 7)
        leader = state['ranking'][0]
        self.assertEqual((leader['code'], leader['games'], leader['rank'], leader['net']), ('A', 2, 1, 6))
        self.assertEqual(read(version), {'version': version, 'unchanged': True})

    def test_ties_use_average_of_occupied_places(self):
        cases = [([5, 5, -3, -7], [1, 1, 3, 4], [3.5, 3.5, 2, 1]),
                 ([6, 0, 0, -6], [1, 2, 2, 4], [4, 2.5, 2.5, 1]),
                 ([7, 1, -4, -4], [1, 2, 3, 3], [4, 3, 1.5, 1.5]),
                 ([2, 2, 2, -6], [1, 1, 1, 4], [3, 3, 3, 1]),
                 ([6, -2, -2, -2], [1, 2, 2, 2], [4, 2, 2, 2]),
                 ([0, 0, 0, 0], [1, 1, 1, 1], [2.5, 2.5, 2.5, 2.5])]
        for round_no, (totals, ranks, points) in enumerate(cases, 1):
            with self.subTest(totals=totals):
                hands = [totals] + [[0] * 4 for hand in range(7)]
                score = {**self.result, 'round': round_no, 'hands': hands, 'cumulative': running_totals(hands), 'paperTotals': totals}
                response = self.client.post('/api/results', json=score)
                self.assertEqual(response.status_code, 201)
                players = response.json['players']
                self.assertEqual([player['rank'] for player in players], ranks)
                self.assertEqual([player['points'] for player in players], points)
                self.assertEqual(sum(player['points'] for player in players), 10)

    def test_multiple_penalties_change_rank_but_not_raw_total(self):
        for row, value in zip(self.result['penalties'], [-8, 4, .5]):
            row[1] = value
        response = self.client.post('/api/results', json=self.result)
        self.assertEqual(response.status_code, 201)
        south = response.json['players'][1]
        self.assertEqual((south['total'], south['penalty'], south['adjustedTotal'], south['rank'], south['points']),
                         (23, 12.5, 10.5, 2, 3))
        ranking = self.client.get('/api/standings').json['ranking']
        self.assertEqual([player['code'] for player in ranking], ['1', '2', '3', '4'])
        self.assertEqual(ranking[1]['adjustedTotal'], 10.5)

    def test_east_deduction_recalculates_rank_and_points_across_tie(self):
        cases = [(-24, -13, [2, 1, 3, 4], [3, 4, 2, 1]),
                 (-27, -16, [2, 1, 2, 4], [2.5, 4, 2.5, 1]),
                 (-28, -17, [3, 1, 2, 4], [2, 4, 3, 1])]
        for revision, (penalty, adjusted, ranks, points) in enumerate(cases):
            with self.subTest(penalty=penalty):
                if revision:
                    self.result['revision'] = revision
                self.result['penalties'][0][0] = penalty
                response = self.client.post('/api/results', json=self.result)
                self.assertEqual(response.status_code, 201)
                result = response.json
                self.assertEqual(result['hands'], HANDS)
                self.assertEqual(result['paperTotals'], [11, 23, -16, -18])
                self.assertEqual(result['players'][0]['adjustedTotal'], adjusted)
                self.assertEqual([player['rank'] for player in result['players']], ranks)
                self.assertEqual([player['points'] for player in result['players']], points)

    def test_scan_rejects_non_images(self):
        self.assertEqual(self.client.post('/api/scan', data=b'bad', content_type='image/jpeg').status_code, 422)
        self.assertEqual(self.client.post('/api/scan', data=b'bad', content_type='text/plain').status_code, 415)

    def test_scan_returns_busy_without_waiting_for_the_first_photo(self):
        app = self.client.application
        started, release = Event(), Event()

        def recognize(_photo, _model):
            started.set()
            if not release.wait(5):
                raise TimeoutError('未能释放测试中的识别请求。')
            return {'hands': []}

        def scan():
            return app.test_client().post('/api/scan', data=b'photo', content_type='image/jpeg')

        with patch('gpt_scan.scan_gpt', side_effect=recognize), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(scan)
            try:
                self.assertTrue(started.wait(5))
                busy = scan()
                self.assertEqual(busy.status_code, 429)
                self.assertEqual(busy.headers['Retry-After'], '2')
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5).status_code, 200)
            self.assertEqual(scan().status_code, 200)


if __name__ == '__main__':
    unittest.main()
