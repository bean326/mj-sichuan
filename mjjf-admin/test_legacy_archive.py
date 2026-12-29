import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from admin_app import create_app
from database import create_account
from legacy_archive import archive, inspect_source


def make_legacy_fixture(source, pending=()):
    names = ('甲', '乙', '', '丁')
    with closing(sqlite3.connect(source)) as database, database:
        database.executescript('''
            CREATE TABLE results (round_no INTEGER, table_no INTEGER, revision INTEGER, payload TEXT,
                PRIMARY KEY (round_no, table_no));
            CREATE TABLE revisions (round_no INTEGER, table_no INTEGER, revision INTEGER, payload TEXT, saved_at TEXT,
                PRIMARY KEY (round_no, table_no, revision));
        ''')
        for round_no, table_no, revisions in ((1, 2, 2), (2, 3, 1)):
            for version in range(1, revisions + 1):
                payload = {'round': round_no, 'table': table_no, 'players': [
                    {'code': '' if seat in pending else f'{seat:03}', 'name': name, 'total': (2 * version - seat) * 4,
                     'net': 4 - seat if seat != 1 else 4.5, 'adjustedTotal': (2 * version - seat) * 4 - .25}
                    for seat, name in enumerate(names)]}
                encoded = json.dumps(payload, ensure_ascii=False)
                database.execute('INSERT INTO revisions VALUES (?, ?, ?, ?, ?)',
                                 (round_no, table_no, version, encoded, f'2026-10-01 10:00:0{version}'))
            database.execute('INSERT INTO results VALUES (?, ?, ?, ?)', (round_no, table_no, revisions, encoded))


class ArchiveTests(TestCase):
    def test_unlinked_scores_are_archived_without_creating_ranking_entries(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / 'legacy.sqlite3'
            make_legacy_fixture(source, pending=(1, 2))
            contents = inspect_source(source)
            self.assertEqual([person['code'] for person in contents['ranking']], ['000', '003'])
            self.assertEqual(len(contents['tables']), 2)

    def test_verified_readonly_import_is_owner_scoped_and_idempotent(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / 'legacy.sqlite3'
            target = Path(folder) / 'admin.sqlite3'
            make_legacy_fixture(source)
            initial = source.read_bytes()
            contents = inspect_source(source)
            self.assertEqual([len(table['revisions']) for table in contents['tables']], [2, 1])
            self.assertEqual([(person['code'], person['points_cents']) for person in contents['ranking']],
                             [('001', 900), ('000', 800), ('002', 400), ('003', 200)])
            app = create_app(target, 'archives-testing-secret-never-deploy', secure_cookies=False)
            password = 'archive-test'
            for username in ('organizer', 'other'):
                create_account(target, username, password)
            archive_id, inserted = archive(target, 'organizer', '历史比赛', contents)
            self.assertTrue(inserted)
            self.assertEqual(archive(target, 'organizer', '重复导入', contents), (archive_id, False))
            self.assertEqual(source.read_bytes(), initial)
            for username, status in (('organizer', 200), ('other', 404)):
                browser = app.test_client()
                token = browser.get('/api/session').json['csrf_token']
                self.assertEqual(browser.post('/api/session/login', headers={'X-CSRF-Token': token},
                                             json={'username': username, 'password': password}).status_code, 200)
                self.assertEqual(len(browser.get('/api/admin/archives').json['archives']), int(status == 200))
                self.assertEqual(browser.get('/api/admin/archives/' + archive_id).status_code, status)
            self.assertEqual(app.test_client().get('/api/admin/archives').status_code, 401)

    def test_inconsistent_source_is_rejected(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / 'legacy.sqlite3'
            make_legacy_fixture(source)
            with closing(sqlite3.connect(source)) as database, database:
                database.execute('DELETE FROM revisions WHERE round_no = 1 AND revision = 2')
            with self.assertRaisesRegex(ValueError, '不一致'):
                inspect_source(source)
