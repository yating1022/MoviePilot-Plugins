"""GDriveTree 仪表盘组件树的结构测试。"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from _plugin_loader import load_module


@pytest.fixture(scope="module")
def dashboard() -> Any:
    """加载 dashboard 模块。"""
    return load_module("dashboard")


def _snapshot(**overrides: Any) -> Dict[str, Any]:
    """构造一份可渲染的页面快照。"""
    base: Dict[str, Any] = {
        "enabled": True,
        "source": {
            "configured": True,
            "detail": "根目录 root",
            "plugin_id": "GDriveStorage",
        },
        "meta": {
            "status": "success",
            "last_success_at": "2026-12-11 10:00:00",
            "node_count": 3,
            "dir_count": 2,
            "file_count": 1,
            "total_size": 1024,
            "total_size_text": "1.0KB",
            "max_depth": 2,
            "page_count": 1,
            "duration_seconds": 1.2,
            "error": "",
        },
        "scheduler": {
            "enabled": True,
            "interval_hours": 6,
            "status": {
                "last_attempt_at": "2026-12-11 10:00:00",
                "last_result": "started",
                "last_error": "",
                "run_count": 2,
            },
            "next_run_at": "2026-12-11 16:00:00",
            "stale": False,
        },
        "strm": {
            "enabled": True,
            "target": "GDriveStrm",
            "status": {
                "time": "2026-12-11 10:00:01",
                "ok": True,
                "kind": "refresh",
                "added": 1,
                "updated": 0,
                "removed": 0,
                "full": False,
                "node_count": 1,
                "sample": ["/Movies/a.mkv"],
                "error": "",
            },
        },
        "webhook": {
            "enabled": True,
            "expiration_seconds": 86400,
            "renew_before_seconds": 3600,
            "check_interval_seconds": 300,
            "state": {
                "channel_id": "channel-1234567890",
                "expires_at": "2026-12-12 10:00:00",
                "remaining_seconds": 7200,
                "page_token_present": True,
                "has_channel": True,
                "last_error": "",
            },
        },
        "kafka": {
            "enabled": True,
            "topic": "changes",
            "status": {
                "connected": True,
                "backend": "kafka-python",
                "processed": 4,
                "skipped": 1,
                "last_message_at": "2026-12-11 10:00:00",
                "last_trigger_at": "2026-12-11 10:00:05",
                "last_error": "",
            },
            "config_error": "",
            "runtime_alive": True,
        },
        "changes": {
            "status": {
                "page_token": "token",
                "last_sync_at": "2026-12-11 10:00:05",
                "last_change_count": 2,
                "last_added": 1,
                "last_updated": 0,
                "last_removed": 0,
                "last_skip_counts": {"outside_root": 2, "unchanged": 1},
                "last_error": "",
            },
        },
        "archive": {
            "enabled": True,
            "interval_minutes": 5,
            "counts": {"done": 3, "failed": 1, "pending": 0},
            "last_scan": {
                "time": "2026-12-11 10:00:00",
                "scanned": 4,
                "processed": 3,
                "failed": 1,
                "error": "",
            },
        },
        "ingest": {
            "events": [{
                "time": "2026-12-11 10:00:01",
                "trigger": "manual",
                "trigger_label": "手动刷新",
                "mode": "incremental",
                "mode_label": "全量扫描 · 增量写库",
                "kind": "refresh",
                "added": 1,
                "updated": 0,
                "removed": 0,
                "full": False,
                "node_count": 1,
                "duration_seconds": 1.2,
                "detail": "详情页点击「立即刷新」",
                "error": "",
            }],
            "recent_nodes": [{
                "time": "2026-12-11 10:00:01",
                "path": "/Movies/a.mkv",
                "file_id": "f1",
                "is_dir": False,
                "size": 1024,
                "action": "added",
                "action_label": "新增",
                "trigger": "manual",
                "trigger_label": "手动刷新",
                "mode": "incremental",
                "mode_label": "全量扫描 · 增量写库",
                "detail": "详情页点击「立即刷新」",
            }],
        },
        "actions": {"archive": True, "webhook": True},
    }
    base.update(overrides)
    return base


def _components(node: Any, out: List[str]) -> None:
    """递归收集组件名。"""
    if isinstance(node, dict):
        name = node.get("component")
        if isinstance(name, str):
            out.append(name)
        for item in node.get("content") or []:
            _components(item, out)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _components(item, out)


def _texts(node: Any, out: List[str]) -> None:
    """递归收集文本。"""
    if isinstance(node, dict):
        text = node.get("text")
        if isinstance(text, str):
            out.append(text)
        for item in node.get("content") or []:
            _texts(item, out)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _texts(item, out)


def _render(dashboard: Any, snapshot: Dict[str, Any]) -> List[dict]:
    """渲染并返回组件树。"""
    return dashboard.build_dashboard(snapshot, "plugin/GDriveTree")


def test_dashboard_has_all_cards_and_latest_ingest(dashboard: Any) -> None:
    """正常快照渲染六个监控卡片和最新入树，不使用常驻 VAlert。"""
    tree = _render(dashboard, _snapshot())
    components: List[str] = []
    texts: List[str] = []
    _components(tree, components)
    _texts(tree, texts)
    joined = " ".join(texts)
    assert "VAlert" not in components
    assert "VRow" in components
    assert "VChip" in components
    assert "VTable" in components
    for title in (
        "定时刷新", "STRM 通知", "Webhook", "Kafka",
        "增量同步", "归档增量", "目录树快照",
    ):
        assert title in joined
    assert "最新入树" in joined
    assert "/Movies/a.mkv" in joined


def test_buttons_use_plugin_api_prefix(dashboard: Any) -> None:
    """所有按钮都调用插件 API。"""
    tree = _render(dashboard, _snapshot())
    apis: List[str] = []

    def collect(node: Any) -> None:
        if isinstance(node, dict):
            click = ((node.get("events") or {}).get("click") or {})
            if click.get("api"):
                apis.append(str(click["api"]))
            for item in node.get("content") or []:
                collect(item)
        elif isinstance(node, (list, tuple)):
            for item in node:
                collect(item)

    collect(tree)
    assert apis
    assert all(api.startswith("plugin/GDriveTree") for api in apis)
    assert "plugin/GDriveTree/refresh" in apis
    assert "plugin/GDriveTree/status" in apis


def test_stale_scheduler_is_flagged(dashboard: Any) -> None:
    """超期调度显示疑似未生效。"""
    snapshot = _snapshot()
    snapshot["scheduler"]["stale"] = True
    texts: List[str] = []
    _texts(_render(dashboard, snapshot), texts)
    joined = " ".join(texts)
    assert "疑似未生效" in joined
    assert "已超过预计触发时间" in joined


def test_expired_webhook_is_flagged(dashboard: Any) -> None:
    """Webhook 过期显示错误状态。"""
    snapshot = _snapshot()
    snapshot["webhook"]["state"]["remaining_seconds"] = -1
    texts: List[str] = []
    _texts(_render(dashboard, snapshot), texts)
    assert "已过期" in " ".join(texts)


def test_empty_ingest_shows_empty_state(dashboard: Any) -> None:
    """无入树记录时显示空状态。"""
    snapshot = _snapshot(ingest={"events": [], "recent_nodes": []})
    texts: List[str] = []
    _texts(_render(dashboard, snapshot), texts)
    joined = " ".join(texts)
    assert "暂无入树事件" in joined
    assert "目录树暂无节点" in joined


def test_changes_card_shows_skip_reasons(dashboard: Any) -> None:
    """增量同步卡片显示本次应用与跳过原因。"""
    texts: List[str] = []
    _texts(_render(dashboard, _snapshot()), texts)
    joined = " ".join(texts)
    assert "本次应用" in joined
    assert "新增 1 · 更新 0 · 删除 0" in joined
    assert "不在树根范围 2" in joined
    assert "字段未变化 1" in joined


def test_full_strm_signal_has_no_sample(dashboard: Any) -> None:
    """全量 STRM 信号显示无逐条明细。"""
    snapshot = _snapshot()
    status = snapshot["strm"]["status"]
    status.update({"full": True, "node_count": 88, "sample": []})
    texts: List[str] = []
    _texts(_render(dashboard, snapshot), texts)
    assert "全量信号 · 88 个节点（无逐条明细）" in " ".join(texts)
