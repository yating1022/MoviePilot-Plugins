"""GDriveTree 监控状态有界日志的纯逻辑测试。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from _plugin_loader import load_module


@pytest.fixture(scope="module")
def telemetry() -> Any:
    """加载 telemetry 模块。"""
    return load_module("telemetry")


def test_empty_status_is_stable(telemetry: Any) -> None:
    """空状态字段固定。"""
    assert telemetry.parse_ingest_status(None) == telemetry.empty_ingest_status()
    assert telemetry.parse_strm_status({}) == telemetry.empty_strm_status()
    assert telemetry.parse_scheduler_status(None) == telemetry.empty_scheduler_status()


def test_ingest_events_trim_to_latest(telemetry: Any) -> None:
    """事件只保留最新 20 条，最新在前。"""
    status: Any = None
    for index in range(1, 26):
        status = telemetry.append_ingest_event(
            status,
            trigger="manual",
            mode="incremental",
            kind="refresh",
            added=index,
            time_text=f"2026-12-11 10:00:{index:02d}",
        )
    parsed = telemetry.parse_ingest_status(status)
    assert len(parsed["events"]) == telemetry.MAX_EVENTS
    assert parsed["events"][0]["added"] == 25
    assert parsed["events"][-1]["added"] == 6


def test_no_op_events_are_filtered(telemetry: Any) -> None:
    """0 新增/0 更新/0 删除的空事件不进入最新入树。"""
    status = telemetry.append_ingest_event(
        None,
        trigger="changes",
        mode="changes",
        kind="changes",
    )
    assert telemetry.parse_ingest_status(status)["events"] == []


def test_recent_nodes_trim_and_order(telemetry: Any) -> None:
    """最近节点单事件限 50 条、总量限 100 条，最新在前。"""
    status: Any = None
    for batch in range(3):
        nodes = [
            {
                "path": f"/Movies/{batch}-{index}.mkv",
                "file_id": f"f{batch}-{index}",
                "is_dir": False,
                "size": index,
            }
            for index in range(60)
        ]
        status = telemetry.append_recent_nodes(
            status,
            nodes,
            trigger="changes",
            mode="changes",
            detail="Kafka",
            time_text=f"2026-12-11 10:00:0{batch}",
        )
    parsed = telemetry.parse_ingest_status(status)
    assert len(parsed["recent_nodes"]) == telemetry.MAX_RECENT_NODES
    assert parsed["recent_nodes"][0]["path"] == "/Movies/2-0.mkv"
    assert parsed["recent_nodes"][0]["trigger_label"] == "Kafka 变更"
    assert parsed["recent_nodes"][0]["mode_label"] == "变更增量"
    assert parsed["recent_nodes"][0]["action_label"] == "新增"


def test_trigger_and_mode_labels(telemetry: Any) -> None:
    """触发来源与方式标签覆盖所有枚举。"""
    assert telemetry.trigger_label("manual") == "手动刷新"
    assert telemetry.trigger_label("scheduler") == "定时刷新"
    assert telemetry.trigger_label("fallback") == "增量回退全量"
    assert telemetry.trigger_label("changes") == "Kafka 变更"
    assert telemetry.trigger_label("archive") == "归档入树"
    assert telemetry.trigger_label("clear") == "清空数据"
    assert telemetry.mode_label("incremental") == "全量扫描 · 增量写库"
    assert telemetry.mode_label("replace") == "全量扫描 · 重建写库"


def test_scheduler_next_run_uses_latest_base(telemetry: Any) -> None:
    """预计下次触发取上次触发与服务注册时间的较大值。"""
    next_run = telemetry.estimate_next_run(
        "2026-12-11 10:00:00",
        datetime(2026, 12, 11, 11, 0, 0),
        3600,
    )
    assert next_run == "2026-12-11 12:00:00"
    assert telemetry.estimate_next_run("", "", 0) == ""


def test_scheduler_stale_detection(telemetry: Any) -> None:
    """超过预计触发 + 宽限期才算疑似失效。"""
    now = datetime(2026, 12, 11, 12, 30, 0)
    assert telemetry.is_scheduler_stale(
        "2026-12-11 10:00:00", None, 3600, now=now,
    )
    assert not telemetry.is_scheduler_stale(
        "2026-12-11 12:00:00", None, 3600, now=now,
    )
    assert not telemetry.is_scheduler_stale(
        "2026-12-11 10:00:00", None, 3600, now=now, running=True,
    )
    assert not telemetry.is_scheduler_stale(
        "2026-12-11 10:00:00", None, 3600, now=now, enabled=False,
    )


def test_scheduler_run_merges(telemetry: Any) -> None:
    """调度记录累计次数并保留注册时间。"""
    status = telemetry.merge_scheduler_run(
        None,
        result="started",
        time_text="2026-12-11 11:00:00",
        registered_at="2026-12-11 10:00:00",
    )
    status = telemetry.merge_scheduler_run(
        status,
        result="busy",
        time_text="2026-12-11 12:00:00",
    )
    parsed = telemetry.parse_scheduler_status(status)
    assert parsed["run_count"] == 2
    assert parsed["last_result"] == "busy"
    assert parsed["registered_at"] == "2026-12-11 10:00:00"


def test_strm_status_full_signal(telemetry: Any) -> None:
    """全量信号不携带逐条样例。"""
    class _Change:
        kind = "refresh"
        added = ()
        updated = ()
        removed = ()
        full = True
        node_count = 88

    status = telemetry.build_strm_status(
        _Change(), target="GDriveStrm", ok=True, time_text="2026-12-11 10:00:00",
    )
    assert status["full"] is True
    assert status["node_count"] == 88
    assert status["sample"] == []


def test_strm_status_with_samples(telemetry: Any) -> None:
    """普通变更携带最多 10 条样例路径。"""
    class _Change:
        kind = "changes"
        added = tuple(
            {"path": f"/Movies/{index}.mkv"} for index in range(20)
        )
        updated = ()
        removed = ()
        full = False
        node_count = 20

    status = telemetry.build_strm_status(
        _Change(), target="GDriveStrm", ok=True,
    )
    assert len(status["sample"]) == telemetry.MAX_STRM_SAMPLE
    assert status["added"] == 20
