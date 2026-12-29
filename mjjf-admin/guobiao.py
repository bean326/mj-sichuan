"""国标逐盘记录。同一赛事、轮次和桌号共用一份草稿，正式交分沿用赛事审核流程。"""

import json
from collections import Counter

from database import connect
from rulesets import MCR, mcr_score, standings
from sichuan import InvalidScore, number


FANS = {
    88: '大四喜 大三元 绿一色 九莲宝灯 四杠 连七对 十三幺',
    64: '清幺九 小四喜 小三元 字一色 四暗刻 一色双龙会',
    48: '一色四同顺 一色四节高',
    32: '一色四步高 三杠 混幺九',
    24: '七对 七星不靠 全双刻 清一色 一色三同顺 一色三节高 全大 全中 全小',
    16: '清龙 三色双龙会 一色三步高 全带五 三同刻 三暗刻',
    12: '全不靠 组合龙 大于五 小于五 三风刻',
    8: '花龙 推不倒 三色三同顺 三色三节高 无番和 妙手回春 海底捞月 杠上开花 抢杠和 双暗杠',
    6: '碰碰和 混一色 三色三步高 五门齐 全求人 双箭刻',
    4: '全带幺 不求人 双明杠 和绝张',
    2: '箭刻 圈风刻 门风刻 门前清 平和 四归一 双同刻 双暗刻 暗杠 断幺',
    1: '一般高 喜相逢 连六 老少副 幺九刻 明杠 缺一门 无字 边张 坎张 单调将 自摸',
}
VALUES = {name: points for points, names in FANS.items() for name in names.split()}
REPEATS = {'一般高': 2, '喜相逢': 2, '连六': 2, '老少副': 2, '幺九刻': 4, '四归一': 3, '双同刻': 2}


def checked_hand(raw):
    if not isinstance(raw, dict) or raw.get('type') not in ('self', 'discard', 'draw'):
        raise InvalidScore('请选择和牌方式。')
    mode = raw['type']
    if mode == 'draw':
        return {'type': mode}
    winner = number(raw.get('winner'), '和牌者', 0, 3)
    payer = number(raw.get('payer'), '点炮者', 0, 3) if mode == 'discard' else None
    if winner == payer:
        raise InvalidScore('点炮者不能是和牌者。')
    fan = number(raw.get('fan'), '不含花总番数', 8, 999)
    flowers = number(raw.get('flowers'), '花牌', 0, 8)
    fans = raw.get('fans', [])
    if not isinstance(fans, list) or len(fans) > 80 or any(not isinstance(name, str) or name not in VALUES for name in fans):
        raise InvalidScore('番型记录无效。')
    excluded = ('门前清', '全求人', '海底捞月', '抢杠和', '无番和') if mode == 'self' else ('自摸', '不求人', '妙手回春', '杠上开花')
    if any(name in excluded or count > REPEATS.get(name, 1) for name, count in Counter(fans).items()):
        raise InvalidScore('请核对番型数量和和牌方式。')
    auto = sum(VALUES[name] for name in fans) + (3 if '明杠' in fans and '暗杠' in fans else 0)
    return dict(type=mode, winner=winner, payer=payer, fan=fan, flowers=flowers, fans=fans,
                main=max(fans, key=VALUES.get, default=''), adjustment=fan - auto if fans else 0)


def totals(hands):
    scores = [0] * 4
    for hand in hands:
        if hand['type'] == 'draw':
            continue
        winner = hand['winner']
        for seat in range(4):
            if seat == winner:
                continue
            extra = hand['fan'] + hand['flowers'] if hand['type'] == 'self' or seat == hand['payer'] else 0
            scores[seat] -= 8 + extra
            scores[winner] += 8 + extra
    return scores


def require_mcr(current):
    if current['ruleset'] != MCR:
        raise InvalidScore('该二维码不是国标单打计分入口。')


def editable(database, key, revision):
    from competition import CompetitionError
    row = database.execute('''SELECT revision, hands FROM mcr_table_records
        WHERE event_id = ? AND round_number = ? AND table_number = ?''', key).fetchone()
    if number(revision, '记录版本', 0, 2147483647) != (row['revision'] if row else 0):
        raise CompetitionError('本桌记录已更新，请核对后再操作。')
    if database.execute('''SELECT 1 FROM submissions WHERE event_id = ? AND round_number = ?
            AND table_number = ? AND state IN ('pending', 'approved') LIMIT 1''', key).fetchone():
        raise CompetitionError('本桌已交分，不能重复修改。')
    return json.loads(row['hands']) if row else []


def record(path, token, table_no, payload):
    from competition import CompetitionError, authorized_round, encode, round_table, write
    with write(path, token=token) as database:
        current = authorized_round(database, token)
        require_mcr(current)
        if current['seat_revision'] != payload.get('seat_revision'):
            raise CompetitionError('排座已变化，请重新扫码。')
        key = current['event_id'], current['number'], number(table_no, '桌号', 1, 9999)
        round_table(database, key)
        revision = payload.get('revision')
        hands = editable(database, key, revision)
        if payload.get('action') == 'add':
            if len(hands) >= (current['hands_per_round'] or 16):
                raise CompetitionError('本局已达到计划副数，请提交审核。')
            hands.append(checked_hand(payload.get('hand')))
        elif payload.get('action') == 'undo' and hands:
            hands.pop()
        else:
            raise InvalidScore('没有可执行的记分操作。')
        if revision:
            database.execute('''UPDATE mcr_table_records SET revision = revision + 1, hands = ?, submission_id = NULL
                WHERE event_id = ? AND round_number = ? AND table_number = ?''', (encode(hands), *key))
        else:
            database.execute('''INSERT INTO mcr_table_records(event_id, round_number, table_number, revision, hands)
                VALUES (?, ?, ?, 1, ?)''', (*key, encode(hands)))
        return {'revision': revision + 1}


def board(path, token):
    from competition import authorized_round, round_tables
    with connect(path) as database:
        current = authorized_round(database, token)
        require_mcr(current)
        event, round_no = current['event_id'], current['number']
        tables = round_tables(database, event, round_no)
        rows = database.execute('''SELECT r.*, s.state FROM mcr_table_records r
            LEFT JOIN submissions s ON s.id = r.submission_id WHERE r.event_id = ? AND r.round_number = ?''',
            (event, round_no)).fetchall()
        records = {r['table_number']: r for r in rows}
        # 审核通过的成绩优先。整桌交分和后台补录也要同步到记分台，扣罚参与排名。
        results = database.execute('''SELECT round_number, table_number, state, score FROM submissions
            WHERE event_id = ? AND ((round_number <= ? AND state = 'approved')
            OR (round_number = ? AND state = 'pending')) ORDER BY id''', (event, round_no, round_no)).fetchall()
        confirmed = {(r['round_number'], r['table_number']): {'players': json.loads(r['score'])['players']}
                     for r in results if r['state'] == 'approved'}
        pending = {r['table_number']: json.loads(r['score']) for r in results if r['state'] == 'pending'}
        live = dict(confirmed)
        games = []
        names = Counter(p['name'] for table in tables for p in table['players'])
        for table in tables:
            if table['resolved_reason']:
                continue
            n = table['table']
            row = records.get(n)
            hands = json.loads(row['hands']) if row else []
            players = table['players']
            approved = confirmed.get((round_no, n))
            submitted = approved or pending.get(n)
            state = row['state'] if row else None
            if submitted:
                state = 'approved' if approved else 'pending'
                live[round_no, n] = submitted
            elif hands:
                live[round_no, n] = mcr_score({'totals': totals(hands), 'penalties': [0]*4}, players)
            games.append(dict(id=n, number=n, round=round_no, revision=row['revision'] if row else 0,
                              players=[p['name'] if names[p['name']] == 1 else f"{p['name']}（{p['code']}）" for p in players],
                              hands=hands, state=state, closed=bool(submitted),
                              scores=[p['adjusted_cents'] // 100 for p in submitted['players']] if submitted else None))
        return dict(name=current['event_name'], round=round_no, seat_revision=current['seat_revision'],
                    maxHands=current['hands_per_round'] or 16, games=games,
                    live=standings(MCR, live.values()), final=standings(MCR, confirmed.values()))
