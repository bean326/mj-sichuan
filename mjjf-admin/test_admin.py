from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from werkzeug.security import generate_password_hash

from admin_app import create_app
from database import connect, create_account, initialize, reset_account_password
from ocr_client import OcrClient, OcrFailure


PASSWORD = 'test-admin12'
EVENT = {'name': '联调比赛', 'ruleset': 'sichuan_singles_v1', 'round_count': 2, 'hands_per_round': 8}


class AdminTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / 'admin.db'
        self.worker = Mock(spec=OcrClient)
        self.app = create_app(self.database, 'local-test-only-key-not-for-production', secure_cookies=False,
                              ocr_client=self.worker)
        self.app.testing = True
        create_account(self.database, 'owner', PASSWORD, first_only=True)
        create_account(self.database, 'other', PASSWORD)
        self.client = self.app.test_client()

    def auth(self, client, username='owner', password=PASSWORD):
        csrf = client.get('/api/session').json['csrf_token']
        response = client.post('/api/session/login', json={'username': username, 'password': password},
                               headers={'X-CSRF-Token': csrf})
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.json['csrf_token'], csrf)
        self.assertEqual(response.json['username'], username)
        self.assertEqual(client.get('/api/session').json['username'], username)
        return {'X-CSRF-Token': response.json['csrf_token']}

    def test_new_password_length_and_legacy_login(self):
        for password in ('a' * 5, 'a' * 13):
            with self.subTest(length=len(password)), self.assertRaisesRegex(ValueError, '6–12'):
                create_account(self.database, 'outside-range', password)
        for username, password in (('minimum', '现场计分甲乙'), ('maximum', 'p' * 12)):
            create_account(self.database, username, password)
            self.auth(self.app.test_client(), username, password)
        legacy_password = 'existing-password-longer-than-12'
        with connect(self.database) as database, database:
            database.execute('INSERT INTO accounts(username, password_hash) VALUES (?, ?)',
                             ('legacy', generate_password_hash(legacy_password)))
        self.auth(self.app.test_client(), 'legacy', legacy_password)

    def test_only_first_account_becomes_admin_and_staff_creation_requires_admin(self):
        with self.assertRaisesRegex(ValueError, '已有管理员'):
            create_account(self.database, 'secondadmin', PASSWORD, first_only=True)
        route = '/api/admin/accounts'
        self.assertEqual(self.client.get(route).status_code, 401)
        admin = self.auth(self.client)
        other = self.app.test_client()
        staff = self.auth(other, 'other')
        self.assertTrue(self.client.get('/api/session').json['is_admin'])
        self.assertFalse(other.get('/api/session').json['is_admin'])
        self.assertEqual(other.get(route).status_code, 403)
        data = {'username': 'service', 'password': 'password12', 'is_admin': True}
        self.assertEqual(other.post(route, json=data, headers=staff).status_code, 403)
        self.assertEqual(self.client.post(route, json=data, headers=admin).status_code, 201)
        self.assertEqual(self.client.get(route).json['accounts'], [
            {'username': 'other', 'is_admin': False}, {'username': 'owner', 'is_admin': True},
            {'username': 'service', 'is_admin': False}])

    def test_staff_and_local_admin_resets_invalidate_old_sessions(self):
        admin = self.auth(self.client)
        other = self.app.test_client()
        staff = self.auth(other, 'other')
        route = '/api/admin/accounts/other/reset-password'
        replacement = {'password': 'replacement1'}
        self.assertEqual(other.post(route, json=replacement, headers=staff).status_code, 403)
        self.assertEqual(self.client.post('/api/admin/accounts/owner/reset-password', json=replacement, headers=admin).status_code, 403)
        self.assertEqual(self.client.post(route, json=replacement, headers=admin).status_code, 204)
        self.assertEqual(other.get('/api/admin/events').status_code, 401)
        self.assertFalse(other.get('/api/session').json['authenticated'])
        self.auth(other, 'other', replacement['password'])
        created = self.client.post('/api/admin/events', json=EVENT, headers=admin).json
        self.assertEqual(reset_account_password(self.database, 'new-admin12'), 'owner')
        self.assertEqual(self.client.get('/api/admin/accounts').status_code, 401)
        self.auth(self.client, password='new-admin12')
        self.assertEqual(self.client.get('/api/admin/events').json['events'], [created])

    def test_legacy_database_grants_admin_only_to_original_account(self):
        with connect(self.database) as database, database:
            database.execute('DROP TABLE instance_admin')
        initialize(self.database)
        initialize(self.database)
        self.auth(self.client)
        self.assertTrue(self.client.get('/api/session').json['is_admin'])
        other = self.app.test_client()
        self.auth(other, 'other')
        self.assertFalse(other.get('/api/session').json['is_admin'])

    def test_create_draft_and_isolate_accounts(self):
        self.assertEqual(self.client.get('/api/admin/events').status_code, 401)
        auth = self.auth(self.client)
        self.assertEqual(self.client.post('/api/admin/events', json=EVENT).status_code, 403)
        response = self.client.post('/api/admin/events', json=EVENT, headers=auth)
        self.assertEqual(response.status_code, 201)
        event = response.json
        self.assertEqual(event['status'], 'draft')
        self.assertEqual(event['name'], EVENT['name'])
        self.assertEqual(self.client.get('/api/admin/events').json['events'], [event])
        other = self.app.test_client()
        self.auth(other, 'other')
        self.assertEqual(other.get('/api/admin/events').json['events'], [])
        self.assertEqual(other.get('/api/admin/events/' + event['id']).status_code, 404)
        self.assertEqual(self.client.post('/api/session/logout', headers=auth).status_code, 200)
        self.assertIsNone(self.client.get('/api/session').json['username'])
        self.assertEqual(self.client.get('/api/admin/events').status_code, 401)

    def test_invalid_event_never_inserted(self):
        auth = self.auth(self.client)
        for fields in ({'round_count': True}, {'ruleset': 'other'}, {'name': '   '}, {'round_count': 0},
                       {'hands_per_round': None}, {'hands_per_round': True}, {'hands_per_round': 0}, {'hands_per_round': 9},
                       {'planned_start_at': '2026-02-30T10:00'}, {'planned_start_at': '2026-12-06T10:00+08:00'},
                       {'planned_end_at': '2026-12-06T10:00'},
                       {'planned_start_at': '2026-12-06T10:00', 'planned_end_at': '2026-12-06T09:00'}):
            with self.subTest(fields=fields):
                self.assertEqual(self.client.post('/api/admin/events', json={**EVENT, **fields},
                                                  headers=auth).status_code, 422)
        self.assertEqual(self.client.get('/api/admin/events').json['events'], [])

    def test_existing_sqlite_keeps_history_without_guessed_hand_count(self):
        auth = self.auth(self.client)
        event_id = self.client.post('/api/admin/events', json=EVENT, headers=auth).json['id']
        with connect(self.database) as database, database:
            database.execute('ALTER TABLE events DROP COLUMN hands_per_round')
            for column in ('planned_start_at', 'planned_end_at', 'started_at'):
                database.execute(f'ALTER TABLE events DROP COLUMN {column}')
            database.execute("UPDATE events SET status = 'finished' WHERE id = ?", (event_id,))
        for _ in range(2):
            app = create_app(self.database, self.app.secret_key, secure_cookies=False)
            client = app.test_client()
            self.auth(client)
            event = client.get(f'/api/admin/events/{event_id}').json
            self.assertEqual((event['status'], event['name'], event['hands_per_round']), ('finished', EVENT['name'], None))
            self.assertEqual([event[field] for field in ('planned_start_at', 'planned_end_at', 'started_at')], [None] * 3)

    def test_new_event_stores_beijing_schedule_without_starting_automatically(self):
        auth = self.auth(self.client)
        created = self.client.post('/api/admin/events', json={**EVENT, 'planned_start_at': '2026-12-06T00:30',
                                   'planned_end_at': '2026-12-06T10:00'}, headers=auth)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json['planned_start_at'], '2026-12-05 16:30:00')
        self.assertEqual(created.json['planned_end_at'], '2026-12-06 02:00:00')
        self.assertEqual(created.json['status'], 'draft')
        self.assertIsNone(created.json['started_at'])

    def test_only_authenticated_admin_can_preview_ocr(self):
        route = '/api/admin/ocr/preview'
        self.assertEqual(self.client.post(route).status_code, 401)
        auth = self.auth(self.client)
        self.worker.scan.return_value = {'hands': [], 'model': 'test'}
        response = self.client.post(route, data=b'photo', content_type='image/jpeg', headers=auth)
        self.assertEqual(response.json, {'hands': [], 'model': 'test'})
        self.worker.scan.assert_called_once_with(b'photo', 'image/jpeg')
        self.worker.scan.side_effect = OcrFailure('busy', 429)
        self.assertEqual(self.client.post(route, data=b'photo', content_type='image/jpeg', headers=auth).status_code, 429)

    def test_readiness_reports_missing_assets_and_lost_database(self):
        route = '/health/ready'
        self.assertEqual(self.client.get(route).json, {'ready': False, 'check': 'web_assets'})
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for file in ('index.html', 'style.css', 'app.js'):
                (root / file).touch()
            app = create_app(root / 'ready.db', 'local-test-only-key-not-for-production', admin_web_root=root,
                             player_web_root=root)
            browser = app.test_client()
            result = browser.get(route)
            self.assertEqual(result.status_code, 204)
            self.assertEqual(result.data, b'')
            self.assertEqual(result.headers['Cache-Control'], 'no-store')
            with patch('admin_app.connect', side_effect=OSError('Test database disconnected')), self.assertLogs(app.logger):
                failed = browser.get(route)
                self.assertEqual(failed.status_code, 503)
                self.assertEqual(failed.json, {'ready': False, 'check': 'database'})
                self.assertNotIn(b'disconnected', failed.data)
