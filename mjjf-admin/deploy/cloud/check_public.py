import argparse
import json
import ssl
from dataclasses import dataclass
from http.client import HTTPMessage
from http.cookies import SimpleCookie
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener


@dataclass(frozen=True)
class Reply:
    status: int
    headers: HTTPMessage
    body: bytes


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def fetch(opener, url):
    request = Request(url, headers={'User-Agent': 'MJJF-deployment-check/1'})
    try:
        response = opener.open(request, timeout=8)
    except HTTPError as error:
        response = error
    with response:
        return Reply(response.status, response.headers, response.read(65536))


def checks(origin, fetch_reply):
    def status(path, expected):
        reply = fetch_reply(origin + path)
        if reply.status != expected:
            raise ValueError(f'{path} 应返回 {expected}，实得 {reply.status}。')
        return reply

    def page(path, media_type, marker):
        reply = status(path, 200)
        actual = reply.headers.get('Content-Type', '').partition(';')[0].strip().lower()
        if actual not in media_type or marker not in reply.body:
            raise ValueError(f'{path} 未返回预期的三少麻将计分系统页面或静态资源。')
        return reply

    manager = page('/manage/', {'text/html'}, '三少麻将计分系统'.encode())
    hsts = manager.headers.get('Strict-Transport-Security', '').split(';', 1)[0].strip().lower()
    if hsts != 'max-age=31536000':
        raise ValueError('管理入口缺少预期的 HSTS 响应头。')
    page('/submit/', {'text/html'}, b'competition-context')
    page('/submit/assets/app.js', {'text/javascript', 'application/javascript'}, b'/api/submit/session')
    page('/submit/assets/style.css', {'text/css'}, b'competition-context')
    page('/guobiao/', {'text/html'}, b'id="mobile-table"')
    page('/guobiao/app.js', {'text/javascript', 'application/javascript'}, b'/api/submit/guobiao')
    session = status('/api/session', 200)
    info = json.loads(session.body)
    if not isinstance(info, dict) or info.get('authenticated') is not False or info.get('public_origin') != origin:
        raise ValueError('未登入会话或配置给二维码的默认公网地址不正确。')
    cookies = SimpleCookie()
    cookies.load(session.headers.get('Set-Cookie', ''))
    cookie = cookies.get('mjjf_admin')
    if not cookie or not cookie['secure'] or not cookie['httponly'] or cookie['samesite'].lower() != 'lax':
        raise ValueError('会话 Cookie 缺少 Secure、HttpOnly 或 SameSite=Lax。')
    if 'no-store' not in {value.strip().lower() for value in session.headers.get('Cache-Control', '').split(',')}:
        raise ValueError('会话响应缺少 no-store。')
    status('/api/admin/events', 401)
    status('/api/admin/notices', 401)
    status('/api/submit/session', 401)
    status('/api/submit/guobiao', 401)
    for path in ('/health', '/health/ready', '/internal', '/internal/v1/scan/sichuan-singles'):
        status(path, 404)


def main():
    try:
        from .init_env import DOMAIN
    except ImportError:
        from init_env import DOMAIN
    parser = argparse.ArgumentParser(description='从外部核对三少麻将计分系统的云端 HTTPS，不登录、不修改赛事。')
    parser.add_argument('domain', help='生产域名，不带协议、端口或路径')
    domain = parser.parse_args().domain.lower()
    if len(domain) > 253 or not DOMAIN.fullmatch(domain):
        parser.error('请只填写实际公网域名。')
    origin = f'https://{domain}'
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=ssl.create_default_context()), NoRedirect())
    try:
        checks(origin, lambda url: fetch(opener, url))
    except (OSError, URLError, ValueError) as error:
        parser.exit(1, f'公网检查未通过：{error}\n')
    print(f'公网 Web 检查通过：{origin} 的证书、页面、静态资源、二维码默认地址、会话保护和内部路径均正常。')
    print('仍需在服务器核对 MySQL/OCR 未发布端口，并用移动网络完成实际扫码交分和审核。')


if __name__ == '__main__':
    main()
