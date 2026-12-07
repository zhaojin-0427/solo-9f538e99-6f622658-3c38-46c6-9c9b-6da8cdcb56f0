# 校圈放行台（Wheel Release）

修车师的校圈工单放行页：录入**最多 12 步固定顺序**的工序、每步对每根辐条的
张力**增减范围**、各辐条**张力限值**与**初测读数**；系统从当前进度出发，
按“逐步累加最不利增减且始终在限内”的规则算出**最多能连做几步**，
并通过“一张工单一张未回报放行单 + 凭单回报实测”的闭环支持
**少领几步早复测**或**一次领完**；回报后未做步骤作废、从实测值重算；
旧单重报幂等不改数据；剩余步骤无法放行时保留读数并指出可能越限的辐条。

技术栈：**Flask 3 + SQLite（标准库 sqlite3）+ 服务端 Jinja 页面 + 原生 CSS/JS**，
交付 **Dockerfile + docker-compose.yml**，一条命令启动演示网页。

---

## 1. 快速启动

### 方式 A：Docker Compose（交付方式，推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 首次构建会从 PyPI 安装 `Flask==3.0.3` 与 `gunicorn==22.0.0`（见 `requirements.txt`）。
- SQLite 数据库位于容器内 `/app/data/wheel.db`，通过卷映射到宿主机 **`./data/wheel.db`**；
  `docker compose restart` / 重建容器 / 宿主机重启后进度都在；`docker compose down -v`
  （本项目用的是绑定挂载，删除 `./data` 目录）可清空演示数据。
- 容器内置 `HEALTHCHECK` 探测 `/healthz`；Compose 也声明了同样的健康检查。
- 端口可用 `PORT` 之外的方式调整：修改 `docker-compose.yml` 的 `ports`（如 `8080:8000`）。
- 可选环境变量：`WHEEL_DB_PATH`（数据库路径）、`WHEEL_SECRET_KEY`（会话签名密钥，
  Compose 给了演示默认值，正式使用请覆盖）、`WHEEL_BUSY_TIMEOUT`（SQLite 写忙时的
  短等毫秒数，默认 5000；设为 0 表示不等待、提交当场退回，不跳错误页）。

启动后首页有两个**一键示例**：

- **▶ 载入正常示例（6 辐条 / 4 步，全程 K=4）**：可走完整闭环
  （开单领 2 步 → 回报第 2 步实测 → 重算 K=2 → 领完 2 步 → 完工）。
- **⚠ 载入越限预警示例（4 辐条 / 3 步）**：首步最坏情况就让 A1 低于下限
  （103−6=97<100）、A2 高于上限（137+5=142>140），首屏即展示风险辐条清单与拦截态。

### 方式 B：本地直接运行（无需 Docker）

```bash
python3 -m pip install -r requirements.txt   # 本机自测用：另需 pytest
./run.sh                                       # 默认 0.0.0.0:8000，DB 在 ./data/wheel.db
# 或：WHEEL_PORT=8000 python3 wsgi.py
```

> 本仓库开发/自测环境为 Python 3.11.2；应用代码兼容 Python 3.10+。

### 跑自测

```bash
python3 -m pytest tests/ -q
# 28 passed
```

---

## 2. 业务规则与算法（核心）

核心逻辑在 `wheel_release/logic.py`，是不依赖 Web/数据库的纯函数 `build_plan()`，
便于单测覆盖。

### 2.1 数据语义

- 一个工单有若干辐条（表单支持 1–24 根），每根辐条有 `[t_min, t_max]` 限值与
  当前读数 `T`（建单时等于初测值；每次回报后等于该单填报的实测值）。
- 步骤固定顺序、序号从 1 连续、最多 12 步；第 `s` 步对第 `i` 根辐条给出变化区间
  `[d_low, d_high]`（`d_low ≤ d_high`，可为负数；空白按 0 处理）。
- 工单 `progress` = 已回报完成的绝对步数；下一道待做步骤序号为 `progress+1`。

### 2.2 最坏包络与“最多连做 K 步”

对从当前进度开始的第 `k` 个连做前缀（对应固定步骤 `progress+k`），
每根辐条的**可能张力区间**为：

```
[ T + Σ_{j=1..k} d_low_j ,  T + Σ_{j=1..k} d_high_j ]
```

判定规则：

1. 前缀 `k` 安全 ⇔ 该前缀下**每根辐条**的下端点 ≥ 下限 且 上端点 ≤ 上限
   （浮点比较带 1e-9 容差）。
2. 取**第一个不安全前缀** `k*`，则最多可连做 `K = k* − 1`；若所有前缀都安全，
   `K = 剩余步数`。即使更后面的前缀包络“恢复”，也不会放宽 K——连做必须步步安全。
3. 若当前读数本身已越限（前缀 0），或 `K=0` 且仍有剩余步骤，页面进入
   **blocked（暂无法放行）** 态：不允许开单，保留读数/进度，输出风险表。

双侧端点检查是“保证任何实际增减落在区间内都不越限”的充分条件，
比单条贪心轨迹更保守、可证明。页面“逐步最坏累加推演”表逐前缀、逐辐条展示
区间端点、裕度与越限标记（芯片 hover 可见限值/裕度）。

### 2.3 放行单状态机与回报

```
录入工单 ──► plan(K)
              │ K≥1
              ▼
        发放放行单 open（claim n ∈ [1, K]，快照基准读数）
              │ 施工 + 上量具
              ▼
   凭单回报：done ∈ [0, claim] + 每根辐条实测值
              │ 事务：单据 reported；写 N 条 measurement(progress=start+done)；
              │       work_orders.progress = start+done
              ▼
        从新实测重算 plan → 可再开单 / blocked 预警 / done 完工
```

- **同一工单至多一张 `open` 单**：应用层先查；数据库用
  `CREATE UNIQUE INDEX ... ON permits(order_id) WHERE status='open'` 兜底，
  并发/双击也不会产生两张未回报单。
- **未做部分作废**：回报只推进 `done` 步；领取但未完成的 `claim−done` 步
  不进入进度，下次推演从新基线重新考虑这些固定步骤。
- **旧单重报幂等**：回报路由发现单据已是 `reported` 时直接 flash 提示并重定向，
  不解析、不写入任何读数/进度；数据层 `report_permit` 还用
  `UPDATE ... WHERE id=? AND status='open'` 的 `rowcount` 做并发兜底
  （`PermitAlreadyReported`）。
- **K=0 拦截开单**：开单服务端用实时 `build_plan` 重新校验 `claim ≤ K`，
  不信任表单；直接 POST 越界 claim 会被拒绝并提示
  “最多只能连做 0 步……”。
- 回报的实测值**不做限值拦截**：真实量具读数可能已越限，正是需要保留并诊断的情形。

### 2.4 退回、暂存与并发（本次修复）

针对“零步复测被退回后表单跳回领单步数、实测变旧读数；数据库忙时跳错误页”等问题，
回报链路现在满足：

1. **未入账必说明原因且原进度不动**：步数越界、实测缺填/非数值、SQLite 忙、
   单据已报结等任何未入账情形，都以 303 回到本工单详情页并 flash
   “本次回报未入账：……”，放行单保持 `open`、工单进度与已入账读数一行不改，
   不出现 500 错误页。
2. **本标签页录入暂存（`sessionStorage`）**：回报表单的实做步数（含 0 步复测）、
   每根辐条已填读数与备注，在每次输入/提交时写入本标签页独立的草稿
   （键含一次性 `tabId`，`sessionStorage` 不跨标签页共享）。服务端退回或手动刷新后，
   原单回报表单自动原样恢复，师傅补填后**主动重提**即可。成功入账且内容一致时草稿静默清除。
3. **同单两标签页各恢复各的**：两个标签页的 `tabId` 与草稿互不可见，互不覆盖。
4. **SQLite 忙两种策略**：连接 `PRAGMA busy_timeout`（默认 5000ms，可用
   `WHEEL_BUSY_TIMEOUT` 调整，0=不等）。锁在窗口内释放则短等后正常入账；
   超时仍忙则捕获 `SQLITE_BUSY/LOCKED` 当场退回，提示“数据库正忙……请稍后主动重提”，
   未受理的提交不写任何数据。
5. **另一端已报结的并列核对**：本页草稿对应的放行单已被另一端回报（或本页旧单重报）时，
   草稿不静默丢弃：详情页渲染**核对面板**，逐辐条并列“已入账实测”与“本页未采纳实测”，
   并对照实做步数与备注、标出差异项；师傅确认后手动清除本页录入，再对下一张放行单另填。
   服务端仍以 `UPDATE ... WHERE status='open'` 的 `rowcount` 保证只有一份回报入账。

前端逻辑位于 `wheel_release/static/report_draft.js`（无框架、离线可用），
纯函数部分同时可在 Node 下单测；详情页通过 `#report-state-data` JSON 数据岛
把辐条与放行单（含已入账 `report`）提供给脚本。

---

## 3. 实现结构

```
/workspace
├── Dockerfile                # python:3.11-slim + gunicorn，含 HEALTHCHECK
├── docker-compose.yml        # 8000 端口；./data 绑定挂载；健康检查；重启策略
├── requirements.txt          # Flask==3.0.3, gunicorn==22.0.0
├── run.sh                    # 本地直接 python3 wsgi.py 的便捷脚本
├── wsgi.py                   # WSGI 入口（gunicorn wsgi:app / python3 wsgi.py）
├── wheel_release/
│   ├── __init__.py           # create_app 工厂、过滤器、404、启动即 init_db
│   ├── logic.py              # 纯函数 build_plan / validate_claim / 数字格式化
│   ├── db.py                 # SQLite schema、连接、查询与事务写入
│   ├── web.py                # 蓝图路由、表单/JSON 解析与校验、Flash
│   ├── sample.py             # 两个核对过数值的示例工单
│   ├── templates/             # base / index / order_form / order_detail / 404
│   └── static/
│       ├── style.css          # 全部样式（无外部 CDN，离线可用）
│       └── report_draft.js    # 本标签页草稿暂存、退回恢复、已报结并列核对
└── tests/
    ├── conftest.py
    ├── test_logic.py          # 7 个核心算法用例
    ├── test_web.py            # 12 个 Flask+SQLite 全流程用例
    └── test_report_fix.py     # 9 个退回/持锁/两页交错/前端暂存专项用例
```

### 数据表（SQLite，`wheel_release/db.py`）

- `work_orders`：单号唯一、标题、缓存 `progress`、时间戳。
- `spokes`：工单下辐条的位置、编号、`t_min/t_max/initial_reading`。
- `steps`：`(order_id, seq)` 唯一的固定顺序步骤（≤12）。
- `step_effects`：`(step_id, spoke_id)` 唯一的 `d_low/d_high` 区间。
- `permits`：放行单号唯一、`claim`、`start_progress`、`baseline_json`、
  `status(open/reported)`、`done`、`report_json`、时间戳；
  部分唯一索引保证每单一张未回报单。
- `measurements`：每次初测/回报按辐条写一条，带 `progress/source(initial/report)/permit_id`；
  “当前读数”取每根辐条 `(progress, id)` 最大者。

数据库路径由 `WHEEL_DB_PATH` 控制，默认 `<仓库>/data/wheel.db`；
启动时自动建目录、建表（`CREATE TABLE IF NOT EXISTS`）。请求级连接挂在 Flask `g` 上，
`PRAGMA foreign_keys=ON`、`busy_timeout` 由 `WHEEL_BUSY_TIMEOUT` 控制（默认 5000ms，
0=立即退回），请求结束自动关闭；写忙超时在路由层捕获并友好退回，不抛 500。

### 页面与接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 工单列表 + 每张单的进度/K/未回报单徽标 + 示例入口 |
| GET | `/orders/new?spokes=N&steps=M` | 录入矩阵页（N≤24，M≤12，带加减计数与“填入示例”JS） |
| POST | `/orders` | 建单；表单编码或 `application/json` 均可，失败 400/409 并回显错误 |
| POST | `/orders/sample` | 一键建示例（`scenario=happy|risk`，固定单号重复点击打开同一张） |
| GET | `/orders/<id>` | **放行页**：读数限值表、逐步推演表、开单/回报/拦截区、历史与测量记录 |
| POST | `/orders/<id>/permits` | 发放放行单（`claim`，服务端按 K 校验） |
| POST | `/permits/<pid>/report` | 凭单回报（`done` + `reading_<spoke_id>` + 可选 `note`） |
| GET | `/api/orders/<id>/plan` | 同一推演结果的 JSON（供自测/集成） |
| GET | `/healthz` | 健康检查 `{"ok": true}` |

表单字段约定：`code/title`；`spoke_code_i/spoke_min_i/spoke_max_i/spoke_init_i`
（i 从 0 连续）；`step_name_s`（s 从 1 连续）；`eff_s_i_lo/eff_s_i_hi`。
JSON 形态见 `tests/test_web.py` 的 `HAPPY_JSON` 与 `normalize_order_payload()`。

---

## 4. 实测记录（本次交付前实际执行）

> 环境：Linux x86_64，Python 3.11.2 / Node v22.23.4；沙箱初始无 Flask/pytest/pip/Docker，
> 已通过官方 get-pip 引导 pip 并
> `pip install --user Flask==3.0.3 pytest==8.3.3 gunicorn==22.0.0 PyYAML==6.0.2`。

### 4.1 自动化测试

```
$ python3 -m pytest tests/ -q
............................                                              [100%]
28 passed in 1.95s
```

原有 19 个用例（7 算法 + 12 Web/DB）全部保留通过；新增 `tests/test_report_fix.py` 9 个用例：

- **退回后补填**：缺读数 / 步数越界 / 零步复测缺读数被退回时，放行单仍 `open`、
  进度与测量行不增，flash 含“本次回报未入账 + 原因 + 录入保留可重提”，原单重提即入账。
- **持锁退回**：另一连接 `BEGIN IMMEDIATE` 持写锁且 `WHEEL_BUSY_TIMEOUT=0` 时，
  回报/开单均 303 友好退回（无 500），提示“数据库正忙”，锁释放后主动重提成功；
  另有用例验证锁在 3s 等待窗口内释放时短等约 0.5s 后正常入账。
- **两页交错回报**：两个 app/客户端指向同一 SQLite 卷，A 页先报结、B 页晚到提交
  被幂等退回（303 锚点 `#reconcile-<pid>`），库中只有 A 的一份测量（6 行），
  进度=2、done=2、备注均为 A 的内容。
- **数据岛与脚本**：详情页 `#report-state-data` JSON 含全部辐条与放行单
  （open 时 `report=null`，reported 时带 done/note/readings），并引用 `report_draft.js`。
- **前端 Node 单测**：`sessionStorage` 替身验证两标签页 `tabId`/草稿隔离、
  刷新后同页草稿仍在、读数数值容差比对、核对模型逐辐条对齐与 HTML 转义。

历史覆盖（保持有效）：

- 算法：正常示例 4 步全安全且端点贴限；风险示例首前缀双辐条越限
  （A1→97 低于 100、A2→142 高于 140）；首个不安全前缀截断连做
  （后续前缀恢复也不放宽）；同一辐条两端同时越限生成两条诊断；
  基线已越限直接 K=0；回报后用新读数只推演剩余步骤；`claim` 边界校验。
- Web/DB：健康检查与空首页；矩阵表单渲染（含 12×24 上限）；
  **正常闭环**（JSON 建单→K=4→开 claim=2→重复开单被拒→回报 done=2 与实测→
  进度/读数落库→**旧单伪造重报被幂等忽略且测量行数不增**→重算 K=2→
  领完 2 步回报→`done`）；**回报后 K=0 动态场景**（读数保留为 103/120、
  风险表投影 97、页面出现风险辐条与拦截态、直接 POST 开单被拒）；
  风险示例页；示例单号幂等；表单矩阵建单（构造出 K=1）；
  非法范围/限值 400 回显；JSON 校验；单号冲突 409；
  **换 app 实例指向同一 SQLite 文件（模拟重启）进度与未回报单仍在**；
  数据层重复回报守卫 `PermitAlreadyReported`。

### 4.2 真实 HTTP 冒烟（Flask 开发服务器 + curl + 临时 SQLite）

以 `WHEEL_DB_PATH=/tmp/wheel-smoke/smoke.db WHEEL_PORT=8011 python3 wsgi.py` 启动后：

- `GET /healthz` → `{"ok":true,"service":"wheel-release"}`。
- `POST /orders/sample scenario=happy` → 303 `/orders/1`；
  `GET /api/orders/1/plan` → `state=releasable K=4 remaining=4`。
- 放行页包含 `stat-k stat-releasable`、“发放放行单”、放行单号 `RP-1207045005-EA4D`、
  回报表单 `name="done"` 与 `name="reading_6"`。
- `POST /orders/1/permits claim=2` → 303 且重定向到 `#permit-panel`；
  库中生成 open 单；再次开单被应用层拦截（pytest 中带 cookie 跟随重定向
  断言到“已有一张未回报的放行单”提示）。
- `POST /permits/1/report done=2` + 6 根实测 → 重算
  `progress=2 K=2 prefix_seqs=[3,4]`；SQLite 核验 `progress=2`、
  S1 最新读数=112、S1 测量行仅 2 条（初测+回报）。
- 对 pid=1 再次 POST 伪造读数（`reading_*=1`）跟随重定向，页面出现
  **“旧单重报不改变读数与进度”**；库中进度仍为 2、读数仍为 112、测量行数不增。
- 开第二张单 `claim=2` 并回报 `done=2` 终测 → 页面出现
  “全部 4 个固定步骤均已凭单回报完成”、`stat-k stat-done`、“工单已完工”。
- `POST /orders/sample scenario=risk` → `/orders/2`；页面中
  “可能越限的辐条”“暂不能发放新的放行单”、`A1/A2`、投影 `97/142` 均命中。
- 表单编码 `POST /orders`（WO-CURL-FORM，2 辐条 2 步，构造第 2 前缀越限）
  → 303 `/orders/3`，API 返回 `K=1 state=releasable`。
- 首页列出 DEMO-HAPPY / DEMO-RISK / WO-CURL-FORM 三张卡片及完工徽标。

### 4.3 容器启动命令等价验证（gunicorn）

沙箱内**没有 Docker 守护进程与 docker 二进制**（无 `/var/run/docker.sock`、
无 sudo），因此无法在本机真正执行 `docker compose up --build`。
作为等价验证，用与 Dockerfile `CMD` 完全相同的入口与参数启动：

```bash
WHEEL_DB_PATH=/tmp/wheel-gun/gun.db \
  python3 -m gunicorn -b 127.0.0.1:8012 -w 2 --timeout 60 wsgi:app
# 日志：Starting gunicorn 22.0.0 / Listening at http://127.0.0.1:8012 /
#       Booting worker pid 350 / 351
# GET /healthz -> 200；POST /orders/sample -> 303；plan K=4；
# GET /orders/1 渲染出 24 个 chip-ok（4 前缀 × 6 辐条）
```

`docker-compose.yml` 已用 PyYAML 解析通过，服务字段、端口 `8000:8000`、
绑定卷 `./data:/app/data`、healthcheck 均符合预期。

### 4.4 改动核对

- 全部 Python 文件 `python3 -m py_compile` 通过；`report_draft.js` 通过
  `node --check` 与 Node 单测（pytest 内自动调用，无 node 时 skip）。
- 最终工作区不含运行期 `data/`、测试库或示例数据库（自测全部使用 `/tmp` 或
  pytest 的 `tmp_path`）；`__pycache__/`、`.pytest_cache/` 已被 `.gitignore` 忽略。
- 应用不依赖任何外部 CDN/字体/前端框架，模板与静态资源均在包内，
  容器内离线渲染。

### 4.5 本次修复手工冒烟（Flask 开发服务器 + curl + 临时 SQLite）

- **退回后补填**：`POST /permits/1/report done=0` 仅带 2 根读数 → 303 回详情页，
  flash“本次回报未入账：辐条 S3…S6 的实测张力不是有效数字…已填步数、读数与备注均保留”，
  库中单据仍 `open/done=NULL`、工单 `progress=0`、无 report 测量行；补齐 6 根读数重提
  → “回报成功”，单据 `reported`、进度 2、读数落库。
- **持锁退回**：`WHEEL_BUSY_TIMEOUT=0` 起服务，外部连接 `BEGIN IMMEDIATE` 持锁期间
  POST 回报 → 303（非 500）+ flash“数据库正忙（写锁被占用…）…请稍后主动重提”，
  页面仍是原单回报表单；锁释放后原表单重提 → 回报成功、进度推进。
- **旧单/另一端已报结**：对已 reported 单据再 POST → 303  Location 带
  `#reconcile-1`，flash 引导查看并列核对；数据岛 `report.readings` 为已入账值。
- **前端 DOM 装置（Node 最小 DOM mock 驱动 `init()`）**：① open 单刷新后恢复
  `done=0`、备注与两根读数，改填后草稿同步更新；② 两个标签页 tabId 不同、
  草稿互不可见，同页刷新后 tabId 与草稿保留；③ 已报结单渲染核对面板
  （入账值 115 / 本页值 112 并列、差异标记、清除按钮、“下一张单另填”入口、
  锚点 `id="reconcile-7"`），点清除后草稿与面板移除；④ 草稿与入账内容一致时
  静默清除且不渲染面板。
- **gunicorn 等价验证**：以 Dockerfile 同参数
  `gunicorn -b 127.0.0.1:8023 -w 2 --timeout 60 wsgi:app` 启动，
  `/healthz` 200、示例 K=4、开单 303、详情页正常加载 `report_draft.js`。

---

## 5. 待补事项 / 已知限制

1. **Docker 实机启动待验收**：本交付环境无 Docker，`docker compose up --build`
   尚未在本机跑过；已用同版本 Flask + gunicorn 按相同 WSGI 入口/参数验证通过，
   Compose YAML 解析通过。在有 Docker 的环境首次启动需联网拉取
   `python:3.11-slim` 与 PyPI 依赖（如评测环境有内网镜像，可改
   `Dockerfile` 的 pip 源或配置镜像加速）。
2. **无登录/权限/CSRF**：按“演示网页”定位未加认证与 CSRF 令牌；
   仅适合本地/可信网络演示，生产使用需要补会话鉴权与 CSRF 防护
   （`WHEEL_SECRET_KEY` 也应通过环境注入随机值）。
3. **工单配置建单后不可编辑/删除**：当前流程是“录入 → 推演 → 开单 → 回报”，
   步骤/区间/限值一旦建单即固定（保证历史推演可复现）；如需改工艺数据，
   目前可新建工单或用示例/表单重新录入。后续可加“草稿编辑/作废工单”。
4. **单机 SQLite**：已加外键与可配置 `busy_timeout`（默认 5s 短等、超时友好退回）、
   部分唯一索引兜底；gunicorn 2 worker 下演示无压力，但不适合多机/高并发；如需可换 Postgres。
5. **风险处置闭环在 UI 上止于预警**：K=0 时页面给出辐条、方向、投影与步骤，
   读数/进度保留；物理调整后的新读数需通过“新工单”或后续可开单流程录入。
   若希望在 blocked 态直接“补录复测读数（不开新单）”，可加一个
   `/orders/<id>/remeasure` 入口（数据层 `measurements` 已支持同进度多条）。
6. **数值模型为区间最坏包络**：假设各步区间独立、步内变化可取区间内任意值；
   未建模步骤间相关性、量具误差与实际工艺约束。若有历史实测分布，
   可升级为概率/蒙特卡洛或带测量不确定度的判定。
7. 前端矩阵在辐条/步骤很多时输入框较多（上限 24×12×2），已做横向滚动；
   后续可改为分步向导或动态增删行的 JS 矩阵。
8. **录入草稿只在本标签页 `sessionStorage`**：关掉标签页/浏览器后草稿不保留
   （已入账数据不受影响，仍在 SQLite 卷内）；同机多标签页隔离满足需求，
   但跨设备/跨浏览器的“断点续填”需要服务端草稿表，本次未做。
9. **核对面板依赖页面 JavaScript**：禁用 JS 时服务端 flash 仍会说明“未入账/已报结”，
   且放行单历史与测量记录表始终展示已入账数据；但并列差异核对面板不会渲染。
10. **未做真实浏览器自动化 E2E**：前端行为以 Node 最小 DOM 装置 + pytest 覆盖，
    沙箱无浏览器/Playwright；正式验收建议补一条 Playwright 双标签页 E2E。
