import base64
import hashlib
import hmac
import json
import random
import re
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import guobiao
from database import EVENT_TIME_COLUMNS, USERNAME, connect, is_mysql
from rulesets import DOUBLES, MAX_HANDS, calculate, description, standings
from sichuan import number, player_code


class CompetitionError(Exception):
    def __init__(self, message, status=409, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


EVENT_FIELDS = ('id', 'name', 'ruleset', 'round_count', 'hands_per_round', 'status', 'created_at', *EVENT_TIME_COLUMNS, 'role')
BEIJING = timezone(timedelta(hours=8))


def initialize(path):
    if is_mysql(path):
        return
    with connect(path) as database:
        database.executescript(Path(__file__).with_name('competition_schema.sql').read_text(encoding='utf-8'))


@contextmanager
def write(path, event_id=None, token=None):
    with connect(path) as database, database:
        if is_mysql(path):
            if event_id is None:
                event_id = authorized_round(database, token)['event_id']
            database.execute('SELECT id FROM events WHERE id = ? FOR UPDATE', (event_id,)).fetchone()
        else:
            database.execute('BEGIN IMMEDIATE')
        yield database


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def accessible(database, event_id, account_id):
    event = database.execute('''SELECT events.*, access.role FROM event_access AS access
        JOIN events ON events.id = access.event_id WHERE access.event_id = ? AND access.account_id = ?''',
                             (event_id, account_id)).fetchone()
    if event is None:
        raise CompetitionError('赛事不存在。', 404)
    return event


def owned(database, event_id, account_id):
    event = accessible(database, event_id, account_id)
    if event['role'] != 'owner':
        raise CompetitionError('此操作仅限赛事负责人。', 403)
    return event


def event_summaries(path, account_id, event_id=None, rulesets=None):
    with connect(path) as database:
        if event_id is not None:
            event = accessible(database, event_id, account_id)
            return {field: event[field] for field in EVENT_FIELDS}
        rows = database.execute('''SELECT events.*, access.role FROM event_access AS access
            JOIN events ON events.id = access.event_id WHERE access.account_id = ?
            ORDER BY events.created_at DESC, events.id''', (account_id,))
        return [{field: row[field] for field in EVENT_FIELDS} for row in rows
                if rulesets is None or row['ruleset'] in rulesets]


def event_schedule(payload):
    times = []
    for field, label in (('planned_start_at', '计划开赛时间'), ('planned_end_at', '计划结束时间')):
        value = payload.get(field)
        if value is None:
            times.append(None)
            continue
        try:
            if not isinstance(value, str) or not re.fullmatch(r'20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}', value):
                raise ValueError
            times.append(datetime.fromisoformat(value).replace(tzinfo=BEIJING).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'))
        except ValueError:
            raise CompetitionError(f'请输入有效的{label}（北京时间，2000–2099 年）。', 422) from None
    start, end = times
    if end and (not start or end <= start):
        raise CompetitionError('计划结束时间必须晚于计划开赛时间。', 422)
    return start, end


def save_schedule(path, account_id, event_id, payload):
    with write(path, event_id) as database:
        owned(database, event_id, account_id)
        start, end = event_schedule(payload)
        database.execute('UPDATE events SET planned_start_at = ?, planned_end_at = ? WHERE id = ?', (start, end, event_id))
        audit(database, event_id, account_id, 'schedule', {'planned_start_at': start, 'planned_end_at': end})


def reviewers(path, account_id, event_id):
    with connect(path) as database:
        owned(database, event_id, account_id)
        return [row['username'] for row in database.execute('''SELECT accounts.username FROM event_reviewers
            JOIN accounts ON accounts.id = event_reviewers.account_id WHERE event_id = ? ORDER BY username''', (event_id,))]


def set_reviewer(path, account_id, event_id, username, grant):
    if not isinstance(username, str) or not USERNAME.fullmatch(username):
        raise CompetitionError('请输入有效的已有账号。', 422)
    with write(path, event_id) as database:
        owned(database, event_id, account_id)
        account = database.execute('SELECT id FROM accounts WHERE username = ?', (username,)).fetchone()
        if account is None:
            raise CompetitionError('账号不存在，请先创建协管的独立账号。', 404)
        target = account['id']
        if target == account_id:
            raise CompetitionError('赛事负责人不需要协管授权。', 422)
        if grant:
            changed = not database.execute('SELECT 1 FROM event_reviewers WHERE event_id = ? AND account_id = ?',
                                           (event_id, target)).fetchone()
            if changed:
                database.execute('INSERT INTO event_reviewers(event_id, account_id) VALUES (?, ?)', (event_id, target))
        else:
            changed = database.execute('DELETE FROM event_reviewers WHERE event_id = ? AND account_id = ?',
                                       (event_id, target)).rowcount
            if changed:
                database.execute('DELETE FROM notice_reads WHERE event_id = ? AND account_id = ?', (event_id, target))
        if changed:
            audit(database, event_id, account_id, 'grant_reviewer' if grant else 'revoke_reviewer', {'username': username})


def roster(database, event_id, codes=None):
    query = '''SELECT participants.code, participants.name, member.team_code, member.team_name
        FROM participants LEFT JOIN team_members AS member ON member.event_id = participants.event_id AND member.player_code = participants.code
        WHERE participants.event_id = ?'''
    parameters = [event_id]
    if codes is not None:
        if not codes:
            return []
        query += f' AND participants.code IN ({", ".join("?" for _code in codes)})'
        parameters.extend(codes)
    rows = database.execute(query + ' ORDER BY participants.code', parameters)
    return [{field: value for field, value in dict(row).items() if value is not None} for row in rows]


def display_name(value, label):
    name = value.strip() if isinstance(value, str) else ''
    if not 1 <= len(name) <= 40 or any(ord(symbol) < 32 for symbol in name):
        raise CompetitionError(f'{label}须为 1–40 个可显示字符。', 422)
    return name


def normalized_roster(players, ruleset):
    if not isinstance(players, list) or not 1 <= len(players) <= 2000:
        raise CompetitionError('请输入 1–2000 名选手。', 422)
    normalized = {}
    teams = {}
    for index, player in enumerate(players, 1):
        if not isinstance(player, dict):
            raise CompetitionError(f'第 {index} 名选手资料格式不正确。', 422)
        code = player_code(player.get('code'))
        if code in normalized:
            raise CompetitionError(f'选手编号 {code} 重复。', 422)
        entry = {'code': code, 'name': display_name(player.get('name'), f'{code} 的姓名')}
        if ruleset == DOUBLES:
            team_code = player_code(player.get('team_code'))
            team_name = display_name(player.get('team_name'), f'{team_code} 的队名')
            team = teams.setdefault(team_code, {'name': team_name, 'members': []})
            if team['name'] != team_name:
                raise CompetitionError(f'队伍 {team_code} 的队名不一致。', 422)
            team['members'].append(code)
            entry.update(team_code=team_code, team_name=team_name)
        normalized[code] = entry
    if ruleset == DOUBLES and (len(teams) < 2 or any(len(team['members']) != 2 for team in teams.values())):
        raise CompetitionError('川麻双打至少需要两队，每队必须恰有两名固定搭档。', 422)
    return list(normalized.values())


def save_roster(path, account_id, event_id, players):
    with write(path, event_id) as database:
        event = owned(database, event_id, account_id)
        normalized = normalized_roster(players, event['ruleset'])
        if database.execute('SELECT 1 FROM event_rounds WHERE event_id = ? LIMIT 1', (event_id,)).fetchone():
            raise CompetitionError('已有排座，请先删除所有草稿排座再修改名单。')
        database.execute('DELETE FROM participants WHERE event_id = ?', (event_id,))
        database.executemany('INSERT INTO participants VALUES (?, ?, ?)',
                             [(event_id, player['code'], player['name']) for player in normalized])
        if event['ruleset'] == DOUBLES:
            database.executemany('INSERT INTO team_members VALUES (?, ?, ?, ?)',
                                 [(event_id, player['code'], player['team_code'], player['team_name']) for player in normalized])
        return roster(database, event_id)


def round_row(database, event_id, round_no):
    row = database.execute('SELECT * FROM event_rounds WHERE event_id = ? AND number = ?', (event_id, round_no)).fetchone()
    if row is None:
        raise CompetitionError('此轮尚未排座。', 404)
    return row


def round_tables(database, event_id, round_no):
    players = {player['code']: player for player in roster(database, event_id)}
    rows = database.execute('SELECT * FROM round_tables WHERE event_id = ? AND round_number = ? ORDER BY table_number',
                            (event_id, round_no)).fetchall()
    return [{'table': row['table_number'], 'players': [players[code] for code in json.loads(row['seat_codes'])],
             'resolved_reason': row['resolved_reason']} for row in rows]


def round_table(database, key):
    row = database.execute('''SELECT seat_codes, resolved_reason FROM round_tables
        WHERE event_id = ? AND round_number = ? AND table_number = ?''', key).fetchone()
    if row is None or row['resolved_reason']:
        raise CompetitionError('此桌不存在或已作裁决。', 404)
    codes = json.loads(row['seat_codes'])
    players = {player['code']: player for player in roster(database, key[0], codes)}
    return [players[code] for code in codes]


def save_seats(path, account_id, event_id, round_no, payload):
    with write(path, event_id) as database:
        event = owned(database, event_id, account_id)
        number(round_no, '轮次', 1, event['round_count'])
        existing = database.execute('SELECT state, seat_revision FROM event_rounds WHERE event_id = ? AND number = ?',
                                    (event_id, round_no)).fetchone()
        if existing and existing['state'] != 'draft':
            raise CompetitionError('本轮排座已经生效，不可改写。')
        players = {player['code']: player for player in roster(database, event_id)}
        eligible = set(players)
        doubles = event['ruleset'] == DOUBLES
        byes = payload.get('byes', [])
        if not isinstance(byes, list) or len(byes) > 2000:
            raise CompetitionError('轮空名单格式错误。', 422)
        bye_codes = [player_code(code) for code in byes]
        skipped = set(bye_codes)
        if len(skipped) != len(bye_codes) or not skipped.issubset(eligible):
            raise CompetitionError('轮空编号必须来自本赛事且不得重复。', 422)
        teams = {}
        if doubles:
            for code, player in players.items():
                teams.setdefault(player['team_code'], []).append(code)
            if any(sum(code in skipped for code in members) == 1 for members in teams.values()):
                raise CompetitionError('川麻双打轮空须登记同一队的两名搭档。', 422)
        tables = payload.get('tables')
        if 'seed' in payload:
            seed = number(payload['seed'], '抽签种子', 0, 2147483647)
            active = sorted(eligible - skipped)
            if not active or len(active) % 4:
                raise CompetitionError('请明确设置轮空名单，保证参与抽签的选手人数为 4 的倍数。', 422)
            generator = random.Random(seed)
            if doubles:
                pairs = [sorted(teams[team]) for team in sorted(teams) if teams[team][0] not in skipped]
                generator.shuffle(pairs)
                for pair in pairs:
                    generator.shuffle(pair)
                tables = [{'table': offset // 2 + 1, 'codes': [code for seats in zip(*pairs[offset:offset + 2]) for code in seats]}
                          for offset in range(0, len(pairs), 2)]
            else:
                generator.shuffle(active)
                tables = [{'table': offset // 4 + 1, 'codes': active[offset:offset + 4]} for offset in range(0, len(active), 4)]
        if not isinstance(tables, list) or not tables or len(tables) > 500:
            raise CompetitionError('请填写每桌的座位。', 422)
        seated, assignments = set(), {}
        for table in tables:
            if not isinstance(table, dict):
                raise CompetitionError('桌号或座位格式不正确。', 422)
            table_no = number(table.get('table'), '桌号', 1, 9999)
            codes = table.get('codes')
            if table_no in assignments or not isinstance(codes, list) or len(codes) != 4:
                raise CompetitionError('桌号不可重复，每桌必须有四位选手。', 422)
            assignments[table_no] = [player_code(code) for code in codes]
            for code in assignments[table_no]:
                if code in seated:
                    raise CompetitionError(f'选手 {code} 在本轮重复排座。', 422)
                seated.add(code)
        for code in bye_codes:
            if code in seated:
                raise CompetitionError(f'轮空选手 {code} 被重复安排。', 422)
            seated.add(code)
        if seated != eligible:
            raise CompetitionError('所有选手必须有且只有一个座位或明确登记为轮空。', 422)
        if doubles:
            for table_no, codes in assignments.items():
                east, south, west, north = [players[code]['team_code'] for code in codes]
                if east != west or south != north or east == south:
                    raise CompetitionError(f'{table_no} 桌必须由两支完整队伍对打，搭档分别坐东西或南北。', 422)
        revision = existing['seat_revision'] + 1 if existing else 1
        if existing:
            database.execute('UPDATE event_rounds SET seat_revision = ? WHERE event_id = ? AND number = ?',
                             (revision, event_id, round_no))
            database.execute('DELETE FROM round_tables WHERE event_id = ? AND round_number = ?', (event_id, round_no))
        else:
            database.execute('INSERT INTO event_rounds(event_id, number) VALUES (?, ?)', (event_id, round_no))
        database.executemany('INSERT INTO round_tables(event_id, round_number, table_number, seat_codes) VALUES (?, ?, ?, ?)',
                             [(event_id, round_no, table_no, encode(codes)) for table_no, codes in assignments.items()])
        audit(database, event_id, account_id, 'save_seats', {'round': round_no, 'seat_revision': revision, 'byes': bye_codes})
        return {'round': round_no, 'seat_revision': revision, 'tables': round_tables(database, event_id, round_no)}


def delete_draft(path, account_id, event_id, round_no):
    with write(path, event_id) as database:
        owned(database, event_id, account_id)
        if round_row(database, event_id, round_no)['state'] != 'draft':
            raise CompetitionError('仅可删除尚未生效的草稿排座。')
        database.execute('DELETE FROM round_tables WHERE event_id = ? AND round_number = ?', (event_id, round_no))
        database.execute('DELETE FROM event_rounds WHERE event_id = ? AND number = ?', (event_id, round_no))
        audit(database, event_id, account_id, 'delete_draft', {'round': round_no})


def complete_legacy_plan(path, account_id, event_id, hands):
    with write(path, event_id) as database:
        event = owned(database, event_id, account_id)
        if event['status'] != 'draft' or event['hands_per_round'] is not None:
            raise CompetitionError('仅可为尚未开赛、未设置副数的旧草稿补填计划。')
        number(hands, '每局计划副数', 1, MAX_HANDS[event['ruleset']])
        database.execute('UPDATE events SET hands_per_round = ? WHERE id = ?', (hands, event_id))
        audit(database, event_id, account_id, 'complete_plan', {'hands_per_round': hands})


def audit(database, event_id, account_id, action, contents):
    database.execute('INSERT INTO audit_events(event_id, account_id, action, contents) VALUES (?, ?, ?, ?)',
                     (event_id, account_id, action, encode(contents)))


def reason_text(value):
    reason = value.strip() if isinstance(value, str) else ''
    if not 1 <= len(reason) <= 250:
        raise CompetitionError('需要填写 1–250 字的原因。', 422)
    return reason


def derive_link(secret, event_id, round_no, nonce):
    context = f'mjjf-round-link-v1:{event_id}:{round_no}:{nonce}'.encode('ascii')
    return base64.urlsafe_b64encode(hmac.digest(secret, context, 'sha256')).decode('ascii').rstrip('=')


def current_link(path, account_id, event_id, round_no, secret):
    with connect(path) as database:
        owned(database, event_id, account_id)
        state = database.execute('''SELECT event_rounds.state, event_rounds.token_digest, round_link_nonces.nonce
            FROM event_rounds LEFT JOIN round_link_nonces ON round_link_nonces.event_id = event_rounds.event_id
              AND round_link_nonces.round_number = event_rounds.number
            WHERE event_rounds.event_id = ? AND event_rounds.number = ?''', (event_id, round_no)).fetchone()
        if state is None or state['state'] != 'open' or not state['token_digest']:
            raise CompetitionError('本轮未开放扫码交分。', 404)
        token = derive_link(secret, event_id, round_no, state['nonce']) if state['nonce'] else None
        if not token or not hmac.compare_digest(digest(token), state['token_digest']):
            raise CompetitionError('当前二维码无法恢复，原二维码仍可使用。没有原二维码时，请重生成并重新发放。')
        return {'round': round_no, 'token': token}


def issue_link(path, account_id, event_id, round_no, action, secret, reason=None, allow_upload=False):
    with write(path, event_id) as database:
        event = owned(database, event_id, account_id)
        if action == 'open':
            if event['status'] == 'draft' and event['hands_per_round'] is None:
                raise CompetitionError('请先确定每局计划副数。')
            if not database.execute('SELECT 1 FROM participants WHERE event_id = ? LIMIT 1', (event_id,)).fetchone():
                raise CompetitionError('请先录入或导入选手名单。')
        current = round_row(database, event_id, round_no)
        if action == 'open' and not database.execute('SELECT 1 FROM round_tables WHERE event_id = ? AND round_number = ? LIMIT 1',
                                                     (event_id, round_no)).fetchone():
            raise CompetitionError('请先保存本轮排座。')
        expected = {'open': 'draft', 'rotate': 'open', 'pause': 'open', 'reopen': 'locked'}[action]
        if current['state'] != expected:
            raise CompetitionError('轮次当前状态不允许此操作。')
        if action not in ('rotate', 'pause') and database.execute('SELECT 1 FROM event_rounds WHERE event_id = ? AND state = ?',
                                                   (event_id, 'open')).fetchone():
            raise CompetitionError('本赛事已有一轮正在收集成绩，请先锁定。')
        earlier = database.execute('SELECT COUNT(*) AS count FROM event_rounds WHERE event_id = ? AND number < ? AND state = ?',
                                   (event_id, round_no, 'locked')).fetchone()['count']
        if earlier != round_no - 1:
            raise CompetitionError('请先从第一轮开始，按顺序完成前面的轮次。')
        if action == 'reopen':
            reason = reason_text(reason)
            database.execute('UPDATE ranking_snapshots SET invalidated = 1 WHERE event_id = ? AND round_number >= ?',
                             (event_id, round_no))
        if action == 'pause' and not current['token_digest']:
            return {'round': round_no, 'token': None, 'seat_revision': current['seat_revision']}
        nonce = secrets.token_hex(32) if action in ('open', 'rotate') or action == 'reopen' and allow_upload else None
        token = derive_link(secret, event_id, round_no, nonce) if nonce else None
        database.execute('DELETE FROM round_link_nonces WHERE event_id = ? AND round_number = ?', (event_id, round_no))
        if nonce:
            database.execute('INSERT INTO round_link_nonces(event_id, round_number, nonce) VALUES (?, ?, ?)',
                             (event_id, round_no, nonce))
        database.execute('UPDATE event_rounds SET state = ?, token_digest = ? WHERE event_id = ? AND number = ?',
                         ('open', digest(token) if token else None, event_id, round_no))
        if action == 'open' and round_no == 1 and event['status'] == 'draft':
            database.execute('UPDATE events SET status = ?, started_at = CURRENT_TIMESTAMP WHERE id = ?', ('running', event_id))
        else:
            database.execute('UPDATE events SET status = ? WHERE id = ?', ('running', event_id))
        audit(database, event_id, account_id, action, {'round': round_no, 'reason': reason, 'allow_upload': token is not None})
        return {'round': round_no, 'token': token, 'seat_revision': current['seat_revision']}


def authorized_round(database, token):
    if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        raise CompetitionError('交分链接无效或已关闭。', 401)
    row = database.execute('''SELECT event_rounds.*, events.name AS event_name, events.ruleset, events.hands_per_round
                              FROM event_rounds JOIN events ON events.id = event_rounds.event_id
                              WHERE token_digest = ? AND state = 'open' ''', (digest(token),)).fetchone()
    if row is None:
        raise CompetitionError('交分链接已停用或本轮已结束。', 401)
    return row


def upload_info(path, token):
    with connect(path) as database:
        current = authorized_round(database, token)
        tables = round_tables(database, current['event_id'], current['number'])
        return {'event_name': current['event_name'], 'round': current['number'], 'seat_revision': current['seat_revision'],
                'scoring': description(current['ruleset']), 'hands_per_round': current['hands_per_round'],
                'tables': [{key: value for key, value in table.items() if key != 'resolved_reason'}
                           for table in tables if not table['resolved_reason']]}


def upload_ruleset(path, token):
    with connect(path) as database:
        return authorized_round(database, token)['ruleset']


def add_submission(path, payload, *, token=None, account_id=None, event_id=None):
    try:
        request_id = str(UUID(str(payload.get('request_id'))))
    except ValueError:
        raise CompetitionError('提交请求编号无效。', 422) from None
    round_no = number(payload.get('round'), '轮次', 1, 100)
    table_no = number(payload.get('table'), '桌号', 1, 9999)
    seat_revision = number(payload.get('seat_revision'), '排座版本', 1, 2147483647)
    with write(path, event_id, token) as database:
        if account_id is None:
            current = authorized_round(database, token)
            event_id = current['event_id']
            event = current
        else:
            event = owned(database, event_id, account_id)
            current = round_row(database, event_id, round_no)
            manual_reason = reason_text(payload.get('manual_reason', payload.get('decision_reason')))
        if current['state'] != 'open' or current['number'] != round_no or current['seat_revision'] != seat_revision:
            raise CompetitionError('轮次或排座已变更，请重新打开扫码页面。')
        key = (event_id, round_no, table_no)
        seats = round_table(database, key)
        if account_id is None:
            payload = {**payload, 'players': seats}
        prior = database.execute('''SELECT submissions.* FROM submission_requests
            JOIN submissions ON submissions.id = submission_requests.submission_id
            WHERE submission_requests.event_id = ? AND request_id = ?''', (event_id, request_id)).fetchone()
        hands = None
        if account_id is None and 'mcr_revision' in payload:
            guobiao.require_mcr(current)
            # 网络中断后同一请求可以重试，重试只核对原始快照。
            hands = (json.loads(prior['score']).get('mcr_hands') if prior
                     else guobiao.editable(database, key, payload['mcr_revision']))
            if not hands:
                raise CompetitionError('请先记录至少一盘。', 422)
            payload['totals'] = guobiao.totals(hands)
        calculated = calculate(event['ruleset'], payload, seats,
                               administrator=account_id is not None, hands_per_round=event['hands_per_round'])
        if hands:
            calculated['mcr_hands'] = hands
            calculated['mcr_revision'] = payload['mcr_revision']
        score = encode(calculated)
        score_digest = digest(score)
        fresh = False
        if prior:
            if (prior['round_number'], prior['table_number'], prior['score_digest']) != (round_no, table_no, score_digest):
                raise CompetitionError('该请求编号已用于另一份成绩，请发起新提交。')
            submission_id = prior['id']
        else:
            official = official_table(database, key)
            if account_id is not None and 'expected_revision' in payload:
                expected = number(payload['expected_revision'], '当前正式版本', 0, 2147483647)
                if expected != (official['revision'] if official else 0):
                    raise CompetitionError('正式成绩已变化，请重新打开补录表核对。')
            official_id = official['submission_id'] if official else None
            candidates = database.execute('''SELECT id, score_digest FROM submissions WHERE event_id = ? AND round_number = ?
                AND table_number = ? AND (state = 'pending' OR id = ?) ORDER BY id DESC''', (*key, official_id)).fetchall()
            same = next((candidate for candidate in candidates if candidate['score_digest'] == score_digest), None)
            if same:
                submission_id = same['id']
            else:
                if candidates and payload.get('accept_correction') is not True:
                    raise CompetitionError('该桌已有成绩，是否另提交一份更正申请？', code='correction_required')
                if is_mysql(path):
                    database.execute('SELECT id FROM submission_order WHERE id = 1 FOR UPDATE').fetchone()
                result = database.execute('''INSERT INTO submissions(event_id, round_number, table_number, seat_revision,
                    score, score_digest, kind) VALUES (?, ?, ?, ?, ?, ?, ?)''',
                    (*key, seat_revision, score, score_digest, 'correction' if candidates else 'new'))
                submission_id = result.lastrowid
                fresh = True
                if account_id is not None:
                    database.execute('INSERT INTO manual_submissions(submission_id, reason) VALUES (?, ?)',
                                     (submission_id, manual_reason))
                    audit(database, event_id, account_id, 'manual_submission', {'submission': submission_id, 'reason': manual_reason})
            database.execute('INSERT INTO submission_requests VALUES (?, ?, ?)', (event_id, request_id, submission_id))
        if hands and not prior:
            database.execute('''UPDATE mcr_table_records SET revision = revision + 1, submission_id = ?
                WHERE event_id = ? AND round_number = ? AND table_number = ?''', (submission_id, *key))
        return {'receipt': submission_id, 'round': round_no, 'table': table_no, 'new': fresh}


def official_table(database, key):
    return database.execute('''SELECT official_results.revision, official_results.submission_id, submissions.score
        FROM official_results JOIN submissions ON submissions.id = official_results.submission_id
        WHERE official_results.event_id = ? AND official_results.round_number = ? AND official_results.table_number = ?
        ORDER BY revision DESC LIMIT 1''', key).fetchone()


def official_revisions(database, event_id, round_no):
    rows = database.execute('''SELECT table_number, MAX(revision) AS revision FROM official_results WHERE event_id = ?
        AND round_number = ? GROUP BY table_number''', (event_id, round_no))
    return {row['table_number']: row['revision'] for row in rows}


def manual_score_template(path, account_id, event_id, round_no, table_no):
    with connect(path) as database:
        owned(database, event_id, account_id)
        current = round_row(database, event_id, round_no)
        if current['state'] != 'open':
            raise CompetitionError('请先开放或重开本轮再补录。')
        table = database.execute('SELECT resolved_reason FROM round_tables WHERE event_id = ? AND round_number = ? AND table_number = ?',
                                 (event_id, round_no, table_no)).fetchone()
        if table is None or table['resolved_reason']:
            raise CompetitionError('此桌不存在或已作裁决。', 404)
        current_score = official_table(database, (event_id, round_no, table_no))
        return {'official_revision': current_score['revision'] if current_score else 0,
                'score': json.loads(current_score['score']) if current_score else None}


def review_item(database, event_id, submission_id, details=False):
    candidate = database.execute('SELECT * FROM submissions WHERE event_id = ? AND id = ?',
                                 (event_id, submission_id)).fetchone()
    if candidate is None:
        raise CompetitionError('该提交不存在。', 404)
    output = {field: candidate[field] for field in ('id', 'round_number', 'table_number', 'state', 'kind', 'created_at')}
    if details:
        previous = official_table(database, (event_id, candidate['round_number'], candidate['table_number']))
        manual = database.execute('SELECT reason FROM manual_submissions WHERE submission_id = ?', (submission_id,)).fetchone()
        output.update(score=json.loads(candidate['score']), official_revision=previous['revision'] if previous else 0,
                      official_score=json.loads(previous['score']) if previous else None,
                      manual_reason=manual['reason'] if manual else None)
    return output


def review(path, account_id, event_id, submission_id, payload):
    action = payload.get('action')
    if action not in ('approve', 'reject'):
        raise CompetitionError('请选择采纳或退回。', 422)
    with write(path, event_id) as database:
        accessible(database, event_id, account_id)
        candidate = review_item(database, event_id, submission_id)
        round_no, table_no = candidate['round_number'], candidate['table_number']
        current = round_row(database, event_id, round_no)
        if candidate['state'] != 'pending' or current['state'] != 'open':
            raise CompetitionError('该提交已处理或本轮已锁定，请刷新。')
        if action == 'reject':
            reason = reason_text(payload.get('reason'))
            database.execute('UPDATE submissions SET state = ? WHERE id = ?', ('rejected', submission_id))
            audit(database, event_id, account_id, action, {'submission': submission_id, 'reason': reason})
        else:
            key = (event_id, round_no, table_no)
            previous = official_table(database, key)
            previous_revision = previous['revision'] if previous else 0
            expected = number(payload.get('expected_revision'), '当前正式版本', 0, 2147483647)
            if expected != previous_revision:
                raise CompetitionError('正式成绩已发生变化，请刷新对照后再采纳。')
            reason = reason_text(payload.get('reason')) if previous else None
            revision = previous_revision + 1
            database.execute('''INSERT INTO official_results(event_id, round_number, table_number, revision,
                submission_id, reviewer_id) VALUES (?, ?, ?, ?, ?, ?)''', (*key, revision, submission_id, account_id))
            if previous:
                database.execute('UPDATE submissions SET state = ? WHERE id = ?', ('superseded', previous['submission_id']))
            database.execute('UPDATE submissions SET state = ? WHERE id = ?', ('approved', submission_id))
            audit(database, event_id, account_id, action, {'submission': submission_id, 'reason': reason, 'revision': revision})
        return review_item(database, event_id, submission_id, details=True)


def resolve_table(path, account_id, event_id, round_no, table_no, raw_reason):
    reason = reason_text(raw_reason)
    with write(path, event_id) as database:
        owned(database, event_id, account_id)
        if round_row(database, event_id, round_no)['state'] != 'open':
            raise CompetitionError('仅可为正在收集的轮次登记裁决。')
        key = (event_id, round_no, table_no)
        if official_table(database, key) or database.execute('''SELECT 1 FROM submissions WHERE event_id = ?
                AND round_number = ? AND table_number = ? AND state = 'pending' ''', key).fetchone():
            raise CompetitionError('该桌已有正式成绩或待审核提交，不能直接登记无成绩。')
        updated = database.execute('''UPDATE round_tables SET resolved_reason = ? WHERE event_id = ?
                                   AND round_number = ? AND table_number = ? AND resolved_reason IS NULL''', (reason, *key))
        if updated.rowcount != 1:
            raise CompetitionError('桌号不存在或已登记裁决。', 404)
        audit(database, event_id, account_id, 'resolve_no_score', {'round': round_no, 'table': table_no, 'reason': reason})
        return {'round': round_no, 'table': table_no, 'resolved_reason': reason}


def restore_table(path, account_id, event_id, round_no, table_no, raw_reason):
    with write(path, event_id) as database:
        owned(database, event_id, account_id)
        reason = reason_text(raw_reason)
        if round_row(database, event_id, round_no)['state'] != 'open':
            raise CompetitionError('仅可为正在收集的轮次撤销裁决；已锁榜请先重开本轮。')
        key = (event_id, round_no, table_no)
        previous = database.execute('''SELECT resolved_reason FROM round_tables WHERE event_id = ?
            AND round_number = ? AND table_number = ?''', key).fetchone()
        if previous is None or not previous['resolved_reason']:
            raise CompetitionError('桌号不存在或该桌未登记无成绩裁决。', 404)
        database.execute('''UPDATE round_tables SET resolved_reason = NULL WHERE event_id = ?
            AND round_number = ? AND table_number = ?''', key)
        audit(database, event_id, account_id, 'restore_no_score', {'round': round_no, 'table': table_no,
              'reason': reason, 'previous_reason': previous['resolved_reason']})
        return {'round': round_no, 'table': table_no, 'resolved_reason': None}


def current_ranking(database, event_id, round_no, ruleset):
    rows = database.execute('''SELECT formal.round_number, formal.table_number, formal.revision, submissions.score
        FROM official_results AS formal JOIN submissions ON submissions.id = formal.submission_id
        WHERE formal.event_id = ? AND formal.round_number <= ? AND formal.revision = (
            SELECT MAX(previous.revision) FROM official_results AS previous WHERE previous.event_id = formal.event_id
                AND previous.round_number = formal.round_number AND previous.table_number = formal.table_number)
        ORDER BY formal.round_number, formal.table_number''', (event_id, round_no)).fetchall()
    scores = [(row['round_number'], json.loads(row['score'])) for row in rows]
    return {'round': round_no, 'scoring': description(ruleset),
            'round_ranking': standings(ruleset, (score for round_number, score in scores if round_number == round_no)),
            'cumulative_ranking': standings(ruleset, (score for _, score in scores)),
            'result_versions': [{key: row[key] for key in ('round_number', 'table_number', 'revision')} for row in rows]}


def lock_round(path, account_id, event_id, round_no):
    with write(path, event_id) as database:
        event = owned(database, event_id, account_id)
        state = round_row(database, event_id, round_no)['state']
        if state == 'draft':
            raise CompetitionError('请先开放本轮交分。')
        if state == 'locked':
            stale = database.execute('''SELECT invalidated FROM ranking_snapshots WHERE event_id = ? AND round_number = ?
                ORDER BY version DESC LIMIT 1''', (event_id, round_no)).fetchone()
            if not stale or not stale['invalidated']:
                raise CompetitionError('本轮已确认锁定。')
        previous = database.execute('''SELECT COUNT(DISTINCT round_number) AS count FROM ranking_snapshots WHERE event_id = ?
             AND round_number < ? AND invalidated = 0''', (event_id, round_no)).fetchone()['count']
        if previous != round_no - 1:
            raise CompetitionError('请先确认前面轮次的榜单。')
        pending = database.execute('''SELECT 1 FROM submissions WHERE event_id = ? AND round_number = ?
            AND state = 'pending' LIMIT 1''', (event_id, round_no)).fetchone()
        if pending:
            raise CompetitionError('本轮仍有待审核的提交或更正申请。')
        official = official_revisions(database, event_id, round_no)
        required = database.execute('''SELECT table_number FROM round_tables WHERE event_id = ? AND round_number = ?
            AND resolved_reason IS NULL ORDER BY table_number''', (event_id, round_no))
        missing = [row['table_number'] for row in required if row['table_number'] not in official]
        if missing:
            raise CompetitionError(f'仍有桌次缺少正式成绩：{", ".join(map(str, missing))}。')
        snapshot = current_ranking(database, event_id, round_no, event['ruleset'])
        version = database.execute('''SELECT COALESCE(MAX(version), 0) + 1 AS next_version FROM ranking_snapshots
            WHERE event_id = ? AND round_number = ?''', (event_id, round_no)).fetchone()['next_version']
        database.execute('''INSERT INTO ranking_snapshots(event_id, round_number, version, contents, confirmed_by)
                            VALUES (?, ?, ?, ?, ?)''', (event_id, round_no, version, encode(snapshot), account_id))
        database.execute('UPDATE event_rounds SET state = ?, token_digest = NULL WHERE event_id = ? AND number = ?',
                         ('locked', event_id, round_no))
        database.execute('DELETE FROM round_link_nonces WHERE event_id = ? AND round_number = ?', (event_id, round_no))
        count = database.execute('''SELECT COUNT(DISTINCT round_number) AS count FROM ranking_snapshots
                                 WHERE event_id = ? AND invalidated = 0''', (event_id,)).fetchone()['count']
        database.execute('UPDATE events SET status = ? WHERE id = ?',
                         ('finished' if count == event['round_count'] else 'running', event_id))
        audit(database, event_id, account_id, 'lock_round', {'round': round_no, 'version': version})
        return {**snapshot, 'version': version, 'invalidated': False}


def ranking(path, account_id, event_id, round_no, version=None):
    with connect(path) as database:
        ruleset = accessible(database, event_id, account_id)['ruleset']
        round_row(database, event_id, round_no)
        query = '''SELECT version, invalidated, contents, created_at FROM ranking_snapshots WHERE event_id = ? AND round_number = ?'''
        arguments = [event_id, round_no]
        if version is not None:
            query += ' AND version = ?'
            arguments.append(version)
        snapshot = database.execute(query + ' ORDER BY version DESC LIMIT 1', arguments).fetchone()
        if version is None:
            versions = database.execute('''SELECT version, invalidated, created_at FROM ranking_snapshots
                WHERE event_id = ? AND round_number = ? ORDER BY version DESC''', (event_id, round_no))
            return {'preview': current_ranking(database, event_id, round_no, ruleset), 'published': snapshot_view(snapshot),
                    'versions': [dict(row) for row in versions]}
        if not snapshot:
            raise CompetitionError('该榜单版本不存在。', 404)
        return snapshot_view(snapshot)


def snapshot_view(snapshot):
    return ({**json.loads(snapshot['contents']), 'version': snapshot['version'], 'published_at': snapshot['created_at'],
             'invalidated': bool(snapshot['invalidated'])} if snapshot else None)


def event_details(path, account_id, event_id):
    with connect(path) as database:
        event = accessible(database, event_id, account_id)
        rounds = database.execute('''SELECT number, state, seat_revision, token_digest IS NOT NULL AS accepts_upload
            FROM event_rounds WHERE event_id = ? ORDER BY number''',
                                  (event_id,)).fetchall()
        details = []
        for current in rounds:
            round_no = current['number']
            tables = round_tables(database, event_id, round_no)
            pending = database.execute('''SELECT table_number, COUNT(*) AS count FROM submissions
                WHERE event_id = ? AND round_number = ? AND state = 'pending' GROUP BY table_number''',
                                       (event_id, round_no)).fetchall()
            counts = {row['table_number']: row['count'] for row in pending}
            latest = database.execute('''SELECT version, invalidated FROM ranking_snapshots WHERE event_id = ?
                AND round_number = ? ORDER BY version DESC LIMIT 1''', (event_id, round_no)).fetchone()
            official = official_revisions(database, event_id, round_no)
            for table in tables:
                table.update(official_revision=official.get(table['table'], 0), pending=counts.get(table['table'], 0))
            details.append({**dict(current), 'tables': tables, 'snapshot': dict(latest) if latest else None})
        return {**{field: event[field] for field in EVENT_FIELDS}, 'scoring': description(event['ruleset']),
                'players': roster(database, event_id), 'rounds': details}


def submissions(path, account_id, event_id, submission_id=None, round_no=None, before=None):
    with connect(path) as database:
        accessible(database, event_id, account_id)
        if submission_id is not None:
            return review_item(database, event_id, submission_id, details=True)
        records = '''SELECT id, round_number, table_number, state, kind, created_at FROM submissions
            WHERE event_id = ? AND round_number = ?'''
        parameters = (event_id, round_no)
        if before is not None:
            records += ' AND id < ?'
            parameters = (*parameters, before)
        rows = database.execute(records + ' ORDER BY id DESC LIMIT 501', parameters).fetchall()
        page = rows[:500]
        return {'submissions': [dict(row) for row in page], 'before': page[-1]['id'] if len(rows) > len(page) else None}


def notices(path, account_id, event_id, after=None):
    with connect(path) as database:
        accessible(database, event_id, account_id)
        read_row = database.execute('SELECT through_id FROM notice_reads WHERE account_id = ? AND event_id = ?',
                                    (account_id, event_id)).fetchone()
        marker = read_row['through_id'] if read_row else 0
        after = marker if after is None else after
        rows = database.execute('''SELECT id, round_number, table_number, kind, created_at FROM submissions
            WHERE event_id = ? AND id > ? ORDER BY id LIMIT 100''', (event_id, after)).fetchall()
        unread = database.execute('SELECT COUNT(*) AS count FROM submissions WHERE event_id = ? AND id > ?',
                                  (event_id, marker)).fetchone()['count']
        pending = database.execute('SELECT COUNT(*) AS count FROM submissions WHERE event_id = ? AND state = ?',
                                   (event_id, 'pending')).fetchone()['count']
        return {'notices': [dict(row) for row in rows], 'unread': unread, 'pending': pending,
                'cursor': rows[-1]['id'] if rows else after}


def mark_notices(path, account_id, event_id, through):
    with write(path, event_id) as database:
        accessible(database, event_id, account_id)
        if not database.execute('SELECT 1 FROM submissions WHERE event_id = ? AND id = ?', (event_id, through)).fetchone():
            raise CompetitionError('提醒不存在。', 404)
        if is_mysql(path):
            database.execute('''INSERT INTO notice_reads VALUES (?, ?, ?)
                ON DUPLICATE KEY UPDATE through_id = GREATEST(through_id, ?)''', (account_id, event_id, through, through))
        else:
            database.execute('''INSERT INTO notice_reads VALUES (?, ?, ?) ON CONFLICT (account_id, event_id)
                DO UPDATE SET through_id = excluded.through_id WHERE notice_reads.through_id < excluded.through_id''',
                             (account_id, event_id, through))


def account_notices(path, account_id, after, rulesets=None):
    scope = ' AND events.ruleset IN (' + ','.join('?' for _ in rulesets) + ')' if rulesets else ''
    with connect(path) as database:
        rows = database.execute('''WITH visible AS (
                SELECT access.event_id, events.name AS event_name, COALESCE(read_state.through_id, 0) AS through_id
                FROM event_access AS access JOIN events ON events.id = access.event_id
                LEFT JOIN notice_reads AS read_state ON read_state.event_id = access.event_id AND read_state.account_id = access.account_id
                WHERE access.account_id = ?''' + scope + '''
            ), page AS (
                SELECT submissions.id, submissions.event_id, submissions.round_number, submissions.table_number, submissions.kind
                FROM visible JOIN submissions ON submissions.event_id = visible.event_id AND submissions.id > visible.through_id
                WHERE submissions.id > ? ORDER BY submissions.id LIMIT 100
            ), totals AS (
                SELECT visible.event_id, COUNT(*) AS unread FROM visible
                JOIN submissions ON submissions.event_id = visible.event_id AND submissions.id > visible.through_id
                GROUP BY visible.event_id
            ), pending AS (
                SELECT visible.event_id, COUNT(*) AS count, MIN(submissions.round_number) AS first_round FROM visible
                JOIN submissions ON submissions.event_id = visible.event_id AND submissions.state = 'pending'
                GROUP BY visible.event_id
            ) SELECT visible.*, page.id, page.round_number, page.table_number, page.kind, totals.unread,
                     pending.count AS pending_count, pending.first_round
            FROM visible LEFT JOIN page ON page.event_id = visible.event_id
            LEFT JOIN totals ON totals.event_id = visible.event_id
            LEFT JOIN pending ON pending.event_id = visible.event_id ORDER BY page.id''',
            (account_id, *(rulesets or ()), after)).fetchall()
        notices = [{field: row[field] for field in ('id', 'event_id', 'event_name', 'round_number', 'table_number', 'kind')}
                   for row in rows if row['id'] is not None]
        return {'notices': notices, 'unread': {row['event_id']: row['unread'] for row in rows if row['unread']},
                'pending': {row['event_id']: {'count': row['pending_count'], 'round': row['first_round']}
                            for row in rows if row['pending_count']},
                'read_through': {row['event_id']: row['through_id'] for row in rows if row['through_id']},
                'cursor': notices[-1]['id'] if notices else after, 'event_ids': sorted({row['event_id'] for row in rows})}
