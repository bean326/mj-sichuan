import csv
import io
import threading

from flask import Blueprint, Response, jsonify, request, session

import competition
import guobiao
from legacy_archive import owner_archive, owner_archives
from ocr_client import OcrFailure
from rulesets import DOUBLES, PROJECTS, SICHUAN, description
from sichuan import InvalidScore
from throttle import RateLimit


def json_payload(limit=16 * 1024):
    request.max_content_length = limit
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise competition.CompetitionError('请求需要 JSON 对象。', 422)
    return payload


def query_number(name, default, maximum):
    value = request.args.get(name)
    if value is None:
        return default
    if not value.isascii() or not value.isdecimal() or len(value) > 18 or int(value) > maximum:
        raise competition.CompetitionError(f'{name} 无效。', 422)
    return int(value)


def upload_token():
    header = request.headers.get('Authorization', '')
    return header[7:] if header.startswith('Bearer ') else None


def project_rulesets():
    project = request.args.get('project')
    if project is not None and project not in PROJECTS:
        raise competition.CompetitionError('麻将项目无效。', 422)
    return PROJECTS.get(project)


def csv_text(value):
    return "'" + value if value.startswith(('=', '+', '-', '@', '\t', '\r')) else value


def create_blueprint(path, ocr_client, link_secret, public_origin=None):
    api = Blueprint('competition', __name__)
    public_ocr_slot = threading.BoundedSemaphore(1)
    upload_by_address = RateLimit(1000, 60)
    ocr_by_address = RateLimit(90, 60)

    @api.errorhandler(competition.CompetitionError)
    def rejected(error):
        return jsonify(error=str(error), code=error.code), error.status

    @api.errorhandler(InvalidScore)
    def bad_score(error):
        return jsonify(error=str(error)), 422

    @api.get('/api/admin/events/<uuid:event_id>/competition')
    def details(event_id):
        return jsonify(competition.event_details(path, session['account_id'], str(event_id)))

    @api.patch('/api/admin/events/<uuid:event_id>/plan')
    def finish_plan(event_id):
        competition.complete_legacy_plan(path, session['account_id'], str(event_id), json_payload().get('hands_per_round'))
        return '', 204

    @api.patch('/api/admin/events/<uuid:event_id>/schedule')
    def schedule(event_id):
        competition.save_schedule(path, session['account_id'], str(event_id), json_payload())
        return '', 204

    @api.get('/api/admin/events/<uuid:event_id>/reviewers')
    def reviewers(event_id):
        return jsonify(reviewers=competition.reviewers(path, session['account_id'], str(event_id)))

    @api.put('/api/admin/events/<uuid:event_id>/reviewers/<username>')
    @api.delete('/api/admin/events/<uuid:event_id>/reviewers/<username>')
    def reviewer(event_id, username):
        competition.set_reviewer(path, session['account_id'], str(event_id), username, request.method == 'PUT')
        return '', 204

    @api.get('/api/admin/archives')
    def archives():
        return jsonify(archives=owner_archives(path, session['account_id']))

    @api.get('/api/admin/archives/<uuid:archive_id>')
    def archive(archive_id):
        return jsonify(owner_archive(path, session['account_id'], str(archive_id)))

    @api.put('/api/admin/events/<uuid:event_id>/roster')
    def roster(event_id):
        payload = json_payload(512 * 1024)
        return jsonify(players=competition.save_roster(path, session['account_id'], str(event_id), payload.get('players')))

    @api.post('/api/admin/events/<uuid:event_id>/roster/preview')
    def roster_preview(event_id):
        with competition.connect(path) as database:
            ruleset = competition.owned(database, str(event_id), session['account_id'])['ruleset']
        contents = json_payload(512 * 1024).get('csv')
        if not isinstance(contents, str):
            raise competition.CompetitionError('请输入 CSV 文本。', 422)
        players = []
        fields = ('code', 'name', 'team_code', 'team_name') if ruleset == DOUBLES else ('code', 'name')
        labels = ('编号', '姓名', '队伍编号', '队名') if ruleset == DOUBLES else ('编号', '姓名')
        reader = csv.reader(io.StringIO(contents.lstrip('\ufeff'), newline=''), strict=True)
        try:
            for row in reader:
                if not row or not any(column.strip() for column in row):
                    continue
                if len(row) != len(fields):
                    raise competition.CompetitionError(f'CSV 第 {reader.line_num} 行应包含：{"、".join(labels)}。', 422)
                if not players and tuple(part.strip().lower() for part in row) in {fields, labels}:
                    continue
                players.append(dict(zip(fields, row)))
        except csv.Error:
            raise competition.CompetitionError(f'CSV 第 {reader.line_num} 行格式不正确。', 422) from None
        return jsonify(players=competition.normalized_roster(players, ruleset))

    @api.get('/api/admin/notices')
    def all_notices():
        return jsonify(competition.account_notices(path, session['account_id'], query_number('after', 0, 2 ** 63 - 1),
                                                   project_rulesets()))

    @api.put('/api/admin/events/<uuid:event_id>/rounds/<int:round_no>/seats')
    def seats(event_id, round_no):
        return jsonify(competition.save_seats(path, session['account_id'], str(event_id), round_no, json_payload(512 * 1024)))

    @api.delete('/api/admin/events/<uuid:event_id>/rounds/<int:round_no>/seats')
    def delete_seats(event_id, round_no):
        competition.delete_draft(path, session['account_id'], str(event_id), round_no)
        return '', 204

    @api.get('/api/admin/events/<uuid:event_id>/rounds/<int:round_no>/upload-link')
    def current_link(event_id, round_no):
        return jsonify(competition.current_link(path, session['account_id'], str(event_id), round_no, link_secret))

    @api.post('/api/admin/events/<uuid:event_id>/rounds/<int:round_no>/<any(open,rotate,pause,reopen):action>')
    def link(event_id, round_no, action):
        payload = json_payload() if action == 'reopen' else {}
        allow_upload = payload.get('allow_upload', False)
        if type(allow_upload) is not bool:
            raise competition.CompetitionError('请选择是否开放新的扫码入口。', 422)
        if public_origin == '' and (action in ('open', 'rotate') or allow_upload):
            raise competition.CompetitionError('仅本机模式不能发放扫码入口；请使用现场 Wi-Fi HTTPS 地址启动后台。')
        return jsonify(competition.issue_link(path, session['account_id'], str(event_id), round_no, action,
                                              link_secret, payload.get('reason'), allow_upload))

    @api.post('/api/admin/events/<uuid:event_id>/rounds/<int:round_no>/lock')
    def lock(event_id, round_no):
        return jsonify(competition.lock_round(path, session['account_id'], str(event_id), round_no))

    @api.post('/api/admin/events/<uuid:event_id>/rounds/<int:round_no>/tables/<int:table_no>/resolve')
    def resolve(event_id, round_no, table_no):
        return jsonify(competition.resolve_table(path, session['account_id'], str(event_id), round_no, table_no,
                                                 json_payload().get('reason')))

    @api.post('/api/admin/events/<uuid:event_id>/rounds/<int:round_no>/tables/<int:table_no>/restore')
    def restore(event_id, round_no, table_no):
        return jsonify(competition.restore_table(path, session['account_id'], str(event_id), round_no, table_no,
                                                 json_payload().get('reason')))

    @api.get('/api/admin/events/<uuid:event_id>/rounds/<int:round_no>/ranking')
    def ranking(event_id, round_no):
        version = query_number('version', None, 2147483647)
        return jsonify(competition.ranking(path, session['account_id'], str(event_id), round_no, version))

    @api.get('/api/admin/events/<uuid:event_id>/rounds/<int:round_no>/ranking.csv')
    def export_ranking(event_id, round_no):
        version = query_number('version', None, 2147483647)
        snapshot = competition.ranking(path, session['account_id'], str(event_id), round_no, version)
        if version is None:
            snapshot = snapshot['published']
            if not snapshot or snapshot['invalidated']:
                raise competition.CompetitionError('本轮没有已确认的有效榜单。')
        document = io.StringIO(newline='')
        writer = csv.writer(document)
        scoring = snapshot.get('scoring') or description(SICHUAN)
        subject = ['队伍编号', '队名'] if scoring['teams'] else ['选手编号', '姓名']
        writer.writerow(['轮次', '版本', '确认时间(UTC)', '已失效', '榜单', '名次', *subject, '场次',
                         scoring['points_label'], scoring['score_label']])
        for section, label in [('round_ranking', '本轮'), ('cumulative_ranking', '累计')]:
            for player in snapshot[section]:
                writer.writerow([round_no, snapshot['version'], snapshot['published_at'], int(snapshot['invalidated']),
                                 label, player['rank'], csv_text(player['code']), csv_text(player['name']), player['games'],
                                 f"{player['points_cents'] / 100:.2f}", f"{player['adjusted_cents'] / 100:.2f}"])
        filename = f"ranking-round-{round_no}-v{snapshot['version']}.csv"
        return Response('\ufeff' + document.getvalue(), content_type='text/csv; charset=utf-8',
                        headers={'Content-Disposition': f'attachment; filename="{filename}"'})

    @api.get('/api/admin/events/<uuid:event_id>/rounds/<int:round_no>/submissions')
    def submissions(event_id, round_no):
        before = query_number('before', None, 2 ** 63 - 1)
        return jsonify(competition.submissions(path, session['account_id'], str(event_id), round_no=round_no, before=before))

    @api.get('/api/admin/events/<uuid:event_id>/submissions/<int:submission_id>')
    def submission(event_id, submission_id):
        return jsonify(competition.submissions(path, session['account_id'], str(event_id), submission_id=submission_id))

    @api.post('/api/admin/events/<uuid:event_id>/submissions/<int:submission_id>/review')
    def review(event_id, submission_id):
        return jsonify(competition.review(path, session['account_id'], str(event_id), submission_id, json_payload()))

    @api.post('/api/admin/events/<uuid:event_id>/submissions')
    def manual_submission(event_id):
        result = competition.add_submission(path, json_payload(), account_id=session['account_id'], event_id=str(event_id))
        return jsonify(result), 201 if result['new'] else 200

    @api.get('/api/admin/events/<uuid:event_id>/rounds/<int:round_no>/tables/<int:table_no>/manual-score')
    def manual_score(event_id, round_no, table_no):
        return jsonify(competition.manual_score_template(path, session['account_id'], str(event_id), round_no, table_no))

    @api.get('/api/admin/events/<uuid:event_id>/notices')
    def notices(event_id):
        return jsonify(competition.notices(path, session['account_id'], str(event_id), query_number('after', None, 2 ** 63 - 1)))

    @api.post('/api/admin/events/<uuid:event_id>/notices/read')
    def read_notice(event_id):
        through = json_payload().get('through_id')
        if type(through) is not int or not 1 <= through <= 2 ** 63 - 1:
            raise competition.CompetitionError('提醒编号无效。', 422)
        competition.mark_notices(path, session['account_id'], str(event_id), through)
        return '', 204

    @api.get('/api/submit/session')
    def public_info():
        return jsonify(competition.upload_info(path, upload_token()))

    @api.get('/api/submit/guobiao')
    def guobiao_board():
        response = jsonify(guobiao.board(path, upload_token()))
        response.add_etag()
        return response.make_conditional(request)

    @api.post('/api/submit/guobiao/<int:table_no>')
    def guobiao_record(table_no):
        if not upload_by_address.allow(request.remote_addr):
            raise competition.CompetitionError('记分请求过多，请稍后重试。', 429)
        return jsonify(guobiao.record(path, upload_token(), table_no, json_payload()))

    @api.post('/api/submit/results')
    def public_submit():
        if not upload_by_address.allow(request.remote_addr):
            return jsonify(error='交分请求过多，请稍后重试。'), 429, {'Retry-After': '60'}
        token = upload_token()
        if not token:
            raise competition.CompetitionError('交分链接无效或已关闭。', 401)
        result = competition.add_submission(path, json_payload(), token=token)
        return jsonify(result), 201 if result['new'] else 200

    @api.post('/api/submit/scan')
    def public_scan():
        if not ocr_by_address.allow(request.remote_addr):
            return jsonify(error='识别请求过多，请稍后重试或手工录入。'), 429, {'Retry-After': '60'}
        if not description(competition.upload_ruleset(path, upload_token()))['ocr']:
            raise competition.CompetitionError('本赛制请使用手动录分，不支持川麻单打识别模板。', 422)
        if not ocr_client:
            return jsonify(error='识别暂时不可用，可手工录入。'), 503
        if request.mimetype not in {'image/jpeg', 'image/png', 'image/webp'}:
            return jsonify(error='请使用 JPG、PNG 或 WebP 图片。'), 415
        contents = request.get_data()
        if not contents:
            return jsonify(error='请上传非空图片。'), 422
        if not public_ocr_slot.acquire(blocking=False):
            return jsonify(error='识别繁忙，请稍后重试或手工录入。'), 429, {'Retry-After': '2'}
        try:
            return jsonify(ocr_client.scan(contents, request.mimetype))
        except OcrFailure as error:
            return jsonify(error=str(error)), error.status, {'Retry-After': '2'} if error.status == 429 else {}
        finally:
            public_ocr_slot.release()

    return api
