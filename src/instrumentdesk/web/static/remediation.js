'use strict';
// 琴台补证排单页：开班冻结 → 台账对账 → 回执重排（推演/实测/工时余额）。
const base = `/api/${document.body.dataset.endpoint}`;
const byId = (id) => document.getElementById(id);
const numberFmt = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 4});

// 中文量测名 → 原始字段名，与后端 FIELDS 保持一致。
const FIELD_BY_TITLE = {
  '外观磨损分': 'wear_grade', '历史维修次数': 'repair_count', '距上次校准': 'setup_age',
  '有效细节照片': 'photos', '挂牌价与行情比': 'price_index', '试奏留档时长': 'play_log',
};
const FIELD_RANGES = {
  wear_grade: [1, 10], repair_count: [0, 8], setup_age: [1, 270],
  photos: [2, 32], price_index: [51, 155], play_log: [0, 55],
};

let board = null;
let activeTicket = null;

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined && text !== null) element.textContent = String(text);
  if (className) element.className = className;
  return element;
}

function fmt(value) {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'boolean') return value ? '是' : '否';
  if (typeof value === 'number') return numberFmt.format(value);
  if (Array.isArray(value)) return value.length ? value.join('、') : '—';
  return String(value);
}

function setStatus(message, warning = false) {
  const status = byId('status');
  status.textContent = message;
  status.toggleAttribute('data-warning', warning);
}

async function callApi(path, options) {
  const response = await fetch(base + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.message || '请求失败');
  return data;
}

function renderKpis() {
  byId('kpi-line').textContent = fmt(board['二验风险线']);
  byId('kpi-budget').textContent = board['工时总额分钟'];
  byId('kpi-locked').textContent = board['锁定工时分钟'];
  byId('kpi-scheduled').textContent = board['已排工时分钟'];
  byId('kpi-balance').textContent = board['工时余额分钟'];
  byId('board-id').textContent = board['班次'];
  byId('board-version').textContent = board['版本'];
  byId('board-label').textContent = `班次 ${board['班次']}`;

  // 工时守恒是页面对账的硬约束，前端再核一次。
  const total = board['锁定工时分钟'] + board['已排工时分钟'] + board['工时余额分钟'];
  if (total !== board['工时总额分钟']) {
    setStatus(`工时余额不平：${total} ≠ ${board['工时总额分钟']}`, true);
  }
}

function stateBadge(state) {
  const badge = node('span', state, 'state');
  badge.dataset.state = state;
  return badge;
}

function renderTickets() {
  const host = byId('ticket-rows');
  host.replaceChildren();
  const keyword = byId('ticket-filter').value.trim().toLocaleLowerCase('zh-CN');
  const stateFilter = byId('state-filter').value;
  const rows = board['琴单'].filter((row) =>
    (!stateFilter || row['处置状态'] === stateFilter) &&
    (!keyword || [row['单号'], row['作业区'], row['处置状态'], row['备注']]
      .some((text) => String(text).toLocaleLowerCase('zh-CN').includes(keyword))));
  byId('ticket-count').textContent = `${rows.length}/${board['琴单'].length} 张琴`;
  if (!rows.length) {
    host.append(node('p', '当前筛选下没有琴单', 'empty'));
    return;
  }

  const table = node('table');
  const head = table.createTHead().insertRow();
  ['单号', '作业区', '处置状态', '开班推演', '当前推演', '风险线',
   '锁定工时', '已排方案 / 分钟', '待回执', '已到实测', '备注'].forEach((title) => {
    const th = node('th', title);
    th.scope = 'col';
    head.append(th);
  });
  const body = table.createTBody();
  for (const row of rows) {
    const tr = body.insertRow();
    const keyCell = tr.insertCell();
    const link = node('button', row['单号'], 'item-link');
    link.type = 'button';
    link.addEventListener('click', () => inspectTicket(row['单号']));
    keyCell.append(link);
    tr.insertCell().textContent = fmt(row['作业区']);
    tr.insertCell().append(stateBadge(row['处置状态']));
    tr.insertCell().textContent = fmt(row['开班推演']);
    tr.insertCell().textContent = fmt(row['当前推演']);
    tr.insertCell().textContent = fmt(row['二验风险线']);
    tr.insertCell().textContent = fmt(row['锁定工时分钟']);
    tr.insertCell().textContent = row['已排方案'] === '—'
      ? '—' : `${row['已排方案']} · ${row['已排工时分钟']} 分钟`;
    tr.insertCell().textContent = fmt(row['待回执字段']);
    tr.insertCell().textContent = fmt(Object.entries(row['已到实测'])
      .map(([name, value]) => `${name} ${value}`));
    tr.insertCell().textContent = fmt(row['备注']);
  }
  host.append(table);
}

function renderStateOptions() {
  const select = byId('state-filter');
  const current = select.value;
  const states = [...new Set(board['琴单'].map((row) => row['处置状态']))];
  select.replaceChildren(node('option', '全部状态'));
  states.forEach((state) => select.append(node('option', state)));
  select.value = states.includes(current) ? current : '';
}

function planTable(plans) {
  const wrap = node('div', undefined, 'plan-scroll');
  const table = node('table');
  const head = table.createTHead().insertRow();
  ['方案', '类型', '工时分钟', '推演预测', '预测变化', '超训练域', '可排单', '配套量测']
    .forEach((title) => {
      const th = node('th', title);
      th.scope = 'col';
      head.append(th);
    });
  const body = table.createTBody();
  for (const plan of plans) {
    const tr = body.insertRow();
    tr.insertCell().textContent = plan['方案'];
    tr.insertCell().textContent = plan['类型'];
    tr.insertCell().textContent = plan['工时分钟'];
    tr.insertCell().textContent = fmt(plan['推演预测']);
    tr.insertCell().textContent = fmt(plan['预测变化']);
    tr.insertCell().textContent = plan['超训练域'] ? '是（退出排单）' : '否';
    tr.insertCell().textContent = plan['可排单'] ? '是' : '否';
    tr.insertCell().textContent = plan['配套量测']
      .map((item) => `${item['字段']} ${item['原值']}→${item['替换值']}`).join('；');
  }
  wrap.append(table);
  return wrap;
}

function inspectTicket(key) {
  activeTicket = board['琴单'].find((row) => row['单号'] === key);
  const panel = byId('receipt-panel');
  const hint = byId('receipt-hint');
  const fieldsHost = byId('receipt-fields');
  fieldsHost.replaceChildren();

  const detail = node('div', undefined, 'ticket-detail');
  const summary = node('dl', undefined, 'record-fields');
  [['单号', activeTicket['单号']], ['作业区', activeTicket['作业区']],
   ['处置状态', activeTicket['处置状态']], ['开班推演', activeTicket['开班推演']],
   ['当前推演', activeTicket['当前推演']], ['二验风险线', activeTicket['二验风险线']],
   ['锁定工时分钟', activeTicket['锁定工时分钟']],
   ['已排方案', activeTicket['已排方案']],
   ['待回执字段', activeTicket['待回执字段']],
   ['已到实测', Object.entries(activeTicket['已到实测']).map(([k, v]) => `${k} ${v}`).join('、') || '—'],
  ].forEach(([label, value]) => {
    summary.append(node('dt', label), node('dd', fmt(value)));
  });
  detail.append(summary, node('h3', '候选补证方案（含超训练域标记）', 'inner-heading'),
                planTable(activeTicket['候选方案']));

  const fields = activeTicket['待回执字段'].length
    ? activeTicket['待回执字段']
    : activeTicket['在执行方案字段'];
  if (fields.length) {
    panel.hidden = false;
    hint.textContent = `${key} · 回执可分次提交；缺项沿用原处置，字段到齐后用开班模型重算二验。`;
    for (const title of fields) {
      const rawName = FIELD_BY_TITLE[title];
      const [low, high] = FIELD_RANGES[rawName];
      const label = node('label', `${title}（${low}–${high}）`);
      const input = document.createElement('input');
      input.type = 'number';
      input.dataset.field = rawName;
      input.dataset.title = title;
      input.min = low;
      input.max = high;
      input.step = 'any';
      label.append(input);
      fieldsHost.append(label);
    }
  } else {
    panel.hidden = true;
  }
  fieldsHost.before(detail);
  panel.scrollIntoView({block: 'nearest'});
}

function redraw(nextBoard) {
  board = nextBoard;
  renderKpis();
  renderStateOptions();
  renderTickets();
  setStatus(`台账已更新（版本 ${board['版本']}）`);
}

byId('open-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = byId('open-button');
  button.disabled = true;
  try {
    const payload = {
      risk_line: Number(byId('risk-line').value),
      minutes_budget: Number(byId('minutes-budget').value),
    };
    redraw(await callApi('/shifts', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    }));
    byId('receipt-panel').hidden = true;
  } catch (error) {
    setStatus(error.message, true);
  } finally {
    button.disabled = false;
  }
});

byId('receipt-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  if (!board || !activeTicket) return;
  const readings = {};
  for (const input of byId('receipt-fields').querySelectorAll('input')) {
    if (input.value === '') continue;
    const value = Number(input.value);
    const [low, high] = FIELD_RANGES[input.dataset.field];
    if (!Number.isFinite(value) || value < low || value > high) {
      setStatus(`${input.dataset.title} 读数须在 ${low}–${high} 之间`, true);
      return;
    }
    readings[input.dataset.field] = value;
  }
  if (!Object.keys(readings).length) {
    setStatus('请至少填写一个现场实测值', true);
    return;
  }
  const receiptId = byId('receipt-id').value.trim();
  if (!receiptId) {
    setStatus('请填写回执编号（重试同编号不会重复扣工时）', true);
    return;
  }
  try {
    redraw(await callApi(`/shifts/${board['班次']}/receipts`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({receipt_id: receiptId, key: activeTicket['单号'], readings}),
    }));
    inspectTicket(activeTicket['单号']);
    setStatus('回执已登记，剩余工时已重排');
  } catch (error) {
    setStatus(error.message, true);
  }
});

byId('ticket-filter').addEventListener('input', renderTickets);
byId('state-filter').addEventListener('change', renderTickets);
