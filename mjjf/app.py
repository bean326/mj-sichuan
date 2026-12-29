import argparse
import hmac
import json
import os
import threading
from pathlib import Path

from flask import Flask, Response, jsonify, request
from waitress import serve

from scores import Conflict, ExistingScore, InvalidScore, initialize, save, standings


ROOT = Path(__file__).resolve().parent


def create_app(db_path=None, *, fy3_only=False, mysql=None):
    app = Flask(__name__, static_folder='static', static_url_path='/assets')
    app.config['MAX_CONTENT_LENGTH'] = 5 * 1024 * 1024
    path = mysql if mysql is not None else Path(db_path or os.environ.get('MJJF_DB', ROOT / 'data' / 'scores.sqlite3'))
    initialize(path)
    access_token = os.environ.get('MJJF_ACCESS_TOKEN', '')
    scan_slot = threading.BoundedSemaphore(1)
    digit_slot = threading.BoundedSemaphore(1)

    @app.before_request
    def authorize():
        if access_token:
            auth = request.authorization
            password = (auth.password or '') if auth and auth.type == 'basic' else ''
            if not hmac.compare_digest(password.encode('utf-8'), access_token.encode('utf-8')):
                return Response('请输入比赛现场的访问密码。', 401, {
                    'WWW-Authenticate': 'Basic realm="Mahjong desk", charset="UTF-8"'
                }, mimetype='text/plain')

    @app.after_request
    def headers(response):
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Permissions-Policy'] = 'camera=(self), microphone=()'
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; img-src 'self' data: blob:; object-src 'none'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        if request.path.startswith('/api/'):
            response.headers['Cache-Control'] = 'no-store'
        return response

    @app.get('/')
    def home():
        return app.send_static_file('index.html')

    @app.get('/api/standings')
    def get_standings():
        return jsonify(standings(path, since=request.args.get('since')))

    @app.get('/api/scan/providers')
    def scan_providers():
        from digit_scan import MODEL, PROVIDER
        if fy3_only:
            return jsonify({PROVIDER: MODEL.is_file()})
        from gpt_scan import MODELS, codex_path
        return jsonify({PROVIDER: MODEL.is_file(), **dict.fromkeys(MODELS, bool(codex_path()))})

    @app.post('/api/results')
    def post_results():
        try:
            return jsonify(save(path, request.get_json(silent=True))), 201
        except InvalidScore as error:
            return jsonify(error=str(error)), 422
        except ExistingScore as error:
            return jsonify(error=str(error), code='existing_score', current=error.current), 409
        except Conflict as error:
            return jsonify(error=str(error)), 409

    @app.post('/api/scan')
    def scan():
        from digit_scan import PROVIDER, scan_digits
        from gpt_scan import MODELS, ModelError, scan_gpt
        from scanner import GridNotFound, ScanError

        if request.mimetype not in {'image/jpeg', 'image/png', 'image/webp'}:
            return jsonify(error='请使用 JPG、PNG 或 WebP 图片。'), 415
        provider = request.args.get('provider', PROVIDER if fy3_only else MODELS[0])
        if provider != PROVIDER and (fy3_only or provider not in MODELS):
            return jsonify(error='请选择页面列出的识别方式。'), 400
        contents = request.get_data()
        slot = digit_slot if provider == PROVIDER else scan_slot
        if not slot.acquire(blocking=False):
            return jsonify(error='识别繁忙，请稍后重试或手动录分。'), 429, {'Retry-After': '2'}
        try:
            raw_corners = request.args.get('corners')
            options = {}
            if raw_corners is not None:
                try:
                    corners = json.loads(raw_corners) if len(raw_corners) <= 512 else None
                except (ValueError, RecursionError):
                    corners = None
                if not isinstance(corners, list):
                    raise GridNotFound('四角标记无效，请重新选择。')
                options['corners'] = corners
            if provider == PROVIDER:
                result = scan_digits(contents, **options)
            else:
                result = scan_gpt(contents, provider, **options)
            return jsonify(**result, provider=provider)
        except ModelError as error:
            return jsonify(error=str(error), code='gpt_failed'), 503
        except GridNotFound as error:
            return jsonify(error=str(error), code='grid_not_found'), 422
        except ScanError as error:
            return jsonify(error=str(error)), 422
        except Exception:
            app.logger.exception('计分表识别失败')
            return jsonify(error='识别服务异常，请重试，或手动录入成绩。'), 503
        finally:
            slot.release()

    @app.errorhandler(413)
    def too_large(_error):
        return jsonify(error='图片太大，请使用 5 MB 以内的图片。'), 413

    return app


def main(*, default_port=8000):
    parser = argparse.ArgumentParser(description='Local mahjong scoring desk')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=default_port)
    parser.add_argument('--prepare-ocr', action='store_true')
    args = parser.parse_args()
    if args.prepare_ocr:
        from scanner import prepare_model

        print(prepare_model())
        return
    if args.host not in {'127.0.0.1', '::1', 'localhost'} and not os.environ.get('MJJF_ACCESS_TOKEN'):
        parser.error('Set MJJF_ACCESS_TOKEN before binding outside loopback; use a trusted HTTPS proxy for phones.')
    from digit_scan import MODEL, session
    if MODEL.is_file():
        try:
            session()
        except Exception:
            parser.error('本机数字模型加载失败，请检查模型文件和运行依赖。')
    serve(create_app(), host=args.host, port=args.port, threads=6)


if __name__ == '__main__':
    main()
