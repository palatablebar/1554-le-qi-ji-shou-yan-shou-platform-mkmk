"""补证排单的不可变契约。

设计要点：
- ``FrozenModel`` 冻结开班时的特征状态、模型与校准锚点，回执到齐后仍用同一模型重算二验；
- ``RemedyPlan`` 是一张琴的一套补证方案，任一配套量测落到训练包络之外即标记为不可排；
- ``RemedyTicket`` 记录该琴当前的推演值、实测回执值、已锁定工时与处置状态；
- ``ShiftBoard`` 是开班后台账，预算（分钟）与各琴锁定工时始终守恒。
"""
from dataclasses import dataclass, field
from math import isfinite

from ..consignment_eval.contracts import Verification
from ..instrument_evidence.contracts import FeatureState
from ..return_prior_claim.contracts import Fit

RISK_LINE_FLOOR = 0.05
RISK_LINE_CEIL = 0.95
MINUTES_FLOOR = 30
MINUTES_CEIL = 960

# 各补证动作的现场分钟估价，与 interventions / joint 的用量（工位单位）区分。
SINGLE_MINUTES = {
    '补拍六张细节照片': 12,
    '现场延长十分钟试奏': 15,
    '重新校准留档': 30,
    '挂牌价向行情回调': 10,
}
JOINT_MINUTES = {
    '试奏与外观证据齐备': 24,
    '新校准平抑挂价': 36,
    '追回维修单补拍': 24,
    '修复磨痕延长试奏': 40,
    '对照行情留档': 20,
}


@dataclass(frozen=True, slots=True)
class FrozenModel:
    """开班冻结的模型环境，重算二验时必须复用，禁止重拟合。"""
    features: FeatureState
    kernel: Fit
    calibration: Verification

    def __post_init__(self):
        if self.kernel.feature != self.features.fingerprint:
            raise ValueError('冻结模型的特征版本不一致')


@dataclass(frozen=True, slots=True)
class RemedyPlan:
    """单琴的一套补证方案。"""
    plan_id: str
    kind: str                      # single / joint
    name: str
    minutes: int
    changes: tuple[tuple[str, float, float], ...]   # (字段, 原值, 替换值)
    base_estimate: float           # 方案推演前的校准估计
    projected_estimate: float      # 方案推演后的校准估计
    out_of_domain: bool
    reason: str = ''               # 不可排时保留原因

    @property
    def eligible(self):
        return not self.out_of_domain and not self.reason

    def evidence(self, labels):
        return {'方案': self.name, '类型': '联动补证' if self.kind == 'joint' else '单项补证',
                '工时分钟': self.minutes, '推演预测': round(self.projected_estimate, 4),
                '预测变化': round(self.projected_estimate - self.base_estimate, 4),
                '超训练域': self.out_of_domain, '可排单': not self.out_of_domain and not self.reason,
                '配套量测': [{'字段': labels.get(field, field), '原值': before, '替换值': after}
                           for field, before, after in self.changes]}


@dataclass(frozen=True, slots=True)
class ScheduledRemedy:
    key: str
    plan_id: str
    plan_name: str
    minutes: int
    base_estimate: float
    projected_estimate: float


@dataclass(slots=True)
class RemedyTicket:
    key: str
    cohort: str
    risk_line: float
    base_estimate: float                      # 开班时校准估计
    current_estimate: float                   # 最近一次（重算）校准估计
    original_state: str                       # 开班处置：候选/暂停/人工判读/观察
    original_reason: str
    plans: tuple[RemedyPlan, ...] = ()
    scheduled: ScheduledRemedy | None = None
    locked_minutes: int = 0                   # 回执已确认的工时，永久保留
    actual: dict = field(default_factory=dict)
    expected_fields: tuple[str, ...] = ()
    received_fields: tuple[str, ...] = ()
    receipt_ids: tuple[str, ...] = ()
    note: str = ''

    @property
    def above_line(self):
        return self.current_estimate >= self.risk_line

    @property
    def complete(self):
        return bool(self.expected_fields) and set(self.received_fields) >= set(self.expected_fields)

    @property
    def schedulable_plans(self):
        # 回执到齐后按重算结果重新判断；未到齐的琴仍受开班硬约束（暂停/人工判读）限制。
        if not self.complete and self.original_state in {'暂停', '人工判读'}:
            return ()
        return tuple(plan for plan in self.plans
                     if plan.eligible
                     and plan.projected_estimate < self.risk_line
                     and plan.base_estimate >= self.risk_line)

    def state_label(self):
        if self.complete:
            return '已重算二验'
        if self.locked_minutes and not self.complete:
            return '已开工（待回执）'
        if self.scheduled is not None:
            return '已排单'
        if self.original_state in {'暂停', '人工判读'}:
            return self.original_state
        if not self.above_line:
            return '线外观察'
        if not self.schedulable_plans:
            return '无可行补证'
        return '候补'


def validate_shift_settings(risk_line, minutes_budget):
    if type(risk_line) not in (int, float) or isinstance(risk_line, bool) or not isfinite(risk_line):
        raise ValueError('二验风险线须为有限数值')
    if not RISK_LINE_FLOOR <= float(risk_line) <= RISK_LINE_CEIL:
        raise ValueError(f'二验风险线须在 {RISK_LINE_FLOOR} 与 {RISK_LINE_CEIL} 之间')
    if type(minutes_budget) is not int or not MINUTES_FLOOR <= minutes_budget <= MINUTES_CEIL:
        raise ValueError(f'本班工时须为 {MINUTES_FLOOR} 至 {MINUTES_CEIL} 之间的整数分钟')
    return float(risk_line), minutes_budget


@dataclass(slots=True)
class ShiftBoard:
    board_id: str
    risk_line: float
    minutes_budget: int
    model: FrozenModel
    tickets: dict
    applied_receipts: dict
    version: int = 0
    as_of: int = 96
    live_vectors: tuple = ()

    def locked_total(self):
        return sum(ticket.locked_minutes for ticket in self.tickets.values())

    def scheduled_total(self):
        return sum(ticket.scheduled.minutes for ticket in self.tickets.values()
                   if ticket.scheduled is not None)

    def remaining_budget(self):
        return self.minutes_budget - self.locked_total() - self.scheduled_total()

    def reconcile(self):
        """工时余额与方案状态守恒校验，任何签发前都必须通过。"""
        locked = self.locked_total()
        scheduled = self.scheduled_total()
        if locked + scheduled + self.remaining_budget() != self.minutes_budget:
            raise ArithmeticError('补证工时余额不平')
        for ticket in self.tickets.values():
            if ticket.scheduled is not None:
                plan = next((item for item in ticket.plans if item.plan_id == ticket.scheduled.plan_id), None)
                if plan is None or plan.out_of_domain or plan.reason:
                    raise ArithmeticError(f'{ticket.key} 的排单方案不在可排集合')
                if ticket.locked_minutes:
                    # 已开工琴的旧方案必须已退出待执行池，锁定工时只由回执保留。
                    raise ArithmeticError(f'{ticket.key} 同时存在锁定工时与待执行方案')
            for field_name in ticket.received_fields:
                if field_name not in ticket.actual:
                    raise ArithmeticError(f'{ticket.key} 的回执字段与实测值不一致')
        return True

    def snapshot(self, labels):
        self.reconcile()
        rows = []
        for ticket in sorted(self.tickets.values(), key=lambda item: item.key):
            chosen = ticket.scheduled
            active_fields = ()
            if chosen is not None:
                active_plan = next(item for item in ticket.plans
                                   if item.plan_id == chosen.plan_id)
                active_fields = tuple(sorted({change[0] for change in active_plan.changes}))
            pending = [labels.get(name, name) for name in
                       (ticket.expected_fields or active_fields)
                       if name not in ticket.received_fields]
            rows.append({
                '单号': ticket.key, '作业区': ticket.cohort, '处置状态': ticket.state_label(),
                '开班推演': round(ticket.base_estimate, 4), '当前推演': round(ticket.current_estimate, 4),
                '二验风险线': self.risk_line, '是否在线上': ticket.above_line,
                '开班处置': ticket.original_state, '锁定工时分钟': ticket.locked_minutes,
                '已排方案': chosen.plan_name if chosen else '—',
                '已排工时分钟': chosen.minutes if chosen else 0,
                '在执行方案字段': [labels.get(name, name) for name in active_fields],
                '待回执字段': pending,
                '已到实测': {labels.get(name, name): value for name, value in sorted(ticket.actual.items())},
                '回执': list(ticket.receipt_ids), '备注': ticket.note,
                '候选方案': [plan.evidence(labels) for plan in ticket.plans],
            })
        return {'班次': self.board_id, '版本': self.version, '二验风险线': self.risk_line,
                '工时总额分钟': self.minutes_budget, '锁定工时分钟': self.locked_total(),
                '已排工时分钟': self.scheduled_total(), '工时余额分钟': self.remaining_budget(),
                '琴单': rows}
