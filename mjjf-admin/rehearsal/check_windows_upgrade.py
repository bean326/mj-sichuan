import argparse
import secrets
import ssl
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

from deploy.windows.launch_local import LocalServices, STARTUP_FLAGS, entrance_port
from rehearsal.match_recovery import Venue, after_upgrade, before_upgrade, load_fixtures
from rehearsal.start_site import seed
from smoke_browser import available_port


def install(setup, root):
    before = set(root.glob('version-*/mjjf-launcher.exe'))
    subprocess.run([str(setup), '--install-only', '--install-root', str(root)], check=True, timeout=120,
                   creationflags=STARTUP_FLAGS)
    return set(root.glob('version-*/mjjf-launcher.exe')) - before


def local_venue(services, password):
    return Venue(services.manager_url.removesuffix('/manage/'), services.local_url,
                 ssl.create_default_context(cafile=str(services.ca)), password)


def verify(previous, current, address, port, recoverable):
    if previous == current:
        raise ValueError('请传入两个不同版本的安装包。')
    fixtures, answers = load_fixtures()
    with TemporaryDirectory(prefix='mjjf-upgrade-') as temporary:
        workspace = Path(temporary)
        root = workspace / 'programs'
        data = workspace / 'data'
        admin_port, ocr_port = available_port(), available_port()
        while ocr_port in (admin_port, port) or admin_port == port:
            admin_port, ocr_port = available_port(), available_port()
        password = secrets.token_hex(6)
        older_launcher, = install(previous, root)
        older = LocalServices(older_launcher.parent, data, admin_port, ocr_port, port)
        try:
            older.provision('rehearsal', password)
            older.start(address)
            seed(older, password, workspace)
            recorded = before_upgrade(local_venue(older, password), fixtures)
        finally:
            older.stop()
        new_launcher, = install(current, root)
        assert older_launcher.is_file() and new_launcher.is_file()
        newer = LocalServices(new_launcher.parent, data, admin_port, ocr_port, port)
        assert not install(current, root), '同一版本重复安装不应生成新目录。'
        certificate, settings = newer.ca.read_bytes(), newer.settings.read_bytes()
        try:
            newer.start(address)
            assert newer.ca.read_bytes() == certificate and newer.settings.read_bytes() == settings
            after_upgrade(local_venue(newer, password), recorded, fixtures, answers, recoverable)
        finally:
            newer.stop()


def main():
    parser = argparse.ArgumentParser(description='用两个真实 Windows 安装包在隔离目录验证跨版本升级和未结束赛事。')
    parser.add_argument('--previous', required=True, type=Path)
    parser.add_argument('--current', required=True, type=Path)
    parser.add_argument('--lan-ip', required=True)
    parser.add_argument('--port', required=True, type=entrance_port)
    parser.add_argument('--previous-qr-recoverable', action='store_true', help='旧包支持后台恢复已发二维码时启用。')
    args = parser.parse_args()
    verify(args.previous.resolve(strict=True), args.current.resolve(strict=True), args.lan_ip, args.port,
           args.previous_qr_recoverable)


if __name__ == '__main__':
    main()
