# 陶板试烧抗折强度估计

葵峪陶板试制工段的试样实验室的纯后端工作流。同批粉料在不同保温时间和压坯密度下会产生试烧质量差，所有试样等到破坏性抗折检测才发布会压住后续排程，少见工况又必须保留取样。向试烧排程交接估计抗折强度及模型预测区间，筛出需保留的破坏性试样。

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18280/healthz
curl --fail http://127.0.0.1:18280/api/workflow
```

直接访问 API 使用端口 19280，通过网关使用 18280，PostgreSQL 映射至 17780。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `panel-kiln-coupon-P3.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-ceramic-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/firing-coupon-reads` 定位 `panel-kiln-coupon-P3.csv`。自有批次通过 `POST /api/firing-coupon-reads` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 贝叶斯岭回归 指标 `holdout_strength_mae`。门槛为 ≤ 3.5，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18280/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-ceramic-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 业务发布接口

审批通过后，`GET /api/runs/{id}/release/firing-strength-estimates` 发布陶板试烧抗折强度估计的交接结果，主字段为 `predicted_bending_mpa`。
参数 `mode=all|routine|review` 用于筛选，`limit` 和 `offset` 用于分页。
按 `coupon_disposition` 返回分组数量和复核数，可把 `group_totals` 中的键传给 `group` 取得组内分页。
响应包含原始观测批次 SHA-256，便于下游追踪。

## 送检与开烧排程

送检会压碎陶板。获批的试烧抗折强度运行可作为窑次排程的底板，向开烧岗交接"哪些位已烧、每个位用什么板、送检哪块最值"。主计算见 `backend/src/domain/firing.py`。

| 规则 | 实现 |
|---|---|
| 只用获批运行建排程 | 排程接口先校验运行已 `approve` 且 `succeeded` |
| 送检前每占位须有替补 | 任一已占未开烧位没有在役替补时，送检返回 `409 slots_uncovered` |
| 替补可调配但不可共用 | 每块替补板唯一占用一个位（库内部分唯一索引）；开烧时可按最大匹配重新调配 |
| 挑哪块送检 | 在所有未排板里，选使待开烧板抗折预测区间**总宽度**期望缩减最多的那块（后验协方差秩一更新，精确期望） |
| 符合工况 | 送检与替补都限定在标定工况包络（实测历史的经验范围）内 |
| 预测下限过线 | 替补与开烧都要求预测下限 ≥ `minimum_mpa` |
| 并发按确认先后、重试不重复 | 送检写 `confirmed_at` 并以 `Idempotency-Key` 幂等；占位与送检对同一块板由 `plate_claims` 唯一索引按提交先后定胜负 |
| 实测入账后重估 | `record_measurement` 把实测值并入历史重估所有待开烧位 |
| 跌线换板、尽量多保位 | 开烧时重估下限跌线的位改用合格替补；替补不足时按最大匹配保住尽可能多的排程位 |
| 已开烧回读原预测区间 | 开烧把当时区间冻结进 `fired_*`，`GET` 回读不重算 |

1. 分析员对获批运行 `POST /api/runs/{id}/firing-schedules`，体含 `name` 与 `slots`（`position`、`plate_id`）。返回逐位当前预测区间与 `shortfall`（缺替补的位）。
2. 分析员 `POST /api/firing-schedules/{id}/substitutes`（`plate_ids`）批量配替补，或 `PUT /api/firing-schedules/{id}/slots/{slot_id}/substitute`（`plate_id`）单点调配。
3. `GET /api/firing-schedules/{id}/recommendation` 返回按期望宽度缩减排序的送检候选。
4. 分析员 `POST /api/firing-schedules/{id}/submissions`（`plate_id`，必带 `Idempotency-Key`）登记送检；重试返回原单、不重复压板。
5. `POST /api/firing-schedules/{id}/submissions/{submission_id}/measurement`（`measured_bending_mpa`）实测入账并触发重估。
6. `GET /api/firing-schedules/{id}/plan` 预览每位开烧动作；审核员 `POST /api/firing-schedules/{id}/fire`（可带 `Idempotency-Key`）执行开烧并生成回执。
7. `GET /api/firing-schedules/{id}` 回读各位冻结区间与最近一次开烧回执。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `soak_min` | 0–220 |
| `green_density` | 1.2–3 |
| `moisture_pct` | 0–15 |
| `bending_mpa` | 0–120 |
| `observed` | 0–1 |

调优字段为 `minimum_mpa`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
