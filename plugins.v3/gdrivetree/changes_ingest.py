"""增量变更入树的纯逻辑。

不依赖 MoviePilot 宿主，也不直接操作数据库：负责游标归一化/回退、
``resource_uri`` 解析、变更到 ``TreeNodeData`` 的转换与子树路径重写。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from .tree_builder import (
    FOLDER_MIME,
    SHORTCUT_MIME,
    TreeNodeData,
    _is_native_doc,
    _join_path,
    _parse_size,
    _parse_time,
)

CURSOR_FIELDS = (
    "page_token",
    "updated_at",
    "last_sync_at",
    "last_error",
    "last_change_count",
    "last_added",
    "last_updated",
    "last_removed",
    "last_skip_counts",
)


def empty_cursor() -> Dict[str, Any]:
    """返回空游标状态。"""
    return {
        "page_token": "",
        "updated_at": "",
        "last_sync_at": "",
        "last_error": "",
        "last_change_count": 0,
        "last_added": 0,
        "last_updated": 0,
        "last_removed": 0,
        "last_skip_counts": {},
    }


def parse_cursor(raw: Any) -> Dict[str, Any]:
    """
    归一化插件数据中的游标。

    :param raw: ``get_data`` 返回值
    :return: 带默认值的游标
    """
    cursor = empty_cursor()
    if not isinstance(raw, dict):
        return cursor
    for key in CURSOR_FIELDS:
        if key == "last_skip_counts":
            counts = raw.get(key)
            if isinstance(counts, dict):
                cursor[key] = {
                    str(reason): max(0, int(value or 0))
                    for reason, value in counts.items()
                }
        elif key in (
            "last_change_count",
            "last_added",
            "last_updated",
            "last_removed",
        ):
            try:
                cursor[key] = max(0, int(raw.get(key) or 0))
            except (TypeError, ValueError):
                cursor[key] = 0
        else:
            cursor[key] = str(raw.get(key) or "")
    return cursor


def page_token_from_resource_uri(uri: Any) -> str:
    """
    从 webhook 的 ``resource_uri`` 中提取 ``pageToken``。

    :param uri: 例如 ``https://www.googleapis.com/drive/v3/changes?...&pageToken=26089``
    :return: pageToken；不存在时为空字符串
    """
    text = str(uri or "").strip()
    if not text:
        return ""
    try:
        query = parse_qs(urlparse(text).query)
    except Exception:
        return ""
    values = query.get("pageToken") or []
    return str(values[0]).strip() if values else ""


def resolve_cursor(
    cursor: Dict[str, Any],
    webhook_state: Dict[str, Any],
    notification: Optional[Dict[str, Any]] = None,
) -> str:
    """
    按优先级解析本次 ``changes.list`` 的起始游标。

    顺序：增量游标 → 订阅状态 → 消息 resource_uri。
    都缺失时返回空字符串，由调用方决定是否 ``getStartPageToken``。

    :param cursor: ``changes_cursor`` 状态
    :param webhook_state: ``webhook_state`` 状态
    :param notification: Kafka 通知
    :return: 起始 pageToken
    """
    token = str(cursor.get("page_token") or "").strip()
    if token:
        return token
    token = str(webhook_state.get("page_token") or "").strip()
    if token:
        return token
    if isinstance(notification, dict):
        return page_token_from_resource_uri(notification.get("resource_uri"))
    return ""


def now_text() -> str:
    """当前本地时间文本。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def merge_cursor(
    cursor: Dict[str, Any],
    *,
    page_token: Optional[str] = None,
    change_count: Optional[int] = None,
    applied: Optional[Dict[str, int]] = None,
    skip_counts: Optional[Dict[str, int]] = None,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    """
    生成新的游标状态。

    :param cursor: 原游标
    :param page_token: 新的 pageToken；None 表示保持不变
    :param change_count: 本次拉取的变更条数
    :param applied: 本次实际应用数量，键为 added/updated/removed
    :param skip_counts: 本次跳过原因统计
    :param error: 错误文本；None 表示清空
    :return: 新游标
    """
    merged = dict(cursor)
    if page_token is not None:
        merged["page_token"] = str(page_token or "")
        merged["last_sync_at"] = now_text()
    if change_count is not None:
        merged["last_change_count"] = max(0, int(change_count))
    if applied is not None:
        for key in ("added", "updated", "removed"):
            merged[f"last_{key}"] = max(0, int(applied.get(key) or 0))
    if skip_counts is not None:
        merged["last_skip_counts"] = {
            str(reason): max(0, int(value or 0))
            for reason, value in skip_counts.items()
        }
    if error is not None:
        merged["last_error"] = str(error or "")[:500]
    merged["updated_at"] = now_text()
    return merged


def node_from_file(
    raw: Dict[str, Any],
    *,
    parent_path: str,
    parent_id: str,
    depth: int,
) -> Optional[TreeNodeData]:
    """
    把 Drive 文件元数据转换为目录树节点。

    :param raw: ``Change.file``
    :param parent_path: 父节点路径
    :param parent_id: 父节点 fileId
    :param depth: 节点深度
    :return: 节点；必要字段缺失时返回 None
    """
    if not isinstance(raw, dict):
        return None
    file_id = str(raw.get("id") or "").strip()
    name = str(raw.get("name") or "")
    mime_type = str(raw.get("mimeType") or "")
    if not file_id or not name or not mime_type:
        return None
    shortcut_target = ""
    if mime_type == SHORTCUT_MIME:
        shortcut_target = str(
            (raw.get("shortcutDetails") or {}).get("targetId") or ""
        )
    is_dir = mime_type == FOLDER_MIME
    size = 0 if (is_dir or _is_native_doc(mime_type)) else _parse_size(
        raw.get("size")
    )
    return TreeNodeData(
        file_id=file_id,
        parent_file_id=str(parent_id or ""),
        name=name,
        mime_type=mime_type,
        is_dir=is_dir,
        size=size,
        modified_time=_parse_time(raw.get("modifiedTime")),
        created_time=_parse_time(raw.get("createdTime")),
        path=_join_path(parent_path, name, is_dir),
        depth=max(0, int(depth or 0)),
        md5=str(raw.get("md5Checksum") or ""),
        trashed=bool(raw.get("trashed")),
        shortcut_target_id=shortcut_target,
    )


def rewrite_subtree_path(
    path: str,
    *,
    old_prefix: str,
    new_prefix: str,
) -> Optional[str]:
    """
    重写子树路径。

    :param path: 后代节点路径
    :param old_prefix: 旧目录前缀（以 ``/`` 结尾）
    :param new_prefix: 新目录前缀（以 ``/`` 结尾）
    :return: 新路径；不属于该子树时返回 None
    """
    old = str(old_prefix or "")
    if not old:
        return None
    text = str(path or "")
    if text == old.rstrip("/"):
        return new_prefix.rstrip("/")
    if not text.startswith(old):
        return None
    return str(new_prefix or "") + text[len(old):]


def is_change_removal(
    change: Dict[str, Any],
    *,
    include_trashed: bool,
) -> bool:
    """
    判断一条变更是否应视为删除。

    :param change: ``changes.list`` 的 Change 对象
    :param include_trashed: 是否把回收站文件保留在树中
    :return: True 表示删除节点
    """
    if bool(change.get("removed")):
        return True
    if change.get("changeType") != "file":
        return False
    raw = change.get("file")
    if not isinstance(raw, dict):
        return False
    return bool(raw.get("trashed")) and not include_trashed


def change_file(change: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """取 Change 中的 file 元数据。"""
    raw = change.get("file")
    return raw if isinstance(raw, dict) else None


def parent_ids(raw: Dict[str, Any]) -> list[str]:
    """取文件全部父 ID。"""
    parents = raw.get("parents")
    if isinstance(parents, str):
        return [parents] if parents else []
    if isinstance(parents, (list, tuple)):
        return [str(item) for item in parents if item]
    return []


def subtree_prefix(path: str) -> str:
    """返回目录子树匹配前缀。"""
    text = str(path or "")
    return text if text.endswith("/") else text + "/"
