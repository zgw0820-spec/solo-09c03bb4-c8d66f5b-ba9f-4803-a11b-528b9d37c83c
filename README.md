# 地形坡度出图页（FastAPI + 3×3 Sobel + 可加入/排空的行带工作器）

用 FastAPI 提供地形出图网页：内置一份确定性高程栅格，用 **3×3 Sobel 算子**
计算坡度并渲染成 PNG；计算按**行带（band）**切分，由一个中央协调器派工给
多个工作器。第一台工作器先领走全部行带并逐带计算；第二台可以在**网页上一键
加入**，接手第一台“已经领到但还没开算”的行带。需要腾出某台工作器时发起
**排空下线**：它只算完手头当前行带（且结果必须补交确认），其余已领未算的
行带立即转给另一台；若没有任何同任务在线工作器能接活，排空请求被 **409
拒绝**，该工作器按原分工继续。**结果回传断线时工作器保留已算像素无限补交，
回执丢失时协调器幂等去重——同一行带只计一次完成、成图只发布一次**，不会再
出现“带着未交结果退出、整张图出不来”。网页可实时调节每台工作器的行延迟
（慢化），并查看每个行带的派工/进度/完成状态与事件流。全部行带齐套、拼装
校验通过后才发布 PNG；分布式结果与单台整图计算**逐像素（实测连 PNG 字节）
一致**。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build -d
# 网页：      http://localhost:8000
# 接口文档：  http://localhost:8000/docs
# 成品 PNG：  ./output/slope.png（灰度，权威像素）
#             ./output/slope-color.png（彩色坡度图）
# 工作器日志：./output/logs/worker-1.log、worker-worker-2.log
```

`docker compose up` 会启动：

| 服务 | 作用 |
| --- | --- |
| `web` | FastAPI 网页 + 协调器（状态机/事件流/PNG 发布），端口 8000，带健康检查 |
| `worker1` | 第一台本地工作器（同一镜像），启动后注册并领取 `main` 任务全部 64 个行带 |

然后在网页右上角点击 **「＋ 网页加入第二台工作器」**：Web 服务会在自己的
容器内拉起一个真实的 `worker-2` 进程（`POST /api/workers/join`），并把
worker-1 名下约一半“已领未开算”的行带改派给它。

可选的“第二台是独立容器/另一台机器”方式（与网页按钮二选一，id 用
`worker-remote` 避免与网页加入的 `worker-2` 冲突）：

```bash
docker compose --profile remote up -d worker-remote
# 或在另一台机器上：
pip install -r requirements.txt
python -m terrain.worker --id worker-remote --api http://<web 主机>:8000 --job main
```

只启动网页、在宿主机跑第一台工作器（真正的“本地工作器”拓扑）：

```bash
docker compose up --build -d web
pip install -r requirements.txt
python -m terrain.worker --id worker-1 --api http://localhost:8000 --job main
# 然后打开 http://localhost:8000 点“加入第二台”
```

## 本地裸跑（无 Docker 时用于开发/核对）

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

# 终端 1：网页 + 协调器
uvicorn terrain.web.app:app --host 127.0.0.1 --port 8000

# 终端 2：第一台工作器
python -m terrain.worker --id worker-1 --api http://127.0.0.1:8000 --job main
# 浏览器打开 http://127.0.0.1:8000，点“加入第二台”
```

## 单台参考基线与自动化核对

```bash
# 单台整图计算，输出参考 PNG
python -m terrain.reference --out output/reference-slope.png \
    --color-out output/reference-slope-color.png

# 核心等价性测试（逐行/逐带 vs 整图，要求 bitwise 相等）
python tests/test_core.py          # 或 pytest tests/ -q

# 端到端核对：自动拉起真实工作器，演练加入/调速/排空受理/排空被拒/像素比对
python scripts/integration_check.py --profile isolated   # 两个隔离场景，33 项断言
python scripts/integration_check.py --profile main --spawn-w1  # 默认 main 全流程，27 项断言

# 回传可靠性核对：故障注入（真实服务 + 真实工作器），脚本自带测试服务
python scripts/fault_injection_check.py
#   场景 C：结果回传前 2 次断线（协调器没收到）→ 工作器用本地像素补交
#   场景 D：排空中手头行带回传连续断线 → 补交成功才允许 drained 退出
#   场景 E：前 2 次回执丢失（协调器已收下）→ 幂等重试，每带只计一次完成
# 单元测试：协调器幂等提交、成图只发布一次、排空兜底（tests/test_delivery.py）
python -m pytest tests/ -q
```

最近一次实测结果见 **[VERIFICATION.md](VERIFICATION.md)**。

## 计算与一致性保证

- 内置栅格：`terrain/terrain.py::build_elevation` 用固定参数+固定种子生成
  512×512 `float64` 高程（缓坡、5 座固定山峰、蜿蜒河谷、种子谐波细节），
  任何实例生成结果相同；工作器也会通过 `GET /api/jobs/{id}/elevation`
  拉取协调器持有的同一份原始数组。
- Sobel（`terrain/slope.py`），边界 `edge` 复制：

  ```
  Gx = (z[i-1,j+1] + 2z[i,j+1] + z[i+1,j+1])
       - (z[i-1,j-1] + 2z[i,j-1] + z[i+1,j-1])
  Gy = (z[i+1,j-1] + 2z[i+1,j] + z[i+1,j+1])
       - (z[i-1,j-1] + 2z[i-1,j] + z[i-1,j+1])
  slope_deg = degrees(atan(hypot(Gx, Gy) / 50m))
  gray      = uint8(round(clip(slope_deg / 45°, 0, 1) * 255))
  ```

  色带 PNG 由固定 256 级 LUT 对 gray 着色。
- 每个输出行的像素只依赖自身 3×3 邻域；行带计算多取一行 halo，切回本带
  输出行，运算表达式与整图完全相同。`tests/test_core.py` 断言**每一行、
  每一个行带都与整图结果 `np.array_equal`**。
- 状态机保证每个行带只被领取一次：`claimed → running → done` 全部在协调器
  锁内原子迁移；结果上传校验 owner/状态/字节长度；发布时按行带顺序拼接，
  并要求 64 个带全部 done。
- **回传可靠性（断线/回执丢失不丢像素）**：
  - 工作器算完一个行带后，灰度像素保留在本地待交表，**直到协调器明确确认
    收下才清除**；在此之前不会领取下一带，排空中也不会退出（不会带未交
    结果跑路）。
  - 结果 POST 断线（协调器没收到）→ 退避后用同一份已算像素**无限补交**，
    退避上限 8s；任务被重置（epoch 变化）时旧结果才作废。
  - 回执丢失（协调器已收下、响应没回来）→ 重试命中协调器幂等路径：同一
    工作器同字节的重复提交只返回 `duplicate=true`，**同一行带只计一次
    `band_done`、成图只发布一次**；字节不同则 409 拒绝，杜绝错拼。
  - 协调器侧 `report_drained` 兜底：工作器名下仍有 `claimed/running` 行带
    时拒绝排空结束（409）。
  - 排空只转交所排空者名下 `claimed` 的待算行带；手头 `running` 行带由
    本人补交，接手方把转来的行带照常开算，全图齐套后才发布 PNG。
- 实测分布式产物与参考实现的 PNG **md5 相同**
  （`output/slope.png` 与 `output/reference-slope.png` 同为
  `e3befbc023dc7592d7709b3d5a4420e0`）。

## 协作协议（HTTP API 摘要）

| 方法/路径 | 说明 |
| --- | --- |
| `GET /` | 出图网页（`terrain/web/static/index.html`） |
| `GET /api/health` | 健康检查 |
| `POST /api/jobs` | 新建任务（可指定尺寸/带高/种子/初始工作器） |
| `POST /api/jobs/{id}/reset` | 同 id 重置（新 epoch） |
| `GET /api/jobs/{id}/state` | 网页轮询快照：任务、行带、工作器、事件 |
| `GET /api/jobs/{id}/spec` / `/elevation` | 工作器拉取配置与 float64 高程 |
| `GET /api/jobs/{id}/slope.png` / `slope-color.png` | 发布后的成品（未发布 404） |
| `POST /api/workers/register` | 工作器注册 |
| `POST /api/workers/join` | **网页加入第二台**：拉起子进程 + 行带再平衡 |
| `POST /api/workers/{id}/claim-next` | 原子领取本工作器名下最早的 claimed 带 |
| `POST /api/bands/{job}/{idx}/progress` | 逐行进度，响应带回当前行延迟（调速即时生效） |
| `POST /api/bands/{job}/{idx}/result` | 上传行带 uint8 Base64；**幂等**：同字节重试只确认不重复计数，齐套即发布（只发布一次） |
| `GET /api/bands/{job}/{idx}/result` | 取已入库行带字节，工作器在 409 后核对“是否已交付”（回执丢失场景） |
| `POST /api/workers/{id}/rebalance` | 外部工作器申请接手其他工作器名下已领未开算行带 |
| `POST /api/workers/{id}/speed` | 设置 `delay_per_row_ms`（0–500） |
| `POST /api/workers/{id}/drain` | 排空下线；无接活方返回 **409 `NO_FALLBACK_WORKER`** |
| `POST /api/workers/{id}/drained` | 工作器排空完成后上报并退出 |
| `GET /api/workers/{id}/log` | 网页托管工作器的日志尾部 |

## 目录结构

```
terrain/
  terrain.py          内置确定性高程栅格
  slope.py            Sobel/坡度量化/LUT/PNG（行、带、整图同一套函数）
  state.py            协调器：状态机、派工/接手/排空、幂等结果、事件流、进程托管、发布
  worker.py           工作器进程（待交结果确认前不领下一带/不排空退出，断线无限补交）
  _faults.py          测试用故障注入（环境变量开关，默认关闭；模拟断线/回执丢失）
  reference.py        单台整图参考 CLI
  web/app.py          FastAPI 路由
  web/static/         网页 index.html / styles.css / app.js
scripts/integration_check.py   端到端演练与断言（加入/调速/排空/拒绝/像素）
scripts/fault_injection_check.py 回传断线/回执丢失/排空断线的故障注入核对
tests/test_core.py             像素等价性测试
tests/test_delivery.py         协调器幂等/只发布一次/排空兜底单元测试
Dockerfile  docker-compose.yml  requirements.txt
VERIFICATION.md               已实现功能 / 实测结果 / 未完成项
```
