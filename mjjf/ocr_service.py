import argparse
import hmac
import os
import re
import threading

import numpy as np
from flask import Flask, jsonify, request
from waitress import serve

from digit_scan import PROVIDER, predict, scan_digits
from scanner import ModelUnavailable, ScanError


IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/webp'}
MAX_IMAGE_BYTES = 5 * 1024 * 1024
SCAN_ROUTE = '/internal/v1/scan/sichuan-singles'


def create_ocr_app(token, *, preflight=False):
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', token or ''):
        raise ValueError('MJJF_OCR_TOKEN must be 32–128 URL-safe characters.')
    app = Flask(__name__, static_folder=None)
    app.config['MAX_CONTENT_LENGTH'] = MAX_IMAGE_BYTES
    expected_authorization = f'Bearer {token}'.encode()
    scan_slot = threading.BoundedSemaphore(1)
    if preflight:
        # 跑一次完整的 FY3 单格推理，模型不兼容时在监听端口前报错。
        next(predict([np.zeros((24, 64), dtype=np.uint8)]))

    @app.after_request
    def disable_cache(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @app.errorhandler(413)
    def image_too_large(_error):
        return jsonify(error='图片不能超过 5 MiB。'), 413

    @app.get('/health/ready')
    def ready():
        return '', 204

    @app.post(SCAN_ROUTE)
    def scan():
        if not hmac.compare_digest(request.headers.get('Authorization', '').encode(), expected_authorization):
            return jsonify(error='未获得识别服务授权。'), 401
        if request.mimetype not in IMAGE_TYPES:
            return jsonify(error='请使用 JPG、PNG 或 WebP 图片。'), 415
        contents = request.get_data()
        if not contents:
            return jsonify(error='请上传非空图片。'), 422
        if not scan_slot.acquire(blocking=False):
            return jsonify(error='识别繁忙，请稍后重试或手工录入。'), 429, {'Retry-After': '2'}
        try:
            return jsonify(**scan_digits(contents), provider=PROVIDER)
        except ModelUnavailable:
            return jsonify(error='识别模型不可用，可先手工录入。'), 503
        except ScanError as error:
            return jsonify(error=str(error)), 422
        except Exception:
            app.logger.exception('FY3 计分表识别失败')
            return jsonify(error='识别暂时不可用，可先手工录入。'), 503
        finally:
            scan_slot.release()

    return app


def main():
    parser = argparse.ArgumentParser(description='Internal mahjong paper sheet OCR')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8011)
    parser.add_argument('--warmup', action='store_true')
    args = parser.parse_args()
    try:
        app = create_ocr_app(os.environ.get('MJJF_OCR_TOKEN'), preflight=args.warmup)
    except ValueError as error:
        parser.error(str(error))
    serve(app, host=args.host, port=args.port, threads=4, max_request_body_size=MAX_IMAGE_BYTES)


if __name__ == '__main__':
    main()
