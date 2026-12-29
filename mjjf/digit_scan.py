"""本机计分格识别。只用数字模型读取纸面，保留未识别格供复核。"""

from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

from scanner import (HEADER_MARGIN, GridNotFound, ScanError, apply_balanced_readings, binary,
                     cumulative_references, decode_image, encode_preview, first_cumulative_blank,
                     header_bounds, locate_grid, locate_grid_pass, locate_marked_grid, read_penalty_grid, rect_kernel)


MODEL = Path(__file__).parent / 'models' / 'score_digits.onnx'
PROVIDER = 'score-digits'


@lru_cache(maxsize=1)
def session():
    import onnxruntime as ort
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(MODEL), options, providers=['CPUExecutionProvider'])


def locate_sheet(gray, corners):
    if corners is not None:
        return locate_grid(gray, corners)
    # 先沿纸面折痕跟踪内格线，成功时省去不同光照、旋转方向的重复试切。
    edges = binary(gray)
    tracked = locate_grid_pass(gray, edges, None, trace=True)
    if tracked is not None:
        return tracked
    try:
        return locate_grid(gray)
    except GridNotFound:
        # 纸张下方签字区碰到照片边缘时，用外框极点再试一次，仍须通过内格线校验。
        outline = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, rect_kernel(5, 5))
        contours = cv2.findContours(outline, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)[0]
        if not contours:
            raise
        points = cv2.convexHull(max(contours, key=cv2.contourArea)).reshape(-1, 2)
        diagonal = points @ np.array([[1, -1], [1, 1]])
        quad = points[np.r_[diagonal.argmin(0), diagonal.argmax(0)]] / (np.array(gray.shape[::-1])-1)
        if (quad[:2] <= 0).any() or (quad[:2] >= 1).any() or not ((quad[2:] == 0) | (quad[2:] == 1)).any():
            raise
        try:
            return locate_marked_grid(gray, quad)
        except GridNotFound:
            raise GridNotFound('请拍全表格四角，或点手动定位。') from None


def nearest_line(image, pos, radius):
    # 用格线两侧的亮度差定位，避免累计列灰底使边界偏向一侧。
    profile = image[pos-radius-4:pos+radius+5].astype(np.float32)
    contrast = np.minimum(profile[:-8], profile[8:]) - profile[4:-4]
    strength = np.maximum(contrast, 0).mean(axis=1)
    return pos - radius + int(strength.argmax()) if strength.max() > 12 else pos


def _score_edge(strip, edge, gray_left):
    # 折痕或压缩会让某一行的格线偏离整列。用浅色像素估计底色，减少手写笔画的影响。
    profile = np.percentile(strip[edge-36:edge+37], 80, axis=1)
    direction = 1 if gray_left else -1
    step = direction * (profile[8:] - profile[:-8])
    peak = int(step.argmax())
    offset = peak - 32
    # 只有明显的灰白交界才能覆盖原来的细线定位，纯白模板仍用原格线。
    if (abs(offset) < 11 or step[peak] < 35
            or direction * (np.median(profile[-10:]) - np.median(profile[:10])) < 35):
        return edge
    return edge + offset - direction*3


def score_boxes(warped, rows, columns):
    vertical = warped[rows[2]+5:rows[-2]-5].T
    base = [nearest_line(vertical, x, 25) for x in columns[:-1]] + [columns[-1]]
    for i in range(9):
        span = 2 if i == 8 else 1
        # 总分行已经合并单元格，沿用最后一副的分栏边界。
        if i < 8:
            edges = base.copy()
            strip = warped[rows[i+2]+6:rows[i+3]-6].T
            for k in range(1, 8):
                edges[k] = _score_edge(strip, base[k], gray_left=k % 2 == 0)
        boxes = []
        for j in range(0, 8, span):
            left, right = edges[j], edges[j+span]
            strip = warped[:, left+5:right-5]
            top, bottom = [nearest_line(strip, row, 17) for row in rows[i+2:i+4]]
            if bottom - top < 25:
                top, bottom = rows[i+2:i+4]
            boxes.append([left, top, right-left, bottom-top])
        yield boxes


def _continued_stroke(ink, left, above):
    # 总分格内只有一条细笔画时，沿原方向越过格线，确认它在上一格内连续延伸。
    ys, xs = np.nonzero(ink)
    points = np.column_stack((xs, ys)).astype(np.float32)
    vx, vy, x, y = cv2.fitLine(points, cv2.DIST_L2, 0, .01, .01).ravel()
    if abs(vy) < .8:
        return False
    slope = vx/vy
    if np.mean(np.abs(xs - x - slope*(ys-y)) <= 5) < .95:
        return False
    rows = np.arange(min(12, len(above)))  # 上一格末端的 12 像素，不跨入格线
    cols = np.rint(left + x + slope*(rows-len(above)-y)).astype(int)
    if not len(rows) or cols.min() < 10 or cols.max() >= above.shape[1]-10:
        return False
    sides = np.minimum(above[rows, cols-10], above[rows, cols+10])
    return np.mean(sides.astype(int) - above[rows, cols] > 16) >= .8


def _ink_mask(crop, ratio, minimum):
    smooth = cv2.GaussianBlur(crop, (5, 5), .95)
    contrast = cv2.subtract(cv2.morphologyEx(smooth, cv2.MORPH_CLOSE, rect_kernel(21, 21)), smooth)
    return cv2.threshold(contrast, max(minimum, int(contrast.max()) * ratio), 255, cv2.THRESH_BINARY)[1]


def isolate(crop, *, above=None, ratio=.30, minimum=19):
    if not crop.size:
        return None
    mask = _ink_mask(crop, ratio, minimum)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    height, width = crop.shape
    keep = np.zeros(len(stats), np.uint8)
    for index, (x, y, w, h, area) in enumerate(stats[1:], 1):
        if area < 16 or (w < 7 and (x <= 1 or x+w >= width-1)):
            continue
        if (y < 3 or y+h >= height-3) and h < height*.31:
            continue
        if (x + w < width*.14 or x > width*.86) and (h < height*.5 or w < 10):
            continue
        if (y == 0 or y+h == height) and w > .58*width and h < height*.42:
            continue
        if w > width*.76 and h <= 6:
            continue
        keep[index] = 255
    ink = keep[labels]
    x, y, w, h = cv2.boundingRect(ink)
    if h < max(8, height*.23) or cv2.countNonZero(ink) < 30:
        return None
    tight = ink[y:y+h, x:x+w]
    if above is not None and y == 0 and np.count_nonzero(keep) == 1:
        # 压缩后左侧竖格线可能连着一小段横线，按整列的覆盖率判断。
        if x == 0 and np.count_nonzero(tight[:, 0]) > height*.8 and cv2.countNonZero(tight) < height*3:
            return None
        if x >= width/2 and _continued_stroke(tight, x, above):
            return None
    return tight


def scaled(ink, height=20):
    h, w = ink.shape
    scale = min(height / h, 58 / w)
    w, h = max(1, round(w*scale)), max(1, round(h*scale))
    x, y = (64-w)//2, (24-h)//2
    out = np.zeros((24, 64), np.uint8)
    out[y:y+h, x:x+w] = cv2.resize(ink, (w, h), interpolation=cv2.INTER_AREA)
    return out


def _piece_scores(crops):
    images = np.stack([scaled(crop, h) for crop in crops for h in (18, 20, 22)])
    logits = session().run(None, {'ink': images[:, None].astype(np.float32)/255})[0]
    outputs = []
    for scores in np.split(logits, [3, 14, 25], axis=1):
        exp = np.exp(scores - scores.max(axis=1, keepdims=True))
        probs = exp / exp.sum(axis=1, keepdims=True)
        outputs.append(probs.reshape(len(crops), 3, -1).mean(axis=1))
    return zip(*outputs)


def _lower_loop_digit(ink):
    # 加号和数字必须左右分离。只接受数字下半部有一个清晰闭环的笔迹。
    _, _, stats, _ = cv2.connectedComponentsWithStats(ink)
    if len(stats) != 3:
        return None
    left, right = sorted(stats[1:], key=lambda box: box[0])
    x, y, w, h, _ = right
    if left[0] + left[2] >= x or left[3] < .4*h or h < .65*ink.shape[0]:
        return None
    digit = ink[y:y+h, x:x+w]
    contours, tree = cv2.findContours(digit, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    holes = [c for c, link in zip(contours, tree[0]) if link[3] >= 0 and cv2.contourArea(c) >= .015*w*h]
    if len(holes) != 1:
        return None
    _, top, _, height = cv2.boundingRect(holes[0])
    return digit if top + height/2 >= .62*h else None


def predict(crops):
    readings, indices, digits = [], [], []
    for i, pieces in enumerate(_piece_scores(crops)):
        sign, a, b, c = [int(p.argmax()) for p in pieces]
        confidence = min(float(p.max()) for p in pieces)
        if a == 10 or (b == 10 and c != 10) or (a == 0 and b != 10):
            readings.append((None, 0))
            continue
        value = int(''.join(str(n) for n in (a, b, c) if n != 10))
        readings.append((-value if sign == 0 else value, confidence))
        if value == 3 and pieces[0][1] >= .90:
            digit = _lower_loop_digit(crops[i])
            if digit is not None:
                indices.append(i)
                digits.append(digit)
    # 整格缩放可能压扁斜写的 6。去掉加号批量复读，保留冲突提示供人工核对。
    if digits:
        for i, (sign, a, b, c) in zip(indices, _piece_scores(digits)):
            if min(sign[2], a[6], b[10], c[10]) >= .85:
                readings[i] = (6, .70)
    yield from readings


def _separate_digits(crops):
    # 只拆左右分开的符号和数字。逐位识别时不把连笔强行切开。
    if not crops:
        return
    parts, batches = [], []
    for (key, ink), (sign, *_) in zip(crops, _piece_scores([ink for _, ink in crops])):
        if max(sign[:2]) < .90:
            continue
        boxes = sorted(cv2.connectedComponentsWithStats(ink)[2][1:], key=lambda box: box[0])
        if not 2 <= len(boxes) <= 4 or any(a[0]+a[2] > b[0] for a, b in zip(boxes, boxes[1:])):
            continue
        if any(box[3] < .45*ink.shape[0] for box in boxes[1:]):
            continue
        batches.append((key, -1 if sign[0] > sign[1] else 1, len(parts), len(boxes)-1))
        for x, y, w, h, _ in boxes[1:]:
            digit = ink[y:y+h, x:x+w]
            thick = cv2.dilate(digit, rect_kernel(2, 2))
            parts.append((digit, thick, cv2.resize(digit, None, fx=1.5, fy=1),
                          cv2.resize(digit, None, fx=1.8, fy=1),
                          cv2.resize(digit, None, fx=2, fy=1),
                          cv2.resize(thick, None, fx=1.6, fy=1),
                          cv2.resize(thick, None, fx=1.9, fy=1)))
    if not parts:
        return
    readings = iter(predict([crop for group in parts for crop in group]))
    numbers = []
    for group in parts:
        votes = {}
        for _ in group:
            value, confidence = next(readings)
            if value is not None and 0 <= value <= 9 and confidence >= .65:
                votes.setdefault(value, []).append(confidence)
        choices = sorted((len(scores), v) for v, scores in votes.items()
                         if len(scores) >= 2 and max(scores) >= .80)
        unique = choices and (len(choices) == 1 or choices[-1][0] > choices[-2][0])
        numbers.append(choices[-1][1] if unique else None)
    for key, sign, start, count in batches:
        digits = numbers[start:start+count]
        if None not in digits and (count == 1 or digits[0] != 0):
            yield key, sign * int(''.join(map(str, digits)))


def review_candidates(warped, hands, cumulative, totals):
    # 仅将不同裁边下确实读到的笔迹作为候选。不得按算式填补空白。
    def reread(cells, *, check_sum=False):
        slots, variants, split = [], [], []
        for cell in cells:
            if not cell['ink']:
                continue
            x, y, w, h = cell['box']
            # 灰底和粗笔画易粘连。先在原格内换阈值，避免只反复裁切同一份笔迹。
            original = warped[y+3:y+h-3, x+5:x+w-5]
            for ratio, minimum in ((.30, 12), (.40, 19), (.50, 19)):
                crop = isolate(original, ratio=ratio, minimum=minimum)
                if crop is not None:
                    slots.append(id(cell))
                    variants.append(crop)
            if check_sum:
                crop = isolate(original)
                if crop is not None:
                    for scale in (.78, .82):
                        slots.append(id(cell))
                        variants.append(cv2.resize(crop, None, fx=scale, fy=1, interpolation=cv2.INTER_AREA))
            for inset, side in ((1, 6), (2, 6), (4, 6), (5, 6), (6, 6), (3, -8),
                                (5, w//7), (2, w//6), (3, w//6), (3, w//5)):
                crop = isolate(warped[y+inset:y+h-inset, x+side:x+w-side])
                if crop is not None:
                    slots.append(id(cell))
                    variants.append(crop)
            # 累计候选已有逐副分数作参照，灰底压缩后即使整格置信度高也可能漏掉一位。
            inner = warped[y+3:y+h-3, x+12:x+w-12]
            crop = isolate(inner)
            if crop is not None:
                slots.append(id(cell))
                variants.append(crop)
                if check_sum or cell['confidence'] < .96:
                    split.append((id(cell), crop))
            if check_sum:
                shorter = isolate(inner[2:-2])
                if shorter is not None and (crop is None or not np.array_equal(shorter, crop)):
                    split.append((id(cell), shorter))
                for ratio in (.40, .50, .60):
                    clear = isolate(inner, ratio=ratio)
                    if clear is not None:
                        thick = cv2.dilate(clear, rect_kernel(2, 2))
                        thin = cv2.erode(clear, rect_kernel(2, 2))
                        for sample, scale in ((thick, 1.35), (thick, 1.45), (thin, 1.45)):
                            slots.append(id(cell))
                            variants.append(cv2.resize(sample, None, fx=scale, fy=1))
        # 瘦长数字和连笔在改变宽度、笔画粗细后再识别，候选仍须通过行或累计校验。
        for key, crop in split:
            thick = cv2.dilate(crop, rect_kernel(2, 2))
            thin = cv2.erode(crop, rect_kernel(2, 2))
            for sample, scale in ((crop, 1.2), (crop, 1.4), (crop, 1.6),
                                  (thick, .8), (thick, 1.3), (thick, 1.45), (thin, 1.4), (thin, 1.6)):
                slots.append(key)
                variants.append(cv2.resize(sample, None, fx=scale, fy=1))
        candidates = {}
        repeated = set()
        if variants:
            for key, (value, confidence) in zip(slots, predict(variants)):
                if value is None or confidence < .60:
                    continue
                if confidence >= .80 or (key, value) in repeated:
                    choices = candidates.setdefault(key, {})
                    choices[value] = max(confidence, choices.get(value, 0))
                repeated.add((key, value))
        for key, value in _separate_digits(split):
            candidates.setdefault(key, {}).setdefault(value, .70)
        return candidates

    def balanced(row):
        return all(c['value'] is not None for c in row) and sum(c['value'] for c in row) == 0

    disputes = [row for row in hands if not balanced(row)]
    if disputes:
        apply_balanced_readings(disputes, reread(cell for row in disputes for cell in row))
    result = {'hands': hands, 'cumulative': cumulative, 'totals': totals}
    checks = [(cell, expected) for cell, expected in cumulative_references(result)
              if cell['ink'] and cell['value'] != expected]
    optical = reread((cell for cell, _ in checks), check_sum=True)
    for cell, expected in checks:
        if expected in optical.get(id(cell), {}):
            cell.update(value=expected, confidence=.70)


def _review_header(header, cell):
    if (cell['value'] or 0) > 0 and cell['confidence'] >= .76:
        return
    cell['value'] = None
    if not cell['box']:
        return
    # 手写位置偏左时，原裁框会切掉数字并混入右边印刷的“局”或“桌”。
    x, y, w, h = cell['box']
    offsets = (w//4, w//3)
    crops = [isolate(header[y:y+h, x-dx:x+w-dx]) for dx in offsets]
    if any(ink is None or ink.shape[0] < h*.45 for ink in crops):
        return
    (value, first), (other, second) = predict(crops)
    if value == other and (value or 0) > 0 and min(first, second) >= .80:
        cell.update(value=value, confidence=min(first, second), ink=True, box=[x-offsets[0], y, w, h])


def _penalty_cell(warped, left, right, top, bottom):
    def crop(pad):
        return warped[top+pad:bottom-pad, left+5:right-5]

    center = crop(4)
    ink = isolate(center)
    cell = {'box': [left, top, right-left, bottom-top], 'value': None,
            'confidence': 0, 'ink': ink is not None}
    if ink is None:
        return cell
    # 判罚允许小数。先在未去噪的笔迹中排除小数点、杂笔和连写，只预填清楚的负整数。
    boxes = sorted(cv2.connectedComponentsWithStats(_ink_mask(center, 0, 19))[2][1:], key=lambda b: b[0])
    if not 2 <= len(boxes) <= 4:
        return cell
    _, y, w, h, _ = boxes[0]
    if (w < max(8, 2*h) or not .2*len(center) < y+h/2 < .8*len(center)
            or any(b[3] < .4*len(center) for b in boxes[1:])
            or any(a[0]+a[2] > b[0]+2 for a, b in zip(boxes, boxes[1:]))):
        return cell
    crops = [isolate(crop(3)), ink, isolate(crop(5))]
    if all(part is not None for part in crops):
        reads = list(predict(crops))
        value = reads[0][0]
        if (value is not None and value < 0 and len(str(value)) == len(boxes)
                and all(v == value and confidence >= .95 for v, confidence in reads)):
            cell.update(value=value, confidence=.70)
    return cell


def scan_digits(contents, *, corners=None):
    warped, rows, columns, header = locate_sheet(decode_image(contents), corners)
    pending, crops = [], []

    def collect(image, box, first=False, total=False):
        cell = {'value': None, 'box': box, 'ink': False, 'confidence': 0}
        if box is None or first and first_cumulative_blank(image, box):
            return cell
        x, y, w, h = box
        if image is header:
            ink = isolate(image[y:y+h, x:x+w])
        else:
            # 总分栏避开相邻行的压线，右侧多留半格高度供跨线笔画检查。
            pad = 6 if total else 3
            above = image[y-15:y+pad, x+5:x+w+h//2] if total else None
            crop = image[y+pad:y+h-pad, x+5:x+w-5]
            ink = isolate(crop, above=above)
            # 首副灰底压缩后会留下短小噪点。只对矮小笔迹再确认对比度，保留正常手写 0。
            if first and ink is not None and ink.shape[0] < h*.34:
                if ink.shape[1] > w*.48 or isolate(crop, minimum=22) is None:
                    return cell
        if ink is not None:
            cell['ink'] = True
            pending.append(cell)
            crops.append(ink)
        return cell

    hands, cumulative, numbers = [], [], []
    for i, boxes in enumerate(score_boxes(warped, rows, columns)):
        cells = [collect(warped, box, first=i == 0 and j % 2 == 1, total=i == 8)
                 for j, box in enumerate(boxes)]
        if i == 8:
            totals = cells
        elif any(cell['ink'] for cell in cells):
            hands.append(cells[::2])
            cumulative.append(cells[1::2])
            numbers.append(i+1)
    if not hands:
        raise ScanError('没有读到手写分数，请检查照片或手动录分。')
    fields = {}
    lines = cv2.morphologyEx(cv2.dilate(binary(header), rect_kernel(1, 3)), cv2.MORPH_OPEN, rect_kernel(23, 1))
    for key, anchor, offset in (('round', 971, 33), ('table', 1286, 25)):
        center = nearest_line(header[100:130].T, anchor, 74) + offset
        line = header_bounds(lines, center, HEADER_MARGIN-43, HEADER_MARGIN+50)
        if line is None:
            profile = header[HEADER_MARGIN-50:HEADER_MARGIN+20, center-7:center+7].mean(axis=1)
            if profile.mean() - profile.min() > 18:
                line = int(profile.argmin()) + HEADER_MARGIN-50
        fields[key] = collect(header, [center-28, max(0, line-60), 56, min(60, line)-5] if line else None)
    for cell, (value, confidence) in zip(pending, predict(crops)):
        cell.update(value=value if confidence >= .5 else None, confidence=confidence)
    review_candidates(warped, hands, cumulative, totals)
    for cell in fields.values():
        _review_header(header, cell)
    penalty_grid = read_penalty_grid(warped, columns)
    deductions = None
    if penalty_grid is not None:
        deductions = [[_penalty_cell(warped, *box) for box in row] for row in penalty_grid]
    return {'model': PROVIDER, 'hands': hands, 'cumulative': cumulative, 'handNumbers': numbers,
            'totals': totals, 'header': {**fields, 'playerCodes': [], 'preview': encode_preview(header)},
            'penalties': deductions, 'preview': encode_preview(warped)}
