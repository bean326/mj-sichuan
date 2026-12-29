import io
import json
from contextlib import closing
from csv import reader
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request
from uuid import uuid4

from rehearsal.check_ranking import compare, expected_rankings, read_export
from rulesets import DOUBLES, MAX_HANDS, MCR, SICHUAN
from smoke_burst import client, request


BASE = Path(__file__).resolve().parent


class Venue:
    def __init__(self, manager_origin, player_origin, tls, password):
        self.manager_origin = manager_origin
        self.player_origin = player_origin
        self.manager = client(tls if manager_origin.startswith('https://') else None, cookies=True)
        self.player = client(tls)
        session = request(self.manager, self.manager_origin, '/api/session')
        login = request(self.manager, self.manager_origin, '/api/session/login', method='POST',
                        headers={'X-CSRF-Token': session['csrf_token']},
                        body={'username': 'rehearsal', 'password': password})
        self.csrf = {'X-CSRF-Token': login['csrf_token']}

    def manage(self, path, expected=200, method='GET', body=None):
        return request(self.manager, self.manager_origin, path, expected, method=method, body=body, headers=self.csrf)

    def scan(self, token, expected=200, payload=None):
        route = '/api/submit/session' if payload is None else '/api/submit/results'
        return request(self.player, self.player_origin, route, expected, body=payload,
                       method='GET' if payload is None else 'POST', headers={'Authorization': f'Bearer {token}'})

    def csv(self, path):
        with closing(self.manager.open(Request(self.manager_origin + path), timeout=15)) as response:
            return response.read()

    def approve(self, path, receipt):
        result = self.manage(f'{path}/submissions/{receipt}/review', method='POST',
                             body={'action': 'approve', 'expected_revision': 0})
        assert result['official_revision'] == 1


def score(values, context, table_no):
    table = next(table for table in context['tables'] if table['table'] == table_no)
    return {**values, 'request_id': str(uuid4()), 'round': context['round'], 'table': table_no,
            'seat_revision': context['seat_revision'], 'players': [{'code': person['code']} for person in table['players']],
            'confirmed': True, 'penaltiesReviewed': True}


def seed_events(venue):
    for number, (ruleset, filename) in enumerate(((SICHUAN, 'players.csv'), (DOUBLES, 'teams.csv'), (MCR, 'players.csv')), 1):
        event = venue.manage('/api/admin/events', 201, 'POST',
                             {'name': f'恢复演练 {number}', 'ruleset': ruleset, 'round_count': 2,
                              'hands_per_round': MAX_HANDS[ruleset]})
        path = f"/api/admin/events/{event['id']}"
        fields = ('code', 'name', 'team_code', 'team_name') if ruleset == DOUBLES else ('code', 'name')
        with (BASE / filename).open(encoding='utf-8-sig', newline='') as stream:
            rows = reader(stream)
            next(rows)
            players = [dict(zip(fields, row, strict=True)) for row in rows if row]
        venue.manage(path + '/roster', method='PUT', body={'players': players})
        codes = [player['code'] for player in players]
        tables = [codes[:4], codes[4:]]
        if ruleset == DOUBLES:
            tables = [[group[index] for index in (0, 2, 1, 3)] for group in tables]
        seats = {'tables': [{'table': table, 'codes': group} for table, group in enumerate(tables, 1)]}
        for round_no in (1, 2):
            venue.manage(f'{path}/rounds/{round_no}/seats', method='PUT', body=seats)
        venue.manage(path + '/rounds/1/open', method='POST')


def expect_unavailable_ocr(venue, photo):
    singles = next(event for event in venue.manage('/api/admin/events')['events'] if event['ruleset'] == SICHUAN)
    path = f"/api/admin/events/{singles['id']}/rounds/1"
    token = venue.manage(path + '/upload-link')['token']
    request_data = Request(venue.player_origin + '/api/submit/scan', data=photo, method='POST',
                           headers={'Authorization': f'Bearer {token}', 'Content-Type': 'image/jpeg'})
    try:
        with closing(venue.player.open(request_data, timeout=6)) as response:
            raise AssertionError(f'OCR should be unavailable, received {response.status}')
    except HTTPError as error:
        with closing(error):
            assert error.status == 503 and '手工录入' in json.load(error)['error']
    assert venue.scan(token)['round'] == 1


def before_upgrade(venue, fixtures):
    events = venue.manage('/api/admin/events')['events']
    assert len(events) == len(fixtures)
    recorded = []
    for event in events:
        path = f"/api/admin/events/{event['id']}"
        ruleset = event['ruleset']
        first = path + '/rounds/1'
        second = path + '/rounds/2'
        first_token = venue.manage(first + '/rotate', method='POST')['token']
        context = venue.scan(first_token)
        for table_no, values in enumerate(fixtures[ruleset][0], 1):
            receipt = venue.scan(first_token, 201, score(values, context, table_no))['receipt']
            venue.approve(path, receipt)
        venue.manage(first + '/lock', method='POST')
        token = venue.manage(second + '/open', method='POST')['token']
        context = venue.scan(token)
        payload = score(fixtures[ruleset][1][0], context, 1)
        receipt = venue.scan(token, 201, payload)['receipt']
        details = venue.manage(path + '/competition')
        assert [table['pending'] for table in details['rounds'][1]['tables']] == [1, 0]
        recorded.append((path, ruleset, token, context, payload, receipt, venue.csv(first + '/ranking.csv'), details))
    return recorded


def after_upgrade(venue, records, fixtures, answers, recoverable):
    for path, ruleset, token, context, payload, receipt, first_export, details in records:
        first = path + '/rounds/1'
        second = path + '/rounds/2'
        assert venue.csv(first + '/ranking.csv') == first_export, ruleset
        assert venue.manage(path + '/competition') == details, ruleset
        assert venue.scan(token) == context, ruleset
        assert venue.scan(token, 200, payload)['receipt'] == receipt, ruleset
        assert venue.scan(token, 200, {**payload, 'request_id': str(uuid4())})['receipt'] == receipt, ruleset
        assert venue.manage(path + '/notices')['pending'] == 1, ruleset
        if recoverable:
            assert venue.manage(second + '/upload-link')['token'] == token, ruleset
        else:
            venue.manage(second + '/upload-link', 409)
        venue.manage(second + '/lock', 409, method='POST')
        venue.approve(path, receipt)
        remaining = venue.scan(token, 201, score(fixtures[ruleset][1][1], context, 2))['receipt']
        venue.approve(path, remaining)
        venue.manage(second + '/lock', method='POST')
        venue.scan(token, 401)
        venue.manage(second + '/upload-link', 404)
        assert venue.manage(path + '/competition')['status'] == 'finished', ruleset
        result = read_export(io.StringIO(venue.csv(second + '/ranking.csv').decode('utf-8-sig')), ruleset, 2)
        assert not (differences := compare(result, answers[ruleset])), (ruleset, differences)
        print(f'{ruleset}: 已锁榜 CSV 字节一致；已发码、待审回执和座位保留；第二轮最终榜单对账通过。', flush=True)


def load_fixtures():
    fixtures = json.loads((BASE / 'score-inputs.json').read_text(encoding='utf-8'))
    with (BASE / 'expected-final.csv').open(encoding='utf-8', newline='') as stream:
        answers = expected_rankings(stream)
    return fixtures, answers
