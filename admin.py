"""启动本机赛事后台，或转交原有的账号、导入与服务命令。"""

import os
import secrets
import sys
from contextlib import ExitStack
from pathlib import Path

from mjjf import PLAYER_WEB, local_ocr


ADMIN = Path(__file__).resolve().parent / 'mjjf-admin'


def local_secret():
    # 同一台电脑重启后仍可验证原有二维码，签名密钥只存放在用户目录。
    folder = Path(os.environ.get('LOCALAPPDATA') or Path.home() / '.config') / 'mj-sichuan'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / 'admin.secret'
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return path.read_text(encoding='ascii').strip()
    value = secrets.token_urlsafe(36)
    with os.fdopen(fd, 'w', encoding='ascii') as output:
        output.write(value)
    return value


def setup_dev(args, services):
    if not (args.admin_web / 'index.html').is_file():
        raise ValueError('请先在 mjjf-admin/web 目录执行 npm ci 和 npm run build。')
    if 'MJJF_OCR_ORIGIN' not in os.environ and 'MJJF_OCR_TOKEN' not in os.environ:
        try:
            origin, token = services.enter_context(local_ocr())
        except (OSError, RuntimeError) as error:
            print(f'{error} 仍可手工录分。', file=sys.stderr)
        else:
            os.environ.update(MJJF_OCR_ORIGIN=origin, MJJF_OCR_TOKEN=token)
    if 'MJJF_ADMIN_SECRET' not in os.environ:
        os.environ['MJJF_ADMIN_SECRET'] = local_secret()


def main():
    sys.path.insert(0, str(ADMIN))
    from admin_app import main as run_admin

    os.environ.setdefault('MJJF_PLAYER_WEB_ROOT', str(PLAYER_WEB))
    with ExitStack() as services:
        run_admin(sys.argv[1:] or ['serve', '--dev-http'], setup_dev=lambda args: setup_dev(args, services))


if __name__ == '__main__':
    main()
