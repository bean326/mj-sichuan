import argparse
import hmac
import os
import secrets
import sys
from datetime import timedelta
from getpass import getpass
from pathlib import Path
from uuid import uuid4

from flask import Flask, jsonify, request, send_from_directory, session
from waitress import serve
from werkzeug.security import check_password_hash, generate_password_hash

from competition import CompetitionError, event_schedule, event_summaries, initialize as initialize_competition
from competition_api import create_blueprint, project_rulesets
from database import (
    ACCOUNT_PASSWORD_MIN, LEGACY_ACCOUNT_PASSWORD_MAX, NEW_ACCOUNT_PASSWORD_MAX, USERNAME,
    account_is_admin, connect, create_account, initialize, is_mysql, reset_account_password,
)
from legacy_archive import archive, inspect_source
from ocr_client import OcrClient, OcrFailure
from rulesets import MAX_HANDS, RULESETS, description
from throttle import RateLimit


MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_JSON_BYTES = 16 * 1024
IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/webp'}
DEFAULT_DATABASE = Path(__file__).resolve().parent / 'data' / 'events.sqlite3'


def create_app(db_path, secret_key, *, secure_cookies=True, ocr_client=None, player_web_root=None, admin_web_root=None,
               public_origin=None):
    if not secret_key or len(secret_key.encode()) < 32:
        raise ValueError('Set MJJF_ADMIN_SECRET to a random secret of at least 32 bytes.')
    initialize(db_path)
    initialize_competition(db_path)
    app = Flask(__name__, static_folder=None)
    app.config.update(
        SECRET_KEY=secret_key, MAX_CONTENT_LENGTH=MAX_IMAGE_BYTES,
        SESSION_COOKIE_NAME='mjjf_admin', SESSION_COOKIE_SECURE=secure_cookies,
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax', SESSION_REFRESH_EACH_REQUEST=False,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    )
    fallback_hash = generate_password_hash(secrets.token_urlsafe(32))
    login_by_address = RateLimit(16, 60)
    login_total = RateLimit(96, 60)
    link_secret = hmac.digest(secret_key.encode(), b'mjjf-round-link-secret-v1', 'sha256')
    app.register_blueprint(create_blueprint(db_path, ocr_client, link_secret, public_origin))

    def login_proof(password_hash):
        return hmac.new(secret_key.encode(), password_hash.encode(), 'sha256').hexdigest()

    def verified_account():
        if 'account_id' not in session or 'login_proof' not in session:
            return None
        with connect(db_path) as database:
            account = database.execute('SELECT id, username, password_hash FROM accounts WHERE id = ?',
                                       (session['account_id'],)).fetchone()
        if account is None or not hmac.compare_digest(session['login_proof'], login_proof(account['password_hash'])):
            return None
        return account

    def reset_session(account=None):
        session.clear()
        session.permanent = True
        session['csrf'] = secrets.token_urlsafe(32)
        if account is not None:
            session['account_id'] = account['id']
            session['login_proof'] = login_proof(account['password_hash'])

    def json_input():
        request.max_content_length = MAX_JSON_BYTES
        payload = request.get_json(silent=True)
        return payload if isinstance(payload, dict) else {}

    @app.before_request
    def require_session_and_csrf():
        if request.blueprint == 'competition' and request.path.startswith('/api/submit/'):
            return None
        if request.path.startswith('/api/admin/'):
            if verified_account() is None:
                return jsonify(error='请先登录。'), 401
        if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
            token = session.get('csrf')
            supplied = request.headers.get('X-CSRF-Token', '')
            if not token or not hmac.compare_digest(token.encode(), supplied.encode()):
                return jsonify(error='会话验证失败，请刷新后重试。'), 403

    @app.after_request
    def headers(response):
        if not request.path.startswith(('/manage/assets/', '/submit/assets/')):
            response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Permissions-Policy'] = 'camera=(self), microphone=()'
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; img-src 'self' data: blob:; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'self'"
        )
        return response

    @app.get('/')
    @app.get('/manage/')
    def management_page():
        if not admin_web_root:
            return jsonify(error='未配置管理网页构建产物。'), 503
        return send_from_directory(admin_web_root, 'index.html')

    @app.get('/manage/assets/<path:name>')
    def management_assets(name):
        if not admin_web_root:
            return '', 404
        return send_from_directory(Path(admin_web_root) / 'assets', name, max_age=31536000)

    @app.get('/submit/')
    def player_page():
        if not player_web_root:
            return jsonify(error='未配置选手识别网页。'), 503
        return send_from_directory(player_web_root, 'index.html')

    @app.get('/submit/assets/<any(app.js,style.css):name>')
    def player_assets(name):
        if not player_web_root:
            return '', 404
        return send_from_directory(player_web_root, name)

    @app.get('/guobiao/', defaults={'name': 'index.html'})
    @app.get('/guobiao/<any(app.js,style.css,score.js,icons.js,fans.js,"fan-picker.js",tiles.svg,logo.svg):name>')
    def guobiao_assets(name):
        root = Path(player_web_root) / 'guobiao' if player_web_root else None
        if not root or not root.is_dir():
            root = Path(__file__).resolve().parent.parent.parent / 'mj-guobiao' / 'public'
        return send_from_directory(root, name)

    @app.get('/health/ready')
    def ready():
        documents = ((admin_web_root, 'index.html'), (player_web_root, 'index.html'), (player_web_root, 'app.js'),
                     (player_web_root, 'style.css'))
        if not all(root and (Path(root) / name).is_file() for root, name in documents):
            return jsonify(ready=False, check='web_assets'), 503
        try:
            with connect(db_path) as database:
                database.execute('SELECT 1 FROM event_rounds LIMIT 1').fetchone()
        except Exception:
            app.logger.exception('Database readiness check failed')
            return jsonify(ready=False, check='database'), 503
        return '', 204

    @app.errorhandler(413)
    def request_too_large(_error):
        return jsonify(error='请求超过大小限制。'), 413

    @app.errorhandler(CompetitionError)
    def competition_error(error):
        return jsonify(error=str(error)), error.status

    @app.get('/api/session')
    def session_info():
        if 'csrf' not in session:
            reset_session()
        account = verified_account()
        admin = False
        if account is not None:
            with connect(db_path) as database:
                admin = account_is_admin(database, account['id'])
        elif 'account_id' in session:
            reset_session()
        return jsonify(authenticated=account is not None, username=account['username'] if account else None,
                       is_admin=admin, csrf_token=session['csrf'], public_origin=public_origin)

    @app.post('/api/session/login')
    def login():
        if not login_by_address.allow(request.remote_addr) or not login_total.allow('login'):
            return jsonify(error='登录尝试过多，请稍后再试。'), 429, {'Retry-After': '60'}
        payload = json_input()
        username, password = payload.get('username'), payload.get('password')
        if not isinstance(username, str) or not USERNAME.fullmatch(username):
            return jsonify(error='账号或密码不正确。'), 401
        if not isinstance(password, str) or not ACCOUNT_PASSWORD_MIN <= len(password) <= LEGACY_ACCOUNT_PASSWORD_MAX:
            return jsonify(error='账号或密码不正确。'), 401
        with connect(db_path) as database:
            account = database.execute('SELECT * FROM accounts WHERE username = ?', (username,)).fetchone()
            admin = account is not None and account_is_admin(database, account['id'])
        if not check_password_hash(account['password_hash'] if account else fallback_hash, password) or account is None:
            return jsonify(error='账号或密码不正确。'), 401
        reset_session(account)
        return jsonify(authenticated=True, username=account['username'], is_admin=admin, csrf_token=session['csrf'])

    @app.post('/api/session/logout')
    def logout():
        reset_session()
        return jsonify(authenticated=False, csrf_token=session['csrf'])

    @app.get('/api/admin/accounts')
    def list_accounts():
        with connect(db_path) as database:
            if not account_is_admin(database, session['account_id']):
                return jsonify(error='只有系统管理员可以管理账号。'), 403
            rows = database.execute('''SELECT accounts.username, instance_admin.account_id IS NOT NULL AS is_admin
                FROM accounts LEFT JOIN instance_admin ON instance_admin.account_id = accounts.id ORDER BY accounts.username''')
            return jsonify(accounts=[{'username': row['username'], 'is_admin': bool(row['is_admin'])} for row in rows])

    @app.post('/api/admin/accounts')
    def new_account():
        payload = json_input()
        try:
            create_account(db_path, payload.get('username'), payload.get('password'), administrator_id=session['account_id'])
        except PermissionError as error:
            return jsonify(error=str(error)), 403
        except ValueError as error:
            return jsonify(error=str(error)), 422
        return jsonify(username=payload['username']), 201

    @app.post('/api/admin/accounts/<username>/reset-password')
    def reset_password(username):
        try:
            reset_account_password(db_path, json_input().get('password'), username=username, administrator_id=session['account_id'])
        except PermissionError as error:
            return jsonify(error=str(error)), 403
        except LookupError as error:
            return jsonify(error=str(error)), 404
        except ValueError as error:
            return jsonify(error=str(error)), 422
        return '', 204

    @app.get('/api/admin/events')
    def events():
        return jsonify(events=event_summaries(db_path, session['account_id'], rulesets=project_rulesets()))

    @app.get('/api/admin/events/<uuid:event_id>')
    def event_by_id(event_id):
        try:
            return jsonify(event_summaries(db_path, session['account_id'], str(event_id)))
        except CompetitionError as error:
            return jsonify(error=str(error)), error.status

    @app.post('/api/admin/events')
    def new_event():
        payload = json_input()
        raw_name = payload.get('name')
        name = raw_name.strip() if isinstance(raw_name, str) else ''
        round_count, ruleset = payload.get('round_count'), payload.get('ruleset')
        if not 1 <= len(name) <= 80 or type(round_count) is not int or not 1 <= round_count <= 100:
            return jsonify(error='请输入 1–80 个字符的赛事名及 1–100 的计划轮数。'), 422
        if not isinstance(ruleset, str) or ruleset not in (project_rulesets() or RULESETS):
            return jsonify(error='赛制版本不受支持。'), 422
        hands = payload.get('hands_per_round')
        if type(hands) is not int or not 1 <= hands <= MAX_HANDS[ruleset]:
            return jsonify(error=f'请填写每局计划副数（1–{MAX_HANDS[ruleset]}）。'), 422
        try:
            start, end = event_schedule(payload)
        except CompetitionError as error:
            return jsonify(error=str(error)), error.status
        event_id = str(uuid4())
        with connect(db_path) as database, database:
            database.execute('''INSERT INTO events(id, owner_id, name, ruleset, round_count, hands_per_round,
                             planned_start_at, planned_end_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                             (event_id, session['account_id'], name, ruleset, round_count, hands, start, end))
        return jsonify(event_summaries(db_path, session['account_id'], event_id)), 201

    @app.get('/api/admin/rulesets')
    def available_rulesets():
        return jsonify(rulesets=[description(key) for key in (project_rulesets() or RULESETS)])

    @app.post('/api/admin/ocr/preview')
    def ocr_preview():
        if ocr_client is None:
            return jsonify(error='未配置识别服务。'), 503
        if request.mimetype not in IMAGE_TYPES:
            return jsonify(error='请使用 JPG、PNG 或 WebP 图片。'), 415
        contents = request.get_data()
        if not contents:
            return jsonify(error='请上传非空图片。'), 422
        try:
            return jsonify(ocr_client.scan(contents, request.mimetype))
        except OcrFailure as error:
            return jsonify(error=str(error)), error.status

    return app


def main(argv=None, *, setup_dev=None):
    parser = argparse.ArgumentParser(description='Mahjong event administration')
    parser.add_argument('--db', default=os.environ.get('MJJF_ADMIN_DB') or DEFAULT_DATABASE)
    commands = parser.add_subparsers(dest='command', required=True)
    provision = commands.add_parser('create-account', help='Set up the first system administrator only')
    provision.add_argument('username')
    provision.add_argument('--password-stdin', action='store_true')
    reset = commands.add_parser('reset-admin-password', help='Reset the existing system administrator password from this computer')
    reset.add_argument('--password-stdin', action='store_true')
    legacy = commands.add_parser('import-legacy')
    legacy.add_argument('--source', required=True, type=Path)
    legacy.add_argument('--owner', required=True)
    legacy.add_argument('--name', default='历史赛事')
    legacy.add_argument('--apply', action='store_true')
    run = commands.add_parser('serve')
    run.add_argument('--host', default='127.0.0.1')
    run.add_argument('--port', default=8010, type=int)
    run.add_argument('--dev-http', action='store_true')
    run.add_argument('--behind-proxy', action='store_true')
    run.add_argument('--player-web', default=os.environ.get('MJJF_PLAYER_WEB_ROOT'), type=Path)
    run.add_argument('--admin-web', default=os.environ.get('MJJF_ADMIN_WEB_ROOT', Path(__file__).resolve().parent / 'web' / 'dist'),
                     type=Path)
    args = parser.parse_args(argv)
    mysql_url = os.environ.get('MJJF_ADMIN_DATABASE_URL', '')
    if mysql_url:
        if not is_mysql(mysql_url):
            parser.error('MJJF_ADMIN_DATABASE_URL 必须是 mysql:// 开头的连接地址。')
        args.db = mysql_url

    try:
        if args.command == 'import-legacy':
            if not USERNAME.fullmatch(args.owner):
                parser.error('目标管理员账号无效。')
            if args.apply and not is_mysql(args.db) and Path(args.db).resolve() == args.source.resolve():
                parser.error('源数据库与后台目标数据库不能是同一个文件。')
            contents = inspect_source(args.source)
            print(f"桌数：{len(contents['tables'])}；版本数：{sum(len(table['revisions']) for table in contents['tables'])}；选手数：{len(contents['ranking'])}")
            if args.apply:
                initialize(args.db)
                initialize_competition(args.db)
                archive_id, imported = archive(args.db, args.owner, args.name, contents)
                print(f'{"导入完成" if imported else "已存在同一档案"}：{archive_id}')
            else:
                print('仅检查，未写入。核对后可用 --apply 导入。')
            return
        if args.command == 'create-account':
            if not USERNAME.fullmatch(args.username):
                parser.error('账号须为 3–40 位小写字母、数字、点、下划线或连字符。')
            password = (sys.stdin.buffer.readline(512).decode('utf-8').rstrip('\r\n') if args.password_stdin
                        else getpass(f'密码（{ACCOUNT_PASSWORD_MIN}–{NEW_ACCOUNT_PASSWORD_MAX} 个字符）：'))
            if not args.password_stdin and password != getpass('再次输入密码：'):
                parser.error('两次密码不一致。')
            initialize(args.db)
            create_account(args.db, args.username, password, first_only=True)
            print(f'已设置系统管理员账号：{args.username}')
            return
        if args.command == 'reset-admin-password':
            password = (sys.stdin.buffer.readline(512).decode('utf-8').rstrip('\r\n') if args.password_stdin
                        else getpass(f'新管理员密码（{ACCOUNT_PASSWORD_MIN}–{NEW_ACCOUNT_PASSWORD_MAX} 个字符）：'))
            if not args.password_stdin and password != getpass('再次输入新密码：'):
                parser.error('两次密码不一致。')
            initialize(args.db)
            account = reset_account_password(args.db, password)
            print(account if args.password_stdin else f'系统管理员账号 {account} 的密码已重置。请重新登录。')
            return
        if args.dev_http and args.host not in {'127.0.0.1', '::1', 'localhost'}:
            parser.error('--dev-http may only bind to loopback.')
        if args.dev_http and setup_dev is not None:
            setup_dev(args)
        origin = os.environ.get('MJJF_OCR_ORIGIN', 'http://127.0.0.1:8011')
        token = os.environ.get('MJJF_OCR_TOKEN')
        ocr = OcrClient(origin, token) if token else None
        app = create_app(args.db, os.environ.get('MJJF_ADMIN_SECRET'), secure_cookies=not args.dev_http, ocr_client=ocr,
                         player_web_root=args.player_web, admin_web_root=args.admin_web,
                         public_origin=os.environ.get('MJJF_PUBLIC_ORIGIN'))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    proxy_settings = {'trusted_proxy': '*', 'trusted_proxy_count': 1,
                      'trusted_proxy_headers': {'x-forwarded-for', 'x-forwarded-proto'}} if args.behind_proxy else {}
    serve(app, host=args.host, port=args.port, threads=8, max_request_body_size=MAX_IMAGE_BYTES, **proxy_settings)


if __name__ == '__main__':
    main()
