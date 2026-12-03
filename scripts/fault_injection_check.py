#!/usr/bin/env python3
"""端到端回传可靠性核对：真实 FastAPI 服务 + 真实工作器子进程 + 故障注入。

通过环境变量给工作器注入两类回传故障（``terrain/_faults.py``，默认关闭）：

场景 C — 回传断线（协调器从未收到）：
    ``TERRAIN_FAULT_RESULT_FAIL_N=2``：每个工作器前 2 次结果 POST 在请求
    发出前即失败。旧实现会跳去领下一带、像素永远丢失；修复后工作器必须
    用本地保留的已算像素补交，任务最终发布且像素与单台参考逐像素一致。

场景 D — 排空期间断线：
    工作器 w1 开算后立即请求排空；其手头 running 行带在回传时断线 3 次，
    其余 claimed 行带立即转给 w2。w1 必须先把手头行带补交成功才能退出，
    整图齐套后才发布。

场景 E — 回执丢失（协调器已收下）：
    ``TERRAIN_FAULT_RESULT_ACK_LOSS_N=2``：前 2 次结果 POST 服务端已处理、
    客户端读响应失败。工作器重试命中幂等路径：每带恰好一次 band_done、
    成图只发布一次。

用法：
    PYTHONPATH=. python scripts/fault_injection_check.py --api http://127.0.0.1:8011
脚本会自行在同机拉起一个测试用 uvicorn 进程（独立端口与 OUTPUT_DIR）。
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from terrain.slope import colorize_gray, decode_png, slope_gray_full  # noqa: E402
from terrain.terrain import build_elevation  # noqa: E402

ART = ROOT / "output" / "integration"
ART.mkdir(parents=True, exist_ok=True)
FAULT_OUT = ROOT / "output" / "fault-runs"


class Report:
    def __init__(self) -> None:
        self.checks: list[dict] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": str(detail)})
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
        return bool(ok)

    def summary(self) -> dict:
        p = sum(1 for c in self.checks if c["ok"])
        return {"passed": p, "failed": len(self.checks) - p, "checks": self.checks}


def wait_until(pred, timeout: float = 60.0, interval: float = 0.3, label: str = ""):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            v = pred()
            if v:
                return v
        except Exception as exc:  # 服务/进程短暂抖动
            last = exc
        time.sleep(interval)
    raise TimeoutError(f"等待超时：{label}（last={last!r}）")


def wait_proc_exit(proc: subprocess.Popen, timeout: float = 60.0) -> int:
    deadline = time.time() + timeout
    while time.time() < deadline:
        rc = proc.poll()
        if rc is not None:
            return rc
        time.sleep(0.3)
    proc.terminate()
    raise TimeoutError("进程未在时限内退出")


def spawn_worker(wid: str, jid: str, api: str, log_name: str, env_extra: dict) -> tuple[subprocess.Popen, Path]:
    log_path = ART / log_name
    log_f = open(log_path, "wb")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUNBUFFERED"] = "1"
    env.update(env_extra)
    proc = subprocess.Popen(
        [sys.executable, "-m", "terrain.worker", "--id", wid, "--api", api, "--job", jid],
        cwd=str(ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
    )
    return proc, log_path


def start_server(port: int) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["OUTPUT_DIR"] = str(FAULT_OUT)
    log_f = open(ART / f"fault-server-{port}.log", "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "terrain.web.app:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
    )
    return proc


def state_of(client: httpx.Client, api: str, jid: str) -> dict:
    return client.get(f"{api}/api/jobs/{jid}/state").raise_for_status().json()


def wait_published(client: httpx.Client, api: str, jid: str, timeout: float = 120.0) -> dict:
    return wait_until(
        lambda: (lambda s: s if s["job"]["published_at"] else None)(state_of(client, api, jid)),
        timeout=timeout, label=f"{jid} 发布",
    )


def verify_pixels_and_ledger(client: httpx.Client, api: str, jid: str, rep: Report, tag: str) -> None:
    s = state_of(client, api, jid)
    cfg = s["job"]["config"]
    nbands = s["job"]["band_total"]
    gray_bytes = client.get(f"{api}/api/jobs/{jid}/slope.png").raise_for_status().content
    color_bytes = client.get(f"{api}/api/jobs/{jid}/slope-color.png").raise_for_status().content
    (ART / f"{tag}-slope.png").write_bytes(gray_bytes)
    got_gray = decode_png(gray_bytes)
    got_rgb = decode_png(color_bytes)
    elev = build_elevation(cfg["rows"], cfg["cols"], cfg["seed"])
    exp_gray = slope_gray_full(elev, cell_size_m=cfg["cell_size_m"], vmax_deg=cfg["vmax_deg"])
    exp_rgb = colorize_gray(exp_gray)
    rep.check(f"{tag} 灰度 PNG 与单台整图逐像素一致",
              got_gray.shape == exp_gray.shape and np.array_equal(got_gray, exp_gray),
              f"差异像素={int(np.count_nonzero(got_gray != exp_gray))}")
    rep.check(f"{tag} 彩色 PNG 与参考色带逐像素一致",
              np.array_equal(got_rgb, exp_rgb),
              f"差异像素={int(np.count_nonzero(got_rgb != exp_rgb))}")

    events = client.get(f"{api}/api/jobs/{jid}/events").json()["events"]
    started = {}
    done = {}
    for e in events:
        if e["kind"] == "band_started":
            started.setdefault(int(e["band"]), []).append(e["worker"])
        elif e["kind"] == "band_done":
            done.setdefault(int(e["band"]), []).append(e["worker"])
    all_idx = list(range(nbands))
    rep.check(f"{tag} 全部 {nbands} 行带恰好一次 band_started",
              sorted(started) == all_idx and all(len(v) == 1 for v in started.values()))
    rep.check(f"{tag} 全部 {nbands} 行带恰好一次 band_done（重试不重复计数）",
              sorted(done) == all_idx and all(len(v) == 1 for v in done.values()))
    rep.check(f"{tag} 成图只发布一次",
              len([e for e in events if e["kind"] == "job_published"]) == 1)
    rep.check(f"{tag} 全部行带状态 done 且范围无缝覆盖",
              all(b["state"] == "done" for b in s["bands"])
              and [b["row_start"] for b in s["bands"]] == [i * cfg["band_rows"] for i in range(nbands)]
              and s["bands"][-1]["row_end"] == cfg["rows"])


def make_job(client: httpx.Client, api: str, jid: str) -> None:
    client.post(f"{api}/api/jobs", json={
        "id": jid, "rows": 128, "cols": 96, "band_rows": 8,
        "seed": 20261203, "default_delay_ms": 0, "initial_worker": "c-w1",
    }).raise_for_status()


def scenario_c_send_fail(client: httpx.Client, api: str, rep: Report) -> None:
    print("\n=== 场景 C：结果回传断线（前 2 次 POST 未达协调器），必须补交 ===", flush=True)
    jid = f"fault-c-{int(time.time())}"
    make_job(client, api, jid)
    p1, log1 = spawn_worker("c-w1", jid, api, f"{jid}-w1.log",
                            {"TERRAIN_FAULT_RESULT_FAIL_N": "2"})
    p2, log2 = spawn_worker("c-w2", jid, api, f"{jid}-w2.log",
                            {"TERRAIN_FAULT_RESULT_FAIL_N": "2"})
    try:
        wait_until(lambda: state_of(client, api, jid)["workers"], label="工作器注册")
        # 两台外部工作器：w2 主动申请接手 w1 已领未开算的行带。
        r = client.post(f"{api}/api/workers/c-w2/rebalance", json={"job_id": jid})
        rep.check("C：w2 再平衡接手行带", r.status_code == 200 and r.json()["count"] >= 1,
                  f"moved={r.json().get('moved')}")
        pub = wait_published(client, api, jid)
        rep.check("C：断线补交后全图仍正常发布", bool(pub["job"]["published_at"]),
                  f"耗时 {pub['job']['duration_s']}s")
        verify_pixels_and_ledger(client, api, jid, rep, tag=jid)
        txt1, txt2 = log1.read_text(errors="replace"), log2.read_text(errors="replace")
        rep.check("C：工作器日志记录断线补交",
                  "用已算像素补交" in txt1 and "用已算像素补交" in txt2)
    finally:
        for p in (p1, p2):
            if p.poll() is None:
                p.terminate()


def scenario_d_drain_disconnect(client: httpx.Client, api: str, rep: Report) -> None:
    print("\n=== 场景 D：排空期间手头行带回传断线，补交成功后才能退出 ===", flush=True)
    jid = f"fault-d-{int(time.time())}"
    make_job(client, api, jid)
    # w1 前 3 次结果回传全部断线；w2 正常，负责接活。
    p1, log1 = spawn_worker("c-w1", jid, api, f"{jid}-w1.log",
                            {"TERRAIN_FAULT_RESULT_FAIL_N": "3"})
    p2, _ = spawn_worker("c-w2", jid, api, f"{jid}-w2.log", {})
    try:
        wait_until(lambda: any(w["id"] == "c-w1" and w["alive"]
                               for w in state_of(client, api, jid)["workers"]),
                   label="w1 上线")
        wait_until(lambda: any(w["id"] == "c-w2" and w["alive"]
                               for w in state_of(client, api, jid)["workers"]),
                   label="w2 上线")

        # 等 w1 开算第一个行带后立即排空。
        def w1_busy():
            w = next((w for w in state_of(client, api, jid)["workers"] if w["id"] == "c-w1"), None)
            return w and w["current_band"] is not None
        wait_until(w1_busy, label="w1 开算手头行带")
        r = client.post(f"{api}/api/workers/c-w1/drain")
        rep.check("D：排空被受理且 claimed 行带立即转给 w2",
                  r.status_code == 200 and r.json()["target"] == "c-w2"
                  and len(r.json()["transferred"]) >= 1,
                  f"status={r.status_code} body={r.text[:160]}")

        rc = wait_proc_exit(p1, timeout=60)
        rep.check("D：w1 手头行带补交成功后才以 0 退出（未带未交结果跑路）",
                  rc == 0, f"returncode={rc}")
        w1rec = wait_until(
            lambda: next((w for w in state_of(client, api, jid)["workers"]
                          if w["id"] == "c-w1" and w["status"] in ("drained", "offline")), None),
            label="w1 drained",
        )
        rep.check("D：协调器记录 w1 已排空", w1rec["status"] == "drained", w1rec["status"])
        rep.check("D：w1 日志含补交与排空完成记录",
                  "用已算像素补交" in log1.read_text(errors="replace")
                  and "排空完成" in log1.read_text(errors="replace"))

        pub = wait_published(client, api, jid)
        rep.check("D：转交给 w2 的待算行带照常算完并发布",
                  bool(pub["job"]["published_at"]), f"耗时 {pub['job']['duration_s']}s")
        verify_pixels_and_ledger(client, api, jid, rep, tag=jid)
    finally:
        for p in (p1, p2):
            if p.poll() is None:
                p.terminate()


def scenario_e_ack_loss(client: httpx.Client, api: str, rep: Report) -> None:
    print("\n=== 场景 E：回执丢失（服务端已处理），幂等重试只计一次完成 ===", flush=True)
    jid = f"fault-e-{int(time.time())}"
    make_job(client, api, jid)
    p1, log1 = spawn_worker("c-w1", jid, api, f"{jid}-w1.log",
                            {"TERRAIN_FAULT_RESULT_ACK_LOSS_N": "2"})
    try:
        wait_until(lambda: any(w["id"] == "c-w1" for w in state_of(client, api, jid)["workers"]),
                   label="w1 上线")
        pub = wait_published(client, api, jid)
        rep.check("E：回执丢失重试后全图发布", bool(pub["job"]["published_at"]))
        verify_pixels_and_ledger(client, api, jid, rep, tag=jid)
        events = client.get(f"{api}/api/jobs/{jid}/events").json()["events"]
        dup = [e for e in events if e["kind"] == "band_result_duplicate"]
        rep.check("E：事件流记录幂等重复回传 band_result_duplicate",
                  len(dup) >= 1, f"duplicate 事件 {len(dup)} 条")
        rep.check("E：工作器日志记录回执丢失后的幂等确认",
                  "幂等确认" in log1.read_text(errors="replace")
                  or "经核对确认已交付" in log1.read_text(errors="replace"))
    finally:
        if p1.poll() is None:
            p1.terminate()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://127.0.0.1:8011")
    ap.add_argument("--port", type=int, default=8011)
    ap.add_argument("--keep-server", action="store_true")
    args = ap.parse_args()
    api = args.api.rstrip("/")
    rep = Report()

    server = start_server(args.port)
    try:
        try:
            wait_until(lambda: httpx.get(f"{api}/api/health", timeout=2).status_code == 200,
                       timeout=30, label="测试服务上线")
        except Exception as exc:
            print(f"测试服务启动失败: {exc}", flush=True)
            return 2
        print(f"测试服务已上线 {api}", flush=True)
        with httpx.Client(base_url=api, timeout=60.0, trust_env=False) as client:
            scenario_c_send_fail(client, api, rep)
            scenario_d_drain_disconnect(client, api, rep)
            scenario_e_ack_loss(client, api, rep)
    finally:
        if not args.keep_server:
            server.send_signal(signal.SIGTERM)
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()

    summary = rep.summary()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = ART / f"result-fault-{stamp}.json"
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    (ART / "latest-fault.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\n===== 回传故障核对：{summary['passed']} passed / {summary['failed']} failed =====",
          flush=True)
    print(f"报告写入 {out}", flush=True)
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
