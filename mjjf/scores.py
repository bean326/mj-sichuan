import json
import re
import sqlite3
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation


DEFAULT_POINTS = (4, 3, 2, 1)
SEATS = '东南西北'
MAX_HANDS = 8


class InvalidScore(ValueError):
    pass


class Conflict(ValueError):
    pass


class ExistingScore(Conflict):
    def __init__(self, record):
        super().__init__('这局这桌已有成绩，请确认是否替换。')
        saved = json.loads(record['payload'])
        self.current = {'revision': record['revision'], 'round': saved['round'], 'table': saved['table'],
                        'adjustedTotals': [player.get('adjustedTotal', player['total']) for player in saved['players']]}


def integer(value, label, low=-9999, high=9999):
    if type(value) is not int or not low <= value <= high:
        raise InvalidScore(f'{label}必须是 {low} 到 {high} 之间的整数。')
    return value


def cent_points(value, label, allow_empty=False):
    if allow_empty and value is None:
        return 0
    if type(value) not in (int, float, str) or not re.fullmatch(r'[+-]?[0-9]{1,8}(?:\.[0-9]{1,2})?', str(value)):
        raise InvalidScore(f'{label}必须是数字，最多保留两位小数。')
    try:
        return int(Decimal(str(value)) * 100)
    except InvalidOperation as error:
        raise InvalidScore(f'{label}不是有效分数。') from error


def grid(value, rows, label):
    if not isinstance(value, list) or len(value) != rows or any(not isinstance(row, list) or len(row) != 4 for row in value):
        raise InvalidScore(f'{label}应为 {rows} 行，每行包含东、南、西、北四家。')
    return value


def places(totals):
    ranks = [1 + sum(other > value for other in totals) for value in totals]
    points = []
    for total, rank in zip(totals, ranks):
        tied = totals.count(total)
        points.append(100 * sum(DEFAULT_POINTS[rank - 1:rank - 1 + tied]) // tied)
    return ranks, points


def score_table(payload):
    if not isinstance(payload, dict) or payload.get('confirmed') is not True:
        raise InvalidScore('请对照纸表复核并确认后再入榜。')
    round_no = integer(payload.get('round'), '局次', 1)
    table_no = integer(payload.get('table'), '桌号', 1)
    players = payload.get('players')
    hands = payload.get('hands')
    if not isinstance(hands, list) or not 1 <= len(hands) <= MAX_HANDS:
        raise InvalidScore('请至少填写一副成绩，且不要超出纸表行数。')
    hands = grid(hands, len(hands), '逐副副分')
    cumulative = grid(payload.get('cumulative'), len(hands), '纸表累计副分')
    hand_numbers = payload.get('handNumbers', list(range(1, len(hands) + 1)))
    if (not isinstance(hand_numbers, list) or len(hand_numbers) != len(hands)
            or any(type(number) is not int or not 1 <= number <= MAX_HANDS for number in hand_numbers)
            or hand_numbers != sorted(set(hand_numbers))):
        raise InvalidScore('实打副号必须与成绩行一一对应，并按纸表顺序排列。')
    paper = payload.get('paperTotals')
    if paper is None:
        paper = [None] * 4
    penalties = grid(payload.get('penalties'), 3, '判罚扣分')
    if payload.get('penaltiesReviewed') is not True:
        raise InvalidScore('请核对黄牌／红牌判罚区，确认空白或已完整录入。')
    if not isinstance(paper, list) or len(paper) != 4:
        raise InvalidScore('请补齐四家的纸表总副分。')
    players = players if isinstance(players, list) else []
    identities = []
    for index in range(len(SEATS)):
        player = players[index] if index < len(players) and isinstance(players[index], dict) else {}
        code, name = player.get('code'), player.get('name')
        code = code.strip() if isinstance(code, str) else ''
        name = name.strip() if isinstance(name, str) else ''
        identities.append({'code': code.upper() if re.fullmatch(r'[A-Za-z0-9_-]{1,24}', code) else '',
                           'name': name if len(name) <= 40 else ''})
    codes = [player['code'] for player in identities]
    for player in identities:
        if codes.count(player['code']) > 1:
            player['code'] = ''

    totals = [0] * 4
    for hand_no, row, recorded in zip(hand_numbers, hands, cumulative):
        for index, value in enumerate(row):
            totals[index] += integer(value, f'第 {hand_no} 副{SEATS[index]}家副分', -999, 999)
        positive = sum(value for value in row if value > 0)
        negative = -sum(value for value in row if value < 0)
        if positive != negative:
            raise InvalidScore(f'第 {hand_no} 副正分合计 {positive}，负分绝对值合计 {negative}，四家合计不为 0。')
        for index, value in enumerate(recorded):
            if hand_no == 1 and value is None:
                continue
            integer(value, f'第 {hand_no} 副{SEATS[index]}家纸表累计')
        if None not in recorded and sum(recorded) != 0:
            raise InvalidScore(f'第 {hand_no} 副四家纸表累计副分合计为 {sum(recorded):+d}，应为 0。')
        for index, value in enumerate(recorded):
            if value is not None and value != totals[index]:
                raise InvalidScore(f'第 {hand_no} 副{SEATS[index]}家纸表累计 {value:+d}，逐副加总应为 {totals[index]:+d}。')
    # 只回退到最后一副实打累计，手填的总分（包括 0）仍按原值校验。
    paper = [cumulative[-1][seat] if value is None else value for seat, value in enumerate(paper)]
    for index, value in enumerate(paper):
        if integer(value, f'{SEATS[index]}家纸表总副分') != totals[index]:
            raise InvalidScore(f'{SEATS[index]}家纸表总副分 {value:+d} 与逐副合计 {totals[index]:+d} 不一致。')

    deductions = [0] * 4
    saved_penalties = []
    for row_index, row in enumerate(penalties, 1):
        saved_row = []
        for index, value in enumerate(row):
            amount = abs(cent_points(value, f'{SEATS[index]}家第 {row_index} 条判罚', allow_empty=True))
            if amount > 999900:
                raise InvalidScore(f'{SEATS[index]}家第 {row_index} 条判罚扣分不能超过 9999。')
            deductions[index] += amount
            saved_row.append(amount / 100 if value is not None else None)
        saved_penalties.append(saved_row)
    adjusted = [total * 100 - deduction for total, deduction in zip(totals, deductions)]
    ranks, points = places(adjusted)
    results = []
    for index, identity in enumerate(identities):
        results.append({**identity, 'seat': SEATS[index], 'total': totals[index], 'adjustedTotal': adjusted[index] / 100,
                        'rank': ranks[index], 'points': points[index] / 100, 'penalty': deductions[index] / 100,
                        'net': points[index] / 100})
    return {'round': round_no, 'table': table_no, 'hands': hands, 'handNumbers': hand_numbers, 'paperTotals': paper,
            'cumulative': cumulative, 'penalties': saved_penalties, 'players': results}


def connect(path):
    if isinstance(path, dict):
        import pymysql
        return pymysql.connect(**path, charset='utf8mb4', cursorclass=pymysql.cursors.DictCursor,
                               connect_timeout=6, read_timeout=12, write_timeout=12, autocommit=False)
    database = sqlite3.connect(path, timeout=10)
    database.row_factory = sqlite3.Row
    return database


def initialize(path):
    if isinstance(path, dict):
        with closing(connect(path)) as database, database.cursor() as cursor:
            cursor.execute('''CREATE TABLE IF NOT EXISTS fy3_results (
                round_no INT NOT NULL, table_no INT NOT NULL,
                revision INT NOT NULL, payload MEDIUMTEXT NOT NULL,
                PRIMARY KEY (round_no, table_no)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS fy3_revisions (
                round_no INT NOT NULL, table_no INT NOT NULL,
                revision INT NOT NULL, payload MEDIUMTEXT NOT NULL,
                saved_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (round_no, table_no, revision)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS fy3_state (
                id TINYINT PRIMARY KEY, version BIGINT NOT NULL
            ) ENGINE=InnoDB''')
            cursor.execute('INSERT IGNORE INTO fy3_state (id, version) VALUES (1, 0)')
            database.commit()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as database:
        database.executescript('''
            CREATE TABLE IF NOT EXISTS results (
                round_no INTEGER NOT NULL, table_no INTEGER NOT NULL,
                revision INTEGER NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY (round_no, table_no)
            );
            CREATE TABLE IF NOT EXISTS revisions (
                round_no INTEGER NOT NULL, table_no INTEGER NOT NULL,
                revision INTEGER NOT NULL, payload TEXT NOT NULL,
                saved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (round_no, table_no, revision)
            );
        ''')


@contextmanager
def transaction(path, *, write=False):
    with closing(connect(path)) as database, closing(database.cursor()) as cursor:
        try:
            if isinstance(path, dict):
                if write:
                    # 同一事务内串行检查选手重复和成绩版本，冲突回滚时榜单版本不变。
                    cursor.execute('UPDATE fy3_state SET version = version + 1 WHERE id = 1')
                else:
                    cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
                    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT')
            else:
                cursor.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield cursor
            database.commit()
        except BaseException:
            database.rollback()
            raise


def save(path, payload):
    result = score_table(payload)
    key = (result['round'], result['table'])
    previous = payload.get('revision')
    if previous is not None:
        integer(previous, '成绩版本', 1, 1000000)
    mysql = isinstance(path, dict)
    with transaction(path, write=True) as cursor:
        existing = set()
        found = False
        cursor.execute('SELECT table_no, revision, payload FROM fy3_results WHERE round_no = %s' if mysql else
                       'SELECT table_no, revision, payload FROM results WHERE round_no = ?', key[:1])
        for record in cursor.fetchall():
            if record['table_no'] == key[1]:
                found = True
                if previous != record['revision']:
                    raise ExistingScore(record)
                continue
            existing.update(player['code'] for player in json.loads(record['payload'])['players'] if player['code'])
        for player in result['players']:
            if player['code'] in existing:
                player['code'] = ''
        if previous is not None and not found:
            raise Conflict('这条成绩不存在，请刷新录入记录。')
        revision = (previous or 0) + 1
        encoded = json.dumps(result, ensure_ascii=False)
        values = (*key, revision, encoded)
        if mysql:
            cursor.execute('''INSERT INTO fy3_results (round_no, table_no, revision, payload)
                              VALUES (%s, %s, %s, %s) ON DUPLICATE KEY UPDATE revision = %s, payload = %s''',
                           (*values, revision, encoded))
            cursor.execute('INSERT INTO fy3_revisions (round_no, table_no, revision, payload) VALUES (%s, %s, %s, %s)', values)
        else:
            cursor.execute('INSERT OR REPLACE INTO results VALUES (?, ?, ?, ?)', values)
            cursor.execute('INSERT INTO revisions (round_no, table_no, revision, payload) VALUES (?, ?, ?, ?)', values)
    return {**result, 'revision': revision}


def standings(path, since=None):
    mysql = isinstance(path, dict)
    with transaction(path) as cursor:
        cursor.execute('SELECT version FROM fy3_state WHERE id = 1' if mysql else
                       'SELECT COALESCE(MAX(rowid), 0) AS version FROM revisions')
        version = str(cursor.fetchone()['version'])
        if since == version:
            return {'version': version, 'unchanged': True}
        cursor.execute('SELECT payload, revision FROM fy3_results ORDER BY round_no, table_no' if mysql else
                       'SELECT payload, revision FROM results ORDER BY round_no, table_no')
        records = [{**json.loads(row['payload']), 'revision': row['revision']} for row in cursor.fetchall()]
    players = {}
    for record in records:
        for index, entry in enumerate(record['players']):
            seat_key = (record['round'], record['table'], SEATS[index])
            player = players.setdefault(entry['code'] or seat_key, {'code': entry['code'], 'name': '', 'games': 0,
                                                                    'points': 0, 'penalty': 0, 'net': 0, 'total': 0, 'adjustedTotal': 0})
            if not entry['code']:
                player['unlinkedSeat'] = {'round': record['round'], 'table': record['table'], 'seat': SEATS[index]}
            player['name'] = entry['name'] or player['name']
            player['games'] += 1
            for field in ('points', 'penalty', 'net', 'total', 'adjustedTotal'):
                player[field] += cent_points(entry.get(field, entry['total']), field)
    ranking = sorted(players.values(), key=lambda player: (-player['net'], not player['code'], player['code']))
    for index, player in enumerate(ranking):
        tied = index > 0 and player['net'] == ranking[index - 1]['net']
        player['rank'] = ranking[index - 1]['rank'] if tied else index + 1
    for player in ranking:
        for field in ('points', 'penalty', 'net', 'total', 'adjustedTotal'):
            player[field] /= 100
    return {'version': version, 'ranking': ranking, 'records': list(reversed(records))}
