import unittest
from copy import deepcopy
from unittest.mock import patch

import cv2
import numpy as np

import digit_scan
from scanner import (COLUMN_MARKS, HEADER_HEIGHT, HEIGHT, PENALTY_ROWS, ROW_MARKS, WIDTH, GridNotFound, ScanError, align_folded_grid, cumulative_references, decode_image, flatten_rows, hand_ink,
                     has_minus_stroke, locate_grid, low_light_view, outline_quads, read_grid, read_header, read_quality, read_scores, reconcile_scores,
                     reread_by_neighboring_totals, retry_score_cells, scan_penalties, scan_sheet, score_candidates, straighten_columns,
                     unique_balanced_scores)


class ScannerTests(unittest.TestCase):
    def template(self, missing_rows=(), missing_columns=()):
        template = np.full((HEIGHT, WIDTH), 238, dtype=np.uint8)
        cv2.rectangle(template, (1, 1), (WIDTH - 2, HEIGHT - 2), 40, 3)
        for row in ROW_MARKS:
            if row not in missing_rows:
                cv2.line(template, (1, row), (WIDTH - 2, row), 40, 3)
        for column in COLUMN_MARKS:
            if column not in missing_columns:
                cv2.line(template, (column, ROW_MARKS[2]), (column, ROW_MARKS[-2]), 40, 3)
        return template

    def tilt(self, template):
        source = np.float32([[0, 0], [WIDTH - 1, 0], [WIDTH - 1, HEIGHT - 1], [0, HEIGHT - 1]])
        corners = np.float32([[340, 110], [1220, 315], [1480, 950], [90, 1090]])
        matrix = cv2.getPerspectiveTransform(source, corners)
        return cv2.warpPerspective(template, matrix, (1570, 1160), borderValue=200)

    def completed_sheet(self, scores, *, tilted=True):
        canvas = self.template()
        columns = (*COLUMN_MARKS, WIDTH - 1)
        running = [0] * 4
        font = cv2.FONT_HERSHEY_SIMPLEX

        def draw(value, column, width, top, bottom):
            text = str(value)
            (text_width, text_height), _baseline = cv2.getTextSize(text, font, .89, 2)
            center = (columns[column] + columns[column + width] - text_width) // 2
            baseline = (top + bottom + text_height) // 2 - 1
            cv2.putText(canvas, text, (center, baseline), font, .89, 24, 2, cv2.LINE_AA)

        for number, values in scores.items():
            for seat, value in enumerate(values):
                running[seat] += value
                draw(value, 2 * seat, 1, ROW_MARKS[number + 1], ROW_MARKS[number + 2])
                draw(running[seat], 2 * seat + 1, 1, ROW_MARKS[number + 1], ROW_MARKS[number + 2])
        for seat, value in enumerate(running):
            draw(value, 2 * seat, 2, ROW_MARKS[-2], ROW_MARKS[-1])
        return self.tilt(canvas) if tilted else cv2.copyMakeBorder(canvas, 100, 100, 100, 100, cv2.BORDER_CONSTANT, value=255)

    def test_rectifies_oblique_grid(self):
        _, rows, columns, _ = locate_grid(self.tilt(self.template()))
        np.testing.assert_allclose(rows, ROW_MARKS, atol=6)
        np.testing.assert_allclose(columns[:-1], COLUMN_MARKS, atol=8)

    def test_local_digits_preserve_first_blank_and_only_read_played_rows(self):
        image = self.template()
        for left in COLUMN_MARKS[::2]:
            cv2.ellipse(image, (left+70, ROW_MARKS[2]+25), (10, 15), 0, 0, 360, 0, 3)
        data = cv2.imencode('.png', self.tilt(image))[1].tobytes()
        with patch('scanner.recognize', side_effect=AssertionError('不得使用原通用识别器')):
            scan = digit_scan.scan_digits(data)
        self.assertEqual(scan['handNumbers'], [1])
        self.assertEqual([c['ink'] for c in scan['hands'][0]], [True]*4)
        self.assertEqual([c['value'] for c in scan['cumulative'][0]], [None]*4)
        self.assertFalse(any(c['ink'] for c in scan['cumulative'][0]))
        self.assertEqual([c['value'] for c in scan['totals']], [None]*4)

    def test_local_model_reads_a_different_score_sequence(self):
        rows = {1: [2, 1, -4, 1], 2: [1, 4, 2, -7], 3: [10, -10, 1, -1]}
        image = cv2.imencode('.jpg', self.completed_sheet(rows))[1].tobytes()
        scan = digit_scan.scan_digits(image)
        self.assertEqual([[c['value'] for c in row] for row in scan['hands']], list(rows.values()))
        self.assertEqual([c['value'] for c in scan['totals']], [13, -5, -1, -7])

    def test_local_written_zero_is_not_a_blank_first_cumulative(self):
        image = self.completed_sheet({1: [0, 0, 0, 0]})
        data = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 90])[1].tobytes()
        scan = digit_scan.scan_digits(data)
        self.assertEqual([c['value'] for c in scan['cumulative'][0]], [0] * 4)

    def test_local_model_distinguishes_slanted_six_from_three(self):
        def signed_digit(points):
            ink = np.zeros((45, 68), np.uint8)
            for line in ([(3, 28), (24, 23)], [(17, 14), (11, 40)], points):
                cv2.polylines(ink, [np.int32(line)], False, 255, 4)
            x, y, w, h = cv2.boundingRect(ink)
            return ink[y:y+h, x:x+w]

        six = signed_digit([(57, 3), (48, 16), (42, 27), (40, 36), (42, 40),
                            (49, 37), (53, 30), (49, 28), (43, 29), (36, 33)])
        three = signed_digit([(36, 6), (53, 7), (43, 21), (53, 22), (56, 31), (47, 38), (37, 37)])
        self.assertEqual([value for value, _ in digit_scan.predict([three, six, three])], [3, 6, 3])

    def test_local_model_distinguishes_heavy_slanted_one_from_two(self):
        def negative(points, thickness):
            ink = np.zeros((58, 90), np.uint8)
            cv2.line(ink, (4, 24), (29, 22), 255, 6)
            cv2.polylines(ink, [np.int32(points)], False, 255, thickness)
            x, y, w, h = cv2.boundingRect(ink)
            return ink[y:y+h, x:x+w]

        one = [(48, 6), (56, 13), (54, 21), (38, 47)]
        two = [(42, 12), (54, 7), (64, 11), (62, 20), (40, 43), (70, 44)]
        crops = [negative(points, t) for t in (6, 10, 14) for points in (one, two)]
        self.assertEqual([v for v, _ in digit_scan.predict(crops)], [-1, -2] * 3)

    def test_local_gray_edge_follows_row_without_moving_white_template(self):
        strip = np.full((160, 38), 225, np.uint8)
        strip[99:102] = 45
        self.assertEqual(digit_scan._score_edge(strip, 80, gray_left=True), 80)
        strip[:99] = 135
        strip[60:108, 15:20] = 28
        self.assertAlmostEqual(digit_scan._score_edge(strip, 80, gray_left=True), 100, delta=4)
        self.assertAlmostEqual(digit_scan._score_edge(strip[::-1], 80, gray_left=False), 59, delta=4)

    def test_local_blank_total_ignores_only_continuous_stroke_from_above(self):
        page = np.full((62, 304), 230, np.uint8)
        cv2.line(page, (270, 0), (246, 61), 40, 4)
        cv2.line(page, (0, 15), (303, 15), 40, 2)
        self.assertIsNone(digit_scan.isolate(page[18:], above=page[:18]))
        self.assertIsNotNone(digit_scan.isolate(page[18:], above=np.full_like(page[:18], 230)))
        cv2.ellipse(page, (143, 40), (9, 13), 0, 0, 360, 40, 3)
        self.assertIsNotNone(digit_scan.isolate(page[18:], above=page[:18]))

    def test_local_review_requires_visible_candidate(self):
        def cell(value):
            return {'box': [180, 154, 160, 50], 'value': value, 'ink': value is not None, 'confidence': .9}

        row = [cell(v) for v in (1, 3, -2, -1)]
        cumulative = [cell(None) for _ in range(4)]
        totals = [cell(None) for _ in range(4)]
        page = np.full((HEIGHT, WIDTH), 240, np.uint8)
        digit_scan.review_candidates(page, [row], [cumulative], totals)
        self.assertEqual([c['value'] for c in row], [1, 3, -2, -1])
        self.assertEqual([c['value'] for c in totals], [None]*4)

    def test_local_separates_thin_digits_only_if_the_sign_is_detached(self):
        ink = np.zeros((38, 48), np.uint8)
        cv2.line(ink, (0, 22), (26, 20), 255, 1)
        cv2.line(ink, (47, 0), (44, 37), 255, 1)
        joined = ink.copy()
        cv2.line(joined, (26, 20), (46, 20), 255, 1)
        self.assertEqual(list(digit_scan._separate_digits([(0, ink), (1, joined)])), [(0, -1)])

    def test_local_penalty_leaves_possible_decimal_for_review(self):
        page = np.full((56, 90), 230, np.uint8)
        cv2.line(page, (12, 29), (30, 29), 45, 3)
        for digit, x in [('2', 33), ('4', 61)]:
            cv2.putText(page, digit, (x, 42), cv2.FONT_HERSHEY_SIMPLEX, 1.1, 25, 2, cv2.LINE_AA)
        cell = digit_scan._penalty_cell(page, 0, 90, 0, 56)
        self.assertEqual(cell['value'], -24)
        self.assertLess(cell['confidence'], .76)
        cv2.circle(page, (57, 45), 2, 25, -1)
        decimal = digit_scan._penalty_cell(page, 0, 90, 0, 56)
        self.assertTrue(decimal['ink'])
        self.assertIsNone(decimal['value'])

    def test_local_digits_reject_bad_manual_corners(self):
        with self.assertRaises(GridNotFound):
            digit_scan.locate_sheet(self.template(), [[0, 0], [1, 1], [0, 1], [1, 0]])

    def test_manual_corners_rectify_a_tilted_grid_and_reject_crossed_points(self):
        gray = self.tilt(self.template())
        corners = [[x / (gray.shape[1] - 1), y / (gray.shape[0] - 1)]
                   for x, y in ((340, 110), (1220, 315), (1480, 950), (90, 1090))]
        _, rows, columns, _ = locate_grid(gray, corners)
        np.testing.assert_allclose(rows, ROW_MARKS, atol=3)
        np.testing.assert_allclose(columns[:-1], COLUMN_MARKS, atol=3)
        with self.assertRaises(GridNotFound):
            locate_grid(gray, [corners[0], corners[2], corners[1], corners[3]])

    def test_trace_can_propose_table_corners_when_a_signature_extends_past_the_frame(self):
        corners = np.int32([[120, 110], [1100, 170], [1280, 830], [15, 810]])
        hull = cv2.convexHull(np.vstack((corners, [1349, 715]))).reshape(-1, 2)
        quads = outline_quads(hull, cv2.contourArea(hull), np.array([1350, 940]), trace=True)
        self.assertEqual(set(map(tuple, quads[0])), set(map(tuple, corners)))

    def test_empty_header_crop_has_no_ink(self):
        self.assertIsNone(hand_ink(np.empty((0, 20), dtype=np.uint8)))

    def test_flat_rehearsal_form_reads_hands_cumulative_and_totals(self):
        form = self.completed_sheet({1: [12, -4, -8, 0], 3: [-2, 6, 0, -4]}, tilted=False)
        encoded, contents = cv2.imencode('.png', form)
        self.assertTrue(encoded)
        result = scan_sheet(contents.tobytes())
        self.assertEqual(result['handNumbers'], [1, 3])
        self.assertEqual([[cell['value'] for cell in row] for row in result['hands']], [[12, -4, -8, 0], [-2, 6, 0, -4]])
        self.assertEqual([[cell['value'] for cell in row] for row in result['cumulative']], [[12, -4, -8, 0], [10, 2, -8, -4]])
        self.assertEqual([cell['value'] for cell in result['totals']], [10, 2, -8, -4])

    def test_low_light_form_preserves_zero_missing_rows_and_totals(self):
        form = self.completed_sheet({1: [12, -4, -8, 0], 3: [-2, 6, 0, -4]}, tilted=False)
        self.assertIsNone(low_light_view(form))
        shadow = np.linspace(.36, .64, form.shape[1])
        dim = (form * shadow).astype(np.uint8)
        self.assertGreater(low_light_view(dim).mean(), dim.mean())
        encoded, contents = cv2.imencode('.png', dim)
        self.assertTrue(encoded)
        result = scan_sheet(contents.tobytes())
        self.assertEqual(result['handNumbers'], [1, 3])
        self.assertEqual([[cell['value'] for cell in row] for row in result['hands']], [[12, -4, -8, 0], [-2, 6, 0, -4]])
        self.assertEqual([[cell['value'] for cell in row] for row in result['cumulative']], [[12, -4, -8, 0], [10, 2, -8, -4]])
        self.assertEqual([cell['value'] for cell in result['totals']], [10, 2, -8, -4])

    def test_verified_low_light_scores_only_recheck_original_for_penalties(self):
        dim = np.full((128, 200), 100, dtype=np.uint8)
        corrected, original = dim + 40, dim + 10
        result = {'handNumbers': [1], 'quality': {'unread': 0, 'conflicts': 0, 'confidence': 12}}
        penalty = [[{'value': -24}]]
        with patch('scanner.decode_image', return_value=dim), \
             patch('scanner.scan_view', return_value=(result, corrected, (), corrected)) as scan_view, \
             patch('scanner.locate_grid', return_value=(original, (), (), original)) as locate, \
             patch('scanner.scan_penalties', side_effect=[None, penalty]), patch('scanner.read_header', return_value={}):
            response = scan_sheet(b'photo')
        self.assertEqual(response['penalties'], penalty)
        self.assertNotEqual(response['penaltyPreview'], response['preview'])
        scan_view.assert_called_once()
        locate.assert_called_once_with(dim)

    def test_recovers_occluded_grid_lines_but_rejects_insufficient_evidence(self):
        grid = self.template(missing_rows=ROW_MARKS[6:8], missing_columns=COLUMN_MARKS[3:4])
        shadow = np.linspace(.52, 1, WIDTH)
        shaded = (grid * shadow).astype(np.uint8)
        self.assertIsNone(read_grid(shaded))
        _, rows, columns, _ = locate_grid(self.tilt(shaded))
        np.testing.assert_allclose(rows, ROW_MARKS, atol=6)
        np.testing.assert_allclose(columns[:-1], COLUMN_MARKS, atol=8)
        with self.assertRaises(ScanError):
            locate_grid(self.tilt(self.template(missing_rows=ROW_MARKS[2:8])))

    def test_flattens_bowed_rows_and_shifted_columns(self):
        canvas = self.template()
        yy, xx = np.indices((HEIGHT, WIDTH), dtype=np.float32)
        bow = np.sin(np.pi * xx / WIDTH)
        progress = np.sin(np.pi * yy / HEIGHT)
        distorted = cv2.remap(canvas, xx + 31 * bow * progress, yy - 44 * bow * progress,
                              cv2.INTER_CUBIC, borderValue=238)
        self.assertIsNone(read_grid(distorted))
        flattened = flatten_rows(distorted)
        self.assertIsNotNone(flattened)
        restored = straighten_columns(flattened)
        row_marks, column_marks = read_grid(restored, allow_gaps=True, wide_columns=True)
        np.testing.assert_allclose(row_marks, ROW_MARKS, atol=5)
        np.testing.assert_allclose(column_marks[:-1], COLUMN_MARKS, atol=5)

    def test_traces_several_folds_and_rejects_an_incomplete_grid(self):
        canvas = self.template()
        yy, xx = np.indices(canvas.shape, dtype=np.float32)
        folds = np.interp(xx[0], (0, 220, 480, 625, 790, 1010, 1140, 1260, WIDTH - 1),
                          (0, 3, 35, -30, 43, 10, -36, 33, 0)).astype(np.float32)
        distorted = cv2.remap(canvas, xx + 23 * np.sin(yy / 170) * np.sin(np.pi * xx / WIDTH),
                              yy + folds * np.sin(np.pi * yy / HEIGHT), cv2.INTER_CUBIC, borderValue=238)
        self.assertIsNone(read_grid(distorted))
        corrected = align_folded_grid(distorted)
        self.assertIsNotNone(corrected)
        rows, columns = read_grid(corrected)
        np.testing.assert_allclose(rows, ROW_MARKS, atol=3)
        np.testing.assert_allclose(columns[:-1], COLUMN_MARKS, atol=3)
        self.assertIsNone(align_folded_grid(self.template(missing_rows=ROW_MARKS[4:7])))

    def test_sign_detection_distinguishes_joined_minus_from_plus(self):
        ink = np.full((48, 106), 225, dtype=np.uint8)
        cv2.line(ink, (22, 24), (45, 22), 35, 2)
        cv2.line(ink, (44, 12), (45, 38), 35, 2)
        cv2.ellipse(ink, (60, 25), (6, 11), 0, 0, 360, 35, 2)
        self.assertTrue(has_minus_stroke(ink))
        cv2.line(ink, (33, 15), (33, 32), 35, 2)
        self.assertFalse(has_minus_stroke(ink))

    def test_header_reads_numeric_codes_with_leading_zero_and_leaves_blank_seats(self):
        header = np.full((HEADER_HEIGHT, WIDTH), 235, dtype=np.uint8)
        for row in (94, 144):
            cv2.line(header, (0, row), (WIDTH - 1, row), 35, 2)
        with patch('scanner.recognize') as recognize:
            empty = read_header(header)
            recognize.assert_not_called()
        self.assertIsNone(empty['round']['value'])
        self.assertIsNone(empty['table']['value'])
        self.assertFalse(any(cell['ink'] for cell in empty['playerCodes']))

        font = cv2.FONT_HERSHEY_SIMPLEX
        cv2.putText(header, '1', (961, 85), font, .9, 30, 2)
        cv2.putText(header, '23', (1260, 83), font, .9, 30, 2)
        cv2.putText(header, '007', (390, 130), font, .9, 30, 2)
        cv2.putText(header, '999', (684, 175), font, .9, 30, 2)
        readings = [('1', .98)] * 3 + [('23', .98)] * 3 + [('007', .98)] * 2
        with patch('scanner.recognize', return_value=readings) as recognize:
            result = read_header(header)
            self.assertEqual(len(recognize.call_args.args[0]), len(readings))
        self.assertEqual((result['round']['value'], result['table']['value']), (1, 23))
        self.assertEqual([cell['value'] for cell in result['playerCodes']], ['007', None, None, None])

        readings[1] = ('7', .95)
        with patch('scanner.recognize', return_value=readings):
            self.assertIsNone(read_header(header)['round']['value'])

    def test_penalty_edge_fragment_is_not_ink(self):
        cell = np.full((45, 66), 220, dtype=np.uint8)
        cv2.line(cell, (38, 44), (59, 44), 35, 1)
        self.assertIsNone(hand_ink(cell, trim_horizontal_edge=True))
        cv2.putText(cell, '1', (26, 33), cv2.FONT_HERSHEY_SIMPLEX, .83, 35, 2)
        self.assertIsNotNone(hand_ink(cell, trim_horizontal_edge=True))

    def test_slanted_penalty_cells_keep_digits_near_edge_and_skip_other_columns(self):
        template = self.template()
        for row in PENALTY_ROWS:
            cv2.line(template, (180, row), (WIDTH - 2, row), 40, 2)
        edges = [position for left, right in zip(COLUMN_MARKS[::2], COLUMN_MARKS[1::2])
                 for position in ((left + right) // 2, right)]
        for edge in edges:
            cv2.line(template, (edge + 16, PENALTY_ROWS[0]), (edge + 34, PENALTY_ROWS[-1]), 40, 2)
        font = cv2.FONT_HERSHEY_SIMPLEX
        cv2.putText(template, '-24', (edges[1] - 39, 816), font, .85, 35, 2)
        cv2.putText(template, '2', (edges[0] - 24, 816), font, .85, 35, 2)
        cv2.putText(template, '9', (edges[1] + 37, 816), font, .85, 35, 2)

        with patch('scanner.read_numbers', return_value=[(-24, .99)]) as read:
            penalties = scan_penalties(template, [*COLUMN_MARKS, WIDTH - 1])
        self.assertIsNotNone(penalties)
        self.assertEqual([[cell['ink'] for cell in row] for row in penalties],
                         [[True, False, False, False], [False] * 4, [False] * 4])
        self.assertEqual(penalties[0][0]['value'], -24)
        self.assertGreater(penalties[2][0]['box'][0] - penalties[0][0]['box'][0], 7)
        self.assertEqual(len(read.call_args.args[0]), 1)
        self.assertGreater(read.call_args.args[0][0].shape[1], 55)

    def test_retry_reads_ink_but_never_fills_from_arithmetic_alone(self):
        warped = np.full((HEIGHT, WIDTH), 230, dtype=np.uint8)
        numbers = [[{'value': 0, 'confidence': .99, 'box': [10, 10, 150, 50]}
                    for _ in range(8 if hand < 8 else 4)] for hand in range(9)]
        for column in (1, 3):
            numbers[0][column].update(value=None, confidence=0)
        def readings(crops, **kwargs):
            return [(('D', .9), ('0', .31))] + [(('7', .99), ('', 0))] * (len(crops) - 1)

        with patch('scanner.recognize', side_effect=readings):
            retry_score_cells(numbers, warped)
        self.assertEqual(numbers[0][1]['value'], 0)
        self.assertLess(numbers[0][1]['confidence'], .76)
        self.assertIsNone(numbers[0][3]['value'])

    def test_balanced_recovery_requires_actual_readings_and_a_unique_choice(self):
        row = [{'value': value} for value in (7, -4, None, 10)]
        self.assertIsNone(unique_balanced_scores(row, [{-2: .95}, {}, {}, {}]))
        self.assertEqual(unique_balanced_scores(row, [{-2: .95}, {}, {-4: .75}, {}]), (-2, -4, -4, 10))
        self.assertIsNone(unique_balanced_scores(row, [{-2: .95, 2: .90}, {}, {-4: .75, -8: .90}, {}]))

    def test_unread_score_does_not_block_another_seats_cumulative_reread(self):
        result = {
            'hands': [[{'value': value, 'confidence': confidence} for value, confidence in row]
                      for row in [[(None, 0), (4, .94), (-1, .92), (-1, .67)],
                                  [(1, .90), (-2, .93), (0, .90), (1, .85)]]],
            'cumulative': [[('cumulative', hand, seat) for seat in range(4)] for hand in range(2)],
            'totals': [('total', seat) for seat in range(4)],
        }
        references = dict(cumulative_references(result))
        self.assertEqual(references['cumulative', 1, 1], 2)
        self.assertNotIn(('cumulative', 1, 0), references)
        self.assertNotIn(('total', 3), references)
        south_first = result['hands'][0][1]
        south_first['confidence'] = .70
        self.assertNotIn(('cumulative', 1, 1), dict(cumulative_references(result)))
        confirmed = dict(cumulative_references(result, {id(south_first): {4: .94}}))
        self.assertEqual(confirmed['cumulative', 1, 1], 2)

    def test_peer_hint_needs_two_direct_crops_when_visual_scores_are_borderline(self):
        warped = np.full((HEIGHT, WIDTH), 240, dtype=np.uint8)
        cell = {'box': [180, 154, 161, 50]}
        crop = np.full((48, 60, 3), 255, dtype=np.uint8)
        votes = [(('-2', .62), ('', 0)), (('-2', .52), ('', 0))]
        with patch('scanner.score_detail_crops', return_value=[crop, crop]), \
             patch('scanner.varied_score_crops', return_value=()), patch('scanner.recognize', return_value=votes):
            self.assertEqual(score_candidates(warped, [cell], peer_expectations=[-2]), [{-2: .62}])
            self.assertEqual(score_candidates(warped, [cell], peer_expectations=[-1]), [{}])
        with patch('scanner.score_detail_crops', return_value=[crop]), \
             patch('scanner.varied_score_crops', return_value=[crop]), patch('scanner.recognize', return_value=votes):
            self.assertEqual(score_candidates(warped, [cell], peer_expectations=[-2]), [{}])

    def test_neighboring_totals_can_correct_a_score_while_another_seat_is_unread(self):
        def cells(values, confidences):
            return [{'value': value, 'confidence': confidence, 'ink': value is not None}
                    for value, confidence in zip(values, confidences)]

        hands = [cells([5, 0, 4, -9], [.9] * 4), cells([21, -4, None, 10], [.95, .7, 0, .7]),
                 cells([1, -11, -7, 17], [.91, .65, .95, .65])]
        cumulative = [cells([40, 0, 4, -9], [.60] * 4), cells([43, -4, 0, 1], [.60] * 4),
                      cells([44, -15, -7, 18], [.60] * 4)]
        result = {'hands': hands, 'cumulative': cumulative}
        east = hands[1][0]
        anchors = {id(row[0]): {value: .97} for row, value in zip(cumulative, [5, 3, 4])}

        def candidates(_image, selected):
            return [anchors.get(id(cell), {}) for cell in selected]

        with patch('scanner.score_candidates', side_effect=candidates):
            reread_by_neighboring_totals(result, None, {})
            self.assertEqual(east['value'], 21)
            self.assertLess(east['confidence'], .76)
            anchors[id(east)] = {-2: .94, 2: .92}
            reread_by_neighboring_totals(result, None, {})
        self.assertEqual(east['value'], -2)
        self.assertIsNone(hands[1][2]['value'])

    def test_focused_reread_reuses_resolved_cells_and_updates_boxes(self):
        def zero_cell():
            return {'value': 0, 'confidence': .98, 'box': [0, 0, 1, 1]}

        base = {'hands': [[zero_cell() for seat in range(4)] for hand in range(8)],
                'cumulative': [[zero_cell() for seat in range(4)] for hand in range(8)],
                'totals': [zero_cell() for seat in range(4)]}
        base['cumulative'][0][0]['value'] = -1

        def fix_conflict(numbers, warped):
            numbers[0][1].update(value=0, confidence=.70)

        with patch('scanner.recognize') as recognize, patch('scanner.retry_score_cells', side_effect=fix_conflict):
            result = read_scores(self.template(), ROW_MARKS, [*COLUMN_MARKS, WIDTH - 1], previous=base)
            recognize.assert_not_called()
        self.assertEqual(base['cumulative'][0][0]['value'], -1)
        self.assertEqual(result['quality']['conflicts'], 0)
        self.assertEqual(result['hands'][0][0]['value'], 0)
        self.assertEqual(result['hands'][0][0]['box'][:2], [COLUMN_MARKS[0], ROW_MARKS[2]])

    def test_only_scans_rows_with_ink_and_preserves_original_hand_numbers(self):
        template = self.template()
        columns = [*COLUMN_MARKS, WIDTH - 1]
        cv2.putText(template, '0', (columns[0] + 35, ROW_MARKS[3] - 10), cv2.FONT_HERSHEY_SIMPLEX, .8, 35, 2)
        last_hand = 7
        cv2.putText(template, '?', (columns[1] + 35, ROW_MARKS[last_hand + 2] - 10), cv2.FONT_HERSHEY_SIMPLEX, .8, 35, 2)
        cv2.putText(template, '0', (columns[0] + 35, ROW_MARKS[-1] - 10), cv2.FONT_HERSHEY_SIMPLEX, .8, 35, 2)
        with patch('scanner.read_numbers', return_value=[(0, .95), (None, 0), (0, .95)]) as read:
            result = read_scores(template, ROW_MARKS, columns)
        self.assertEqual(len(read.call_args.args[0]), 3)
        self.assertEqual(result['handNumbers'], [1, last_hand])
        self.assertEqual(result['hands'][0][0]['value'], 0)
        self.assertTrue(result['cumulative'][1][0]['ink'])
        self.assertIsNone(result['cumulative'][1][0]['value'])
        self.assertEqual(result['totals'][0]['value'], 0)
        with patch('scanner.retry_score_cells'):
            focused = read_scores(template, ROW_MARKS, columns, previous=result)
        self.assertEqual(focused['handNumbers'], [1, last_hand])
        self.assertEqual(focused['hands'][1][0]['box'][1], ROW_MARKS[last_hand + 1])

    def test_empty_score_grid_does_not_fabricate_hands(self):
        result = read_scores(self.template(), ROW_MARKS, [*COLUMN_MARKS, WIDTH - 1])
        self.assertEqual(result['handNumbers'], [])
        self.assertEqual(result['hands'], [])
        self.assertEqual(result['cumulative'], [])

    def test_compressed_grid_edge_fragments_do_not_select_unplayed_hands(self):
        sheet = self.completed_sheet({1: [-6, 0, 9, -3], 3: [4, -5, -2, 3]})
        encoded, contents = cv2.imencode('.jpg', sheet, [cv2.IMWRITE_JPEG_QUALITY, 90])
        self.assertTrue(encoded)
        warped, rows, columns, _header = locate_grid(decode_image(contents.tobytes()))
        with patch('scanner.read_numbers', side_effect=lambda crops, **_options: [(None, 0)] * len(crops)) as reads:
            result = read_scores(warped, rows, columns)
        self.assertEqual(result['handNumbers'], [1, 3])
        self.assertEqual(len(reads.call_args.args[0]), 20)

    def test_quality_detects_conflict_and_counts_unknowns_separately(self):
        hands = [[{'value': 0, 'confidence': .99} for _ in range(4)] for _ in range(8)]
        running = [[{'value': 0, 'confidence': .99} for _ in range(4)] for _ in range(8)]
        totals = [{'value': 0, 'confidence': .99} for _ in range(4)]
        self.assertEqual(read_quality(hands, running, totals)['conflicts'], 0)
        hands[2][1]['value'] = 1
        running[0][0]['value'] = None
        quality = read_quality(hands, running, totals)
        self.assertGreater(quality['conflicts'], 0)
        self.assertEqual(quality['unread'], 1)

    def test_reconcile_preserves_boxes_and_only_uses_improving_image_readings(self):
        base = {'hands': [[{'value': 0, 'confidence': .90, 'box': [0]} for _ in range(4)] for _ in range(8)],
                'cumulative': [[{'value': 0, 'confidence': .90, 'box': [0]} for _ in range(4)] for _ in range(8)],
                'totals': [{'value': 0, 'confidence': .90, 'box': [0]} for _ in range(4)]}
        alternative = deepcopy(base)
        base['cumulative'][1][0]['value'] = 1
        alternative['hands'][4][1]['value'] = 8
        alternative['cumulative'][1][0]['box'] = [7]
        base['quality'] = read_quality(base['hands'], base['cumulative'], base['totals'])
        reconcile_scores(base, alternative)
        self.assertEqual(base['cumulative'][1][0], {'value': 0, 'confidence': .70, 'box': [0]})
        self.assertEqual(base['hands'][4][1]['value'], 0)
        self.assertEqual(base['quality']['conflicts'], 0)
