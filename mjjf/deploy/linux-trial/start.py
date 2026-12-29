import argparse
import os
import re
import secrets
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description='启动独立计分工具的 HTTPS 试用站')
    parser.add_argument('domain', help='已指向此服务器的公网子域名，不含 https://')
    parser.add_argument('--invite-only', action='store_true', help='仅准备邀请配置，不启动 Docker；用于原生部署')
    args = parser.parse_args()
    domain = args.domain.lower()
    label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    if len(domain) > 253 or not re.fullmatch(rf'(?:{label}\.)+[a-z]{{2,63}}', domain):
        parser.error('请输入公网域名，例如 score.example.com，不是 IP 或网址。')
    folder = Path(__file__).resolve().parent
    settings = folder / '.env'
    os.umask(0o077)
    try:
        with settings.open('x', encoding='ascii') as stream:
            stream.write(f'TRIAL_DOMAIN={domain}\nTRIAL_INVITE={secrets.token_hex(32)}\n')
    except FileExistsError:
        pass
    values = dict(line.split('=', 1) for line in settings.read_text(encoding='ascii').splitlines())
    if values.get('TRIAL_DOMAIN') != domain or not re.fullmatch('[0-9a-f]{64}', values.get('TRIAL_INVITE', '')):
        parser.exit(1, '现有 .env 的域名或邀请密钥不匹配，未修改配置。\n')
    if args.invite_only:
        print(f"配置已准备；HTTPS 服务启动后使用：https://{domain}/invite/{values['TRIAL_INVITE']}")
        return
    try:
        subprocess.run(['docker', 'compose', 'up', '-d', '--build', '--wait'], cwd=folder,
                       env={**os.environ, **values}, check=True)
    except FileNotFoundError:
        parser.exit(1, '未找到 Docker。请先安装 Docker Engine 和 Compose 插件。\n')
    except subprocess.CalledProcessError:
        parser.exit(1, '启动失败。请检查 Docker 权限、端口、镜像下载和容器日志。\n')
    print(f"仅发给测试者：https://{domain}/invite/{values['TRIAL_INVITE']}")


if __name__ == '__main__':
    main()
