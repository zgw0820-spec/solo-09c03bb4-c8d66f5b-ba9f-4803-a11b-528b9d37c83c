# 核对报告：坡度工作器回传可靠性修复（断线补交 / 回执幂等 / 排空不丢结果）

日期：2026-12-03 ｜ 工作区：`/workspace` ｜ 分支：`main`（基线提交 `f41f04a`）

本报告记录本轮缺陷修复的需求逐条落地、在本环境**实际执行**的核对命令与结果，
以及未完成/受限项。端到端日志与结构化断言结果保存在 `output/integration/`。

---

## 1. 缺陷复现（修复前的真实行为）

用 `git show HEAD:terrain/worker.py` 取修复前工作器，对结果 POST 注入连接错误，
在同一套新协调器上实测（日志：`output/integration/bug-demo-old7.log`、
`bug-demo-old-drain.log`）：

| 场景 | 修复前实测 |
| --- | --- |
| 行带 #0、#1 回传时断线 | 工作器在通用 `except` 里打印“循环出错”后**直接回到 `claim-next` 领下一带**；已算像素只存在局部变量里，随循环丢弃。服务端 #0/#1 永远停在 `running`，任务始终不发布（`Counter({'running': 2, 'done': 2}) published=None`） |
| 排空中回传持续断线 | 工作器把 4 个行带的结果全部“回传失败”后，`claim-next` 返回 `drain=true` 且无带可领，**以 returncode=0 退出并上报 drained**；服务端 4 个行带全部卡在 `running`，整张图永远出不来 |

根因：结果 POST 与领工/进度共用一个 `try/except`，失败后没有保留像素、没有
“确认前不得离开当前行带”的状态约束；协调器侧 `submit_result` 也不接受重复
提交（行带已 `done` 时一律 409），无法安全处理“回执丢失后的重试”。

## 2. 修复内容（需求 → 实现 → 实测证据）

| 需求 | 实现位置 | 实测结果 |
| --- | --- | --- |
| 协调器没收到结果时，工作器用已算像素补交 | `terrain/worker.py`：行带算完先把 `raw` 字节存入本地 `pending` 表；回传 POST 遇 `RequestError/5xx` 按 0.25s 递增、上限 8s 退避，用**同一份字节无限补交**，确认前不领下一带 | 故障场景 C（前 2 次结果 POST 请求未达协调器）：任务正常发布，灰度/彩色 PNG 与单台参考差异像素均为 0 |
| 结果已收下但回执丢失：重试只计一次完成 | `terrain/state.py::submit_result` 幂等分支：行带已 `done` 且同一工作器提交**相同字节** → 返回 `duplicate=true`，不写第二次 `band_done`、不再次发布；字节不同 → 409 拒绝防错拼 | 故障场景 E（前 2 次响应在客户端侧丢失）：事件流出现 2 条 `band_result_duplicate`；64/16 个行带各**恰好 1 次** `band_done`；`job_published` 恰好 1 条 |
| 成图只发布一次 | `Coordinator._publish` 入口加 `published_at` 幂等闸门；`submit_result` 仅在全 done 且未发布时调用 | 单元测试 `test_duplicate_result_is_idempotent_and_publishes_once`；全部 E2E 任务 `job_published` 计数 = 1 |
| 确认手头行带已交付，才能领下一带或结束排空 | `worker.py` 主循环每轮先 `deliver_pending()` 清空待交表，再 `claim-next`；`drain=true` 且无带可领时，只有 `pending` 为空才上报 `drained` 退出；`drained` 上报本身也带重试 | 故障场景 D（排空中手头行带前 5 次回传全断）：日志显示补交 5 次后“✓ 已交付”，随后才“排空完成…退出”，`returncode=0`，协调器状态 `drained` |
| 协调器侧排空兜底 | `state.py::report_drained`：工作器名下仍有 `claimed/running` 行带时抛 `BandConflict`，路由返回 409 | 单元测试 `test_drain_transfers...` 中未交付时 `report_drained` 被拒，交付后才允许 |
| 排空转给他机的待算行带照常开算 | 沿用 `request_drain`：受理瞬间把排空者名下 `claimed` 行带改派给同任务在线接活方；`running` 的手头行带留给本人补交 | 场景 D：`transferred=[1,2,3]` 全部由接活方算完，全图 4/4 done 后发布；既有集成 33+27 项断言全通过 |
| 整张图齐了才发布与单机逐像素一致的 PNG | 发布门控未放松：全部行带 `done` → 按序拼接 → 形状校验 → PNG 编码；像素函数与 `reference.py` 同一套 | 三个故障任务灰度/彩色 PNG 与单台整图 `np.array_equal`，差异像素 0；落盘 PNG 可在网页下载 |
| 409 后工作器能区分“已交付”与“真冲突” | 新增 `GET /api/bands/{job}/{idx}/result`（`state.py::get_band_result` + 路由）：工作器取协调器入库字节与本地字节比对，相同即视为交付完成，不同则硬失败 | 单元测试 `test_get_band_result_allows_ack_reconciliation`；场景 E 日志含“幂等确认/经核对确认已交付” |
| 出图页查看进度与下载成图（Docker Compose 启动） | 网页既有 1s 轮询快照（行带芯片/画布/工作器卡片/事件流）+ 发布后灰度/彩色 PNG 下载按钮；新增 `band_result_duplicate`、`worker_rebalance` 事件的中文渲染。`docker-compose.yml` 一键起 `web`+`worker1` | 集成 main profile 断言首页与 `/static/app.js` 可访问；`node --check app.js` 通过；Compose YAML 解析通过（沙箱无 docker，见第 5 节） |
| 进度上报断线不拖垮回传 | `worker.py::post_progress` 三次短重试，最终失败只告警不中断；结果回传独立重试，不受进度失败影响 | 故障注入开关 `TERRAIN_FAULT_PROGRESS_FAIL_N` 已内置；全部场景在混合抖动下仍发布 |

### 其他配套改动

- `terrain/_faults.py`（新增）：测试专用故障注入，三个环境变量开关，默认全关，
  生产路径零行为变化（`RESULT_FAIL_N` / `RESULT_ACK_LOSS_N` / `PROGRESS_FAIL_N`）。
- `POST /api/workers/{id}/rebalance`（新增）：让外部独立进程启动的工作器也能
  申请接手“已领未开算”行带（网页 join 仅能托管子进程，故障演练需要两台外部进程）。
- 任务重置（epoch 变化）在回传循环中也会被检测到：旧 epoch 待交结果作废、
  重新拉取规格与高程，避免向新任务提交旧像素。

## 3. 实际执行的核对命令与结果

### 3.1 单元测试（像素等价 + 回传状态机）

```bash
$ PYTHONPATH=/tmp/pylibs python3 -m pytest tests/ -q
.............                                                                            [100%]
13 passed in 0.59s
# 其中 tests/test_core.py 6 项（逐行/逐带/整图像素等价、PNG 往返、边界）
#      tests/test_delivery.py 7 项（幂等去重、异字节拒绝、越权拒绝、
#      409 核对、排空转交+running 补交、排空幂等、坏长度不污染状态）
$ python3 tests/test_core.py
6/6 passed
$ python3 -m compileall -q terrain scripts tests      # OK
$ node --check terrain/web/static/app.js              # OK
```

### 3.2 既有端到端回归（真实 uvicorn + 真实工作器子进程）

```bash
$ python3 scripts/integration_check.py --api http://127.0.0.1:8012 --profile isolated
===== 结果：33 passed / 0 failed （11.95s）=====
$ python3 scripts/integration_check.py --api http://127.0.0.1:8012 --profile main --spawn-w1
===== 结果：27 passed / 0 failed （8.71s）=====
```

含：网页 join 接手 ≥16 带、滑块调速、排空受理与立即转交、无接活方 409 拒绝、
每带恰好一次 start/done、64 带无缝覆盖、灰度/彩色 PNG 与单台参考差异像素 0、
`output/slope.png` 规范落盘。结构化结果：
`output/integration/latest-isolated.json`、`latest-main.json`。

### 3.3 回传故障注入核对（本轮新增）

```bash
$ python3 scripts/fault_injection_check.py
# 脚本自建测试服务（端口 8011、独立 OUTPUT_DIR），三个场景：
#   C 结果回传断线（双工，前 2 次 POST 未达协调器）
#   D 排空中手头行带回传前 5 次全断 + claimed 行带转交接活方
#   E 回执丢失（前 2 次服务端已处理、客户端读响应失败）
===== 回传故障核对：29 passed / 0 failed =====
```

关键断言（每个场景均包含）：灰度 PNG 与单台整图逐像素一致（差异 0）、彩色
PNG 差异 0、全部行带恰好一次 `band_started`/`band_done`、`job_published` 恰好
一次、行带范围无缝覆盖且全部 done。报告：
`output/integration/latest-fault.json`，原始工作器日志同目录 `fault-*-w*.log`。

### 3.4 修复前后对照（同一故障、同一协调器）

- 修复前工作器（git HEAD 版本 + monkeypatch 断线）：行带滞留 `running`、
  排空中 rc=0 带未交结果退出、任务永不发布（第 1 节）。
- 修复后工作器（故障注入模块，同等断线强度）：日志
  `output/integration/bug-demo-new-drain.log` 显示连续 5 次“用已算像素补交”
  后成功交付，再排空退出；服务端 4/4 done、正常发布。

## 4. 改动文件清单

| 文件 | 改动 |
| --- | --- |
| `terrain/worker.py` | 重写主循环：`pending` 待交表 + `deliver_pending()` 确认前不离开；无限退避补交；epoch 重置检测；进度短重试；drained 上报重试 |
| `terrain/state.py` | `submit_result` 幂等（同字节 duplicate、异字节 409）；新增 `get_band_result`、`rebalance_to_worker`；`_publish` 幂等闸门；`report_drained` 未交付兜底 409 |
| `terrain/web/app.py` | 新增 `GET /api/bands/.../result`、`POST /api/workers/.../rebalance`；drained 的 409 映射 |
| `terrain/_faults.py` | 新增：环境变量驱动的测试故障注入（默认关闭） |
| `terrain/web/static/app.js` | 新增 `band_result_duplicate`、`worker_rebalance` 事件中文文案 |
| `tests/test_delivery.py` | 新增 7 项协调器回传语义单元测试 |
| `scripts/fault_injection_check.py` | 新增 29 项端到端故障注入核对 |
| `README.md` | 补充回传可靠性保证、新 API、新测试与目录说明 |

## 5. 未完成 / 受限项

1. **沙箱无 docker 二进制/守护进程**：`docker compose up --build` 未在本环境
   实际执行；已校验 compose YAML 与 Dockerfile 语法/配置，并用等价的本机进程
   拓扑（uvicorn 服务 + `python -m terrain.worker` 子进程，含网页托管 join）
   完成全链路实测。请在有 Docker 的环境执行
   `docker compose up --build -d` 后打开 http://localhost:8000 复核。
2. 故障注入是**进程内**测试开关（环境变量），未模拟真实 TCP 层断网；但注入
   点位于 httpx 调用边界，抛出的 `ConnectError`/`RemoteProtocolError` 与真实
   网络异常在工作器重试逻辑中走完全相同的分支。
3. 协调器为单进程内存状态（FastAPI 单实例），未覆盖协调器自身崩溃后的持久化
   恢复——这是既有架构边界，本轮未改动；工作器侧的断线重试对协调器重启期间
   的不可用同样有效（请求持续重试到服务恢复）。
4. 依赖装在沙箱 `/tmp/pylibs`（系统 Python 受 PEP 668 限制且无 venv/ensurepip），
   非仓库内容；仓库自带 `requirements.txt` 与 Docker 镜像构建流程不受影响。
