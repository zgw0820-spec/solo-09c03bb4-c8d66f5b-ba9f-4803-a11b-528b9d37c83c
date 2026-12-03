"""测试用故障注入：模拟工作器回传链路上的断线/回执丢失。

仅由环境变量驱动、默认全部关闭，生产路径（不设环境变量）零行为变化：

``TERRAIN_FAULT_RESULT_FAIL_N``
    工作器前 N 次 **结果回传** 在请求发出前直接抛连接错误
    （模拟“回传时短暂断线、协调器从未收到”）。工作器必须用本地保留的
    已算像素不断补交，直到协调器确认。

``TERRAIN_FAULT_RESULT_ACK_LOSS_N``
    工作器前 N 次结果回传 **请求正常送达、协调器正常处理**，但客户端在
    读到响应前抛协议错误（模拟“结果已收下但回执丢了”）。工作器重试时
    协调器必须走幂等路径：同一行带只计一次完成、成图只发布一次。

``TERRAIN_FAULT_PROGRESS_FAIL_N``
    前 N 次逐行进度上报抛连接错误（进度中断不得影响最终结果回传）。
"""
from __future__ import annotations

import os

import httpx


def _env_int(name: str) -> int:
    try:
        return max(0, int(os.environ.get(name, "0")))
    except ValueError:
        return 0


_RESULT_FAIL_N = _env_int("TERRAIN_FAULT_RESULT_FAIL_N")
_ACK_LOSS_N = _env_int("TERRAIN_FAULT_RESULT_ACK_LOSS_N")
_PROGRESS_FAIL_N = _env_int("TERRAIN_FAULT_PROGRESS_FAIL_N")

_calls = {"result_send": 0, "result_ack": 0, "progress": 0}


def reset_faults() -> None:
    """单元测试辅助：清零调用计数。"""
    for key in _calls:
        _calls[key] = 0


def fault_before_result_send() -> None:
    """结果 POST 发出前调用：命中则模拟请求未达协调器的断线。"""
    _calls["result_send"] += 1
    if _calls["result_send"] <= _RESULT_FAIL_N:
        raise httpx.ConnectError(
            "[fault] 模拟结果回传断线：请求未到达协调器，需用本地像素补交"
        )


def fault_after_result_sent() -> None:
    """结果 POST 已送达、响应返回前调用：命中则模拟回执丢失。"""
    _calls["result_ack"] += 1
    if _calls["result_ack"] <= _ACK_LOSS_N:
        raise httpx.RemoteProtocolError(
            "[fault] 模拟回执丢失：协调器可能已收下结果，需幂等重试确认"
        )


def fault_before_progress_send() -> None:
    _calls["progress"] += 1
    if _calls["progress"] <= _PROGRESS_FAIL_N:
        raise httpx.ConnectError("[fault] 模拟逐行进度上报断线")
