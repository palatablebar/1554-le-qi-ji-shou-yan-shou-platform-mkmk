# CONSIGNMENT运行手册

更换班次或复算派单时使用。先确认 `/health` 返回 `ok`，再检查以下入口和凭证中的 `run_id`。

| 文档或路由 | 用途 |
|---|---|
| `sample_data/consignment_notes_sample.json` | 同时提供拟合、校准、回放和当班的样例 |
| `GET /api/instrumentdesk/overview` | 默认额度和样例处置 |
| `POST /api/instrumentdesk/run` | 用 `capacity` 和 `strategy` 调整派单，也可同时提供 `records` 与 `as_of` |
| `GET /api/instrumentdesk/stages/<环节>` | 样例的分环节核对，可传相同额度、策略 |

导入 JSON 对象时 `records` 为 1–2500 条单据，`as_of` 为整数工日；默认第 96 日。额度接受 1–60，策略接受 `balanced` 或 `focus`。入站异常保留于第一环节。整批缺少成熟窗口时响应 422 并给出原因。

```sh
docker compose exec -T app python -m instrumentdesk.entry evaluate --input sample_data/consignment_notes_sample.json --capacity 9
```

在网页筛选单号、作业区或原因，点击结果中的单号查看完整字段与处置证据。下载 JSON 可检视结果、对照原始资料摘要和模型特征版本。

## 琴台补证排单

页面入口 `http://127.0.0.1:18653/remediation`，台账在进程内保存，重启服务后需重新开班。

| 路由 | 用途 |
|---|---|
| `POST /api/instrumentdesk/remediation/shifts` | 开班：`risk_line`（0.05–0.95）、`minutes_budget`（30–960 分钟），可带 `records` 与 `as_of`，不带则用随附样例 |
| `GET /api/instrumentdesk/remediation/shifts/<board_id>` | 查开班台账：推演、候选方案、实测、锁定与余额 |
| `POST /api/instrumentdesk/remediation/shifts/<board_id>/receipts` | 登记回执：`receipt_id`、`key`、`readings`（字段名到实测值） |

```sh
curl -s -XPOST localhost:18653/api/instrumentdesk/remediation/shifts \
  -H 'Content-Type: application/json' \
  -d '{"risk_line":0.35,"minutes_budget":240}'
```

回执可分次提交：缺项沿用原处置并按字段比例锁定工时，字段到齐（顺序不限）后用开班冻结模型重算二验，再对剩余工时重排。相同 `receipt_id` 重试为幂等操作，不会重复扣工时。读数须落在 `docs/SPEC.md` 单据字段的有效区间内，否则返回 422。
