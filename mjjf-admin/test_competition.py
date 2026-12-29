import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from admin_app import create_app
from database import connect, create_account
from rehearsal.check_ranking import compare, expected_rankings, read_export
from rulesets import DOUBLES, MAX_HANDS, MCR, SICHUAN


PASSWORD = 'match-test12'
ROSTER = [{'code': f'{number:03d}', 'name': f'选手 {number}'} for number in range(1, 9)]
TABLES = [{'table': number, 'codes': [person['code'] for person in ROSTER[start:start + 4]]}
          for number, start in ((1, 0), (2, 4))]


def score(round_no, table_no, seat_revision=1, magnitude=1, tables=TABLES):
    hands = [[magnitude, 0, -magnitude, 0] for _ in range(8)]
    cumulative = [[sum(row[seat] for row in hands[:index]) for seat in range(4)] for index in range(1, 9)]
    return {'request_id': str(uuid4()), 'round': round_no, 'table': table_no, 'seat_revision': seat_revision,
            'confirmed': True, 'penaltiesReviewed': True, 'penalties': [[None] * 4 for _ in range(3)],
            'hands': hands, 'cumulative': cumulative, 'paperTotals': cumulative[-1],
            'players': [{'code': code} for code in tables[table_no - 1]['codes']]}


class CompetitionTests(TestCase):
    def setUp(self):
        mysql_url = os.environ.get('MJJF_TEST_MYSQL_URL')
        if mysql_url:
            address = urlsplit(mysql_url)
            if address.scheme != 'mysql' or address.hostname not in {'127.0.0.1', '::1', 'localhost'}:
                raise ValueError('MySQL tests require a dedicated loopback instance.')
            name = 'mjjf_test_' + uuid4().hex
            with connect(mysql_url) as provision:
                provision.execute(f'CREATE DATABASE `{name}` CHARACTER SET utf8mb4')

            def cleanup_database():
                with connect(mysql_url) as provision:
                    provision.execute(f'DROP DATABASE `{name}`')

            self.addCleanup(cleanup_database)
            self.path = urlunsplit(address._replace(path=f'/{name}'))
        else:
            directory = TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            self.path = Path(directory.name) / 'competition.sqlite3'
        worker = Mock()
        worker.scan.return_value = {'hands': [], 'model': 'test'}
        self.app = create_app(self.path, 'only-for-two-round-competition-test', secure_cookies=False, ocr_client=worker)
        self.app.testing = True
        create_account(self.path, 'organizer', PASSWORD)
        create_account(self.path, 'other', PASSWORD)
        self.admin, self.csrf = self.login('organizer')
        self.player = self.app.test_client()
        self.create_event(SICHUAN, 2)
        self.assertEqual(self.write('/roster', {'players': ROSTER}, method='PUT').status_code, 200)

    def create_event(self, ruleset, rounds, hands=None):
        event = self.admin.post('/api/admin/events', json={'name': '赛事测试', 'ruleset': ruleset, 'round_count': rounds,
                                'hands_per_round': hands if hands is not None else MAX_HANDS[ruleset]}, headers=self.csrf)
        self.assertEqual(event.status_code, 201, event.json)
        self.event = '/api/admin/events/' + event.json['id']

    def login(self, username):
        browser = self.app.test_client()
        session_info = browser.get('/api/session').json
        logged_in = browser.post('/api/session/login', json={'username': username, 'password': PASSWORD},
                                 headers={'X-CSRF-Token': session_info['csrf_token']})
        self.assertEqual(logged_in.status_code, 200)
        return browser, {'X-CSRF-Token': logged_in.json['csrf_token']}

    def write(self, path, body=None, method='POST'):
        return self.admin.open(self.event + path, json=body, headers=self.csrf, method=method)

    def get(self, path):
        return self.admin.get(self.event + path)

    def seat_round(self, number):
        response = self.write(f'/rounds/{number}/seats', {'tables': TABLES}, method='PUT')
        self.assertEqual(response.status_code, 200, response.json)

    def open_round(self, number, action='open', body=None):
        response = self.write(f'/rounds/{number}/{action}', body)
        self.assertEqual(response.status_code, 200, response.json)
        return {'Authorization': 'Bearer ' + response.json['token']}

    def submit(self, token, payload, expected=201):
        response = self.player.post('/api/submit/results', json=payload, headers=token)
        self.assertEqual(response.status_code, expected, response.json)
        return response.json

    def approve(self, receipt, revision=0):
        response = self.write(f'/submissions/{receipt}/review', {'action': 'approve', 'expected_revision': revision,
                                                                 'reason': '已对照签字纸表。'})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json['official_revision'], revision + 1)

    def test_open_requires_preparation_and_exposes_plan_to_players(self):
        self.create_event(SICHUAN, 1, hands=3)
        self.assertIn('名单', self.write('/rounds/1/open').json['error'])
        self.assertEqual(self.write('/roster', {'players': ROSTER}, method='PUT').status_code, 200)
        self.assertEqual(self.write('/rounds/1/open').status_code, 404)
        self.assertEqual(self.get('/competition').json['status'], 'draft')
        self.seat_round(1)
        with connect(self.path) as database, database:
            database.execute('UPDATE events SET hands_per_round = NULL WHERE id = ?', (self.event.rsplit('/', 1)[-1],))
        self.assertIn('计划副数', self.write('/rounds/1/open').json['error'])
        self.assertEqual(self.write('/plan', {'hands_per_round': 3}, method='PATCH').status_code, 204)
        token = self.open_round(1)
        session = self.player.get('/api/submit/session', headers=token).json
        self.assertEqual((session['hands_per_round'], session['round'], len(session['tables'])), (3, 1, 2))
        self.assertEqual(self.write('/plan', {'hands_per_round': 4}, method='PATCH').status_code, 409)
        payload = score(1, 1)
        self.assertIn('1–3', self.submit(token, payload, 422)['error'])
        payload.update(hands=payload['hands'][:2], cumulative=payload['cumulative'][:2], paperTotals=payload['cumulative'][1])
        self.assertIn('实打副号', self.submit(token, {**payload, 'handNumbers': [1, 4]}, 422)['error'])
        self.submit(token, {**payload, 'handNumbers': [1, 3]})

    def test_scan_allows_blank_cumulative_only_for_hand_one(self):
        self.seat_round(1)
        token = self.open_round(1)
        payload = score(1, 1)
        payload['cumulative'][0] = [0, None, None, None]
        self.assertIn('累计', self.submit(token, payload, 422)['error'])
        payload['cumulative'][0] = [None] * 4
        payload['cumulative'][1][0] = None
        self.assertIn('累计', self.submit(token, payload, 422)['error'])
        self.assertIn('累计', self.submit(token, {**payload, 'hands': payload['hands'][:1],
                                                'handNumbers': [2], 'cumulative': [[None] * 4],
                                                'paperTotals': payload['hands'][0]}, 422)['error'])
        payload['cumulative'][1][0] = 2
        receipt = self.submit(token, payload)['receipt']
        saved = self.get(f'/submissions/{receipt}').json['score']
        self.assertEqual(saved['cumulative'], payload['cumulative'])
        self.assertEqual(saved['paperTotals'], [8, 0, -8, 0])

    def test_blank_paper_totals_follow_last_played_cumulative(self):
        self.seat_round(1)
        token = self.open_round(1)
        payload = score(1, 1)
        payload.update(hands=payload['hands'][:2], handNumbers=[1, 5],
                       cumulative=[[None] * 4, [2, 0, -2, 0]], paperTotals=[None] * 4)
        self.assertIn('总副分', self.submit(token, {**payload, 'paperTotals': [0, None, None, None]}, 422)['error'])
        self.assertIn('累计', self.submit(token, {**payload, 'cumulative': [[None] * 4, [1, 0, -1, 0]]}, 422)['error'])
        receipt = self.submit(token, payload)['receipt']
        saved = self.get(f'/submissions/{receipt}').json['score']
        self.assertEqual(saved['paperTotals'], [2, 0, -2, 0])
        self.assertEqual(saved['cumulative'][0], [None] * 4)

    def test_windows_local_only_mode_cannot_start_collecting(self):
        self.seat_round(1)
        self.app = create_app(self.path, self.app.secret_key, secure_cookies=False, public_origin='')
        self.admin, self.csrf = self.login('organizer')
        response = self.write('/rounds/1/open')
        self.assertEqual(response.status_code, 409)
        self.assertIn('仅本机', response.json['error'])
        self.assertEqual(self.get('/competition').json['status'], 'draft')
        self.assertEqual(self.get('/rounds/1/upload-link').status_code, 404)

    def test_windows_desktop_notices_only_count_pending_submissions(self):
        if not isinstance(self.path, Path):
            self.skipTest('The Windows launcher only uses SQLite.')
        from deploy.windows.launch_local import pending_notices

        self.seat_round(1)
        token = self.open_round(1)
        self.assertEqual(pending_notices(self.path, 0), (0, 0, 0))
        payload = score(1, 1)
        first = self.submit(token, payload)['receipt']
        self.assertEqual(pending_notices(self.path, 0), (first, 1, 1))
        self.submit(token, {**payload, 'request_id': str(uuid4())}, 200)
        self.assertEqual(pending_notices(self.path, first), (first, 1, 0))
        self.approve(first)
        self.assertEqual(pending_notices(self.path, first), (0, 0, 0))
        correction = self.submit(token, {**score(1, 1, magnitude=2), 'accept_correction': True})['receipt']
        self.assertEqual(pending_notices(self.path, first), (correction, 1, 1))

    def test_two_rounds_notices_ranking_export_and_reopen(self):
        for round_no in (1, 2):
            self.seat_round(round_no)
        self.assertEqual(self.write('/rounds/2/open').status_code, 409)
        first_token = self.open_round(1)
        session_info = self.player.get('/api/submit/session', headers=first_token)
        self.assertEqual(session_info.json['tables'][0]['players'][0]['code'], '001')
        self.assertEqual(self.player.post('/api/submit/scan', data=b'scan', content_type='image/jpeg',
                                          headers=first_token).status_code, 200)
        self.assertEqual(self.write('/rounds/1/lock').status_code, 409)
        original = score(1, 1)
        first = self.submit(first_token, original)
        repeated = self.submit(first_token, original, 200)
        self.assertEqual(first['receipt'], repeated['receipt'])
        self.assertEqual(self.submit(first_token, {**original, 'request_id': str(uuid4())}, 200)['receipt'], first['receipt'])
        different = score(1, 1, magnitude=2)
        self.assertEqual(self.submit(first_token, different, 409)['code'], 'correction_required')
        notice = self.get('/notices').json
        self.assertEqual((notice['unread'], notice['pending']), (1, 1))
        global_notice = self.admin.get('/api/admin/notices').json
        self.assertEqual(global_notice['notices'][0]['id'], first['receipt'])
        self.assertEqual(global_notice['unread'], {self.event.rsplit('/', 1)[-1]: 1})
        self.assertEqual(global_notice['pending'], {self.event.rsplit('/', 1)[-1]: {'count': 1, 'round': 1}})
        other, _csrf = self.login('other')
        self.assertEqual(other.get('/api/admin/notices').json['pending'], {})
        self.assertEqual(self.get('/rounds/1/ranking').json['preview']['cumulative_ranking'], [])
        self.approve(first['receipt'])
        self.assertEqual(self.get('/rounds/1/ranking').json['preview']['cumulative_ranking'][0]['code'], '001')
        correction = self.submit(first_token, {**different, 'accept_correction': True})
        self.assertEqual(self.get(f"/notices?after={notice['cursor']}").json['notices'][0]['kind'], 'correction')
        self.assertEqual(self.write('/notices/read', {'through_id': correction['receipt']}).status_code, 204)
        self.assertEqual(self.get('/notices').json['unread'], 0)
        self.assertEqual(self.admin.get('/api/admin/notices').json['unread'], {})
        self.assertEqual(self.admin.get('/api/admin/notices').json['pending'], global_notice['pending'])
        self.assertEqual(self.get('/notices').json['pending'], 1)
        self.assertEqual(self.write('/rounds/1/lock').status_code, 409)
        self.approve(correction['receipt'], 1)
        self.approve(self.submit(first_token, score(1, 2))['receipt'])
        first_snapshot = self.write('/rounds/1/lock')
        self.assertEqual(first_snapshot.status_code, 200, first_snapshot.json)
        self.assertEqual(len(first_snapshot.json['round_ranking']), 8)
        self.submit(first_token, score(1, 2), 401)
        second_token = self.open_round(2)
        self.submit(second_token, score(1, 1), 409)
        for number in (1, 2):
            submitted = self.submit(second_token, score(2, number))
            self.approve(submitted['receipt'])
        final = self.write('/rounds/2/lock')
        self.assertEqual(final.status_code, 200, final.json)
        self.assertEqual(final.json['cumulative_ranking'][0]['points_cents'], 800)
        self.assertEqual(self.get('/competition').json['status'], 'finished')
        csv_export = self.get('/rounds/2/ranking.csv')
        self.assertIn('累计', csv_export.get_data(as_text=True))
        self.assertTrue(csv_export.get_data().startswith(b'\xef\xbb\xbf'))
        reopen_token = self.open_round(1, 'reopen', {'reason': '旧表得分发现有误。', 'allow_upload': True})
        self.assertTrue(self.get('/rounds/2/ranking?version=1').json['invalidated'])
        self.assertEqual(self.get('/rounds/2/ranking.csv').status_code, 409)
        repaired = self.submit(reopen_token, {**score(1, 1, magnitude=3), 'accept_correction': True})
        self.approve(repaired['receipt'], 2)
        self.assertEqual(self.write('/rounds/1/lock').json['version'], 2)
        self.assertEqual(self.write('/rounds/2/lock').json['version'], 2)
        self.assertEqual(self.get('/competition').json['status'], 'finished')

    def test_schedule_permissions_and_first_official_start(self):
        self.assertEqual(self.write('/reviewers/other', method='PUT').status_code, 204)
        other, csrf = self.login('other')
        schedule = {'planned_start_at': '2090-05-26T08:00', 'planned_end_at': '2090-05-26T11:00'}
        self.assertEqual(other.patch(f'{self.event}/schedule', json=schedule, headers=csrf).status_code, 403)
        self.assertEqual(self.write('/schedule', schedule, 'PATCH').status_code, 204)
        draft = other.get(f'{self.event}/competition').json
        self.assertEqual(draft['planned_start_at'], '2090-05-26 00:00:00')
        self.assertIsNone(draft['started_at'])
        self.seat_round(1)
        self.open_round(1)
        started_at = self.get('/competition').json['started_at']
        self.assertIsNotNone(started_at)
        self.open_round(1, 'rotate')
        self.assertEqual(self.write('/schedule', {'planned_start_at': '2090-05-27T08:00'}, 'PATCH').status_code, 204)
        changed = self.get('/competition').json
        self.assertEqual(changed['started_at'], started_at)
        self.assertIsNone(changed['planned_end_at'])

    def test_superseded_score_can_be_submitted_again_without_breaking_receipt_idempotency(self):
        self.seat_round(1)
        token = self.open_round(1)
        original = score(1, 1)
        first = self.submit(token, original)['receipt']
        self.approve(first)
        changed = {**score(1, 1, magnitude=2), 'accept_correction': True}
        second = self.submit(token, changed)['receipt']
        self.approve(second, 1)
        self.assertEqual(self.submit(token, original, 200)['receipt'], first)
        self.assertEqual(self.submit(token, {**changed, 'request_id': str(uuid4())}, 200)['receipt'], second)
        cursor = self.get('/notices').json['cursor']
        restored = {**original, 'request_id': str(uuid4())}
        self.assertEqual(self.submit(token, restored, 409)['code'], 'correction_required')
        self.assertFalse(self.get(f'/notices?after={cursor}').json['notices'])
        third = self.submit(token, {**restored, 'accept_correction': True})['receipt']
        self.assertGreater(third, second)
        repeated = self.submit(token, {**restored, 'request_id': str(uuid4())}, 200)
        self.assertEqual(repeated['receipt'], third)
        notices = self.get(f'/notices?after={cursor}').json['notices']
        self.assertEqual([(item['id'], item['kind']) for item in notices], [(third, 'correction')])
        self.assertEqual(self.get(f'/submissions/{third}').json['official_revision'], 2)
        self.assertEqual(self.write('/rounds/1/lock').status_code, 409)
        self.approve(third, 2)
        self.approve(self.submit(token, score(1, 2))['receipt'])
        snapshot = self.write('/rounds/1/lock')
        self.assertEqual(snapshot.status_code, 200, snapshot.json)
        versions = {item['table_number']: item['revision'] for item in snapshot.json['result_versions']}
        self.assertEqual(versions, {1: 3, 2: 1})
        winner = next(row for row in snapshot.json['round_ranking'] if row['code'] == '001')
        self.assertEqual(winner['adjusted_cents'], 800)

    def test_auth_scope_stale_seats_and_cancellation(self):
        self.seat_round(1)
        self.seat_round(1)
        old_token = self.open_round(1)
        token = self.open_round(1, 'rotate')
        other, other_csrf = self.login('other')
        self.assertEqual(other.get(self.event + '/notices').status_code, 404)
        self.assertEqual(other.get('/api/admin/notices').json['notices'], [])
        self.assertEqual(other.post(self.event + '/rounds/1/lock', headers=other_csrf).status_code, 404)
        self.assertEqual(self.player.get(self.event + '/notices', headers=token).status_code, 401)
        self.submit(old_token, score(1, 1), 401)
        self.submit(token, score(1, 1), 409)
        submission = score(1, 1, seat_revision=2)
        submission.pop('players')
        current = self.submit(token, submission)
        retry = {**submission, 'players': [{'code': 'wrong', 'name': '不采用此姓名'}]}
        self.assertEqual(self.submit(token, retry, 200)['receipt'], current['receipt'])
        detail = self.get(f'/submissions/{current["receipt"]}').json
        self.assertEqual([(player['code'], player['name']) for player in detail['score']['players']],
                         [(player['code'], player['name']) for player in ROSTER[:4]])
        self.approve(current['receipt'])
        resolution = self.write('/rounds/1/tables/2/resolve', {'reason': '裁判确认取消此桌，不计分。'})
        self.assertEqual(resolution.status_code, 200)
        self.submit(token, score(1, 2, seat_revision=2), 404)
        self.assertEqual(len(self.write('/rounds/1/lock').json['round_ranking']), 4)

    def test_pause_revokes_scan_without_changing_pending_or_official_scores(self):
        self.seat_round(1)
        token = self.open_round(1)
        official = self.submit(token, score(1, 1))['receipt']
        self.approve(official)
        pending = self.submit(token, score(1, 2))['receipt']
        self.assertEqual(self.write('/reviewers/other', method='PUT').status_code, 204)
        reviewer, csrf = self.login('other')
        pause = '/rounds/1/pause'
        self.assertEqual(reviewer.post(self.event + pause, headers=csrf).status_code, 403)
        self.assertEqual(self.player.post(self.event + pause, headers=token).status_code, 401)
        self.assertIsNone(self.write(pause).json['token'])
        self.assertEqual(self.write(pause).status_code, 200)
        self.assertEqual(self.get('/rounds/1/upload-link').status_code, 404)
        self.submit(token, score(1, 2, magnitude=3), 401)
        state = self.get('/competition').json['rounds'][0]
        self.assertEqual(state['state'], 'open')
        self.assertFalse(state['accepts_upload'])
        self.assertEqual([table['official_revision'] for table in state['tables']], [1, 0])
        self.assertEqual([table['pending'] for table in state['tables']], [0, 1])
        self.assertEqual(self.write('/rounds/1/lock').status_code, 409)
        self.approve(pending)
        fresh = self.open_round(1, 'rotate')
        self.assertNotEqual(token, fresh)
        self.assertEqual(self.player.get('/api/submit/session', headers=fresh).status_code, 200)
        self.assertEqual(self.player.get('/api/submit/session', headers=token).status_code, 401)
        self.assertEqual(self.write('/rounds/1/lock').status_code, 200)

    def test_restoring_cancelled_table_requires_owner_and_invalidates_old_ranking_on_reopen(self):
        self.seat_round(1)
        token = self.open_round(1)
        self.approve(self.submit(token, score(1, 1))['receipt'])
        path = '/rounds/1/tables/2'
        resolve = {'reason': '登记取消第二桌。'}
        restore = {'reason': '复核后确认第二桌实际参赛。'}
        self.assertEqual(self.write(path + '/restore', restore).status_code, 404)
        self.assertEqual(self.write(path + '/resolve', resolve).status_code, 200)
        self.assertEqual(self.write('/reviewers/other', method='PUT').status_code, 204)
        reviewer, csrf = self.login('other')
        self.assertEqual(reviewer.post(self.event + path + '/restore', json=restore, headers=csrf).status_code, 403)
        self.assertEqual(self.player.post(self.event + path + '/restore', json=restore, headers=token).status_code, 401)
        self.assertEqual(self.write(path + '/restore', {'reason': ' '}).status_code, 422)
        old = self.write('/rounds/1/lock').json
        self.assertEqual(len(old['round_ranking']), 4)
        self.assertEqual(self.write(path + '/restore', restore).status_code, 409)
        self.assertIsNone(self.write('/rounds/1/reopen', {'reason': '复核缺桌裁决。'}).json['token'])
        self.assertIsNone(self.write(path + '/restore', restore).json['resolved_reason'])
        self.assertEqual(self.write(path + '/restore', restore).status_code, 404)
        self.assertTrue(self.get('/rounds/1/ranking?version=1').json['invalidated'])
        self.assertEqual(self.write('/rounds/1/lock').status_code, 409)
        self.assertEqual(self.player.get('/api/submit/session', headers=token).status_code, 401)
        fresh = self.open_round(1, 'rotate')
        session = self.player.get('/api/submit/session', headers=fresh).json
        self.assertEqual([table['table'] for table in session['tables']], [1, 2])
        self.approve(self.submit(fresh, score(1, 2))['receipt'])
        current = self.write('/rounds/1/lock').json
        self.assertEqual(current['version'], 2)
        self.assertEqual(len(current['round_ranking']), 8)
        self.assertEqual(self.get('/rounds/1/ranking?version=1').json['round_ranking'], old['round_ranking'])
        with connect(self.path) as database:
            record, = database.execute("SELECT contents FROM audit_events WHERE action = 'restore_no_score'").fetchall()
        self.assertEqual(json.loads(record['contents']), {'round': 1, 'table': 2,
                         'reason': restore['reason'], 'previous_reason': resolve['reason']})

    def test_owner_recovers_same_current_link_and_legacy_link_still_works(self):
        self.seat_round(1)
        route = '/rounds/1/upload-link'
        self.assertEqual(self.get(route).status_code, 404)
        original = self.open_round(1)
        self.assertEqual(self.get(route).json['token'], original['Authorization'][7:])
        self.assertEqual(self.get(route).headers['Cache-Control'], 'no-store')
        self.assertEqual(self.player.get(self.event + route, headers=original).status_code, 401)
        other, _csrf = self.login('other')
        self.assertEqual(other.get(self.event + route).status_code, 404)
        self.assertEqual(self.write('/reviewers/other', method='PUT').status_code, 204)
        self.assertEqual(other.get(self.event + route).status_code, 403)
        restarted = create_app(self.path, self.app.secret_key, secure_cookies=False)
        owner = restarted.test_client()
        cookie = self.admin.get_cookie('mjjf_admin')
        owner.set_cookie('mjjf_admin', cookie.value)
        self.assertEqual(owner.get(self.event + route).json['token'], original['Authorization'][7:])
        with connect(self.path) as database, database:
            database.execute('DELETE FROM round_link_nonces WHERE event_id = ?', (self.event.rsplit('/', 1)[1],))
        self.assertEqual(self.get(route).status_code, 409)
        self.assertEqual(self.player.get('/api/submit/session', headers=original).status_code, 200)
        rotated = self.open_round(1, 'rotate')
        self.assertNotEqual(rotated, original)
        self.assertEqual(self.get(route).json['token'], rotated['Authorization'][7:])
        self.assertEqual(self.player.get('/api/submit/session', headers=original).status_code, 401)
        for table in (1, 2):
            self.approve(self.submit(rotated, score(1, table))['receipt'])
        self.assertEqual(self.write('/rounds/1/lock').status_code, 200)
        self.assertEqual(self.get(route).status_code, 404)
        self.assertEqual(self.player.get('/api/submit/session', headers=rotated).status_code, 401)

    def test_admin_only_reopen_manual_edit_and_historical_versions(self):
        self.seat_round(1)
        token = self.open_round(1)
        template = '/rounds/1/tables/1/manual-score'
        self.assertEqual(self.get(template).json, {'score': None, 'official_revision': 0})
        missing = {**score(1, 1), 'expected_revision': 0}
        self.assertEqual(self.write('/submissions', missing).status_code, 422)
        missing['manual_reason'] = '计分员无网络，照纸表补录。'
        first = self.write('/submissions', missing)
        self.assertEqual(first.status_code, 201, first.json)
        self.approve(first.json['receipt'])
        self.approve(self.submit(token, score(1, 2))['receipt'])
        self.assertEqual(self.write('/rounds/1/lock').status_code, 200)
        self.assertEqual(self.get(template).status_code, 409)
        self.assertEqual(self.write('/rounds/1/reopen', {'reason': '签字表复核', 'allow_upload': 'false'}).status_code, 422)
        reopen = self.write('/rounds/1/reopen', {'reason': '签字表复核'})
        self.assertEqual(reopen.status_code, 200)
        self.assertIsNone(reopen.json['token'])
        self.assertEqual(self.get('/rounds/1/upload-link').status_code, 404)
        self.assertFalse(self.get('/competition').json['rounds'][0]['accepts_upload'])
        self.assertEqual(self.player.get('/api/submit/session', headers=token).status_code, 401)
        self.assertEqual(self.get(template).json['official_revision'], 1)
        self.assertEqual(self.get(template).json['score']['paperTotals'], [8, 0, -8, 0])
        correction = {**score(1, 1, magnitude=2), 'expected_revision': 0, 'accept_correction': True,
                      'manual_reason': '已对照裁判签字表。'}
        self.assertEqual(self.write('/submissions', correction).status_code, 409)
        correction['expected_revision'] = 1
        queued = self.write('/submissions', correction)
        self.assertEqual(queued.status_code, 201, queued.json)
        receipt = queued.json['receipt']
        self.assertEqual(self.get(f'/submissions/{receipt}').json['manual_reason'], correction['manual_reason'])
        self.assertEqual(self.write('/rounds/1/lock').status_code, 409)
        self.approve(receipt, 1)
        self.assertEqual(self.write('/submissions', correction).json['receipt'], receipt)
        self.assertEqual(self.write('/rounds/1/lock').json['version'], 2)
        ranking = self.get('/rounds/1/ranking').json
        self.assertEqual([(row['version'], bool(row['invalidated'])) for row in ranking['versions']], [(2, False), (1, True)])
        old = self.get('/rounds/1/ranking?version=1').json
        self.assertEqual(old['round_ranking'][0]['adjusted_cents'], 800)
        self.assertEqual(ranking['published']['round_ranking'][0]['adjusted_cents'], 1600)

    def test_simultaneous_reviews_cannot_overwrite(self):
        self.seat_round(1)
        token = self.open_round(1)
        first = self.submit(token, score(1, 1))['receipt']
        second = self.submit(token, {**score(1, 1, magnitude=2), 'accept_correction': True})['receipt']
        ready = Barrier(2)

        def approve_concurrently(receipt):
            admin, csrf = self.login('organizer')
            ready.wait(timeout=5)
            return admin.post(self.event + f'/submissions/{receipt}/review', headers=csrf,
                              json={'action': 'approve', 'expected_revision': 0}).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(approve_concurrently, [first, second]))
        self.assertEqual(sorted(results), [200, 409])
        self.assertEqual(self.get('/rounds/1/ranking').json['preview']['result_versions'],
                         [{'round_number': 1, 'table_number': 1, 'revision': 1}])

    def test_review_delegation_is_event_scoped_audited_and_revocable(self):
        self.seat_round(1)
        token = self.open_round(1)
        reviewer, reviewer_csrf = self.login('other')
        private = self.admin.post('/api/admin/events', headers=self.csrf,
                                  json={'name': '不共享', 'ruleset': SICHUAN, 'round_count': 1, 'hands_per_round': 8}).json['id']
        event_id = self.event.rsplit('/', 1)[-1]
        grant = self.event + '/reviewers/other'
        self.assertEqual(reviewer.put(grant, headers=reviewer_csrf).status_code, 404)
        self.assertEqual(self.admin.put(grant).status_code, 403)
        self.assertEqual(self.write('/reviewers/organizer', method='PUT').status_code, 422)
        self.assertEqual(self.write('/reviewers/missing', method='PUT').status_code, 404)
        self.assertEqual(self.admin.put(grant, headers=self.csrf).status_code, 204)
        self.assertEqual(self.admin.put(grant, headers=self.csrf).status_code, 204)
        self.assertEqual(self.get('/reviewers').json['reviewers'], ['other'])
        self.assertEqual([(event['id'], event['role']) for event in reviewer.get('/api/admin/events').json['events']],
                         [(event_id, 'reviewer')])
        self.assertEqual(reviewer.get(self.event).json['role'], 'reviewer')
        self.assertEqual(reviewer.get(self.event + '/competition').json['role'], 'reviewer')
        self.assertEqual(reviewer.get(f'/api/admin/events/{private}/competition').status_code, 404)
        self.assertEqual(reviewer.get(self.event + '/reviewers').status_code, 403)
        self.assertEqual(reviewer.delete(grant, headers=reviewer_csrf).status_code, 403)
        for method, path in (('POST', '/rounds/1/rotate'), ('POST', '/rounds/1/lock'), ('PUT', '/roster'), ('POST', '/submissions')):
            denied = reviewer.open(self.event + path, method=method, headers=reviewer_csrf, json=score(1, 2))
            self.assertEqual(denied.status_code, 403, path)
        first = self.submit(token, score(1, 1))['receipt']
        notice = reviewer.get('/api/admin/notices').json
        self.assertEqual(notice['event_ids'], [event_id])
        self.assertEqual(notice['read_through'], {})
        self.assertEqual([entry['id'] for entry in notice['notices']], [first])
        self.assertEqual(reviewer.post(self.event + '/notices/read', headers=reviewer_csrf,
                                       json={'through_id': first}).status_code, 204)
        reviewer_feed = reviewer.get('/api/admin/notices').json
        owner_feed = self.admin.get('/api/admin/notices').json
        self.assertEqual(reviewer_feed['unread'], {})
        self.assertEqual(reviewer_feed['read_through'], {event_id: first})
        self.assertEqual(owner_feed['unread'], {event_id: 1})
        self.assertEqual(owner_feed['read_through'], {})
        review = f'/submissions/{first}/review'
        approval = {'action': 'approve', 'expected_revision': 0}
        self.assertEqual(self.player.post(self.event + review, headers=token, json=approval).status_code, 401)
        self.assertEqual(reviewer.post(self.event + review, headers=reviewer_csrf, json=approval).status_code, 200)
        second = self.submit(token, score(1, 2))['receipt']
        self.assertEqual(self.admin.delete(grant, headers=self.csrf).status_code, 204)
        revoked_feed = reviewer.get('/api/admin/notices').json
        self.assertEqual(revoked_feed['event_ids'], [])
        self.assertEqual(revoked_feed['notices'], [])
        self.assertEqual(revoked_feed['read_through'], {})
        self.assertEqual(reviewer.get(self.event + '/rounds/1/ranking').status_code, 404)
        self.assertEqual(reviewer.post(self.event + f'/submissions/{second}/review', headers=reviewer_csrf,
                                       json=approval).status_code, 404)
        self.approve(second)
        self.assertEqual(self.write('/rounds/1/lock').status_code, 200)
        with connect(self.path) as database:
            approvals = database.execute('''SELECT username FROM official_results JOIN accounts ON accounts.id = reviewer_id
                WHERE event_id = ? ORDER BY table_number''', (event_id,)).fetchall()
            actions = database.execute('SELECT action FROM audit_events WHERE event_id = ? AND action IN (?, ?) ORDER BY id',
                                       (event_id, 'grant_reviewer', 'revoke_reviewer')).fetchall()
        self.assertEqual([row['username'] for row in approvals], ['other', 'organizer'])
        self.assertEqual([row['action'] for row in actions], ['grant_reviewer', 'revoke_reviewer'])

    def test_concurrent_tables_and_retries_only_notify_once_per_table(self):
        table_count = 16
        roster = [{'code': f'{number:03d}', 'name': f'选手 {number}'} for number in range(1, table_count * 4 + 1)]
        tables = [{'table': start // 4 + 1, 'codes': [player['code'] for player in roster[start:start + 4]]}
                  for start in range(0, len(roster), 4)]
        self.assertEqual(self.write('/roster', {'players': roster}, method='PUT').status_code, 200)
        self.assertEqual(self.write('/rounds/1/seats', {'tables': tables}, method='PUT').status_code, 200)
        token = self.open_round(1)
        payloads = [score(1, table['table'], tables=tables) for table in tables]
        retries = [{**payload, 'request_id': str(uuid4())} for payload in payloads]
        jobs = list(zip(payloads, retries))

        def submit(payload):
            response = self.app.test_client().post('/api/submit/results', json=payload, headers=token)
            self.assertIn(response.status_code, (200, 201), response.json)
            return response.status_code, response.json

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit, (payload for group in jobs for payload in group)))
        created = [result for status, result in results if status == 201]
        self.assertEqual(len(created), table_count)
        for index in range(0, len(results), 2):
            self.assertEqual(results[index][1]['receipt'], results[index + 1][1]['receipt'])
        notices = self.admin.get('/api/admin/notices').json
        self.assertEqual([notice['id'] for notice in notices['notices']], sorted(result['receipt'] for result in created))
        self.assertEqual(self.admin.get(f"/api/admin/notices?after={notices['cursor']}").json['notices'], [])
        self.assertEqual(self.get('/rounds/1/ranking').json['preview']['round_ranking'], [])
        for result in created:
            self.approve(result['receipt'])
        snapshot = self.write('/rounds/1/lock')
        self.assertEqual(snapshot.status_code, 200, snapshot.json)
        self.assertEqual(len(snapshot.json['round_ranking']), len(roster))

    def test_older_pending_submission_remains_accessible_after_queue_page_fills(self):
        self.seat_round(1)
        token = self.open_round(1)
        first = self.submit(token, score(1, 1))['receipt']
        with connect(self.path) as database, database:
            database.execute('''INSERT INTO submissions(event_id, round_number, table_number, seat_revision, score, score_digest, kind, state)
                SELECT event_id, round_number, table_number, seat_revision, score, score_digest, 'correction', 'rejected'
                FROM submissions CROSS JOIN (WITH RECURSIVE copies(number) AS (
                    SELECT 1 UNION ALL SELECT number + 1 FROM copies WHERE number < 512
                ) SELECT number FROM copies) AS history WHERE submissions.id = ?''', (first,))

        route = '/rounds/1/submissions'
        newer = self.get(route).json
        self.assertEqual(len(newer['submissions']), 500)
        self.assertNotIn(first, [entry['id'] for entry in newer['submissions']])
        older = self.get(f"{route}?before={newer['before']}").json
        self.assertIsNone(older['before'])
        self.assertEqual(len(older['submissions']), 13)
        self.assertEqual(older['submissions'][-1]['id'], first)
        self.assertEqual(older['submissions'][-1]['state'], 'pending')
        self.assertEqual(self.get(f'{route}?before=invalid').status_code, 422)
        self.approve(first)
        self.assertEqual(self.get(f"{route}?before={newer['before']}").json['submissions'][-1]['state'], 'approved')

    def test_project_scoring_and_mcr_hands(self):
        self.seat_round(1)
        token = self.open_round(1)
        url = '/api/submit/guobiao'
        self.assertEqual(self.player.get(url, headers=token).status_code, 422)
        values = [30, 10, -10, -30]
        receipt = self.submit(token, {**score(1, 1), 'hands': [values], 'cumulative': [values],
                                      'paperTotals': values})['receipt']
        saved = self.get(f'/submissions/{receipt}').json['score']
        self.assertEqual([p['points_cents'] for p in saved['players']], [400, 300, 200, 100])
        self.create_event(MCR, 1, 16)
        for project, formats, expected in [('sichuan', [SICHUAN, DOUBLES], SICHUAN), ('guobiao', [MCR], MCR)]:
            response = self.admin.get('/api/admin/rulesets?project=' + project)
            self.assertEqual([r['key'] for r in response.json['rulesets']], formats)
            response = self.admin.get('/api/admin/events?project=' + project)
            self.assertEqual([e['ruleset'] for e in response.json['events']], [expected])
        self.assertEqual(self.admin.get('/api/admin/events?project=unknown').status_code, 422)
        self.assertEqual(self.admin.get('/api/admin/notices?after=0&project=guobiao').json['notices'], [])
        self.assertEqual(self.write('/roster', {'players': ROSTER}, method='PUT').status_code, 200)
        self.seat_round(1)
        token = self.open_round(1)

        def update(action, revision, hand=None, expected=200):
            response = self.player.post(url + '/1', headers=token, json={
                'action': action, 'seat_revision': 1, 'revision': revision, 'hand': hand})
            self.assertEqual(response.status_code, expected, response.json)

        first = dict(type='discard', winner=0, payer=1, fan=26, flowers=2, fans=['清一色', '无字'])
        update('add', 0, {**first, 'fan': 7}, 422)
        update('add', 0, first)
        update('add', 0, first, 409)
        page = self.player.get(url, headers=token)
        self.assertEqual(page.json['games'][0]['hands'][0]['main'], '清一色')
        self.assertEqual(page.json['games'][0]['hands'][0]['adjustment'], 1)
        self.assertEqual(self.player.get(url, headers={**token, 'If-None-Match': page.headers['ETag']}).status_code, 304)
        update('add', 1, {'type': 'draw'})
        update('undo', 2)
        update('add', 3, dict(type='discard', winner=2, payer=3, fan=8, flowers=0))
        payload = {**score(1, 1), 'mcr_revision': 4, 'penalties': [0]*4, 'totals': [0]*4}
        receipt = self.submit(token, payload)['receipt']
        self.assertEqual(self.submit(token, payload, 200)['receipt'], receipt)
        self.submit(token, {**payload, 'penalties': [1, 0, 0, 0]}, 409)
        saved = self.get(f'/submissions/{receipt}').json['score']
        self.assertEqual(len(saved['mcr_hands']), 2)
        self.assertEqual([p['raw_score'] for p in saved['players']], [44, -44, 24, -24])
        self.assertEqual([p['points_cents'] for p in saved['players']], [400, 0, 200, 100])
        update('undo', 5, expected=409)
        self.assertEqual(self.player.get(url, headers=token).json['final'], [])
        self.approve(receipt)
        board = self.player.get(url, headers=token).json
        self.assertEqual([p['code'] for p in board['final']], ['001', '003', '004', '002'])
        self.assertEqual(board['final'], board['live'])

    def test_mcr_rejection_and_manual_results_on_same_board(self):
        self.create_event(MCR, 1, 16)
        self.write('/roster', {'players': ROSTER}, method='PUT')
        self.seat_round(1)
        token = self.open_round(1)
        url = '/api/submit/guobiao'
        hand = {'action': 'add', 'seat_revision': 1, 'revision': 0,
                'hand': dict(type='self', winner=0, fan=8, flowers=2)}
        self.assertEqual(self.player.post(url + '/1', json=hand, headers=token).status_code, 200)
        receipt = self.submit(token, {**score(1, 1), 'mcr_revision': 1, 'penalties': [0, 1, 0, 0]})['receipt']
        board = self.player.get(url, headers=token).json
        self.assertEqual(board['games'][0]['scores'], [54, -19, -18, -18])
        self.assertEqual(board['live'][-1]['code'], '002')
        rejected = self.write(f'/submissions/{receipt}/review', {'action': 'reject', 'reason': '重新核对花牌'})
        self.assertEqual(rejected.status_code, 200)
        self.assertFalse(self.player.get(url, headers=token).json['games'][0]['closed'])
        undo = {**hand, 'action': 'undo', 'revision': 2}
        self.assertEqual(self.player.post(url + '/1', json=undo, headers=token).status_code, 200)
        manual = self.submit(token, {**score(1, 1), 'totals': [20, 10, 0, -30], 'penalties': [12, 0, 0, 0]})
        self.assertEqual(self.player.post(url + '/1', json={**hand, 'revision': 3}, headers=token).status_code, 409)
        self.approve(manual['receipt'])
        board = self.player.get(url, headers=token).json
        self.assertTrue(board['games'][0]['closed'])
        self.assertEqual(board['games'][0]['scores'], [8, 10, 0, -30])
        self.assertEqual(board['final'][0]['code'], '002')
        self.open_round(1, 'rotate')
        self.assertEqual(self.player.get(url, headers=token).status_code, 401)

    def test_mcr_manual_and_exact_tied_standard_points(self):
        self.create_event(MCR, 2)
        self.assertEqual(self.write('/roster', {'players': ROSTER}, method='PUT').status_code, 200)
        for round_no in (1, 2):
            self.seat_round(round_no)
            token = self.open_round(round_no)
            self.assertFalse(self.player.get('/api/submit/session', headers=token).json['scoring']['ocr'])
            self.assertEqual(self.player.post('/api/submit/scan', headers=token, data=b'scan',
                                              content_type='image/jpeg').status_code, 422)
            for table, totals in enumerate(([10, 10, 10, -30], [99, 5, -18, -86]), 1):
                payload = {**score(round_no, table), 'totals': totals, 'penalties': [0, 0, 0, 0]}
                self.submit(token, {**payload, 'totals': [1, 2, 3, 4]}, 422)
                self.approve(self.submit(token, payload)['receipt'])
            snapshot = self.write(f'/rounds/{round_no}/lock')
            self.assertEqual(snapshot.status_code, 200, snapshot.json)
        standings = snapshot.json['cumulative_ranking']
        self.assertEqual(standings[0]['code'], '005')
        third_tie = [entry for entry in standings if entry['code'] in ('001', '002', '003')]
        self.assertEqual([(entry['rank'], entry['points_ticks'], entry['points_cents']) for entry in third_tie], [(2, 56, 467)] * 3)
        self.assertIn('标准分,扣后比赛分', self.get('/rounds/2/ranking.csv').get_data(as_text=True))

    def test_rehearsal_reminders_deduplication_and_export(self):
        rehearsal = Path(__file__).with_name('rehearsal')
        scenarios = json.loads((rehearsal / 'score-inputs.json').read_text(encoding='utf-8'))
        with (rehearsal / 'expected-final.csv').open(encoding='utf-8', newline='') as answers:
            expected = expected_rankings(answers)
        for ruleset, rounds in scenarios.items():
            with self.subTest(ruleset=ruleset):
                self.create_event(ruleset, len(rounds))
                roster = 'teams.csv' if ruleset == DOUBLES else 'players.csv'
                preview = self.write('/roster/preview', {'csv': (rehearsal / roster).read_text(encoding='utf-8')})
                self.assertEqual(preview.status_code, 200, preview.json)
                saved = self.write('/roster', {'players': preview.json['players']}, method='PUT')
                self.assertEqual(saved.status_code, 200, saved.json)
                codes = [['001', '003', '002', '004'], ['005', '007', '006', '008']] if ruleset == DOUBLES else [
                    table['codes'] for table in TABLES]
                tables = [{'table': number, 'codes': seats} for number, seats in enumerate(codes, 1)]
                cursor = 0
                for round_no, round_scores in enumerate(rounds, 1):
                    seated = self.write(f'/rounds/{round_no}/seats', {'tables': tables}, method='PUT')
                    self.assertEqual(seated.status_code, 200, seated.json)
                    token = self.open_round(round_no)
                    for table, values in enumerate(round_scores, 1):
                        payload = {**values, 'request_id': str(uuid4()), 'round': round_no, 'table': table,
                                   'seat_revision': 1, 'players': [{'code': code} for code in codes[table - 1]],
                                   'confirmed': True, 'penaltiesReviewed': True}
                        receipt = self.submit(token, payload)['receipt']
                        self.assertEqual(self.submit(token, {**payload, 'request_id': str(uuid4())}, 200)['receipt'], receipt)
                        notice = self.get(f'/notices?after={cursor}').json
                        self.assertEqual(notice['pending'], 1)
                        self.assertEqual([(entry['id'], entry['round_number'], entry['table_number'])
                                          for entry in notice['notices']], [(receipt, round_no, table)])
                        self.assertEqual(self.write(f'/rounds/{round_no}/lock').status_code, 409)
                        self.approve(receipt)
                        cursor = notice['cursor']
                    locked = self.write(f'/rounds/{round_no}/lock')
                    self.assertEqual(locked.status_code, 200, locked.json)
                    self.assertEqual(self.player.get('/api/submit/session', headers=token).status_code, 401)
                exported = self.get(f'/rounds/{len(rounds)}/ranking.csv')
                self.assertEqual(exported.status_code, 200)
                actual = read_export(io.StringIO(exported.data.decode('utf-8-sig')), ruleset, len(rounds))
                self.assertEqual(compare(actual, expected[ruleset]), [])

    def test_doubles_roster_pairing_tie_ruling_and_team_ranking(self):
        self.create_event(DOUBLES, 1)
        roster_csv = '\n'.join(f"{player['code']},{player['name']},{index // 2 + 1},队伍 {index // 2 + 1}"
                               for index, player in enumerate(ROSTER))
        preview = self.write('/roster/preview', {'csv': '编号,姓名,队伍编号,队名\n' + roster_csv})
        self.assertEqual(preview.status_code, 200, preview.json)
        players = preview.json['players']
        self.assertEqual(self.write('/roster', {'players': players[:-1]}, method='PUT').status_code, 422)
        self.assertEqual(self.write('/roster', {'players': players}, method='PUT').status_code, 200)
        self.assertEqual(self.write('/rounds/1/seats', {'tables': TABLES}, method='PUT').status_code, 422)
        self.assertEqual(self.write('/rounds/1/seats', {'seed': 27, 'byes': ['001']}, method='PUT').status_code, 422)
        proposed = self.write('/rounds/1/seats', {'seed': 27}, method='PUT')
        self.assertEqual(proposed.status_code, 200, proposed.json)
        token = self.open_round(1)
        tables = self.player.get('/api/submit/session', headers=token).json['tables']
        self.assertEqual(tables, [{key: value for key, value in table.items() if key != 'resolved_reason'}
                                  for table in proposed.json['tables']])
        for table in tables:
            east, south, west, north = [player['team_code'] for player in table['players']]
            self.assertEqual((east, south), (west, north))
            self.assertNotEqual(east, south)
        table = tables[0]
        first = {'request_id': str(uuid4()), 'round': 1, 'table': 1, 'seat_revision': 1, 'confirmed': True,
                 'penaltiesReviewed': True, 'players': [{'code': player['code']} for player in table['players']],
                 'team_hands': [[-4, 4], [4, -4], [0, 0]], 'score_penalties': [0, 0], 'point_penalties': [0.25, 0]}
        self.submit(token, {**first, 'team_hands': [[8, 8]]}, 422)
        self.submit(token, {**first, 'forfeits': [False, True], 'decision_reason': '裁判判负'}, 422)
        submitted = self.submit(token, first)
        self.assertEqual(self.submit(token, first, 200)['receipt'], submitted['receipt'])
        self.approve(submitted['receipt'])
        ruling = self.write('/submissions', {**first, 'table': 2, 'team_hands': [], 'forfeits': [True, False],
                           'request_id': str(uuid4()), 'players': [{'code': player['code']} for player in tables[1]['players']],
                           'decision_reason': '裁判确认东西队判负', 'point_penalties': [0, 0]})
        self.assertEqual(ruling.status_code, 201, ruling.json)
        self.assertEqual(self.write('/rounds/1/lock').status_code, 409)
        self.approve(ruling.json['receipt'])
        snapshot = self.write('/rounds/1/lock')
        self.assertEqual(snapshot.status_code, 200, snapshot.json)
        standings = snapshot.json['cumulative_ranking']
        self.assertEqual(len(standings), 4)
        self.assertEqual({entry['code']: entry['points_cents'] for entry in standings},
                         {tables[0]['players'][0]['team_code']: 75, tables[0]['players'][1]['team_code']: 0,
                          tables[1]['players'][0]['team_code']: 0, tables[1]['players'][1]['team_code']: 100})
        self.assertIn('队伍编号,队名,场次,盘分', self.get('/rounds/1/ranking.csv').get_data(as_text=True))
