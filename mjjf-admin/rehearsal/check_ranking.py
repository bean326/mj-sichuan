import argparse
import csv
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path


HEADERS = {
    'sichuan_singles_v1': ('选手编号', '姓名', '局分', '扣后副分'),
    'sichuan_doubles_2v2_v1': ('队伍编号', '队名', '盘分', '扣后副分'),
    'mcr_singles_4210_v1': ('选手编号', '姓名', '标准分', '扣后比赛分'),
}


@dataclass(frozen=True)
class Standing:
    rank: int
    games: int
    points: Decimal
    net: Decimal


def decimal_score(value):
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise ValueError(f'分数无法读取：{value}') from None
    if not parsed.is_finite():
        raise ValueError(f'分数不是有效数字：{value}')
    return parsed


def append_standing(rows, code, rank, games, points, net):
    if not code or code in rows:
        raise ValueError(f'编号为空或重复：{code!r}')
    row = Standing(int(rank), int(games), decimal_score(points), decimal_score(net))
    if row.rank < 1 or row.games < 0:
        raise ValueError(f'{code} 的名次或场次无效。')
    rows[code] = row


def expected_rankings(stream):
    reader = csv.DictReader(stream, strict=True)
    if reader.fieldnames != ['ruleset', 'rank', 'code', 'games', 'points', 'net']:
        raise ValueError('对账答案的 CSV 表头不正确。')
    expected = {ruleset: {} for ruleset in HEADERS}
    for row in reader:
        ruleset = row['ruleset']
        if ruleset not in expected or any(value is None for value in row.values()) or None in row:
            raise ValueError(f'对账答案第 {reader.line_num} 行无效。')
        append_standing(expected[ruleset], row['code'], row['rank'], row['games'], row['points'], row['net'])
    return expected


def read_export(stream, ruleset, round_no):
    columns = HEADERS[ruleset]
    header = ('轮次', '版本', '确认时间(UTC)', '已失效', '榜单', '名次', *columns[:2], '场次', *columns[2:])
    reader = csv.reader(stream, strict=True)
    if tuple(next(reader, [])) != header:
        raise ValueError('CSV 表头与赛制不符。请使用后台导出的原始文件。')
    result = {}
    sections = {'本轮': set(), '累计': set()}
    version = None
    for row in reader:
        if len(row) != len(header):
            raise ValueError(f'CSV 第 {reader.line_num} 行列数不正确。')
        exported_round, revision, confirmed, invalid, section, rank, code, _name, games, points, net = row
        if exported_round != str(round_no) or invalid != '0' or not confirmed or not revision.isdecimal() or int(revision) < 1:
            raise ValueError(f'CSV 第 {reader.line_num} 行不是第 {round_no} 轮有效正式榜单。')
        marker = (revision, confirmed)
        if version is not None and version != marker:
            raise ValueError('CSV 中混有不同榜单版本。')
        version = marker
        if section not in sections or not code or code in sections[section]:
            raise ValueError(f'CSV 第 {reader.line_num} 行榜单类型错误或编号重复。')
        sections[section].add(code)
        if section == '累计':
            append_standing(result, code, rank, games, points, net)
    if not all(sections.values()):
        raise ValueError('CSV 缺少本轮或累计榜单。')
    if [row.rank for row in result.values()] != sorted(row.rank for row in result.values()):
        raise ValueError('累计榜单没有按名次排序。')
    return result


def compare(actual, expected):
    differences = [f'缺少编号：{code}' for code in sorted(expected.keys() - actual.keys())]
    differences.extend(f'额外编号：{code}' for code in sorted(actual.keys() - expected.keys()))
    for code in sorted(actual.keys() & expected.keys()):
        for key, label in (('rank', '名次'), ('games', '场次'), ('points', '排名分'), ('net', '净分')):
            observed, answer = getattr(actual[code], key), getattr(expected[code], key)
            if observed != answer:
                differences.append(f'{code} {label}：期望 {answer}，实得 {observed}')
    return differences


def main():
    parser = argparse.ArgumentParser(description='用独立答案核对后台的正式累计榜单；不连接系统或改写成绩。')
    parser.add_argument('export', type=Path, help='后台直接下载的正式排名 CSV')
    parser.add_argument('--ruleset', required=True, choices=HEADERS)
    parser.add_argument('--expected', type=Path, default=Path(__file__).with_name('expected-final.csv'))
    parser.add_argument('--round', type=int, default=2)
    args = parser.parse_args()
    if not 1 <= args.round <= 100:
        parser.error('轮次应为 1 到 100。')
    try:
        with args.expected.open(encoding='utf-8-sig', newline='') as file:
            expected = expected_rankings(file)[args.ruleset]
        if not expected:
            raise ValueError('独立答案中没有这个赛制的对账数据。')
        with args.export.open(encoding='utf-8-sig', newline='') as file:
            actual = read_export(file, args.ruleset, args.round)
    except (OSError, ValueError, csv.Error) as error:
        print(f'无法对账：{error}', file=sys.stderr)
        return 2
    differences = compare(actual, expected)
    if differences:
        print('\n'.join(differences), file=sys.stderr)
        return 1
    print(f'对账通过：第 {args.round} 轮累计榜单，{len(actual)} 个编号的名次、场次、排名分、净分均一致。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
