import base64
import hashlib
import io
import math
import os
import re
import threading
import unicodedata
from functools import lru_cache
from itertools import combinations, product
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from scores import MAX_HANDS


WIDTH, HEIGHT = 1440, 1000
ROW_MARKS = (51, 100, 154, 204, 253, 303, 352, 401, 449, 498, 547, 600)
COLUMN_MARKS = (180, 341, 501, 659, 815, 971, 1128, 1286)
PENALTY_ROWS = (776, 830, 884, 937)
HEADER_MARGIN, HEADER_HEIGHT = 90, 205
MODEL = Path(__file__).resolve().parent / 'data' / 'ch_PP-OCRv5_rec_mobile_infer.onnx'
MODEL_URL = ('https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.4.0/'
             'onnx/PP-OCRv5/rec/ch_PP-OCRv5_rec_mobile_infer.onnx')
MODEL_HASH = '5825fc7ebf84ae7a412be049820b4d86d77620f204a041697b0494669b1742c5'
INFERENCE_LOCK = threading.Lock()
LOW_LIGHT_CURVE = np.uint8(np.rint(255 * (np.arange(256) / 255) ** .65))


class ScanError(ValueError):
    pass


class GridNotFound(ScanError):
    pass


class ModelUnavailable(ScanError):
    pass


def prepare_model():
    import requests

    if MODEL.exists() and hashlib.sha256(MODEL.read_bytes()).hexdigest() == MODEL_HASH:
        return MODEL
    MODEL.parent.mkdir(exist_ok=True)
    with requests.get(MODEL_URL, timeout=(15, 90)) as response:
        response.raise_for_status()
        data = response.content
    if hashlib.sha256(data).hexdigest() != MODEL_HASH:
        raise RuntimeError('OCR model checksum mismatch')
    temporary = MODEL.with_suffix('.download')
    temporary.write_bytes(data)
    temporary.replace(MODEL)
    return MODEL


@lru_cache(maxsize=1)
def recognizer():
    import onnxruntime

    if not MODEL.exists():
        raise ModelUnavailable('本地模型尚未安装，请在电脑上运行 app.py --prepare-ocr。')
    if hashlib.sha256(MODEL.read_bytes()).hexdigest() != MODEL_HASH:
        raise RuntimeError('OCR model checksum mismatch; rerun model preparation')
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = min(8, os.cpu_count() or 1)
    options.inter_op_num_threads = 1
    session = onnxruntime.InferenceSession(str(MODEL), sess_options=options, providers=['CPUExecutionProvider'])
    characters = session.get_modelmeta().custom_metadata_map['character'].splitlines()
    return session, [''] + characters + [' '], session.get_inputs()[0].name


def decode_labels(sequence, probabilities, characters):
    previous = 0
    text, scores = [], []
    for time_index, label in enumerate(sequence):
        if label and label != previous:
            text.append(characters[label])
            scores.append(float(probabilities[time_index, label]))
        previous = label
    return ''.join(text), min(scores, default=0)


def recognize(crops, numeric_fallback=False):
    session, characters, input_name = recognizer()
    if numeric_fallback:
        numeric = np.array([0, *[index for index, char in enumerate(characters) if char and
                                 unicodedata.normalize('NFKC', char) in '0123456789+−–—-']])
    buckets = {}
    results = [None] * len(crops)
    for index, crop in enumerate(crops):
        height, width = crop.shape[:2]
        scaled = min(320, math.ceil(48 * width / height))
        bucket = min(320, max(96, math.ceil((scaled + 16) / 32) * 32))
        buckets.setdefault(bucket, []).append((index, crop, scaled))
    batch_size = 16
    for width, entries in buckets.items():
        for start in range(0, len(entries), batch_size):
            batch = entries[start:start + batch_size]
            inputs = np.zeros((len(batch), 3, 48, width), dtype=np.float32)
            for position, (_, crop, scaled) in enumerate(batch):
                pixels = cv2.resize(crop, (scaled, 48)).astype(np.float32)
                inputs[position, :, :, :scaled] = pixels.transpose(2, 0, 1) / 127.5 - 1.0
            output = session.run(None, {input_name: inputs})[0]
            for (index, _, _), sequence, probabilities in zip(batch, output.argmax(axis=2), output):
                reading = decode_labels(sequence, probabilities, characters)
                if not numeric_fallback:
                    results[index] = reading
                    continue
                best_numeric = numeric[probabilities[:, numeric].argmax(axis=1)]
                steps = np.arange(len(sequence))
                strength = probabilities[steps, best_numeric]
                usable = (strength >= .18) & (strength >= .28 * probabilities[steps, sequence])
                restricted = np.where(usable, best_numeric, 0)
                results[index] = (reading, decode_labels(restricted, probabilities, characters))
    return results


def decode_image(contents):
    try:
        with Image.open(io.BytesIO(contents)) as image:
            if image.format not in {'JPEG', 'PNG', 'WEBP'}:
                raise ScanError('请使用 JPG、PNG 或 WebP 图片。')
            if max(image.size) > 9000 or image.width * image.height > 26000000:
                raise ScanError('图片像素过大，请靠近纸表后重试。')
            if min(image.size) < 320:
                raise ScanError('图片分辨率过低，请靠近纸表后重试。')
            image = ImageOps.exif_transpose(image).convert('RGB')
            image.thumbnail((1920, 1920))
            return cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2GRAY)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ScanError('图片无法解码。') from error


def rect_kernel(width, height):
    return cv2.getStructuringElement(cv2.MORPH_RECT, (width, height))


def binary(gray, lighting=None):
    if lighting is None:
        return cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 9)
    size = max(19, int(min(gray.shape) * .07) | 1)
    background = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, rect_kernel(size, size))
    normalized = cv2.divide(gray, np.maximum(background, 1), scale=255)
    is_mean = lighting == cv2.ADAPTIVE_THRESH_MEAN_C
    return cv2.adaptiveThreshold(normalized, 255, lighting, cv2.THRESH_BINARY_INV, 45, 5 if is_mean else 6)


def marks(profile, expected, radius, threshold):
    positions = []
    for center in expected:
        start, end = center - radius, center + radius + 1
        local = profile[start:end]
        if local.max() < threshold:
            return None
        strong = np.flatnonzero(local >= local.max() * .86)
        positions.append(start + int(strong[len(strong) // 2]))
    return positions


def partial_marks(profile, expected, radius, threshold, minimum):
    observed = [(reference, result[0]) for reference in expected
                if (result := marks(profile, (reference,), radius, threshold)) is not None]
    if len(observed) < minimum:
        return None
    anchors, actual = np.array(observed).T
    slope, offset = np.polyfit(anchors, actual, 1)
    if not .9 < slope < 1.1 or np.max(np.abs(actual - (anchors * slope + offset))) > radius * .65:
        return None
    mapped = np.interp(expected, anchors, actual)
    return [int(round(pos if anchors[0] <= reference <= anchors[-1] else reference * slope + offset))
            for reference, pos in zip(expected, mapped)]


def read_grid(gray, lighting=None, allow_gaps=False, wide_columns=False):
    return grid_from_ink(binary(gray, lighting), allow_gaps, wide_columns)


def grid_from_ink(ink, allow_gaps=False, wide_columns=False):
    if allow_gaps:
        horizontal_ink = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, rect_kernel(27, 1))
        horizontal = cv2.morphologyEx(horizontal_ink, cv2.MORPH_OPEN, rect_kernel(86, 1))
        row_marks = partial_marks(horizontal[:, 16:-16].mean(axis=1) / 255, ROW_MARKS, 22, .24, 10)
    else:
        horizontal = cv2.morphologyEx(ink, cv2.MORPH_OPEN, rect_kernel(120, 1))
        row_marks = marks(horizontal[:, 16:-16].mean(axis=1) / 255, ROW_MARKS, 22, .30)
    if row_marks is None:
        return None
    spacing = np.diff(row_marks)
    if spacing.min() < 30 or spacing.max() > 72:
        return None
    top, bottom = row_marks[2], row_marks[-2]
    if wide_columns:
        vertical_ink = cv2.dilate(ink[top:bottom], rect_kernel(5, 1))
        vertical_ink = cv2.morphologyEx(vertical_ink, cv2.MORPH_CLOSE, rect_kernel(1, 19))
        vertical = cv2.morphologyEx(vertical_ink, cv2.MORPH_OPEN, rect_kernel(1, 48))
        col_marks = partial_marks(vertical.mean(axis=0) / 255, COLUMN_MARKS, 38, .43, 7)
    elif allow_gaps:
        vertical_ink = cv2.morphologyEx(ink[top:bottom], cv2.MORPH_CLOSE, rect_kernel(1, 19))
        vertical = cv2.morphologyEx(vertical_ink, cv2.MORPH_OPEN, rect_kernel(1, 52))
        col_marks = partial_marks(vertical.mean(axis=0) / 255, COLUMN_MARKS, 27, .34, 7)
    else:
        vertical = cv2.morphologyEx(ink[top:bottom], cv2.MORPH_OPEN, rect_kernel(1, 75))
        col_marks = marks(vertical.mean(axis=0) / 255, COLUMN_MARKS, 27, .44)
    if col_marks is None or min(np.diff([0, *col_marks, WIDTH - 1])) < 105:
        return None
    if not has_merged_totals(ink, bottom, row_marks[-1], col_marks):
        return None
    return row_marks, [*col_marks, WIDTH - 1]


def has_merged_totals(ink, top, bottom, columns, *, aligned=False):
    strip = ink[top + 12:bottom - 10]
    if aligned:
        # 矫正后竖线应贯穿同一列，波动较大的手写数字不算作表格分隔线。
        return sum(strip[:, pos - 3:pos + 4].mean(axis=0).max() > 255 * .85 for pos in columns[1::2]) <= 1
    continued = [strip[:, pos - 3:pos + 4].max(axis=1).mean() / 255 for pos in columns[1::2]]
    return sum(value > .85 for value in continued) <= 1


def read_penalty_grid(gray, columns):
    expected = [position for left, right in zip(columns[::2], columns[1::2])
                for position in ((left + right) // 2, right)]
    for lighting in (None, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.ADAPTIVE_THRESH_MEAN_C):
        ink = binary(gray, lighting)
        horizontal = cv2.morphologyEx(ink, cv2.MORPH_OPEN, rect_kernel(120, 1))
        profile = horizontal[:, columns[0] + 8:-10].mean(axis=1) / 255
        rows = marks(profile, PENALTY_ROWS, 25, .48)
        if rows is None or min(np.diff(rows)) < 32:
            continue
        stripe = ink[rows[0]:rows[-1]]
        vertical = cv2.morphologyEx(cv2.dilate(stripe, rect_kernel(9, 1)), cv2.MORPH_OPEN, rect_kernel(1, 45))
        edges = marks(vertical.mean(axis=0) / 255, expected, 34, .56)
        if edges is None or not all(48 <= right - left <= 110 for left, right in zip(edges[::2], edges[1::2])):
            continue
        local_lines = cv2.morphologyEx(cv2.dilate(stripe, rect_kernel(5, 1)), cv2.MORPH_OPEN, rect_kernel(1, 37))
        groups = []
        for top, bottom in zip(rows, rows[1:]):
            local_profile = local_lines[top - rows[0] + 6:bottom - rows[0] - 6].mean(axis=0) / 255
            group = []
            for left, right in zip(edges[::2], edges[1::2]):
                local = marks(local_profile, (left, right), 13, .50)
                if local is not None and 48 <= local[1] - local[0] <= 110:
                    group.append((*local, top, bottom))
                else:
                    group.append((left + 5, right - 5, top, bottom))
            groups.append(group)
        return groups
    return None


def track_rows(profile):
    offsets = np.arange(-52, 82)
    positions = np.array(ROW_MARKS)[:, None] + offsets
    signals = profile[np.clip(positions, 0, HEIGHT - 1)]
    signals[positions < 6] = -5
    signals[0, np.abs(offsets) > 39] = -5
    signals[-1, np.abs(offsets) > 75] = -5
    change = np.abs(offsets[:, None] - offsets)
    transition = np.where(change <= 13, change * .023, 100.)
    scores = signals[0] - np.abs(offsets) * .004
    parents = []
    for signal in signals[1:]:
        candidates = scores[:, None] - transition
        previous = candidates.argmax(axis=0)
        parents.append(previous)
        scores = candidates[previous, np.arange(len(offsets))] + signal - np.abs(offsets) * .002
    best = int(scores.argmax())
    path = [best]
    for previous in reversed(parents):
        best = previous[best]
        path.append(best)
    local = np.array(path[::-1])
    support = signals[np.arange(len(ROW_MARKS)), local]
    if (support >= .37).sum() < 10 or not (support[:2] >= .37).any() or not (support[-2:] >= .37).any():
        return None
    return np.interp(ROW_MARKS, np.array(ROW_MARKS)[support >= .37],
                     positions[np.arange(len(ROW_MARKS)), local][support >= .37])


def flatten_rows(warped, lighting=None):
    ink = binary(warped, lighting)
    ink = cv2.dilate(ink, rect_kernel(1, 5))
    horizontal = cv2.morphologyEx(ink, cv2.MORPH_OPEN, rect_kernel(67, 1))
    anchors, tracks = [], []
    for center in (90, 250, 435, 620, 810, 995, 1180, 1350):
        profile = horizontal[:, center - 57:center + 57].mean(axis=1) / 255
        track = track_rows(profile)
        if track is not None:
            anchors.append(center)
            tracks.append(track)
    if len(tracks) >= 5:
        removed = set()
        for index in range(1, len(tracks) - 1):
            fraction = (anchors[index] - anchors[index - 1]) / (anchors[index + 1] - anchors[index - 1])
            between = tracks[index - 1] * (1 - fraction) + tracks[index + 1] * fraction
            if np.median(np.abs(tracks[index] - between)) > 27:
                removed.add(index)
        if len(removed) <= 2:
            anchors = [anchor for index, anchor in enumerate(anchors) if index not in removed]
            tracks = [track for index, track in enumerate(tracks) if index not in removed]
    if len(tracks) < 5 or anchors[-1] - anchors[0] < WIDTH * .55:
        return None
    if np.max(np.abs(np.array(tracks) - ROW_MARKS)) < 5:
        return None
    vertical_coordinates = np.arange(HEIGHT)
    horizontal_coordinates = np.arange(WIDTH, dtype=np.float32)
    mapped = np.array([np.interp(vertical_coordinates, [0, *ROW_MARKS, HEIGHT - 1], [0, *track, HEIGHT - 1])
                       for track in tracks]).T
    map_y = np.float32([np.interp(horizontal_coordinates, anchors, stripe) for stripe in mapped])
    map_x = np.broadcast_to(horizontal_coordinates, map_y.shape).copy()
    return cv2.remap(warped, map_x, map_y, cv2.INTER_CUBIC)


def straighten_columns(warped, lighting=None):
    ink = cv2.dilate(binary(warped, lighting), rect_kernel(5, 1))
    vertical = cv2.morphologyEx(ink, cv2.MORPH_OPEN, rect_kernel(1, 49))
    anchors, tracks = [], []
    for center in (193, 260, 326, 393, 460, 515):
        profile = vertical[center - 28:center + 28].mean(axis=0) / 255
        track = partial_marks(profile, COLUMN_MARKS, 43, .40, 7)
        if track is None:
            continue
        left = int(profile[:65].argmax())
        right = WIDTH - 65 + int(profile[-65:].argmax())
        anchors.append(center)
        tracks.append([left if profile[left] >= .40 else 0, *track, right if profile[right] >= .40 else WIDTH - 1])
    if len(tracks) < 4 or anchors[-1] - anchors[0] < 190:
        return warped
    reference = [0, *COLUMN_MARKS, WIDTH - 1]
    horizontal_coordinates = np.arange(WIDTH, dtype=np.float32)
    vertical_coordinates = np.arange(HEIGHT, dtype=np.float32)
    maps = [np.interp(horizontal_coordinates, reference, track) for track in tracks]
    map_x = np.float32([np.interp(vertical_coordinates, [0, *anchors, HEIGHT - 1], [index, *stripe, index])
                        for index, stripe in enumerate(np.array(maps).T)]).T.copy()
    map_y = np.broadcast_to(vertical_coordinates[:, None], map_x.shape).copy()
    return cv2.remap(warped, map_x, map_y, cv2.INTER_CUBIC)


def align_grid_lines(gray, references, span, *, radius, start_radius, max_step):
    ink = cv2.dilate(binary(gray, cv2.ADAPTIVE_THRESH_MEAN_C), rect_kernel(1, 3))
    height, width = ink.shape
    anchors = np.arange(*span, 10)
    # 只在轨迹实际采样的列上统计墨迹。各方向的线段均为每列一个像素，共 39 个。
    ink = cv2.copyMakeBorder(ink // 255, 19, 19, 19, 19, cv2.BORDER_REFLECT_101)
    counts = np.zeros((height, anchors.size), dtype=np.uint8)
    for rise in (-10, -7, -4, -2, 0, 2, 4, 7, 10):
        line = np.zeros((39, 39), dtype=np.uint8)
        cv2.line(line, (0, 19 - rise), (38, 19 + rise), 1, 1)
        hits = np.zeros_like(counts)
        for x, y in enumerate(line.argmax(axis=0)):
            hits += ink[y:y+height, span[0]+x:span[1]+x:10]
        np.maximum(counts, hits, out=counts)
    evidence = counts.astype(np.float32) / 39

    offsets = np.arange(-radius, radius + 1)
    steps = np.arange(offsets.size)
    # 相邻采样点间的位移不超过 max_step，只比较可达的前一位置。
    shifts = np.arange(-max_step, max_step + 1)
    nearby = np.clip(steps[:, None] + shifts, 0, steps.size - 1)
    transition = np.abs(shifts) * .017
    tracks = []
    for index, reference in enumerate(references):
        positions = reference + offsets
        signal = evidence[np.clip(positions, 0, height - 1)].T
        strength = signal ** 2 - np.abs(offsets) * .001
        if tracks:
            spacing = reference - references[index - 1]
            separation = positions[None, :] - tracks[-1][:, None]
            strength[(separation < spacing * .55) | (separation > spacing * 1.50)] = -1000.
        scores = np.where(np.abs(offsets) <= start_radius, strength[0] - np.abs(offsets) * .004, -1000.)
        parents = []
        for samples in strength[1:]:
            candidates = scores[nearby] - transition
            choice = candidates.argmax(axis=1)
            parents.append(nearby[steps, choice])
            scores = candidates[steps, choice] + samples

        route = [int(scores.argmax())]
        for previous in reversed(parents):
            route.append(previous[route[-1]])
        route.reverse()
        if scores.max() < 0 or np.mean(signal[np.arange(anchors.size), route] > .53) < .60:
            return None
        tracks.append(positions[route])

    if np.diff(tracks, axis=0).min() < np.diff(references).min() * .5:
        return None
    # 沿每条格线分别校正，保留折痕两侧的局部变化。
    rows = np.arange(height)
    columns = np.arange(width, dtype=np.float32)
    stripes = [np.interp(rows, [0, *references, height - 1], [0, *track, height - 1])
               for track in np.array(tracks).T]
    map_y = np.float32([np.interp(columns, anchors, stripe) for stripe in np.array(stripes).T])
    map_x = np.broadcast_to(columns, map_y.shape).copy()
    return cv2.remap(gray, map_x, map_y, cv2.INTER_CUBIC)


def align_folded_grid(warped):
    # 前两条表头线不参与切格，参赛者手写姓名可能盖住这些线。
    leveled = align_grid_lines(warped, ROW_MARKS[2:], (30, WIDTH - 30), radius=79, start_radius=28, max_step=8)
    if leveled is None:
        return None
    aligned = align_grid_lines(leveled.T, COLUMN_MARKS, (175, 548), radius=68, start_radius=52, max_step=6)
    if aligned is None:
        return None
    aligned = np.ascontiguousarray(aligned.T)
    if not has_merged_totals(binary(aligned), ROW_MARKS[-2], ROW_MARKS[-1], COLUMN_MARKS, aligned=True):
        return None
    return aligned


def locate_marked_grid(gray, corners):
    try:
        points = np.asarray(corners, dtype=np.float32)
    except (TypeError, ValueError, OverflowError):
        points = None
    if (points is None or points.shape != (4, 2) or not np.isfinite(points).all()
            or np.any(points < 0) or np.any(points > 1) or not cv2.isContourConvex(points)
            or cv2.contourArea(points, oriented=True) < .07):
        raise GridNotFound('请按纸表正方向，依次点外框的左上、右上、右下、左下四个角。')
    source = points * np.float32([gray.shape[1] - 1, gray.shape[0] - 1])
    target = np.float32([[0, 0], [WIDTH - 1, 0], [WIDTH - 1, HEIGHT - 1], [0, HEIGHT - 1]])
    matrix = cv2.getPerspectiveTransform(source, target)
    warped = cv2.warpPerspective(gray, matrix, (WIDTH, HEIGHT))
    grid = read_grid(warped)
    if grid is None:
        corrected = align_folded_grid(warped)
        if corrected is not None:
            warped = corrected
            grid = list(ROW_MARKS), [*COLUMN_MARKS, WIDTH - 1]
    if grid is None:
        raise GridNotFound('标记范围内没有找到完整计分格线，请重新点在整张表的外框四角。')
    header_offset = np.float64([[1, 0, 0], [0, 1, HEADER_MARGIN], [0, 0, 1]])
    header = cv2.warpPerspective(gray, header_offset @ matrix, (WIDTH, HEADER_HEIGHT), borderValue=255)
    return warped, *grid, header


def outline_quads(points, outline_area, image_size, trace):
    if len(points) == 4:
        proposals = [points]
    elif trace and 4 < len(points) <= 6:
        # 签字可能与表框相连并伸出，保留主体的四角供内格线复核。
        proposals = [points[list(indices)] for indices in combinations(range(len(points)), 4)]
    else:
        return []
    ranked = []
    for quad in proposals:
        area = cv2.contourArea(quad)
        if not cv2.isContourConvex(quad) or abs(area - outline_area) > outline_area * .14:
            continue
        at_edge = np.any((quad < 2) | (quad > image_size - 3), axis=1)
        if at_edge.sum() > (1 if trace else 0):
            continue
        ranked.append((int(at_edge.sum()), -area, quad))
    ranked.sort(key=lambda item: item[:2])
    return [quad for _, _, quad in ranked[:4]]


def locate_grid_pass(gray, edges, lighting, bridge=5, allow_gaps=False, flatten=False, fallback=None, trace=False):
    ink = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, rect_kernel(bridge, bridge))
    contours, _ = cv2.findContours(ink, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    target = np.float32([[0, 0], [WIDTH - 1, 0], [WIDTH - 1, HEIGHT - 1], [0, HEIGHT - 1]])
    image_area = gray.shape[0] * gray.shape[1]
    checked_quads = set()
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:16]:
        area = cv2.contourArea(contour)
        outlines = (contour, cv2.convexHull(contour)) if bridge > 5 and area > .035 * image_area else (contour,)
        for outline in outlines:
            outline_area = cv2.contourArea(outline)
            if not .09 * image_area < outline_area < .96 * image_area:
                continue
            perimeter = cv2.arcLength(outline, True)
            for epsilon in (.012, .022, .034):
                points = cv2.approxPolyDP(outline, epsilon * perimeter, True).reshape(-1, 2)
                quads = outline_quads(points, outline_area, np.array(gray.shape[::-1]), trace)
                for quad in quads:
                    center = quad.mean(axis=0)
                    order = np.argsort(np.arctan2(quad[:, 1] - center[1], quad[:, 0] - center[0]))
                    quad = np.float32(quad[order])
                    if np.linalg.norm(quad - np.roll(quad, 1, axis=0), axis=1).min() < (120 if bridge > 5 else 180):
                        continue
                    quad_key = quad.tobytes()
                    if quad_key in checked_quads:
                        continue
                    checked_quads.add(quad_key)
                    for rotation in range(4):
                        matrix = cv2.getPerspectiveTransform(np.roll(quad, rotation, axis=0), target)
                        warped = cv2.warpPerspective(gray, matrix, (WIDTH, HEIGHT))
                        if trace:
                            warped = align_folded_grid(warped)
                            if warped is None:
                                continue
                            grid = (list(ROW_MARKS), [*COLUMN_MARKS, WIDTH - 1])
                        else:
                            if flatten:
                                warped = flatten_rows(warped, lighting)
                                if warped is None:
                                    continue
                                warped = straighten_columns(warped, lighting)
                            mask = binary(warped, lighting)
                            grid = grid_from_ink(mask, allow_gaps, wide_columns=flatten)
                        try_partial = grid is None and fallback is not None and not fallback
                        partial = grid_from_ink(mask, allow_gaps=True) if try_partial else None
                        if grid is not None or partial is not None:
                            translation = np.float64([[1, 0, 0], [0, 1, HEADER_MARGIN], [0, 0, 1]])
                            header = cv2.warpPerspective(gray, translation @ matrix, (WIDTH, HEADER_HEIGHT), borderValue=255)
                            if grid is not None:
                                return warped, *grid, header
                            fallback.append((warped, *partial, header))
                if quads and not trace:
                    break
    return None


def locate_grid(gray, corners=None):
    if corners is not None:
        return locate_marked_grid(gray, corners)
    cleaned = []
    for lighting in (None, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.ADAPTIVE_THRESH_MEAN_C):
        edges = binary(gray, lighting)
        result = locate_grid_pass(gray, edges, lighting)
        if result is not None:
            return result
        cleaned.append((edges, lighting))
    bridge = max(9, round(min(gray.shape) * .012) | 1)
    fallback = []
    for edges, lighting in cleaned:
        result = locate_grid_pass(gray, edges, lighting, bridge, fallback=fallback)
        if result is not None:
            return result
    if fallback:
        warped, _, _, header = fallback[0]
        aligned = align_folded_grid(warped)
        if aligned is not None:
            return aligned, list(ROW_MARKS), [*COLUMN_MARKS, WIDTH - 1], header
        return fallback[0]
    for gap in (5, bridge):
        for edges, lighting in cleaned:
            result = locate_grid_pass(gray, edges, lighting, gap, allow_gaps=True, flatten=True)
            if result is not None:
                return result
    for edges, lighting in cleaned:
        result = locate_grid_pass(gray, edges, lighting, bridge, trace=True)
        if result is not None:
            return result
    raise GridNotFound('没定位到计分区。请让四角都入镜；有手影可稍斜拍。')


def hand_ink(crop, faint=False, trim_horizontal_edge=False):
    if not crop.size:
        return None
    size = 13 if faint else 21
    background = cv2.morphologyEx(crop, cv2.MORPH_CLOSE, rect_kernel(size, size))
    clean = cv2.divide(crop, np.maximum(background, 1), scale=255)
    _, ink = cv2.threshold(clean, 226 if faint else 202, 255, cv2.THRESH_BINARY_INV)
    count, _, stats, _ = cv2.connectedComponentsWithStats(ink)
    retained = []
    height, width = crop.shape
    for index in range(1, count):
        left, top, span, depth, area = stats[index]
        if area < (6 if faint else 8) or (span > width * .72 and depth < 5) or (depth > height * .8 and span < 5):
            continue
        if left <= 1 or left + span >= width - 1:
            continue
        if trim_horizontal_edge and depth <= 3 and (span >= 8 or span >= 2 * depth + 2) and (top <= 1 or top + depth >= height - 1):
            continue
        retained.append((left, top, left + span, top + depth, area))
    if not retained or sum(component[4] for component in retained) < (14 if faint else 20):
        return None
    left = min(component[0] for component in retained)
    top = min(component[1] for component in retained)
    right = max(component[2] for component in retained)
    bottom = max(component[3] for component in retained)
    snug = clean[max(0, top - 2):bottom + 2, max(0, left - 2):right + 2]
    if faint:
        snug = np.clip((snug.astype(np.int16) - 232) * 2 + 255, 0, 255).astype(np.uint8)
    padded = cv2.copyMakeBorder(snug, 4, 4, 6, 6, cv2.BORDER_CONSTANT, value=255)
    return cv2.cvtColor(padded, cv2.COLOR_GRAY2BGR)


def cell_value(text, penalty=False):
    number = unicodedata.normalize('NFKC', text).translate(str.maketrans({'−': '-', '–': '-', '—': '-'})).strip()
    number = re.sub(r'^([+-])\s+', r'\1', number)
    if penalty and re.fullmatch(r'[+-]?[0-9]{1,4}\.[0-9]{1,2}', number):
        return float(number)
    return int(number) if re.fullmatch(r'[+-]?[0-9]{1,4}', number) else None


def header_bounds(ink, center, start, end):
    profile = ink[start:end, center - 25:center + 25].mean(axis=1) / 255
    if not profile.size:
        return None
    strong = np.flatnonzero(profile >= max(.58, profile.max() * .75))
    if not strong.size:
        return None
    first_run = np.split(strong, np.flatnonzero(np.diff(strong) > 2) + 1)[0]
    return start + int(first_run[len(first_run) // 2])


def read_header(header):
    ink = cv2.dilate(binary(header), rect_kernel(1, 3))
    horizontal = cv2.morphologyEx(ink, cv2.MORPH_OPEN, rect_kernel(23, 1))
    fields, crops, slots = [], [], []
    code_edges = zip(COLUMN_MARKS[1::2], (*COLUMN_MARKS[2::2], WIDTH - 1))
    code_centers = [(left + right) // 2 for left, right in code_edges]
    centers = (972, 1286, *code_centers)
    for index, center in enumerate(centers):
        is_code = index >= 2
        line = header_bounds(horizontal, center, HEADER_MARGIN - 43, HEADER_MARGIN + 50)
        field = {'value': None, 'confidence': 0, 'ink': False, 'box': None}
        fields.append(field)
        if line is None:
            continue
        if is_code:
            left, right = center - 53, center + 53
            base = header_bounds(horizontal, center, line + 31, min(line + 67, HEADER_HEIGHT))
            if base is None:
                continue
            top, bottom = line + 5, base - 4
        else:
            left, right = center - 34, center + 34
            top, bottom = line - 55, line - 3
        field['box'] = [left, top, right - left, bottom - top]
        variants = ((False, bottom), (True, bottom)) if is_code else ((False, bottom), (True, bottom), (True, bottom + 1))
        for faint, crop_bottom in variants:
            pixels = header[top:crop_bottom, left:right]
            crop = hand_ink(pixels, faint=faint, trim_horizontal_edge=True)
            if crop is not None:
                field['ink'] = True
                crops.append(crop)
                slots.append(index)
    if crops:
        with INFERENCE_LOCK:
            readings = recognize(crops)
        for index, field in enumerate(fields):
            candidates = []
            for slot, (text, confidence) in zip(slots, readings):
                if slot != index:
                    continue
                text = unicodedata.normalize('NFKC', text).strip()
                if not re.fullmatch(r'[0-9]{1,24}' if index >= 2 else r'[0-9]{1,4}', text):
                    continue
                value = text if index >= 2 else int(text)
                if value != 0 and confidence >= .48:
                    candidates.append((value, confidence))
            if candidates and len({value for value, _ in candidates}) == 1:
                value, confidence = max(candidates, key=lambda item: item[1])
                if (confidence >= (.82 if index >= 2 else .65)
                        or (index < 2 and len(candidates) >= 2 and confidence >= .57)):
                    field.update(value=value, confidence=round(float(confidence), 3))
    return {'round': fields[0], 'table': fields[1], 'playerCodes': fields[2:]}


def read_numbers(crops, penalty=False, alternate_crops=None):
    if not crops:
        return
    with INFERENCE_LOCK:
        readings = recognize(crops)
        candidates = [[(cell_value(text, penalty), confidence)] for text, confidence in readings]
        if alternate_crops:
            alternates = [(index, crop) for index, crop in enumerate(alternate_crops) if crop is not None]
            if alternates:
                for (index, _), (text, confidence) in zip(alternates, recognize([crop for _, crop in alternates])):
                    candidates[index].append((cell_value(text, penalty), confidence))
        retry_slots, retry_images = [], []
        for index, crop in enumerate(crops):
            if any(value is not None and certainty >= .76 for value, certainty in candidates[index]):
                continue
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            _, monochrome = cv2.threshold(gray, 216, 255, cv2.THRESH_BINARY)
            retry_slots.extend([index, index])
            retry_images.extend((cv2.resize(crop, None, fx=.8, fy=1), cv2.cvtColor(monochrome, cv2.COLOR_GRAY2BGR)))
        for index, (text, confidence) in zip(retry_slots, recognize(retry_images)):
            candidates[index].append((cell_value(text, penalty), confidence))
    for readings in candidates:
        valid = [(value, confidence) for value, confidence in readings if value is not None and confidence >= .38]
        if not valid:
            yield None, 0
            continue
        value, confidence = max(valid, key=lambda item: item[1] + .08 * sum(
            number == item[0] and certainty >= .55 for number, certainty in valid))
        if len({number for number, certainty in valid if certainty >= .42}) > 1:
            confidence = min(confidence, .6)
        if readings[0][0] != value:
            confidence = min(confidence, .65)
        yield value, round(float(confidence), 3)


def scan_penalties(warped, columns):
    grid = read_penalty_grid(warped, columns)
    if grid is None:
        return None
    penalties, slots, crops, alternates = [], [], [], []
    for boxes in grid:
        group = []
        for left, right, top, bottom in boxes:
            pixels = warped[top + 5:bottom - 5, left:right]
            crop = hand_ink(pixels, trim_horizontal_edge=True)
            alternate = hand_ink(pixels, faint=True, trim_horizontal_edge=True) if crop is not None else None
            cell = {'value': None, 'confidence': 0, 'box': [left, top, right - left, bottom - top],
                    'ink': crop is not None}
            if crop is not None:
                slots.append(cell)
                crops.append(crop)
                alternates.append(alternate)
            group.append(cell)
        penalties.append(group)
    for cell, (value, confidence) in zip(slots, read_numbers(crops, penalty=True, alternate_crops=alternates)):
        cell.update(value=value, confidence=confidence)
    return penalties


def sum_readings(values):
    return None if None in values else sum(values)


def normalized_cell(pixels):
    background = cv2.morphologyEx(pixels, cv2.MORPH_CLOSE, rect_kernel(17, 17))
    return cv2.divide(pixels, np.maximum(background, 1), scale=255)


def first_cumulative_blank(warped, box):
    """只判定首副累计格，滤去印刷网点、格线和相邻行擦边的笔迹。"""
    x, y, w, h = box
    pixels = warped[y+3:y+h-3, x+4:x+w-4]
    if min(pixels.shape) < 10:
        return False
    smooth = cv2.GaussianBlur(pixels, (5, 5), 1)
    background = cv2.morphologyEx(smooth, cv2.MORPH_CLOSE, rect_kernel(19, 19))
    contrast = cv2.subtract(background, smooth)
    _, mask = cv2.threshold(contrast, 18, 255, cv2.THRESH_BINARY)
    _, _, components, _ = cv2.connectedComponentsWithStats(mask)
    height, width = pixels.shape
    for left, top, span, depth, area in components[1:]:
        if area < 12 or span <= 1 or depth <= 2 or (span > width * .76 and span > 6 * depth):
            continue
        if (left < 2 or left + span > width - 2) and span < 5:
            continue
        if (top < 5 or top + depth >= height - 5) and depth <= max(5, height * .22):
            continue
        if contrast[top:top+depth, left:left+span].max() >= 26:
            return False
    return True


def has_minus_stroke(pixels):
    ink = cv2.threshold(normalized_cell(pixels), 215, 255, cv2.THRESH_BINARY_INV)[1]
    count, _, stats, centers = cv2.connectedComponentsWithStats(ink)
    height, width = pixels.shape
    components = [(stats[index], centers[index]) for index in range(1, count)
                  if stats[index, 4] >= 12 and stats[index, 0] > 2
                  and stats[index, 0] + stats[index, 2] < width - 2
                  and not (stats[index, 2] < 8 and stats[index, 3] > height * .85)]
    for (left, top, span, depth, _), (_, center_y) in components:
        if not 8 <= span <= width * .28 or depth > min(height * .38, span * .58) or top < 2 or top + depth > height - 2:
            continue
        if any(4 <= digit_left - left - span <= height * .50 and digit_depth >= height * .32
               and digit_top - 2 <= center_y <= digit_top + digit_depth + 2
               for (digit_left, digit_top, _, digit_depth, _), _ in components):
            return True
    if not components:
        return False
    left = min(box[0] for box, _ in components)
    right = max(box[0] + box[2] for box, _ in components)
    top = min(box[1] for box, _ in components)
    bottom = max(box[1] + box[3] for box, _ in components)
    lines = cv2.HoughLinesP(ink, 1, np.pi / 180, 9, minLineLength=11, maxLineGap=2)
    for start_x, start_y, end_x, end_y in lines.reshape(-1, 4) if lines is not None else ():
        if start_x > end_x:
            start_x, start_y, end_x, end_y = end_x, end_y, start_x, start_y
        length = end_x - start_x
        if not left - 2 <= start_x <= left + 6 or length < max(11, (right - left) * .34) or abs(end_y - start_y) > length * .45:
            continue
        if end_x > left + .61 * (right - left) or not top + .15 * (bottom - top) < start_y < bottom - .13 * (bottom - top):
            continue
        crossing = False
        for fraction in (.24, .40, .56, .72):
            center_x = round(start_x + length * fraction)
            center_y = round(start_y + (end_y - start_y) * fraction)
            if not 6 <= center_y < height - 7:
                crossing = True
                break
            above = ink[center_y - 6:center_y - 3, center_x - 2:center_x + 3]
            below = ink[center_y + 4:center_y + 7, center_x - 2:center_x + 3]
            if np.count_nonzero(above) >= 4 and np.count_nonzero(below) >= 4:
                crossing = True
                break
        if not crossing:
            return True
    return False


def retry_score_cells(numbers, warped):
    values = [[cell['value'] for cell in group] for group in numbers]
    total_row = len(values) - 1
    slots, variants = [], []
    for hand, group in enumerate(numbers):
        for column, cell in enumerate(group):
            if cell.get('blankFirstCumulative'):
                continue
            value = values[hand][column]
            if hand == total_row:
                expected = [sum_readings([row[column * 2] for row in values[:total_row]]), values[hand - 1][column * 2 + 1]]
                peers = sum_readings([number for seat, number in enumerate(values[hand]) if seat != column])
                expected.append(None if peers is None else -peers)
            else:
                running_column = column | 1
                cumulative = column == running_column
                peers = sum_readings([values[hand][other] for other in range(column % 2, 8, 2) if other != column])
                previous = values[hand - 1][running_column] if hand else 0
                running = values[hand][running_column]
                expected = [None if peers is None else -peers]
                if cumulative:
                    expected.extend((sum_readings([previous, values[hand][column - 1]]),
                                     sum_readings([row[column - 1] for row in values[:hand + 1]])))
                    if hand + 1 == total_row:
                        expected.append(values[total_row][column // 2])
                    else:
                        next_score, next_running = values[hand + 1][column - 1:column + 1]
                        expected.append(None if next_score is None or next_running is None else next_running - next_score)
                else:
                    expected.append(None if previous is None or running is None else running - previous)
            references = [item for item in expected if item is not None]
            consensus = {item for item in references if references.count(item) >= 2}
            if value is not None and (len(consensus) != 1 or value in consensus):
                continue
            left, top, width, height = cell['box']
            margin = max(5, height // 7)
            pixels = warped[top + margin:top + height - margin, left + 5:left + width - 5]
            clean = normalized_cell(pixels)
            broad_pixels = warped[top + 3:top + height - 3, left + 5:left + width - 5]
            wider = normalized_cell(broad_pixels)
            shallow = normalized_cell(warped[top + 4:top + height - 4, left + 5:left + width - 5])
            inset = min(12, height // 4)
            narrow = normalized_cell(warped[top + inset:top + height - inset, left + 5:left + width - 5])
            has_minus = any(item < 0 for item in consensus) and has_minus_stroke(broad_pixels)
            slot = (cell, consensus or set(references), bool(consensus), has_minus)
            center = clean.shape[1] // 2
            variants_for_cell = ((clean, 0, 1, 30), (clean, 15, 1, 30), (wider, 15, 1, 30), (wider, 0, 1, 30),
                                 (shallow, 10, 1, 30), (shallow, 10, 1.22, 30), (clean, 10, .78, 30),
                                 (wider, 0, .72, 40), (wider, 0, 1.13, 40), (wider, 0, 1.38, 40),
                                 (clean, 0, .72, 40), (clean, 10, .72, 40), (narrow, 0, .90, 40), (narrow, 10, 1.13, 40))
            for stage, offset, scale, half_width in variants_for_cell:
                start, end = max(0, center - half_width + offset), center + half_width + offset
                strip = stage[:, start:end]
                padded = cv2.copyMakeBorder(strip, 4, 4, 5, 5, cv2.BORDER_CONSTANT, value=255)
                if scale != 1:
                    padded = cv2.resize(padded, None, fx=scale, fy=1)
                variants.append(cv2.cvtColor(padded, cv2.COLOR_GRAY2BGR))
                slots.append(slot)
            tight = hand_ink(pixels, faint=True)
            if tight is not None:
                variants.append(tight)
                slots.append(slot)
    if not variants:
        return
    with INFERENCE_LOCK:
        readings = recognize(variants, numeric_fallback=True)
    selected = {}
    for (cell, references, consensus, has_minus), (original, numeric) in zip(slots, readings):
        for (text, confidence), threshold in ((original, .38), (numeric, .23 if consensus else .76)):
            number = cell_value(text)
            if number is None or confidence < threshold:
                continue
            if has_minus and number > 0 and number not in references and -number in references and confidence >= .38:
                number, confidence = -number, min(confidence, .65)
            if (references and number not in references) or (not references and confidence < .76):
                continue
            previous = selected.get(id(cell))
            if previous is None or confidence > previous[2]:
                selected[id(cell)] = cell, number, confidence
    for cell, number, confidence in selected.values():
        cell.update(value=number, confidence=round(min(float(confidence), .7), 3))


def read_quality(hands, cumulative, totals):
    scores = [[cell['value'] for cell in row] for row in hands]
    running = [[cell['value'] for cell in row] for row in cumulative]
    paper = [cell['value'] for cell in totals]
    unread = sum(cell['value'] is None and not cell.get('blankFirstCumulative', False)
                 for row in [*hands, *cumulative, totals] for cell in row)
    conflicts = sum(sum_readings(row) not in (0, None) for row in [*scores, *running, paper])
    for seat, total in enumerate(paper):
        previous = 0
        for hand, row in enumerate(scores):
            current = running[hand][seat]
            expected = sum_readings([previous, row[seat]])
            if current is not None and expected is not None and current != expected:
                conflicts += 1
            previous = row[seat] if cumulative[hand][seat].get('blankFirstCumulative') else current
        if total is not None and scores:
            expected = sum_readings([row[seat] for row in scores])
            if expected is not None and total != expected:
                conflicts += 1
            if previous is not None and total != previous:
                conflicts += 1
    confidence = sum(cell['confidence'] for row in [*hands, *cumulative, totals] for cell in row)
    return {'unread': unread, 'conflicts': conflicts, 'confidence': round(confidence, 2)}


def read_scores(warped, rows, columns, previous=None, *, tentative=False):
    numbers, hand_numbers = [], []
    crops = []
    alternate_crops = []
    slots = []
    row_indices = (range(MAX_HANDS) if previous is None else
                   [number - 1 for number in previous.get('handNumbers', range(1, len(previous['hands']) + 1))])
    for index, row_index in enumerate((*row_indices, MAX_HANDS)):
        is_total = row_index == MAX_HANDS
        group = []
        for seat in range(4):
            for offset in range(1 if is_total else 2):
                column = seat * 2 + offset
                left = columns[column]
                right = columns[column + (2 if is_total else 1)]
                top, bottom = rows[2 + row_index:4 + row_index]
                rect = [left, top, right - left, bottom - top]
                if previous is None:
                    cell = {'value': None, 'confidence': 0, 'box': rect}
                else:
                    prior = (previous['totals'][seat] if is_total else
                             previous['cumulative' if offset else 'hands'][index][seat])
                    cell = {**prior, 'box': rect}
                group.append(cell)
                if row_index == 0 and offset == 1 and previous is None and first_cumulative_blank(warped, rect):
                    cell.update(ink=False, blankFirstCumulative=True)
                    continue
                if previous is not None:
                    continue
                pixels = warped[top + 4:bottom - 4, left + 9:right - 9]
                crop = hand_ink(pixels, trim_horizontal_edge=True)
                alternate = hand_ink(warped[top + 4:bottom - 4, left + 5:right - 5], faint=True, trim_horizontal_edge=True)
                if crop is not None or alternate is not None:
                    cell['ink'] = True
                    crops.append(crop if crop is not None else alternate)
                    alternate_crops.append(alternate if crop is not None else None)
                    slots.append(cell)
        if is_total or previous is not None or any(cell.get('ink') for cell in group):
            numbers.append(group)
            if not is_total:
                hand_numbers.append(row_index + 1)
    for cell, (value, confidence) in zip(slots, read_numbers(crops, alternate_crops=alternate_crops)):
        cell.update(value=value, confidence=confidence)
    score_rows = numbers[:-1]
    hands = [group[::2] for group in score_rows]
    cumulative = [group[1::2] for group in score_rows]
    totals = numbers[-1]
    quality = read_quality(hands, cumulative, totals)
    if (hand_numbers and (previous is not None or sum(cell['value'] is not None for cell in slots) >= 8)
            and (not tentative or quality['unread'] < 16)):
        retry_score_cells(numbers, warped)
        quality = read_quality(hands, cumulative, totals)
    return {'hands': hands, 'handNumbers': hand_numbers, 'cumulative': cumulative, 'totals': totals,
            'quality': quality}


def score_read_cost(quality):
    return 8 * quality['unread'] + 2 * quality['conflicts'], -quality['confidence']


def reconcile_scores(result, reread):
    keys = ('hands', 'cumulative', 'totals')
    sources = [cell for key in keys for row in (reread[key] if key != 'totals' else [reread[key]]) for cell in row]
    targets = [cell for key in keys for row in (result[key] if key != 'totals' else [result[key]]) for cell in row]
    for _ in range(2):
        changed = False
        for cell, candidate in zip(targets, sources):
            cost = score_read_cost(result['quality'])[0]
            if not cost:
                return
            if cell.get('blankFirstCumulative') or candidate['value'] is None or candidate['value'] == cell['value'] or candidate['confidence'] < .38:
                continue
            old_value, old_confidence = cell['value'], cell['confidence']
            cell.update(value=candidate['value'], confidence=min(candidate['confidence'], .70))
            quality = read_quality(result['hands'], result['cumulative'], result['totals'])
            if score_read_cost(quality)[0] < cost:
                result['quality'] = quality
                changed = True
            else:
                cell.update(value=old_value, confidence=old_confidence)
        if not changed:
            return


def score_detail_crops(warped, box, summary=False, extended=False):
    left, top, width, height = box
    margin = 18 if summary else 10
    x_start = left if summary else max(0, left - 10)
    x_end = left + width + (0 if summary else 10)
    pixels = warped[top - margin:top + height + margin, x_start:x_end]
    clean = normalized_cell(cv2.medianBlur(pixels, 3))
    ink = cv2.threshold(clean, 224, 255, cv2.THRESH_BINARY_INV)[1]
    horizontal = cv2.morphologyEx(ink, cv2.MORPH_OPEN, rect_kernel(round(width * (.30 if summary else .35)) | 1, 1))
    vertical = cv2.morphologyEx(ink, cv2.MORPH_OPEN, rect_kernel(1, 9 if summary else 7))
    # 清除格线附近的长横线，保留穿过格线的手写竖笔。
    horizontal[:margin - 4] = 0
    horizontal[margin + 5:margin + height - 4] = 0
    horizontal[margin + height + 5:] = 0
    clean[(horizontal > 0) & (vertical == 0)] = 255
    offset = left - x_start
    if extended:
        # 改写的数字可能贴住左侧边线。去掉长边线，保留横跨边线的笔画。
        border = cv2.morphologyEx(ink, cv2.MORPH_OPEN, rect_kernel(1, 25))
        crossing = cv2.morphologyEx(ink, cv2.MORPH_OPEN, rect_kernel(9, 1))
        edge = slice(max(0, offset - 5), offset + 6)
        edge_pixels = clean[:, edge]
        edge_pixels[(border[:, edge] > 0) & (crossing[:, edge] == 0)] = 255
    monochrome = cv2.threshold(clean, 216 if summary else 212, 255, cv2.THRESH_BINARY)[1]
    windows = (((.18, .64), (.27, .66), (.31, .58), (.33, .62), (.33, .72), (.43, .75)) if summary else
               ((.02, .62), (.10, .72), (.19, .84), (.27, .72), (.27, .84), (.34, .84), (.52, .84), (.52, .93)))
    if extended:
        windows += ((-.05, .44), (-.03, .55), (0, .65))
    vertical_window = ((-6, 5), (-6, 7), (0, 3), (10, -3)) if summary else ((0, 5), (6, 4), (9, 2), (0, 8))
    for start, end in windows:
        x1, x2 = max(0, offset + round(start * width)), offset + round(end * width)
        for inset, extension in vertical_window:
            for contrast in (clean, monochrome) if summary or start < .20 else (clean,):
                pixels = contrast[margin + inset:margin + height + extension, x1:x2]
                padded = cv2.copyMakeBorder(pixels, 5, 5, 6, 6, cv2.BORDER_CONSTANT, value=255)
                yield cv2.cvtColor(padded, cv2.COLOR_GRAY2BGR)


def varied_score_crops(crop):
    height, width = crop.shape[:2]
    shear = -.20
    deskew = np.float32([[1, shear, -shear * (height - 1) / 2], [0, 1, 0]])
    yield cv2.warpAffine(crop, deskew, (width, height), flags=cv2.INTER_CUBIC, borderValue=(255, 255, 255))
    yield cv2.resize(crop, None, fx=1.20, fy=1, interpolation=cv2.INTER_CUBIC)
    yield cv2.dilate(crop, rect_kernel(2, 2))
    yield cv2.convertScaleAbs(crop, alpha=1.16, beta=-17)


def score_edge_crops(warped, box):
    left, top, width, height = box
    margin = min(left, 17)
    pixels = warped[top - 8:top + height + 9, left - margin:left + width + 7]
    clean = normalized_cell(cv2.medianBlur(pixels, 3))
    ink = cv2.threshold(clean, 224, 255, cv2.THRESH_BINARY_INV)[1]
    horizontal = cv2.morphologyEx(ink, cv2.MORPH_OPEN, rect_kernel(round(width * .32) | 1, 1))
    horizontal[13:-13] = 0
    vertical = cv2.morphologyEx(ink, cv2.MORPH_OPEN, rect_kernel(1, 26))
    crossing = cv2.morphologyEx(ink, cv2.MORPH_OPEN, rect_kernel(8, 1))
    vertical[:, :max(0, margin - 8)] = 0
    vertical[:, margin + 7:] = 0
    # 保留贴着左框写的更正笔画，裁掉同格右侧可能被划掉的旧数。
    clean[(horizontal > 0) | ((vertical > 0) & (crossing == 0))] = 255
    for left_offset in (-3, 1):
        for fraction in (.28, .31, .34):
            for inset, extension in ((7, 2), (4, 7)):
                strip = clean[8 + inset:8 + height + extension, max(0, margin + left_offset):margin + round(width * fraction)]
                padded = cv2.copyMakeBorder(strip, 5, 5, 6, 6, cv2.BORDER_CONSTANT, value=255)
                yield cv2.cvtColor(padded, cv2.COLOR_GRAY2BGR)


def score_candidates(warped, cells, summary=False, *, peer_expectations=None, read_left_edge=False):
    slots, crops = [], []
    readings = [{} for _ in cells]
    repeated = [{} for _ in cells]
    margin = 18 if summary else 10
    for index, cell in enumerate(cells):
        _, top, width, height = cell['box']
        if width < 65 or height < 30 or top < margin or top + height + margin > warped.shape[0]:
            continue
        for region, crop in enumerate(score_detail_crops(warped, cell['box'], summary, extended=peer_expectations is not None)):
            variants = (crop,) if peer_expectations is None else (crop, *varied_score_crops(crop))
            crops.extend(variants)
            slots.extend([(index, region)] * len(variants))
        if read_left_edge:
            edge_crops = list(score_edge_crops(warped, cell['box']))
            crops.extend(edge_crops)
            slots.extend((index, -1) for _ in edge_crops)
    if not crops:
        return readings
    with INFERENCE_LOCK:
        variants = recognize(crops, numeric_fallback=True)
    for (index, region), (direct, restricted) in zip(slots, variants):
        candidates = readings[index]
        for (text, confidence), threshold in ((direct, .72), (restricted, .87)):
            value = cell_value(text)
            if value is not None and confidence >= threshold:
                candidates[value] = max(candidates.get(value, 0), float(confidence))
        if peer_expectations is not None and peer_expectations[index] is not None:
            text, confidence = direct
            if cell_value(text) == peer_expectations[index] and confidence >= .50:
                repeated[index][region] = max(repeated[index].get(region, 0), float(confidence))
    if peer_expectations is not None:
        for expected, candidates, confirmations in zip(peer_expectations, readings, repeated):
            if len(confirmations) >= 2 and max(confirmations.values()) >= .60:
                candidates[expected] = max(candidates.get(expected, 0), max(confirmations.values()))
    return readings


def unique_balanced_scores(row, candidates):
    current = tuple(cell['value'] for cell in row)
    options = []
    for cell, alternatives in zip(row, candidates):
        values = set(alternatives)
        if cell['value'] is not None:
            values.add(cell['value'])
        options.append(values)
    best = None
    min_changes = len(row) + 1
    for values in product(*options):
        if sum(values) != 0:
            continue
        changes = sum(value != original for value, original in zip(values, current))
        if changes == min_changes:
            best = None
        elif changes < min_changes:
            best, min_changes = values, changes
    return best


def reading_confidence(cell, optical):
    return max(cell['confidence'], optical.get(id(cell), {}).get(cell['value'], 0))


def cumulative_references(result, optical=None):
    optical = optical or {}
    running = [0, 0, 0, 0]
    for row, cumulative in zip(result['hands'], result['cumulative']):
        balanced = sum_readings([cell['value'] for cell in row]) == 0
        for seat, (score, recorded) in enumerate(zip(row, cumulative)):
            value = score['value']
            if running[seat] is None or value is None or (not balanced and reading_confidence(score, optical) < .76):
                running[seat] = None
            else:
                running[seat] += value
                yield recorded, running[seat]
    if result['hands']:
        for cell, expected in zip(result['totals'], running):
            if expected is not None:
                yield cell, expected


def apply_balanced_readings(rows, optical):
    pending = []
    for row in rows:
        candidates = [optical.get(id(cell), {}) for cell in row]
        balanced = unique_balanced_scores(row, candidates)
        if balanced is None:
            pending.append(row)
            continue
        for cell, value, alternatives in zip(row, balanced, candidates):
            if value != cell['value']:
                cell.update(value=value, confidence=min(alternatives[value], .70), ink=True)
    return pending


def reread_by_neighboring_totals(result, warped, optical):
    hands = result['hands']
    index = next((number for number, row in enumerate(hands)
                  if sum_readings([cell['value'] for cell in row]) != 0), len(hands))
    if not 0 < index < len(hands) - 1:
        return
    next_hand = hands[index + 1]
    if sum_readings([cell['value'] for cell in next_hand]) != 0:
        return

    previous, current, following = result['cumulative'][index - 1:index + 2]
    checks = []
    for seat, (score, next_score) in enumerate(zip(hands[index], next_hand)):
        if reading_confidence(next_score, optical) < .76 or (score['value'] is None and not optical.get(id(score))):
            continue
        anchors = previous[seat], current[seat], following[seat]
        if not all(cell.get('ink') for cell in anchors):
            continue
        subtotal = sum(row[seat]['value'] for row in hands[:index])
        checks.append((score, subtotal, next_score['value'], anchors))
    cells = [cell for _, _, _, anchors in checks for cell in anchors]
    sources = {}
    for cell, candidates in zip(cells, score_candidates(warped, cells)):
        values = {value for value, confidence in candidates.items() if confidence >= .83}
        if cell['value'] is not None and cell['confidence'] >= .83:
            values.add(cell['value'])
        sources[id(cell)] = values

    suspected = []
    for score, subtotal, next_score, (before, here, after) in checks:
        if subtotal not in sources[id(before)]:
            continue
        supported = sources[id(here)] & {value - next_score for value in sources[id(after)]}
        if len(supported) != 1:
            continue
        expected = next(iter(supported)) - subtotal
        if score['value'] != expected:
            suspected.append((score, expected))
    missing = [cell for cell, expected in suspected if expected not in optical.get(id(cell), {})]
    for cell, candidates in zip(missing, score_candidates(warped, missing)):
        optical.setdefault(id(cell), {}).update(candidates)
    for cell, expected in suspected:
        confidence = optical.get(id(cell), {}).get(expected, 0)
        if confidence >= .72:
            cell.update(value=expected, confidence=.70, ink=True)
        else:
            cell['confidence'] = min(cell['confidence'], .70)


def reread_disputed_scores(result, warped):
    disputed = [row for row in result['hands'] if sum_readings([cell['value'] for cell in row]) != 0]
    cells = [cell for row in disputed for cell in row if cell['confidence'] < .89]
    optical = {id(cell): options for cell, options in zip(cells, score_candidates(warped, cells, read_left_edge=True))}
    pending = apply_balanced_readings(disputed, optical)
    cells, expected = [], []
    for row in pending:
        for cell in row:
            if reading_confidence(cell, optical) >= .86:
                continue
            peers = [peer for peer in row if peer is not cell]
            peer_sum = sum_readings([peer['value'] for peer in peers])
            confidence = [reading_confidence(peer, optical) for peer in peers]
            dependable = min(confidence) >= .60 and sum(item >= .76 for item in confidence) >= 2
            cells.append(cell)
            expected.append(-peer_sum if peer_sum is not None and dependable else None)
    extra = score_candidates(warped, cells, peer_expectations=expected)
    for cell, new_values in zip(cells, extra):
        previous = optical[id(cell)]
        for value, confidence in new_values.items():
            previous[value] = max(previous.get(value, 0), confidence)
    apply_balanced_readings(pending, optical)
    # 有其他座位漏读时，仍可用本座位的三格累计和副分笔迹复核。
    reread_by_neighboring_totals(result, warped, optical)

    # 某一家漏读时，其他家的可靠副分仍可用于复读自己的累计栏。
    disputed = [(cell, expected) for cell, expected in cumulative_references(result, optical)
                if cell.get('ink') and cell['value'] != expected]
    for summary in (False, True):
        pending = [(cell, expected) for cell, expected in disputed if cell['value'] != expected]
        for (cell, expected), candidates in zip(pending, score_candidates(warped, [cell for cell, _ in pending], summary)):
            if expected in candidates:
                cell.update(value=expected, confidence=min(candidates[expected], .70))
    result['quality'] = read_quality(result['hands'], result['cumulative'], result['totals'])


def low_light_view(gray):
    height, width = gray.shape
    center = gray[height // 5:4 * height // 5:12, width // 5:4 * width // 5:12]
    median, upper = np.percentile(center, (50, 90))
    if upper <= 155 or (median <= 105 and upper <= 195):
        return cv2.LUT(gray, LOW_LIGHT_CURVE)
    return None


def scan_view(gray, *, adjusted=False, corners=None):
    warped, rows, columns, header = locate_grid(gray, corners)
    result = read_scores(warped, rows, columns, tentative=adjusted)
    quality = result['quality']
    needs_refinement = not result['handNumbers'] or score_read_cost(quality)[0]
    if needs_refinement and (not adjusted or (result['handNumbers'] and quality['unread'] < 8 and quality['conflicts'] < 12)):
        views = []
        flattened = flatten_rows(warped)
        if flattened is not None:
            for refine in (False, True):
                refined = straighten_columns(flattened) if refine else flattened
                if refine and refined is flattened:
                    continue
                grid = read_grid(refined, allow_gaps=True, wide_columns=True)
                if grid is None:
                    continue
                views.append((refined, *grid))
        for focused in (True, False):
            for refined, row_marks, col_marks in views:
                reread = read_scores(refined, row_marks, col_marks, previous=result if focused else None)
                same_rows = result['handNumbers'] == reread['handNumbers']
                if same_rows:
                    reconcile_scores(result, reread)
                verified_extension = (set(result['handNumbers']) < set(reread['handNumbers'])
                                      and not score_read_cost(reread['quality'])[0])
                if ((verified_extension or (same_rows and score_read_cost(reread['quality']) < score_read_cost(result['quality'])))
                        and read_penalty_grid(refined, col_marks)):
                    warped, columns, result = refined, col_marks, reread
                if result['handNumbers'] and not score_read_cost(result['quality'])[0]:
                    break
            if result['handNumbers'] and not score_read_cost(result['quality'])[0]:
                break
    return result, warped, columns, header


def scan_sheet(contents, *, corners=None):
    gray = decode_image(contents)
    grid_options = {'corners': corners} if corners is not None else {}
    boosted = low_light_view(gray)
    candidate = None
    if boosted is not None:
        try:
            candidate = scan_view(boosted, adjusted=True, **grid_options)
        except ScanError:
            pass
    penalty_preview = None
    if candidate is not None and candidate[0]['handNumbers'] and not score_read_cost(candidate[0]['quality'])[0]:
        result, warped, columns, header = candidate
        penalties = scan_penalties(warped, columns)
        if penalties is None:
            try:
                original_warp, _, original_columns, _ = locate_grid(gray, **grid_options)
            except ScanError:
                pass
            else:
                penalties = scan_penalties(original_warp, original_columns)
                if penalties is not None:
                    penalty_preview = encode_preview(original_warp)
    else:
        try:
            original = scan_view(gray, **grid_options)
        except ScanError:
            if candidate is None:
                raise
            original = candidate
        if candidate is not None and ((not original[0]['handNumbers'] and candidate[0]['handNumbers']) or (
                candidate[0]['handNumbers'] == original[0]['handNumbers']
                and score_read_cost(candidate[0]['quality'])[0] < score_read_cost(original[0]['quality'])[0])):
            original = candidate
        result, warped, columns, header = original
        penalties = scan_penalties(warped, columns)
    if score_read_cost(result['quality'])[0]:
        reread_disputed_scores(result, warped)
    response = {**result, 'preview': encode_preview(warped),
                'header': {**read_header(header), 'preview': encode_preview(header)},
                'penalties': penalties, 'model': 'PP-OCRv5'}
    if penalty_preview is not None:
        response['penaltyPreview'] = penalty_preview
    return response


def encode_preview(image):
    success, encoded = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 78])
    if not success:
        raise ScanError('无法生成校对图，请重新扫描。')
    return 'data:image/jpeg;base64,' + base64.b64encode(encoded).decode('ascii')
