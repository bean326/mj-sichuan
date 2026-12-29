from unittest import TestCase
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from ocr_service import MAX_IMAGE_BYTES, SCAN_ROUTE, ModelUnavailable, create_ocr_app


TOKEN = 'test_ocr_service_token_only_not_for_production'


class OcrServiceTests(TestCase):
    def setUp(self):
        self.client = create_ocr_app(TOKEN).test_client()
        self.auth = {'Authorization': f'Bearer {TOKEN}'}

    def test_requires_service_auth_and_has_no_standings(self):
        self.assertEqual(self.client.post(SCAN_ROUTE).status_code, 401)
        self.assertEqual(self.client.get('/api/standings').status_code, 404)
        self.assertEqual(self.client.post('/api/results').status_code, 404)
        with self.assertRaises(ValueError):
            create_ocr_app('weak')

    def test_validates_input(self):
        def scan(data, mimetype):
            return self.client.post(SCAN_ROUTE, data=data, content_type=mimetype, headers=self.auth)

        self.assertEqual(scan(b'bad', 'text/plain').status_code, 415)
        self.assertEqual(scan(b'', 'image/jpeg').status_code, 422)
        self.assertEqual(scan(b'bad', 'image/jpeg').status_code, 422)
        self.assertEqual(scan(b'a' * (MAX_IMAGE_BYTES + 1), 'image/jpeg').status_code, 413)

    def test_returns_draft_and_does_not_cache(self):
        with patch('ocr_service.scan_digits', return_value={'hands': [], 'model': 'score-digits'}) as scan_digits:
            result = self.client.post(SCAN_ROUTE, data=b'photo', content_type='image/jpeg', headers=self.auth)
        scan_digits.assert_called_once_with(b'photo')
        self.assertEqual(result.json, {'hands': [], 'model': 'score-digits', 'provider': 'score-digits'})
        self.assertEqual(result.headers['Cache-Control'], 'no-store')

    def test_occupied_worker_can_return_retry_after_and_recovers(self):
        app = create_ocr_app(TOKEN)
        started, release = Event(), Event()

        def recognize(_photo):
            started.set()
            if not release.wait(5):
                raise TimeoutError('Test did not release the OCR worker.')
            return {'hands': []}

        def scan():
            return app.test_client().post(SCAN_ROUTE, data=b'photo', content_type='image/jpeg', headers=self.auth)

        with patch('ocr_service.scan_digits', side_effect=recognize), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(scan)
            try:
                self.assertTrue(started.wait(5))
                other = scan()
                self.assertEqual(other.status_code, 429)
                self.assertEqual(other.headers['Retry-After'], '2')
                self.assertEqual(other.headers['Cache-Control'], 'no-store')
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5).status_code, 200)
            self.assertEqual(scan().status_code, 200)

    def test_opt_in_warmup_checks_the_model_before_serving(self):
        with patch('ocr_service.predict', return_value=iter([(None, 0)])) as predict:
            ready = create_ocr_app(TOKEN, preflight=True).test_client().get('/health/ready')
            self.assertEqual(ready.status_code, 204)
            self.assertEqual(ready.data, b'')
            self.assertEqual(ready.headers['Cache-Control'], 'no-store')
            predict.assert_called_once()
            self.assertEqual(predict.call_args.args[0][0].shape, (24, 64))
            predict.side_effect = ModelUnavailable('测试模型缺失')
            with self.assertRaises(ModelUnavailable):
                create_ocr_app(TOKEN, preflight=True)
