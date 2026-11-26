"""补证方案生成与按琴降险的工时排单。

方案来自两条既有推演链路：
- ``interventions.propose_authentication_window``：单项量测调整；
- ``joint.options``：多配套量测联动。
每套方案都用开班冻结的模型重新打分；任一配套量测替换后超出训练包络，
整套方案标记 ``out_of_domain`` 并退出排单（不允许只执行其中一部分）。
"""
from dataclasses import replace

from ..consignment_eval.service import check_point
from ..instrument_evidence.contracts import RAW_KEYS
from ..instrument_evidence.interventions import propose_authentication_window
from ..instrument_evidence.joint import options as joint_options
from ..instrument_evidence.service import numeric_fields
from ..return_prior_claim.service import predict_one
from .contracts import JOINT_MINUTES, SINGLE_MINUTES, RemedyPlan


def score_vector(vector, model):
    """用冻结的开班模型（特征版本、参数、校准）估计二验概率。"""
    scored = predict_one(model.kernel, vector)
    return check_point(scored, model.calibration).estimate


def apply_changes(vector, reference, changes):
    modified = tuple(changes.get(field, value)
                     for field, value in zip(RAW_KEYS, vector.input_values, strict=True))
    scaled, factors, excursions = numeric_fields(modified, reference)
    scenario = replace(vector, values=scaled, factors=factors,
                       input_values=modified, excursions=excursions)
    return scenario, excursions


def build_plans(vector, model):
    """对一张琴展开全部补证方案，并逐套做训练域审查。"""
    reference = model.features
    base = score_vector(vector, model)
    plans = []

    for proposal in propose_authentication_window(vector.input_values, vector.missing):
        minutes = SINGLE_MINUTES.get(proposal.name)
        if minutes is None:
            raise ValueError(f'未登记工时的补证动作：{proposal.name}')
        scenario, excursions = apply_changes(vector, reference, {proposal.field: proposal.after})
        projected = score_vector(scenario, model)
        plans.append(RemedyPlan(
            plan_id=f'{vector.key}:S:{proposal.field}', kind='single', name=proposal.name,
            minutes=minutes, changes=((proposal.field, proposal.before, proposal.after),),
            base_estimate=base, projected_estimate=projected,
            out_of_domain=bool(excursions),
            reason='配套量测超训练域：' + '、'.join(excursions) if excursions else ''))

    for action in joint_options(vector.input_values, vector.missing):
        minutes = JOINT_MINUTES.get(action.case)
        if minutes is None:
            raise ValueError(f'未登记工时的联动动作：{action.case}')
        changes = tuple((field, before, after) for field, (before, after) in
                        sorted(action.changes.items(), key=lambda item: RAW_KEYS.index(item[0])))
        replacement = {field: after for field, _, after in changes}
        scenario, excursions = apply_changes(vector, reference, replacement)
        projected = score_vector(scenario, model)
        plans.append(RemedyPlan(
            plan_id=f'{vector.key}:J:{action.case}', kind='joint', name=action.case,
            minutes=minutes, changes=changes, base_estimate=base,
            projected_estimate=projected, out_of_domain=bool(excursions),
            reason='配套量测超训练域：' + '、'.join(excursions) if excursions else ''))

    return tuple(plans), base


def choose_best_plan(ticket):
    """同一琴的可排方案中，优先降险后余量最大，其次工时最省，ID 稳定。"""
    candidates = ticket.schedulable_plans
    if not candidates:
        return None
    return min(candidates, key=lambda plan: (plan.projected_estimate, plan.minutes, plan.plan_id))


def schedule_remedies(tickets, budget):
    """0/1 分组背包：每张琴至多选中一套方案。

    目标次序（与业务约定一致）：
    1. 降到二验风险线以下的琴数最多；
    2. 达标数相同时，总降险幅度最大（替换估计之和最小）；
    3. 再相同时，占用工时最少，把分钟留给后续回执。
    已开工（locked_minutes>0）的琴不参与本轮排单，其锁定工时已从预算扣除。
    """
    groups = []
    for ticket in sorted(tickets, key=lambda item: item.key):
        if ticket.locked_minutes > 0 or ticket.scheduled is not None:
            continue
        plan = choose_best_plan(ticket)
        if plan is None:
            continue
        groups.append((ticket, plan))

    width = budget + 1
    count = [0] * width
    score = [0.0] * width
    used = [0] * width          # 该容量最优解实际占用的分钟，用于第三目标省工时
    # keep[index][capacity] 为 True 时，第 index 组（1 基）的方案在最优解中被选中。
    keep = [[False] * width for _ in range(len(groups) + 1)]

    for index, (ticket, plan) in enumerate(groups, start=1):
        weight = plan.minutes
        reduction = plan.base_estimate - plan.projected_estimate
        next_count = count.copy()
        next_score = score.copy()
        next_used = used.copy()
        for capacity in range(weight, width):
            take_cap = capacity - weight
            candidate_count = count[take_cap] + 1
            candidate_score = score[take_cap] + reduction
            candidate_used = used[take_cap] + weight
            better = (
                candidate_count > next_count[capacity]
                or (candidate_count == next_count[capacity]
                    and candidate_score > next_score[capacity] + 1e-12)
                or (candidate_count == next_count[capacity]
                    and abs(candidate_score - next_score[capacity]) <= 1e-12
                    and candidate_used < next_used[capacity]))
            if better:
                next_count[capacity] = candidate_count
                next_score[capacity] = candidate_score
                next_used[capacity] = candidate_used
                keep[index][capacity] = True
        count = next_count
        score = next_score
        used = next_used

    # 标准回溯：被选中则跳到选前容量，否则跳到上一行同容量。
    chosen = {}
    capacity = budget
    for index in range(len(groups), 0, -1):
        if keep[index][capacity]:
            ticket, plan = groups[index - 1]
            chosen[ticket.key] = plan.plan_id
            capacity -= plan.minutes
    return chosen
