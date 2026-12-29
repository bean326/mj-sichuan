"""独立 FY3 试用站。运行环境随包提供，成绩和站点设置保存在运行目录之外。"""

import argparse
import configparser
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback


ROOT = Path(__file__).resolve().parent
CONFIG = Path('site.json')
STOP = Path('stop.request')


def running_log(settings):
    # 兼容更新前仍在运行的进程，其 site.json 尚未记录日志路径。
    return settings.get('log_file', str(Path.cwd() / 'fy3.log'))


def is_ip(host):
    try:
        ipaddress.IPv4Address(host)
        return True
    except ValueError:
        return False


def show(settings):
    host, port = settings['host'], settings['port']
    address = host if port == 443 else f'{host}:{port}'
    print(f"FY3 已在后台运行。仅向测试者分享以下完整链接\nhttps://{address}/invite/{settings['invite']}")
    if is_ip(host):
        print(f'请放行 TCP {port}。IP 模式使用本地证书，手机可能提示证书不受信任。直接扫描建议使用域名。')
    else:
        print(f'请确认域名解析正确并放行 TCP 80、443 和站点端口 {port}。首次自动签发证书可能需要稍等。')
    print(f'运行数据目录为 {Path.cwd()}')
    print(f'日志文件为 {running_log(settings)}')


def read_config():
    config = configparser.ConfigParser(interpolation=None)
    filename = ROOT.parent / 'config.ini'
    try:
        with filename.open(encoding='utf-8-sig') as stream:
            config.read_file(stream)
        web = config['server']
        port = int(web['port']) if web['port'] else None
        log_dir = Path(web.get('log_dir') or 'log').expanduser()
        log_file = (filename.parent / log_dir / 'fy3.log').resolve()
        db = config['mysql']
        mysql = None
        if db['host']:
            if not db['database'] or not db['user'] or not 1 <= db.getint('port') <= 65535:
                sys.exit('请检查 config.ini 中的 MySQL 库名、用户名和端口。')
            mysql = dict(host=db['host'], port=db.getint('port'), database=db['database'],
                         user=db['user'], password=db['password'])
            if db.get('ssl_ca'):
                mysql.update(ssl_ca=db['ssl_ca'], ssl_verify_cert=True, ssl_verify_identity=True)
        return web['host'], port, mysql, log_file
    except RuntimeError:
        sys.exit('请检查 config.ini 的 [server] log_dir，无法解析日志目录。')
    except (OSError, ValueError, KeyError, TypeError, configparser.Error):
        sys.exit('读取 config.ini 失败，请检查配置分组、端口及文件编码。')


def configure(args, current):
    host = args.host or current.get('host')
    if not host:
        sys.exit('请先在 config.ini 的 [server] 下填写 host（服务器 IPv4 地址或域名），再运行 sh start.sh。')
    host = host.lower()
    label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    if host == '0.0.0.0' or len(host) > 253 or not (is_ip(host) or re.fullmatch(rf'(?:{label}\.)+[a-z]{{2,63}}', host)):
        sys.exit('请检查 config.ini 的 [server] host，填写手机可以访问的 IPv4 地址或域名，不带协议、端口或路径。')
    port = args.port
    if port is None:
        port = current['port'] if host == current.get('host') else (8443 if is_ip(host) else 443)
    if not 1 <= port <= 65535 or port == 80:
        sys.exit('请指定 1–65535 之间的 HTTPS 端口，80 留给 HTTP。')
    invite = current['invite'] if host == current.get('host') else secrets.token_hex(32)
    if not re.fullmatch('[0-9a-f]{64}', invite):
        sys.exit('试用站邀请配置无效，请检查 site.json。')
    return dict(host=host, port=port, invite=invite)


def serve(settings, mysql, ready):
    from app import create_app
    from digit_scan import session
    from waitress import create_server

    session()
    os.environ.pop('MJJF_ACCESS_TOKEN', None)
    app = create_app(Path.cwd() / 'scores.sqlite3', fy3_only=True, mysql=mysql)
    server = create_server(app, unix_socket='fy3.sock', unix_socket_perms='600', threads=6,
                           max_request_body_size=5 * 1024 * 1024)
    worker = threading.Thread(target=server.run, daemon=True)
    worker.start()
    host, port = settings['host'], settings['port']
    local = is_ip(host)
    options = f'auto_https disable_redirects\nskip_install_trust\ndefault_sni {host}' if local else ''
    env = dict(os.environ, TRIAL_DOMAIN=f'https://{host}:{port}', TRIAL_INVITE=settings['invite'],
               TRIAL_OPTIONS=options, TRIAL_TLS='tls internal' if local else '',
               TRIAL_UPSTREAM='unix/./fy3.sock', XDG_DATA_HOME=str(Path.cwd() / 'data'),
               XDG_CONFIG_HOME=str(Path.cwd() / 'config'))
    gateway = subprocess.Popen([ROOT / 'caddy', 'run', '--config', ROOT / 'Caddyfile', '--adapter', 'caddyfile'],
                               env=env)
    try:
        for _ in range(100):
            time.sleep(.1)
            if gateway.poll() is not None or not worker.is_alive():
                raise RuntimeError('站点启动失败，请检查端口和权限。')
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=.2):
                    break
            except OSError:
                continue
        else:
            raise RuntimeError('等待 HTTPS 端口超时。')
        tmp = CONFIG.with_suffix('.tmp')
        tmp.write_text(json.dumps(settings), encoding='ascii')
        tmp.replace(CONFIG)
        os.write(ready, b'1')
        os.close(ready)
        while gateway.poll() is None and worker.is_alive() and not STOP.exists():
            time.sleep(.25)
    finally:
        if gateway.poll() is None:
            gateway.terminate()
            gateway.wait(timeout=10)
        server.close()
        STOP.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description='启动或停止 FY3 识别试用站')
    parser.add_argument('host', nargs='?', help='可选，覆盖 config.ini 的站点地址')
    parser.add_argument('--port', type=int, help='可选，覆盖 config.ini 的 HTTPS 端口')
    parser.add_argument('--stop', action='store_true', help='停止服务并保留成绩')
    args = parser.parse_args()
    if not args.stop:
        host, port, mysql, log_file = read_config()
        args.host = args.host or host
        if args.port is None:
            args.port = port
    current = json.loads(CONFIG.read_text(encoding='ascii')) if CONFIG.exists() else {}
    lock = open('service.lock', 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if args.stop:
            STOP.touch()
            for _ in range(100):
                time.sleep(.15)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    print('FY3 已停止，成绩已保留。')
                    return
                except BlockingIOError:
                    continue
            sys.exit(f'停止超时，请查看 {running_log(current)}。')
        if not current:
            sys.exit('FY3 正在启动，请稍后再试。')
        if ((args.host and args.host.lower() != current['host'])
                or (args.port is not None and args.port != current['port'])
                or str(log_file) != running_log(current)):
            sys.exit('配置已修改，请先运行 sh stop.sh，再运行 sh start.sh。')
        show(current)
        return
    if args.stop:
        print('FY3 当前未运行。')
        return
    settings = configure(args, current)
    ports = {settings['port']}
    if not is_ip(settings['host']):
        ports.add(80)
    for port in sorted(ports):
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(('0.0.0.0', port))
            except PermissionError:
                sys.exit(f'没有监听 {port} 端口的权限，请使用有权限的账号启动。')
            except OSError as error:
                sys.exit(f'不能监听 {port} 端口，请检查端口占用。{error}')
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log = log_file.open('a')
    except OSError as error:
        sys.exit(f'无法写入日志 {log_file}，请检查 config.ini 的 [server] log_dir 和目录权限。{error}')
    settings['log_file'] = str(log_file)
    STOP.unlink(missing_ok=True)
    print('正在启动 FY3，数据库为 ' + ('MySQL' if mysql else 'SQLite') + '……', flush=True)
    reader, writer = os.pipe()
    if os.fork():
        log.close()
        os.close(writer)
        if os.read(reader, 1) != b'1':
            sys.exit(f"启动失败，请检查数据库配置和站点端口。日志见 {log_file}")
        show(settings)
        return
    os.close(reader)
    os.setsid()
    with open(os.devnull) as inp, log:
        os.dup2(inp.fileno(), 0)
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
    signal.signal(signal.SIGTERM, lambda *_: STOP.touch())
    try:
        serve(settings, mysql, writer)
    except Exception:
        traceback.print_exc()
        sys.exit(1)


if __name__ == '__main__':
    main()
