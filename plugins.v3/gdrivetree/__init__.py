"""Google Drive 目录树插件（GDriveTree）。

复用 GDriveStorage 的 OAuth 配置，通过 ``files.list`` 一次性分页拉取文件元数据，
在本地按根目录裁剪建树，并持久化到插件自有数据库。
"""

from __future__ import annotations

import math
import contextvars
import re
import threading
import time
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Tuple, Type

from fastapi import Body
from sqlalchemy import BigInteger, Boolean, DateTime, Float, Integer, String, Text, delete, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, mapped_column

from app.schemas.types import EventType
from app.sdk.database import plugin_declarative_base
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

from .archive_source import ArchiveRecord, ArchiveSource
from .changes_ingest import (
    change_file,
    empty_cursor,
    is_change_removal,
    merge_cursor,
    node_from_file,
    parent_ids,
    parse_cursor,
    resolve_cursor,
    rewrite_subtree_path,
    subtree_prefix,
)
from .dashboard import build_dashboard
from .errors import (
    GDriveTreeAuthError,
    GDriveTreeCancelled,
    GDriveTreeChangesTruncated,
    GDriveTreeError,
    GDriveTreePartialError,
)
from .gdrive_tree_client import FILE_FIELDS, GDriveTreeClient, RootInfo
from .kafka_consumer import (
    ConsumerRuntime,
    KafkaSettings,
    normalize_settings as normalize_kafka_settings,
)
from .name_match import candidate_names, match_child
from .tree_builder import (
    FOLDER_MIME,
    SHORTCUT_MIME,
    TreeStats,
    TreeNodeData,
    _is_native_doc,
    _parse_size,
    _parse_time,
    build_tree,
    normalize_root_path,
)
from .telemetry import (
    INGEST_STATUS_KEY,
    SCHEDULER_STATUS_KEY,
    SKIP_REASON_LABELS,
    STRM_STATUS_KEY,
    append_ingest_event,
    append_recent_entries,
    build_strm_status,
    empty_ingest_status,
    estimate_next_run,
    is_scheduler_stale,
    merge_scheduler_run,
    now_text,
    parse_ingest_status,
    parse_scheduler_status,
    parse_strm_status,
)
from .tree_events import (
    TreeChangeSet,
    build_payload,
    change_from_nodes,
    full_signal,
)
from .webhook_subscriber import (
    STATE_KEY as WEBHOOK_STATE_KEY,
    WebhookSettings,
    build_state,
    build_watch_body,
    config_fingerprint,
    empty_state,
    has_channel,
    is_due,
    merge_error,
    new_channel_id,
    normalize_settings,
    parse_state,
    state_summary,
    url_problem,
)

DEFAULT_SOURCE_PLUGIN = "GDriveStorage"
DEFAULT_STRM_PLUGIN = "GDriveStrm"
GDRIVE_STORAGE_TYPE = "gdrive"
DEFAULT_ROOT_PATH = "/"
DEFAULT_INTERVAL_HOURS = 24
DEFAULT_MAX_PAGES = 2000
DEFAULT_MAX_NODES = 200_000
DEFAULT_PAGE_SIZE = 20
DEFAULT_ARCHIVE_INTERVAL_MINUTES = 5
DEFAULT_WEBHOOK_EXPIRATION_HOURS = 24
DEFAULT_WEBHOOK_RENEW_BEFORE_MINUTES = 60
DEFAULT_WEBHOOK_CHECK_INTERVAL_MINUTES = 5
KAFKA_STATUS_KEY = "kafka_status"
CHANGES_CURSOR_KEY = "changes_cursor"
ARCHIVE_MAX_RETRIES = 3
ARCHIVE_SCAN_LIMIT = 50
DEBUG_NODE_LOG_LIMIT = 200
CHANGE_LOG_LIMIT = 20


class _ChangesFallbackRequired(Exception):
    """增量变更无法安全应用，需要回退全量刷新。"""


def _load_system_storages() -> List[Any]:
    """
    读取宿主系统存储配置，接口缺失时返回空列表。

    MoviePilot 引入存储实例后，``FileItem.storage`` 与整理历史的
    ``dest_storage`` 会记录 ``storage-xxx`` 形式的实例 ID，而不再只有类型名。
    这里按宿主版本依次尝试公开的 StorageHelper 与系统配置。
    """
    try:
        from app.sdk.services import StorageHelper
    except Exception:
        StorageHelper = None  # type: ignore[assignment]
    if StorageHelper is not None:
        try:
            helper: Any = StorageHelper()
            getter = getattr(helper, "get_storagies", None) or getattr(
                helper, "get_storages", None
            )
        except Exception:
            getter = None
        if callable(getter):
            try:
                records = getter()
            except Exception:
                records = None
            if isinstance(records, dict):
                records = list(records.values())
            if records:
                return list(records)
    try:
        from app.application.configuration import get_configured_system_config
        from app.schemas.types import SystemConfigKey

        records = get_configured_system_config().get(SystemConfigKey.Storages)
    except Exception:
        return []
    if isinstance(records, dict):
        records = list(records.values())
    return list(records or [])


def _gdrive_storage_instance_ids(display_name: str = "") -> set:
    """
    返回系统存储中 Google Drive 实例的 ID。

    :param display_name: 源插件配置的显示名，例如 ``Google Drive``
    :return: 匹配的实例 ID 集合；存在多个 gdrive 实例且名称不匹配时返回空集，
        避免把其他账号的归档误入当前目录树
    """
    display = str(display_name or "").strip()
    matched: set = set()
    candidates: set = set()
    for record in _load_system_storages():
        if isinstance(record, dict):
            storage_type = str(record.get("type") or "").strip()
            name = str(record.get("name") or "").strip()
            instance_id = str(record.get("id") or "").strip()
        else:
            storage_type = str(getattr(record, "type", "") or "").strip()
            name = str(getattr(record, "name", "") or "").strip()
            instance_id = str(getattr(record, "id", "") or "").strip()
        if storage_type != GDRIVE_STORAGE_TYPE or not instance_id:
            continue
        candidates.add(instance_id)
        if display and name == display:
            matched.add(instance_id)
    if matched:
        return matched
    # 无分身时只有一个 gdrive 实例，名称变化也可安全采用；多实例时不猜测。
    return candidates if len(candidates) == 1 else set()


_PluginDBBase = plugin_declarative_base()


class TreeMeta(_PluginDBBase):
    """目录树刷新状态与统计（固定单行，id=1）。"""

    __tablename__ = "tree_meta"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_plugin_id: Mapped[str] = mapped_column(String(128), default="")
    root_file_id: Mapped[str] = mapped_column(String(128), default="")
    root_name: Mapped[str] = mapped_column(String(512), default="")
    root_path: Mapped[str] = mapped_column(String(1024), default="/")
    corpora: Mapped[str] = mapped_column(String(16), default="user")
    drive_id: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(16), index=True, default="idle")
    last_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_success_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    node_count: Mapped[int] = mapped_column(Integer, default=0)
    dir_count: Mapped[int] = mapped_column(Integer, default=0)
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    total_size: Mapped[int] = mapped_column(BigInteger, default=0)
    max_depth: Mapped[int] = mapped_column(Integer, default=0)
    page_count: Mapped[int] = mapped_column(Integer, default=0)
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    error: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class ArchiveLink(_PluginDBBase):
    """归档记录与目录树的增量处理状态。"""

    __tablename__ = "archive_link"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    history_id: Mapped[int] = mapped_column(Integer, index=True, default=0)
    dest_path: Mapped[str] = mapped_column(String(2048), default="")
    dest_storage: Mapped[str] = mapped_column(String(128), default="")
    dest_file_id: Mapped[str] = mapped_column(String(128), index=True, default="")
    status: Mapped[str] = mapped_column(String(16), index=True, default="pending")
    node_count: Mapped[int] = mapped_column(Integer, default=0)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


class TreeNode(_PluginDBBase):
    """目录树节点快照。"""

    __tablename__ = "tree_node"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    file_id: Mapped[str] = mapped_column(String(128), index=True, default="")
    parent_file_id: Mapped[str] = mapped_column(String(128), index=True, default="")
    name: Mapped[str] = mapped_column(String(512), index=True, default="")
    mime_type: Mapped[str] = mapped_column(String(128), default="")
    is_dir: Mapped[bool] = mapped_column(Boolean, index=True, default=False)
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    modified_time: Mapped[float] = mapped_column(Float, default=0.0)
    created_time: Mapped[float] = mapped_column(Float, default=0.0)
    path: Mapped[str] = mapped_column(String(2048), index=True, default="")
    depth: Mapped[int] = mapped_column(Integer, default=0)
    md5: Mapped[str] = mapped_column(String(64), default="")
    trashed: Mapped[bool] = mapped_column(Boolean, default=False)
    shortcut_target_id: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


def _extract_drive_id(value: Any) -> str:
    """
    从文件 ID、文件夹分享链接或共享盘 URL 中提取 Drive ID。

    :param value: 原始配置值
    :return: 纯 ID；无法识别时返回去空白后的原值
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if re.fullmatch(r"[A-Za-z0-9_-]+", text):
        return text
    patterns = (
        r"/folders/([A-Za-z0-9_-]+)",
        r"/drive/folders/([A-Za-z0-9_-]+)",
        r"/file/d/([A-Za-z0-9_-]+)",
        r"[?&]id=([A-Za-z0-9_-]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    return text


def _clamp_int(value: Any, minimum: int, maximum: int, default: int) -> int:
    """把配置值限制在闭区间内。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def _join_child_path(parent_path: str, name: str, is_dir: bool) -> str:
    """在树中父路径下拼接子节点路径；目录保留结尾斜杠。"""
    base = parent_path or "/"
    child = f"{base.rstrip('/')}/{name}" if base != "/" else f"/{name}"
    if is_dir and not child.endswith("/"):
        child += "/"
    return child


def _as_absolute(path: Any) -> str:
    """把路径统一为以 / 开头的 POSIX 路径。"""
    text = str(path or "").strip().replace("\\", "/")
    if not text:
        return ""
    if not text.startswith("/"):
        text = "/" + text
    return text


def _dedupe_paths(paths: Iterable[str]) -> List[str]:
    """去重并统一为绝对路径。"""
    seen: set = set()
    result: List[str] = []
    for path in paths:
        text = _as_absolute(path)
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _format_size(size: Any) -> str:
    """把字节数格式化为易读文本。"""
    value = float(max(0, int(size or 0)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}TB"


def _format_timestamp(value: Any) -> str:
    """把 Unix 秒格式化为本地时间文本。"""
    try:
        number = float(value or 0)
        if number <= 0:
            return "-"
        return datetime.fromtimestamp(number).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return "-"


def _format_datetime(value: Any) -> str:
    """格式化 datetime/None。"""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return "-"


def _escape_like(value: str) -> str:
    """转义 LIKE 通配符。"""
    return str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class GDriveTree(_PluginBase):
    """Google Drive 目录树插件。"""

    plugin_name = "Google Drive 目录树"
    plugin_desc = (
        "复用 Google Drive 存储插件的授权配置，一次性拉取文件元数据并在本地建树，"
        "把指定根目录的目录树持久化到插件自有数据库，支持手动和定时刷新。"
    )
    plugin_version = "1.4.1"
    plugin_label = "网盘"
    plugin_author = "yating1022"
    plugin_config_prefix = "gdrivetree_"
    plugin_order = 101
    auth_level = 1

    def __init__(self) -> None:
        """初始化运行时状态；不做网络或数据库操作。"""
        super().__init__()
        self._config: Dict[str, Any] = {}
        self._enabled = False
        self._source_plugin_id = DEFAULT_SOURCE_PLUGIN
        self._auto_refresh = False
        self._interval_hours = DEFAULT_INTERVAL_HOURS
        self._include_trashed = False
        self._max_pages = DEFAULT_MAX_PAGES
        self._max_nodes = DEFAULT_MAX_NODES
        self._page_size = DEFAULT_PAGE_SIZE
        self._incremental_write = True
        self._archive_watch = True
        self._archive_interval_minutes = DEFAULT_ARCHIVE_INTERVAL_MINUTES
        self._strm_notify = False
        self._strm_plugin_id = DEFAULT_STRM_PLUGIN
        self._webhook_enabled = False
        self._webhook_settings: WebhookSettings = normalize_settings({})
        self._webhook_lock = threading.Lock()
        self._webhook_thread: Optional[threading.Thread] = None
        self._webhook_stop_event: Optional[threading.Event] = None
        self._kafka_enabled = False
        self._kafka_settings: KafkaSettings = normalize_kafka_settings({})
        self._kafka_runtime: Optional[ConsumerRuntime] = None
        self._page = 1
        self._stop_event = threading.Event()
        self._refresh_lock = threading.Lock()
        self._archive_lock = threading.Lock()
        self._telemetry_lock = threading.Lock()
        self._scheduler_registered_at: Optional[datetime] = None
        self._thread: Optional[threading.Thread] = None
        self._archive_thread: Optional[threading.Thread] = None
        self._client: Optional[GDriveTreeClient] = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def init_plugin(self, config: dict = None) -> None:
        """读取配置并重置运行时状态，可重复调用。"""
        self.stop_service()
        # stop_service 会 set 上一次的停止事件；重新初始化时必须换新事件，
        # 否则 Kafka 增量同步会把「已停止」误判为取消而永远无法拉取变更。
        self._stop_event = threading.Event()
        cfg = self._normalize_config(config or {})
        self._config = cfg
        self._enabled = bool(cfg["enabled"])
        self._source_plugin_id = cfg["source_plugin_id"]
        self._auto_refresh = bool(cfg["auto_refresh"])
        self._interval_hours = cfg["refresh_interval_hours"]
        self._include_trashed = bool(cfg["include_trashed"])
        self._max_pages = cfg["max_pages"]
        self._max_nodes = cfg["max_nodes"]
        self._page_size = cfg["page_size"]
        self._incremental_write = bool(cfg["incremental_write"])
        self._archive_watch = bool(cfg["archive_watch"])
        self._archive_interval_minutes = cfg["archive_poll_interval_minutes"]
        self._strm_notify = bool(cfg["strm_notify"])
        self._strm_plugin_id = cfg["strm_plugin_id"]
        self._webhook_enabled = bool(cfg["webhook_enabled"])
        self._webhook_settings = normalize_settings(cfg)
        self._kafka_enabled = bool(cfg["kafka_enabled"])
        self._kafka_settings = normalize_kafka_settings(cfg)
        self._page = 1
        self._scheduler_registered_at = None
        self._thread = None
        self._archive_thread = None
        if self._enabled:
            logger.info(
                f"【GDriveTree】插件已启用 v{self.plugin_version}："
                f"源插件={self._source_plugin_id}，自动刷新="
                f"{self._interval_hours}h，包含回收站={self._include_trashed}"
            )
            logger.info(
                f"【GDriveTree】事件通知："
                f"{'开启' if self._strm_notify else '关闭'}"
                f"（目标={self._strm_plugin_id}）"
            )
            if self._webhook_enabled:
                logger.info(
                    "【GDriveTree】Webhook 订阅：开启"
                    f"（有效期={self._webhook_settings.expiration_seconds // 3600}h，"
                    f"提前={self._webhook_settings.renew_before_seconds // 60}min）"
                )
            if self._kafka_enabled:
                logger.info(
                    "【GDriveTree】Kafka 消费：开启"
                    f"（topic={self._kafka_settings.topic or '-'}，"
                    f"group={self._kafka_settings.group_id}）"
                )
        else:
            logger.debug("【GDriveTree】插件未启用")
        try:
            if self._enabled and self._webhook_enabled:
                self._start_webhook_task("maintain")
            elif self._load_webhook_state().get("channel_id"):
                # 停用或关闭 webhook 时异步停止旧渠道，避免中转站继续收到通知。
                self._start_webhook_task("teardown")
        except Exception:
            logger.debug("【GDriveTree】启动 webhook 维护线程失败", exc_info=True)
        try:
            if self._enabled and self._kafka_enabled:
                self._start_kafka_runtime()
        except Exception:
            logger.debug("【GDriveTree】启动 Kafka 消费失败", exc_info=True)

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """不注册远程命令。"""
        return []

    def stop_service(self) -> None:
        """中止刷新、webhook 与 Kafka 线程并等待其退出，可重复调用。"""
        self._stop_event.set()
        runtime = self._kafka_runtime
        self._kafka_runtime = None
        if runtime is not None:
            try:
                runtime.stop()
            except Exception:
                logger.debug("【GDriveTree】停止 Kafka 消费失败", exc_info=True)
        webhook_event = self._webhook_stop_event
        if webhook_event is not None:
            webhook_event.set()
        client = self._client
        self._client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                logger.debug("【GDriveTree】关闭客户端失败", exc_info=True)
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
            if thread.is_alive():
                logger.warning("【GDriveTree】刷新线程未在 5 秒内退出")
        self._thread = None
        webhook_thread = self._webhook_thread
        if webhook_thread is not None and webhook_thread.is_alive():
            webhook_thread.join(timeout=5)
            if webhook_thread.is_alive():
                logger.warning("【GDriveTree】Webhook 线程未在 5 秒内退出")
        self._webhook_thread = None

    def get_database_models(self) -> List[Type[Any]]:
        """声明插件自有表。"""
        return [TreeMeta, TreeNode, ArchiveLink]

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    @staticmethod
    def _normalize_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
        """把用户配置归一化为稳定类型和默认值。"""
        source_plugin_id = str(
            cfg.get("source_plugin_id") or DEFAULT_SOURCE_PLUGIN
        ).strip() or DEFAULT_SOURCE_PLUGIN
        webhook = normalize_settings(cfg)
        kafka = normalize_kafka_settings(cfg)
        return {
            "enabled": bool(cfg.get("enabled")),
            "source_plugin_id": source_plugin_id,
            "auto_refresh": bool(cfg.get("auto_refresh")),
            "refresh_interval_hours": _clamp_int(
                cfg.get("refresh_interval_hours"), 1, 168, DEFAULT_INTERVAL_HOURS
            ),
            "include_trashed": bool(cfg.get("include_trashed")),
            "max_pages": _clamp_int(cfg.get("max_pages"), 1, 20000, DEFAULT_MAX_PAGES),
            "max_nodes": _clamp_int(
                cfg.get("max_nodes"), 1, 1_000_000, DEFAULT_MAX_NODES
            ),
            "page_size": _clamp_int(cfg.get("page_size"), 5, 100, DEFAULT_PAGE_SIZE),
            "incremental_write": bool(cfg.get("incremental_write", True)),
            "archive_watch": bool(cfg.get("archive_watch", True)),
            "archive_poll_interval_minutes": _clamp_int(
                cfg.get("archive_poll_interval_minutes"),
                1,
                1440,
                DEFAULT_ARCHIVE_INTERVAL_MINUTES,
            ),
            "strm_notify": bool(cfg.get("strm_notify")),
            "strm_plugin_id": str(
                cfg.get("strm_plugin_id") or DEFAULT_STRM_PLUGIN
            ).strip() or DEFAULT_STRM_PLUGIN,
            "webhook_enabled": webhook.enabled,
            "webhook_url": webhook.url,
            "webhook_token": webhook.token,
            "webhook_expiration_hours": webhook.expiration_seconds // 3600,
            "webhook_renew_before_minutes": webhook.renew_before_seconds // 60,
            "webhook_check_interval_minutes": webhook.check_interval_seconds // 60,
            "kafka_enabled": kafka.enabled,
            "kafka_brokers": ",".join(kafka.brokers),
            "kafka_topic": kafka.topic,
            "kafka_group_id": kafka.group_id,
            "kafka_client_id": kafka.client_id,
            "kafka_security_protocol": kafka.security_protocol,
            "kafka_sasl_mechanism": kafka.sasl_mechanism,
            "kafka_username": kafka.sasl_username,
            "kafka_password": kafka.sasl_password,
            "kafka_extra_channel_ids": ",".join(kafka.extra_channel_ids),
            "kafka_debounce_ms": kafka.debounce_ms,
            "kafka_poll_timeout_ms": kafka.poll_timeout_ms,
            "kafka_max_changes_pages": kafka.max_changes_pages,
            "kafka_max_changes": kafka.max_changes,
        }

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """返回配置表单和默认值。"""
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "class": "mb-3",
                            "text": (
                                "本插件不单独配置授权，直接复用 GDriveStorage 的 "
                                "client_id/client_secret/refresh_token。"
                                "请先启用并完成 GDriveStorage 授权。"
                                "抓取方式为一次全量拉取 + 本地按根目录裁剪。"
                            ),
                        },
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "enabled", "label": "启用插件"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "auto_refresh", "label": "定时刷新"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "refresh_interval_hours",
                                        "label": "刷新间隔（小时）",
                                        "type": "number",
                                        "min": 1,
                                        "max": 168,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "source_plugin_id",
                                        "label": "源插件 ID",
                                        "placeholder": DEFAULT_SOURCE_PLUGIN,
                                        "hint": "默认 GDriveStorage；使用插件分身时填写分身 ID",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "include_trashed",
                                        "label": "包含回收站",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "page_size",
                                        "label": "每页节点数",
                                        "type": "number",
                                        "min": 5,
                                        "max": 100,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "max_pages",
                                        "label": "最大拉取页数",
                                        "type": "number",
                                        "min": 1,
                                        "max": 20000,
                                        "hint": "每页最多 1000 条；默认 2000 页",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "max_nodes",
                                        "label": "最大入库节点数",
                                        "type": "number",
                                        "min": 1,
                                        "max": 1000000,
                                        "hint": "超出后中止刷新并保留旧数据",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "incremental_write",
                                        "label": "全量刷新时增量写库",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "archive_watch",
                                        "label": "监控归档记录增量入树",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "archive_poll_interval_minutes",
                                        "label": "归档轮询间隔（分钟）",
                                        "type": "number",
                                        "min": 1,
                                        "max": 1440,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "strm_notify",
                                        "label": "通知 STRM 插件",
                                        "hint": "目录树变化后发送 tree.changed 事件",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "strm_plugin_id",
                                        "label": "STRM 插件 ID",
                                        "placeholder": DEFAULT_STRM_PLUGIN,
                                        "hint": "默认 GDriveStrm；使用分身时填分身 ID",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "webhook_enabled",
                                        "label": "启用 Webhook 订阅",
                                        "hint": (
                                            "向 Google 注册 changes.watch，"
                                            "把变更通知发送到中转站"
                                        ),
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 8},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "webhook_url",
                                        "label": "中转站 Webhook URL",
                                        "placeholder": (
                                            "https://relay.example.com/"
                                            "webhooks/google-drive"
                                        ),
                                        "hint": (
                                            "必须是公网 HTTPS，证书需被 "
                                            "Google 信任；通知请求体为空"
                                        ),
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "webhook_token",
                                        "label": "Webhook 路由 Token",
                                        "hint": (
                                            "原样通过 X-Goog-Channel-Token "
                                            "回传，用于 Kafka 路由与来源校验"
                                        ),
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 2},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "webhook_expiration_hours",
                                        "label": "渠道有效期（小时）",
                                        "type": "number",
                                        "min": 1,
                                        "max": 168,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "webhook_renew_before_minutes",
                                        "label": "提前续期（分钟）",
                                        "type": "number",
                                        "min": 5,
                                        "max": 1440,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "webhook_check_interval_minutes",
                                        "label": "检查周期（分钟）",
                                        "type": "number",
                                        "min": 1,
                                        "max": 60,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 2},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "kafka_enabled",
                                        "label": "消费 Kafka 变更通知",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 5},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "kafka_brokers",
                                        "label": "Kafka Brokers",
                                        "placeholder": "kafka:9092",
                                        "hint": "逗号分隔，例如 kafka1:9092,kafka2:9092",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 5},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "kafka_topic",
                                        "label": "Topic",
                                        "hint": "中转站输出变更通知的 topic",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "kafka_group_id",
                                        "label": "消费组",
                                        "placeholder": "gdrivetree",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "kafka_client_id",
                                        "label": "客户端 ID",
                                        "placeholder": "gdrivetree",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "kafka_extra_channel_ids",
                                        "label": "额外接受的 Channel ID",
                                        "hint": "逗号分隔；用于手动注册的渠道，默认按 webhook 渠道 ID 匹配",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSelect",
                                    "props": {
                                        "model": "kafka_security_protocol",
                                        "label": "安全协议",
                                        "items": [
                                            {"title": "PLAINTEXT", "value": "PLAINTEXT"},
                                            {"title": "SSL", "value": "SSL"},
                                            {"title": "SASL_PLAINTEXT", "value": "SASL_PLAINTEXT"},
                                            {"title": "SASL_SSL", "value": "SASL_SSL"},
                                        ],
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "kafka_sasl_mechanism",
                                        "label": "SASL Mechanism",
                                        "placeholder": "PLAIN / SCRAM-SHA-256",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "kafka_username",
                                        "label": "SASL 用户名",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "kafka_password",
                                        "label": "SASL 密码",
                                        "type": "password",
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "kafka_debounce_ms",
                                        "label": "合并窗口（毫秒）",
                                        "type": "number",
                                        "min": 100,
                                        "max": 5000,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "kafka_poll_timeout_ms",
                                        "label": "Poll 超时（毫秒）",
                                        "type": "number",
                                        "min": 100,
                                        "max": 5000,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "kafka_max_changes_pages",
                                        "label": "变更最大页数",
                                        "type": "number",
                                        "min": 1,
                                        "max": 200,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "kafka_max_changes",
                                        "label": "单次最大变更数",
                                        "type": "number",
                                        "min": 100,
                                        "max": 100000,
                                    },
                                }],
                            },
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "source_plugin_id": DEFAULT_SOURCE_PLUGIN,
            "auto_refresh": False,
            "refresh_interval_hours": DEFAULT_INTERVAL_HOURS,
            "include_trashed": False,
            "max_pages": DEFAULT_MAX_PAGES,
            "max_nodes": DEFAULT_MAX_NODES,
            "page_size": DEFAULT_PAGE_SIZE,
            "incremental_write": True,
            "archive_watch": True,
            "archive_poll_interval_minutes": DEFAULT_ARCHIVE_INTERVAL_MINUTES,
            "strm_notify": False,
            "strm_plugin_id": DEFAULT_STRM_PLUGIN,
            "webhook_enabled": False,
            "webhook_url": "",
            "webhook_token": "",
            "webhook_expiration_hours": DEFAULT_WEBHOOK_EXPIRATION_HOURS,
            "webhook_renew_before_minutes": DEFAULT_WEBHOOK_RENEW_BEFORE_MINUTES,
            "webhook_check_interval_minutes": DEFAULT_WEBHOOK_CHECK_INTERVAL_MINUTES,
            "kafka_enabled": False,
            "kafka_brokers": "",
            "kafka_topic": "",
            "kafka_group_id": "gdrivetree",
            "kafka_client_id": "gdrivetree",
            "kafka_security_protocol": "PLAINTEXT",
            "kafka_sasl_mechanism": "",
            "kafka_username": "",
            "kafka_password": "",
            "kafka_extra_channel_ids": "",
            "kafka_debounce_ms": 500,
            "kafka_poll_timeout_ms": 1000,
            "kafka_max_changes_pages": 20,
            "kafka_max_changes": 20000,
        }

    # ------------------------------------------------------------------
    # 定时服务
    # ------------------------------------------------------------------
    def get_service(self) -> Optional[List[Dict[str, Any]]]:
        """按开关注册全量刷新和归档轮询服务。"""
        if not self._enabled:
            return []
        services: List[Dict[str, Any]] = []
        if self._auto_refresh:
            # 只记录首次注册时间，避免宿主重复调用 get_service 时不断推后估算。
            if self._scheduler_registered_at is None:
                self._scheduler_registered_at = datetime.now()
            services.append({
                "id": "GDriveTree",
                "name": "Google Drive 目录树（定时刷新）",
                "trigger": "interval",
                "func": self.refresh_from_scheduler,
                "kwargs": {"seconds": max(3600, self._interval_hours * 3600)},
            })
        if self._archive_watch:
            services.append({
                "id": "GDriveTreeArchive",
                "name": "Google Drive 目录树（归档增量）",
                "trigger": "interval",
                "func": self.scan_archive_from_scheduler,
                "kwargs": {
                    "seconds": max(60, self._archive_interval_minutes * 60)
                },
            })
        if self._webhook_enabled:
            services.append({
                "id": "GDriveTreeWebhook",
                "name": "Google Drive 目录树（Webhook 续期）",
                "trigger": "interval",
                "func": self.webhook_from_scheduler,
                "kwargs": {
                    "seconds": max(60, self._webhook_settings.check_interval_seconds)
                },
            })
        if self._kafka_enabled:
            services.append({
                "id": "GDriveTreeKafka",
                "name": "Google Drive 目录树（Kafka 消费守护）",
                "trigger": "interval",
                "func": self.kafka_from_scheduler,
                "kwargs": {"seconds": 60},
            })
        return services

    def refresh_from_scheduler(self) -> None:
        """调度器入口：只启动后台刷新，立即返回，并记录调度结果。"""
        if not self._enabled:
            return
        try:
            started = self.start_refresh(trigger="scheduler")
        except Exception as err:
            logger.exception("【GDriveTree】启动定时刷新失败")
            self._record_scheduler_run("error", error=str(err))
            return
        if started:
            self._record_scheduler_run("started")
        else:
            logger.info("【GDriveTree】定时刷新跳过：已有刷新任务在运行")
            self._record_scheduler_run("busy")

    # ------------------------------------------------------------------
    # Webhook 订阅
    # ------------------------------------------------------------------
    def webhook_from_scheduler(self) -> None:
        """调度器入口：只在到期时维护渠道，立即返回。"""
        if not self._enabled or not self._webhook_enabled:
            return
        try:
            if not self._start_webhook_task("maintain"):
                logger.debug("【GDriveTree】Webhook 维护跳过：已有任务在运行")
        except Exception:
            logger.exception("【GDriveTree】启动 Webhook 维护失败")

    def _start_webhook_task(self, intent: str, force: bool = False) -> bool:
        """
        启动后台 webhook 任务。

        :param intent: ``maintain`` 或 ``teardown``
        :param force: maintain 时忽略到期判断，强制重建渠道
        :return: True 已启动；False 已有任务
        """
        if not self._webhook_lock.acquire(blocking=False):
            return False
        stop_event = threading.Event()
        self._webhook_stop_event = stop_event
        try:
            # 继承调用方的 ContextVar（宿主用其绑定插件实例日志等级）。
            context = contextvars.copy_context()
            thread = threading.Thread(
                target=context.run,
                args=(self._run_webhook_task, stop_event, intent, force),
                name="GDriveTree-webhook",
                daemon=True,
            )
            self._webhook_thread = thread
            thread.start()
            return True
        except Exception:
            self._webhook_lock.release()
            raise

    def _run_webhook_task(
        self,
        stop_event: threading.Event,
        intent: str,
        force: bool,
    ) -> None:
        """后台线程主体：维护或拆除渠道。"""
        try:
            if intent == "teardown":
                self._teardown_webhook(stop_event)
            else:
                self._maintain_webhook(stop_event, force=force)
        except GDriveTreeCancelled:
            logger.info("【GDriveTree】Webhook 任务已中止")
        except Exception as err:
            logger.exception("【GDriveTree】Webhook 任务失败")
            self._save_webhook_error(self._load_webhook_state(), err)
        finally:
            try:
                self._webhook_lock.release()
            except RuntimeError:
                pass

    def _new_webhook_client(self) -> GDriveTreeClient:
        """按源插件配置构造独立客户端，任务结束由调用方关闭。"""
        source = self._read_source_config()
        return GDriveTreeClient(
            client_id=source["client_id"],
            client_secret=source["client_secret"],
            refresh_token=source["refresh_token"],
        )

    def _maintain_webhook(
        self,
        stop_event: threading.Event,
        force: bool = False,
    ) -> None:
        """建立或续期 webhook 渠道；失败保留旧状态。"""
        settings = self._webhook_settings
        state = self._load_webhook_state()
        problem = url_problem(settings.url)
        if problem:
            logger.warning(f"【GDriveTree】Webhook 未建立：{problem}")
            self._save_webhook_error(state, problem)
            return
        now_ms = int(time.time() * 1000)
        fingerprint = config_fingerprint(settings)
        due = (
            force
            or not has_channel(state)
            or state.get("config_fingerprint") != fingerprint
            or is_due(
                state,
                now_ms,
                settings.renew_before_seconds * 1000,
            )
        )
        # 未到期时只做本地判断，不读取源插件配置、不构造客户端。
        if not due:
            return
        client = self._new_webhook_client()
        try:
            page_token = str(state.get("page_token") or "")
            if not page_token:
                if state.get("channel_id"):
                    logger.warning(
                        "【GDriveTree】Webhook 状态缺少 pageToken，"
                        "已重新获取；上次订阅以来的变更可能遗漏"
                    )
                page_token = client.get_start_page_token(
                    stop_event=stop_event,
                )
            channel_id = new_channel_id()
            body = build_watch_body(settings, channel_id, now_ms)
            response = client.watch_changes(
                page_token=page_token,
                address=str(body["address"]),
                channel_id=str(body["id"]),
                token=str(body.get("token") or ""),
                expiration_ms=int(body.get("expiration") or 0),
                stop_event=stop_event,
            )
            new_state = build_state(
                response,
                page_token=page_token,
                fingerprint=fingerprint,
                now_ms=now_ms,
                fallback_expiration_ms=now_ms + settings.expiration_seconds * 1000,
                created_at=str(state.get("created_at") or ""),
                previous_channel_id=str(state.get("channel_id") or ""),
            )
            if not has_channel(new_state):
                raise GDriveTreeError("Google 返回的 webhook 渠道信息不完整")
            self.save_data(WEBHOOK_STATE_KEY, new_state)
            logger.info(
                "【GDriveTree】Webhook 渠道已建立："
                f"channel={new_state.get('channel_id')}，"
                f"到期={new_state.get('expiration_ms')}，"
                f"pageToken={'已保存' if page_token else '缺失'}"
            )
            old_channel = str(state.get("channel_id") or "")
            old_resource = str(state.get("resource_id") or "")
            if old_channel and old_resource and old_channel != new_state["channel_id"]:
                try:
                    client.stop_channel(
                        channel_id=old_channel,
                        resource_id=old_resource,
                        stop_event=stop_event,
                    )
                except Exception:
                    logger.warning(
                        "【GDriveTree】停止旧 Webhook 渠道失败，将等待自然过期",
                        exc_info=True,
                    )
        finally:
            client.close()

    def _teardown_webhook(self, stop_event: threading.Event) -> None:
        """停用插件或关闭 webhook 时停止渠道并清理状态。"""
        state = self._load_webhook_state()
        channel_id = str(state.get("channel_id") or "")
        resource_id = str(state.get("resource_id") or "")
        if not channel_id or not resource_id:
            self._clear_webhook_state()
            return
        client = self._new_webhook_client()
        try:
            try:
                client.stop_channel(
                    channel_id=channel_id,
                    resource_id=resource_id,
                    stop_event=stop_event,
                )
            except Exception as err:
                status = int(getattr(err, "status_code", 0) or 0)
                if status not in (404, 410):
                    raise
            self._clear_webhook_state()
            logger.info("【GDriveTree】Webhook 渠道已停止")
        finally:
            client.close()

    def _load_webhook_state(self) -> Dict[str, Any]:
        """读取并归一化 webhook 状态。"""
        try:
            return parse_state(self.get_data(WEBHOOK_STATE_KEY))
        except Exception:
            logger.debug("【GDriveTree】读取 Webhook 状态失败", exc_info=True)
            return empty_state()

    def _save_webhook_error(self, state: Dict[str, Any], error: Any) -> None:
        """保存最近一次 webhook 错误，不破坏已有渠道信息。"""
        try:
            self.save_data(
                WEBHOOK_STATE_KEY,
                merge_error(state, error, int(time.time() * 1000)),
            )
        except Exception:
            logger.debug("【GDriveTree】保存 Webhook 错误状态失败", exc_info=True)

    def _clear_webhook_state(self) -> None:
        """清理 webhook 状态。"""
        try:
            self.del_data(WEBHOOK_STATE_KEY)
            return
        except Exception:
            pass
        try:
            self.save_data(WEBHOOK_STATE_KEY, empty_state())
        except Exception:
            logger.debug("【GDriveTree】清理 Webhook 状态失败", exc_info=True)

    # ------------------------------------------------------------------
    # Kafka 消费
    # ------------------------------------------------------------------
    def kafka_from_scheduler(self) -> None:
        """调度器入口：守护消费者线程，异常退出后自动重启。"""
        if not self._enabled or not self._kafka_enabled:
            return
        runtime = self._kafka_runtime
        if runtime is not None and runtime.is_alive():
            return
        try:
            self._start_kafka_runtime()
        except Exception:
            logger.exception("【GDriveTree】启动 Kafka 消费失败")

    def _start_kafka_runtime(self) -> bool:
        """按当前配置启动 Kafka 消费者。"""
        if not self._enabled or not self._kafka_enabled:
            return False
        runtime = self._kafka_runtime
        if runtime is not None and runtime.is_alive():
            return False
        settings = self._kafka_settings
        problem = settings.validation_error()
        if problem:
            self._save_kafka_status({
                "connected": False,
                "backend": "",
                "last_message_at": "",
                "last_trigger_at": "",
                "processed": 0,
                "skipped": 0,
                "last_error": problem,
            })
            return False
        runtime = ConsumerRuntime(
            settings,
            self._on_kafka_change,
            channel_ids_provider=self._accepted_kafka_channel_ids,
            token_provider=lambda: self._webhook_settings.token,
            on_status=self._save_kafka_status,
        )
        self._kafka_runtime = runtime
        started = runtime.start()
        logger.info(
            "【GDriveTree】Kafka 消费线程已启动："
            f"topic={settings.topic}，group={settings.group_id}"
        )
        return started

    def _accepted_kafka_channel_ids(self) -> List[str]:
        """返回当前认可的通知渠道 ID（含续期重叠与额外配置）。"""
        ids: List[str] = []
        state = self._load_webhook_state()
        for key in ("channel_id", "previous_channel_id"):
            value = str(state.get(key) or "").strip()
            if value and value not in ids:
                ids.append(value)
        for value in self._kafka_settings.extra_channel_ids:
            if value and value not in ids:
                ids.append(value)
        return ids

    def _save_kafka_status(self, status: Dict[str, Any]) -> None:
        """持久化消费者状态供页面与 API 展示。"""
        payload = dict(status or {})
        payload["time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            self.save_data(KAFKA_STATUS_KEY, payload)
        except Exception:
            logger.debug("【GDriveTree】保存 Kafka 状态失败", exc_info=True)

    def _on_kafka_change(self, notification: Dict[str, Any]) -> bool:
        """Kafka 通知回调：交给增量入树。"""
        return self._run_changes_ingest(notification)

    def api_kafka_status(self) -> Dict[str, Any]:
        """返回 Kafka 消费状态，不暴露密码。"""
        runtime = self._kafka_runtime
        if runtime is not None:
            data = runtime.snapshot()
        else:
            raw = self.get_data(KAFKA_STATUS_KEY)
            data = dict(raw) if isinstance(raw, dict) else {}
        settings = self._kafka_settings
        data.update({
            "enabled": bool(self._kafka_enabled),
            "brokers": list(settings.brokers),
            "topic": settings.topic,
            "group_id": settings.group_id,
            "client_id": settings.client_id,
            "security_protocol": settings.security_protocol,
            "extra_channel_ids": list(settings.extra_channel_ids),
            "channel_ids": self._accepted_kafka_channel_ids(),
            "config_error": settings.validation_error(),
        })
        return {
            "success": True,
            "message": "Kafka 状态已刷新",
            "data": data,
        }

    # ------------------------------------------------------------------
    # 增量入树
    # ------------------------------------------------------------------
    def _load_changes_cursor(self) -> Dict[str, Any]:
        """读取增量游标。"""
        try:
            return parse_cursor(self.get_data(CHANGES_CURSOR_KEY))
        except Exception:
            logger.debug("【GDriveTree】读取增量游标失败", exc_info=True)
            return empty_cursor()

    def _save_changes_cursor(self, cursor: Dict[str, Any]) -> None:
        """持久化增量游标。"""
        try:
            self.save_data(CHANGES_CURSOR_KEY, dict(cursor))
        except Exception:
            logger.debug("【GDriveTree】保存增量游标失败", exc_info=True)

    def _run_changes_ingest(self, notification: Dict[str, Any]) -> bool:
        """
        按通知拉取 changes.list 并增量写树。

        :param notification: Kafka 通知
        :return: True 成功；False 需要重试
        """
        if not self._enabled:
            return False
        if not self._refresh_lock.acquire(blocking=False):
            logger.info("【GDriveTree】全量刷新进行中，增量同步稍后重试")
            return False
        # 刷新线程可能在两次增量之间替换实例事件；本次同步固定使用同一个
        # 事件，避免中途被替换后丢失取消信号。
        stop_event = self._stop_event
        cursor = self._load_changes_cursor()
        client: Optional[GDriveTreeClient] = None
        fallback_reason = ""
        try:
            source = self._read_source_config()
            client = GDriveTreeClient(
                client_id=source["client_id"],
                client_secret=source["client_secret"],
                refresh_token=source["refresh_token"],
            )
            token = resolve_cursor(
                cursor, self._load_webhook_state(), notification,
            )
            if not token:
                logger.warning(
                    "【GDriveTree】增量同步缺少游标，已重新获取；"
                    "之前的变更可能遗漏"
                )
                token = client.get_start_page_token(
                    stop_event=stop_event,
                )
            settings = self._kafka_settings
            changes, new_token = client.list_changes(
                page_token=token,
                page_size=1000,
                max_pages=settings.max_changes_pages,
                stop_event=stop_event,
            )
            self._log_changes_received(changes, notification)
            if len(changes) > settings.max_changes:
                raise _ChangesFallbackRequired(
                    f"单次变更数 {len(changes)} 超过上限 {settings.max_changes}"
                )
            meta = self._load_meta()
            root_id = str(meta.get("root_file_id") or "")
            if not root_id:
                raise _ChangesFallbackRequired("目录树尚无根节点")
            root_path = normalize_root_path(
                meta.get("root_path") or source.get("root_path") or "/"
            )
            skip_stats: Dict[str, int] = {}
            added, updated, removed = self._apply_changes(
                client, changes, root_id, root_path, stats=skip_stats,
            )
            self._recount_meta()
            self._save_changes_cursor(merge_cursor(
                cursor,
                page_token=new_token,
                change_count=len(changes),
                applied={
                    "added": len(added),
                    "updated": len(updated),
                    "removed": len(removed),
                },
                skip_counts=skip_stats,
                error="",
            ))
            change_set = change_from_nodes(
                "changes", added=added, updated=updated, removed=removed,
            )
            detail = f"Kafka 通知 topic={self._kafka_settings.topic or '-'}"
            channel = str((notification or {}).get("channel_id") or "")
            if channel:
                detail += f"，channel={channel[:8]}"
            self._record_ingest(
                "changes", change_set, mode="changes", detail=detail,
            )
            if change_set.full or change_set.node_count:
                self._publish_tree_change(change_set)
            logger.info(
                f"【GDriveTree】增量入树完成：变更={len(changes)}，"
                f"新增={len(added)}，更新={len(updated)}，删除={len(removed)}；"
                f"跳过原因：{self._format_skip_stats(skip_stats)}"
            )
            return True
        except GDriveTreeCancelled:
            logger.info("【GDriveTree】增量同步已中止")
            return False
        except _ChangesFallbackRequired as err:
            fallback_reason = str(err)
            self._save_changes_cursor(merge_cursor(cursor, error=fallback_reason))
            logger.warning(f"【GDriveTree】增量同步回退全量刷新：{fallback_reason}")
            return False
        except GDriveTreeChangesTruncated as err:
            # 分页超限/分页结构异常无法安全应用半批，回退全量刷新重建游标。
            fallback_reason = str(err)
            self._save_changes_cursor(merge_cursor(cursor, error=fallback_reason))
            logger.warning(f"【GDriveTree】增量同步回退全量刷新：{fallback_reason}")
            return False
        except GDriveTreeError as err:
            status = int(getattr(err, "status_code", 0) or 0)
            if status in (400, 404, 410):
                fallback_reason = f"changes.list HTTP {status}：{err}"
                self._save_changes_cursor(
                    merge_cursor(cursor, error=fallback_reason)
                )
                logger.warning(
                    f"【GDriveTree】增量游标无效，回退全量刷新：{err}"
                )
                return False
            self._save_changes_cursor(merge_cursor(cursor, error=str(err)))
            logger.warning(f"【GDriveTree】增量同步失败：{err}")
            return False
        except Exception as err:
            logger.exception("【GDriveTree】增量同步出现未预期错误")
            self._save_changes_cursor(merge_cursor(cursor, error=str(err)))
            return False
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            try:
                self._refresh_lock.release()
            except RuntimeError:
                pass
            if fallback_reason and not stop_event.is_set():
                try:
                    self.start_refresh(trigger="fallback")
                except Exception:
                    logger.exception("【GDriveTree】启动回退全量刷新失败")

    def _apply_changes(
        self,
        client: GDriveTreeClient,
        changes: List[Dict[str, Any]],
        root_id: str,
        root_path: str,
        stats: Optional[Dict[str, int]] = None,
    ) -> Tuple[List[TreeNodeData], List[TreeNodeData], List[Tuple[str, str]]]:
        """在单事务内应用一批变更；``stats`` 用于统计跳过原因。"""
        added: List[TreeNodeData] = []
        updated: List[TreeNodeData] = []
        removed: List[Tuple[str, str]] = []
        now = datetime.now()
        with self._session() as session:
            for change in changes:
                if not isinstance(change, dict):
                    self._bump_stat(stats, "invalid_payload")
                    continue
                if str(change.get("changeType") or "") != "file":
                    self._bump_stat(stats, "non_file")
                    continue
                file_id = str(change.get("fileId") or "").strip()
                if bool(change.get("removed")):
                    if file_id:
                        if self._find_shortcut_row_by_target(
                            session, file_id,
                        ) is not None:
                            raise _ChangesFallbackRequired(
                                "快捷方式目标被删除，需要全量刷新"
                            )
                        self._remove_change_node(
                            session, file_id, removed, stats=stats,
                        )
                    else:
                        self._bump_stat(stats, "no_id")
                    continue
                raw = change_file(change)
                if not isinstance(raw, dict):
                    self._bump_stat(stats, "no_file")
                    continue
                node_id = str(raw.get("id") or file_id).strip()
                if not node_id:
                    self._bump_stat(stats, "no_id")
                    continue
                if is_change_removal(change, include_trashed=self._include_trashed):
                    if self._find_shortcut_row_by_target(
                        session, node_id,
                    ) is not None:
                        raise _ChangesFallbackRequired(
                            "快捷方式目标进入回收站，需要全量刷新"
                        )
                    self._remove_change_node(
                        session, node_id, removed, stats=stats,
                    )
                    continue
                if node_id == root_id:
                    raise _ChangesFallbackRequired("根节点自身发生变化")
                if self._find_shortcut_row_by_target(session, node_id) is not None:
                    raise _ChangesFallbackRequired(
                        "快捷方式目标发生变化，需要全量刷新"
                    )
                if str(raw.get("mimeType") or "") == SHORTCUT_MIME:
                    raise _ChangesFallbackRequired("快捷方式变更需要全量刷新")
                resolved = self._resolve_change_parent(
                    session, client, raw, root_id, root_path, now,
                    added, updated,
                )
                if resolved is None:
                    # 不在当前目录树根范围内；若节点曾在本树中，说明已被移出根范围。
                    if self._find_change_row(session, node_id) is not None:
                        self._remove_change_node(
                            session, node_id, removed, stats=stats,
                        )
                    else:
                        self._bump_stat(stats, "outside_root")
                    continue
                parent_path, parent_id, parent_depth = resolved
                node = node_from_file(
                    raw,
                    parent_path=parent_path,
                    parent_id=parent_id,
                    depth=parent_depth + 1,
                )
                if node is None:
                    self._bump_stat(stats, "invalid_node")
                    continue
                self._upsert_change_node(
                    session, node, now, added, updated, stats=stats,
                )
            session.commit()
        added = self._dedupe_nodes(added)
        updated = self._dedupe_nodes(updated)
        self._log_tree_debug(
            "changes",
            added=added,
            updated=updated,
            removed=removed,
        )
        return added, updated, removed

    @staticmethod
    def _bump_stat(stats: Optional[Dict[str, int]], reason: str) -> None:
        """累加跳过原因统计。"""
        if stats is not None:
            stats[reason] = int(stats.get(reason, 0)) + 1

    def _resolve_change_parent(
        self,
        session: Any,
        client: GDriveTreeClient,
        raw: Dict[str, Any],
        root_id: str,
        root_path: str,
        now: datetime,
        added: List[TreeNodeData],
        updated: List[TreeNodeData],
    ) -> Optional[Tuple[str, str, int]]:
        """解析变更文件的父路径；不在根范围内时返回 None。"""
        parents = parent_ids(raw)
        if not parents:
            return None
        for parent_id in parents:
            if parent_id == root_id:
                return root_path, root_id, 0
            context = self._tree_parent_context(session, parent_id)
            if context is not None:
                return context
        current = parents[0]
        chain: List[Dict[str, Any]] = []
        seen: set[str] = set()
        base_id = ""
        base_path = ""
        base_depth = 0
        reached = False
        while current and current not in seen and len(chain) < 20:
            if current == root_id:
                base_id = root_id
                base_path = root_path
                base_depth = 0
                reached = True
                break
            context = self._tree_parent_context(session, current)
            if context is not None:
                base_path, base_id, base_depth = context
                reached = True
                break
            seen.add(current)
            meta = client.get_file(
                current,
                fields="id,name,mimeType,parents,shortcutDetails",
            )
            if str(meta.get("mimeType") or "") == SHORTCUT_MIME:
                raise _ChangesFallbackRequired("父链包含快捷方式")
            chain.append(meta)
            ancestors = parent_ids(meta)
            if not ancestors:
                # 到达 My Drive 顶层仍未连接根节点，说明不在树范围内
                return None
            for parent_id in ancestors:
                if parent_id == root_id:
                    base_id = root_id
                    base_path = root_path
                    base_depth = 0
                    reached = True
                    break
                context = self._tree_parent_context(session, parent_id)
                if context is not None:
                    base_path, base_id, base_depth = context
                    reached = True
                    break
            if reached:
                break
            current = ancestors[0]
        if not reached:
            raise _ChangesFallbackRequired("父链超过 20 层或无法连接根节点")
        parent_id = base_id
        parent_path = base_path
        depth = base_depth
        for meta in reversed(chain):
            node = node_from_file(
                meta,
                parent_path=parent_path,
                parent_id=parent_id,
                depth=depth + 1,
            )
            if node is None:
                raise _ChangesFallbackRequired("父链元数据不完整")
            self._upsert_change_node(session, node, now, added, updated)
            parent_id = node.file_id
            parent_path = node.path
            depth = node.depth
        return parent_path, parent_id, depth

    def _tree_parent_context(
        self,
        session: Any,
        parent_id: str,
    ) -> Optional[Tuple[str, str, int]]:
        """
        把父 ID 解析为树中的父上下文。

        优先匹配 ``tree_node.file_id``；如果没有，再检查它是否是某个
        快捷方式的目标目录。快捷方式展开后，子节点的 ``parent_file_id``
        指向快捷方式节点，因此团队盘目标目录下的变更要按快捷方式路径处理。
        """
        row = self._find_change_row(session, parent_id)
        if row is not None:
            return row.path, row.file_id, int(row.depth or 0)
        shortcut = self._find_shortcut_row_by_target(session, parent_id)
        if shortcut is not None:
            return shortcut.path, shortcut.file_id, int(shortcut.depth or 0)
        return None

    @staticmethod
    def _find_shortcut_row_by_target(
        session: Any,
        target_id: str,
    ) -> Optional[TreeNode]:
        """按快捷方式的目标目录 ID 查找快捷方式节点。"""
        text = str(target_id or "").strip()
        if not text:
            return None
        return session.scalar(
            select(TreeNode)
            .where(TreeNode.shortcut_target_id == text)
            .order_by(TreeNode.depth.asc(), TreeNode.id.asc())
            .limit(1)
        )

    @staticmethod
    def _find_change_row(session: Any, file_id: str) -> Optional[TreeNode]:
        """按 file_id 查节点。"""
        return session.scalar(
            select(TreeNode).where(TreeNode.file_id == file_id).limit(1)
        )

    def _upsert_change_node(
        self,
        session: Any,
        node: TreeNodeData,
        now: datetime,
        added: List[TreeNodeData],
        updated: List[TreeNodeData],
        stats: Optional[Dict[str, int]] = None,
    ) -> None:
        """按 file_id 新增或更新节点；目录路径变化时重写后代。"""
        row = self._find_change_row(session, node.file_id)
        if row is None:
            session.add(TreeNode(**self._node_values(node, now)))
            added.append(node)
            return
        if not self._node_changed(row, node):
            self._bump_stat(stats, "unchanged")
            return
        old_path = str(row.path or "")
        old_depth = int(row.depth or 0)
        values = self._node_values(node, now)
        values.pop("created_at", None)
        for key, value in values.items():
            setattr(row, key, value)
        updated.append(node)
        if node.is_dir and old_path and old_path != node.path:
            self._rewrite_descendants(
                session,
                old_path,
                node.path,
                int(node.depth or 0) - old_depth,
                updated,
            )

    def _rewrite_descendants(
        self,
        session: Any,
        old_path: str,
        new_path: str,
        depth_delta: int,
        updated: List[TreeNodeData],
    ) -> None:
        """目录移动/重命名后重写后代路径与深度。"""
        old_prefix = subtree_prefix(old_path)
        new_prefix = subtree_prefix(new_path)
        pattern = self._escape_like(old_prefix) + "%"
        rows = list(session.scalars(
            select(TreeNode).where(TreeNode.path.like(pattern, escape="\\"))
        ))
        change_time = datetime.now()
        for row in rows:
            rewritten = rewrite_subtree_path(
                row.path,
                old_prefix=old_prefix,
                new_prefix=new_prefix,
            )
            if rewritten is None:
                continue
            row.path = rewritten
            row.depth = max(0, int(row.depth or 0) + int(depth_delta))
            row.updated_at = change_time
            updated.append(self._row_to_node_data(row))

    def _remove_change_node(
        self,
        session: Any,
        file_id: str,
        removed: List[Tuple[str, str]],
        stats: Optional[Dict[str, int]] = None,
    ) -> None:
        """删除节点及其子树。"""
        rows = self._collect_subtree(session, file_id)
        if not rows:
            self._bump_stat(stats, "not_in_tree")
            return
        ids = [int(row.id) for row in rows]
        for row in rows:
            removed.append((row.file_id, row.path))
        for start in range(0, len(ids), 500):
            session.execute(
                delete(TreeNode).where(
                    TreeNode.id.in_(ids[start: start + 500])
                )
            )

    def _collect_subtree(self, session: Any, file_id: str) -> List[TreeNode]:
        """按 parent_file_id 迭代收集子树。"""
        root = self._find_change_row(session, file_id)
        if root is None:
            return []
        rows = [root]
        frontier = [file_id]
        seen = {file_id}
        while frontier:
            children: List[TreeNode] = []
            # 分批查询，避免超宽目录触发后端绑定变量上限。
            for start in range(0, len(frontier), 500):
                children.extend(session.scalars(
                    select(TreeNode).where(
                        TreeNode.parent_file_id.in_(
                            frontier[start: start + 500]
                        )
                    )
                ))
            next_frontier: List[str] = []
            for child in children:
                if child.file_id in seen:
                    continue
                seen.add(child.file_id)
                rows.append(child)
                next_frontier.append(child.file_id)
            frontier = next_frontier
        return rows

    @staticmethod
    def _row_to_node_data(row: TreeNode) -> TreeNodeData:
        """把数据库行转换为节点数据。"""
        return TreeNodeData(
            file_id=row.file_id,
            parent_file_id=row.parent_file_id or "",
            name=row.name,
            mime_type=row.mime_type,
            is_dir=bool(row.is_dir),
            size=int(row.size or 0),
            modified_time=float(row.modified_time or 0),
            created_time=float(row.created_time or 0),
            path=row.path,
            depth=int(row.depth or 0),
            md5=row.md5 or "",
            trashed=bool(row.trashed),
            shortcut_target_id=row.shortcut_target_id or "",
        )

    @staticmethod
    def _dedupe_nodes(nodes: List[TreeNodeData]) -> List[TreeNodeData]:
        """按 file_id 去重，后者覆盖前者。"""
        result: Dict[str, TreeNodeData] = {}
        for node in nodes:
            result[node.file_id] = node
        return list(result.values())

    @staticmethod
    def _escape_like(text: str) -> str:
        """转义 SQL LIKE 通配符。"""
        return (
            str(text)
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )

    def api_changes_status(self) -> Dict[str, Any]:
        """返回增量同步状态，不暴露 pageToken 明文。"""
        cursor = self._load_changes_cursor()
        webhook_state = self._load_webhook_state()
        cursor_token = bool(cursor.get("page_token"))
        webhook_token = bool(webhook_state.get("page_token"))
        return {
            "success": True,
            "message": "增量状态已刷新",
            "data": {
                "page_token_present": cursor_token,
                "webhook_token_present": webhook_token,
                "effective_token_present": cursor_token or webhook_token,
                "cursor_source": (
                    "changes_cursor"
                    if cursor_token
                    else ("webhook_state" if webhook_token else "")
                ),
                "updated_at": cursor.get("updated_at") or "",
                "last_sync_at": cursor.get("last_sync_at") or "",
                "last_change_count": int(
                    cursor.get("last_change_count") or 0
                ),
                "last_error": cursor.get("last_error") or "",
            },
        }

    # ------------------------------------------------------------------
    # 刷新编排
    # ------------------------------------------------------------------
    def start_refresh(self, trigger: str = "manual") -> bool:
        """
        启动后台刷新线程。

        :param trigger: 触发来源（manual/scheduler/fallback），用于监控日志
        :return: True 已启动；False 已有刷新任务
        """
        if not self._enabled:
            return False
        if not self._refresh_lock.acquire(blocking=False):
            return False
        event = threading.Event()
        try:
            self._stop_event = event
            # 先同步写 running，避免页面在后台线程启动前读到旧状态
            self._write_meta(
                status="running",
                source_plugin_id=self._source_plugin_id,
                last_started_at=datetime.now(),
                last_finished_at=None,
                error="",
            )
            thread = threading.Thread(
                target=contextvars.copy_context().run,
                args=(self._run_refresh, event, self._refresh_lock, trigger),
                name="GDriveTree-refresh",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return True
        except Exception:
            try:
                self._refresh_lock.release()
            except RuntimeError:
                pass
            raise

    def _run_refresh(
        self,
        stop_event: threading.Event,
        lock: threading.Lock,
        trigger: str = "manual",
    ) -> None:
        """刷新线程主体；成功替换节点，失败保留旧数据。"""
        started = time.monotonic()
        cursor_token = ""
        try:
            if stop_event.is_set():
                raise GDriveTreeCancelled("刷新已中止")
            source = self._read_source_config()
            logger.info(
                f"【GDriveTree】开始刷新：源插件={self._source_plugin_id}，"
                f"根={source['root_folder_id']}"
            )
            client = GDriveTreeClient(
                client_id=source["client_id"],
                client_secret=source["client_secret"],
                refresh_token=source["refresh_token"],
            )
            self._client = client
            try:
                root = self._resolve_root(client, source)
                logger.info(
                    f"【GDriveTree】根解析：id={root.file_id} name={root.name} "
                    f"corpora={root.corpora} drive={root.drive_id or '-'}"
                )
                if self._kafka_enabled and not stop_event.is_set():
                    try:
                        # 先取游标再全量拉取：快照期间发生的变更会由下一次
                        # changes.list 覆盖，重复应用由 upsert 幂等兜底。
                        cursor_token = client.get_start_page_token(
                            stop_event=stop_event,
                        )
                    except Exception:
                        logger.debug(
                            "【GDriveTree】全量刷新前获取增量游标失败",
                            exc_info=True,
                        )
                files, pages = client.list_all(
                    corpora=root.corpora,
                    drive_id=root.drive_id,
                    include_trashed=self._include_trashed,
                    max_pages=self._max_pages,
                    max_files=self._max_nodes,
                    stop_event=stop_event,
                )
            finally:
                client.close()
                if self._client is client:
                    self._client = None
            if stop_event.is_set():
                raise GDriveTreeCancelled("刷新已中止")
            nodes, stats = build_tree(
                files,
                root_id=root.file_id,
                root_name=root.name,
                root_path=source["root_path"],
                max_nodes=self._max_nodes,
                skip_trashed=not self._include_trashed,
            )
            if stop_event.is_set():
                raise GDriveTreeCancelled("刷新已中止")
            duration = time.monotonic() - started
            self._save_snapshot(
                nodes, stats, root, source, pages, duration, trigger=trigger,
            )
            if cursor_token:
                self._save_changes_cursor(merge_cursor(
                    self._load_changes_cursor(),
                    page_token=cursor_token,
                    error="",
                ))
            logger.info(
                f"【GDriveTree】刷新完成：节点={stats.node_count}，目录="
                f"{stats.dir_count}，文件={stats.file_count}，拉取元数据="
                f"{len(files)}，页数={pages}，耗时={duration:.1f}s"
            )
        except GDriveTreeCancelled as err:
            logger.info(f"【GDriveTree】刷新已中止：{err}")
            self._safe_failed("cancelled", str(err))
        except GDriveTreeAuthError as err:
            logger.warning(f"【GDriveTree】授权失败：{err}")
            self._safe_failed("failed", str(err))
        except GDriveTreeError as err:
            logger.warning(f"【GDriveTree】刷新失败：{err}")
            self._safe_failed("failed", str(err))
        except Exception as err:  # pragma: no cover - 兜底
            logger.exception("【GDriveTree】刷新出现未预期错误")
            if stop_event.is_set():
                self._safe_failed("cancelled", "刷新已中止")
            else:
                self._safe_failed("failed", f"未预期错误：{err}")
        finally:
            try:
                lock.release()
            except RuntimeError:
                pass

    def _read_source_config(self) -> Dict[str, str]:
        """读取并校验 GDriveStorage 配置。"""
        raw = self.get_config(self._source_plugin_id)
        if not isinstance(raw, dict):
            raise GDriveTreeAuthError(
                f"未找到插件 {self._source_plugin_id} 的配置；"
                "请先启用并完成 GDriveStorage 授权"
            )
        missing = [
            label
            for key, label in (
                ("client_id", "client_id"),
                ("client_secret", "client_secret"),
                ("refresh_token", "refresh_token"),
            )
            if not str(raw.get(key) or "").strip()
        ]
        if missing:
            raise GDriveTreeAuthError(
                f"插件 {self._source_plugin_id} 缺少 {'、'.join(missing)}；"
                "请先在 GDriveStorage 完成授权"
            )
        return {
            "client_id": str(raw.get("client_id") or "").strip(),
            "client_secret": str(raw.get("client_secret") or "").strip(),
            "refresh_token": str(raw.get("refresh_token") or "").strip(),
            "root_folder_id": _extract_drive_id(raw.get("root_folder_id")) or "root",
            "root_path": str(raw.get("root_path") or DEFAULT_ROOT_PATH).strip() or DEFAULT_ROOT_PATH,
            "use_shared_drive": str(raw.get("use_shared_drive") or ""),
            "shared_drive_id": _extract_drive_id(raw.get("shared_drive_id")),
        }

    def _resolve_root(self, client: GDriveTreeClient, source: Dict[str, str]) -> RootInfo:
        """按 GDriveStorage 配置解析真实根；共享盘根不可用时回退账号根。"""
        root_folder_id = source["root_folder_id"]
        fallback_name = PurePosixPath(
            normalize_root_path(source["root_path"])
        ).name or "/"
        use_shared = source.get("use_shared_drive") in {"True", "true", "1"}
        shared_drive_id = source.get("shared_drive_id") or ""
        if use_shared and shared_drive_id and root_folder_id == "root":
            # 共享盘根不可用时直接失败，避免把账号根误标成共享盘目录树
            return client.resolve_root(shared_drive_id, fallback_name=fallback_name)
        return client.resolve_root(root_folder_id, fallback_name=fallback_name)

    # ------------------------------------------------------------------
    # 归档增量
    # ------------------------------------------------------------------
    @eventmanager.register(EventType.TransferComplete)
    def on_transfer_complete(self, event: Event) -> None:
        """监听整理完成事件，实时把 Google Drive 目标加入目录树。"""
        if not self._enabled or not self._archive_watch:
            return
        try:
            data = event.event_data
            transferinfo = getattr(data, "transferinfo", None)
            target = getattr(transferinfo, "target_item", None) if transferinfo else None
            if target is None and transferinfo is not None:
                target = getattr(transferinfo, "target_diritem", None)
            if target is None:
                return
            storage = str(getattr(target, "storage", "") or "")
            if storage not in self._gdrive_storage_names():
                return
            file_id = str(
                getattr(target, "fileid", "") or getattr(target, "file_id", "") or ""
            )
            path = str(getattr(target, "path", "") or "")
            history_id = int(getattr(data, "transfer_history_id", 0) or 0)
        except Exception:
            logger.debug("【GDriveTree】解析整理完成事件失败", exc_info=True)
            return
        if not file_id and not path:
            return
        threading.Thread(
            target=contextvars.copy_context().run,
            args=(
                self._handle_event_target,
                file_id,
                path,
                history_id,
                storage,
            ),
            name="GDriveTree-archive-event",
            daemon=True,
        ).start()

    def _gdrive_storage_names(self) -> set:
        """返回目标存储可能使用的标识（类型、显示名与实例 ID）。"""
        raw = self.get_config(self._source_plugin_id)
        display = ""
        if isinstance(raw, dict):
            display = str(raw.get("display_name") or "").strip()
        names = {GDRIVE_STORAGE_TYPE}
        if display:
            names.add(display)
        names.update(_gdrive_storage_instance_ids(display))
        return names

    def _handle_event_target(
        self,
        file_id: str,
        path: str,
        history_id: int,
        storage: str = "",
    ) -> None:
        """处理单条整理完成事件。"""
        if not self._archive_lock.acquire(blocking=False):
            logger.info("【GDriveTree】归档处理繁忙，事件交由定时轮询补偿")
            return
        client: Optional[GDriveTreeClient] = None
        try:
            source = self._read_source_config()
            client = GDriveTreeClient(
                client_id=source["client_id"],
                client_secret=source["client_secret"],
                refresh_token=source["refresh_token"],
            )
            root = self._resolve_root(client, source)
            nodes = self._resolve_archive_nodes(
                client, root, source, file_id=file_id, path=path
            )
            archive_detail = f"整理完成事件 → {path or file_id}"
            self._upsert_nodes(nodes, detail=archive_detail)
            self._link_update(
                history_id, path, storage, file_id, "done", len(nodes), ""
            )
            self._recount_meta()
            logger.info(
                f"【GDriveTree】归档事件已入树：{path or file_id}，节点={len(nodes)}"
            )
        except GDriveTreePartialError as err:
            self._upsert_nodes(
                err.nodes, detail=f"整理完成事件 → {path or file_id}（部分补齐）",
            )
            logger.warning(
                f"【GDriveTree】归档事件未完成：{path or file_id} - {err}"
                f"（已补建 {len(err.nodes)} 个上层目录）"
            )
            self._link_update(
                history_id, path, storage, file_id, "failed", len(err.nodes), str(err)
            )
        except Exception as err:
            logger.warning(f"【GDriveTree】归档事件处理失败：{path or file_id} - {err}")
            self._link_update(history_id, path, storage, file_id, "failed", 0, str(err))
        finally:
            if client is not None:
                client.close()
            self._archive_lock.release()

    def scan_archive_from_scheduler(self) -> None:
        """调度器入口：只启动后台扫描，立即返回。"""
        if not self._enabled or not self._archive_watch:
            return
        try:
            if not self.start_archive_scan():
                logger.info("【GDriveTree】归档扫描跳过：已有任务在运行")
        except Exception:
            logger.exception("【GDriveTree】启动归档扫描失败")

    def start_archive_scan(self) -> bool:
        """启动后台归档扫描。"""
        if not self._enabled or not self._archive_watch:
            return False
        if self._archive_lock.locked():
            return False
        thread = threading.Thread(
            target=contextvars.copy_context().run,
            args=(self.scan_archive,),
            name="GDriveTree-archive",
            daemon=True,
        )
        self._archive_thread = thread
        thread.start()
        return True

    def scan_archive(self) -> Dict[str, Any]:
        """对比宿主归档记录与 archive_link，把缺失的目标增量加入目录树。"""
        result: Dict[str, Any] = {
            "scanned": 0,
            "processed": 0,
            "skipped": 0,
            "failed": 0,
            "busy": False,
        }
        if not self._enabled or not self._archive_watch:
            return result
        if not self._archive_lock.acquire(blocking=False):
            result["busy"] = True
            return result
        client: Optional[GDriveTreeClient] = None
        try:
            source = self._read_source_config()
            client = GDriveTreeClient(
                client_id=source["client_id"],
                client_secret=source["client_secret"],
                refresh_token=source["refresh_token"],
            )
            root = self._resolve_root(client, source)
            done, retries = self._archive_link_state()
            archive = ArchiveSource(self._gdrive_storage_names())
            for record in archive.iter_records(page_size=200, max_pages=200):
                result["scanned"] += 1
                if record.history_id and record.history_id in done:
                    result["skipped"] += 1
                    continue
                if record.history_id and retries.get(record.history_id, 0) >= ARCHIVE_MAX_RETRIES:
                    result["skipped"] += 1
                    continue
                if result["processed"] >= ARCHIVE_SCAN_LIMIT:
                    break
                archive_detail = (
                    f"归档记录 #{record.history_id} → {record.dest or '-'}"
                )
                try:
                    nodes = self._nodes_for_archive_record(client, root, source, record)
                    self._upsert_nodes(nodes, detail=archive_detail)
                    self._link_update(
                        record.history_id,
                        record.dest,
                        record.dest_storage,
                        ArchiveSource.target_file_id(record),
                        "done",
                        len(nodes),
                        "",
                    )
                    result["processed"] += 1
                except GDriveTreePartialError as err:
                    # 目标文件确实不在云端（常见于宿主伪造成交的整理记录）：
                    # 已确认存在的上层目录照样入树，记录仍标失败便于排查。
                    result["failed"] += 1
                    self._upsert_nodes(
                        err.nodes, detail=f"{archive_detail}（部分补齐）",
                    )
                    logger.warning(
                        f"【GDriveTree】归档记录 {record.history_id} 入树未完成：{err}"
                        f"（已补建 {len(err.nodes)} 个上层目录）"
                    )
                    self._link_update(
                        record.history_id,
                        record.dest,
                        record.dest_storage,
                        ArchiveSource.target_file_id(record),
                        "failed",
                        len(err.nodes),
                        str(err),
                    )
                except Exception as err:
                    result["failed"] += 1
                    logger.warning(
                        f"【GDriveTree】归档记录 {record.history_id} 入树失败：{err}"
                    )
                    self._link_update(
                        record.history_id,
                        record.dest,
                        record.dest_storage,
                        ArchiveSource.target_file_id(record),
                        "failed",
                        0,
                        str(err),
                    )
            if result["processed"]:
                self._recount_meta()
            self._save_archive_status(result)
            if result["processed"] or result["failed"]:
                logger.info(f"【GDriveTree】归档扫描完成：{result}")
            return result
        except Exception as err:
            logger.warning(f"【GDriveTree】归档扫描失败：{err}")
            result["error"] = str(err)
            self._save_archive_status(result)
            return result
        finally:
            if client is not None:
                client.close()
            self._archive_lock.release()

    def _archive_target_paths(self, record: ArchiveRecord) -> List[str]:
        """
        从归档记录提取目标文件路径。

        宿主历史里的 ``dest`` 是 ``target_item.path``（通常是目标文件路径），
        ``files`` 是处理文件清单（可能是源路径）。不能把源文件名拼到目标文件路径后。
        """
        item = record.dest_fileitem or {}
        dest = str(record.dest or "").strip().replace("\\", "/")
        item_path = str(item.get("path") or "").strip().replace("\\", "/")
        dest_path = item_path or dest
        files = [
            str(path).strip().replace("\\", "/")
            for path in record.files
            if str(path).strip()
        ]
        if not dest_path:
            return _dedupe_paths(files)
        item_type = str(item.get("type") or "").lower()
        if (
            dest_path.endswith("/")
            or item_type in ("dir", "directory", "folder")
            or bool(item.get("is_dir"))
        ):
            is_dir = True
        elif item_type in ("file", ""):
            is_dir = not PurePosixPath(dest_path.rstrip("/")).suffix
        else:
            is_dir = False
        if is_dir:
            base = dest_path.rstrip("/")
            result = [
                self._normalize_archive_path(raw, base)
                for raw in (files or [base])
            ]
            return _dedupe_paths(path for path in result if path)
        dest_path = _as_absolute(dest_path.rstrip("/"))
        base_dir = str(PurePosixPath(dest_path).parent or "/").rstrip("/")
        result = [dest_path]
        for raw in files:
            if not raw or raw == dest_path:
                continue
            if raw.startswith(base_dir + "/"):
                result.append(raw)
            elif not raw.startswith("/"):
                result.append(f"{base_dir}/{raw.lstrip('/')}")
        return _dedupe_paths(result)

    def _nodes_for_archive_record(
        self,
        client: GDriveTreeClient,
        root: RootInfo,
        source: Dict[str, str],
        record: ArchiveRecord,
    ) -> List[TreeNodeData]:
        """把一条归档记录转换为待写入的节点（可能多个文件）。"""
        target_id = ArchiveSource.target_file_id(record)
        errors: List[str] = []
        if target_id:
            try:
                return self._nodes_for_target(
                    client, root, source, file_id=target_id
                )
            except GDriveTreeError as err:
                errors.append(f"按文件 ID {target_id} 解析失败：{err}")
        target_paths = self._archive_target_paths(record)
        merged: Dict[str, TreeNodeData] = {}
        resolved = False
        partial_nodes: List[TreeNodeData] = []
        for path in target_paths:
            try:
                nodes = self._ensure_nodes_for_path(client, path)
            except GDriveTreePartialError as err:
                # 上层目录真实存在，只是目标文件不在云端：先补目录，再记失败
                errors.append(f"按路径 {path} 解析失败：{err}")
                for node in err.nodes:
                    partial_nodes.append(node)
                continue
            except GDriveTreeError as err:
                errors.append(f"按路径 {path} 解析失败：{err}")
                continue
            resolved = True
            for node in nodes:
                merged[node.file_id] = node
        if not resolved:
            message = "；".join(errors[:4]) or "归档记录缺少目标文件信息"
            if partial_nodes:
                raise GDriveTreePartialError(message, partial_nodes)
            raise GDriveTreeError(message)
        return sorted(merged.values(), key=lambda node: (node.depth, node.path))

    @staticmethod
    def _normalize_archive_path(raw_path: str, dest: str) -> str:
        """把归档记录中的路径统一成以 / 开头的绝对路径。"""
        text = str(raw_path or "").strip().replace("\\", "/")
        if not text:
            return ""
        base = str(dest or "").strip().replace("\\", "/")
        if base:
            base = base.rstrip("/")
            if not text.startswith("/"):
                text = base + "/" + text.lstrip("/")
            elif not (text == base or text.startswith(base + "/")):
                # files 里可能是源路径；按文件名落到目标目录下
                text = base + "/" + PurePosixPath(text).name
        if not text.startswith("/"):
            text = "/" + text
        return text

    def _nodes_for_target(
        self,
        client: GDriveTreeClient,
        root: RootInfo,
        source: Dict[str, str],
        *,
        file_id: str = "",
        path: str = "",
    ) -> List[TreeNodeData]:
        """按 fileid 或虚拟路径获取目标元数据并构建父链节点。"""
        meta: Optional[Dict[str, Any]] = None
        if file_id:
            meta = client.get_file(file_id, FILE_FIELDS)
        elif path:
            pure = PurePosixPath(path.rstrip("/"))
            name = pure.name
            parent_path = normalize_root_path(str(pure.parent or "/"))
            parent = self._find_parent_node(path)
            if parent is None:
                raise GDriveTreeError(
                    f"父目录不在目录树中：{parent_path}；请先刷新目录树"
                )
            meta, detail = self._find_child_meta(client, parent, name)
            if meta is None:
                raise GDriveTreeError(f"云端未找到目标文件：{path}{detail}")
        if not meta:
            raise GDriveTreeError("缺少目标文件 ID 或路径")
        return self._nodes_from_metadata(client, meta, root, source)

    def _find_child_meta(
        self, client: GDriveTreeClient, anchor: Any, name: str
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        """
        按名称查找目录子项，精确查询失败时回退为归一化比较。

        归档历史与云端可能在全角/半角、大小写、空白或零宽字符上存在差异，
        ``files.list`` 的 ``name =`` 是字符级精确匹配，因此这里在未命中时取回
        子项做等价匹配。只有唯一命中才采用，出现歧义按未找到处理，避免误配。

        :param client: Drive 客户端
        :param anchor: 父目录树节点（使用 ``shortcut_target_id`` 优先）
        :param name: 归档路径中的名称
        :return: ``(云端元数据, 未命中说明)``；唯一命中时元数据非空、说明为空串，
            未命中时元数据为 None，说明可直接拼在调用方的错误信息后
            （候选名或列举失败原因），没有可补充的信息时为空串
        """
        parent_id = str(
            getattr(anchor, "shortcut_target_id", "") or anchor.file_id
        )
        meta = client.find_child(parent_id, name)
        if meta is not None:
            return meta, ""
        try:
            candidates = client.list_children(parent_id)
        except GDriveTreeCancelled:
            raise
        except GDriveTreeError as err:
            logger.debug(
                f"【GDriveTree】列举子项失败（{parent_id}）：{err}", exc_info=True
            )
            return None, f"（列举子项失败：{err}）"
        match = match_child(candidates, name)
        if match.item is not None:
            matched_name = str(match.item.get("name") or "")
            logger.info(
                f"【GDriveTree】名称容错匹配（层级 {match.level}）："
                f"{name} -> {matched_name}"
            )
            return match.item, ""
        if match.ambiguous:
            names = "、".join(match.ambiguous[:5])
            logger.warning(
                f"【GDriveTree】名称匹配存在歧义，未采用：{name} 命中 {names}"
            )
            return None, f"；名称匹配存在歧义，候选：{names}"
        available = candidate_names(candidates, limit=5)
        if available:
            names = "、".join(available)
            logger.info(
                f"【GDriveTree】名称未匹配：{name}；"
                f"目录 {parent_id} 候选：{names}"
            )
            return None, f"；候选：{names}"
        return None, ""

    def _resolve_archive_nodes(
        self,
        client: GDriveTreeClient,
        root: RootInfo,
        source: Dict[str, str],
        *,
        file_id: str = "",
        path: str = "",
    ) -> List[TreeNodeData]:
        """优先按文件 ID 解析；失败后按目录树中的父路径定位目标。"""
        errors: List[str] = []
        partial_nodes: List[TreeNodeData] = []
        if file_id:
            try:
                return self._nodes_for_target(
                    client, root, source, file_id=file_id
                )
            except GDriveTreeError as err:
                errors.append(f"按文件 ID {file_id} 解析失败：{err}")
        if path:
            try:
                return self._ensure_nodes_for_path(client, path)
            except GDriveTreePartialError as err:
                errors.append(f"按路径 {path} 解析失败：{err}")
                partial_nodes.extend(err.nodes)
            except GDriveTreeError as err:
                errors.append(f"按路径 {path} 解析失败：{err}")
        message = "；".join(errors) or "缺少目标文件信息"
        if partial_nodes:
            raise GDriveTreePartialError(message, partial_nodes)
        raise GDriveTreeError(message)

    def _ensure_nodes_for_path(
        self, client: GDriveTreeClient, path: str
    ) -> List[TreeNodeData]:
        """
        按树路径逐段补齐缺失目录，并返回新建节点。

        从树根节点开始：路径段已存在于树中则直接下钻；缺失时用父节点的
        Drive ID 查询子项并新建。快捷方式目录使用其目标目录 ID 查询，
        因此真实父链不在树根下也能入树；遇到已存在节点即停止补建。

        最后一段是文件且云端没有时，已确认存在的上层目录仍会返回：
        整理记录里的「成功」可能只是宿主伪造的元数据（上传失败但历史仍写成功），
        此时把真实存在的目录补进树里，避免整个季度目录长期缺失。
        """
        text = str(path or "").strip()
        if not text:
            raise GDriveTreeError("目标路径为空")
        meta = self._load_meta()
        root_path = normalize_root_path(meta.get("root_path") or "/")
        root_node = self._find_node_by_path(root_path)
        if root_node is None:
            raise GDriveTreeError("目录树根节点不存在，请先刷新目录树")
        segments = self._relative_path_segments(text, root_node, root_path)
        if not segments:
            raise GDriveTreeError(f"目标路径为空：{path}")
        anchor: Any = root_node
        nodes: List[TreeNodeData] = []
        for index, segment in enumerate(segments):
            is_last = index == len(segments) - 1
            existing = self._find_node_by_path(
                _join_child_path(anchor.path, segment, True)
            )
            if existing is None:
                existing = self._find_node_by_path(
                    _join_child_path(anchor.path, segment, False)
                )
            if existing is not None:
                if not is_last and not existing.is_dir:
                    raise GDriveTreeError(f"路径段不是目录：{existing.path}")
                anchor = existing
                continue
            child, detail = self._find_child_meta(client, anchor, segment)
            if child is None:
                message = f"云端未找到路径段：{anchor.path}{segment}{detail}"
                if nodes and is_last:
                    # 上层目录已确认存在，只是目标文件不在云端：
                    # 整理记录里的「成功」可能来自宿主伪造的元数据，
                    # 把真实存在的目录补进树，文件缺失照实记为失败。
                    raise GDriveTreePartialError(
                        f"目标文件不在云端（可能是整理时上传未真正完成）："
                        f"{anchor.path}{segment}{detail}",
                        nodes,
                    )
                raise GDriveTreeError(message)
            node = self._node_from_child_meta(anchor, child, segment)
            if not is_last and not node.is_dir:
                raise GDriveTreeError(f"路径段不是目录：{node.path}")
            nodes.append(node)
            anchor = node
        return nodes

    def _relative_path_segments(
        self, path: str, root_node: TreeNode, root_path: str
    ) -> List[str]:
        """把归档路径转换为相对树根节点的路径段。"""
        segments = [part for part in PurePosixPath(path).parts if part != "/"]
        if not segments:
            return []
        candidates: List[List[str]] = []
        if path.startswith(root_path):
            tail = path[len(root_path):].strip("/")
            candidates.append([part for part in tail.split("/") if part])
        for start in range(1, len(segments)):
            candidate = "/" + "/".join(segments[start:])
            if not candidate.startswith(root_path):
                continue
            tail = candidate[len(root_path):].strip("/")
            candidates.append([part for part in tail.split("/") if part])
        for candidate in candidates:
            if not candidate:
                continue
            child = _join_child_path(root_node.path, candidate[0], True)
            if self._find_node_by_path(child) is not None:
                return candidate
        # 没有任何已知锚点（例如全新的顶层目录），从树根开始创建完整路径
        return segments

    def _node_from_child_meta(
        self, parent: Any, meta: Dict[str, Any], fallback_name: str
    ) -> TreeNodeData:
        """以已存在的树节点为父，构造一个子节点。"""
        target_id = str(meta.get("id") or "")
        if not target_id:
            raise GDriveTreeError(f"目标元数据缺少文件 ID：{fallback_name}")
        mime_type = str(meta.get("mimeType") or "")
        shortcut_target = ""
        shortcut_is_dir = False
        if mime_type == SHORTCUT_MIME:
            details = meta.get("shortcutDetails") or {}
            shortcut_target = str(details.get("targetId") or "")
            shortcut_is_dir = str(
                details.get("targetMimeType") or ""
            ) == FOLDER_MIME
        is_dir = mime_type == FOLDER_MIME or shortcut_is_dir
        size = (
            0
            if (is_dir or _is_native_doc(mime_type))
            else _parse_size(meta.get("size"))
        )
        name = str(meta.get("name") or fallback_name)
        return TreeNodeData(
            file_id=target_id,
            parent_file_id=parent.file_id,
            name=name,
            mime_type=mime_type,
            is_dir=is_dir,
            size=size,
            modified_time=_parse_time(meta.get("modifiedTime")),
            created_time=_parse_time(meta.get("createdTime")),
            path=_join_child_path(parent.path, name, is_dir),
            depth=int(parent.depth or 0) + 1,
            md5=str(meta.get("md5Checksum") or ""),
            trashed=bool(meta.get("trashed")),
            shortcut_target_id=shortcut_target,
        )

    def _nodes_from_metadata(
        self,
        client: GDriveTreeClient,
        meta: Dict[str, Any],
        root: RootInfo,
        source: Dict[str, str],
    ) -> List[TreeNodeData]:
        """拉取父链并在本地裁剪成从根到目标的节点列表。"""
        target_id = str(meta.get("id") or "")
        if not target_id:
            raise GDriveTreeError("目标元数据缺少 file id")
        chain: List[Dict[str, Any]] = [meta]
        current = meta
        seen = {target_id}
        for _ in range(64):
            parents = current.get("parents") or []
            parent_id = str(parents[0]) if parents else ""
            if not parent_id or parent_id == root.file_id:
                break
            if parent_id in seen:
                raise GDriveTreeError("目标文件的父目录链出现循环")
            seen.add(parent_id)
            current = client.get_file(parent_id, FILE_FIELDS)
            chain.append(current)
        else:
            raise GDriveTreeError("目标文件父目录层级过深")
        root_raw = {
            "id": root.file_id,
            "name": root.name or "/",
            "mimeType": FOLDER_MIME,
            "parents": [],
        }
        files = [root_raw] + list(reversed(chain))
        nodes, _ = build_tree(
            files,
            root_id=root.file_id,
            root_name=root.name,
            root_path=normalize_root_path(source["root_path"]),
            max_nodes=max(1000, self._max_nodes),
            skip_trashed=False,
        )
        if not any(node.file_id == target_id for node in nodes):
            raise GDriveTreeError("归档目标不在当前目录树根目录下")
        return nodes

    def _find_node_by_path(self, path: str) -> Optional[TreeNode]:
        """按目录路径查找已有节点。"""
        normalized = normalize_root_path(path)
        try:
            with self._session() as session:
                return session.scalar(
                    select(TreeNode).where(TreeNode.path == normalized).limit(1)
                )
        except SQLAlchemyError:
            logger.debug("【GDriveTree】按路径查询节点失败", exc_info=True)
            return None

    def _find_parent_node(self, path: str) -> Optional[TreeNode]:
        """
        从目标父路径由深到浅查找树中已存在的目录。

        归档路径可能带本地挂载前缀（如 ``/workspace``）而树路径没有，
        逐级去掉前导目录后仍能定位到真正的父目录。
        """
        pure = PurePosixPath(str(path or "").rstrip("/"))
        parts = [
            part for part in pure.parent.parts if part not in ("/", "")
        ]
        for start in range(0, len(parts) + 1):
            candidate = "/" + "/".join(parts[start:]) + "/"
            node = self._find_node_by_path(candidate)
            if node is not None:
                return node
        return None

    def _upsert_nodes(
        self,
        nodes: List[TreeNodeData],
        *,
        detail: str = "",
    ) -> Tuple[List[TreeNodeData], List[TreeNodeData]]:
        """按 file_id 增量写入节点，不删除其它节点；提交后通知 STRM 插件。"""
        if not nodes:
            return [], []
        now = datetime.now()
        added: List[TreeNodeData] = []
        updated: List[TreeNodeData] = []
        with self._session() as session:
            ids = [node.file_id for node in nodes]
            existing = {
                row.file_id: row
                for row in session.scalars(
                    select(TreeNode).where(TreeNode.file_id.in_(ids))
                )
            }
            for node in nodes:
                values = self._node_values(node, now)
                row = existing.get(node.file_id)
                if row is None:
                    session.add(TreeNode(**values))
                    added.append(node)
                elif self._node_changed(row, node):
                    values.pop("created_at", None)
                    for key, value in values.items():
                        setattr(row, key, value)
                    updated.append(node)
            session.commit()
        if added or updated:
            self._log_tree_debug("archive", added=added, updated=updated)
            change = change_from_nodes("archive", added=added, updated=updated)
            self._record_ingest(
                "archive", change, mode="archive", detail=detail,
            )
            self._publish_tree_change(change)
        return added, updated

    def _link_update(
        self,
        history_id: int,
        dest_path: str,
        dest_storage: str,
        dest_file_id: str,
        status: str,
        node_count: int,
        error: str,
    ) -> None:
        """写入归档记录处理状态；history_id 为空时不记录。"""
        try:
            history_id = int(history_id or 0)
        except (TypeError, ValueError):
            history_id = 0
        if history_id <= 0:
            return
        try:
            with self._session() as session:
                link = session.scalar(
                    select(ArchiveLink).where(ArchiveLink.history_id == history_id)
                )
                if link is None:
                    link = ArchiveLink(history_id=history_id)
                    session.add(link)
                link.dest_path = str(dest_path or "")[:2048]
                link.dest_storage = str(dest_storage or "")[:128]
                link.dest_file_id = str(dest_file_id or "")[:128]
                link.status = status
                if status == "failed":
                    link.retry_count = int(link.retry_count or 0) + 1
                link.node_count = int(node_count or 0)
                link.error = str(error or "")[:500]
                link.updated_at = datetime.now()
                session.commit()
        except SQLAlchemyError:
            logger.exception("【GDriveTree】写入归档处理状态失败")

    def _archive_link_state(self) -> Tuple[set, Dict[int, int]]:
        """返回已完成的历史 ID 集合与失败重试次数。"""
        done: set = set()
        retries: Dict[int, int] = {}
        try:
            with self._session() as session:
                rows = list(session.scalars(select(ArchiveLink)))
        except SQLAlchemyError:
            logger.debug("【GDriveTree】读取归档处理状态失败", exc_info=True)
            return done, retries
        for row in rows:
            history_id = int(row.history_id or 0)
            if history_id <= 0:
                continue
            if row.status == "done":
                done.add(history_id)
            retries[history_id] = int(row.retry_count or 0)
        return done, retries

    def _archive_link_counts(self) -> Dict[str, int]:
        """统计归档记录处理状态。"""
        counts = {"total": 0, "done": 0, "failed": 0, "pending": 0}
        try:
            with self._session() as session:
                total = int(session.scalar(select(func.count()).select_from(ArchiveLink)) or 0)
                done = int(session.scalar(
                    select(func.count()).select_from(ArchiveLink).where(
                        ArchiveLink.status == "done"
                    )
                ) or 0)
                failed = int(session.scalar(
                    select(func.count()).select_from(ArchiveLink).where(
                        ArchiveLink.status == "failed"
                    )
                ) or 0)
        except SQLAlchemyError:
            return counts
        counts["total"] = total
        counts["done"] = done
        counts["failed"] = failed
        counts["pending"] = max(0, total - done - failed)
        return counts

    def _save_archive_status(self, result: Dict[str, Any]) -> None:
        """保存最近一次归档扫描结果供页面展示。"""
        payload = dict(result)
        payload["time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            self.save_data("archive_status", payload)
        except Exception:
            logger.debug("【GDriveTree】保存归档扫描状态失败", exc_info=True)

    def _recount_meta(self) -> None:
        """按节点表重新计算统计，归档增量后调用。"""
        now = datetime.now()
        try:
            with self._session() as session:
                total = int(session.scalar(
                    select(func.count()).select_from(TreeNode)
                ) or 0)
                dirs = int(session.scalar(
                    select(func.count()).select_from(TreeNode).where(
                        TreeNode.is_dir.is_(True)
                    )
                ) or 0)
                total_size = int(session.scalar(
                    select(func.coalesce(func.sum(TreeNode.size), 0)).select_from(TreeNode).where(
                        TreeNode.is_dir.is_(False)
                    )
                ) or 0)
                max_depth = int(session.scalar(
                    select(func.max(TreeNode.depth)).select_from(TreeNode)
                ) or 0)
                meta = session.get(TreeMeta, 1)
                if meta is None:
                    meta = TreeMeta(id=1)
                    session.add(meta)
                meta.node_count = total
                meta.dir_count = dirs
                meta.file_count = max(0, total - dirs)
                meta.total_size = total_size
                meta.max_depth = max_depth
                if meta.status in ("idle", "success"):
                    meta.status = "success"
                meta.last_success_at = now
                meta.updated_at = now
                session.commit()
        except SQLAlchemyError:
            logger.exception("【GDriveTree】重算目录树统计失败")

    # ------------------------------------------------------------------
    # 数据库
    # ------------------------------------------------------------------
    def _session(self):
        """返回插件自有数据库会话。"""
        return self.get_database().session()

    def _write_meta(self, **fields: Any) -> None:
        """写入刷新状态；失败只记录日志，不覆盖旧节点。"""
        try:
            with self._session() as session:
                meta = session.get(TreeMeta, 1)
                if meta is None:
                    meta = TreeMeta(id=1)
                    session.add(meta)
                for key, value in fields.items():
                    if hasattr(TreeMeta, key):
                        setattr(meta, key, value)
                meta.updated_at = datetime.now()
                session.commit()
        except SQLAlchemyError:
            logger.exception("【GDriveTree】写入刷新状态失败")

    def _instance_id(self) -> str:
        """返回当前插件实例 ID；分身使用宿主改写后的实例 ID。"""
        cls = type(self)
        return str(getattr(cls, "plugin_instance_id", "") or cls.__name__)

    def _log_tree_debug(
        self,
        scope: str,
        *,
        added: Iterable[TreeNodeData] = (),
        updated: Iterable[TreeNodeData] = (),
        removed: Iterable[Tuple[str, str]] = (),
    ) -> None:
        """
        DEBUG 级别输出本次实际入树/更新/删除的节点。

        INFO 汇总日志保持不变；宿主把插件日志级别切到 DEBUG 后，
        这里会逐条列出路径与 fileId，便于确认哪些文件被处理。
        单次最多输出 ``DEBUG_NODE_LOG_LIMIT`` 条，避免全量刷新刷爆日志。
        """
        added_list = list(added)
        updated_list = list(updated)
        removed_list = list(removed)
        total = len(added_list) + len(updated_list) + len(removed_list)
        if total <= 0:
            return
        logger.debug(
            f"【GDriveTree】{scope} 明细：新增={len(added_list)}，"
            f"更新={len(updated_list)}，删除={len(removed_list)}"
        )
        shown = 0
        for node in added_list[:DEBUG_NODE_LOG_LIMIT]:
            logger.debug(
                f"【GDriveTree】{scope} 入树：{node.path} "
                f"[{node.file_id}]（{'目录' if node.is_dir else '文件'}，"
                f"{node.size} bytes）"
            )
            shown += 1
        for node in updated_list[:DEBUG_NODE_LOG_LIMIT]:
            logger.debug(
                f"【GDriveTree】{scope} 更新：{node.path} "
                f"[{node.file_id}]（{'目录' if node.is_dir else '文件'}）"
            )
            shown += 1
        for file_id, path in removed_list[:DEBUG_NODE_LOG_LIMIT]:
            logger.debug(
                f"【GDriveTree】{scope} 移除：{path} [{file_id}]"
            )
            shown += 1
        if total > shown:
            logger.debug(
                f"【GDriveTree】{scope} 明细其余 {total - shown} 条已省略"
            )

    def _log_changes_received(
        self,
        changes: List[Dict[str, Any]],
        notification: Any = None,
    ) -> None:
        """输出本次拉取到的变更明细，便于确认 Kafka 通知到底带了什么。"""
        topic = self._kafka_settings.topic or "-"
        channel = ""
        if isinstance(notification, dict):
            channel = str(notification.get("channel_id") or "")
        prefix = f"Kafka 通知 topic={topic}"
        if channel:
            prefix += f"，channel={channel[:8]}"
        if not changes:
            logger.info(f"【GDriveTree】{prefix}：changes.list 返回 0 条变更")
            return
        logger.info(
            f"【GDriveTree】{prefix}：changes.list 返回 {len(changes)} 条变更"
        )
        for index, change in enumerate(changes[:CHANGE_LOG_LIMIT], 1):
            logger.info(
                f"【GDriveTree】变更 #{index}：{self._describe_change(change)}"
            )
        if len(changes) > CHANGE_LOG_LIMIT:
            logger.info(
                f"【GDriveTree】其余 {len(changes) - CHANGE_LOG_LIMIT} 条变更"
                "已省略（DEBUG 可查看前 200 条）"
            )
            for index, change in enumerate(
                changes[CHANGE_LOG_LIMIT:CHANGE_LOG_LIMIT + 200],
                CHANGE_LOG_LIMIT + 1,
            ):
                logger.debug(
                    f"【GDriveTree】变更 #{index}：{self._describe_change(change)}"
                )

    @staticmethod
    def _describe_change(change: Any) -> str:
        """把 Change 对象压缩成一行日志文本。"""
        if not isinstance(change, dict):
            return "无效载荷"
        kind = str(change.get("changeType") or "-")
        file_id = str(change.get("fileId") or "-")
        removed = bool(change.get("removed"))
        raw = change.get("file")
        if not isinstance(raw, dict):
            return f"changeType={kind} fileId={file_id} removed={removed} file=-"
        name = str(raw.get("name") or "-")[:120]
        mime = str(raw.get("mimeType") or "-")[:80]
        parents = raw.get("parents") or []
        if isinstance(parents, (list, tuple)):
            parent_text = ",".join(str(item) for item in parents if item)
        else:
            parent_text = str(parents)
        trashed = bool(raw.get("trashed"))
        return (
            f"changeType={kind} fileId={file_id} removed={removed} "
            f"name={name} mime={mime} parents=[{parent_text[:200]}] "
            f"trashed={trashed}"
        )

    @staticmethod
    def _format_skip_stats(stats: Optional[Dict[str, int]]) -> str:
        """格式化跳过原因统计。"""
        if not stats:
            return "无"
        parts: List[str] = []
        for reason, label in SKIP_REASON_LABELS.items():
            count = int(stats.get(reason, 0) or 0)
            if count > 0:
                parts.append(f"{label}={count}")
        for reason, count in stats.items():
            if reason not in SKIP_REASON_LABELS and int(count or 0) > 0:
                parts.append(f"{reason}={int(count)}")
        return "，".join(parts) if parts else "无"

    def _load_ingest_status(self) -> Dict[str, Any]:
        """读取入树监控日志；失败时返回空状态。"""
        try:
            return parse_ingest_status(self.get_data(INGEST_STATUS_KEY))
        except Exception:
            logger.debug("【GDriveTree】读取入树监控日志失败", exc_info=True)
            return empty_ingest_status()

    def _load_strm_status(self) -> Dict[str, Any]:
        """读取 STRM 通知状态；失败时返回空状态。"""
        try:
            return parse_strm_status(self.get_data(STRM_STATUS_KEY))
        except Exception:
            logger.debug("【GDriveTree】读取 STRM 通知状态失败", exc_info=True)
            return parse_strm_status(None)

    def _load_scheduler_status(self) -> Dict[str, Any]:
        """读取定时调度状态；失败时返回空状态。"""
        try:
            return parse_scheduler_status(self.get_data(SCHEDULER_STATUS_KEY))
        except Exception:
            logger.debug("【GDriveTree】读取调度状态失败", exc_info=True)
            return parse_scheduler_status(None)

    def _latest_tree_nodes(self, limit: int = 20) -> List[Dict[str, Any]]:
        """返回目录树中最近入库的节点，作为监控日志为空时的兜底。"""
        try:
            with self._session() as session:
                stmt = (
                    select(TreeNode)
                    .order_by(TreeNode.created_at.desc(), TreeNode.id.desc())
                    .limit(max(1, int(limit)))
                )
                rows = list(session.scalars(stmt))
        except SQLAlchemyError:
            logger.debug("【GDriveTree】查询最近入库节点失败", exc_info=True)
            return []
        return [
            {
                "time": _format_datetime(row.created_at),
                "path": row.path or "",
                "file_id": row.file_id or "",
                "is_dir": bool(row.is_dir),
                "size": int(row.size or 0),
                "action": "existing",
                "action_label": "已在树中",
                "trigger": "history",
                "trigger_label": "未记录来源",
                "mode": "snapshot",
                "mode_label": "目录树快照",
                "detail": "监控日志未记录逐条来源",
            }
            for row in rows
        ]

    def _record_ingest(
        self,
        trigger: str,
        change: TreeChangeSet,
        *,
        mode: str,
        duration: float = 0.0,
        detail: str = "",
        error: str = "",
    ) -> None:
        """把一次入树写入有界日志；失败不影响主流程。"""
        stamp = now_text()
        try:
            with self._telemetry_lock:
                status = self._load_ingest_status()
                added = len(change.added)
                updated = len(change.updated)
                removed = len(change.removed)
                node_count = int(change.node_count or 0)
                if mode == "replace":
                    added = node_count
                elif mode == "clear":
                    removed = node_count
                if added + updated + removed <= 0 and node_count <= 0:
                    # 空通知/无变化刷新不是「入树」，不占用最新入树事件。
                    return
                status = append_ingest_event(
                    status,
                    trigger=trigger,
                    mode=mode,
                    kind=str(change.kind or ""),
                    added=added,
                    updated=updated,
                    removed=removed,
                    full=bool(change.full),
                    node_count=node_count,
                    duration_seconds=duration,
                    detail=detail,
                    error=error,
                    time_text=stamp,
                )
                if (
                    not error
                    and mode in {"incremental", "changes", "archive"}
                ):
                    entries: List[Tuple[str, Any]] = []
                    entries.extend(("added", node) for node in change.added)
                    entries.extend(("updated", node) for node in change.updated)
                    entries.extend(
                        ("removed", {"file_id": file_id, "path": path})
                        for file_id, path in change.removed
                    )
                    if entries:
                        status = append_recent_entries(
                            status,
                            entries,
                            trigger=trigger,
                            mode=mode,
                            detail=detail,
                            time_text=stamp,
                        )
                self.save_data(INGEST_STATUS_KEY, status)
        except Exception:
            logger.debug("【GDriveTree】保存入树监控日志失败", exc_info=True)

    def _record_scheduler_run(self, result: str, error: str = "") -> None:
        """记录一次定时调度入口调用。"""
        try:
            with self._telemetry_lock:
                status = self._load_scheduler_status()
                registered = (
                    self._scheduler_registered_at.strftime("%Y-%m-%d %H:%M:%S")
                    if self._scheduler_registered_at
                    else ""
                )
                status = merge_scheduler_run(
                    status,
                    result=result,
                    error=error,
                    time_text=now_text(),
                    registered_at=registered,
                )
                self.save_data(SCHEDULER_STATUS_KEY, status)
        except Exception:
            logger.debug("【GDriveTree】保存调度状态失败", exc_info=True)

    def _save_strm_status(
        self,
        change: TreeChangeSet,
        target: str,
        *,
        ok: bool,
        error: str = "",
    ) -> None:
        """保存最近一次 STRM 通知结果。"""
        try:
            with self._telemetry_lock:
                status = build_strm_status(
                    change,
                    target=target,
                    ok=ok,
                    error=error,
                    time_text=now_text(),
                )
                self.save_data(STRM_STATUS_KEY, status)
        except Exception:
            logger.debug("【GDriveTree】保存 STRM 通知状态失败", exc_info=True)

    def _publish_tree_change(self, change: TreeChangeSet) -> None:
        """把目录树变化定向通知 STRM 插件；通知失败不影响刷新。"""
        if not self._enabled:
            return
        if not self._strm_notify:
            logger.info("【GDriveTree】未开启「通知 STRM 插件」，跳过事件通知")
            return
        target = str(self._strm_plugin_id or "").strip()
        if not target:
            return
        try:
            payload = build_payload(self._instance_id(), target, change)
            eventmanager.send_event(EventType.PluginTriggered, payload)
            logger.info(
                f"【GDriveTree】发送目录树事件 → {target}："
                f"kind={change.kind}，新增={len(change.added)}，"
                f"更新={len(change.updated)}，删除={len(change.removed)}，"
                f"full={change.full}，节点数={change.node_count}"
            )
            self._save_strm_status(change, target, ok=True)
        except Exception as err:
            logger.warning("【GDriveTree】发送目录树变化事件失败", exc_info=True)
            self._save_strm_status(change, target, ok=False, error=str(err))

    def _save_snapshot(
        self,
        nodes: List[TreeNodeData],
        stats: TreeStats,
        root: RootInfo,
        source: Dict[str, str],
        pages: int,
        duration: float,
        trigger: str = "manual",
    ) -> TreeChangeSet:
        """按配置选择整体替换或按 file_id 增量写库，并在提交后发布变化事件。"""
        now = datetime.now()
        rows = [self._node_values(node, now) for node in nodes]
        mode = "incremental" if self._incremental_write else "replace"
        if self._incremental_write:
            change = self._save_snapshot_incremental(
                nodes, rows, stats, root, source, pages, duration, now
            )
        else:
            change = self._save_snapshot_replace(
                rows, stats, root, source, pages, duration, now
            )
            # 全量替换成功后再输出明细，避免失败时误报已入树。
            self._log_tree_debug("refresh-full", added=nodes)
        detail = {
            "manual": "详情页点击「立即刷新」",
            "scheduler": f"定时调度触发（间隔 {self._interval_hours} 小时）",
            "fallback": "增量同步回退全量刷新",
        }.get(trigger, f"刷新触发：{trigger}")
        if mode == "replace":
            detail += "；全量重建，不记录逐条新增"
        self._record_ingest(
            trigger, change, mode=mode, duration=duration, detail=detail,
        )
        if change.full or change.node_count:
            self._publish_tree_change(change)
        else:
            logger.debug("【GDriveTree】目录树无变化，跳过事件通知")
        return change

    @staticmethod
    def _node_values(node: TreeNodeData, now: datetime) -> Dict[str, Any]:
        """把建树节点转换为数据库行字典。"""
        return {
            "file_id": node.file_id,
            "parent_file_id": node.parent_file_id or "",
            "name": node.name,
            "mime_type": node.mime_type,
            "is_dir": node.is_dir,
            "size": node.size,
            "modified_time": node.modified_time,
            "created_time": node.created_time,
            "path": node.path,
            "depth": node.depth,
            "md5": node.md5,
            "trashed": node.trashed,
            "shortcut_target_id": node.shortcut_target_id,
            "created_at": now,
            "updated_at": now,
        }

    @staticmethod
    def _node_changed(row: TreeNode, node: TreeNodeData) -> bool:
        """判断已有行与最新节点是否有需要更新的字段。"""
        checks = (
            ("parent_file_id", node.parent_file_id or ""),
            ("name", node.name),
            ("mime_type", node.mime_type),
            ("is_dir", bool(node.is_dir)),
            ("size", int(node.size or 0)),
            ("modified_time", float(node.modified_time or 0)),
            ("created_time", float(node.created_time or 0)),
            ("path", node.path),
            ("depth", int(node.depth or 0)),
            ("md5", node.md5 or ""),
            ("trashed", bool(node.trashed)),
            ("shortcut_target_id", node.shortcut_target_id or ""),
        )
        for attr, new_value in checks:
            old_value = getattr(row, attr, None)
            if attr == "parent_file_id":
                old_value = old_value or ""
            elif attr in ("size", "depth"):
                old_value = int(old_value or 0)
            elif attr in ("modified_time", "created_time"):
                old_value = float(old_value or 0)
            elif attr in ("is_dir", "trashed"):
                old_value = bool(old_value)
            elif attr in ("md5", "shortcut_target_id"):
                old_value = old_value or ""
            if old_value != new_value:
                return True
        return False

    def _apply_snapshot_meta(
        self,
        meta: TreeMeta,
        stats: TreeStats,
        root: RootInfo,
        source: Dict[str, str],
        pages: int,
        duration: float,
        now: datetime,
    ) -> None:
        """更新成功刷新的公共元信息。"""
        meta.source_plugin_id = self._source_plugin_id
        meta.root_file_id = root.file_id
        meta.root_name = root.name
        meta.root_path = normalize_root_path(source["root_path"])
        meta.corpora = root.corpora
        meta.drive_id = root.drive_id
        meta.status = "success"
        meta.last_finished_at = now
        meta.last_success_at = now
        meta.node_count = stats.node_count
        meta.dir_count = stats.dir_count
        meta.file_count = stats.file_count
        meta.total_size = stats.total_size
        meta.max_depth = stats.max_depth
        meta.page_count = pages
        meta.duration_seconds = round(duration, 3)
        meta.error = ""
        meta.updated_at = now

    def _save_snapshot_replace(
        self,
        rows: List[Dict[str, Any]],
        stats: TreeStats,
        root: RootInfo,
        source: Dict[str, str],
        pages: int,
        duration: float,
        now: datetime,
    ) -> TreeChangeSet:
        """整体替换模式：删除旧节点后批量写入，并返回全量信号。"""
        with self._session() as session:
            session.execute(delete(TreeNode))
            batch = 500
            for start in range(0, len(rows), batch):
                session.bulk_insert_mappings(TreeNode, rows[start:start + batch])
            meta = session.get(TreeMeta, 1)
            if meta is None:
                meta = TreeMeta(id=1)
                session.add(meta)
            self._apply_snapshot_meta(
                meta, stats, root, source, pages, duration, now
            )
            session.commit()
        return full_signal("refresh", len(rows))

    def _save_snapshot_incremental(
        self,
        nodes: List[TreeNodeData],
        rows: List[Dict[str, Any]],
        stats: TreeStats,
        root: RootInfo,
        source: Dict[str, str],
        pages: int,
        duration: float,
        now: datetime,
    ) -> TreeChangeSet:
        """增量模式：删除缺失、插入新增、只更新变化行，并返回变更集。"""
        with self._session() as session:
            existing = {
                row.file_id: row
                for row in session.scalars(select(TreeNode))
            }
            new_ids = {node.file_id for node in nodes}
            missing = [file_id for file_id in existing if file_id not in new_ids]
            removed = [(file_id, existing[file_id].path) for file_id in missing]
            for start in range(0, len(missing), 500):
                session.execute(
                    delete(TreeNode).where(
                        TreeNode.file_id.in_(missing[start:start + 500])
                    )
                )
            inserts: List[Dict[str, Any]] = []
            updates: List[Dict[str, Any]] = []
            added_nodes: List[TreeNodeData] = []
            updated_nodes: List[TreeNodeData] = []
            for node, row in zip(nodes, rows):
                old = existing.get(node.file_id)
                if old is None:
                    inserts.append(row)
                    added_nodes.append(node)
                elif self._node_changed(old, node):
                    update_row = dict(row)
                    update_row["id"] = old.id
                    update_row.pop("created_at", None)
                    updates.append(update_row)
                    updated_nodes.append(node)
            for start in range(0, len(inserts), 500):
                session.bulk_insert_mappings(
                    TreeNode, inserts[start:start + 500]
                )
            for start in range(0, len(updates), 500):
                session.bulk_update_mappings(
                    TreeNode, updates[start:start + 500]
                )
            meta = session.get(TreeMeta, 1)
            if meta is None:
                meta = TreeMeta(id=1)
                session.add(meta)
            self._apply_snapshot_meta(
                meta, stats, root, source, pages, duration, now
            )
            session.commit()
        logger.info(
            f"【GDriveTree】增量写库：删除={len(missing)}，插入={len(inserts)}，"
            f"更新={len(updates)}，未变化={len(rows) - len(inserts) - len(updates)}"
        )
        self._log_tree_debug(
            "refresh",
            added=added_nodes,
            updated=updated_nodes,
            removed=removed,
        )
        return change_from_nodes(
            "refresh",
            added=added_nodes,
            updated=updated_nodes,
            removed=removed,
        )

    def _safe_failed(self, status: str, error: str) -> None:
        """写入失败/取消状态，保留旧节点。"""
        self._write_meta(
            status=status,
            last_finished_at=datetime.now(),
            error=str(error or "")[:500],
        )

    def _load_meta(self) -> Dict[str, Any]:
        """读取刷新状态；表不存在或读取失败时返回空字典。"""
        try:
            with self._session() as session:
                meta = session.get(TreeMeta, 1)
                if meta is None:
                    return {}
                return {
                    "status": meta.status or "idle",
                    "source_plugin_id": meta.source_plugin_id or "",
                    "root_file_id": meta.root_file_id or "",
                    "root_name": meta.root_name or "",
                    "root_path": meta.root_path or "",
                    "corpora": meta.corpora or "",
                    "drive_id": meta.drive_id or "",
                    "last_started_at": meta.last_started_at,
                    "last_finished_at": meta.last_finished_at,
                    "last_success_at": meta.last_success_at,
                    "node_count": int(meta.node_count or 0),
                    "dir_count": int(meta.dir_count or 0),
                    "file_count": int(meta.file_count or 0),
                    "total_size": int(meta.total_size or 0),
                    "max_depth": int(meta.max_depth or 0),
                    "page_count": int(meta.page_count or 0),
                    "duration_seconds": float(meta.duration_seconds or 0.0),
                    "error": meta.error or "",
                    "updated_at": meta.updated_at,
                }
        except SQLAlchemyError:
            logger.debug("【GDriveTree】读取刷新状态失败", exc_info=True)
            return {}

    def _page_nodes(
        self,
        page: int,
        keyword: str = "",
    ) -> Tuple[int, int, int, List[Dict[str, Any]]]:
        """分页查询节点。"""
        page = max(1, int(page or 1))
        page_size = self._page_size
        try:
            with self._session() as session:
                count_stmt = select(func.count()).select_from(TreeNode)
                stmt = select(TreeNode)
                if keyword:
                    pattern = f"%{_escape_like(keyword)}%"
                    condition = or_(
                        TreeNode.name.like(pattern, escape="\\"),
                        TreeNode.path.like(pattern, escape="\\"),
                    )
                    count_stmt = count_stmt.where(condition)
                    stmt = stmt.where(condition)
                total = int(session.scalar(count_stmt) or 0)
                pages = max(1, math.ceil(total / page_size)) if total else 1
                page = min(page, pages)
                stmt = (
                    stmt.order_by(
                        TreeNode.depth.asc(),
                        TreeNode.path.asc(),
                        TreeNode.id.asc(),
                    )
                    .offset((page - 1) * page_size)
                    .limit(page_size)
                )
                items = [self._node_dict(node) for node in session.scalars(stmt)]
                return page, pages, total, items
        except SQLAlchemyError:
            logger.debug("【GDriveTree】查询节点失败", exc_info=True)
            return 1, 1, 0, []

    @staticmethod
    def _node_dict(node: TreeNode) -> Dict[str, Any]:
        """把节点模型转换为页面/API 字典。"""
        return {
            "file_id": node.file_id or "",
            "parent_file_id": node.parent_file_id or "",
            "name": node.name or "",
            "path": node.path or "",
            "is_dir": bool(node.is_dir),
            "size": int(node.size or 0),
            "size_text": "-" if node.is_dir else _format_size(node.size),
            "modified_time": _format_timestamp(node.modified_time),
            "depth": int(node.depth or 0),
        }

    def _source_status(self) -> Tuple[bool, str]:
        """返回源配置是否可用及可读说明。"""
        raw = self.get_config(self._source_plugin_id)
        if not isinstance(raw, dict):
            return False, f"未找到插件 {self._source_plugin_id} 的配置"
        missing = [
            label
            for key, label in (
                ("client_id", "client_id"),
                ("client_secret", "client_secret"),
                ("refresh_token", "refresh_token"),
            )
            if not str(raw.get(key) or "").strip()
        ]
        if missing:
            return False, f"缺少 {'、'.join(missing)}"
        root = _extract_drive_id(raw.get("root_folder_id")) or "root"
        root_path = str(raw.get("root_path") or "/").strip() or "/"
        use_shared = str(raw.get("use_shared_drive") or "").lower() in {"true", "1"}
        shared = _extract_drive_id(raw.get("shared_drive_id"))
        if use_shared and shared:
            scope = f"共享盘 {shared}"
        elif use_shared:
            scope = "共享盘（未填 ID）"
        else:
            scope = "账号网盘"
        return True, f"根目录 {root}，虚拟路径 {root_path}，抓取范围 {scope}"

    # ------------------------------------------------------------------
    # API
    # ------------------------------------------------------------------
    def get_api(self) -> List[Dict[str, Any]]:
        """注册详情页操作 API。"""
        return [
            {
                "path": "/refresh",
                "endpoint": self.api_refresh,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即刷新目录树",
            },
            {
                "path": "/status",
                "endpoint": self.api_status,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "刷新状态",
            },
            {
                "path": "/nodes/page",
                "endpoint": self.api_nodes_page,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "节点分页",
            },
            {
                "path": "/search",
                "endpoint": self.api_search,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "按名称或路径搜索节点",
            },
            {
                "path": "/clear",
                "endpoint": self.api_clear,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "清空目录树数据",
            },
            {
                "path": "/archive/scan",
                "endpoint": self.api_archive_scan,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即扫描归档记录",
            },
            {
                "path": "/archive/status",
                "endpoint": self.api_archive_status,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "归档增量状态",
            },
            {
                "path": "/webhook/status",
                "endpoint": self.api_webhook_status,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "Webhook 订阅状态",
            },
            {
                "path": "/webhook/resubscribe",
                "endpoint": self.api_webhook_resubscribe,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即重建 Webhook 渠道",
            },
            {
                "path": "/kafka/status",
                "endpoint": self.api_kafka_status,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "Kafka 消费状态",
            },
            {
                "path": "/changes/status",
                "endpoint": self.api_changes_status,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "增量同步状态",
            },
        ]

    def api_refresh(self) -> Dict[str, Any]:
        """启动后台刷新。"""
        try:
            started = self.start_refresh(trigger="manual")
        except Exception as err:
            logger.exception("【GDriveTree】启动刷新失败")
            return {"success": False, "message": f"启动刷新失败：{err}", "data": None}
        if not self._enabled:
            return {"success": False, "message": "插件未启用", "data": None}
        message = "刷新已启动" if started else "已有刷新任务在运行"
        return {"success": True, "message": message, "data": {"started": started}}

    def api_status(self) -> Dict[str, Any]:
        """返回刷新状态与源配置状态。"""
        meta = self._load_meta()
        configured, detail = self._source_status()
        return {
            "success": True,
            "message": "状态已刷新",
            "data": {
                "status": meta.get("status") or "idle",
                "source": {
                    "plugin_id": self._source_plugin_id,
                    "configured": configured,
                    "detail": detail,
                },
                "meta": self._meta_summary(meta),
            },
        }

    def api_nodes_page(self, payload: dict = Body(...)) -> Dict[str, Any]:
        """切换节点页码。"""
        try:
            page = int((payload or {}).get("page") or 1)
        except (TypeError, ValueError):
            page = 1
        page, pages, total, items = self._page_nodes(page)
        self._page = page
        return {
            "success": True,
            "message": f"第 {page} / {pages} 页",
            "data": {"page": page, "pages": pages, "total": total, "items": items},
        }

    def api_search(self, payload: dict = Body(...)) -> Dict[str, Any]:
        """按名称或路径关键字分页搜索。"""
        data = payload or {}
        keyword = str(data.get("keyword") or "").strip()
        try:
            page = int(data.get("page") or 1)
        except (TypeError, ValueError):
            page = 1
        page, pages, total, items = self._page_nodes(page, keyword)
        return {
            "success": True,
            "message": f"匹配 {total} 条",
            "data": {
                "keyword": keyword,
                "page": page,
                "pages": pages,
                "total": total,
                "items": items,
            },
        }

    def api_clear(self) -> Dict[str, Any]:
        """清空节点并重置统计；刷新进行中时拒绝。"""
        if self._refresh_lock.locked():
            return {"success": False, "message": "刷新进行中，暂不能清空", "data": None}
        try:
            with self._session() as session:
                result = session.execute(delete(TreeNode))
                deleted = max(0, int(result.rowcount or 0))
                meta = session.get(TreeMeta, 1)
                if meta is not None:
                    meta.status = "idle"
                    meta.node_count = 0
                    meta.dir_count = 0
                    meta.file_count = 0
                    meta.total_size = 0
                    meta.max_depth = 0
                    meta.page_count = 0
                    meta.duration_seconds = 0.0
                    meta.error = ""
                    meta.root_file_id = ""
                    meta.root_name = ""
                    meta.root_path = ""
                    meta.corpora = ""
                    meta.drive_id = ""
                    meta.last_started_at = None
                    meta.last_finished_at = None
                    meta.last_success_at = None
                    meta.updated_at = datetime.now()
                session.commit()
        except SQLAlchemyError:
            logger.exception("【GDriveTree】清空目录树失败")
            return {"success": False, "message": "清空失败，请查看日志", "data": None}
        self._page = 1
        change = full_signal("clear", deleted)
        self._record_ingest(
            "clear", change, mode="clear", detail=f"清空 {deleted} 条节点",
        )
        self._publish_tree_change(change)
        logger.info(f"【GDriveTree】已清空目录树节点：{deleted} 条")
        return {"success": True, "message": f"已清空 {deleted} 条节点", "data": {"deleted": deleted}}

    def api_archive_scan(self) -> Dict[str, Any]:
        """启动一次归档记录扫描。"""
        if not self._enabled:
            return {"success": False, "message": "插件未启用", "data": None}
        if not self._archive_watch:
            return {"success": False, "message": "未开启归档监控", "data": None}
        try:
            started = self.start_archive_scan()
        except Exception as err:
            logger.exception("【GDriveTree】启动归档扫描失败")
            return {
                "success": False,
                "message": f"启动归档扫描失败：{err}",
                "data": None,
            }
        return {
            "success": True,
            "message": "归档扫描已启动" if started else "归档扫描正在运行",
            "data": {"started": started},
        }

    def api_archive_status(self) -> Dict[str, Any]:
        """返回归档增量处理状态。"""
        last_scan = self.get_data("archive_status")
        return {
            "success": True,
            "message": "归档状态已刷新",
            "data": {
                "enabled": self._archive_watch,
                "interval_minutes": self._archive_interval_minutes,
                "counts": self._archive_link_counts(),
                "last_scan": last_scan if isinstance(last_scan, dict) else {},
            },
        }

    def api_webhook_status(self) -> Dict[str, Any]:
        """返回 webhook 订阅状态，不暴露 Token 与 pageToken。"""
        settings = self._webhook_settings
        state = self._load_webhook_state()
        data = {
            "enabled": bool(self._webhook_enabled),
            "url": settings.url,
            "token_configured": bool(settings.token),
            "expiration_seconds": settings.expiration_seconds,
            "renew_before_seconds": settings.renew_before_seconds,
            "check_interval_seconds": settings.check_interval_seconds,
            **state_summary(state, int(time.time() * 1000)),
        }
        return {
            "success": True,
            "message": "Webhook 状态已刷新",
            "data": data,
        }

    def api_webhook_resubscribe(self) -> Dict[str, Any]:
        """强制重建 webhook 渠道，便于验证中转站。"""
        if not self._enabled:
            return {"success": False, "message": "插件未启用", "data": None}
        if not self._webhook_enabled:
            return {
                "success": False,
                "message": "Webhook 未启用",
                "data": None,
            }
        problem = url_problem(self._webhook_settings.url)
        if problem:
            return {
                "success": False,
                "message": problem,
                "data": None,
            }
        try:
            started = self._start_webhook_task("maintain", force=True)
        except Exception as err:
            logger.exception("【GDriveTree】启动 Webhook 重建失败")
            return {
                "success": False,
                "message": f"启动 Webhook 重建失败：{err}",
                "data": None,
            }
        return {
            "success": True,
            "message": "Webhook 重建已启动" if started else "Webhook 任务正在运行",
            "data": {"started": started},
        }

    # ------------------------------------------------------------------
    # 页面
    # ------------------------------------------------------------------
    def get_page(self) -> Optional[List[dict]]:
        """返回监控仪表盘。"""
        try:
            warning = self._page_alert()
            snapshot = self._dashboard_snapshot()
            content = ([warning] if warning else []) + build_dashboard(
                snapshot, f"plugin/{self.__class__.__name__}"
            )
        except Exception as err:
            logger.exception("【GDriveTree】渲染详情页失败")
            content = [{
                "component": "VAlert",
                "props": {
                    "type": "error",
                    "variant": "tonal",
                    "class": "mb-3",
                    "text": f"详情页渲染失败：{err}",
                },
            }]
        return [{
            "component": "div",
            "props": {
                "style": (
                    "max-height: 72vh; min-height: 480px; overflow: auto; "
                    "padding-bottom: 84px; box-sizing: border-box;"
                ),
            },
            "content": content,
        }]

    def _page_alert(self) -> Optional[dict]:
        """只在真实异常时返回一条紧凑告警。"""
        reasons: List[str] = []
        level = "warning"
        if not self._enabled:
            reasons.append("插件未启用，以下为最近一次状态")
        configured, detail = self._source_status()
        if not configured:
            reasons.append(f"源配置不可用：{detail}")
            level = "error"
        meta = self._load_meta()
        if meta.get("error"):
            reasons.append(
                f"最近刷新失败（{_format_datetime(meta.get('last_finished_at'))}）："
                f"{meta.get('error')}"
            )
            level = "error"
        if not reasons:
            return None
        return {
            "component": "VAlert",
            "props": {
                "type": level,
                "variant": "tonal",
                "class": "mb-3",
                "style": "flex: 0 0 auto;",
                "text": "；".join(reasons) + "。",
            },
        }

    def _dashboard_snapshot(self) -> Dict[str, Any]:
        """组装仪表盘需要的全部状态；单项失败降级为空状态。"""
        meta = self._load_meta()
        configured, detail = self._source_status()
        scheduler_status = self._load_scheduler_status()
        interval_seconds = max(3600, self._interval_hours * 3600)
        registered_at = self._scheduler_registered_at
        next_run = estimate_next_run(
            scheduler_status.get("last_attempt_at"),
            registered_at,
            interval_seconds,
        )
        stale = is_scheduler_stale(
            scheduler_status.get("last_attempt_at"),
            registered_at,
            interval_seconds,
            enabled=bool(self._enabled and self._auto_refresh),
            running=str(meta.get("status") or "") == "running",
        )

        webhook_state = state_summary(
            self._load_webhook_state(),
            int(time.time() * 1000),
        )
        kafka_status: Dict[str, Any] = {}
        runtime_alive = False
        runtime = self._kafka_runtime
        if runtime is not None:
            runtime_alive = bool(runtime.is_alive())
            try:
                kafka_status = dict(runtime.snapshot() or {})
            except Exception:
                logger.debug("【GDriveTree】读取 Kafka 快照失败", exc_info=True)
        if not kafka_status:
            raw = self.get_data(KAFKA_STATUS_KEY)
            kafka_status = dict(raw) if isinstance(raw, dict) else {}

        archive_status = self.get_data("archive_status")
        archive_status = archive_status if isinstance(archive_status, dict) else {}

        ingest = self._load_ingest_status()
        if not ingest.get("recent_nodes"):
            # 监控日志上线前入树的节点没有来源记录；用目录树最近入库节点兜底，
            # 避免页面显示“暂无新增节点”却看不到任何实际文件。
            fallback_nodes = self._latest_tree_nodes(20)
            if fallback_nodes:
                ingest["recent_nodes"] = fallback_nodes
                ingest["fallback"] = True

        return {
            "enabled": bool(self._enabled),
            "source": {
                "configured": configured,
                "detail": detail,
                "plugin_id": self._source_plugin_id,
            },
            "meta": self._meta_summary(meta),
            "scheduler": {
                "enabled": bool(self._auto_refresh),
                "interval_hours": self._interval_hours,
                "status": scheduler_status,
                "registered_at": (
                    self._scheduler_registered_at.strftime("%Y-%m-%d %H:%M:%S")
                    if self._scheduler_registered_at
                    else ""
                ),
                "next_run_at": next_run,
                "stale": stale,
            },
            "strm": {
                "enabled": bool(self._strm_notify),
                "target": self._strm_plugin_id,
                "status": self._load_strm_status(),
            },
            "webhook": {
                "enabled": bool(self._webhook_enabled),
                "expiration_seconds": self._webhook_settings.expiration_seconds,
                "renew_before_seconds": self._webhook_settings.renew_before_seconds,
                "check_interval_seconds": self._webhook_settings.check_interval_seconds,
                "state": webhook_state,
            },
            "kafka": {
                "enabled": bool(self._kafka_enabled),
                "topic": self._kafka_settings.topic,
                "status": kafka_status,
                "config_error": self._kafka_settings.validation_error(),
                "runtime_alive": runtime_alive,
            },
            "changes": {"status": self._load_changes_cursor()},
            "archive": {
                "enabled": bool(self._archive_watch),
                "interval_minutes": self._archive_interval_minutes,
                "counts": self._archive_link_counts(),
                "last_scan": archive_status,
            },
            "ingest": ingest,
            "actions": {
                "archive": bool(self._archive_watch),
                "webhook": bool(self._webhook_enabled),
            },
        }

    @staticmethod
    def _meta_summary(meta: Dict[str, Any]) -> Dict[str, Any]:
        """把 meta 转成 API 友好的摘要（时间转文本）。"""
        return {
            "root_file_id": meta.get("root_file_id") or "",
            "root_name": meta.get("root_name") or "",
            "root_path": meta.get("root_path") or "",
            "corpora": meta.get("corpora") or "",
            "drive_id": meta.get("drive_id") or "",
            "last_started_at": _format_datetime(meta.get("last_started_at")),
            "last_finished_at": _format_datetime(meta.get("last_finished_at")),
            "last_success_at": _format_datetime(meta.get("last_success_at")),
            "node_count": int(meta.get("node_count") or 0),
            "dir_count": int(meta.get("dir_count") or 0),
            "file_count": int(meta.get("file_count") or 0),
            "total_size": int(meta.get("total_size") or 0),
            "total_size_text": _format_size(meta.get("total_size")),
            "max_depth": int(meta.get("max_depth") or 0),
            "page_count": int(meta.get("page_count") or 0),
            "duration_seconds": float(meta.get("duration_seconds") or 0.0),
            "error": meta.get("error") or "",
        }
