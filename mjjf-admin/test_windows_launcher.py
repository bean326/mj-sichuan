import base64
import errno
import hashlib
import importlib.util
import json
import os
import socket
import sqlite3
import subprocess
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from zipfile import ZipFile

from deploy.windows.install_local import install_package, installer_window, remember_install_root, remembered_install_root
from deploy.windows.launch_local import (
    DesktopNotices, EntranceConflict, LocalServices, check_entrance, default_address, entrance_port, local_addresses,
    export_phone_certificate, pending_notices,
)
from rehearsal.start_site import write_qr


class WindowsLauncherTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Requires a Windows desktop')
    def test_installer_browse_passes_chosen_folder_to_installation(self):
        from deploy.windows import install_local

        with TemporaryDirectory() as directory:
            parent = Path(directory)
            chosen = parent / '三少麻将计分系统'
            launcher = chosen / 'version-test' / install_local.LAUNCHER
            gui = install_local.tk.Tk()
            errors = []
            close_on_success = gui.destroy

            def close():
                gui.after_cancel(guard)
                close_on_success()

            gui.destroy = close

            def drive():
                group, = gui.winfo_children()
                folder, = (widget for widget in group.winfo_children() if isinstance(widget, install_local.ttk.Frame))
                browse, = (widget for widget in folder.winfo_children() if isinstance(widget, install_local.ttk.Button))
                install, = (widget for widget in group.winfo_children() if isinstance(widget, install_local.ttk.Button))
                browse.invoke()
                install.invoke()

            def fail(_kind, error, _trace):
                errors.append(error)
                gui.destroy()

            gui.report_callback_exception = fail
            gui.after_idle(drive)
            guard = gui.after(8000, lambda: fail(None, TimeoutError('Installer did not launch.'), None))
            with patch.object(install_local.tk, 'Tk', return_value=gui), \
                    patch.object(install_local.filedialog, 'askdirectory', return_value=str(chosen)), \
                    patch.object(install_local, 'install_package', return_value=launcher) as unpack, \
                    patch.object(install_local, 'remember_install_root') as remember, \
                    patch.object(install_local.os, 'startfile') as launch:
                installer_window(parent / 'payload.zip', parent)
            self.assertFalse(errors)
            unpack.assert_called_once_with(parent / 'payload.zip', chosen)
            remember.assert_called_once_with(chosen)
            launch.assert_called_once_with(launcher)

    def test_installer_reuses_selected_folder_and_same_package(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            chosen = root / '三少麻将计分系统'
            location = root / 'settings' / 'install-location.txt'
            archive = root / 'payload.zip'
            files = ('mjjf-launcher.exe', 'admin/mjjf-admin.exe', 'ocr/mjjf-ocr.exe', 'proxy/caddy.exe',
                     'ocr/player-web/index.html', 'connect.html', 'connect.js', 'connect.css')
            with ZipFile(archive, 'w') as package:
                for name in files:
                    package.writestr(name, name)
            self.assertEqual(remembered_install_root(location, root), root)
            launcher = install_package(archive, chosen)
            remember_install_root(launcher.parent.parent, location)
            self.assertEqual(remembered_install_root(location, root), chosen.resolve())
            installed_at = launcher.stat().st_mtime_ns
            self.assertEqual(install_package(archive, chosen), launcher)
            self.assertEqual(launcher.stat().st_mtime_ns, installed_at)
            self.assertEqual(list(chosen.iterdir()), [launcher.parent])

    def test_ocr_start_failure_does_not_stop_required_services(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            services = LocalServices(root / 'program', root / 'data')
            for executable in (services.admin, services.proxy):
                executable.parent.mkdir(parents=True, exist_ok=True)
                executable.touch()
            services.player_web.mkdir(parents=True)
            administrator = Mock()
            proxy = Mock()
            with patch('deploy.windows.launch_local.check_entrance'), \
                    patch('deploy.windows.launch_local.subprocess.Popen',
                          side_effect=[FileNotFoundError('missing OCR'), administrator, proxy]) as spawn, \
                    patch.object(services, 'wait_until_serving') as ready:
                try:
                    services.start('192.168.31.229')
                    ready.assert_called_once_with([administrator, proxy])
                    self.assertIsNone(services.ocr_process)
                    self.assertEqual(spawn.call_count, 3)
                    self.assertIn('OCR unavailable', services.log.read_text(encoding='utf-8'))
                finally:
                    services.stop()

    def test_phone_certificate_export_never_writes_a_private_key_or_bundle(self):
        with TemporaryDirectory() as folder:
            pem = Path(folder) / 'root.crt'
            output = Path(folder) / 'phone.cer'
            certificate = '-----BEGIN CERTIFICATE-----\nY2VydGlmaWNhdGU=\n-----END CERTIFICATE-----\n'
            private_key = '-----BEGIN PRIVATE KEY-----\nY2VydGlmaWNhdGU=\n-----END PRIVATE KEY-----\n'
            for contents in (private_key, certificate + private_key, certificate + certificate, certificate,
                             '-----BEGIN CERTIFICATE-----\n-----END CERTIFICATE-----\n'):
                with self.subTest(contents=contents):
                    pem.write_text(contents, encoding='ascii')
                    with self.assertRaises(ValueError):
                        export_phone_certificate(pem, output)
                    self.assertFalse(output.exists())

    def test_discovered_addresses_prioritize_wifi_and_reject_non_lan_ipv4(self):
        entries = [{'address': '10.0.0.6', 'wifi': False}, {'address': '192.168.31.229', 'wifi': True},
                   {'address': '192.168.31.229', 'wifi': False}, {'address': '192.168.31.8', 'wifi': True},
                   {'address': '169.254.0.8', 'wifi': True}, {'address': '100.64.0.7', 'wifi': False},
                   {'address': '::1', 'wifi': False}, {'address': '127.0.0.1', 'wifi': True}, 'invalid']
        with patch('deploy.windows.launch_local.os', new=Mock(name='os', environ={'SystemRoot': r'C:\Windows'})) as system, \
                patch('deploy.windows.launch_local.subprocess.run', return_value=Mock(stdout=json.dumps(entries))) as run:
            system.name = 'nt'
            self.assertEqual(local_addresses(), ('192.168.31.8', '192.168.31.229', '10.0.0.6'))
        command = run.call_args.args[0]
        self.assertIn('Get-NetAdapter -Physical', command[-1])
        self.assertIn('Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred', command[-1])
        self.assertTrue(run.call_args.kwargs['check'])

    def test_network_query_failure_never_guesses_an_address_from_hostname(self):
        with patch('deploy.windows.launch_local.os', new=Mock(environ={'SystemRoot': r'C:\Windows'})) as system, \
                patch('deploy.windows.launch_local.subprocess.run', side_effect=subprocess.TimeoutExpired('powershell', 12)), \
                patch('deploy.windows.launch_local.socket.getaddrinfo') as resolve:
            system.name = 'nt'
            self.assertEqual(local_addresses(), ())
            resolve.assert_not_called()

    def test_startup_keeps_present_address_and_explicit_local_only_setting(self):
        addresses = ('192.168.31.229', '10.0.0.6')
        self.assertEqual(default_address({}, addresses), addresses[0])
        self.assertEqual(default_address({'lan_ip': addresses[1]}, addresses), addresses[1])
        self.assertEqual(default_address({'lan_ip': '10.8.0.3'}, addresses), addresses[0])
        self.assertEqual(default_address({'lan_ip': ''}, addresses), '')
        self.assertEqual(default_address({'lan_ip': '10.8.0.3'}, ()), '')

    @unittest.skipUnless(all(importlib.util.find_spec(name) for name in ('cv2', 'zxingcpp')), 'Requires the OCR dependencies.')
    def test_rehearsal_qr_decodes_links_missed_by_opencv_detector(self):
        import cv2
        import zxingcpp

        token = base64.urlsafe_b64encode(hashlib.sha256(b'mjjf-qr-test-6').digest()).decode().rstrip('=')
        link = f'https://192.168.31.229:8453/submit/#{token}'
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'round.png'
            write_qr(link, path)
            result = zxingcpp.read_barcode(cv2.imread(str(path)), formats=zxingcpp.BarcodeFormat.QRCode)
            self.assertEqual(result.text, link)

    def test_stopping_desktop_notices_cancels_the_poll_timer(self):
        root = Mock()
        root.after.return_value = 'notice-timer'
        services = Mock()
        with patch('deploy.windows.launch_local.tk.StringVar'), patch('deploy.windows.launch_local.pending_notices', return_value=(0, 0, 0)):
            notices = DesktopNotices(root, services)
            notices.poll()
            root.after.assert_called_once_with(2000, notices.poll)
            notices.stop()
            notices.stop()
            root.after_cancel.assert_called_once_with('notice-timer')

    def test_multiple_pending_submissions_are_counted_once(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'reminders.sqlite3'
            with closing(sqlite3.connect(path)) as database:
                database.execute('CREATE TABLE submissions (id INTEGER PRIMARY KEY, state TEXT)')
                database.executemany('INSERT INTO submissions VALUES (?, ?)', [(1, 'pending'), (2, 'approved'), (3, 'pending')])
                database.commit()
                self.assertEqual(pending_notices(path, 0), (3, 2, 2))
                self.assertEqual(pending_notices(path, 3), (3, 2, 0))
                database.execute("UPDATE submissions SET state = 'approved' WHERE id = 3")
                database.execute("INSERT INTO submissions VALUES (4, 'pending')")
                database.commit()
                self.assertEqual(pending_notices(path, 3), (4, 2, 1))

    def test_scan_port_validation(self):
        for value, expected in ((1024, 1024), (' 8444 ', 8444), ('65535', 65535)):
            self.assertEqual(entrance_port(value), expected)
        for value in ('', '１２３４', '1023', '65536', '8443.0', '8443/foo', '9' * 100):
            with self.subTest(value=value), self.assertRaises(ValueError):
                entrance_port(value)

    def test_conflict_does_not_close_the_existing_service(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as active:
            active.bind(('127.0.0.1', 0))
            active.listen()
            address, port = active.getsockname()
            with self.assertRaisesRegex(EntranceConflict, f'{address}:{port}.*更换 HTTPS 端口') as conflict:
                check_entrance(address, port)
            self.assertNotEqual(port, conflict.exception.alternative)
            check_entrance(address, conflict.exception.alternative)
            with socket.create_connection((address, port), timeout=1):
                accepted, _peer = active.accept()
                accepted.close()

    def test_udp_conflict_also_suggests_another_port(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as active:
            active.bind(('127.0.0.1', 0))
            address, port = active.getsockname()
            with self.assertRaises(EntranceConflict) as conflict:
                check_entrance(address, port)
            check_entrance(address, conflict.exception.alternative)

    def test_missing_wifi_address_does_not_suggest_a_port(self):
        address = '192.168.31.229'
        with patch('deploy.windows.launch_local.bind_entrance', side_effect=OSError(errno.EADDRNOTAVAIL, '')) as bind:
            with self.assertRaisesRegex(RuntimeError, f'没有 Wi-Fi 地址 {address}') as failure:
                check_entrance(address, 8443)
            self.assertNotIsInstance(failure.exception, EntranceConflict)
        bind.assert_called_once_with(address, 8443)

    def test_alternative_respects_port_bounds_and_service_ports(self):
        with patch('deploy.windows.launch_local.bind_entrance', side_effect=[OSError(errno.EADDRINUSE, ''), None]) as bind:
            with self.assertRaises(EntranceConflict) as conflict:
                check_entrance('127.0.0.1', 65535, (65534,))
        self.assertEqual(conflict.exception.alternative, 65533)
        self.assertEqual([call.args[1] for call in bind.call_args_list], [65535, 65533])

    def test_saved_port_and_address_keep_existing_instance_credentials(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            services = LocalServices(root / 'program', root / 'data')
            original = services.configuration('192.168.2.8')
            self.assertEqual(original['https_port'], 8443)
            services.https_port = 9443
            saved = services.configuration('')
            self.assertEqual(saved, {**original, 'https_port': 9443, 'lan_ip': ''})
