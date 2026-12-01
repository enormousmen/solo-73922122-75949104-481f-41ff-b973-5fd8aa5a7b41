# 库存行锁演练台（Flask + Docker Compose）

一个用于演练**数据库行锁 / 死锁环**的 Flask 单页应用。开场即题目描述的经典局面：

- 事务 **T1** 修改并持有 `R1`（无线鼠标，已提交 100），随后请求修改 `R2`，被持有 `R2` 的 **T2** 阻塞；
- 事务 **T2** 修改并持有 `R2`（机械键盘，已提交 80），随后请求修改 `R1`，被持有 `R1` 的 **T1** 阻塞；
- 等待图形成环：`T1 ──等 R2──▶ T2 ──等 R1──▶ T1`。

页面可开最多 **4 笔事务**，逐步修改库存、提交或回滚；服务端按题目约定的锁规则与诊断规则运行，并提供「确认建议回滚」的过期复核。事务卡上还支持**保存点**：设点后录错可回退，只撤销设点后的改动并保留设点时已持有的锁，事务继续进行。

---

## 1. 快速启动

### 方式一：Docker Compose（交付的启动方式）

```bash
docker compose up -d --build
# 等待健康检查通过后打开：
open http://localhost:8000        # Linux: xdg-open http://localhost:8000
curl http://localhost:8000/api/health
docker compose logs -f            # 查看日志
docker compose down                # 停止
```

- 服务：`row-lock-drill`，端口 `8000:8000`，带 healthcheck（`/api/health`）。
- 镜像内用 **gunicorn 单 worker + gthread 16 线程** 运行 `wsgi:app`。锁引擎是进程内状态，**必须单 worker**；并发请求由线程承载，引擎内部有 `RLock` 保证临界区原子。
- 首次打开页面时服务端已预载上面的经典互锁场景，右侧「等待环诊断」直接给出建议。

### 方式二：本地直接运行（无 Docker 时用于开发/自测）

```bash
python3 -m pip install -r requirements.txt   # 或 python3 -m pip install --user --break-system-packages -r requirements.txt
python3 run.py                                # http://127.0.0.1:8000 （Flask 内置服务器，threaded）
# 或与容器完全相同的 WSGI 命令：
python3 -m gunicorn -w 1 -k gthread --threads 16 -b 0.0.0.0:8000 wsgi:app
```

> 本交付沙箱内没有 Docker daemon（无 `docker` 二进制、无 `/var/run/docker.sock`），
> 因此未能实际 `docker compose up`；但已用与 Dockerfile CMD **完全相同的 gunicorn 命令**
> 在本机真实起服务并通过全部 HTTP / DOM 验证（见第 6 节），`docker-compose.yml` 也通过 YAML 解析校验。

---

## 2. 页面怎么用

| 区域 | 内容 |
| --- | --- |
| 顶栏 | 开启新事务（计数 `n/4`，满 4 禁用）、载入经典互锁、载入 FIFO 排队、重置演练 |
| 公共库存表 | 6 行库存的**已提交值**、每行写锁持有方、FIFO 等待队列（带位置） |
| 事务工作台 | 每笔事务一张卡：状态、持锁行、私有改动表（已提交值 vs 本事务视图）、修改表单、保存点（设点 / 回退）、提交/回滚；空槽位可直接开事务 |
| 等待环诊断 | 环链路图、环内各事务「改动行数 / 步数 / 开启序号」、建议回滚对象与理由、确认按钮、快照有效性徽标 |
| 事件日志 | 开启 / 授锁 / 排队 / FIFO 接手 / 提交 / 回滚 / 成环 / 确认过期等带时间戳的事件流 |

推荐演练路径（也可用「载入经典互锁」一键到位）：

1. 「重置演练」→「＋ 开启新事务」两次得到 T1、T2；
2. T1 对 `R1` 输入 `+10` → 修改并申请行锁（立即获锁，私有视图 100→110，公共仍 100）；
3. T2 对 `R2` 输入 `+5` → 获锁（私有 80→85）；
4. T1 对 `R2` 输入 `-2` → 进入 `R2` 队列第 1 位，T1 变为「等待行锁」，此时该卡只剩**回滚**可用（修改/提交均被服务端 409 拒绝）；
5. T2 对 `R1` 输入 `-3` → 排队，环形成；
6. 右侧诊断给出建议：T1、T2 各改 1 行（并列最少），按「同数选后开」建议回滚 **T2**；
7. 保持建议面板打开，可继续操作其他事务（例如开 T3 改 `R3`）——不影响诊断；
8. 点「确认按建议回滚 T2」：服务端复核环内指纹一致 → 回滚 T2（撤销 `R2 +5`、释放 `R2`、取消它在 `R1` 的排队请求）→ `R2` 队列队首 **T1 按原顺序接手**（`-2` 生效，私有 `R2=78`）→ 环解除；
9. T1 现在持有 `R1、R2`，点「提交」→ 公共库存变为 `R1=110、R2=78`，锁全部释放。

**建议过期演练**：诊断出建议后，先在事务卡上手动回滚环内任一事务（例如 T1），环即解除、原等待者获锁；再点旧建议的确认，服务端返回 `409 cycle_changed` 并提示「请重新诊断」，**不执行任何回滚，库存与锁原样保留**。页面上的诊断卡会经轮询自动变为「环内关系已变化」并把确认按钮换成「请重新诊断」。

### 2.1 保存点怎么用（新增）

事务卡下方有「保存点」区：

1. **设点**：事务进行中且未等锁时，在输入框填一个名称（本事务内唯一，≤40 字符）→「＋ 设置保存点」。可设多个不同名称的点；每个点只记录**每行一个累计改动整数 + 已持有的行锁**，不按修改步数存历史，所以反复改同一行也不会让恢复记录变大。
2. **回退**：点某个保存点旁的「↩ 回退到此」→ 服务端把该事务恢复到设点时的私有改动与持锁集合：撤销设点后的改动、释放设点后才获得的锁（按各自队列原顺序交接）、若当前正在等锁则撤销该排队请求；**设点时已持有的锁保留**，事务不结束。
3. **点集**：目标点保留，比它更晚的点清除。若页面还显示已被清除的点（例如其它标签页先回退过），点它会收到 `409 savepoint_not_found` 并提示重新选择，**事务与队列保持原样**。
4. **等锁时回退**：等待状态下的卡片仍列出更早的保存点，可直接回退——撤销当前排队请求、恢复为进行中；设点后才排上、且回退前已获锁的请求，其改动同样被撤销、锁被释放并交给队列下一个等待者（不会交回给被回退的事务自己）。

推荐演练（也可以用「载入 FIFO 排队」起手）：T1 改 `R1 +10` → 设点 `ok` → T1 再改 `R2 +5`、`R1 +1` → 回退到 `ok`：`R2` 的改动与锁消失、`R1` 恢复为 `+10` 且锁保留，公共库存始终不变；随后 T1 正常提交。

---

## 3. 实现内容与语义映射

### 3.1 架构

```
浏览器 (app/templates/index.html + static/app.js + styles.css，原生 JS 无构建)
   │  JSON /api/*（1.2s 轮询 + 操作后即时刷新；诊断为带指纹的快照）
Flask (app/web.py：路由、参数校验、错误码、HTML 页面)
   │  直接方法调用（进程内单例，RLock 保护）
锁引擎 (app/engine.py：LockDrill)
   ├── 库存已提交值 inventory[row]
   ├── 每行一把 RowLock：owner（排他写锁）+ FIFO deque 等待队列
   ├── Transaction：seq（开启顺序）、status、holds、delta_by_row、touched_rows、pending
   ├── Savepoint：name / seq / wall、设点时的 delta_by_row + holds + 计数（恢复记录 O(行数)）
   ├── 事件日志（环形保留最近 300 条）
   └── 等待图 / 环枚举 / 建议算法 / 指纹复核确认 / 预置场景
WSGI 入口：wsgi.py（gunicorn）、run.py（本地 flask run）
```

### 3.2 题目规则 → 实现位置

| 题目要求 | 实现 |
| --- | --- |
| Flask 行锁演练页，Compose 启动 | `app/web.py`、`templates/index.html`、`Dockerfile`、`docker-compose.yml` |
| 最多 4 笔事务 | `MAX_OPEN_TRANSACTIONS=4`；`open_transaction()` 计数 `active+waiting`，超限 `409 max_transactions`；前端按钮 `n/4` 与空槽位 |
| 逐步改库存 | 每笔事务卡的「行 + 整数调整量」表单，支持 ±1/±10 快捷量；每次修改是一个独立步骤，累计 delta 与步数 |
| 独占写锁持有到事务结束 | `RowLock.owner` 仅在 `commit/rollback` 路径经 `_release_and_pump_locked` 释放；修改成功即加锁，同事务重入同行走 `lock.owner == tx_id` 直接累加 |
| 同一行按请求顺序授锁 | 队列 `deque`，请求号即入队序号；释放时 `_pump_locked` 只授予队首有效请求，一次一把，后续继续排队 |
| 等锁的事务只能回滚 | 等待中 `status=waiting` 且 `pending` 指向队列请求；`modify/commit` 对 waiting 事务抛 `tx_waiting (409)`；UI 仅渲染回滚按钮 |
| 各事务看自己的改动 | 事务私有 `delta_by_row`；卡片展示 `inventory[row] + delta` 的私有视图； touched 行的锁始终在本事务手中，提交前公共值不会被他人改变 |
| 公共库存只看已提交值 | 库存表与 `/api/state.inventory` 只在 `commit()` 时写入；回滚/排队/未提交均不改动 |
| 按等锁者与持锁者关系找环 | `_wait_edges_locked` 生成 `waiter→holder(+row)` 边；`_build_cycles_locked` 沿出度 ≤1 的函数图枚举环，以最早开启者为起点规范化 |
| 建议回滚改动行数最少，同数选后开 | `_recommend_locked`：`min(key=(changed_rows, -seq))`，`seq` 单调递增即开启先后；理由文案列出并列明细 |
| 查看建议期间其他事务照常处理 | 诊断是前端快照（`diagnosisSnap`），轮询只刷新库存/事务/日志与快照新鲜度；所有事务操作走同一 API，互不阻塞 |
| 确认时环内等待关系变化则提示重新诊断，保留库存和锁 | `confirm_recommendation` 用诊断指纹三元组集合与当前环比对；不匹配返回 `409 cycle_changed` 与当前环，**不调用 rollback**；前端显示横幅/过期卡 |
| 环外变动不影响确认 | 指纹只含环内边 `[waiter,row,holder]`；环外事务/行的边不在集合内；单测与 HTTP 冒烟均验证 |
| 回滚撤全部改动，等锁者按原顺序接手 | `rollback()` 清空 `delta_by_row/touched`、移除本事务在各队列的请求、释放全部持锁行并逐行 `_pump_locked`；授权记录写入事件日志与响应 `grants` |
| 进行中且未等锁时可设多个不同名称保存点 | `create_savepoint()`：`status=waiting` 时 `409 tx_waiting`；空/超长名 `400 bad_savepoint_name`；同事务重名 `409 savepoint_exists`；名称按事务隔离 |
| 回退撤销设点后本事务改动，只保留当时已持有的锁 | `rollback_to_savepoint()`：`delta_by_row/touched/steps` 恢复为设点快照，`holds - sp.holds` 的行逐行释放；设点时持有的锁从不动 |
| 目标点保留，更晚的点清除 | 回退后 `savepoints = [sp.seq <= target.seq]`；目标点数据不变 |
| 等锁时也能回退，撤掉当前排队请求 | 回退入口对 waiting 事务同样开放；从对应行队列删除 `req_id` 并把事务恢复为 active |
| 设点后的排队请求即使已获锁，也撤销改动并释放锁 | 获锁即记入 `holds` 与 `delta_by_row`；回退按 `holds - sp.holds` 释放，`_pump_locked` 按队列原顺序交给下一个等待者 |
| 释放的锁按原队列顺序交接，其他操作只看到回退前或交接后 | 整个回退（改私有改动 → 改 holds → 释放 → 交接）在同一 `RLock` 临界区内完成；快照方法同样持锁，故读者只能看到边界状态 |
| 公共库存仍在提交时更新 | 保存点/回退只动事务私有结构，`inventory` 仅在 `commit()` 写入 |
| 死锁诊断按回退后留下的改动和等待关系计算 | 诊断直接读取 `touched_rows/change_steps/pending` 与实时队列，无缓存；回退后立即反映 |
| 选到已清除的点：提示重选，事务和队列原样 | 目标点不存在时先记 `warn` 日志再抛 `409 savepoint_not_found`，**不触碰**任何事务字段或队列 |
| 反复改同一行时恢复记录数不随修改次数增长 | 保存点只存 `dict(row→累计delta)` 与 `set(holds)`，每次回退用快照整体覆盖；记录数 = 改动行数 + 持锁数，与 `change_steps` 无关（单测 200 步、端到端 120 步验证） |
| 交付前核对、试跑解环与建议过期、说明结果与余项 | `tests/` 三套 Python 验证 + 三套 jsdom 验证，日志已留存；本 README 第 6、7 节 |

### 3.3 HTTP API

| 方法路径 | 说明 |
| --- | --- |
| `GET /` | 演练页 |
| `GET /api/health` | 健康检查 |
| `GET /api/state` | 全量快照：库存行（含锁主/队列）、事务、等待边、当前环、事件 |
| `POST /api/reset` | 清空并恢复 6 行初始库存 |
| `POST /api/scenario/classic` | 重置并载入 T1↔T2 经典互锁 |
| `POST /api/scenario/fifo` | 重置并载入 T1 持 R3、T2/T3/T4 排队 |
| `POST /api/transactions` | 开新事务（最多 4） |
| `POST /api/transactions/<id>/modify` | `{row_id, delta}`；返回 `granted` 或 `queued` |
| `POST /api/transactions/<id>/commit` | 提交并释放锁、推动队列 |
| `POST /api/transactions/<id>/rollback` | 回滚并释放锁、推动队列 |
| `POST /api/transactions/<id>/savepoints` | `{name}`；在当前事务内设保存点（唯一名称），返回保存点列表 |
| `POST /api/transactions/<id>/savepoints/rollback` | `{name}`；回退到保存点（等锁时也可用）；点不存在返回 `409 savepoint_not_found` |
| `POST /api/diagnose` | 返回当前环与建议 |
| `POST /api/diagnose/confirm` | `{fingerprint:[[waiter,row,holder],...], recommended}`；成功回滚建议事务；过期返回 `409 cycle_changed` |

错误统一为 `{ok:false, error:{code,message}}`，常见码：`max_transactions(409)`、`tx_waiting(409)`、`tx_closed(409)`、`tx_not_found(404)`、`bad_delta(400)`、`cycle_changed(409)`、`bad_savepoint_name(400)`、`savepoint_exists(409)`、`savepoint_not_found(409)`。

---

## 4. 自动化验证

```bash
# 1) 引擎规则单测（23 项，纯标准库；含 7 项保存点语义）
python3 tests/test_engine.py

# 2) 端到端试跑（Flask test client，52 项断言）：解环全链路 + 建议过期 + 环外不影响 + FIFO + 上限
python3 tests/verify_drill.py          # 记录见 tests/verification_log.txt

# 2b) 保存点端到端试跑（66 项断言）：设点/回退/点集/等锁回退/获锁后回退交接/恢复记录规模/并发观察
python3 tests/verify_savepoints.py     # 记录见 tests/verification_savepoints_log.txt

# 3) 真实 HTTP 冒烟（先按第 1 节方式起服务）
python3 tests/live_smoke.py http://127.0.0.1:8000   # 记录见 tests/live_smoke_log.txt

# 4) 可选：jsdom 驱动真实 app.js 的 DOM 交互验证（需 npm install jsdom）
NODE_PATH=<jsdom 的 node_modules> node tests/ui_jsdom_check.js http://127.0.0.1:8000
NODE_PATH=<jsdom 的 node_modules> node tests/ui_form_check.js  http://127.0.0.1:8000
NODE_PATH=<jsdom 的 node_modules> node tests/ui_savepoint_check.js http://127.0.0.1:8000
```

---

## 5. 实测结果（本次交付前真实执行）

| 验证 | 命令/方式 | 结果 |
| --- | --- | --- |
| Python 编译 | `python3 -m py_compile app/*.py run.py wsgi.py tests/*.py` | 通过 |
| 引擎单元测试 | `tests/test_engine.py` | **23/23 OK**（原 15 项 + 8 项保存点：保留设点锁、点集清除/重选、命名与等锁限制、等锁回退撤排队、获锁后回退交接、200 步记录不增长、提交/回滚清点、回退后诊断；另含并发烟测） |
| 端到端试跑 | `tests/verify_drill.py`（Flask test client 走完整路由） | **52/52 PASS，RESULT: ALL CHECKS PASSED**（`tests/verification_log.txt`） |
| 保存点端到端 | `tests/verify_savepoints.py`（HTTP/JSON 全链路 + 并发快照观察 + 并发改/回退后提交一致性） | **66/66 PASS，RESULT: ALL SAVEPOINT CHECKS PASSED**（`tests/verification_savepoints_log.txt`） |
| 真实 HTTP | gunicorn 1 worker/gthread 16 线程（与 Dockerfile CMD 同款）+ `tests/live_smoke.py` | **22/22 PASS**（`tests/live_smoke_log.txt`）；`GET /` 200、静态资源 200、`/api/health` 200；首屏 `/api/state` 即经典环且建议 T2 |
| 前端 DOM 交互 | Node 22 + jsdom 加载服务端真实页面与 `app.js`，真实点击确认 | **17/17 PASS**（`tests/ui_dom_log.txt`） |
| 前端表单链路 | jsdom：开事务→R3+5 提交→私有视图 205→快捷量→提交→公共 205 | **9/9 PASS**（`tests/ui_form_log.txt`） |
| 前端保存点链路 | jsdom：T1 改 R1→设点 A→改 R2→点「回退到此」→仅留 R1 锁与 +10；T2 设点后排队→等锁卡回退撤排队 | **19/19 PASS**（`tests/ui_savepoint_log.txt`） |
| JS 语法 | `node --check app/static/app.js` | 通过 |
| Compose 配置 | PyYAML 解析 `docker-compose.yml` | 通过（服务/端口/健康检查/构建上下文正确） |
| 依赖可构建性 | PyPI 核对 `Flask==3.1.3`、`gunicorn==23.0.0` 均存在且支持 Python 3.12 | 确认 |

试跑中发现并修复了 **1 个真实前端缺陷**：诊断卡「确认」按钮的 `data-cycle` 在按钮上，而 `confirmCycle` 误从 `.cycle-card` 读取 `dataset.cycle`（卡片上是 `data-cycle-card`），会导致点击确认静默返回；jsdom 点击测试首先暴露该问题，已改为从按钮读取并复跑全部 UI 检查通过。

两个指定剧本的实测结论（摘要）：

- **解环**：`T1(R1+10 持锁) / T2(R2+5 持锁) → T1 等 R2、T2 等 R1`；诊断建议 T2（各 1 行并列，选后开）；确认后 T2 回滚（`R2+5` 撤销、公共值不变），T1 在 R2 的排队请求以 FIFO 接手（私有 `R2=78`），T1 提交后公共 `R1=110、R2=78`、锁释放。
- **建议过期**：诊断指纹 `[[T1,R2,T2],[T2,R1,T1]]` 后手动回滚 T1 → T2 获 R1、环消失；用旧指纹确认得到 `409 cycle_changed`，T2 仍为 active、其 `R2+5/R1-3` 改动与 R1/R2 锁、公共库存全部原样；重新诊断返回无环；篡改指纹同样被拒。环外新增 T3 改 R3 后，旧指纹确认仍成功且 T3/R3 不受影响。
- **保存点（本次新增）**：T1 改 `R1+10` 设点 `A` → 再改 `R2+5`、`R1+1` 设点 `B` → 改 `R3+2`；回退到 `A` 后：`holds=[R1]`、`changes={R1:+10}`、`R2/R3` 锁释放、点集只剩 `A`、公共 `R1=100` 未变。重复回退 `A` 无差异（幂等）；回退已被清除的 `B` 得 `409 savepoint_not_found`（文案含「重新选择」），前后快照完全一致。等锁回退：T2 持 `R5+1` 设点后排队等 `R4`，回退撤销排队、保持 `R5` 锁与 +1、恢复 active。获锁后回退：T2 设点后排队 `R5`，T1 回滚使 T2 获锁（+7）；T2 回退到该点 → 释放 `R5`、撤销 +7，队列中的 T3 按原顺序接手 `R5`（`committed` 全程 30）。恢复记录：120 步反复改 `R1` 时保存点始终只记录 1 行 + 1 把锁；提交后公共才变 110、保存点随事务清空。

---

## 6. 文件清单

```
docker-compose.yml          # Compose 启动（web 服务 + 端口 + healthcheck）
Dockerfile                  # python:3.12-slim + gunicorn 单 worker/gthread
requirements.txt            # Flask 3.1.3 / gunicorn 23.0.0
.dockerignore .gitignore
run.py                      # 本地 python run.py 入口
wsgi.py                     # 容器 gunicorn 入口 wsgi:app（启动即预载经典场景）
app/
  __init__.py
  engine.py                 # 线程安全行锁引擎 + 等待图诊断 + 指纹复核 + 保存点（约 900 行）
  web.py                    # Flask 路由 / JSON API / 错误映射
  templates/index.html      # 演练页骨架
  static/styles.css         # 样式（响应式）
  static/app.js             # 轮询渲染、诊断快照、确认过期处理、事务操作、保存点
tests/
  test_engine.py            # 23 项引擎单测（含 7 项保存点）
  verify_drill.py           # 52 项端到端试跑（解环/过期/环外/FIFO/上限）
  verify_savepoints.py      # 66 项保存点端到端（含并发快照观察）
  live_smoke.py             # 对运行中服务的 22 项真实 HTTP 冒烟（stdlib）
  ui_jsdom_check.js         # jsdom 点击确认 + 过期卡 DOM 验证（17 项）
  ui_form_check.js          # jsdom 表单/提交链路验证（9 项）
  ui_savepoint_check.js     # jsdom 保存点设点/回退/等锁卡验证（19 项）
  verification_log.txt      # verify_drill 实测输出
  verification_savepoints_log.txt  # verify_savepoints 实测输出
  python_test_log.txt       # 单测 + 两套端到端回归输出
  live_smoke_log.txt        # 真实 HTTP 冒烟输出
  ui_dom_log.txt / ui_form_log.txt / ui_savepoint_log.txt  # DOM 验证输出
```

---

## 7. 余项与设计取舍（如实说明）

1. **锁模型是进程内仿真，不是直连真实 RDBMS。** 题目要求的「同行严格 FIFO 授锁」「按改动行数/开启顺序的建议算法」「确认时环内指纹复核」都是确定性教学语义；真实 PostgreSQL/MySQL 的行锁等待队列授锁顺序与死锁受害者选择由数据库内部策略决定，不提供这里所需的可审计 FIFO 与自定义建议。因此 `engine.py` 用 `RLock + 每行列锁 + FIFO 队列` 精确建模数据库行锁的关键概念（X 锁、锁持有到事务结束、等待队列、wait-for graph、死锁环、回滚级联），并在代码注释中给出对应关系。若后续要接真实 PostgreSQL，可把 `LockDrill` 的锁/队列层替换为「每事务一个连接 + `SELECT ... FOR UPDATE`/`UPDATE` 阻塞」，诊断与确认层可复用。
2. **状态在内存、单进程。** Compose 固定 gunicorn `1 worker`；重启容器或点「重置演练」即清空。没有引入数据库/Redis 持久化——对一次演练足够，也避免多 worker 状态分裂。
3. **本沙箱无法实际执行 Docker。** 环境无 Docker CLI / daemon / socket（且无 sudo）；Dockerfile 与 compose 未在本机 build/up。已做的替代验证：YAML 解析、依赖版本 PyPI 核对、用容器同款 gunicorn 命令在 Python 3.11 起服并通过 22 项 HTTP 与 45 项 jsdom 检查（17 诊断 + 9 表单 + 19 保存点）。在装有 Docker 的机器上执行 `docker compose up -d --build` 即可复现。
4. **未做真实浏览器截图/录屏**；改用 jsdom 执行真实 `app.js` 并对接真实后端完成点击链路验证（过程中确实抓到并修复了一个点击 bug）。
5. 库存调整只接受非零整数，未强制「库存不能为负」之类业务约束——本演练焦点是锁与环；如需可在 `modify` 中加可用量校验。
6. 最多 4 笔**同时开放**的事务；已提交/回滚的事务保留在页面「已结束」记录与事件日志中，开启新事务只受开放数限制，事务序号单调不复用（便于日志与指纹稳定）。若同时存在多个互不相交的等待环（4 笔事务可组成两个 2 环），诊断面板会为每个环各出一张建议卡，确认互不影响。
7. **保存点的语义边界。** 这里按题目要求实现的是「名称保存点 + 回退到保存点」：设点保存的是每行累计改动量与持锁集合，回退即把这些状态整体恢复，并释放设点后获得的锁、撤销设点后的排队请求。它不对应完整的事务日志/Undo 链：不保存每一步的中间值，也不支持回退后重设同名点之外的历史；若需要「回退后继续在原事务里逐条撤回」的细粒度语义，需要引入版本链或每步 undo 记录，而这与「重复改同一行恢复记录不增长」的要求相冲突——本实现选择后者。另外，等锁状态下按题目要求只允许回退（不能新设保存点），UI 上等待卡只显示已有保存点的回退按钮。
8. **保存点回退与锁交接是一个原子临界区。** 引擎用单把 `RLock` 包住「改私有改动 → 释放设点后获得的锁 → FIFO 交接 → 更新保存点集合」，`snapshot()` 也持同一把锁，因此网页轮询或其他 HTTP 请求只可能看到回退前或交接完成后的状态；端到端测试用 3 个线程高频抓快照验证了「所有者不在自己队列里、队列无重复、waiting 必有 pending」等不变量。
