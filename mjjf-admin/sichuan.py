import re
from decimal import Decimal


SEATS = '东南西北'
POINTS = (400, 300, 200, 100)


class InvalidScore(ValueError):
    pass


def player_code(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,24}', value.strip()):
        raise InvalidScore('选手编号须为 1–24 位字母、数字、下划线或连字符。')
    return value.strip().upper()


def number(value, label, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise InvalidScore(f'{label}必须是 {minimum} 到 {maximum} 之间的整数。')
    return value


def grid(value, row_count, label):
    if not isinstance(value, list) or len(value) != row_count or any(
            not isinstance(row, list) or len(row) != 4 for row in value):
        raise InvalidScore(f'{label}须有 {row_count} 行，每行包含东、南、西、北四家。')
    return value


def penalty_cents(value):
    if value is None:
        return None
    if type(value) not in (int, float, str) or not re.fullmatch(r'[+-]?[0-9]{1,4}(?:\.[0-9]{1,2})?', str(value)):
        raise InvalidScore('判罚须为不超过 9999 的数字，最多两位小数。')
    cents = abs(int(Decimal(str(value)) * 100))
    if cents > 999900:
        raise InvalidScore('单条判罚不能超过 9999。')
    return cents


def score_table(payload, roster, max_hands=8):
    if payload.get('confirmed') is not True or payload.get('penaltiesReviewed') is not True:
        raise InvalidScore('请确认分数及判罚区已逐项复核。')
    players = payload.get('players')
    if not isinstance(players, list) or len(players) != 4 or any(not isinstance(player, dict) for player in players):
        raise InvalidScore('请确认东、南、西、北四家的选手编号。')
    if [player_code(player.get('code')) for player in players] != [player['code'] for player in roster]:
        raise InvalidScore('选手编号与本轮排座不符，请重新选择桌号后核对。')
    hands = payload.get('hands')
    if not isinstance(hands, list) or not 1 <= len(hands) <= max_hands:
        raise InvalidScore(f'请填写 1–{max_hands} 副实际打过的成绩。')
    hands = grid(hands, len(hands), '逐副副分')
    cumulative = grid(payload.get('cumulative'), len(hands), '纸表累计')
    hand_numbers = payload.get('handNumbers', list(range(1, len(hands) + 1)))
    if (not isinstance(hand_numbers, list) or len(hand_numbers) != len(hands)
            or any(type(value) is not int or not 1 <= value <= max_hands for value in hand_numbers)
            or hand_numbers != sorted(set(hand_numbers))):
        raise InvalidScore(f'实打副号须在 1–{max_hands} 之间，与成绩行一一对应，并按纸表顺序排列。')
    totals = [0] * 4
    for hand_number, hand, running in zip(hand_numbers, hands, cumulative):
        for seat, value in enumerate(hand):
            totals[seat] += number(value, f'第 {hand_number} 副{SEATS[seat]}家副分', -999, 999)
        if sum(hand) != 0:
            raise InvalidScore(f'第 {hand_number} 副四家副分合计应为 0。')
        for seat, value in enumerate(running):
            if hand_number == 1 and value is None:
                continue
            if number(value, f'第 {hand_number} 副纸表累计', -9999, 9999) != totals[seat]:
                raise InvalidScore(f'第 {hand_number} 副纸表累计与逐副加总不符。')
    paper = payload.get('paperTotals')
    if paper is None:
        paper = [None] * 4
    grid([paper], 1, '纸表总副分')
    paper = [cumulative[-1][seat] if value is None else value for seat, value in enumerate(paper)]
    if [number(value, '纸表总副分', -9999, 9999) for value in paper] != totals:
        raise InvalidScore('纸表总副分与逐副加总不符。')
    penalties = [[penalty_cents(value) for value in row] for row in grid(payload.get('penalties'), 3, '判罚扣分')]
    deductions = [sum(value or 0 for value in entries) for entries in zip(*penalties)]
    adjusted = [100 * total - deduction for total, deduction in zip(totals, deductions)]
    results = []
    for index, player in enumerate(roster):
        rank = 1 + sum(other > adjusted[index] for other in adjusted)
        tied = adjusted.count(adjusted[index])
        points = sum(POINTS[rank - 1:rank - 1 + tied]) // tied
        results.append({**player, 'seat': SEATS[index], 'rank': rank, 'points_cents': points,
                        'raw_score': totals[index], 'adjusted_cents': adjusted[index],
                        'penalty_cents': deductions[index]})
    return {'hands': hands, 'handNumbers': hand_numbers, 'cumulative': cumulative, 'paperTotals': paper,
            'penalties_cents': penalties, 'players': results}


def rank_tables(scores):
    players = {}
    for score in scores:
        for result in score['players']:
            player = players.setdefault(result['code'], {'code': result['code'], 'name': result['name'],
                                                          'games': 0, 'points_cents': 0, 'adjusted_cents': 0})
            player['games'] += 1
            player['points_cents'] += result['points_cents']
            player['adjusted_cents'] += result['adjusted_cents']
    ordered = sorted(players.values(), key=lambda player: (-player['points_cents'], player['code']))
    previous = None
    for index, player in enumerate(ordered, 1):
        if previous is None or previous['points_cents'] != player['points_cents']:
            player['rank'] = index
        else:
            player['rank'] = previous['rank']
        previous = player
    return ordered
