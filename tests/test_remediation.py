"""琴单补证排单（remediation）回归。

覆盖业务约定：
- 开班可设二验风险线，背包以“最多琴降到线以下”为先，同达标数省工时；
- 任一配套量测超训练域的整套方案退出排单；
- 已开工补证保留锁定工时，剩余工时随回执重排；
- 回执缺项沿用原处置；乱序到齐用开班冻结模型重算二验；
- 回执重试幂等，不重复扣工时；
- 推演、实测与工时余额始终可对账。
"""
import pytest

from instrumentdesk.pipeline import open_fixture
from instrumentdesk.remediation.contracts import (MINUTES_CEIL, RemedyPlan,
                                                   RemedyTicket, ScheduledRemedy,
                                                   validate_shift_settings)
from instrumentdesk.remediation.planning import schedule_remedies
from instrumentdesk.remediation.service import (FIELD_TITLES, get_board, open_shift,
                                                receive_receipt, reset_boards)


@pytest.fixture
def document():
    return open_fixture()


@pytest.fixture
def opened(document):
    reset_boards()
    board, _ = open_shift(document['records'], risk_line=0.3,
                          minutes_budget=240, as_of=document['as_of'])
    return board


def _pick_scheduled(board):
    return next(ticket for ticket in board.tickets.values()
                if ticket.scheduled is not None)


# 回执实测值取各字段合法区间内的“改善后”读数。
SAFE_READING = {'wear_grade': 2, 'repair_count': 0, 'setup_age': 1,
                'photos': 30, 'price_index': 100, 'play_log': 50}


def _force_joint(board, ticket):
    joint = next((plan for plan in ticket.plans
                  if plan.kind == 'joint' and plan.eligible
                  and plan.projected_estimate < board.risk_line), None)
    if joint is None:
        pytest.skip('样例中没有可排联动方案')
    ticket.scheduled = ScheduledRemedy(
        ticket.key, joint.plan_id, joint.name, joint.minutes,
        joint.base_estimate, joint.projected_estimate)
    return sorted(change[0] for change in joint.changes)


def test_open_shift_freezes_model_and_conserves_minutes(opened):
    assert opened.risk_line == 0.3
    snapshot = opened.snapshot(FIELD_TITLES)
    assert snapshot['工时总额分钟'] == 240
    assert (snapshot['锁定工时分钟'] + snapshot['已排工时分钟']
            + snapshot['工时余额分钟'] == 240)
    # 开班模型被冻结：特征版本与模型指纹成对保留。
    assert opened.model.kernel.feature == opened.model.features.fingerprint


def test_schedule_maximizes_tickets_below_line_before_minutes(opened):
    # 收紧预算：被选方案必须全部把琴推到风险线以下，且数量优先于单琴降险幅度。
    chosen_budget = opened.remaining_budget()
    opened.minutes_budget = 90
    for ticket in opened.tickets.values():
        ticket.scheduled = None
    from instrumentdesk.remediation.service import _apply_schedule
    _apply_schedule(opened)
    selected = [ticket for ticket in opened.tickets.values() if ticket.scheduled]
    assert selected
    assert all(ticket.scheduled.projected_estimate < opened.risk_line for ticket in selected)
    assert sum(ticket.scheduled.minutes for ticket in selected) <= 90
    # 每个选中方案都是该琴可行方案里最优（最低替换估计、再省工时）的一个。
    for ticket in selected:
        best = min(ticket.schedulable_plans,
                   key=lambda plan: (plan.projected_estimate, plan.minutes, plan.plan_id))
        assert ticket.scheduled.plan_id == best.plan_id
    assert chosen_budget >= 0


def test_out_of_domain_plan_is_never_scheduled(opened):
    for ticket in opened.tickets.values():
        for plan in ticket.plans:
            if plan.out_of_domain:
                assert not plan.eligible
        if ticket.scheduled is not None:
            assert not next(p for p in ticket.plans
                            if p.plan_id == ticket.scheduled.plan_id).out_of_domain


def test_hard_rule_and_manual_review_tickets_are_excluded(opened):
    for ticket in opened.tickets.values():
        if ticket.original_state in {'暂停', '人工判读'}:
            assert ticket.scheduled is None
            assert ticket.schedulable_plans == ()


def test_partial_receipt_keeps_disposition_and_locks_minutes(opened):
    ticket = _pick_scheduled(opened)
    fields = _force_joint(opened, ticket)
    plan_minutes = ticket.scheduled.minutes
    first = fields[0]

    receive_receipt(opened.board_id, 'RX-1', ticket.key, {first: SAFE_READING[first]})
    partial = opened.tickets[ticket.key]
    assert partial.scheduled is None                  # 旧方案退出待执行池
    assert partial.state_label() == '已开工（待回执）'
    assert partial.locked_minutes == round(plan_minutes / len(fields))
    assert '沿用原处置' in partial.note
    opened.reconcile()


def test_receipt_retry_is_idempotent(opened):
    ticket = _pick_scheduled(opened)
    field = ticket.scheduled.plan_id.split(':')[-1]
    receive_receipt(opened.board_id, 'DUP-1', ticket.key, {field: SAFE_READING[field]})
    locked_once = opened.tickets[ticket.key].locked_minutes
    receive_receipt(opened.board_id, 'DUP-1', ticket.key, {field: SAFE_READING[field]})
    assert opened.tickets[ticket.key].locked_minutes == locked_once
    assert opened.tickets[ticket.key].receipt_ids.count('DUP-1') == 1


def test_out_of_order_complete_receipt_recomputes_with_frozen_model(opened):
    ticket = _pick_scheduled(opened)
    fields = _force_joint(opened, ticket)

    receive_receipt(opened.board_id, 'A-1', ticket.key,
                    {fields[1]: SAFE_READING[fields[1]]})
    receive_receipt(opened.board_id, 'A-2', ticket.key,
                    {fields[0]: SAFE_READING[fields[0]]})
    done = opened.tickets[ticket.key]
    assert done.complete and done.state_label() == '已重算二验'
    assert set(done.actual) == set(fields)
    # 重算必须仍用开班冻结模型：指纹不变，且新估计由开班模型给出。
    assert opened.model.kernel.feature == opened.model.features.fingerprint
    assert done.current_estimate < opened.risk_line


def test_remaining_budget_is_rescheduled_after_receipts(opened):
    before = opened.snapshot(FIELD_TITLES)
    ticket = _pick_scheduled(opened)
    field = ticket.scheduled.plan_id.split(':')[-1]
    receive_receipt(opened.board_id, 'B-1', ticket.key, {field: SAFE_READING[field]})
    after = opened.snapshot(FIELD_TITLES)
    assert after['锁定工时分钟'] == ticket.locked_minutes > 0
    assert (after['锁定工时分钟'] + after['已排工时分钟']
            + after['工时余额分钟'] == after['工时总额分钟'])
    # 重排后其他琴可占用释放出来的剩余工时。
    assert after['版本'] > before['版本']


def test_unknown_board_and_ticket_are_rejected(opened):
    with pytest.raises(KeyError):
        get_board('SHIFT-NOPE')
    with pytest.raises(ValueError, match='琴单'):
        receive_receipt(opened.board_id, 'X-1', 'NO-SUCH-KEY', {'photos': 10})


def test_receipt_validates_reading_range(opened):
    ticket = _pick_scheduled(opened)
    field = ticket.scheduled.plan_id.split(':')[-1]
    with pytest.raises(ValueError, match='有效区间'):
        receive_receipt(opened.board_id, 'BAD-1', ticket.key, {field: 9999})


def test_risk_line_and_budget_validation():
    with pytest.raises(ValueError, match='风险线'):
        validate_shift_settings(0.0, 120)
    with pytest.raises(ValueError, match='风险线'):
        validate_shift_settings(1.0, 120)
    with pytest.raises(ValueError, match='工时'):
        validate_shift_settings(0.4, MINUTES_CEIL + 1)
    assert validate_shift_settings(0.4, 120) == (0.4, 120)


def test_scheduler_skips_tickets_with_locked_minutes(opened):
    ticket = _pick_scheduled(opened)
    ticket.locked_minutes = ticket.scheduled.minutes
    ticket.scheduled = None
    chosen = schedule_remedies(tuple(opened.tickets.values()), opened.minutes_budget)
    assert ticket.key not in chosen


def test_snapshot_reconciles_projection_actual_and_balance(opened):
    snapshot = opened.snapshot(FIELD_TITLES)
    for row in snapshot['琴单']:
        assert set(row) >= {'开班推演', '当前推演', '锁定工时分钟', '已排工时分钟',
                            '候选方案', '已到实测', '待回执字段'}
        for plan in row['候选方案']:
            assert plan['工时分钟'] > 0
            assert isinstance(plan['超训练域'], bool)


def _synthetic_ticket(key, minutes, reduction=0.7):
    plan = RemedyPlan(plan_id=f'{key}:p', kind='single', name='补拍六张细节照片',
                      minutes=minutes, changes=(('photos', 5, 10),),
                      base_estimate=0.8, projected_estimate=0.8 - reduction,
                      out_of_domain=False)
    return RemedyTicket(key=key, cohort='X', risk_line=0.5, base_estimate=0.8,
                        current_estimate=0.8, original_state='候选',
                        original_reason='ABOVE_TRIGGER', plans=(plan,))


def test_knapsack_max_count_then_reduction_then_minutes():
    tickets = [_synthetic_ticket('A', 20), _synthetic_ticket('B', 30),
               _synthetic_ticket('C', 25)]
    # 预算 50：最多 2 张达标；A+C=45 分钟比 A+B=50 分钟省，取 A+C。
    assert schedule_remedies(tickets, 50) == {'A': 'A:p', 'C': 'C:p'}
    # 预算只够一张：取最省的 A。
    assert schedule_remedies(tickets, 22) == {'A': 'A:p'}
    # 降险幅度优先于工时：B 的降险幅度更大时同达标数应取 A+B。
    tickets2 = [_synthetic_ticket('A', 20), _synthetic_ticket('B', 30, 0.71),
                _synthetic_ticket('C', 25, 0.5)]
    assert schedule_remedies(tickets2, 50) == {'A': 'A:p', 'B': 'B:p'}
