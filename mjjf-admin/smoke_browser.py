import argparse
import gc
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import closing
from unittest.mock import patch
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPCookieProcessor, HTTPSHandler, ProxyHandler, Request, build_opener, urlopen

from database import create_account, initialize
from deploy.cloud.check_public import NoRedirect, checks, fetch
from smoke_burst import run_burst
from test_legacy_archive import make_legacy_fixture


BASE = Path(__file__).resolve().parent
PRIVATE_PATHS = ('/health', '/health/ready', '/internal', '/internal/v1/scan/sichuan-singles')


def available_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def wait_for_admin(origin, process, opener=None):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and process.poll() is None:
        try:
            with (opener.open if opener else urlopen)(origin + '/api/session', timeout=1) as response:
                if response.status == 200:
                    return
        except (URLError, TimeoutError):
            time.sleep(0.1)
    raise RuntimeError('Admin server did not start.')


def wait_for_readiness(origin, process):
    deadline = time.monotonic() + 30
    local = build_opener(ProxyHandler({}))
    while time.monotonic() < deadline and process.poll() is None:
        try:
            with local.open(origin + '/health/ready', timeout=2) as response:
                if response.status == 204:
                    return
        except (URLError, TimeoutError):
            time.sleep(0.1)
    raise RuntimeError(f'The service at {origin} did not become ready.')


def download_rankings(origin, password, event_id):
    browser = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
    with browser.open(origin + '/api/session', timeout=4) as response:
        csrf = json.load(response)['csrf_token']
    login = Request(origin + '/api/session/login', data=json.dumps({'username': 'organizer', 'password': password}).encode(),
                    headers={'X-CSRF-Token': csrf, 'Content-Type': 'application/json'})
    with browser.open(login, timeout=4) as response:
        assert response.status == 200
    contents = []
    for round_no in (1, 2):
        for query in ('', '?version=1'):
            with browser.open(f'{origin}/api/admin/events/{event_id}/rounds/{round_no}/ranking.csv{query}', timeout=4) as response:
                contents.append(response.read())
    return contents


def run_browser_with_desktop_alert(environment, services):
    import tkinter as tk
    from deploy.windows.launch_local import DesktopNotices

    root = tk.Tk()
    root.update_idletasks()
    root.iconify()
    root.update()
    notices = DesktopNotices(root, services)
    alert_receipt = services.data / 'smoke-desktop-alert'
    environment = dict(environment, MJJF_E2E_DESKTOP_ALERT=str(alert_receipt))
    deadline = time.monotonic() + 150
    try:
        with subprocess.Popen(['node', str(BASE / 'web' / 'smoke.cjs')], cwd=BASE, env=environment) as browser:
            try:
                notices.poll()
                while browser.poll() is None:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Windows browser smoke timed out.')
                    root.update()
                    if notices.popup is not None and notices.popup.winfo_viewable():
                        assert notices.popup.attributes('-topmost')
                        assert '待审核' in notices.headline.cget('text')
                        with alert_receipt.open('a', encoding='ascii') as observed:
                            observed.write('popup\n')
                        notices.dismiss()
                    time.sleep(0.05)
            finally:
                if browser.poll() is None:
                    browser.terminate()
        assert browser.returncode == 0, f'Windows browser smoke exited with {browser.returncode}.'
        assert alert_receipt.is_file(), 'A submitted score did not open the native launcher popup.'
        print('Minimized Windows launcher opened a topmost pending-score window while the management page was closed.')
    finally:
        try:
            notices.stop()
            root.destroy()
        except tk.TclError:
            pass


def verify_windows_first_start(services, lan_ip, https_port, password, occupied_port=None):
    from deploy.windows import launch_local

    make_root = launch_local.tk.Tk
    errors, opened = [], []
    root = None
    phone_certificate = services.data / 'launcher-export.cer'

    def descendants(widget):
        for child in widget.winfo_children():
            yield child
            yield from descendants(child)

    def first_start():
        nonlocal root
        root = make_root()

        def fail(error):
            errors.append(error)
            root.quit()

        def start_controls():
            widgets = list(descendants(root))
            assert not any(isinstance(widget, launch_local.ttk.Button) and widget.cget('text') == '新建后台账号' for widget in widgets)
            address, = (widget for widget in widgets if isinstance(widget, launch_local.ttk.Combobox))
            port, = (widget for widget in widgets if isinstance(widget, launch_local.ttk.Entry) and widget is not address)
            button, = (widget for widget in widgets if isinstance(widget, launch_local.ttk.Button)
                       and widget.cget('text') == '启动比赛后台')
            return address, port, button

        def click_start():
            address, port, button = start_controls()
            root.update_idletasks()
            assert not address.winfo_ismapped() and not port.winfo_ismapped()
            advanced, = (widget for widget in descendants(root) if isinstance(widget, launch_local.ttk.Button)
                         and widget.cget('text') == '高级设置')
            advanced.invoke()
            assert address.winfo_ismapped() and port.winfo_ismapped()
            if lan_ip:
                assert lan_ip in address.cget('values'), 'The active venue address was not discovered by the launcher.'
            address.set(lan_ip)
            port.delete(0, 'end')
            port.insert(0, str(occupied_port if occupied_port is not None else https_port))
            advanced.invoke()
            assert not address.winfo_ismapped() and not port.winfo_ismapped()
            button.invoke()

        def handle_start_error(title, message, **_options):
            if occupied_port is None or dialog_error.call_count != 1:
                fail(RuntimeError(f'{title}: {message}'))
                return
            assert f'{lan_ip}:{occupied_port}' in message and '备选端口' in message
            assert not services.settings.exists() and not services.children and not opened
            address, port, button = start_controls()
            assert address.get() == lan_ip and port.get() == str(https_port)
            root.after_idle(button.invoke)

        def open_manager(url):
            opened.append(url)
            if lan_ip:
                address, port, _button = start_controls()
                assert not address.winfo_ismapped() and not port.winfo_ismapped()
                assert all(lan_ip not in str(widget.cget('text')) for widget in descendants(root)
                           if isinstance(widget, launch_local.ttk.Label) and widget.winfo_ismapped())
                check, = (widget for widget in descendants(root) if isinstance(widget, launch_local.ttk.Button)
                          and widget.cget('text') == '复制手机试连地址')
                assert check.instate(['!disabled'])
                check.invoke()
                assert root.clipboard_get() == f'https://{lan_ip}:{https_port}/connect'
                export, = (widget for widget in descendants(root) if isinstance(widget, launch_local.ttk.Button)
                           and widget.cget('text') == '导出现场证书')
                export.invoke()
                expected = ssl.PEM_cert_to_DER_cert(services.ca.read_text(encoding='ascii'))
                assert phone_certificate.read_bytes() == expected
                assert hashlib.sha256(expected).hexdigest().upper() in dialog_info.call_args.args[1]
            root.after_idle(verify_exit_protection)

        def verify_exit_protection():
            close = root.protocol('WM_DELETE_WINDOW')
            root.tk.call(close)
            assert root.state() == 'iconic'
            assert services.children and all(process.poll() is None for process in services.children)
            button, = (widget for widget in descendants(root) if isinstance(widget, launch_local.ttk.Button)
                       and widget.cget('text') == '停止服务并退出')
            root.deiconify()
            button.invoke()
            assert confirm_exit.call_count == 1 and root.winfo_exists()
            assert services.children and all(process.poll() is None for process in services.children)
            button.invoke()

        root.report_callback_exception = lambda _kind, error, _trace: fail(error)
        root.after(0, click_start)
        root.after(45_000, lambda: fail(TimeoutError('Windows first start timed out.')))
        browser_open.side_effect = open_manager
        dialog_error.side_effect = handle_start_error
        return root

    assert not services.database.exists()
    try:
        with patch.object(launch_local.tk, 'Tk', side_effect=first_start) as root_factory, \
                patch.object(launch_local.simpledialog, 'askstring', side_effect=['organizer', password, password]) as prompt, \
                patch.object(launch_local.webbrowser, 'open') as browser_open, \
                patch.object(launch_local.messagebox, 'askyesno', side_effect=[False, True]) as confirm_exit, \
                patch.object(launch_local.filedialog, 'asksaveasfilename', return_value=str(phone_certificate)) as save, \
                patch.object(launch_local.messagebox, 'showinfo') as dialog_info, \
                patch.object(launch_local.messagebox, 'showerror') as dialog_error:
            launch_local.window(services)
            root_factory.assert_called_once()
            assert prompt.call_count == 3
            assert all('系统管理员' in call.args[0] for call in prompt.call_args_list)
        if errors:
            raise errors[0]
        assert dialog_error.call_count == (1 if occupied_port is not None else 0)
        assert dialog_info.call_count == (2 if lan_ip else 0)
        if lan_ip:
            assert save.call_args.kwargs['defaultextension'] == '.cer'
        assert confirm_exit.call_count == 2 and not services.children
        assert opened == [services.manager_url]
        assert launch_local.existing_accounts(services.database)
        saved = json.loads(services.settings.read_text(encoding='utf-8'))
        assert saved['lan_ip'] == lan_ip and saved['https_port'] == https_port
    finally:
        if root is not None:
            try:
                for timer in root.tk.splitlist(root.tk.call('after', 'info')):
                    root.after_cancel(timer)
                root.destroy()
            except launch_local.tk.TclError:
                pass


def test_windows_installation(setup, folder, environment, lan_ip, historical, burst_tables):
    from deploy.windows import launch_local
    from deploy.windows.launch_local import EntranceConflict, LocalServices, backup_database
    from rehearsal.match_recovery import Venue, after_upgrade, before_upgrade, expect_unavailable_ocr, load_fixtures, seed_events

    installation_root = folder / 'programs'
    subprocess.run([str(setup), '--install-only', '--install-root', str(installation_root)], check=True, timeout=90)
    launchers = list(installation_root.glob('version-*/mjjf-launcher.exe'))
    if len(launchers) != 1:
        raise RuntimeError('Setup did not install the launcher.')
    ports = set()
    while len(ports) < 2:
        ports.add(available_port())
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind((lan_ip or '127.0.0.1', 0))
        occupied.listen()
        occupied_port = occupied.getsockname()[1]
        services = LocalServices(launchers[0].parent, folder / 'installed-data', *sorted(ports), https_port=occupied_port)
        if lan_ip:
            try:
                services.start(lan_ip)
            except EntranceConflict as error:
                assert f'{lan_ip}:{occupied_port}' in str(error)
                assert not services.settings.exists()
                assert not services.children
                https_port = error.alternative
                assert https_port is not None and https_port not in {*ports, occupied_port}
            else:
                services.stop()
                raise AssertionError('An occupied scan port must be rejected without starting services.')
        else:
            https_port = available_port()
            while https_port in {*ports, occupied_port, 8443}:
                https_port = available_port()
        verify_windows_first_start(services, lan_ip, https_port, environment['MJJF_E2E_PASSWORD'],
                                   occupied_port if lan_ip else None)
        with socket.create_connection((lan_ip or '127.0.0.1', occupied_port), timeout=1):
            accepted, _peer = occupied.accept()
            accepted.close()
    password = environment['MJJF_E2E_PASSWORD']
    try:
        services.provision('secondadmin', password)
    except RuntimeError:
        pass
    else:
        raise AssertionError('First-run setup must reject a second administrator account.')
    with patch.object(launch_local.simpledialog, 'askstring', side_effect=[password, password]), \
            patch.object(launch_local.messagebox, 'showerror') as reset_error, \
            patch.object(launch_local.messagebox, 'showinfo') as reset_done:
        launch_local.recover_admin(services)
        reset_error.assert_not_called()
        assert reset_done.call_count == 1 and '账号 organizer 的密码已重置' in reset_done.call_args.args[1]
    import_command = [str(services.admin), '--db', str(services.database), 'import-legacy', '--source', str(historical),
                      '--owner', 'organizer', '--name', '历史榜回归']
    subprocess.run(import_command, timeout=30, check=True, capture_output=True)
    subprocess.run([*import_command, '--apply'], timeout=30, check=True, capture_output=True)
    try:
        services.start(lan_ip, str(https_port))
        settings = json.loads(services.settings.read_text(encoding='utf-8'))
        assert settings['https_port'] == https_port and settings['lan_ip'] == lan_ip
        for port, process in zip((services.ocr_port, services.admin_port), services.children):
            wait_for_readiness(f'http://127.0.0.1:{port}', process)
        context = None
        if lan_ip:
            assert services.local_url == f'https://{lan_ip}:{https_port}'
            phone_certificate = services.data / 'launcher-export.cer'
            der = phone_certificate.read_bytes()
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            baseline = set(context.get_ca_certs(binary_form=True))
            context.load_verify_locations(cadata=der)
            assert set(context.get_ca_certs(binary_form=True)) - baseline == {der}
            browser = build_opener(ProxyHandler({}), HTTPSHandler(context=context))
            with browser.open(services.network_check_url, timeout=4) as response:
                assert response.status == 200 and response.headers.get('Cache-Control') == 'no-store'
                assert response.headers.get_content_type() == 'text/html'
                assert "connect-src 'none'" in response.headers['Content-Security-Policy']
                assert response.headers['Permissions-Policy'] == 'camera=(self), microphone=()'
                assert '此设备已连通现场 HTTPS' in response.read().decode('utf-8')
            for path, content_type in (('/connect.js', 'javascript'), ('/connect.css', 'css')):
                with browser.open(services.local_url + path, timeout=4) as response:
                    assert response.status == 200 and response.headers.get_content_subtype() == content_type
            for path in ('/connect', '/connect.js', '/connect.css'):
                try:
                    browser.open(Request(services.local_url + path, method='POST'), timeout=4).close()
                except HTTPError as error:
                    assert error.code == 404
                else:
                    raise AssertionError('Phone connection check must not accept uploads.')
            print('Verified the token-free LAN connection check using only the exported phone certificate.')
            for protected_path in ('/manage/', '/api/session', '/api/admin/notices', '/connect.html',
                                   '/mjjf-launcher.exe', '/admin/mjjf-admin.exe', *PRIVATE_PATHS):
                try:
                    browser.open(services.local_url + protected_path, timeout=4).close()
                except HTTPError as error:
                    if error.code != 404:
                        raise
                else:
                    raise AssertionError('LAN entry should not serve management routes.')
        environment = dict(environment, MJJF_E2E_ORIGIN=f'http://127.0.0.1:{services.admin_port}',
                           MJJF_E2E_INTERNAL_CERT='1' if lan_ip else '0',
                           MJJF_E2E_EXPECTED_PLAYER_ORIGIN=services.local_url,
                           MJJF_E2E_LAN_ONLY='1' if lan_ip else '0')
        run_browser_with_desktop_alert(environment, services)
        target = folder / 'verified-backup.sqlite3'
        backup_database(services.database, target)
        with closing(sqlite3.connect(target)) as restored:
            assert restored.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
            event_ids = [row[0] for row in restored.execute("SELECT id FROM events WHERE status = 'finished' ORDER BY id")]
            assert len(event_ids) == 3
            assert restored.execute('SELECT COUNT(*) FROM ranking_snapshots').fetchone()[0] == 12
            assert restored.execute('SELECT COUNT(*) FROM ranking_snapshots WHERE invalidated = 1').fetchone()[0] == 6
            assert restored.execute('SELECT COUNT(*) FROM manual_submissions').fetchone()[0] == 3
            assert restored.execute('SELECT COUNT(*) FROM legacy_archives').fetchone()[0] == 1
        origin = environment['MJJF_E2E_ORIGIN']
        password = environment['MJJF_E2E_PASSWORD']
        expected_rankings = [download_rankings(origin, password, event_id) for event_id in event_ids]
        if burst_tables:
            gc.collect()
            run_burst(origin, services.local_url or origin, context, password, burst_tables)
        services.stop()
        recovered = LocalServices(launchers[0].parent, folder / 'recovered-data', *sorted(ports), https_port=https_port)
        shutil.copyfile(target, recovered.database)
        try:
            recovered.start('')
            assert [download_rankings(origin, password, event_id) for event_id in event_ids] == expected_rankings
        finally:
            recovered.stop()
        if lan_ip:
            fixtures, answers = load_fixtures()
            degraded = LocalServices(launchers[0].parent, folder / 'without-ocr', *sorted(ports), https_port=https_port)
            degraded.worker = folder / 'missing-mjjf-ocr.exe'
            degraded.provision('rehearsal', password)
            try:
                degraded.start(lan_ip)
                assert degraded.ocr_process is None and len(degraded.children) == 2
                tls = ssl.create_default_context(cafile=str(degraded.ca))
                venue = Venue(origin, degraded.local_url, tls, password)
                seed_events(venue)
                expect_unavailable_ocr(venue, Path(environment['MJJF_E2E_IMAGE']).read_bytes())
                recorded = before_upgrade(venue, fixtures)
                after_upgrade(venue, recorded, fixtures, answers, recoverable=True)
                print('Verified packaged manual scoring, approval and final CSV for all three formats with no OCR executable.')
            finally:
                degraded.stop()
        print('Verified Windows first-run account setup, packaged services, live backup and byte-identical ranking CSV recovery.')
        return 0
    except Exception:
        if services.log.is_file():
            print(services.log.read_text(encoding='utf-8', errors='replace')[-8000:], file=sys.stderr)
        raise
    finally:
        services.stop()


def test_cloud_proxy(caddy, folder, environment, app_port, admin, burst_tables):
    origin = environment['MJJF_PUBLIC_ORIGIN']
    original = (BASE / 'deploy' / 'cloud' / 'Caddyfile').read_text(encoding='utf-8')
    site = original.replace('{$MJJF_DOMAIN}', origin).replace('admin:8010', f'127.0.0.1:{app_port}')
    storage = folder / 'caddy'
    config = folder / 'Caddyfile'
    config.write_text(f'{{\n auto_https disable_redirects\n admin off\n skip_install_trust\n'
                      f' storage file_system "{storage.as_posix()}"\n}}\n' + site, encoding='utf-8')
    certificate = storage / 'pki' / 'authorities' / 'local' / 'root.crt'
    proxy_environment = dict(environment, MJJF_E2E_ORIGIN=origin, MJJF_E2E_INTERNAL_CERT='1',
                             MJJF_E2E_EXPECTED_PLAYER_ORIGIN=origin)
    with (folder / 'proxy.log').open('wb') as log, subprocess.Popen(
            [str(caddy), 'run', '--config', str(config)], cwd=folder, stdout=log, stderr=log) as proxy:
        try:
            deadline = time.monotonic() + 12
            while not certificate.is_file() and proxy.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            if not certificate.is_file():
                raise RuntimeError((folder / 'proxy.log').read_text(encoding='utf-8', errors='replace'))
            tls = ssl.create_default_context(cafile=str(certificate))
            opener = build_opener(ProxyHandler({}), HTTPSHandler(context=tls), NoRedirect())
            wait_for_admin(origin, proxy, opener)
            checks(origin, lambda url: fetch(opener, url))
            assert admin.poll() is None
            status = subprocess.run(['node', str(BASE / 'web' / 'smoke.cjs')], cwd=BASE,
                                    env=proxy_environment, timeout=150).returncode
            if not status:
                print('Cloud topology verified locally with trusted HTTPS, secure cookies, MySQL and private OCR.')
                if burst_tables:
                    run_burst(origin, origin, tls, environment['MJJF_E2E_PASSWORD'], burst_tables)
            return status
        finally:
            proxy.terminate()


def main():
    parser = argparse.ArgumentParser(description='Browser smoke test for the two-project local installation')
    parser.add_argument('--recognition', type=Path, default=BASE.parent / 'mjjf')
    parser.add_argument('--ocr-python', default=sys.executable)
    parser.add_argument('--installed-setup', type=Path)
    parser.add_argument('--lan-ip', default='')
    parser.add_argument('--cloud-caddy', type=Path)
    parser.add_argument('--burst-tables', type=int, default=0)
    args = parser.parse_args()
    if not 0 <= args.burst_tables <= 480:
        parser.error('--burst-tables must be between 0 and 480.')
    recognition = args.recognition.resolve()
    database_url = os.environ.get('MJJF_SMOKE_MYSQL_URL', '') if args.cloud_caddy else ''
    if args.cloud_caddy:
        address = urlsplit(database_url)
        if (args.installed_setup or address.scheme != 'mysql' or
                address.hostname not in {'localhost', '127.0.0.1', '::1'} or
                not re.fullmatch(r'/mjjf_smoke_[a-z0-9_]+', address.path) or address.query):
            parser.error('The local cloud smoke needs a fresh loopback MySQL database named mjjf_smoke_* in MJJF_SMOKE_MYSQL_URL.')
    if not (BASE / 'web' / 'dist' / 'index.html').is_file():
        parser.error('Run npm run build under web first.')
    if not (recognition / 'data' / 'ch_PP-OCRv5_rec_mobile_infer.onnx').is_file():
        parser.error('Prepare the recognition model before running this test.')

    workspace = Path(os.path.abspath(os.getenv('TEMP', os.getcwd()))).resolve()
    with TemporaryDirectory(prefix='mjjf-browser-', dir=workspace) as work:
        folder = Path(work).resolve(strict=True)
        if folder.parent != workspace or not folder.name.startswith('mjjf-browser-'):
            raise RuntimeError('Unexpected smoke-test directory.')
        database = database_url or folder / 'test.sqlite3'
        image = folder / 'paper.jpg'
        camera_image = folder / 'camera-paper.jpg'
        historical = folder / 'legacy.sqlite3'
        make_legacy_fixture(historical)
        initialize(database)
        password = secrets.token_hex(2) + '计分'
        referee_password = secrets.token_hex(6)
        if not args.installed_setup:
            create_account(database, 'organizer', password, first_only=True)
        create_image = '\n'.join([
            'import cv2, sys', 'from test_scanner import ScannerTests',
            'fixture = ScannerTests()',
            'assert cv2.imwrite(sys.argv[1], fixture.completed_sheet({1: [12, -4, -8, 0], 3: [-2, 6, 0, -4]}), [cv2.IMWRITE_JPEG_QUALITY, 95])',
            'assert cv2.imwrite(sys.argv[2], fixture.completed_sheet({1: [-6, 0, 9, -3], 3: [4, -5, -2, 3]}), [cv2.IMWRITE_JPEG_QUALITY, 95])',
        ])
        subprocess.run([args.ocr_python, '-c', create_image, str(image), str(camera_image)], cwd=recognition, check=True)
        browser_environment = dict(os.environ, MJJF_E2E_PASSWORD=password, MJJF_E2E_IMAGE=str(image),
                                   MJJF_E2E_CAMERA_IMAGE=str(camera_image),
                                   MJJF_E2E_REVIEWER_PASSWORD=referee_password,
                                   MJJF_E2E_OCR_PYTHON=args.ocr_python)
        if args.installed_setup:
            return test_windows_installation(args.installed_setup.resolve(strict=True), folder, browser_environment,
                                             args.lan_ip, historical, args.burst_tables)
        worker_port, app_port = available_port(), available_port()
        while app_port == worker_port:
            app_port = available_port()
        origin = f'http://127.0.0.1:{app_port}'
        environment = dict(browser_environment, MJJF_OCR_TOKEN=secrets.token_urlsafe(32),
                           MJJF_ADMIN_SECRET=secrets.token_urlsafe(32), MJJF_E2E_ORIGIN=origin,
                           MJJF_OCR_ORIGIN=f'http://127.0.0.1:{worker_port}')
        if args.cloud_caddy:
            proxy_port = available_port()
            while proxy_port in {worker_port, app_port}:
                proxy_port = available_port()
            environment['MJJF_PUBLIC_ORIGIN'] = f'https://127.0.0.1:{proxy_port}'
        with subprocess.Popen([args.ocr_python, 'ocr_service.py', '--port', str(worker_port), '--warmup'], cwd=recognition,
                              env=environment) as worker:
            try:
                wait_for_readiness(environment['MJJF_OCR_ORIGIN'], worker)
                if database_url:
                    environment['MJJF_ADMIN_DATABASE_URL'] = database_url
                app_command = [sys.executable, str(BASE / 'admin_app.py')]
                if not database_url:
                    app_command.extend(['--db', str(database)])
                subprocess.run([*app_command, 'import-legacy', '--source', str(historical), '--owner', 'organizer',
                                '--name', '历史榜回归', '--apply'], cwd=BASE, env=environment, timeout=30, check=True)
                app_command.extend(['serve', '--behind-proxy' if args.cloud_caddy else '--dev-http',
                                    '--port', str(app_port), '--player-web', str(recognition / 'static')])
                with subprocess.Popen(app_command, cwd=BASE, env=environment) as admin:
                    try:
                        wait_for_readiness(origin, admin)
                        if args.cloud_caddy:
                            return test_cloud_proxy(args.cloud_caddy.resolve(strict=True), folder, environment, app_port, admin,
                                                    args.burst_tables)
                        process = subprocess.run(['node', str(BASE / 'web' / 'smoke.cjs')], cwd=BASE,
                                                 env=environment, timeout=150)
                        if not process.returncode and args.burst_tables:
                            run_burst(origin, origin, None, password, args.burst_tables)
                        return process.returncode
                    finally:
                        admin.terminate()
            finally:
                worker.terminate()


if __name__ == '__main__':
    sys.exit(main())
