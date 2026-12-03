"""回传可靠性单元测试：协调器幂等、只计一次完成、成图只发布一次、排空兜底。

直接驱动 :class:`terrain.state.Coordinator` 状态机，不依赖网络。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from terrain.slope import compute_band_gray  # noqa: E402
from terrain.state import (  # noqa: E402
    BandConflict,
    CLAIMED,
    Coordinator,
    DONE,
    JobConfig,
    RUNNING,
    W_BUSY,
    W_DRAINING,
)


def _make_coordinator(tmp_path: Path, rows: int = 32, band_rows: int = 8) -> Coordinator:
    coord = Coordinator(tmp_path)
    coord.create_job(
        "j",
        JobConfig(rows=rows, cols=16, band_rows=band_rows, default_delay_ms=0),
        initial_worker="w1",
    )
    coord.register_worker("w1", "j")
    coord.register_worker("w2", "j")
    return coord


def _claim(coord: Coordinator, worker: str):
    a = coord.claim_next(worker, "j")
    assert a["band"] is not None
    return a["band"]


def _band_bytes(coord: Coordinator, idx: int) -> bytes:
    job = coord.get_job("j")
    b = job.bands[idx]
    arr = compute_band_gray(job.elev, b.row_start, b.row_end,
                            cell_size_m=job.cfg.cell_size_m, vmax_deg=job.cfg.vmax_deg)
    return arr.tobytes()


def test_duplicate_result_is_idempotent_and_publishes_once(tmp_path):
    coord = _make_coordinator(tmp_path)
    job = coord.get_job("j")
    n = len(job.bands)

    done_events = []
    for idx in range(n):
        band = _claim(coord, "w1")
        assert band["index"] == idx
        raw = _band_bytes(coord, idx)
        r1 = coord.submit_result("j", idx, "w1", raw)
        assert r1["accepted"] is True and r1["duplicate"] is False
        # 模拟“结果已收下、回执丢失”：同一份字节立即重试。
        r2 = coord.submit_result("j", idx, "w1", raw)
        assert r2["accepted"] is True and r2["duplicate"] is True
        done_events[:] = [e for e in job.events if e["kind"] == "band_done"]

    # 每个行带恰好一次 band_done；重复回传单独记为 band_result_duplicate。
    assert len([e for e in job.events if e["kind"] == "band_done"]) == n
    assert len([e for e in job.events if e["kind"] == "band_result_duplicate"]) == n
    assert len([e for e in job.events if e["kind"] == "job_published"]) == 1
    published_at = job.published_at
    assert published_at is not None and job.gray_png is not None

    # 发布后再重复提交任何行带，也不会二次发布。
    coord.submit_result("j", 0, "w1", _band_bytes(coord, 0))
    assert job.published_at == published_at
    assert len([e for e in job.events if e["kind"] == "job_published"]) == 1


def test_same_band_different_bytes_rejected(tmp_path):
    coord = _make_coordinator(tmp_path)
    idx = _claim(coord, "w1")["index"]
    raw = _band_bytes(coord, idx)
    coord.submit_result("j", idx, "w1", raw)
    # 同长度但不同内容：必须拒绝，防止错拼。
    other = bytes((b + 1) & 0xFF for b in raw)
    with pytest.raises(BandConflict):
        coord.submit_result("j", idx, "w1", other)


def test_non_owner_cannot_submit(tmp_path):
    coord = _make_coordinator(tmp_path)
    idx = _claim(coord, "w1")["index"]
    raw = _band_bytes(coord, idx)
    with pytest.raises(BandConflict):
        coord.submit_result("j", idx, "w2", raw)
    # 原 owner 仍可正常提交。
    r = coord.submit_result("j", idx, "w1", raw)
    assert r["accepted"] is True


def test_get_band_result_allows_ack_reconciliation(tmp_path):
    coord = _make_coordinator(tmp_path)
    idx = _claim(coord, "w1")["index"]
    raw = _band_bytes(coord, idx)
    # 未完成时不可取。
    with pytest.raises(BandConflict):
        coord.get_band_result("j", idx)
    coord.submit_result("j", idx, "w1", raw)
    assert coord.get_band_result("j", idx) == raw


def test_drain_transfers_claimed_bands_and_running_band_still_deliverable(tmp_path):
    coord = _make_coordinator(tmp_path, rows=40, band_rows=8)  # 5 个行带
    # w1 开算 #0；w2 在线待命。
    first = _claim(coord, "w1")
    assert first["index"] == 0
    w1 = coord.workers["w1"]
    assert w1.status == W_BUSY

    drain = coord.request_drain("w1")
    # claimed 行带 #1..#4 立即转给 w2，running 的 #0 留给 w1 补交。
    assert drain["target"] == "w2"
    assert sorted(drain["transferred"]) == [1, 2, 3, 4]
    job = coord.get_job("j")
    assert all(job.bands[i].owner == "w2" for i in (1, 2, 3, 4))
    assert job.bands[0].owner == "w1" and job.bands[0].state == RUNNING

    # 手头行带未交付前，协调器拒绝 drained 上报（防御性兜底）。
    with pytest.raises(BandConflict):
        coord.report_drained("w1")

    # w1 补交手头行带后才允许 drained；w2 把转来的行带照常算完。
    coord.submit_result("j", 0, "w1", _band_bytes(coord, 0))
    coord.report_drained("w1")
    for idx in range(1, 5):
        _claim(coord, "w2")
        coord.submit_result("j", idx, "w2", _band_bytes(coord, idx))

    assert all(b.state == DONE for b in job.bands)
    assert job.published_at is not None
    assert len([e for e in job.events if e["kind"] == "job_published"]) == 1


def test_drain_accepted_is_idempotent(tmp_path):
    coord = _make_coordinator(tmp_path)
    _claim(coord, "w1")
    first = coord.request_drain("w1")
    second = coord.request_drain("w1")
    assert first["accepted"] is True
    assert second["idempotent"] is True and second["target"] == "w2"
    assert coord.workers["w1"].status == W_DRAINING


def test_bad_length_rejected_and_band_stays_running(tmp_path):
    coord = _make_coordinator(tmp_path)
    idx = _claim(coord, "w1")["index"]
    with pytest.raises(ValueError):
        coord.submit_result("j", idx, "w1", b"\x00\x01")
    job = coord.get_job("j")
    assert job.bands[idx].state == RUNNING  # 未被错误置为 done，可继续补交
