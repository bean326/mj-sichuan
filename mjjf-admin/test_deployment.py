import ast
import os
import secrets
from http.client import HTTPMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from zipfile import ZipFile

from cloud_release import GUOBIAO_FILES, MODEL, MODEL_SHA256, digest, package
from deploy.cloud.check_public import Reply, checks
from deploy.cloud.init_env import create_environment


BASE = Path(__file__).resolve().parent


def allowed_files(project):
    return {rule[1:] for rule in (project / '.dockerignore').read_text(encoding='utf-8').splitlines() if rule.startswith('!')}


def copied_python(project):
    return {field for line in (project / 'Dockerfile').read_text(encoding='utf-8').splitlines()
            if line.startswith('COPY ') for field in line.split()[1:-1] if field.endswith('.py')}


class DeploymentTests(TestCase):
    def test_cloud_environment_is_private_and_not_overwritten(self):
        with TemporaryDirectory() as directory:
            destination = Path(directory) / '.env'
            for invalid in ('https://mjjf.example', 'mjjf.example:443', '127.0.0.1', 'bad-.example', 'mjjf.example\nEXTRA=1'):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    create_environment(invalid, destination)
            self.assertFalse(destination.exists())
            create_environment('Match.Example', destination)
            original = destination.read_bytes()
            entries = dict(line.split('=', 1) for line in original.decode('ascii').splitlines())
            self.assertEqual(entries.pop('MJJF_DOMAIN'), 'match.example')
            self.assertEqual(set(entries), {'MJJF_MYSQL_PASSWORD', 'MJJF_MYSQL_ROOT_PASSWORD', 'MJJF_ADMIN_SECRET', 'MJJF_OCR_TOKEN'})
            self.assertEqual(len(set(entries.values())), 4)
            for secret in entries.values():
                self.assertRegex(secret, '^[a-f0-9]{64}$')
            if os.name != 'nt':
                self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                create_environment('different.example', destination)
            self.assertEqual(destination.read_bytes(), original)

    def test_external_mysql_and_local_sqlite_are_explicit(self):
        with TemporaryDirectory() as directory:
            destination = Path(directory) / '.env'
            url = f'mysql://mjjf:{secrets.token_hex(8)}%40@db.example:3306/league'
            for invalid in ('', 'sqlite:///events', url + '?param=1', url + '\nEXTRA=1'):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    create_environment('match.example', destination, database='external', mysql_url=invalid)
            with self.assertRaises(ValueError):
                create_environment('match.example', destination, database='sqlite', proxy_port=65536)
            self.assertFalse(destination.exists())
            create_environment('match.example', destination, database='external', mysql_url=url, proxy_port=18010)
            settings = dict(line.split('=', 1) for line in destination.read_text(encoding='ascii').splitlines())
            self.assertEqual(settings['MJJF_ADMIN_DATABASE_URL'], url)
            self.assertEqual(settings['MJJF_PROXY_PORT'], '18010')
            self.assertNotIn('MJJF_MYSQL_PASSWORD', settings)
            sqlite = Path(directory) / 'sqlite.env'
            create_environment('match.example', sqlite, database='sqlite')
            keys = {line.split('=', 1)[0] for line in sqlite.read_text(encoding='ascii').splitlines()}
            self.assertEqual(keys, {'MJJF_DOMAIN', 'MJJF_ADMIN_SECRET', 'MJJF_OCR_TOKEN'})

    def test_cloud_distribution_has_both_build_contexts_and_no_live_data(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / 'release.zip'
            recognition = BASE.parent / 'mjjf'
            checksum = package(destination, BASE, recognition)
            self.assertEqual(checksum, digest(destination))
            with ZipFile(destination) as archive:
                self.assertIsNone(archive.testzip())
                names = set(archive.namelist())
                self.assertEqual({name.split('/')[0] for name in names}, {'mjjf', 'mjjf-admin'})
                self.assertFalse(any(Path(name).name == '.env' or '.sqlite' in name or '/node_modules/' in name for name in names))
                self.assertEqual({name for name in names if name.startswith('mjjf/static/guobiao/')},
                                 {f'mjjf/static/guobiao/{name}' for name in GUOBIAO_FILES})
                self.assertIn('mjjf-admin/guobiao.py', names)
                for config in ('compose', 'app', 'db', 'db.mysql', 'web', 'web.proxy'):
                    self.assertIn(f'mjjf-admin/deploy/cloud/{config}.yaml', names)
                self.assertNotIn(b'\r', archive.read('mjjf-admin/deploy/cloud/deploy.sh'))
                archive.extractall(root / 'extracted')
            self.assertEqual(digest(root / 'extracted' / 'mjjf' / MODEL), MODEL_SHA256)
            self.assertIn(MODEL, allowed_files(root / 'extracted' / 'mjjf'))
            self.assertEqual({name for name in names if name.endswith('.onnx')}, {'mjjf/models/score_digits.onnx'})
            self.assertIn('mjjf/digit_scan.py', names)
            self.assertNotIn('mjjf/gpt_scan.py', names)
            self.assertIn(MODEL_SHA256, (root / 'extracted/mjjf/Dockerfile').read_text(encoding='utf-8'))
            self.assertIn(MODEL_SHA256, (BASE / 'deploy/windows/build.ps1').read_text(encoding='utf-8'))
            self.assertIn('mjjf-admin/mysql_schema.sql', names)
            for project in ('mjjf-admin', 'mjjf'):
                extracted = root / 'extracted' / project
                for name in copied_python(extracted):
                    self.assertTrue((extracted / name).is_file(), name)
            self.assertTrue((root / 'extracted/mjjf-admin/deploy/cloud/init_env.py').is_file())
            self.assertTrue((root / 'extracted/mjjf-admin/deploy/cloud/deploy.sh').is_file())
            self.assertTrue((root / 'extracted/mjjf-admin/deploy/cloud/check_public.py').is_file())

    def test_public_check_rejects_bad_origin_missing_secure_cookie_and_exposed_routes(self):
        origin = 'https://mjjf.example.com'

        def response(status, media='application/json', body=b'', **headers):
            fields = HTTPMessage()
            fields['Content-Type'] = media
            for key, value in headers.items():
                fields[key.replace('_', '-')] = value
            return Reply(status, fields, body)

        def session(domain, secure='; Secure'):
            return response(200, body=f'{{"authenticated":false,"public_origin":"{domain}"}}'.encode(),
                            Set_Cookie='mjjf_admin=test; HttpOnly; SameSite=Lax' + secure, Cache_Control='no-store')

        good = {'/manage/': response(200, 'text/html', '三少麻将计分系统'.encode(), Strict_Transport_Security='max-age=31536000'),
                '/submit/': response(200, 'text/html', b'competition-context'),
                '/submit/assets/app.js': response(200, 'text/javascript', b'/api/submit/session'),
                '/submit/assets/style.css': response(200, 'text/css', b'.competition-context{}'),
                '/guobiao/': response(200, 'text/html', b'id="mobile-table"'),
                '/guobiao/app.js': response(200, 'text/javascript', b'/api/submit/guobiao'),
                '/api/submit/guobiao': response(401),
                '/api/session': session(origin), '/api/admin/events': response(401),
                '/api/admin/notices': response(401), '/api/submit/session': response(401)}
        checks(origin, lambda url: good.get(url.removeprefix(origin), response(404)))
        for path, changed, error in (
                ('/api/session', session('https://wrong.example.com'), '默认公网地址'),
                ('/api/session', session(origin, ''), 'Secure'),
                ('/api/admin/events', response(200), '401'),
                ('/api/submit/guobiao', response(200), '401'),
                ('/guobiao/', response(200, 'text/html', b'old-page'), 'guobiao'),
                ('/internal/v1/scan/sichuan-singles', response(405), '404'),
                ('/submit/', response(302, Location='/elsewhere'), '302')):
            with self.subTest(path=path, error=error), self.assertRaisesRegex(ValueError, error):
                routes = {**good, path: changed}
                checks(origin, lambda url: routes.get(url.removeprefix(origin), response(404)))

    def test_container_copies_local_python_dependencies(self):
        for project, entrypoint in ((BASE, 'admin_app.py'), (BASE.parent / 'mjjf', 'ocr_service.py')):
            with self.subTest(project=project.name):
                copied = copied_python(project)
                self.assertIn(entrypoint, copied)
                self.assertLessEqual(copied, allowed_files(project))
                local = {path.stem: path.name for path in project.glob('*.py')}
                for name in sorted(copied):
                    code = ast.parse((project / name).read_text(encoding='utf-8'))
                    imports = {part.name.split('.')[0] for item in ast.walk(code) if isinstance(item, ast.Import) for part in item.names}
                    imports.update(item.module.split('.')[0] for item in ast.walk(code) if isinstance(item, ast.ImportFrom) and item.module)
                    self.assertLessEqual({local[field] for field in imports if field in local}, copied, name)

