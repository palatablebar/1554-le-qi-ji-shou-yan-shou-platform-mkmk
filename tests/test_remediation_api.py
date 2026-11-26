"""补证排单 HTTP 路由回归。"""
import pytest

from instrumentdesk.entry import app
from instrumentdesk.pipeline import open_fixture
from instrumentdesk.remediation.service import reset_boards

ROUTE = '/api/instrumentdesk/remediation'


@pytest.fixture
def client():
    reset_boards()
    return app.test_client()


def _open(client, **overrides):
    payload = {'risk_line': 0.3, 'minutes_budget': 240}
    payload.update(overrides)
    response = client.post(ROUTE + '/shifts', json=payload)
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def test_open_shift_endpoint_returns_reconcilable_board(client):
    board = _open(client)
    assert board['二验风险线'] == 0.3
    assert (board['锁定工时分钟'] + board['已排工时分钟']
            + board['工时余额分钟'] == board['工时总额分钟'])
    assert board['琴单'] and all('候选方案' in row for row in board['琴单'])


def test_board_get_and_404(client):
    board = _open(client)
    fetched = client.get(f"{ROUTE}/shifts/{board['班次']}").get_json()
    assert fetched['班次'] == board['班次']
    assert client.get(ROUTE + '/shifts/SHIFT-MISSING').status_code == 404


def test_receipt_endpoint_full_lifecycle_and_idempotency(client):
    from instrumentdesk.remediation.contracts import ScheduledRemedy
    from instrumentdesk.remediation.service import FIELD_TITLES, get_board

    board = _open(client, minutes_budget=400)
    board_id = board['班次']
    row = next(item for item in board['琴单'] if item['处置状态'] == '已排单')
    key = row['单号']
    joint = next((plan for plan in row['候选方案']
                  if plan['类型'] == '联动补证' and plan['可排单']), None)
    if joint is None:
        pytest.skip('样例缺少可排联动方案')

    # 通过内部台账把该琴安排到两字段联动方案，再走 HTTP 回执链路。
    live_board = get_board(board_id)
    ticket = live_board.tickets[key]
    plan = next(item for item in ticket.plans if item.name == joint['方案'])
    ticket.scheduled = ScheduledRemedy(
        key, plan.plan_id, plan.name, plan.minutes, plan.base_estimate, plan.projected_estimate)
    name_by_title = {title: name for name, title in FIELD_TITLES.items()}
    raw_fields = [name_by_title[item['字段']] for item in joint['配套量测']]
    safe = {'wear_grade': 2, 'repair_count': 0, 'setup_age': 1,
            'photos': 30, 'price_index': 100, 'play_log': 50}

    partial = client.post(f'{ROUTE}/shifts/{board_id}/receipts',
                          json={'receipt_id': 'W-1', 'key': key,
                                'readings': {raw_fields[0]: safe[raw_fields[0]]}}).get_json()
    ticket_row = next(item for item in partial['琴单'] if item['单号'] == key)
    assert ticket_row['处置状态'] == '已开工（待回执）'
    assert ticket_row['锁定工时分钟'] > 0

    # 重试同一回执：工时余额与锁定值不变。
    retry = client.post(f'{ROUTE}/shifts/{board_id}/receipts',
                        json={'receipt_id': 'W-1', 'key': key,
                              'readings': {raw_fields[0]: safe[raw_fields[0]]}}).get_json()
    retry_row = next(item for item in retry['琴单'] if item['单号'] == key)
    assert retry_row['锁定工时分钟'] == ticket_row['锁定工时分钟']

    # 乱序到齐后重算二验。
    complete = client.post(f'{ROUTE}/shifts/{board_id}/receipts',
                           json={'receipt_id': 'W-2', 'key': key,
                                 'readings': {raw_fields[1]: safe[raw_fields[1]]}}).get_json()
    done = next(item for item in complete['琴单'] if item['单号'] == key)
    assert done['处置状态'] == '已重算二验'
    assert (complete['锁定工时分钟'] + complete['已排工时分钟']
            + complete['工时余额分钟'] == complete['工时总额分钟'])


def test_receipt_rejects_bad_payloads(client):
    board = _open(client)
    board_id = board['班次']
    row = next(item for item in board['琴单'] if item['处置状态'] == '已排单')
    missing = client.post(f'{ROUTE}/shifts/{board_id}/receipts',
                          json={'key': row['单号'], 'readings': {'photos': 10}})
    assert missing.status_code == 422 and missing.get_json()['code'] == 'INVALID_RECEIPT'
    unknown = client.post(f'{ROUTE}/shifts/{board_id}/receipts',
                          json={'receipt_id': 'Z', 'key': 'NO-KEY', 'readings': {'photos': 10}})
    assert unknown.status_code == 422


def test_open_shift_validates_risk_line(client):
    response = client.post(ROUTE + '/shifts', json={'risk_line': 2.0, 'minutes_budget': 120})
    assert response.status_code == 422 and response.get_json()['code'] == 'INVALID_BATCH'


def test_remediation_page_and_assets_render(client):
    page = client.get('/remediation')
    assert page.status_code == 200 and '琴台补证排单' in page.get_data(as_text=True)
    assert client.get('/static/remediation.js').status_code == 200
    assert client.get('/static/remediation.css').status_code == 200
    # 主工作台保留补证排单入口。
    assert '/remediation' in client.get('/').get_data(as_text=True)


def test_open_shift_accepts_custom_records(client):
    dataset = open_fixture()
    response = client.post(ROUTE + '/shifts',
                           json={'records': dataset['records'], 'as_of': dataset['as_of'],
                                 'risk_line': 0.35, 'minutes_budget': 180})
    assert response.status_code == 200
    board = response.get_json()
    assert board['二验风险线'] == 0.35 and board['工时总额分钟'] == 180
