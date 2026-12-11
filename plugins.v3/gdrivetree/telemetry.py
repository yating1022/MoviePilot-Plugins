"""GDriveTree 监控状态的有界日志与时间估算（纯逻辑）。

本模块不依赖 MoviePilot 宿主，也不访问数据库或网络，便于单元测试。
所有状态都以可 JSON 序列化的字典保存到插件 data。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

# 插件 data 键
INGEST_STATUS_KEY = "ingest_status"
STRM_STATUS_KEY = "strm_status"
SCHEDULER_STATUS_KEY = "scheduler_status"

# 有界上限，避免插件 data 随运行时间无限增长
MAX_EVENTS = 20
MAX_RECENT_NODES = 100
MAX_SAMPLE_PER_EVENT = 50
MAX_STRM_SAMPLE = 10

# 文本截断
MAX_PATH_LEN = 1024
MAX_DETAIL_LEN = 512
MAX_ERROR_LEN = 500
MAX_FILE_ID_LEN = 128
MAX_KIND_LEN = 64

TRIGGER_LABELS: Dict[str, str] = {
    "manual": "手动刷新",
    "scheduler": "定时刷新",
    "fallback": "增量回退全量",
    "changes": "Kafka 变更",
    "archive": "归档入树",
    "clear": "清空数据",
}

MODE_LABELS: Dict[str, str] = {
    "incremental": "全量扫描 · 增量写库",
    "replace": "全量扫描 · 重建写库",
    "changes": "变更增量",
    "archive": "归档补录",
    "clear": "清空",
}

ACTION_LABELS: Dict[str, str] = {
    "added": "新增",
    "updated": "更新",
    "removed": "删除",
    "existing": "已在树中",
}

SKIP_REASON_LABELS: Dict[str, str] = {
    "non_file": "非文件变更",
    "no_file": "缺少文件元数据",
    "no_id": "缺少文件 ID",
    "outside_root": "不在树根范围",
    "not_in_tree": "不在目录树中",
    "unchanged": "字段未变化",
    "invalid_node": "无效节点",
    "invalid_payload": "无效载荷",
}

SCHEDULER_RESULT_LABELS: Dict[str, str] = {
    "started": "已启动",
    "busy": "正在运行",
    "error": "异常",
}

DEFAULT_TRIGGER = "manual"
DEFAULT_MODE = "incremental"
DEFAULT_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def now_text() -> str:
    """返回当前本地时间文本。"""
    return datetime.now().strftime(DEFAULT_TIME_FORMAT)


def trigger_label(trigger: Any) -> str:
    """返回触发来源的中文标签。"""
    value = str(trigger or DEFAULT_TRIGGER)
    return TRIGGER_LABELS.get(value, value)


def mode_label(mode: Any) -> str:
    """返回入树方式的中文标签。"""
    value = str(mode or DEFAULT_MODE)
    return MODE_LABELS.get(value, value)


def action_label(action: Any) -> str:
    """返回节点动作的中文标签。"""
    value = str(action or "added")
    return ACTION_LABELS.get(value, value)


def skip_reason_label(reason: Any) -> str:
    """返回变更跳过原因的中文标签。"""
    value = str(reason or "")
    return SKIP_REASON_LABELS.get(value, value or "-")


def scheduler_result_label(result: Any) -> str:
    """返回调度结果的中文标签。"""
    value = str(result or "")
    return SCHEDULER_RESULT_LABELS.get(value, value or "-")


def _text(value: Any, limit: int) -> str:
    """把任意值转为截断后的文本。"""
    return str(value or "")[:limit]


def _int(value: Any) -> int:
    """把任意值转为非负整数。"""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _float(value: Any) -> float:
    """把任意值转为非负浮点数。"""
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def _parse_time(value: Any) -> Optional[datetime]:
    """解析 datetime 或常见时间文本；失败返回 None。"""
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    for candidate in (text, text.replace("T", " ")):
        try:
            parsed = datetime.fromisoformat(candidate)
            return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
        except ValueError:
            continue
    for fmt in (DEFAULT_TIME_FORMAT, "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _format_time(value: Optional[datetime]) -> str:
    """把 datetime 格式化为本地时间文本。"""
    return value.strftime(DEFAULT_TIME_FORMAT) if value else ""


# ----------------------------------------------------------------------
# 入树日志
# ----------------------------------------------------------------------
def empty_ingest_status() -> Dict[str, Any]:
    """返回空的入树日志状态。"""
    return {"events": [], "recent_nodes": [], "updated_at": ""}


def _normalize_event(raw: Any) -> Optional[Dict[str, Any]]:
    """归一化单条入树事件。"""
    if not isinstance(raw, dict):
        return None
    trigger = str(raw.get("trigger") or DEFAULT_TRIGGER)
    mode = str(raw.get("mode") or DEFAULT_MODE)
    return {
        "time": _text(raw.get("time"), 32),
        "trigger": trigger,
        "trigger_label": trigger_label(trigger),
        "mode": mode,
        "mode_label": mode_label(mode),
        "kind": _text(raw.get("kind"), MAX_KIND_LEN),
        "added": _int(raw.get("added")),
        "updated": _int(raw.get("updated")),
        "removed": _int(raw.get("removed")),
        "full": bool(raw.get("full")),
        "node_count": _int(raw.get("node_count")),
        "duration_seconds": _float(raw.get("duration_seconds")),
        "detail": _text(raw.get("detail"), MAX_DETAIL_LEN),
        "error": _text(raw.get("error"), MAX_ERROR_LEN),
    }


def _normalize_recent_node(raw: Any) -> Optional[Dict[str, Any]]:
    """归一化最近变更节点。"""
    if not isinstance(raw, dict):
        return None
    trigger = str(raw.get("trigger") or DEFAULT_TRIGGER)
    mode = str(raw.get("mode") or DEFAULT_MODE)
    action = str(raw.get("action") or "added")
    path = _text(raw.get("path"), MAX_PATH_LEN)
    file_id = _text(raw.get("file_id"), MAX_FILE_ID_LEN)
    if not path and not file_id:
        return None
    return {
        "time": _text(raw.get("time"), 32),
        "path": path,
        "file_id": file_id,
        "is_dir": bool(raw.get("is_dir")),
        "size": _int(raw.get("size")),
        "action": action,
        "action_label": action_label(action),
        "trigger": trigger,
        "trigger_label": trigger_label(trigger),
        "mode": mode,
        "mode_label": mode_label(mode),
        "detail": _text(raw.get("detail"), MAX_DETAIL_LEN),
    }


def parse_ingest_status(raw: Any) -> Dict[str, Any]:
    """
    归一化插件 data 中的入树日志。

    只保留实际发生新增/更新/删除的事件；空通知与失败事件不进入
    「最新入树」，避免页面被 0 变更记录占满。

    :param raw: ``get_data(INGEST_STATUS_KEY)`` 返回值
    :return: 带默认值的入树日志
    """
    if not isinstance(raw, dict):
        return empty_ingest_status()
    events: List[Dict[str, Any]] = []
    for item in raw.get("events") or []:
        event = _normalize_event(item)
        if event is None:
            continue
        if not event["full"] and (
            event["added"] + event["updated"] + event["removed"] == 0
        ):
            # 历史数据里可能存过 0 变更的空通知，读取时过滤。
            continue
        events.append(event)
        if len(events) >= MAX_EVENTS:
            break
    raw_recent = raw.get("recent_nodes")
    legacy = not isinstance(raw_recent, list)
    if legacy:
        raw_recent = raw.get("recent_added") or []
    recent: List[Dict[str, Any]] = []
    for item in raw_recent:
        if legacy and isinstance(item, dict):
            item = {**item, "action": "added"}
        node = _normalize_recent_node(item)
        if node is not None:
            recent.append(node)
        if len(recent) >= MAX_RECENT_NODES:
            break
    return {
        "events": events,
        "recent_nodes": recent,
        "updated_at": _text(raw.get("updated_at"), 32),
    }


def build_ingest_event(
    *,
    trigger: str,
    mode: str,
    kind: str,
    added: int = 0,
    updated: int = 0,
    removed: int = 0,
    full: bool = False,
    node_count: int = 0,
    duration_seconds: float = 0.0,
    detail: str = "",
    error: str = "",
    time_text: str = "",
) -> Dict[str, Any]:
    """构造一条入树事件。"""
    event = _normalize_event({
        "time": time_text or now_text(),
        "trigger": trigger,
        "mode": mode,
        "kind": kind,
        "added": added,
        "updated": updated,
        "removed": removed,
        "full": full,
        "node_count": node_count,
        "duration_seconds": duration_seconds,
        "detail": detail,
        "error": error,
    })
    assert event is not None
    return event


def append_ingest_event(
    status: Any,
    *,
    trigger: str,
    mode: str,
    kind: str,
    added: int = 0,
    updated: int = 0,
    removed: int = 0,
    full: bool = False,
    node_count: int = 0,
    duration_seconds: float = 0.0,
    detail: str = "",
    error: str = "",
    time_text: str = "",
) -> Dict[str, Any]:
    """
    追加一条入树事件，保留最新 ``MAX_EVENTS`` 条。

    :param status: 原状态（可传 None）
    :return: 新状态
    """
    current = parse_ingest_status(status)
    event = build_ingest_event(
        trigger=trigger,
        mode=mode,
        kind=kind,
        added=added,
        updated=updated,
        removed=removed,
        full=full,
        node_count=node_count,
        duration_seconds=duration_seconds,
        detail=detail,
        error=error,
        time_text=time_text,
    )
    return {
        "events": [event] + current["events"][: MAX_EVENTS - 1],
        "recent_nodes": current["recent_nodes"],
        "updated_at": event["time"],
    }


def _node_sample(node: Any) -> Optional[Dict[str, Any]]:
    """把 TreeNodeData、事件载荷字典或 (file_id, path) 转为最近节点记录。"""
    if isinstance(node, dict):
        path = node.get("path")
        file_id = node.get("file_id")
        is_dir = node.get("is_dir")
        size = node.get("size")
    elif isinstance(node, (tuple, list)) and len(node) == 2:
        file_id, path = node
        is_dir = False
        size = 0
    else:
        path = getattr(node, "path", "")
        file_id = getattr(node, "file_id", "")
        is_dir = getattr(node, "is_dir", False)
        size = getattr(node, "size", 0)
    path_text = _text(path, MAX_PATH_LEN)
    file_id_text = _text(file_id, MAX_FILE_ID_LEN)
    if not path_text and not file_id_text:
        return None
    return {
        "path": path_text,
        "file_id": file_id_text,
        "is_dir": bool(is_dir),
        "size": _int(size),
    }


def append_recent_entries(
    status: Any,
    entries: Iterable[Any],
    *,
    trigger: str,
    mode: str,
    detail: str = "",
    time_text: str = "",
    limit: int = MAX_SAMPLE_PER_EVENT,
) -> Dict[str, Any]:
    """
    追加最近变更节点。

    :param entries: ``(action, node)`` 序列；action 为 added/updated/removed
    :param limit: 本次最多追加条数
    :return: 新状态
    """
    current = parse_ingest_status(status)
    stamp = time_text or now_text()
    new_items: List[Dict[str, Any]] = []
    cap = max(0, min(int(limit or 0), MAX_SAMPLE_PER_EVENT))
    for entry in entries:
        if len(new_items) >= cap:
            break
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            continue
        action, node = entry
        sample = _node_sample(node)
        if sample is None:
            continue
        action_value = str(action or "added")
        sample.update({
            "time": stamp,
            "action": action_value,
            "action_label": action_label(action_value),
            "trigger": str(trigger or DEFAULT_TRIGGER),
            "trigger_label": trigger_label(trigger),
            "mode": str(mode or DEFAULT_MODE),
            "mode_label": mode_label(mode),
            "detail": _text(detail, MAX_DETAIL_LEN),
        })
        new_items.append(sample)
    if not new_items:
        return current
    return {
        "events": current["events"],
        "recent_nodes": (new_items + current["recent_nodes"])[:MAX_RECENT_NODES],
        "updated_at": stamp,
    }


def append_recent_nodes(
    status: Any,
    nodes: Iterable[Any],
    *,
    trigger: str,
    mode: str,
    action: str = "added",
    detail: str = "",
    time_text: str = "",
    limit: int = MAX_SAMPLE_PER_EVENT,
) -> Dict[str, Any]:
    """
    追加同一种动作的最近变更节点。

    :param status: 原状态（可传 None）
    :param nodes: TreeNodeData、事件载荷字典或 ``(file_id, path)`` 元组
    :return: 新状态
    """
    entries = [(action, node) for node in nodes]
    return append_recent_entries(
        status,
        entries,
        trigger=trigger,
        mode=mode,
        detail=detail,
        time_text=time_text,
        limit=limit,
    )


# ----------------------------------------------------------------------
# STRM 通知状态
# ----------------------------------------------------------------------
def empty_strm_status() -> Dict[str, Any]:
    """返回空的 STRM 通知状态。"""
    return {
        "time": "",
        "ok": False,
        "target": "",
        "kind": "",
        "added": 0,
        "updated": 0,
        "removed": 0,
        "full": False,
        "node_count": 0,
        "sample": [],
        "error": "",
    }


def parse_strm_status(raw: Any) -> Dict[str, Any]:
    """归一化 STRM 通知状态。"""
    state = empty_strm_status()
    if not isinstance(raw, dict):
        return state
    sample: List[str] = []
    for item in raw.get("sample") or []:
        text = _text(item, MAX_PATH_LEN)
        if text:
            sample.append(text)
        if len(sample) >= MAX_STRM_SAMPLE:
            break
    return {
        "time": _text(raw.get("time"), 32),
        "ok": bool(raw.get("ok")),
        "target": _text(raw.get("target"), MAX_KIND_LEN),
        "kind": _text(raw.get("kind"), MAX_KIND_LEN),
        "added": _int(raw.get("added")),
        "updated": _int(raw.get("updated")),
        "removed": _int(raw.get("removed")),
        "full": bool(raw.get("full")),
        "node_count": _int(raw.get("node_count")),
        "sample": sample,
        "error": _text(raw.get("error"), MAX_ERROR_LEN),
    }


def build_strm_status(
    change: Any,
    *,
    target: str,
    ok: bool,
    error: str = "",
    time_text: str = "",
) -> Dict[str, Any]:
    """
    构造一次 STRM 通知结果。

    :param change: ``TreeChangeSet`` 兼容对象
    :param target: 目标插件 ID
    :param ok: 是否成功提交事件总线
    :return: 可序列化的通知状态
    """
    added_items = list(getattr(change, "added", ()) or ())
    sample: List[str] = []
    for node in added_items:
        path = node.get("path") if isinstance(node, dict) else getattr(node, "path", "")
        text = _text(path, MAX_PATH_LEN)
        if text:
            sample.append(text)
        if len(sample) >= MAX_STRM_SAMPLE:
            break
    full = bool(getattr(change, "full", False))
    node_count = _int(getattr(change, "node_count", 0))
    return parse_strm_status({
        "time": time_text or now_text(),
        "ok": bool(ok),
        "target": target,
        "kind": getattr(change, "kind", ""),
        "added": len(added_items),
        "updated": len(getattr(change, "updated", ()) or ()),
        "removed": len(getattr(change, "removed", ()) or ()),
        "full": full,
        "node_count": node_count,
        "sample": [] if full else sample,
        "error": error,
    })


# ----------------------------------------------------------------------
# 定时调度状态
# ----------------------------------------------------------------------
def empty_scheduler_status() -> Dict[str, Any]:
    """返回空的调度状态。"""
    return {
        "registered_at": "",
        "last_attempt_at": "",
        "last_result": "",
        "last_error": "",
        "run_count": 0,
        "updated_at": "",
    }


def parse_scheduler_status(raw: Any) -> Dict[str, Any]:
    """归一化调度状态。"""
    state = empty_scheduler_status()
    if not isinstance(raw, dict):
        return state
    result = str(raw.get("last_result") or "")
    if result and result not in SCHEDULER_RESULT_LABELS:
        result = "error"
    return {
        "registered_at": _text(raw.get("registered_at"), 32),
        "last_attempt_at": _text(raw.get("last_attempt_at"), 32),
        "last_result": result,
        "last_error": _text(raw.get("last_error"), MAX_ERROR_LEN),
        "run_count": _int(raw.get("run_count")),
        "updated_at": _text(raw.get("updated_at"), 32),
    }


def merge_scheduler_run(
    status: Any,
    *,
    result: str,
    error: str = "",
    time_text: str = "",
    registered_at: str = "",
) -> Dict[str, Any]:
    """
    记录一次调度入口调用。

    :param status: 原状态（可传 None）
    :param result: ``started`` / ``busy`` / ``error``
    :return: 新状态
    """
    current = parse_scheduler_status(status)
    stamp = time_text or now_text()
    normalized = result if result in SCHEDULER_RESULT_LABELS else "error"
    return {
        "registered_at": registered_at or current["registered_at"],
        "last_attempt_at": stamp,
        "last_result": normalized,
        "last_error": _text(error, MAX_ERROR_LEN) if normalized == "error" else "",
        "run_count": current["run_count"] + 1,
        "updated_at": stamp,
    }


def _next_run_datetime(
    last_attempt_at: Any,
    registered_at: Any,
    interval_seconds: float,
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """计算预计下次触发时间；无法计算时返回 None。"""
    interval = max(0.0, float(interval_seconds or 0))
    if interval <= 0:
        return None
    last = _parse_time(last_attempt_at)
    registered = _parse_time(registered_at)
    base = max([item for item in (last, registered) if item is not None], default=None)
    if base is None:
        return None
    return base + timedelta(seconds=interval)


def estimate_next_run(
    last_attempt_at: Any,
    registered_at: Any,
    interval_seconds: float,
    now: Optional[datetime] = None,
) -> str:
    """返回预计下次触发时间文本；无法计算时返回空字符串。"""
    next_run = _next_run_datetime(last_attempt_at, registered_at, interval_seconds, now)
    return _format_time(next_run)


def is_scheduler_stale(
    last_attempt_at: Any,
    registered_at: Any,
    interval_seconds: float,
    *,
    enabled: bool = True,
    running: bool = False,
    now: Optional[datetime] = None,
    grace_seconds: Optional[float] = None,
) -> bool:
    """
    判断定时刷新是否可能未生效。

    :param enabled: 是否开启定时刷新
    :param running: 当前是否正在刷新
    :param grace_seconds: 宽限期；默认 max(10 分钟, 间隔的 10%)
    :return: True 表示已超过预计触发时间 + 宽限期
    """
    if not enabled or running:
        return False
    current = now or datetime.now()
    next_run = _next_run_datetime(last_attempt_at, registered_at, interval_seconds, current)
    if next_run is None:
        return False
    grace = (
        float(grace_seconds)
        if grace_seconds is not None
        else max(600.0, max(0.0, float(interval_seconds or 0)) * 0.1)
    )
    return current > next_run + timedelta(seconds=grace)
