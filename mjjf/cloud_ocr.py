import base64
import json
import os
import re
import time

import cv2
import numpy as np
import requests

from scanner import (GridNotFound, ScanError, cell_value, decode_image, encode_preview, first_cumulative_blank, hand_ink,
                     locate_grid, low_light_view, read_header, read_quality, scan_penalties)
from scores import MAX_HANDS


KEYS = {'baidu': ('MJJF_BAIDU_API_KEY', 'MJJF_BAIDU_SECRET_KEY'),
        'tencent': ('MJJF_TENCENT_SECRET_ID', 'MJJF_TENCENT_SECRET_KEY')}
NAMES = {'baidu': '百度云', 'tencent': '腾讯云'}


class CloudError(Exception):
    pass


def setting(name):
    value = os.environ.get(name, '').strip()
    if not value and os.name == 'nt':
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
                value = winreg.QueryValueEx(key, name)[0].strip()
        except OSError:
            pass
    return value


def configured(provider):
    return all(setting(name) for name in KEYS[provider])


def post_json(url, timeout, **kwargs):
    try:
        response = requests.post(url, timeout=timeout, allow_redirects=False, **kwargs)
        payload = response.json()
        if not isinstance(payload, dict) or not response.ok and not (payload.get('error') or payload.get('error_code')):
            raise ValueError()
        return payload
    except (requests.RequestException, ValueError):
        raise CloudError('百度云请求失败，请检查网络或稍后重试。') from None


_token = None


def baidu_lines(image, keys):
    global _token
    if not _token or _token[0] != keys or time.monotonic() >= _token[1]:
        data = post_json('https://aip.baidubce.com/oauth/2.0/token', (3, 5),
                         data={'grant_type': 'client_credentials', 'client_id': keys[0], 'client_secret': keys[1]})
        if not data.get('access_token'):
            raise CloudError('百度云鉴权失败，请检查文字识别应用的 API Key 和 Secret Key。')
        _token = keys, time.monotonic() + max(0, int(data.get('expires_in', 0)) - 120), data['access_token']
    data = post_json('https://aip.baidubce.com/rest/2.0/ocr/v1/handwriting', (3, 12),
                     params={'access_token': _token[2]}, data={'image': image, 'probability': 'true',
                     'recognize_granularity': 'small', 'detect_alteration': 'true'})
    if 'error_code' in data:
        if data['error_code'] in (110, 111):
            _token = None
        raise CloudError(f"百度云调用失败（{int(data['error_code'])}），请检查服务权限或调用额度。")
    lines = []
    for line_id, item in enumerate(data['words_result']):
        confidence = (item.get('probability') or {}).get('min', 0)
        # 一行跨越多个分格时，按字符坐标拆分后再归格。
        chars = item.get('chars') or []
        if chars and all(c.get('location') for c in chars) and ''.join(c['char'] for c in chars) == item['words']:
            parts = [(c['char'], c['location']) for c in chars]
        else:
            parts = [(item['words'], item['location'])]
        for word, box in parts:
            lines.append((word, confidence, tuple(box[k] for k in ('left', 'top', 'width', 'height')), line_id))
    return lines


def tencent_lines(image, keys):
    from tencentcloud.common.credential import Credential
    from tencentcloud.common.exception.tencent_cloud_sdk_exception import TencentCloudSDKException
    from tencentcloud.common.profile.client_profile import ClientProfile
    from tencentcloud.common.profile.http_profile import HttpProfile
    from tencentcloud.ocr.v20181119 import models, ocr_client

    profile = ClientProfile(httpProfile=HttpProfile(reqTimeout=12))
    client = ocr_client.OcrClient(Credential(*keys), 'ap-guangzhou', profile)
    req = models.GeneralAccurateOCRRequest()
    # 只传分数格。自动识别也能保留被平台分到印刷体的手写数字。
    req.ImageBase64, req.WordsType = image, '0'
    try:
        data = json.loads(client.GeneralAccurateOCR(req).to_json_string())
    except TencentCloudSDKException as error:
        code = error.get_code() or ''
        code = code if re.fullmatch(r'[A-Za-z0-9.]{1,80}', code) else '连接失败'
        raise CloudError(f'腾讯云调用失败（{code}），请检查网络、服务权限或调用额度。') from None
    # 有时纯数字会被当成公式返回，仅去掉单个整数外层的公式标记。
    return [(re.sub(r'^\$\$\s*([+−-]?[0-9]{1,4})\s*\$\$$', r'\1', item['DetectedText'].strip()),
             item['Confidence'] / 100,
             tuple(item['ItemPolygon'][key] for key in ('X', 'Y', 'Width', 'Height')), line_id)
            for line_id, item in enumerate(data['TextDetections'])]


def score_image(warped, rows, columns):
    # 格与格之间留白，便于云端分开检测歪斜的符号与相邻座位的数字。
    step_x, step_y = 210, 90
    canvas = np.full(((MAX_HANDS + 1) * step_y, 8 * step_x), 255, np.uint8)
    slots = []
    for row in range(MAX_HANDS + 1):
        total = row == MAX_HANDS
        top, bottom = rows[row + 2:row + 4]
        for col in range(0, 8, 2 if total else 1):
            span = 2 if total else 1
            left, right = columns[col], columns[col + span]
            crop = warped[top + 2:bottom - 2, left + 3:right - 3]
            if crop.size == 0:
                raise GridNotFound('没有定位到完整的分数格，请重新定位。')
            h, w = crop.shape
            scale = min(1, (span * step_x - 20) / w, (step_y - 16) / h)
            if scale < 1:
                crop = cv2.resize(crop, (max(1, round(w*scale)), max(1, round(h*scale))), interpolation=cv2.INTER_AREA)
                h, w = crop.shape
            x = col * step_x + (span * step_x - w) // 2
            y = row * step_y + (step_y - h) // 2
            canvas[y:y+h, x:x+w] = crop
            cell = {'value': None, 'confidence': 0, 'box': [left, top, right-left, bottom-top],
                    'ink': hand_ink(crop, trim_horizontal_edge=True) is not None}
            if row == 0 and col % 2 and first_cumulative_blank(warped, cell['box']):
                cell.update(ink=False, blankFirstCumulative=True)
            slots.append(((x, y, w, h), cell))
    ok, jpeg = cv2.imencode('.jpg', canvas, [cv2.IMWRITE_JPEG_QUALITY, 92])
    if not ok:
        raise ScanError('无法生成成绩区图片。')
    return base64.b64encode(jpeg).decode('ascii'), slots


def assign_numbers(slots, lines):
    hits = [[] for _ in slots]
    for word, confidence, (x, y, w, h), line_id in lines:
        if w <= 0 or h <= 0:
            continue
        for index, ((left, top, width, height), cell) in enumerate(slots):
            if cell.get('blankFirstCumulative'):
                continue
            overlap = (max(0, min(x+w, left+width) - max(x, left)) *
                       max(0, min(y+h, top+height) - max(y, top)))
            if overlap:
                cell['ink'] = True
                # 跨格文本无法归属时保留待核对，避免把另一格的数字拼进来。
                hits[index].append((x, x+w, word if overlap >= .75*w*h else '?', confidence, line_id))
    for (_, cell), parts in zip(slots, hits):
        if not parts:
            continue
        parts.sort()
        # 分散或互相覆盖的候选（例如被划掉的旧分）不直接拼成多位数。
        if any(b[0] < a[1]-3 or b[0]-a[1] > 18 for a, b in zip(parts, parts[1:])):
            continue
        groups = {}
        for part in parts:
            groups[part[4]] = groups.get(part[4], '') + part[2]
        if len(groups) > 1 and not (len(groups) == 2 and next(iter(groups.values())).strip() in ('-', '−', '+', '＋', '－')):
            continue
        value = cell_value(''.join(part[2] for part in parts))
        if value is not None:
            cell.update(value=value, confidence=round(max(0, min(1, min(p[3] for p in parts))), 3))


def scan_cloud(contents, provider, corners=None):
    keys = tuple(setting(k) for k in KEYS[provider])
    if not all(keys):
        raise CloudError(f'{NAMES[provider]}尚未配置服务端密钥。可选择原生 OCR。')
    gray = decode_image(contents)
    try:
        warped, rows, columns, header = locate_grid(gray, corners)
    except GridNotFound:
        brighter = low_light_view(gray)
        if brighter is None:
            raise
        warped, rows, columns, header = locate_grid(brighter, corners)
    image, slots = score_image(warped, rows, columns)
    # 表头与判罚在本地读取，云端仅接收分数格。
    header_result = {**read_header(header), 'preview': encode_preview(header)}
    penalties = scan_penalties(warped, columns)
    try:
        lines = (baidu_lines if provider == 'baidu' else tencent_lines)(image, keys)
        assign_numbers(slots, lines)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise CloudError(f'{NAMES[provider]}返回的数据格式异常，请稍后重试。') from None
    cells = [cell for _, cell in slots]
    numbers, hands, cumulative = [], [], []
    for row in range(MAX_HANDS):
        group = cells[row*8:row*8+8]
        if any(cell['ink'] for cell in group):
            numbers.append(row + 1)
            hands.append(group[::2])
            cumulative.append(group[1::2])
    totals = cells[-4:]
    return {'model': NAMES[provider], 'handNumbers': numbers, 'hands': hands, 'cumulative': cumulative,
            'totals': totals, 'quality': read_quality(hands, cumulative, totals), 'preview': encode_preview(warped),
            'header': header_result, 'penalties': penalties}
