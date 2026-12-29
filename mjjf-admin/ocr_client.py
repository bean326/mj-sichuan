import json
import re
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


SCAN_PATH = '/internal/v1/scan/sichuan-singles'
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class OcrFailure(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file, status, message, headers, url):
        return None


class OcrClient:
    def __init__(self, origin, token, timeout=20):
        try:
            address = urlsplit(origin)
            port = address.port
        except ValueError as error:
            raise ValueError('MJJF_OCR_ORIGIN must be an HTTP(S) origin.') from error
        loopback = address.hostname in {'127.0.0.1', '::1', 'localhost'}
        if (not address.hostname or address.username is not None or address.password is not None
                or address.path not in {'', '/'} or address.query or address.fragment or port == 0
                or (address.scheme != 'https' and not (address.scheme == 'http' and loopback))):
            raise ValueError('MJJF_OCR_ORIGIN requires HTTPS except on loopback, with no path or credentials.')
        if not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', token or ''):
            raise ValueError('MJJF_OCR_TOKEN must be 32–128 URL-safe characters.')
        self.url = origin.rstrip('/') + SCAN_PATH
        self.token = token
        self.timeout = timeout
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def scan(self, contents, mimetype):
        request = Request(self.url, data=contents, headers={
            'Authorization': f'Bearer {self.token}', 'Content-Type': mimetype, 'Accept': 'application/json',
        }, method='POST')
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                if response.status != 200 or response.headers.get_content_type() != 'application/json':
                    raise ValueError('Unexpected OCR response.')
                payload = response.read(MAX_RESPONSE_BYTES + 1)
                if len(payload) > MAX_RESPONSE_BYTES:
                    raise ValueError('OCR response too large.')
                result = json.loads(payload)
                if not isinstance(result, dict):
                    raise ValueError('Unexpected OCR result.')
                return result
        except HTTPError as error:
            status = error.code
            error.close()
            if status in {413, 415, 422, 429}:
                messages = {
                    413: '图片不能超过 5 MiB。', 415: '请使用 JPG、PNG 或 WebP 图片。',
                    422: '未能识别该图片，请重新拍照或手工录入。', 429: '识别繁忙，请稍后重试或手工录入。',
                }
                raise OcrFailure(messages[status], status) from None
            raise OcrFailure('识别暂时不可用，可先手工录入。', 503) from None
        except (URLError, OSError, ValueError, HTTPException):
            raise OcrFailure('识别暂时不可用，可先手工录入。', 503) from None
