"""本地工作器：向 FastAPI 协调器领工并计算行带。

用法（在仓库根目录）::

    python -m terrain.worker --id worker-1 --api http://127.0.0.1:8000 --job main

行为：
- 启动后注册并从协调器拉取任务规格与同一份 float64 高程栅格；
- 循环 ``claim-next`` 领取属于自己的 ``claimed`` 行带（原子状态迁移）；
- 逐行做 3×3 Sobel 坡度量化，每行上报进度并按协调器下发的
  ``delay_per_row_ms`` 睡眠（网页滑块可随时调速，下一行即生效）；
- 行带灰度以 Base64 上传。

回传可靠性（本模块的核心保证）：
- 行带算完后，像素与行带元组保留在本地 ``pending`` 中，**直到协调器明确
  确认收下**才清除；在此之前不会再领下一带，也不会在排空中退出，避免
  “带着未交的结果退出、整张图永远出不来”。
- 结果 POST 遇到断线（协调器没收到）→ 退避后用同一份已算像素无限补交。
- 回执丢失（协调器已收下）→ 重试命中协调器幂等路径：同一行带只计一次
  完成，成图只发布一次，工作器把 409/重复确认同样视为“已交付”。
- 任务被重置（epoch 变化）时，旧 epoch 的待交结果作废，重新拉取规格。
- 领到 ``drain=true`` 且手头行带全部交付、无新带可领时，才上报 drained
  并以 0 退出。
"""
from __future__ import annotations

import argparse
import base64
import os
import sys
import time

import httpx
import numpy as np

from . import _faults
from .slope import slope_gray_row

# 回传确认前的退避上限：工作器宁可一直补交，也不允许丢结果。
DELIVERY_BACKOFF_CAP_S = 8.0
# 非交付类请求（领工/进度/排空等）连续失败这么多次才放弃退出。
MAX_LOOP_ERRORS = 40


def _wait_for_server(client: httpx.Client, attempts: int = 120) -> None:
    for i in range(attempts):
        try:
            r = client.get("/api/health")
            r.raise_for_status()
            return
        except Exception:
            if i == 0:
                print("[worker] 等待网页服务上线…", flush=True)
            time.sleep(0.5)
    raise RuntimeError("无法连接网页服务 /api/health")


def _fetch_elevation(client: httpx.Client, job_id: str, cfg: dict) -> np.ndarray:
    r = client.get(f"/api/jobs/{job_id}/elevation")
    r.raise_for_status()
    rows = int(r.headers["X-Rows"])
    cols = int(r.headers["X-Cols"])
    dtype = r.headers.get("X-Dtype", "float64")
    arr = np.frombuffer(r.content, dtype=np.dtype(dtype))
    return arr.reshape(rows, cols).astype(np.float64, copy=True)


def _reload_spec(client: httpx.Client, job_id: str) -> tuple[int, dict, np.ndarray]:
    spec = client.get(f"/api/jobs/{job_id}/spec")
    spec.raise_for_status()
    spec_data = spec.json()
    cfg = spec_data["config"]
    elev = _fetch_elevation(client, job_id, cfg)
    if elev.shape != (cfg["rows"], cfg["cols"]):
        raise RuntimeError(f"高程形状 {elev.shape} 与规格 {(cfg['rows'], cfg['cols'])} 不一致")
    return int(spec_data["epoch"]), cfg, elev


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="地形坡度分布式工作器")
    parser.add_argument("--id", required=True, help="工作器唯一 id，如 worker-1")
    parser.add_argument("--api", default="http://127.0.0.1:8000", help="协调器地址")
    parser.add_argument("--job", default="main", help="任务 id")
    parser.add_argument("--quiet", action="store_true", help="减少日志")
    args = parser.parse_args(argv)

    api = args.api.rstrip("/")
    client = httpx.Client(base_url=api, timeout=30.0)
    _wait_for_server(client)

    reg = client.post(
        "/api/workers/register",
        json={"id": args.id, "job_id": args.job, "pid": os.getpid()},
    )
    reg.raise_for_status()
    init_delay = int(reg.json().get("delay_per_row_ms", 40))
    print(
        f"[worker {args.id}] 已注册 api={api} job={args.job} pid={os.getpid()} "
        f"初始行延迟={init_delay}ms",
        flush=True,
    )

    epoch, cfg, elev = _reload_spec(client, args.job)
    print(f"[worker {args.id}] 已加载内置高程栅格 {elev.shape}（epoch={epoch}）", flush=True)

    # 待交付结果：协调器确认前一直保留，保证断线/回执丢失都可补交。
    # 结构：dict(index -> {"raw": bytes, "nrows": int, "cols": int, "epoch": int})
    pending: dict[int, dict] = {}
    errors = 0
    delivery_attempts = 0

    def post_progress(idx: int, rows_done: int, delay_ms: int) -> int:
        """逐行进度上报；短暂断线有限重试，进度不影响最终交付。"""
        for attempt in range(3):
            try:
                _faults.fault_before_progress_send()
                prog = client.post(
                    f"/api/bands/{args.job}/{idx}/progress",
                    json={"worker_id": args.id, "rows_done": rows_done},
                )
                prog.raise_for_status()
                return int(prog.json().get("delay_per_row_ms", delay_ms))
            except Exception as exc:
                if attempt == 2:
                    print(f"[worker {args.id}] 行带 #{idx} 进度上报失败（不影响结果回传）: {exc!r}", flush=True)
                    return delay_ms
                time.sleep(0.3 * (attempt + 1))
        return delay_ms

    def deliver_pending() -> tuple[bool, int, dict, np.ndarray]:
        """把所有待交结果逐一带重试补交，直到协调器确认。

        返回 ``(ok, epoch, cfg, elev)``：``ok=False`` 表示检测到任务重置，
        旧结果已作废、规格与栅格已重新加载，调用方应回到领工循环。
        """
        nonlocal delivery_attempts
        while pending:
            # 任务可能在断线期间被重置：旧 epoch 的结果作废并重新加载规格。
            try:
                spec = client.get(f"/api/jobs/{args.job}/spec")
                spec.raise_for_status()
                new_epoch = int(spec.json()["epoch"])
            except Exception as exc:
                new_epoch = epoch
                print(f"[worker {args.id}] 回传前规格检查失败，稍后重试: {exc!r}", flush=True)
            if new_epoch != epoch:
                print(
                    f"[worker {args.id}] 检测到任务 epoch {epoch}→{new_epoch}，"
                    f"作废 {len(pending)} 个旧结果并重新加载栅格",
                    flush=True,
                )
                pending.clear()
                epoch2, cfg2, elev2 = _reload_spec(client, args.job)
                return False, epoch2, cfg2, elev2

            idx = min(pending)
            item = pending[idx]
            payload = {
                "worker_id": args.id,
                "data_b64": base64.b64encode(item["raw"]).decode("ascii"),
            }
            try:
                delivery_attempts += 1
                _faults.fault_before_result_send()
                res = client.post(f"/api/bands/{args.job}/{idx}/result", json=payload)
                _faults.fault_after_result_sent()

                if res.status_code == 200:
                    outcome = res.json()
                    pending.pop(idx, None)
                    delivery_attempts = 0
                    if not args.quiet:
                        dup = " 幂等确认（回执丢失后的重试）" if outcome.get("duplicate") else ""
                        print(
                            f"[worker {args.id}] ✓ 行带 #{idx} 已交付（{item['nrows']}×{item['cols']} "
                            f"uint8）{dup}job_complete={outcome.get('complete')}",
                            flush=True,
                        )
                    if outcome.get("complete"):
                        print(f"[worker {args.id}] 全图已齐套并发布", flush=True)
                    continue

                if res.status_code == 409:
                    # 行带已在协调器处完成（回执丢失后的重试），向结果核对接口确认。
                    try:
                        chk = client.get(f"/api/bands/{args.job}/{idx}/result")
                        chk.raise_for_status()
                        if chk.content == item["raw"]:
                            pending.pop(idx, None)
                            delivery_attempts = 0
                            print(
                                f"[worker {args.id}] ✓ 行带 #{idx} 经核对确认已交付"
                                f"（协调器已收下，回执此前丢失）",
                                flush=True,
                            )
                            continue
                        raise RuntimeError(f"行带 #{idx} 已被不同结果占用，拒绝覆盖，避免错拼")
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code == 404:
                            # 行带存在但未完成却报 409：不属于“已交付”，
                            # 落到下方退避后用同一像素继续补交，避免紧循环。
                            print(
                                f"[worker {args.id}] 行带 #{idx} 提交被 409 拒绝且尚未完成，"
                                f"保留像素继续补交: {res.text[:160]}",
                                flush=True,
                            )
                        else:
                            raise
                elif res.status_code >= 400:
                    res.raise_for_status()
                # 409 且行带未完成：计入尝试次数并退避重试。
                backoff = min(DELIVERY_BACKOFF_CAP_S, 0.25 * (1 + delivery_attempts))
                print(
                    f"[worker {args.id}] 行带 #{idx} 回传未被接受，{backoff:.1f}s 后补交"
                    f"（第 {delivery_attempts} 次）",
                    flush=True,
                )
                time.sleep(backoff)
            except (httpx.RequestError, httpx.HTTPStatusError) as exc:
                # 断线/超时/5xx：结果归属未确认，退避后用同一像素补交，绝不跳过。
                backoff = min(DELIVERY_BACKOFF_CAP_S, 0.25 * (1 + delivery_attempts))
                print(
                    f"[worker {args.id}] 行带 #{idx} 回传未确认（{exc!r}），"
                    f"{backoff:.1f}s 后用已算像素补交（第 {delivery_attempts} 次）",
                    flush=True,
                )
                time.sleep(backoff)
        return True, epoch, cfg, elev

    while True:
        try:
            # 1) 先确保手头所有已算行带都已交付，才能领下一带或排空退出。
            if pending:
                ok, epoch, cfg, elev = deliver_pending()
                if not ok:
                    continue
                errors = 0

            # 2) 领工
            r = client.post(f"/api/workers/{args.id}/claim-next", json={"job_id": args.job})
            r.raise_for_status()
            assignment = r.json()
            errors = 0

            if assignment.get("epoch") != epoch:
                epoch, cfg, elev = _reload_spec(client, args.job)
                print(f"[worker {args.id}] 检测到任务 epoch={epoch}，已重新加载栅格", flush=True)

            band = assignment.get("band")
            if band is None:
                if assignment.get("drain"):
                    # 能走到这里说明 pending 已空：手头行带确认全部交付后才排空。
                    print(
                        f"[worker {args.id}] 排空完成：手头无剩余行带且结果均已交付，"
                        f"上报 drained 并退出",
                        flush=True,
                    )
                    for attempt in range(MAX_LOOP_ERRORS):
                        try:
                            client.post(f"/api/workers/{args.id}/drained", json={})
                            return 0
                        except Exception as exc:
                            print(f"[worker {args.id}] drained 上报失败，重试: {exc!r}", flush=True)
                            time.sleep(min(2.0, 0.25 * (attempt + 1)))
                    print(f"[worker {args.id}] drained 上报连续失败，退出", flush=True)
                    return 1
                time.sleep(0.7)
                continue

            idx = int(band["index"])
            r0 = int(band["row_start"])
            r1 = int(band["row_end"])
            nrows = r1 - r0
            cols = int(cfg["cols"])
            vmax = float(cfg["vmax_deg"])
            delay_ms = int(assignment.get("delay_per_row_ms", init_delay))

            if not args.quiet:
                print(
                    f"[worker {args.id}] ▶ 领取行带 #{idx}：输出行 {r0}..{r1 - 1} "
                    f"共 {nrows} 行，delay={delay_ms}ms/行",
                    flush=True,
                )

            gray = np.empty((nrows, cols), dtype=np.uint8)
            for k, global_row in enumerate(range(r0, r1)):
                gray[k] = slope_gray_row(elev, global_row, vmax_deg=vmax)
                delay_ms = post_progress(idx, k + 1, delay_ms)
                if delay_ms > 0:
                    time.sleep(delay_ms / 1000.0)

            # 3) 像素先入本地待交表，再进入“确认前不离开”的回传循环。
            raw = gray.tobytes()
            pending[idx] = {"raw": raw, "nrows": nrows, "cols": cols, "epoch": epoch}
            ok, epoch, cfg, elev = deliver_pending()
            if not ok:
                continue

        except KeyboardInterrupt:
            print(f"[worker {args.id}] 收到中断，退出", flush=True)
            return 130
        except Exception as exc:  # 领工/规格等非交付类抖动：退避重试，不丢分工
            errors += 1
            print(f"[worker {args.id}] 循环出错({errors}): {exc!r}", flush=True)
            if errors > MAX_LOOP_ERRORS:
                print(f"[worker {args.id}] 连续错误过多，放弃退出", flush=True)
                return 1
            time.sleep(min(2.0, 0.25 * errors))


if __name__ == "__main__":
    sys.exit(main())
