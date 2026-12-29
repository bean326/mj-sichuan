import io
import unittest
from decimal import Decimal

from rehearsal.check_ranking import HEADERS, Standing, compare, expected_rankings, read_export


RULESET = 'sichuan_singles_v1'
ROW = '2,1,2026-12-06,0,累计,1,007,选手,2,8.00,10.00\n'


class RankingAuditTests(unittest.TestCase):
    def read(self, *rows, round_no=2):
        code, name, points, net = HEADERS[RULESET]
        header = f'轮次,版本,确认时间(UTC),已失效,榜单,名次,{code},{name},场次,{points},{net}\n'
        return read_export(io.StringIO(header + ROW.replace('累计', '本轮') + ''.join(rows)), RULESET, round_no)

    def test_preserves_leading_zeroes_and_reports_exact_differences(self):
        actual = self.read(ROW, ROW.replace('007', '010'))
        expected = {'007': Standing(1, 2, Decimal('8'), Decimal('9.99')),
                    '008': Standing(1, 2, Decimal('8'), Decimal('10'))}
        self.assertEqual(compare(actual, expected), ['缺少编号：008', '额外编号：010', '007 净分：期望 9.99，实得 10.00'])

    def test_rejects_invalidated_mixed_wrong_round_duplicate_and_nonfinite(self):
        cases = (('有效正式榜单', (ROW.replace(',0,累计', ',1,累计'),), 2),
                 ('不同榜单版本', (ROW.replace(',1,2026', ',2,2026'),), 2),
                 ('第 1 轮', (ROW,), 1),
                 ('编号重复', (ROW, ROW), 2),
                 ('不是有效数字', (ROW.replace('10.00', 'NaN'),), 2),
                 ('缺少本轮或累计', (), 2))
        for error, rows, round_no in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.read(*rows, round_no=round_no)

    def test_rejects_duplicate_answer(self):
        row = f'{RULESET},1,007,2,8,10\n'
        with self.assertRaisesRegex(ValueError, '重复'):
            expected_rankings(io.StringIO('ruleset,rank,code,games,points,net\n' + row * 2))
