import argparse
import csv
import json
import secrets
import ssl
import subprocess
import sys
from pathlib import Path
from tempfile import mkdtemp

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

from deploy.windows import launch_local
from rulesets import DOUBLES, MAX_HANDS, MCR, SICHUAN
from smoke_burst import client, request


def write_qr(link, destination):
    import cv2
    import zxingcpp

    matrix = cv2.QRCodeEncoder_create().encode(link)
    quiet = cv2.copyMakeBorder(matrix, 4, 4, 4, 4, cv2.BORDER_CONSTANT, value=255)
    qr = cv2.resize(quiet, None, fx=8, fy=8, interpolation=cv2.INTER_NEAREST)
    success, encoded = cv2.imencode('.png', qr)
    if not success:
        raise RuntimeError('无法写出演练二维码。')
    result = zxingcpp.read_barcode(cv2.imdecode(encoded, cv2.IMREAD_GRAYSCALE), formats=zxingcpp.BarcodeFormat.QRCode)
    if result is None or result.text != link:
        raise RuntimeError('演练二维码不能还原为当前的选手地址。')
    destination.write_bytes(encoded.tobytes())


def seed(services, password, folder):
    origin = services.manager_url.removesuffix('/manage/')
    manager = client(cookies=True)
    session = request(manager, origin, '/api/session')
    logged_in = request(manager, origin, '/api/session/login', method='POST',
                        headers={'X-CSRF-Token': session['csrf_token']},
                        body={'username': 'rehearsal', 'password': password})
    auth = {'X-CSRF-Token': logged_in['csrf_token']}
    player = client(ssl.create_default_context(cafile=str(services.ca)))
    phone_certificate = folder / 'MJJF-venue-root.cer'
    fingerprint = launch_local.export_phone_certificate(services.ca, phone_certificate)
    write_qr(services.network_check_url, folder / 'phone-check.png')
    access = {'manage': services.manager_url, 'network_check': services.network_check_url,
              'certificate': str(services.ca), 'phone_certificate': str(phone_certificate),
              'certificate_sha256': fingerprint, 'network_check_qr': str(folder / 'phone-check.png'),
              'account': 'rehearsal', 'events': []}
    assert '此设备已连通现场 HTTPS' in request(player, services.local_url, '/connect')
    for number, (label, mode, filename) in enumerate((('川麻单打', SICHUAN, 'players.csv'),
                                                       ('川麻双打', DOUBLES, 'teams.csv'),
                                                       ('国标单打', MCR, 'players.csv')), 1):
        name = '真机演练 · ' + label
        event = request(manager, origin, '/api/admin/events', 201, method='POST', headers=auth,
                        body={'name': name, 'ruleset': mode, 'round_count': 2, 'hands_per_round': MAX_HANDS[mode]})
        base = '/api/admin/events/' + event['id']
        with (BASE / 'rehearsal' / filename).open(encoding='utf-8-sig', newline='') as data:
            next(data)
            fields = ('code', 'name', 'team_code', 'team_name') if mode == DOUBLES else ('code', 'name')
            roster = [dict(zip(fields, row, strict=True)) for row in csv.reader(data) if row]
        request(manager, origin, base + '/roster', method='PUT', body={'players': roster}, headers=auth)
        seating = (('001', '003', '002', '004'), ('005', '007', '006', '008')) if mode == DOUBLES else (
            ('001', '002', '003', '004'), ('005', '006', '007', '008'))
        tables = [{'table': ordinal, 'codes': list(codes)} for ordinal, codes in enumerate(seating, 1)]
        for round_no in (1, 2):
            request(manager, origin, f'{base}/rounds/{round_no}/seats', method='PUT', headers=auth, body={'tables': tables})
        opened = request(manager, origin, f'{base}/rounds/1/open', method='POST', headers=auth)
        token = opened['token']
        info = request(player, services.local_url, '/api/submit/session', headers={'Authorization': f'Bearer {token}'})
        assert info['event_name'] == name and info['round'] == 1
        assert [[person['code'] for person in table['players']] for table in info['tables']] == [list(codes) for codes in seating]
        link = services.local_url + '/submit/#' + token
        qr_file = folder / f'R1-{number}.png'
        write_qr(link, qr_file)
        access['events'].append({'name': name, 'qr': str(qr_file)})
    (folder / 'ready.json').write_text(json.dumps(access, indent=2, ensure_ascii=False), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description='用当前现场安装包开启隔离的真机演练。')
    parser.add_argument('--setup', type=Path, default=BASE / 'release' / 'MJJF-Site-Setup.exe')
    parser.add_argument('--lan-ip', required=True)
    parser.add_argument('--port', type=launch_local.entrance_port, default=8444)
    parser.add_argument('--admin-port', type=launch_local.entrance_port, default=18010)
    parser.add_argument('--ocr-port', type=launch_local.entrance_port, default=18011)
    args = parser.parse_args()
    args.lan_ip = args.lan_ip.strip()
    if not args.lan_ip:
        parser.error('需要填写现场 Wi-Fi 的 IPv4 地址。')
    if len({args.port, args.admin_port, args.ocr_port}) != 3:
        parser.error('扫码、后台和识别端口必须不同。')
    workspace = Path(mkdtemp(prefix='mjjf-venue-rehearsal-'))
    install_root = workspace / 'programs'
    print(workspace, flush=True)
    subprocess.run([str(args.setup.resolve(strict=True)), '--install-only', '--install-root', str(install_root)],
                   creationflags=launch_local.STARTUP_FLAGS, check=True, timeout=90)
    install, = install_root.glob('version-*')
    services = launch_local.LocalServices(install, workspace / 'data', args.admin_port, args.ocr_port, args.port)
    password = secrets.token_hex(6)
    try:
        services.provision('rehearsal', password)
        services.start(args.lan_ip)
        seed(services, password, workspace)
        (workspace / 'test-password.txt').write_text(password + '\n', encoding='ascii')
        launch_local.window(services, running_title='三少麻将计分系统 · 真机演练（不影响正式成绩）')
    finally:
        services.stop()


if __name__ == '__main__':
    main()
