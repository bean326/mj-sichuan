from sichuan import InvalidScore, SEATS, grid, number, penalty_cents, player_code, rank_tables, score_table


SICHUAN = 'sichuan_singles_v1'
DOUBLES = 'sichuan_doubles_2v2_v1'
MCR = 'mcr_singles_4210_v1'
RULESETS = {
    SICHUAN: ('川麻单打', '局分', '扣后副分', False, True),
    DOUBLES: ('川麻双打 · 同桌 2V2', '盘分', '扣后副分', True, False),
    MCR: ('国标单打 · MCR 4210', '标准分', '扣后比赛分', False, False),
}
MAX_HANDS = {SICHUAN: 8, DOUBLES: 32, MCR: 32}
PROJECTS = {'sichuan': (SICHUAN, DOUBLES), 'guobiao': (MCR,)}


def description(key):
    label, points, score, teams, ocr = RULESETS[key]
    return {'key': key, 'label': label, 'points_label': points, 'score_label': score, 'teams': teams, 'ocr': ocr,
            'max_hands': MAX_HANDS[key]}


def seats_confirmed(payload, roster):
    players = payload.get('players')
    if (payload.get('confirmed') is not True or payload.get('penaltiesReviewed') is not True or
            not isinstance(players, list) or len(players) != 4 or any(not isinstance(player, dict) for player in players)):
        raise InvalidScore('请确认四位选手、成绩和裁判判罚均已核对。')
    if [player_code(player.get('code')) for player in players] != [player['code'] for player in roster]:
        raise InvalidScore('选手编号与本轮排座不符，请重新选择桌号后核对。')


def by_seat(values, label):
    return grid([values], 1, label)[0]


def mcr_score(payload, roster):
    totals = [number(value, '原始比赛分', -999999, 999999) for value in by_seat(payload.get('totals'), '原始比赛分')]
    if sum(totals) != 0:
        raise InvalidScore('四家原始比赛分（扣罚前）合计应为 0。')
    penalties = [number(value, '裁判扣分', 0, 99999) for value in by_seat(payload.get('penalties'), '裁判扣分')]
    adjusted = [total - penalty for total, penalty in zip(totals, penalties)]
    points = (4, 2, 1, 0)
    results = []
    for seat, player in enumerate(roster):
        rank = 1 + sum(value > adjusted[seat] for value in adjusted)
        tied = adjusted.count(adjusted[seat])
        ticks = 12 * sum(points[rank - 1:rank - 1 + tied]) // tied
        results.append({**player, 'seat': SEATS[seat], 'rank': rank, 'raw_score': totals[seat],
                        'penalty_cents': 100 * penalties[seat], 'adjusted_cents': 100 * adjusted[seat],
                        'points_ticks': ticks, 'points_cents': displayed_mcr_points(ticks)})
    return {'players': results}


def doubles_score(payload, roster, administrator, max_hands):
    teams = [roster[0], roster[1]]
    hands = payload.get('team_hands')
    decision = payload.get('forfeits', [False, False])
    if not isinstance(decision, list) or len(decision) != 2 or any(type(value) is not bool for value in decision):
        raise InvalidScore('判负信息须分别明确两队是否判负。')
    decision_reason = payload.get('decision_reason', '')
    if any(decision) and (not administrator or not isinstance(decision_reason, str) or not 2 <= len(decision_reason.strip()) <= 250):
        raise InvalidScore('只有管理员可以按裁判决定录入判负，且必须注明原因。')
    if not isinstance(hands, list) or not (0 if any(decision) else 1) <= len(hands) <= max_hands:
        raise InvalidScore(f'请按纸表顺序填写 1–{max_hands} 副，裁判判负时可不填未打副数。')
    for index, row in enumerate(hands, 1):
        if not isinstance(row, list) or len(row) != 2:
            raise InvalidScore(f'第 {index} 副须录入两队副分。')
        if sum(number(value, f'第 {index} 副副分', -9999, 9999) for value in row) != 0:
            raise InvalidScore(f'第 {index} 副两队原始副分合计应为 0。')
    def deductions(field, label):
        values = payload.get(field)
        if not isinstance(values, list) or len(values) != 2:
            raise InvalidScore(f'须分别填写两队的{label}，无扣罚填 0。')
        if any(value is None or str(value).startswith('-') for value in values):
            raise InvalidScore(f'{label}不能为负数或空白。')
        return [penalty_cents(value) for value in values]

    score_penalties = deductions('score_penalties', '副分扣罚')
    point_penalties = deductions('point_penalties', '盘分扣罚')
    if any(value > 10000 or value % 25 for value in point_penalties):
        raise InvalidScore('盘分扣罚须为 0.25 的倍数且不得超过 100。')
    totals = [sum(hand[side] for hand in hands) for side in range(2)]
    adjusted = [100 * total - penalty for total, penalty in zip(totals, score_penalties)]
    last_margin = next((hand[0] for hand in reversed(hands) if hand[0]), 0)
    margin = adjusted[0] - adjusted[1] or last_margin
    if any(decision):
        base = [0 if forfeited else 100 for forfeited in decision]
    else:
        base = [100, 0] if margin > 0 else [0, 100] if margin < 0 else [50, 50]
    results = [{'code': team['team_code'], 'name': team['team_name'], 'seat': ('东西', '南北')[side],
                'members': [roster[index]['name'] for index in (side, side + 2)],
                'raw_score': totals[side], 'penalty_cents': score_penalties[side],
                'points_penalty_cents': point_penalties[side], 'forfeit': decision[side],
                'adjusted_cents': adjusted[side], 'points_cents': base[side] - point_penalties[side]}
               for side, team in enumerate(teams)]
    return {'players': results, 'team_hands': hands, 'decision_reason': decision_reason.strip() if any(decision) else ''}


def calculate(key, payload, roster, administrator=False, hands_per_round=None):
    if key == SICHUAN:
        return score_table(payload, roster, hands_per_round or MAX_HANDS[key])
    seats_confirmed(payload, roster)
    if key == DOUBLES:
        return doubles_score(payload, roster, administrator, hands_per_round or MAX_HANDS[key])
    if key == MCR:
        return mcr_score(payload, roster)
    raise InvalidScore('赛制版本不受支持。')


def displayed_mcr_points(ticks):
    return (100 * ticks + 6) // 12


def standings(key, scores):
    if key == SICHUAN:
        return rank_tables(scores)
    entries = {}
    field = 'points_ticks' if key == MCR else 'points_cents'
    for score in scores:
        for result in score['players']:
            entry = entries.setdefault(result['code'], {'code': result['code'], 'name': result['name'],
                                                        'games': 0, field: 0, 'adjusted_cents': 0})
            entry['games'] += 1
            entry[field] += result[field]
            entry['adjusted_cents'] += result['adjusted_cents']
    def order(entry):
        return -entry[field], -entry['adjusted_cents']

    ordered = sorted(entries.values(), key=lambda entry: (*order(entry), entry['code']))
    previous = None
    for position, entry in enumerate(ordered, 1):
        if order(entry) != previous:
            rank = position
            previous = order(entry)
        entry['rank'] = rank
        if key == MCR:
            entry['points_cents'] = displayed_mcr_points(entry['points_ticks'])
    return ordered
