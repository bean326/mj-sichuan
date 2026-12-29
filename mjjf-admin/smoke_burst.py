import csv
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, HTTPSHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from rulesets import MCR


def client(tls=None, cookies=False):
    handlers = [ProxyHandler({})]
    if tls is not None:
        handlers.append(HTTPSHandler(context=tls))
    if cookies:
        handlers.append(HTTPCookieProcessor(CookieJar()))
    return build_opener(*handlers)


def request(opener, origin, path, expected=200, *, method='GET', body=None, headers=None):
    payload = json.dumps(body).encode() if body is not None else None
    fields = {**(headers or {}), **({'Content-Type': 'application/json'} if payload is not None else {})}
    req = Request(origin + path, data=payload, method=method, headers=fields)
    try:
        response = opener.open(req, timeout=25)
    except HTTPError as error:
        response = error
    with response:
        contents = response.read().decode('utf-8-sig')
        assert response.status == expected or isinstance(expected, tuple) and response.status in expected, (
            method, path, response.status, contents[:250])
        return json.loads(contents) if response.headers.get_content_type() == 'application/json' else contents


def run_burst(manager_origin, player_origin, tls, password, table_count):
    manager = client(tls, cookies=True)
    session = request(manager, manager_origin, '/api/session')
    login = request(manager, manager_origin, '/api/session/login', method='POST',
                    headers={'X-CSRF-Token': session['csrf_token']}, body={'username': 'organizer', 'password': password})
    csrf = {'X-CSRF-Token': login['csrf_token']}

    def manage(path, expected=200, method='GET', body=None):
        return request(manager, manager_origin, path, expected, method=method, body=body, headers=csrf)

    event_id = manage('/api/admin/events', 201, 'POST',
                      {'name': f'集中交分验收 {table_count} 桌', 'round_count': 1, 'ruleset': MCR, 'hands_per_round': 16})['id']
    base = f'/api/admin/events/{event_id}'
    route = base + '/rounds/1'
    assign = [{'table': table, 'codes': [f'{table:03d}-{seat}' for seat in ('E', 'S', 'W', 'N')]}
              for table in range(1, table_count + 1)]
    players = [{'code': code, 'name': f'压测选手 {code}'} for table in assign for code in table['codes']]
    manage(base + '/roster', 200, 'PUT', {'players': players})
    manage(route + '/seats', 200, 'PUT', {'tables': assign})
    opened = manage(route + '/open', 200, 'POST')
    token = {'Authorization': f"Bearer {opened['token']}"}
    cursor = 0
    while True:
        feed = manage(f'/api/admin/notices?after={cursor}')
        if not feed['notices']:
            break
        cursor = feed['cursor']
    player = client(tls)
    public = request(player, player_origin, '/api/submit/session', headers=token)
    assert len(public['tables']) == table_count
    request(player, player_origin, '/api/admin/notices', (401, 404), headers=token)

    def candidate(table):
        return {'players': [{'code': person['code']} for person in table['players']], 'totals': [8, 1, -3, -6],
                'confirmed': True, 'penaltiesReviewed': True, 'penalties': [0] * 4, 'table': table['table'],
                'round': 1, 'seat_revision': public['seat_revision'], 'request_id': str(uuid4())}

    payloads = [candidate(table) for table in public['tables']]

    def send(payload, expected=(200, 201), opener=None):
        return request(opener or client(tls), player_origin, '/api/submit/results', expected,
                       method='POST', body=payload, headers=token)

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=24) as pool:
        jobs = [pool.submit(send, payload) for payload in payloads]
        retries = [pool.submit(send, {**payload, 'request_id': str(uuid4())}) for payload in payloads]
        results = [job.result() for job in jobs]
        for result, retry in zip(results, retries):
            duplicate = retry.result()
            assert result['receipt'] == duplicate['receipt'] and result['new'] != duplicate['new'], (result, duplicate)
    elapsed = time.monotonic() - started
    receipts = {row['table']: row['receipt'] for row in results}
    assert len(receipts) == len(set(receipts.values())) == table_count
    assert send(payloads[0], 200, player)['receipt'] == receipts[1]
    change = {**payloads[0], 'request_id': str(uuid4()), 'totals': [7, 2, -3, -6]}
    assert send(change, 409, player)['code'] == 'correction_required'
    correction = send({**change, 'accept_correction': True}, 201, player)['receipt']
    assert correction not in receipts.values()

    received = []
    pages = 0
    while True:
        feed = manage(f'/api/admin/notices?after={cursor}')
        assert feed['unread'][event_id] == table_count + 1
        if not feed['notices']:
            assert feed['cursor'] == cursor
            break
        assert cursor < feed['cursor'] and len(feed['notices']) <= 100
        assert all(notice['event_id'] == event_id for notice in feed['notices'])
        received.extend(notice['id'] for notice in feed['notices'])
        cursor = feed['cursor']
        pages += 1
    assert received == sorted([*receipts.values(), correction])
    tables = manage(base + '/competition')['rounds'][0]['tables']
    assert all(table['official_revision'] == 0 and table['pending'] == (2 if table['table'] == 1 else 1) for table in tables)
    assert len(tables) == table_count and not manage(route + '/ranking')['preview']['round_ranking']
    manage(route + '/lock', 409, 'POST')

    for receipt in receipts.values():
        review = manage(f'{base}/submissions/{receipt}/review', 200, 'POST', {'action': 'approve', 'expected_revision': 0})
        assert review['official_revision'] == 1
    replacement = {'action': 'approve', 'expected_revision': 1, 'reason': '以第一次复核结果为准。'}
    review = manage(f'{base}/submissions/{correction}/review', 200, 'POST', replacement)
    assert review['official_revision'] == 2
    preview = manage(route + '/ranking')['preview']['round_ranking']
    changed_scores = {row['code']: row['adjusted_cents'] for row in preview}
    assert [changed_scores[code] for code in assign[0]['codes']] == [700, 200, -300, -600]
    assert send(payloads[0], 200, player)['receipt'] == receipts[1]
    restored = {**payloads[0], 'request_id': str(uuid4())}
    assert send(restored, 409, player)['code'] == 'correction_required'
    reverted = send({**restored, 'accept_correction': True}, 201, player)['receipt']
    assert reverted > correction
    assert send({**restored, 'request_id': str(uuid4())}, 200, player)['receipt'] == reverted
    latest = manage(f'/api/admin/notices?after={cursor}')
    assert [(notice['id'], notice['kind']) for notice in latest['notices']] == [(reverted, 'correction')]
    manage(route + '/lock', 409, 'POST')
    replacement.update(expected_revision=2, reason='最终复核确认原纸表正确。')
    review = manage(f'{base}/submissions/{reverted}/review', 200, 'POST', replacement)
    assert review['official_revision'] == 3
    snapshot = manage(route + '/lock', 200, 'POST')
    rows = snapshot['round_ranking']
    expected_scores = {code: value * 100 for table in assign for code, value in
                       zip(table['codes'], (8, 1, -3, -6))}
    assert snapshot['version'] == 1 and len(rows) == len(expected_scores)
    assert {row['code']: row['adjusted_cents'] for row in rows} == expected_scores
    assert len(snapshot['result_versions']) == table_count
    assert snapshot['result_versions'][0] == {'round_number': 1, 'table_number': 1, 'revision': 3}
    assert len(list(csv.reader(io.StringIO(manage(route + '/ranking.csv'))))) == 1 + 2 * len(players)
    request(player, player_origin, '/api/submit/session', 401, headers=token)
    print(f'Concurrent HTTP rehearsal: {table_count} tables, {2 * table_count} submissions/retries in {elapsed:.2f}s; '
          f'{table_count + 1} initial notices in {pages} pages; reversion notice, official v3 and CSV reconciled.', flush=True)
