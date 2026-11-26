"""补证排单服务：开班冻结模型、回执驱动重算与工时守恒台账。

业务规则对应：
- 开班冻结特征/模型/校准，后续回执一律用该“开班模型”重算二验，禁止重拟合；
- 按单琴降险排单：背包目标是让最多琴降到二验风险线以下，同达标数取降险幅度，再取省工时；
- 任一配套量测超训练域的整套方案退出排单（见 :mod:`remediation.planning`）；
- 已开工补证的锁定工时永久保留，回执到齐重算后只对剩余工时重排；
- 回执缺项沿用原处置；字段乱序到齐后才重算；``receipt_id`` 重试幂等、不重复扣工时。
"""
from dataclasses import dataclass, replace
from threading import RLock
from uuid import uuid4

from ..consignment_eval.contracts import Assessment
from ..consignment_eval.service import prepare_verification
from ..consignment_notes.contracts import FIELDS
from ..consignment_notes.service import load_samples
from ..instrument_evidence.contracts import RAW_KEYS
from ..instrument_evidence.service import fit_features, numeric_fields, transform_windows
from ..return_observation.contracts import WindowRule
from ..return_observation.service import build_windows, model_inputs
from ..return_prior_claim.service import fit_model, predict
from .contracts import (FrozenModel, RemedyTicket, ScheduledRemedy, ShiftBoard,
                        validate_shift_settings)
from .planning import build_plans, schedule_remedies, score_vector

_STORES = {}
_LOCK = RLock()
FIELD_TITLES = {name: spec[0] for name, spec in FIELDS.items()}


@dataclass(frozen=True, slots=True)
class ShiftContext:
    model: FrozenModel
    live_vectors: tuple
    as_of: int


def build_shift_context(records, as_of):
    """复刻主管线的冻结步骤，返回开班模型与当班特征向量。"""
    intake = load_samples(records, as_of)
    rule = replace(WindowRule.standard(allow_censor=False), as_of=as_of)
    windows = build_windows(intake.entries, rule)
    model_inputs(windows)
    state = fit_features(windows.train)
    features = transform_windows(windows, state)
    kernel = fit_model(features.train, state.fingerprint)
    calibration = prepare_verification(predict(kernel, features.calibration, state.fingerprint))
    return ShiftContext(FrozenModel(state, kernel, calibration), features.live, as_of), intake


def _base_disposition(vector, model):
    """与 authentication_window 对齐的开班处置（状态与原因码，用于展示与暂停判断）。"""
    from ..authentication_window.contracts import Policy
    from ..authentication_window.service import recommend

    estimate = score_vector(vector, model)
    raw = predict(model.kernel, (vector,), model.features.fingerprint)[0]
    assessment = Assessment(raw, estimate, None, None, False)
    job = recommend(assessment, frozenset(), Policy.select(12, 'focus'))
    return job.state, job.reason, estimate


def open_shift(records, risk_line, minutes_budget, *, as_of=96, board_id=None):
    """开班：冻结模型、展开各琴补证方案，并完成首轮降险排单。"""
    line, budget = validate_shift_settings(risk_line, minutes_budget)
    context, intake = build_shift_context(records, as_of)
    model = context.model

    tickets = {}
    for vector in context.live_vectors:
        state, reason, estimate = _base_disposition(vector, model)
        plans, base = build_plans(vector, model)
        tickets[vector.key] = RemedyTicket(
            key=vector.key, cohort=vector.cohort, risk_line=line,
            base_estimate=round(base, 6), current_estimate=round(base, 6),
            original_state=state, original_reason=reason, plans=plans)

    board = ShiftBoard(
        board_id=board_id or f'SHIFT-{uuid4().hex[:10].upper()}',
        risk_line=line, minutes_budget=budget, model=model,
        tickets=tickets, applied_receipts={}, as_of=as_of,
        live_vectors=context.live_vectors)
    _apply_schedule(board)
    board.reconcile()
    with _LOCK:
        _STORES[board.board_id] = board
    return board, intake


def _apply_schedule(board):
    """用剩余预算对可排琴执行背包，并把结果写回台账。"""
    chosen = schedule_remedies(tuple(board.tickets.values()), board.remaining_budget())
    for ticket in board.tickets.values():
        plan_id = chosen.get(ticket.key)
        if plan_id is None:
            ticket.scheduled = None
            continue
        plan = next(item for item in ticket.plans if item.plan_id == plan_id)
        ticket.scheduled = ScheduledRemedy(
            key=ticket.key, plan_id=plan.plan_id, plan_name=plan.name,
            minutes=plan.minutes, base_estimate=plan.base_estimate,
            projected_estimate=plan.projected_estimate)
    board.version += 1


def _validate_reading(field, value):
    if field not in FIELDS:
        raise ValueError(f'未登记的量测字段：{field}')
    _, _, low, high = FIELDS[field]
    if type(value) not in (int, float) or isinstance(value, bool):
        raise ValueError(f'{field} 回执须为数值')
    if not low <= float(value) <= high:
        raise ValueError(f'{field} 回执 {value} 超出有效区间 {low}–{high}')
    return float(value)


def _expected_fields_for(ticket):
    """该琴在执行方案涉及的全部配套量测字段（单项或联动）。"""
    if ticket.scheduled is None:
        return ()
    plan = next(item for item in ticket.plans if item.plan_id == ticket.scheduled.plan_id)
    return tuple(sorted({change[0] for change in plan.changes}))


def receive_receipt(board_id, receipt_id, key, readings):
    """登记一张琴的现场回执，必要时用开班模型重算二验并触发剩余工时重排。

    幂等：相同 ``receipt_id`` 重复提交直接返回当前台账，不重复锁定工时。
    缺项：只登记已到实测与对应工时，处置沿用原方案，不做重算。
    到齐：无论字段到达顺序如何，均以开班冻结模型重算二验，再用剩余工时重排。
    """
    with _LOCK:
        board = _require_board(board_id)
        if receipt_id in board.applied_receipts:
            return board
        ticket = board.tickets.get(key)
        if ticket is None:
            raise ValueError(f'本班没有琴单 {key}')
        if not isinstance(readings, dict) or not readings:
            raise ValueError('回执须包含至少一个量测字段')

        validated = {field: _validate_reading(field, value) for field, value in readings.items()}
        expected = ticket.expected_fields or _expected_fields_for(ticket)
        if expected and not set(validated) <= set(expected):
            unexpected = sorted(set(validated) - set(expected))
            raise ValueError(f'回执字段 {unexpected} 不属于在执行方案的配套量测')

        ticket.actual.update(validated)

        if not expected:
            ticket.note = '回执到达但无在执行补证方案，实测仅留档'
            ticket.receipt_ids = (*ticket.receipt_ids, receipt_id)
            board.applied_receipts[receipt_id] = key
            board.version += 1
            board.reconcile()
            return board

        ticket.expected_fields = expected
        ticket.received_fields = tuple(name for name in expected if name in ticket.actual)

        # 已开工补证保留工时：回执覆盖的每个配套字段按方案工时比例锁定，只锁一次。
        if ticket.scheduled is not None:
            active_plan = next(item for item in ticket.plans
                               if item.plan_id == ticket.scheduled.plan_id)
            ticket.locked_minutes += round(active_plan.minutes * len(validated) / len(expected))
        ticket.receipt_ids = (*ticket.receipt_ids, receipt_id)
        board.applied_receipts[receipt_id] = key

        # 部分回执：旧方案退出待执行池，处置沿用，等待剩余字段。
        ticket.scheduled = None
        if set(ticket.received_fields) >= set(expected):
            _recompute_ticket(board, ticket)
        else:
            missing = sorted(set(expected) - set(ticket.received_fields))
            ticket.note = f'回执缺项（还差 {len(missing)} 项：{"、".join(missing)}），沿用原处置'
        _apply_schedule(board)
        board.reconcile()
        return board


def _recompute_ticket(board, ticket):
    """字段到齐：用开班模型对实测后的琴单重新评分、重建方案并更新处置。"""
    vector = next(item for item in board.live_vectors if item.key == ticket.key)
    merged = tuple(ticket.actual.get(field, value)
                   for field, value in zip(RAW_KEYS, vector.input_values, strict=True))
    scaled, factors, excursions = numeric_fields(merged, board.model.features)
    revised_vector = replace(vector, values=scaled, factors=factors,
                             input_values=merged, excursions=excursions)
    revised = score_vector(revised_vector, board.model)
    ticket.current_estimate = round(revised, 6)
    rebuilt_plans, _ = build_plans(revised_vector, board.model)
    ticket.plans = rebuilt_plans
    ticket.note = ('回执到齐，已用开班模型重算二验；'
                   + ('仍在线上，纳入剩余工时重排' if revised >= ticket.risk_line
                      else '已降到风险线以下'))


def get_board(board_id):
    with _LOCK:
        return _require_board(board_id)


def _require_board(board_id):
    board = _STORES.get(board_id)
    if board is None:
        raise KeyError(f'没有开班台账 {board_id}')
    return board


def reset_boards():
    with _LOCK:
        _STORES.clear()
