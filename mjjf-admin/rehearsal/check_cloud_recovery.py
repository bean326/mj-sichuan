import argparse
import os
import secrets
import ssl
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import URLError

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

from database import create_account, initialize
from deploy.cloud.check_public import checks, fetch
from rehearsal.match_recovery import Venue, after_upgrade, before_upgrade, expect_unavailable_ocr, load_fixtures, seed_events
from smoke_browser import available_port, wait_for_readiness
from smoke_burst import client


HOST = '127.0.0.1'
SCHEMA = 'mjjf_recovery'
APP = 'mjjf'
BACKGROUND = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def execute(command, **options):
    return subprocess.run(command, check=True, timeout=90, creationflags=BACKGROUND, **options)


@contextmanager
def process(command, label, folder, env=None):
    log_path = folder / f'{label}.log'
    with log_path.open('wb') as log:
        child = subprocess.Popen(command, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                 stderr=subprocess.STDOUT, creationflags=BACKGROUND)
        try:
            yield child
        except Exception:
            print(log_path.read_text(encoding='utf-8', errors='replace')[-3500:], file=sys.stderr)
            raise
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=8)


def free_port(excluded):
    while (port := available_port()) in excluded:
        pass
    excluded.add(port)
    return port


@contextmanager
def mysql_instance(tools, folder, port, password):
    folder.mkdir()
    data = folder / 'data'
    server = [tools['mysqld'], '--no-defaults', f'--datadir={data}', f'--bind-address={HOST}', f'--port={port}', '--mysqlx=OFF']
    if os.name == 'nt':
        server.append('--console')
    execute([*server, '--initialize-insecure'], cwd=folder, stdout=subprocess.DEVNULL)
    connection = ['--no-defaults', '--protocol=TCP', f'--host={HOST}', f'--port={port}']
    credentials = dict(os.environ, MYSQL_PWD=password)
    root_environment = dict(os.environ, MYSQL_PWD='')
    with process(server, 'mysql', folder) as running:
        root = [tools['mysql'], *connection, '--user=root']
        root_admin = [tools['mysqladmin'], *connection, '--user=root']
        deadline = time.monotonic() + 45
        while running.poll() is None and time.monotonic() < deadline:
            ping = subprocess.run([*root_admin, '--silent', 'ping'], stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, env=root_environment, timeout=3, creationflags=BACKGROUND)
            if ping.returncode == 0:
                break
            time.sleep(0.25)
        else:
            raise RuntimeError('隔离 MySQL 实例未启动。')
        try:
            setup = (f'CREATE DATABASE {SCHEMA} CHARACTER SET utf8mb4; '
                     f"CREATE USER '{APP}'@'{HOST}' IDENTIFIED BY '{password}'; "
                     f"GRANT ALL ON {SCHEMA}.* TO '{APP}'@'{HOST}';")
            execute(root, input=setup.encode('ascii'), env=root_environment, stdout=subprocess.DEVNULL)
            yield (f'mysql://{APP}:{password}@{HOST}:{port}/{SCHEMA}', connection, credentials)
        finally:
            if running.poll() is None:
                execute([*root_admin, 'shutdown'], env=root_environment, stdout=subprocess.DEVNULL)
                running.wait(timeout=15)


def copy_database(tools, source, target, dump):
    _, source_args, source_env = source
    _, target_args, target_env = target
    with dump.open('xb') as stream:
        execute([tools['mysqldump'], *source_args, f'--user={APP}', '--single-transaction', '--no-tablespaces',
                 '--set-gtid-purged=OFF', SCHEMA], stdout=stream, env=source_env)
    assert dump.stat().st_size > 0
    with dump.open('rb') as stream:
        execute([tools['mysql'], *target_args, f'--user={APP}', SCHEMA], stdin=stream, env=target_env)


@contextmanager
def cloud_venue(folder, caddy, app_port, origin, database, secret, password, label):
    player_web = BASE.parent / 'mjjf' / 'static'
    absent_ocr = f'http://{HOST}:{free_port({3306, 33060, app_port})}'
    environment = dict(os.environ, MJJF_ADMIN_DATABASE_URL=database, MJJF_ADMIN_SECRET=secret,
                       MJJF_PUBLIC_ORIGIN=origin, MJJF_OCR_TOKEN=secrets.token_hex(32), MJJF_OCR_ORIGIN=absent_ocr)
    command = [sys.executable, str(BASE / 'admin_app.py'), 'serve', '--behind-proxy',
               '--port', str(app_port), '--player-web', str(player_web)]
    with process(command, f'admin-{label}', folder, environment) as admin:
        wait_for_readiness(f'http://{HOST}:{app_port}', admin)
        storage = folder / 'caddy'
        config = folder / 'Caddyfile'
        template = (BASE / 'deploy' / 'cloud' / 'Caddyfile').read_text(encoding='utf-8')
        options = f'{{\n auto_https disable_redirects\n admin off\n skip_install_trust\n storage file_system "{storage.as_posix()}"\n}}\n'
        config.write_text(options + template.replace('{$MJJF_DOMAIN}', origin).replace('admin:8010', f'{HOST}:{app_port}'),
                          encoding='utf-8')
        authority = storage / 'pki' / 'authorities' / 'local' / 'root.crt'
        with process([caddy, 'run', '--config', str(config)], f'proxy-{label}', folder) as proxy:
            deadline = time.monotonic() + 20
            while proxy.poll() is None and time.monotonic() < deadline:
                try:
                    tls = ssl.create_default_context(cafile=str(authority))
                    opener = client(tls)
                    with opener.open(origin + '/manage/', timeout=2) as response:
                        assert response.status == 200
                    break
                except (OSError, URLError):
                    time.sleep(0.2)
            else:
                raise RuntimeError('隔离 HTTPS 未启动。')
            checks(origin, lambda url: fetch(opener, url))
            yield Venue(origin, origin, tls, password), authority.read_bytes()


def verify(tools, caddy):
    fixtures, answers = load_fixtures()
    ports = {3306, 33060}
    source_port, target_port, app_port, https_port = (free_port(ports) for _ in range(4))
    origin = f'https://{HOST}:{https_port}'
    secret, admin_password = secrets.token_hex(32), secrets.token_hex(6)
    with TemporaryDirectory(prefix='mjjf-cloud-recovery-') as temporary:
        folder = Path(temporary)
        with mysql_instance(tools, folder / 'target', target_port, secrets.token_hex(24)) as target:
            with mysql_instance(tools, folder / 'source', source_port, secrets.token_hex(24)) as source:
                initialize(source[0])
                create_account(source[0], 'rehearsal', admin_password)
                with cloud_venue(folder, caddy, app_port, origin, source[0], secret, admin_password, 'source') as (venue, ca):
                    seed_events(venue)
                    expect_unavailable_ocr(venue, b'missing OCR rehearsal')
                    records = before_upgrade(venue, fixtures)
                copy_database(tools, source, target, folder / 'tournament.sql')
            with cloud_venue(folder, caddy, app_port, origin, target[0], secret, admin_password, 'restored') as (venue, new_ca):
                assert new_ca == ca
                after_upgrade(venue, records, fixtures, answers, recoverable=True)
    print('MySQL 独立实例恢复通过；测试进程已退出，未接触现有数据库。', flush=True)


def main():
    parser = argparse.ArgumentParser(description='用两个全新的回环 MySQL 实例验证云端未结束赛事的备份和恢复。')
    parser.add_argument('--mysql-bin', required=True, type=Path, help='含 MySQL 8.4 服务和客户端工具的 bin 目录。')
    parser.add_argument('--caddy', required=True, type=Path)
    options = parser.parse_args()
    extension = '.exe' if os.name == 'nt' else ''
    tools = {name: str((options.mysql_bin / (name + extension)).resolve(strict=True))
             for name in ('mysql', 'mysqladmin', 'mysqld', 'mysqldump')}
    verify(tools, str(options.caddy.resolve(strict=True)))


if __name__ == '__main__':
    main()
