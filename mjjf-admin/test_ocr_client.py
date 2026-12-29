import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest import TestCase

from ocr_client import OcrClient, OcrFailure, SCAN_PATH


TOKEN = 'test_ocr_client_token_not_for_production'


class DummyOcrServer(BaseHTTPRequestHandler):
    def do_POST(self):
        payload = self.rfile.read(int(self.headers['Content-Length']))
        self.server.calls.append((self.path, self.headers['Authorization'], self.headers['Content-Type'], payload))
        if payload == b'redirect':
            self.send_response(307)
            self.send_header('Location', '/another-endpoint')
            self.end_headers()
        elif payload == b'busy':
            self.send_response(429)
            self.end_headers()
        else:
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'model': 'local-test'}).encode())

    def log_message(self, *_args):
        return


class OcrClientTests(TestCase):
    def setUp(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), DummyOcrServer)
        server.calls = []
        self.calls = server.calls
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.client = OcrClient(f'http://127.0.0.1:{server.server_port}', TOKEN)

    def test_raw_image_and_service_credentials(self):
        self.assertEqual(self.client.scan(b'photo', 'image/jpeg'), {'model': 'local-test'})
        self.assertEqual(self.calls, [(SCAN_PATH, f'Bearer {TOKEN}', 'image/jpeg', b'photo')])

    def test_no_redirect_and_busy_propagation(self):
        for body, status in ((b'redirect', 503), (b'busy', 429)):
            with self.assertRaises(OcrFailure) as failure:
                self.client.scan(body, 'image/jpeg')
            self.assertEqual(failure.exception.status, status)
        self.assertEqual([call[0] for call in self.calls], [SCAN_PATH, SCAN_PATH])

    def test_cleartext_allowed_only_locally(self):
        with self.assertRaises(ValueError):
            OcrClient('http://example.com', TOKEN)
