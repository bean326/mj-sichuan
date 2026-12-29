import argparse
import os
import re
import secrets
from getpass import getpass
from pathlib import Path
from urllib.parse import urlsplit


ENV_FILE = Path(__file__).resolve().with_name('.env')
DOMAIN = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?')


def validate_mysql_url(value):
    try:
        address = urlsplit(value)
        if (value.startswith('mysql://') and address.hostname and address.username
                and address.password and address.port != 0 and not address.query and not address.fragment
                and re.fullmatch(r'/[a-zA-Z0-9_]{1,64}', address.path)
                and re.fullmatch(r"[a-zA-Z0-9_:/@%.\[\]~-]+", value)
                and not re.search(r'%(?![0-9a-fA-F]{2})', value)
                and value.count('@') == 1):
            return value
    except ValueError:
        pass
    raise ValueError('请输入 mysql://用户:密码@主机:端口/数据库，账号和密码中的特殊字符请使用 URL 编码。')


def create_environment(domain, destination=ENV_FILE, *, database='mysql', mysql_url=None, proxy_port=None):
    domain = domain.lower()
    if len(domain) > 253 or not DOMAIN.fullmatch(domain):
        raise ValueError('请输入完整域名，不要包含 https://、端口、路径或 IP。')
    generated = {'MJJF_DOMAIN': domain, 'MJJF_ADMIN_SECRET': secrets.token_hex(32), 'MJJF_OCR_TOKEN': secrets.token_hex(32)}
    if database == 'mysql':
        generated.update(MJJF_MYSQL_PASSWORD=secrets.token_hex(32), MJJF_MYSQL_ROOT_PASSWORD=secrets.token_hex(32))
    elif database == 'external':
        generated['MJJF_ADMIN_DATABASE_URL'] = validate_mysql_url(mysql_url or '')
    elif database != 'sqlite':
        raise ValueError('数据库选项无效。')
    if proxy_port is not None:
        if not 1 <= proxy_port <= 65535:
            raise ValueError('本机反向代理端口应在 1–65535 之间。')
        generated['MJJF_PROXY_PORT'] = proxy_port
    handle = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(handle, 'w', encoding='ascii', newline='\n') as config:
        config.writelines(f'{name}={value}\n' for name, value in generated.items())


def main():
    parser = argparse.ArgumentParser(description='生成云端比赛实例的首次配置。')
    parser.add_argument('domain', help='解析到服务器的公网域名')
    parser.add_argument('--database', choices=('mysql', 'external', 'sqlite'),
                        default='external' if os.environ.get('MJJF_ADMIN_DATABASE_URL') else 'mysql',
                        help='默认内置 MySQL；external 接入现有 MySQL；sqlite 使用本地持久卷。')
    parser.add_argument('--proxy-port', type=int, help='已有 HTTPS 反向代理时指定本机转发端口，跳过内置 Caddy。')
    args = parser.parse_args()
    try:
        if args.database != 'external' and os.environ.get('MJJF_ADMIN_DATABASE_URL'):
            parser.error('环境变量 MJJF_ADMIN_DATABASE_URL 仍有值，请清除后再选择其他数据库。')
        mysql_url = None
        if args.database == 'external':
            mysql_url = os.environ.get('MJJF_ADMIN_DATABASE_URL') or getpass('请输入 MySQL 连接地址（输入不显示）：')
        create_environment(args.domain, database=args.database, mysql_url=mysql_url, proxy_port=args.proxy_port)
    except FileExistsError:
        parser.exit(1, '已有 .env，已保留原配置，没有更换任何密钥。\n')
    except EOFError:
        parser.exit(1, '未收到外部 MySQL 地址，未生成配置。\n')
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')
    print(f'已生成 {ENV_FILE}；密钥没有输出到终端。')


if __name__ == '__main__':
    main()
