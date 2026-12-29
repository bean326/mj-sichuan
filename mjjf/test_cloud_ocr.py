import base64
import json
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np

import cloud_ocr
import gpt_scan
from app import create_app
from scanner import COLUMN_MARKS, HEIGHT, ROW_MARKS, WIDTH


class CloudOcrTests(unittest.TestCase):
    def test_only_empty_first_cumulative_ignores_provider_digits(self):
        form = np.full((HEIGHT, WIDTH), 245, np.uint8)
        top, bottom = ROW_MARKS[2:4]
        # 东家空白，南家写零。后续行即使光学上很淡也不套用首副规则。
        cv2.putText(form, '0', (COLUMN_MARKS[3]+35, bottom-8), cv2.FONT_HERSHEY_SIMPLEX, 1, 45, 2)
        _, slots = cloud_ocr.score_image(form, ROW_MARKS, [*COLUMN_MARKS, WIDTH-1])
        lines = [('0', .99, (x+w//2-3, y+h//2-5, 6, 10), i)
                 for i, ((x,y,w,h), _) in enumerate(slots)]
        cloud_ocr.assign_numbers(slots, lines)
        self.assertEqual([slots[i][1]['value'] for i in (1, 3, 9)], [None, 0, 0])
        self.assertFalse(slots[1][1]['ink'])

    def test_upload_only_contains_score_cells(self):
        form = np.zeros((HEIGHT, WIDTH), np.uint8)
        form[ROW_MARKS[2]:ROW_MARKS[-1], COLUMN_MARKS[0]:] = 255
        image, slots = cloud_ocr.score_image(form, ROW_MARKS, [*COLUMN_MARKS, WIDTH-1])
        decoded = cv2.imdecode(np.frombuffer(base64.b64decode(image), np.uint8), cv2.IMREAD_GRAYSCALE)
        self.assertEqual(int(decoded.min()), 255)
        self.assertEqual(len(slots), 68)

    def test_baidu_token_cache_and_signed_characters(self):
        def box(x):
            return {'left': x, 'top': 10, 'width': 8, 'height': 12}
        payload = {'words_result': [{'words': '＋2', 'chars': [{'char': '＋', 'location': box(12)},
                   {'char': '2', 'location': box(21)}], 'probability': {'min': .91}}]}
        with patch.object(cloud_ocr, '_token', None), patch.object(cloud_ocr, 'post_json', side_effect=[
                {'access_token': 'test', 'expires_in': 3600}, payload, payload]) as post:
            for _ in range(2):
                lines = cloud_ocr.baidu_lines('image', ('test-id', 'test-key'))
            self.assertEqual(post.call_count, 3)
            self.assertEqual(post.call_args.kwargs['data']['detect_alteration'], 'true')
        cell = {}
        cloud_ocr.assign_numbers([((0, 0, 100, 50), cell)], lines)
        self.assertEqual((cell['value'], cell['confidence']), (2, .91))

    def test_tencent_request_and_western_minus(self):
        from tencentcloud.ocr.v20181119.ocr_client import OcrClient
        data = '{"TextDetections":[{"DetectedText":"$$ −2 $$","Confidence":96,"ItemPolygon":{"X":4,"Y":5,"Width":20,"Height":14}}]}'
        with patch.object(OcrClient, 'GeneralAccurateOCR', return_value=Mock(to_json_string=lambda: data)) as call:
            lines = cloud_ocr.tencent_lines('image', ('test-id', 'test-key'))
            req = call.call_args.args[0]
            self.assertEqual((req.ImageBase64, req.WordsType), ('image', '0'))
        cell = {}
        cloud_ocr.assign_numbers([((0, 0, 100, 50), cell)], lines)
        self.assertEqual((cell['value'], cell['confidence']), (-2, .96))

    def test_corrections_and_merged_boxes_remain_unread(self):
        for lines in [[('1', .9, (4, 2, 10, 15), 0), ('2', .9, (17, 2, 10, 15), 1)],
                      [('+421', .99, (45, 10, 90, 15), 0)], [('☰2', .99, (4, 4, 20, 15), 0)]]:
            slots = [((0, 0, 80, 40), {'value': None}), ((90, 0, 80, 40), {'value': None})]
            cloud_ocr.assign_numbers(slots, lines)
            self.assertEqual([c['value'] for _, c in slots], [None, None])

    def test_gpt_returns_after_turn_and_before_process_exit(self):
        answer = Future()

        def events():
            yield b'log line\n'
            yield json.dumps({'type': 'item.completed', 'item': {
                'type': 'agent_message', 'text': '{"penalties":null}'}}).encode()
            self.assertFalse(answer.done())
            yield b'{"type":"turn.completed"}'
            self.assertTrue(answer.done())
            yield b'cleanup\n'

        gpt_scan.read_turn(events(), answer)
        self.assertEqual(answer.result(timeout=0), {'penalties': None})

    def test_gpt_never_accepts_partial_or_failed_turn(self):
        item = b'{"type":"item.completed","item":{"type":"agent_message","text":"{}"}}'
        answer = Future()
        error = gpt_scan.read_turn([item, b'{"type":"turn.failed","message":"rate_limit"}'], answer)
        self.assertIn(b'rate_limit', error)
        self.assertFalse(answer.done())
        gpt_scan.read_turn([b'{"type":"turn.completed"}'], answer)
        with self.assertRaises(gpt_scan.ModelError):
            answer.result(timeout=0)

    def test_gpt_blank_and_filled_penalties_keep_all_boxes(self):
        form = np.full((HEIGHT, WIDTH), 255, np.uint8)
        grid = [[(j*10, j*10+10, i*10, i*10+10) for j in range(4)] for i in range(3)]
        data = {'rows': [[-2, None, 4, None, -1, None, -1, None]] * 8,
                'totals': [None]*4, 'round': None, 'table': None, 'penalties': None}
        with patch('gpt_scan.decode_image'), patch('gpt_scan.locate_grid', return_value=(
                form, ROW_MARKS, [*COLUMN_MARKS, WIDTH-1], form)), patch('gpt_scan.read_penalty_grid', return_value=grid), \
                patch('gpt_scan.ask_model', return_value=data):
            for value in (None, -1.5):
                if value is not None:
                    data['penalties'] = [[None]*4 for _ in range(3)]
                    data['penalties'][2][1] = value
                result = gpt_scan.scan_gpt(b'photo', gpt_scan.MODELS[0])
                self.assertEqual([len(row) for row in result['penalties']], [4, 4, 4])
                self.assertEqual(result['penalties'][2][1], {
                    'value': value, 'ink': value is not None, 'box': [10, 20, 10, 10]})

    def test_demo_separates_local_digits_and_gpt(self):
        with tempfile.TemporaryDirectory() as temp:
            client = create_app(Path(temp)/'demo.db').test_client()
            with patch('gpt_scan.codex_path', return_value=None), patch('gpt_scan.scan_gpt') as reader:
                self.assertEqual(client.get('/api/scan/providers').json,
                                 {'score-digits': True, 'gpt-6.3-astra': False, 'gpt-6.2-sol': False})
                with patch('digit_scan.scan_digits', return_value={'hands': []}) as local:
                    response = client.post('/api/scan?provider=score-digits', data=b'photo', content_type='image/jpeg')
                    self.assertEqual(response.json['provider'], 'score-digits')
                    local.assert_called_once_with(b'photo')
                for provider in ('local', 'baidu', 'tencent', 'wrong'):
                    res = client.post('/api/scan?provider='+provider, data=b'photo', content_type='image/jpeg')
                    self.assertEqual(res.status_code, 400)
                reader.assert_not_called()
            with patch('gpt_scan.scan_gpt', return_value={'hands': []}) as reader:
                for provider in ('gpt-6.3-astra', 'gpt-6.2-sol'):
                    self.assertEqual(client.post('/api/scan?provider='+provider, data=b'photo',
                                                 content_type='image/jpeg').json['provider'], provider)
                    reader.assert_called_with(b'photo', provider)
