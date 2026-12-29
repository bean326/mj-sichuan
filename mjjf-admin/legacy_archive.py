import json
import re
import sqlite3
from contextlib import closing
from decimal import Decimal
from uuid import uuid4

from competition import CompetitionError, digest, encode
from database import connect, is_mysql
from sichuan import InvalidScore, player_code


def cents(value, label):
    if type(value) not in (int, float, str) or not re.fullmatch(r'[+-]?[0-9]{1,8}(?:\.[0-9]{1,2})?', str(value)):
        raise ValueError(f'旧库 {label} 无效。')
    return int(Decimal(str(value)) * 100)


def decoded(row):
    if not 1 <= row['round_no'] <= 9999 or not 1 <= row['table_no'] <= 9999 or not 1 <= row['revision'] <= 1000001:
        raise ValueError('旧库轮次、桌号或版本超出范围。')
    text = row['payload']
    if not isinstance(text, str) or len(text) > 65536:
        raise ValueError('旧库成绩条目过大或格式有误。')
    payload = json.loads(text)
    if (not isinstance(payload, dict) or (payload.get('round'), payload.get('table')) != (row['round_no'], row['table_no']) or
            not isinstance(payload.get('players'), list) or len(payload['players']) != 4):
        raise ValueError('旧库成绩的轮次、桌号或座位异常。')
    codes = set()
    for player in payload['players']:
        if not isinstance(player, dict):
            raise ValueError('旧库选手资料无效。')
        raw_code = player.get('code')
        code = '' if raw_code == '' else player_code(raw_code)
        if code != player['code'] or code in codes or not isinstance(player.get('name'), str) or len(player['name']) > 40:
            raise ValueError('旧库选手编号重复或资料无效。')
        if code:
            codes.add(code)
        cents(player.get('net', player.get('total')), '局分')
        cents(player.get('adjustedTotal', player.get('total')), '扣后副分')
    return payload


def inspect_source(path):
    source = path.resolve(strict=True)
    if not source.is_file() or source.stat().st_size > 64 * 1024 * 1024:
        raise ValueError('请使用不超过 64 MiB 的旧 SQLite 数据库副本。')
    try:
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as database:
            database.row_factory = sqlite3.Row
            database.execute('PRAGMA query_only = ON')
            database.execute('PRAGMA trusted_schema = OFF')
            database.execute('BEGIN')
            if database.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('旧库完整性检查未通过。')
            names = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if not {'results', 'revisions'} <= names:
                raise ValueError('文件不是受支持的旧计分 SQLite 数据库。')
            tables = {}
            for row in database.execute('SELECT round_no, table_no, revision, payload, saved_at FROM revisions ORDER BY round_no, table_no, revision'):
                key = (row['round_no'], row['table_no'])
                revisions = tables.setdefault(key, [])
                if row['revision'] != len(revisions) + 1 or not isinstance(row['saved_at'], str):
                    raise ValueError('旧库成绩版本不连续或录入时间缺失。')
                revisions.append({'version': row['revision'], 'legacy_saved_at': row['saved_at'], 'score': decoded(row)})
            current = {}
            for row in database.execute('SELECT round_no, table_no, revision, payload FROM results ORDER BY round_no, table_no'):
                key = (row['round_no'], row['table_no'])
                score = decoded(row)
                revisions = tables.get(key)
                if not revisions or revisions[-1]['version'] != row['revision'] or revisions[-1]['score'] != score:
                    raise ValueError('旧库正式结果与最新版本不一致；未导入。')
                current[key] = score
    except (sqlite3.Error, TypeError, IndexError, InvalidScore) as error:
        raise ValueError(f'无法校验旧库：{error}') from error
    if not current:
        raise ValueError('旧库没有可导入的成绩。')
    if set(current) != set(tables):
        raise ValueError('旧库有未对应当前成绩的版本；未导入。')
    entries, seen = {}, set()
    for (round_no, _), score in current.items():
        for player in score['players']:
            code = player['code']
            if not code:
                continue
            if (round_no, code) in seen:
                raise ValueError(f'旧库第 {round_no} 轮有重复排桌编号：{code}。')
            seen.add((round_no, code))
            entry = entries.setdefault(code, {'code': code, 'name': '', 'games': 0, 'points_cents': 0, 'adjusted_cents': 0})
            entry['name'] = player['name'] or entry['name']
            entry['games'] += 1
            entry['points_cents'] += cents(player.get('net', player.get('total')), '局分')
            entry['adjusted_cents'] += cents(player.get('adjustedTotal', player.get('total')), '扣后副分')
    ranking = sorted(entries.values(), key=lambda item: (-item['points_cents'], item['code']))
    for index, entry in enumerate(ranking):
        before = ranking[index - 1] if index else None
        entry['rank'] = before['rank'] if before and before['points_cents'] == entry['points_cents'] else index + 1
    return {'tables': [{'round': key[0], 'table': key[1], 'revisions': revisions} for key, revisions in tables.items()],
            'ranking': ranking}


def archive(path, username, name, contents):
    if not 1 <= len(name.strip()) <= 80:
        raise ValueError('历史赛事名称须为 1–80 个字符。')
    encoded = encode(contents)
    key = digest(encoded)
    archive_id = str(uuid4())
    with connect(path) as database, database:
        owner = database.execute('SELECT id FROM accounts WHERE username = ?', (username,)).fetchone()
        if not owner:
            raise ValueError('目标管理员账号不存在。')
        conflict = 'ON DUPLICATE KEY UPDATE id = id' if is_mysql(path) else 'ON CONFLICT (owner_id, archive_digest) DO NOTHING'
        database.execute(f'''INSERT INTO legacy_archives(id, owner_id, name, archive_digest, contents)
            VALUES (?, ?, ?, ?, ?) {conflict}''', (archive_id, owner['id'], name.strip(), key, encoded))
        row = database.execute('SELECT id FROM legacy_archives WHERE owner_id = ? AND archive_digest = ?',
                               (owner['id'], key)).fetchone()
        return row['id'], row['id'] == archive_id


def owner_archives(path, account_id):
    with connect(path) as database:
        return [dict(row) for row in database.execute('SELECT id, name, imported_at FROM legacy_archives WHERE owner_id = ? ORDER BY imported_at DESC, id',
                                                       (account_id,))]


def owner_archive(path, account_id, archive_id):
    with connect(path) as database:
        row = database.execute('SELECT id, name, imported_at, contents FROM legacy_archives WHERE owner_id = ? AND id = ?',
                               (account_id, archive_id)).fetchone()
        if not row:
            raise CompetitionError('历史赛事不存在。', 404)
        return {**{field: row[field] for field in ('id', 'name', 'imported_at')}, **json.loads(row['contents'])}
