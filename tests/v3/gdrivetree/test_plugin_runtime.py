"""GDriveTree 实例级测试：用最小宿主桩 + SQLite 内存库验证刷新与查询。"""

from __future__ import annotations

import importlib.util
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import StaticPool

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins.v3" / "gdrivetree"
PLUGIN_PATH = PLUGIN_DIR / "__init__.py"
PACKAGE_NAME = "gdrivetree_plugin_under_test"
FOLDER = "application/vnd.google-apps.folder"
SHORTCUT = "application/vnd.google-apps.shortcut"
STUB_NAMES = (
    "app",
    "app.schemas",
    "app.schemas.types",
    "app.sdk",
    "app.sdk.database",
    "app.sdk.events",
    "app.sdk.logging",
    "app.sdk.plugin",
)


class _StubEventType:
    """宿主 EventType 的最小替身。"""

    TransferComplete = "transfer.complete"
    PluginTriggered = "plugin.triggered"


class _StubEventManager:
    """宿主 eventmanager 的最小替身，记录已发送事件。"""

    def __init__(self) -> None:
        self.events: List[Any] = []

    def register(self, *args: Any, **kwargs: Any):
        """返回保持原函数不变的装饰器。"""

        def decorator(func):
            return func

        return decorator

    def send_event(self, etype: Any, data: Any = None, priority: Any = None) -> None:
        """记录广播事件。"""
        self.events.append((etype, data))


class _StubLogger:
    """记录日志的宿主 logger 替身。"""

    def __init__(self) -> None:
        self.messages: List[str] = []

    def debug(self, *args: Any, **kwargs: Any) -> None:
        self.messages.append(" ".join(str(arg) for arg in args))

    info = debug
    warning = debug
    error = debug
    exception = debug


class _StubDatabase:
    """插件自有数据库句柄的最小替身。"""

    def __init__(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)

    def session(self):
        """新建会话。"""
        return self.session_factory()


class _StubPluginBase:
    """宿主 _PluginBase 的最小替身。"""

    def __init__(self) -> None:
        self._configs: Dict[str, Any] = {}
        self._database = _StubDatabase()
        self._data: Dict[str, Any] = {}

    def get_config(self, plugin_id: Optional[str] = None) -> Any:
        """返回预设的插件配置。"""
        return self._configs.get(plugin_id or self.__class__.__name__)

    def update_config(self, config: Dict[str, Any], plugin_id: Optional[str] = None) -> bool:
        """模拟配置保存。"""
        self._configs[plugin_id or self.__class__.__name__] = dict(config)
        return True

    def get_database(self, plugin_id: Optional[str] = None) -> _StubDatabase:
        """返回实例库。"""
        return self._database

    def save_data(self, key: str, value: Any, plugin_id: Optional[str] = None) -> None:
        """模拟插件数据保存。"""
        self._data[key] = value

    def get_data(self, key: Optional[str] = None, plugin_id: Optional[str] = None) -> Any:
        """模拟插件数据读取。"""
        return self._data.get(key) if key else dict(self._data)

    def del_data(self, key: str, plugin_id: Optional[str] = None) -> Any:
        """模拟插件数据删除。"""
        return self._data.pop(key, None)


def _declarative_base() -> type[DeclarativeBase]:
    """构造独立的声明式基类。"""

    class Base(DeclarativeBase):
        pass

    return Base


def _install_stubs() -> None:
    """在 sys.modules 中安装 app.* 桩。"""
    app = types.ModuleType("app")
    schemas = types.ModuleType("app.schemas")
    schema_types = types.ModuleType("app.schemas.types")
    sdk = types.ModuleType("app.sdk")
    database = types.ModuleType("app.sdk.database")
    events = types.ModuleType("app.sdk.events")
    logging_module = types.ModuleType("app.sdk.logging")
    plugin_module = types.ModuleType("app.sdk.plugin")
    schema_types.EventType = _StubEventType
    database.plugin_declarative_base = _declarative_base
    events.Event = object
    events.eventmanager = _StubEventManager()
    logging_module.logger = _StubLogger()
    plugin_module._PluginBase = _StubPluginBase
    schemas.types = schema_types
    sdk.database = database
    sdk.events = events
    sdk.logging = logging_module
    sdk.plugin = plugin_module
    app.schemas = schemas
    app.sdk = sdk
    sys.modules.update({
        "app": app,
        "app.schemas": schemas,
        "app.schemas.types": schema_types,
        "app.sdk": sdk,
        "app.sdk.database": database,
        "app.sdk.events": events,
        "app.sdk.logging": logging_module,
        "app.sdk.plugin": plugin_module,
    })


@pytest.fixture(scope="module")
def plugin_module():
    """加载插件包并恢复宿主模块。"""
    saved = {name: sys.modules.get(name) for name in STUB_NAMES + (PACKAGE_NAME,)}
    _install_stubs()
    try:
        spec = importlib.util.spec_from_file_location(
            PACKAGE_NAME,
            PLUGIN_PATH,
            submodule_search_locations=[str(PLUGIN_DIR)],
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[PACKAGE_NAME] = module
        spec.loader.exec_module(module)
        yield module
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


def _new_plugin(module: Any, config: Optional[Dict[str, Any]] = None) -> Any:
    """创建实例、建表并写入源插件配置。"""
    instance = module.GDriveTree()
    instance.init_plugin(config or {"enabled": True})
    module.TreeMeta.metadata.create_all(instance._database.engine)
    instance._configs["GDriveStorage"] = {
        "client_id": "cid",
        "client_secret": "secret",
        "refresh_token": "refresh",
        "root_folder_id": "root",
        "root_path": "/",
        "use_shared_drive": False,
        "shared_drive_id": "",
    }
    return instance


def _sample_files() -> List[Dict[str, Any]]:
    """构造一棵简单目录树。"""
    return [
        {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        {"id": "d1", "name": "Movies", "mimeType": FOLDER, "parents": ["root"]},
        {
            "id": "f1",
            "name": "a.mkv",
            "mimeType": "video/x-matroska",
            "parents": ["d1"],
            "size": "10",
        },
    ]


def _save(module: Any, instance: Any) -> Any:
    """把样例树写入快照。"""
    nodes, stats = module.build_tree(
        _sample_files(), root_id="root", root_name="Root", root_path="/"
    )
    root = module.RootInfo(file_id="root", name="Root", drive_id="", corpora="user")
    instance._save_snapshot(nodes, stats, root, {"root_path": "/"}, 1, 0.2)
    return stats


def _save_files(
    module: Any,
    instance: Any,
    files: List[Dict[str, Any]],
    *,
    root_path: str = "/",
) -> Any:
    """把指定文件元数据写入快照并返回变更集。"""
    nodes, stats = module.build_tree(
        files, root_id="root", root_name="Root", root_path=root_path
    )
    root = module.RootInfo(file_id="root", name="Root", drive_id="", corpora="user")
    return instance._save_snapshot(
        nodes, stats, root, {"root_path": root_path}, 1, 0.1
    )


def test_snapshot_persists_and_meta_updates(plugin_module: Any) -> None:
    """快照写入后节点可查、统计正确。"""
    instance = _new_plugin(plugin_module)
    stats = _save(plugin_module, instance)
    page, pages, total, items = instance._page_nodes(1)
    assert (page, pages, total) == (1, 1, stats.node_count)
    assert {item["name"] for item in items} == {"Root", "Movies", "a.mkv"}
    meta = instance._load_meta()
    assert meta["status"] == "success"
    assert meta["node_count"] == stats.node_count
    assert meta["dir_count"] == 2
    assert meta["file_count"] == 1
    assert meta["total_size"] == 10


def test_search_filters_name_and_path(plugin_module: Any) -> None:
    """搜索同时匹配名称和路径。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    _, _, total, items = instance._page_nodes(1, "Movies")
    assert total == 2  # Movies 目录 + 其下 a.mkv 的路径
    _, _, total2, _ = instance._page_nodes(1, "a.mkv")
    assert total2 == 1


def test_failed_refresh_keeps_previous_nodes(plugin_module: Any) -> None:
    """失败只更新状态，不删除旧节点。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    instance._safe_failed("failed", "boom")
    _, _, total, _ = instance._page_nodes(1)
    assert total == 3
    meta = instance._load_meta()
    assert meta["status"] == "failed"
    assert meta["error"] == "boom"


def test_clear_removes_nodes(plugin_module: Any) -> None:
    """清空操作删除节点并重置统计。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    result = instance.api_clear()
    assert set(result) == {"success", "message", "data"}
    assert result["data"]["deleted"] == 3
    _, _, total, _ = instance._page_nodes(1)
    assert total == 0
    assert instance._load_meta()["status"] == "idle"


def test_api_envelopes_are_three_keys(plugin_module: Any) -> None:
    """页面 API 返回恰好三键；刷新接口用未启用实例避免真实线程。"""
    instance = _new_plugin(plugin_module)
    assert set(instance.api_status()) == {"success", "message", "data"}
    assert set(instance.api_nodes_page({"page": 1})) == {"success", "message", "data"}
    assert set(instance.api_search({"keyword": "x"})) == {"success", "message", "data"}
    assert set(instance.api_archive_status()) == {"success", "message", "data"}
    disabled = _new_plugin(plugin_module, {"enabled": False})
    assert set(disabled.api_refresh()) == {"success", "message", "data"}
    assert set(disabled.api_archive_scan()) == {"success", "message", "data"}


def test_extract_drive_id_variants(plugin_module: Any) -> None:
    """分享链接、共享盘 URL 与纯 ID 都能归一化。"""
    extract = plugin_module._extract_drive_id
    assert extract("abcDEF_123") == "abcDEF_123"
    assert extract("root") == "root"
    assert extract("https://drive.google.com/drive/folders/ABC123?usp=sharing") == "ABC123"
    assert extract("https://drive.google.com/open?id=XYZ789") == "XYZ789"
    assert extract("https://drive.google.com/file/d/FILE001/view") == "FILE001"
    assert extract("") == ""


def test_get_service_respects_switches(plugin_module: Any) -> None:
    """全量刷新与归档轮询分别按开关注册。"""
    disabled = _new_plugin(plugin_module, {"enabled": False, "auto_refresh": True})
    assert disabled.get_service() == []
    no_service = _new_plugin(
        plugin_module,
        {"enabled": True, "auto_refresh": False, "archive_watch": False},
    )
    assert no_service.get_service() == []
    enabled = _new_plugin(
        plugin_module,
        {
            "enabled": True,
            "auto_refresh": True,
            "refresh_interval_hours": 6,
            "archive_watch": False,
        },
    )
    services = enabled.get_service()
    assert services and services[0]["kwargs"]["seconds"] == 6 * 3600
    archive_only = _new_plugin(
        plugin_module,
        {
            "enabled": True,
            "auto_refresh": False,
            "archive_watch": True,
            "archive_poll_interval_minutes": 3,
        },
    )
    services = archive_only.get_service()
    assert len(services) == 1
    assert services[0]["id"] == "GDriveTreeArchive"
    assert services[0]["kwargs"]["seconds"] == 180


def test_webhook_config_and_service(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """webhook 开关、检查周期与状态 API 生效。"""
    monkeypatch.setattr(
        plugin_module.GDriveTree,
        "_start_webhook_task",
        lambda self, intent, force=False: True,
    )
    instance = _new_plugin(plugin_module, {
        "enabled": True,
        "auto_refresh": False,
        "archive_watch": False,
        "webhook_enabled": True,
        "webhook_url": "https://relay.example.com/hook",
        "webhook_token": "gdrivetree:main",
        "webhook_expiration_hours": 48,
        "webhook_renew_before_minutes": 30,
        "webhook_check_interval_minutes": 10,
    })
    services = instance.get_service()
    assert len(services) == 1
    assert services[0]["id"] == "GDriveTreeWebhook"
    assert services[0]["kwargs"]["seconds"] == 600
    status = instance.api_webhook_status()["data"]
    assert status["enabled"] is True
    assert status["url"] == "https://relay.example.com/hook"
    assert status["token_configured"] is True
    assert status["expiration_seconds"] == 48 * 3600
    assert status["renew_before_seconds"] == 30 * 60
    assert status["has_channel"] is False
    assert status["last_error"] == ""


class _FakeWebhookClient:
    """记录 changes.watch / channels.stop 调用的客户端替身。"""

    def __init__(self, expiration_ms: int) -> None:
        self.expiration_ms = expiration_ms
        self.watch_calls: List[Dict[str, Any]] = []
        self.stop_calls: List[Dict[str, Any]] = []
        self.closed = False

    def get_start_page_token(self, **kwargs: Any) -> str:
        """已有 pageToken 时不应被调用。"""
        raise AssertionError("不应重新获取 pageToken")

    def watch_changes(self, **kwargs: Any) -> Dict[str, Any]:
        """返回新的渠道信息。"""
        self.watch_calls.append(kwargs)
        return {
            "id": "new-channel",
            "resourceId": "new-resource",
            "resourceUri": "https://www.googleapis.com/drive/v3/changes",
            "expiration": str(self.expiration_ms),
        }

    def stop_channel(self, **kwargs: Any) -> None:
        """记录停止的旧渠道。"""
        self.stop_calls.append(kwargs)

    def close(self) -> None:
        """记录关闭。"""
        self.closed = True


def test_webhook_maintain_and_teardown(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """未到期不建客户端；续期保留 pageToken 并停旧渠道；停用清理状态。"""
    monkeypatch.setattr(
        plugin_module.GDriveTree,
        "_start_webhook_task",
        lambda self, intent, force=False: True,
    )
    instance = _new_plugin(plugin_module, {
        "enabled": True,
        "auto_refresh": False,
        "archive_watch": False,
        "webhook_enabled": True,
        "webhook_url": "https://relay.example.com/hook",
        "webhook_token": "gdrivetree:main",
        "webhook_expiration_hours": 24,
        "webhook_renew_before_minutes": 60,
        "webhook_check_interval_minutes": 5,
    })
    now_ms = int(time.time() * 1000)
    fingerprint = plugin_module.config_fingerprint(instance._webhook_settings)

    def _state(expiration_ms: int) -> Dict[str, Any]:
        return {
            "channel_id": "old-channel",
            "resource_id": "old-resource",
            "resource_uri": "https://www.googleapis.com/drive/v3/changes",
            "expiration_ms": expiration_ms,
            "page_token": "cursor-old",
            "config_fingerprint": fingerprint,
            "created_at": "t0",
            "renewed_at": "t0",
            "last_attempt_at": "t0",
            "last_error": "",
        }

    # 未到期：不得读取源配置或构造客户端。
    instance.save_data(
        plugin_module.WEBHOOK_STATE_KEY,
        _state(now_ms + 20 * 3600 * 1000),
    )

    def _forbidden_client() -> None:
        raise AssertionError("未到期不应构造客户端")

    instance._new_webhook_client = _forbidden_client
    instance._maintain_webhook(threading.Event())
    assert instance.get_data(plugin_module.WEBHOOK_STATE_KEY)["channel_id"] == (
        "old-channel"
    )

    # 进入续期窗口：新渠道成功后再停旧渠道，pageToken 保持不变。
    instance.save_data(
        plugin_module.WEBHOOK_STATE_KEY,
        _state(now_ms + 10 * 60 * 1000),
    )
    client = _FakeWebhookClient(now_ms + 24 * 3600 * 1000)
    instance._new_webhook_client = lambda: client
    instance._maintain_webhook(threading.Event())
    state = instance.get_data(plugin_module.WEBHOOK_STATE_KEY)
    assert state["page_token"] == "cursor-old"
    assert state["channel_id"] == "new-channel"
    assert state["created_at"] == "t0"
    assert client.watch_calls and client.watch_calls[0]["page_token"] == (
        "cursor-old"
    )
    assert client.stop_calls and client.stop_calls[0]["channel_id"] == (
        "old-channel"
    )
    assert client.closed is True

    # 停用：停止渠道并清理状态。
    stop_client = _FakeWebhookClient(0)
    instance._new_webhook_client = lambda: stop_client
    instance._teardown_webhook(threading.Event())
    assert stop_client.stop_calls and stop_client.stop_calls[0]["channel_id"] == (
        "new-channel"
    )
    assert instance.get_data(plugin_module.WEBHOOK_STATE_KEY) is None


def test_gdrive_storage_instance_ids_match_by_name(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """按显示名匹配 gdrive 实例 ID，并忽略其他存储类型。"""
    monkeypatch.setattr(
        plugin_module,
        "_load_system_storages",
        lambda: [
            {"id": "storage-a", "type": "gdrive", "name": "Google Drive"},
            {"id": "storage-b", "type": "gdrive", "name": "Google Drive 分身"},
            {"id": "storage-c", "type": "u115", "name": "115 网盘"},
        ],
    )
    assert plugin_module._gdrive_storage_instance_ids("Google Drive") == {"storage-a"}


def test_gdrive_storage_instance_ids_single_fallback(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """仅有一个 gdrive 实例时，显示名不一致也安全采用。"""
    monkeypatch.setattr(
        plugin_module,
        "_load_system_storages",
        lambda: [{"id": "storage-a", "type": "gdrive", "name": "旧名称"}],
    )
    assert plugin_module._gdrive_storage_instance_ids("Google Drive") == {"storage-a"}


def test_gdrive_storage_instance_ids_ambiguous_returns_empty(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """多个 gdrive 实例且名称不匹配时不猜测，避免跨账号误入树。"""
    monkeypatch.setattr(
        plugin_module,
        "_load_system_storages",
        lambda: [
            {"id": "storage-a", "type": "gdrive", "name": "账号 A"},
            {"id": "storage-b", "type": "gdrive", "name": "账号 B"},
        ],
    )
    assert plugin_module._gdrive_storage_instance_ids("Google Drive") == set()


def test_gdrive_storage_names_include_instance_id(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """存储标识集合同时包含类型名、显示名与实例 ID。"""
    monkeypatch.setattr(
        plugin_module,
        "_load_system_storages",
        lambda: [{"id": "storage-a", "type": "gdrive", "name": "Google Drive"}],
    )
    instance = _new_plugin(plugin_module)
    instance._configs["GDriveStorage"]["display_name"] = "Google Drive"
    assert instance._gdrive_storage_names() == {
        "gdrive",
        "Google Drive",
        "storage-a",
    }


def test_archive_event_accepts_storage_instance_id(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """整理完成事件使用存储实例 ID 时仍会入树。"""
    monkeypatch.setattr(
        plugin_module,
        "_load_system_storages",
        lambda: [{"id": "storage-a", "type": "gdrive", "name": "Google Drive"}],
    )
    instance = _new_plugin(plugin_module)
    instance._configs["GDriveStorage"]["display_name"] = "Google Drive"
    calls: List[Any] = []

    class _Target:
        storage = "storage-a"
        fileid = "f1"
        path = "/Movies/a.mkv"

    class _TransferInfo:
        target_item = _Target()

    class _Event:
        event_data = type(
            "Data",
            (),
            {"transferinfo": _TransferInfo(), "transfer_history_id": 99},
        )()

    monkeypatch.setattr(
        plugin_module.threading,
        "Thread",
        lambda target, args, name, daemon: type(
            "ImmediateThread",
            (),
            # args = (绑定方法, 业务参数...)
            {"start": lambda self: calls.append(args[1:])},
        )(),
    )
    instance.on_transfer_complete(_Event())
    assert calls == [("f1", "/Movies/a.mkv", 99, "storage-a")]


def test_start_refresh_requires_enabled(plugin_module: Any) -> None:
    """未启用时不允许启动刷新。"""
    instance = _new_plugin(plugin_module, {"enabled": False})
    assert instance.start_refresh() is False


class _FakeClient:
    """替换真实客户端的替身。"""

    fail = False

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    def resolve_root(self, root_id: str, fallback_name: str = "") -> Any:
        return _FakeClient.root_info

    def list_all(self, **kwargs: Any) -> Any:
        if _FakeClient.fail:
            raise _FakeClient.error
        return _sample_files(), 1

    def get_start_page_token(self, **kwargs: Any) -> str:
        return "cursor-new"

    def close(self) -> None:
        pass


_FakeClient.root_info = None
_FakeClient.error = None


def test_full_refresh_orchestration(plugin_module: Any, monkeypatch: Any) -> None:
    """后台刷新走完整编排并成功入库。"""
    instance = _new_plugin(plugin_module)
    _FakeClient.fail = False
    _FakeClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="user"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeClient)
    assert instance.start_refresh() is True
    instance._thread.join(timeout=5)


def test_full_refresh_resets_changes_cursor_when_kafka_enabled(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """开启 Kafka 时，全量刷新成功后重置增量游标。"""
    monkeypatch.setattr(
        plugin_module.GDriveTree,
        "_start_kafka_runtime",
        lambda self: False,
    )
    instance = _new_plugin(plugin_module, {
        "enabled": True,
        "kafka_enabled": True,
        "kafka_brokers": "kafka:9092",
        "kafka_topic": "changes",
    })
    _FakeClient.fail = False
    _FakeClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="user"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeClient)
    assert instance.start_refresh() is True
    instance._thread.join(timeout=5)
    cursor = instance.get_data(plugin_module.CHANGES_CURSOR_KEY)
    assert cursor["page_token"] == "cursor-new"
    meta = instance._load_meta()
    assert meta["status"] == "success"
    assert meta["node_count"] == 3
    assert meta["page_count"] == 1


def test_full_refresh_failure_keeps_nodes(plugin_module: Any, monkeypatch: Any) -> None:
    """客户端失败时状态为 failed，旧节点保留。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    _FakeClient.fail = True
    _FakeClient.error = plugin_module.GDriveTreeError("network down")
    _FakeClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="user"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeClient)
    assert instance.start_refresh() is True
    instance._thread.join(timeout=5)
    meta = instance._load_meta()
    assert meta["status"] == "failed"
    assert "network down" in meta["error"]
    _, _, total, _ = instance._page_nodes(1)
    assert total == 3


def test_cancelled_refresh_keeps_nodes(plugin_module: Any, monkeypatch: Any) -> None:
    """取消刷新时状态为 cancelled，旧节点保留。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    _FakeClient.fail = True
    _FakeClient.error = plugin_module.GDriveTreeCancelled("stopped")
    _FakeClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="user"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeClient)
    assert instance.start_refresh() is True
    instance._thread.join(timeout=5)
    meta = instance._load_meta()
    assert meta["status"] == "cancelled"
    _, _, total, _ = instance._page_nodes(1)
    assert total == 3


def test_missing_source_config_fails(plugin_module: Any) -> None:
    """源插件配置缺失时状态为 failed。"""
    instance = _new_plugin(plugin_module)
    instance._configs.pop("GDriveStorage", None)
    assert instance.start_refresh() is True
    instance._thread.join(timeout=5)
    meta = instance._load_meta()
    assert meta["status"] == "failed"
    assert "未找到插件" in meta["error"]


def test_source_config_normalizes_share_links(plugin_module: Any) -> None:
    """共享链接在读取源配置时被归一化为纯 ID。"""
    instance = _new_plugin(plugin_module)
    instance._configs["GDriveStorage"].update({
        "root_folder_id": "https://drive.google.com/drive/folders/FOLDER123?usp=sharing",
        "shared_drive_id": "https://drive.google.com/drive/folders/DRIVE456",
    })
    source = instance._read_source_config()
    assert source["root_folder_id"] == "FOLDER123"
    assert source["shared_drive_id"] == "DRIVE456"


def test_form_models_unique_and_kafka_defaults(plugin_module: Any) -> None:
    """配置表单模型不重复，Kafka 字段有默认值。"""
    instance = _new_plugin(plugin_module)
    form, defaults = instance.get_form()
    models: List[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            props = node.get("props")
            if isinstance(props, dict) and "model" in props:
                models.append(str(props["model"]))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(form)
    assert len(models) == len(set(models))
    for key in (
        "kafka_enabled",
        "kafka_brokers",
        "kafka_topic",
        "kafka_group_id",
        "kafka_client_id",
        "kafka_security_protocol",
        "kafka_sasl_mechanism",
        "kafka_username",
        "kafka_password",
        "kafka_extra_channel_ids",
        "kafka_debounce_ms",
        "kafka_poll_timeout_ms",
        "kafka_max_changes_pages",
        "kafka_max_changes",
    ):
        assert key in defaults


def test_changes_status_reports_webhook_cursor(plugin_module: Any) -> None:
    """尚未消费时，状态应显示订阅游标可用而不是「无游标」。"""
    instance = _new_plugin(plugin_module)
    instance.save_data(plugin_module.WEBHOOK_STATE_KEY, {
        "channel_id": "channel-1",
        "resource_id": "resource-1",
        "expiration_ms": 1,
        "page_token": "webhook-token",
        "config_fingerprint": "fp",
        "created_at": "",
        "renewed_at": "",
        "last_attempt_at": "",
        "last_error": "",
    })
    data = instance.api_changes_status()["data"]
    assert data["page_token_present"] is False
    assert data["webhook_token_present"] is True
    assert data["effective_token_present"] is True
    assert data["cursor_source"] == "webhook_state"


def test_requirements_declare_kafka_python() -> None:
    """插件依赖清单声明 Kafka 客户端，由宿主自动安装。"""
    text = (PLUGIN_DIR / "requirements.txt").read_text(encoding="utf-8")
    assert "kafka-python" in text.lower()


def test_refresh_thread_inherits_contextvars(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """刷新线程继承调用方 ContextVar（宿主插件日志等级绑定）。"""
    instance = _new_plugin(plugin_module)
    level_var = plugin_module.contextvars.ContextVar(
        "test_plugin_level", default="none"
    )
    seen: List[str] = []

    def fake_run(stop_event: Any, lock: Any, trigger: str = "manual") -> None:
        seen.append(level_var.get())
        lock.release()

    monkeypatch.setattr(instance, "_run_refresh", fake_run)
    level_var.set("DEBUG")
    assert instance.start_refresh() is True
    instance._thread.join(timeout=2)
    assert seen == ["DEBUG"]


def test_debug_logs_tree_paths(plugin_module: Any) -> None:
    """DEBUG 日志逐条输出入树/更新的路径与 fileId。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    plugin_module.logger.messages.clear()
    _apply_changes(instance, [
        _change("f2", name="b.mkv", parents=["d1"], size="20"),
    ])
    text = "\n".join(plugin_module.logger.messages)
    assert "changes 入树：/Movies/b.mkv [f2]" in text
    assert "文件，20 bytes" in text

    plugin_module.logger.messages.clear()
    _apply_changes(instance, [_change("f1", removed=True)])
    text = "\n".join(plugin_module.logger.messages)
    assert "changes 移除：/Movies/a.mkv [f1]" in text


def test_debug_logs_are_capped(plugin_module: Any) -> None:
    """DEBUG 明细超过上限时输出省略提示。"""
    instance = _new_plugin(plugin_module)
    plugin_module.logger.messages.clear()
    nodes = [
        plugin_module.TreeNodeData(
            file_id=f"f{index}",
            parent_file_id="root",
            name=f"{index}.mkv",
            mime_type="video/x-matroska",
            is_dir=False,
            size=1,
            modified_time=0.0,
            created_time=0.0,
            path=f"/{index}.mkv",
            depth=1,
            md5="",
            trashed=False,
            shortcut_target_id="",
        )
        for index in range(plugin_module.DEBUG_NODE_LOG_LIMIT + 5)
    ]
    instance._log_tree_debug("test", added=nodes)
    text = "\n".join(plugin_module.logger.messages)
    assert "明细其余 5 条已省略" in text


def test_page_number_is_corrected(plugin_module: Any) -> None:
    """页码超过总页数时回退到最后一页。"""
    instance = _new_plugin(plugin_module)
    files = [
        {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
    ] + [
        {
            "id": f"f{index}",
            "name": f"file-{index:02d}.mkv",
            "mimeType": "video/x-matroska",
            "parents": ["root"],
            "size": "1",
        }
        for index in range(25)
    ]
    nodes, stats = plugin_module.build_tree(
        files, root_id="root", root_name="Root", root_path="/"
    )
    root = plugin_module.RootInfo(file_id="root", name="Root", drive_id="", corpora="user")
    instance._save_snapshot(nodes, stats, root, {"root_path": "/"}, 1, 0.1)
    page, pages, total, items = instance._page_nodes(99)
    assert pages == 2
    assert page == 2
    assert total == 26
    assert len(items) == 6


def test_like_wildcards_are_escaped(plugin_module: Any) -> None:
    """搜索关键字中的 % 和 _ 不作为通配符。"""
    instance = _new_plugin(plugin_module)
    files = [
        {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        {
            "id": "f1",
            "name": "100%_done.mkv",
            "mimeType": "video/x-matroska",
            "parents": ["root"],
            "size": "1",
        },
    ]
    nodes, stats = plugin_module.build_tree(
        files, root_id="root", root_name="Root", root_path="/"
    )
    root = plugin_module.RootInfo(file_id="root", name="Root", drive_id="", corpora="user")
    instance._save_snapshot(nodes, stats, root, {"root_path": "/"}, 1, 0.1)
    _, _, exact, _ = instance._page_nodes(1, "100%_done")
    assert exact == 1
    _, _, wildcard, _ = instance._page_nodes(1, "100%x")
    assert wildcard == 0


def test_clear_rejected_while_refreshing(plugin_module: Any) -> None:
    """刷新进行中拒绝清空。"""
    instance = _new_plugin(plugin_module)
    assert instance._refresh_lock.acquire(blocking=False)
    try:
        result = instance.api_clear()
    finally:
        instance._refresh_lock.release()
    assert result["success"] is False
    assert "刷新进行中" in result["message"]


def test_incremental_write_deletes_inserts_and_updates(plugin_module: Any) -> None:
    """增量写库只删除缺失、插入新增、更新变化行。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    with instance._session() as session:
        before = {
            row.file_id: row.id
            for row in session.scalars(select(plugin_module.TreeNode))
        }
    files = [
        {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        {"id": "d1", "name": "Films", "mimeType": FOLDER, "parents": ["root"]},
        {
            "id": "f2",
            "name": "b.mkv",
            "mimeType": "video/x-matroska",
            "parents": ["d1"],
            "size": "5",
        },
    ]
    nodes, stats = plugin_module.build_tree(
        files, root_id="root", root_name="Root", root_path="/"
    )
    root = plugin_module.RootInfo(file_id="root", name="Root", drive_id="", corpora="user")
    instance._incremental_write = True
    instance._save_snapshot(nodes, stats, root, {"root_path": "/"}, 1, 0.1)
    with instance._session() as session:
        rows = {row.file_id: row for row in session.scalars(select(plugin_module.TreeNode))}
    assert set(rows) == {"root", "d1", "f2"}
    assert rows["root"].id == before["root"]
    assert rows["d1"].id == before["d1"]
    assert rows["d1"].name == "Films"
    assert rows["d1"].path == "/Films/"
    assert rows["f2"].size == 5


class _FakeArchiveClient:
    """归档测试用客户端替身。"""

    files: Dict[str, Dict[str, Any]] = {}
    list_calls: int = 0

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    def resolve_root(self, root_id: str, fallback_name: str = "") -> Any:
        return _FakeArchiveClient.root_info

    def get_file(self, file_id: str, fields: Any = None) -> Dict[str, Any]:
        return dict(_FakeArchiveClient.files[file_id])

    def find_child(self, parent_id: str, name: str) -> Optional[Dict[str, Any]]:
        for meta in _FakeArchiveClient.files.values():
            if meta.get("name") == name and parent_id in (meta.get("parents") or []):
                return dict(meta)
        return None

    def list_children(self, parent_id: str) -> List[Dict[str, Any]]:
        _FakeArchiveClient.list_calls += 1
        return [
            dict(meta)
            for meta in _FakeArchiveClient.files.values()
            if parent_id in (meta.get("parents") or [])
        ]

    def close(self) -> None:
        pass


_FakeArchiveClient.root_info = None


def _archive_files() -> Dict[str, Dict[str, Any]]:
    """构造 root -> Movies -> a.mkv 的云端元数据。"""
    return {
        "root": {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        "d1": {"id": "d1", "name": "Movies", "mimeType": FOLDER, "parents": ["root"]},
        "f1": {
            "id": "f1",
            "name": "a.mkv",
            "mimeType": "video/x-matroska",
            "parents": ["d1"],
            "size": "10",
        },
    }


def test_archive_event_inserts_parent_chain(plugin_module: Any, monkeypatch: Any) -> None:
    """归档事件按 fileid 拉取父链并增量入树。"""
    instance = _new_plugin(plugin_module)
    _FakeArchiveClient.files = _archive_files()
    _FakeArchiveClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="allDrives"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeArchiveClient)
    instance._handle_event_target("f1", "/Movies/a.mkv", 42)
    with instance._session() as session:
        rows = {row.file_id: row for row in session.scalars(select(plugin_module.TreeNode))}
        link = session.scalar(
            select(plugin_module.ArchiveLink).where(
                plugin_module.ArchiveLink.history_id == 42
            )
        )
    assert {"root", "d1", "f1"} <= set(rows)
    assert rows["f1"].path == "/Movies/a.mkv"
    assert rows["f1"].parent_file_id == "d1"
    assert link is not None and link.status == "done"


def test_archive_event_falls_back_to_tree_path_for_shortcut(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """真实父链不在树根下时，按树中快捷方式路径定位归档文件。"""
    instance = _new_plugin(plugin_module)
    seed = [
        {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        {
            "id": "sc",
            "name": "Shared",
            "mimeType": SHORTCUT,
            "parents": ["root"],
            "shortcutDetails": {"targetId": "td", "targetMimeType": FOLDER},
        },
        {"id": "td", "name": "Target", "mimeType": FOLDER, "parents": []},
        {
            "id": "d2",
            "name": "Shows",
            "mimeType": FOLDER,
            "parents": ["td"],
        },
    ]
    _save_files(plugin_module, instance, seed)
    _FakeArchiveClient.files = {
        "root": {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        "sc": {
            "id": "sc",
            "name": "Shared",
            "mimeType": SHORTCUT,
            "parents": ["root"],
            "shortcutDetails": {"targetId": "td", "targetMimeType": FOLDER},
        },
        "td": {"id": "td", "name": "Target", "mimeType": FOLDER, "parents": []},
        "d2": {"id": "d2", "name": "Shows", "mimeType": FOLDER, "parents": ["td"]},
        "f9": {
            "id": "f9",
            "name": "a.mkv",
            "mimeType": "video/x-matroska",
            "parents": ["d2"],
            "size": "10",
        },
    }
    _FakeArchiveClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="allDrives"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeArchiveClient)
    instance._handle_event_target("f9", "/workspace/Shared/Shows/a.mkv", 43)
    with instance._session() as session:
        row = session.scalar(
            select(plugin_module.TreeNode).where(
                plugin_module.TreeNode.file_id == "f9"
            )
        )
        link = session.scalar(
            select(plugin_module.ArchiveLink).where(
                plugin_module.ArchiveLink.history_id == 43
            )
        )
    assert row is not None
    assert row.path == "/Shared/Shows/a.mkv"
    assert row.parent_file_id == "d2"
    assert link is not None and link.status == "done"


def test_archive_event_creates_missing_parent_dirs(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """父目录尚未入树时，按路径逐段补建缺失目录直到目标文件。"""
    instance = _new_plugin(plugin_module)
    seed = [
        {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        {
            "id": "sc",
            "name": "媒体库",
            "mimeType": SHORTCUT,
            "parents": ["root"],
            "shortcutDetails": {"targetId": "td", "targetMimeType": FOLDER},
        },
    ]
    _save_files(plugin_module, instance, seed, root_path="/workspace/")
    _FakeArchiveClient.files = {
        "root": {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        "sc": {
            "id": "sc",
            "name": "媒体库",
            "mimeType": SHORTCUT,
            "parents": ["root"],
            "shortcutDetails": {"targetId": "td", "targetMimeType": FOLDER},
        },
        "td": {"id": "td", "name": "Target", "mimeType": FOLDER, "parents": []},
        "tv": {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["td"]},
        "s1": {"id": "s1", "name": "Season 1", "mimeType": FOLDER, "parents": ["tv"]},
        "f-new": {
            "id": "f-new",
            "name": "a.mkv",
            "mimeType": "video/x-matroska",
            "parents": ["s1"],
            "size": "10",
        },
    }
    _FakeArchiveClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="allDrives"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeArchiveClient)
    instance._handle_event_target(
        "f-new", "/workspace/媒体库/电视剧/Season 1/a.mkv", 44
    )
    with instance._session() as session:
        rows = {
            row.file_id: row
            for row in session.scalars(select(plugin_module.TreeNode))
        }
        link = session.scalar(
            select(plugin_module.ArchiveLink).where(
                plugin_module.ArchiveLink.history_id == 44
            )
        )
    assert rows["tv"].path == "/workspace/媒体库/电视剧/"
    assert rows["tv"].parent_file_id == "sc"
    assert rows["s1"].path == "/workspace/媒体库/电视剧/Season 1/"
    assert rows["s1"].parent_file_id == "tv"
    assert rows["f-new"].path == "/workspace/媒体库/电视剧/Season 1/a.mkv"
    assert rows["f-new"].parent_file_id == "s1"
    assert link is not None and link.status == "done"


def test_archive_event_matches_full_width_name(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """归档路径与云端名称存在全角/半角差异时，容错匹配并入树。"""
    instance = _new_plugin(plugin_module)
    seed = [
        {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
    ]
    _save_files(plugin_module, instance, seed)
    cloud_name = "明天，美食广场见。.2025.S01E02.第2集.mkv"
    _FakeArchiveClient.files = {
        "root": {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        "tv": {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
        "f-full": {
            "id": "f-full",
            "name": cloud_name,
            "mimeType": "video/x-matroska",
            "parents": ["tv"],
            "size": "10",
        },
    }
    _FakeArchiveClient.list_calls = 0
    _FakeArchiveClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="allDrives"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeArchiveClient)
    instance._handle_event_target(
        "", f"/电视剧/{cloud_name.replace('，', ',').replace('。', '.')}", 45
    )
    with instance._session() as session:
        row = session.scalar(
            select(plugin_module.TreeNode).where(
                plugin_module.TreeNode.file_id == "f-full"
            )
        )
    assert row is not None
    assert row.name == cloud_name  # 以云端真实名称为准
    assert _FakeArchiveClient.list_calls > 0


def test_archive_event_exact_match_skips_listing(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """精确命中时不触发列举子项。"""
    instance = _new_plugin(plugin_module)
    seed = [
        {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
    ]
    _save_files(plugin_module, instance, seed)
    _FakeArchiveClient.files = {
        "root": {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        "tv": {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
        "f1": {
            "id": "f1",
            "name": "a.mkv",
            "mimeType": "video/x-matroska",
            "parents": ["tv"],
            "size": "10",
        },
    }
    _FakeArchiveClient.list_calls = 0
    _FakeArchiveClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="allDrives"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeArchiveClient)
    instance._handle_event_target("", "/电视剧/a.mkv", 46)
    with instance._session() as session:
        row = session.scalar(
            select(plugin_module.TreeNode).where(
                plugin_module.TreeNode.file_id == "f1"
            )
        )
    assert row is not None
    assert _FakeArchiveClient.list_calls == 0


def test_archive_event_ambiguous_name_records_failure(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """同层多个候选时不猜，记录 failed。"""
    instance = _new_plugin(plugin_module)
    seed = [
        {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
    ]
    _save_files(plugin_module, instance, seed)
    _FakeArchiveClient.files = {
        "root": {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        "tv": {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
        "f-a": {
            "id": "f-a",
            "name": "Show。S01.mkv",
            "mimeType": "video/x-matroska",
            "parents": ["tv"],
        },
        "f-b": {
            "id": "f-b",
            "name": "Show.S01.mkv",
            "mimeType": "video/x-matroska",
            "parents": ["tv"],
        },
    }
    _FakeArchiveClient.list_calls = 0
    _FakeArchiveClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="allDrives"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeArchiveClient)
    plugin_module.logger.messages.clear()
    instance._handle_event_target("", "/电视剧/show.s01.mkv", 47)
    with instance._session() as session:
        link = session.scalar(
            select(plugin_module.ArchiveLink).where(
                plugin_module.ArchiveLink.history_id == 47
            )
        )
    assert link is not None and link.status == "failed"
    assert "歧义" in (link.error or "")
    assert "Show。S01.mkv" in (link.error or "")
    assert "Show.S01.mkv" in (link.error or "")
    logs = "\n".join(plugin_module.logger.messages)
    assert "歧义" in logs


def test_archive_event_reports_candidates_when_name_missing(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """匹配不到时错误信息带上该目录的候选名，便于判断差异类型。"""
    instance = _new_plugin(plugin_module)
    seed = [
        {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
    ]
    _save_files(plugin_module, instance, seed)
    _FakeArchiveClient.files = {
        "root": {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        "tv": {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
        "f-other": {
            "id": "f-other",
            "name": "unrelated.mkv",
            "mimeType": "video/x-matroska",
            "parents": ["tv"],
        },
    }
    _FakeArchiveClient.list_calls = 0
    _FakeArchiveClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="allDrives"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeArchiveClient)
    instance._handle_event_target("", "/电视剧/missing.mkv", 48)
    with instance._session() as session:
        link = session.scalar(
            select(plugin_module.ArchiveLink).where(
                plugin_module.ArchiveLink.history_id == 48
            )
        )
    assert link is not None and link.status == "failed"
    assert "候选" in (link.error or "")
    assert "unrelated.mkv" in (link.error or "")


def test_archive_event_matches_space_difference(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """仅空白差异的名称通过去空白层级匹配并入树，写入云端名称。"""
    instance = _new_plugin(plugin_module)
    seed = [
        {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
    ]
    _save_files(plugin_module, instance, seed)
    cloud_name = "Show S01E01.mkv"
    _FakeArchiveClient.files = {
        "root": {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        "tv": {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
        "f-space": {
            "id": "f-space",
            "name": cloud_name,
            "mimeType": "video/x-matroska",
            "parents": ["tv"],
            "size": "10",
        },
    }
    _FakeArchiveClient.list_calls = 0
    _FakeArchiveClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="allDrives"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeArchiveClient)
    instance._handle_event_target("", "/电视剧/ShowS01E01.mkv", 49)
    with instance._session() as session:
        row = session.scalar(
            select(plugin_module.TreeNode).where(
                plugin_module.TreeNode.file_id == "f-space"
            )
        )
    assert row is not None
    assert row.name == cloud_name
    assert _FakeArchiveClient.list_calls > 0


def test_archive_target_paths_prefers_dest_file(plugin_module: Any) -> None:
    """dest 是目标文件路径时，不把源文件名拼到目标文件后面。"""
    instance = _new_plugin(plugin_module)
    dest = (
        "/workspace/媒体库/电视剧/日番/葬送的芙莉莲 (2023)/Season 2/"
        "葬送的芙莉莲.2023.S02E03.第3集.1080p.WEB-DL.H264-FROGWeb.mkv"
    )
    record = plugin_module.ArchiveRecord(
        history_id=1,
        dest=dest,
        dest_storage="gdrive",
        dest_fileitem={"fileid": "f1", "path": dest, "type": "file"},
        files=["/downloads/Frieren.Beyond.Journey's.End.S02E03.mkv"],
    )
    assert instance._archive_target_paths(record) == [dest]


def test_archive_target_paths_maps_files_under_dir(plugin_module: Any) -> None:
    """dest 是目录时，源文件名落到目标目录下。"""
    instance = _new_plugin(plugin_module)
    record = plugin_module.ArchiveRecord(
        history_id=2,
        dest="/workspace/媒体库/电影",
        dest_storage="gdrive",
        dest_fileitem={"path": "/workspace/媒体库/电影", "type": "dir"},
        files=["/downloads/a.mkv"],
    )
    assert instance._archive_target_paths(record) == [
        "/workspace/媒体库/电影/a.mkv"
    ]


class _FakeArchiveSource:
    """替换宿主整理历史源的替身。"""

    records: List[Any] = []

    def __init__(self, storage_names: Any) -> None:
        self.storage_names = storage_names

    def iter_records(self, **kwargs: Any):
        return iter(self.records)

    target_file_id = staticmethod(
        lambda record: str(record.dest_fileitem.get("fileid") or "")
    )


def test_archive_scan_skips_processed_history(plugin_module: Any, monkeypatch: Any) -> None:
    """归档轮询处理一次后不会重复处理同一条历史。"""
    instance = _new_plugin(plugin_module)
    _FakeArchiveClient.files = _archive_files()
    _FakeArchiveClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="allDrives"
    )
    _FakeArchiveSource.records = [
        plugin_module.ArchiveRecord(
            history_id=7,
            dest="/Movies",
            dest_storage="gdrive",
            dest_fileitem={"fileid": "f1"},
            files=[],
        )
    ]
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeArchiveClient)
    monkeypatch.setattr(plugin_module, "ArchiveSource", _FakeArchiveSource)
    first = instance.scan_archive()
    assert first["processed"] == 1
    assert first["failed"] == 0
    second = instance.scan_archive()
    assert second["processed"] == 0
    assert second["skipped"] == 1
    counts = instance._archive_link_counts()
    assert counts == {"total": 1, "done": 1, "failed": 0, "pending": 0}


def test_archive_scan_records_failure(plugin_module: Any, monkeypatch: Any) -> None:
    """归档目标无法解析时记录 failed 并保留重试次数。"""
    instance = _new_plugin(plugin_module)
    _FakeArchiveClient.files = {}
    _FakeArchiveClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="allDrives"
    )
    _FakeArchiveSource.records = [
        plugin_module.ArchiveRecord(
            history_id=8,
            dest="/Missing",
            dest_storage="gdrive",
            dest_fileitem={},
            files=["/Missing/none.mkv"],
        )
    ]
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeArchiveClient)
    monkeypatch.setattr(plugin_module, "ArchiveSource", _FakeArchiveSource)
    result = instance.scan_archive()
    assert result["failed"] == 1
    with instance._session() as session:
        link = session.scalar(
            select(plugin_module.ArchiveLink).where(
                plugin_module.ArchiveLink.history_id == 8
            )
        )
    assert link.status == "failed"
    assert link.retry_count == 1


def test_refresh_publishes_targeted_tree_event(plugin_module: Any) -> None:
    """开启通知后，刷新写库成功会向目标插件发送 tree.changed。"""
    instance = _new_plugin(
        plugin_module,
        {"enabled": True, "strm_notify": True, "strm_plugin_id": "GDriveStrm"},
    )
    plugin_module.eventmanager.events.clear()
    plugin_module.logger.messages.clear()
    _save(plugin_module, instance)
    events = plugin_module.eventmanager.events
    assert len(events) == 1
    logs = "\n".join(plugin_module.logger.messages)
    assert "发送目录树事件" in logs
    assert "GDriveStrm" in logs
    etype, payload = events[0]
    assert etype == plugin_module.EventType.PluginTriggered
    assert payload["plugin_id"] == "GDriveTree"
    assert payload["event_name"] == "tree.changed"
    assert payload["__mp_target_plugin_id"] == "GDriveStrm"
    data = payload["data"]
    assert data["kind"] == "refresh"
    assert data["full"] is False
    assert {item["file_id"] for item in data["added"]} == {"root", "d1", "f1"}


def test_refresh_skips_event_when_notify_disabled(plugin_module: Any) -> None:
    """未开启通知时不发送任何事件。"""
    instance = _new_plugin(plugin_module, {"enabled": True})
    plugin_module.eventmanager.events.clear()
    _save(plugin_module, instance)
    assert plugin_module.eventmanager.events == []


def test_incremental_refresh_reports_removed_node(plugin_module: Any) -> None:
    """增量刷新删除旧节点时，事件携带 removed 明细。"""
    instance = _new_plugin(
        plugin_module,
        {"enabled": True, "strm_notify": True, "strm_plugin_id": "GDriveStrm"},
    )
    _save(plugin_module, instance)
    plugin_module.eventmanager.events.clear()
    files = [
        {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        {"id": "d1", "name": "Movies", "mimeType": FOLDER, "parents": ["root"]},
        {
            "id": "f2",
            "name": "b.mkv",
            "mimeType": "video/x-matroska",
            "parents": ["d1"],
            "size": "20",
        },
    ]
    change = _save_files(plugin_module, instance, files)
    assert [item["file_id"] for item in change.removed] == ["f1"]
    assert [item["path"] for item in change.removed] == ["/Movies/a.mkv"]
    events = plugin_module.eventmanager.events
    assert len(events) == 1
    data = events[0][1]["data"]
    assert data["removed"] == [{"file_id": "f1", "path": "/Movies/a.mkv"}]
    assert [item["file_id"] for item in data["added"]] == ["f2"]


def test_unchanged_refresh_does_not_publish(plugin_module: Any) -> None:
    """没有变化的刷新不发送空事件。"""
    instance = _new_plugin(
        plugin_module,
        {"enabled": True, "strm_notify": True, "strm_plugin_id": "GDriveStrm"},
    )
    _save(plugin_module, instance)
    plugin_module.eventmanager.events.clear()
    _save(plugin_module, instance)
    assert plugin_module.eventmanager.events == []


def test_archive_upsert_publishes_event(plugin_module: Any) -> None:
    """归档入树增量写入后发送 kind=archive 的事件。"""
    instance = _new_plugin(
        plugin_module,
        {"enabled": True, "strm_notify": True, "strm_plugin_id": "GDriveStrm"},
    )
    plugin_module.eventmanager.events.clear()
    node = plugin_module.TreeNodeData(
        file_id="f9",
        parent_file_id="root",
        name="new.mkv",
        mime_type="video/x-matroska",
        is_dir=False,
        size=1,
        modified_time=0.0,
        created_time=0.0,
        path="/new.mkv",
        depth=1,
        md5="",
        trashed=False,
        shortcut_target_id="",
    )
    added, updated = instance._upsert_nodes([node])
    assert [item.file_id for item in added] == ["f9"]
    assert updated == []
    events = plugin_module.eventmanager.events
    assert len(events) == 1
    data = events[0][1]["data"]
    assert data["kind"] == "archive"
    assert [item["file_id"] for item in data["added"]] == ["f9"]


def test_archive_event_keeps_parent_dirs_when_file_missing(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """云端只有上层目录、没有目标文件时，目录照样入树，记录标失败。"""
    instance = _new_plugin(plugin_module)
    seed = [
        {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
        {"id": "show", "name": "Show", "mimeType": FOLDER, "parents": ["tv"]},
    ]
    _save_files(plugin_module, instance, seed)
    _FakeArchiveClient.files = {
        "root": {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        "tv": {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
        "show": {"id": "show", "name": "Show", "mimeType": FOLDER, "parents": ["tv"]},
        "s4": {"id": "s4", "name": "Season 4", "mimeType": FOLDER, "parents": ["show"]},
        # 注意：Season 4 下没有任何文件
    }
    _FakeArchiveClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="allDrives"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeArchiveClient)
    instance._handle_event_target("", "/电视剧/Show/Season 4/E07.mkv", 51)
    with instance._session() as session:
        rows = {
            row.file_id: row
            for row in session.scalars(select(plugin_module.TreeNode))
        }
        link = session.scalar(
            select(plugin_module.ArchiveLink).where(
                plugin_module.ArchiveLink.history_id == 51
            )
        )
    # 真实存在的季度目录必须入树
    assert rows["s4"].path == "/电视剧/Show/Season 4/"
    assert rows["s4"].parent_file_id == "show"
    # 文件不存在：记录失败并说明原因
    assert link is not None
    assert link.status == "failed"
    assert "目标文件不在云端" in link.error


def test_archive_scan_reports_missing_file_with_existing_dirs(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """轮询模式下同样保留已存在的季度目录，并把记录标为失败。"""
    instance = _new_plugin(plugin_module)
    _save_files(
        plugin_module,
        instance,
        [
            {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
            {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
            {"id": "show", "name": "Show", "mimeType": FOLDER, "parents": ["tv"]},
        ],
    )
    _FakeArchiveClient.files = {
        "root": {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
        "tv": {"id": "tv", "name": "电视剧", "mimeType": FOLDER, "parents": ["root"]},
        "show": {"id": "show", "name": "Show", "mimeType": FOLDER, "parents": ["tv"]},
        "s5": {"id": "s5", "name": "Season 5", "mimeType": FOLDER, "parents": ["show"]},
    }
    _FakeArchiveClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="allDrives"
    )
    _FakeArchiveSource.records = [
        plugin_module.ArchiveRecord(
            history_id=52,
            dest="/电视剧/Show/Season 5/E01.mkv",
            dest_storage="gdrive",
            dest_fileitem={"path": "/电视剧/Show/Season 5/E01.mkv", "type": "file"},
            files=[],
        )
    ]
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeArchiveClient)
    monkeypatch.setattr(plugin_module, "ArchiveSource", _FakeArchiveSource)
    result = instance.scan_archive()
    assert result["failed"] == 1
    assert result["processed"] == 0
    with instance._session() as session:
        row = session.scalar(
            select(plugin_module.TreeNode).where(plugin_module.TreeNode.file_id == "s5")
        )
        link = session.scalar(
            select(plugin_module.ArchiveLink).where(
                plugin_module.ArchiveLink.history_id == 52
            )
        )
    assert row is not None and row.path == "/电视剧/Show/Season 5/"
    assert link.status == "failed"
    assert link.node_count == 1


class _FakeChangeClient:
    """变更父链解析用的假客户端。"""

    def __init__(self, files: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
        self.files = files or {}

    def get_file(self, file_id: str, fields: str = "") -> Dict[str, Any]:
        return self.files[file_id]


def _change(
    file_id: str,
    *,
    name: str = "",
    mime_type: str = "video/x-matroska",
    parents: Optional[List[str]] = None,
    removed: bool = False,
    trashed: bool = False,
    size: str = "10",
) -> Dict[str, Any]:
    """构造 changes.list 的 Change 对象。"""
    payload: Dict[str, Any] = {"fileId": file_id, "changeType": "file"}
    if removed:
        payload["removed"] = True
        return payload
    payload["removed"] = False
    payload["file"] = {
        "id": file_id,
        "name": name or file_id,
        "mimeType": mime_type,
        "parents": parents or [],
        "size": size,
        "trashed": trashed,
        "modifiedTime": "2026-12-11T00:00:00.000Z",
        "createdTime": "2026-12-10T00:00:00.000Z",
    }
    return payload


def _apply_changes(instance: Any, changes: List[Dict[str, Any]], client: Any = None):
    """调用增量应用并返回变更集。"""
    return instance._apply_changes(
        client or _FakeChangeClient(),
        changes,
        root_id="root",
        root_path="/",
    )


def test_apply_changes_adds_file(plugin_module: Any) -> None:
    """新文件按父目录路径入树。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    added, updated, removed = _apply_changes(instance, [
        _change("f2", name="b.mkv", parents=["d1"], size="20"),
    ])
    assert [node.file_id for node in added] == ["f2"]
    assert added[0].path == "/Movies/b.mkv"
    assert updated == [] and removed == []
    with instance._session() as session:
        row = session.scalar(
            select(plugin_module.TreeNode).where(
                plugin_module.TreeNode.file_id == "f2"
            )
        )
    assert row is not None
    assert row.path == "/Movies/b.mkv"
    assert row.size == 20


def test_apply_changes_resolves_shortcut_target_parent(
    plugin_module: Any,
) -> None:
    """快捷方式目标目录下的新增文件按快捷方式路径入树。"""
    instance = _new_plugin(plugin_module)
    _save_files(
        plugin_module,
        instance,
        [
            {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
            {
                "id": "shortcut",
                "name": "测试",
                "mimeType": SHORTCUT,
                "parents": ["root"],
                "shortcutDetails": {
                    "targetId": "target",
                    "targetMimeType": FOLDER,
                },
            },
            {
                "id": "target",
                "name": "测试",
                "mimeType": FOLDER,
                "parents": ["team-root"],
            },
        ],
    )
    added, updated, removed = _apply_changes(instance, [
        _change("newfile", name="a.mkv", parents=["target"], size="20"),
    ])
    assert [node.file_id for node in added] == ["newfile"]
    assert added[0].path == "/测试/a.mkv"
    assert added[0].parent_file_id == "shortcut"
    assert updated == [] and removed == []


def test_apply_changes_falls_back_when_shortcut_target_changes(
    plugin_module: Any,
) -> None:
    """快捷方式目标目录自身变化必须回退全量刷新。"""
    instance = _new_plugin(plugin_module)
    _save_files(
        plugin_module,
        instance,
        [
            {"id": "root", "name": "Root", "mimeType": FOLDER, "parents": []},
            {
                "id": "shortcut",
                "name": "测试",
                "mimeType": SHORTCUT,
                "parents": ["root"],
                "shortcutDetails": {
                    "targetId": "target",
                    "targetMimeType": FOLDER,
                },
            },
            {
                "id": "target",
                "name": "测试",
                "mimeType": FOLDER,
                "parents": ["team-root"],
            },
        ],
    )
    with pytest.raises(plugin_module._ChangesFallbackRequired):
        _apply_changes(instance, [
            _change("target", name="测试", mime_type=FOLDER, parents=["team-root"]),
        ])
    with pytest.raises(plugin_module._ChangesFallbackRequired):
        _apply_changes(instance, [_change("target", removed=True)])


def test_apply_changes_moves_file(plugin_module: Any) -> None:
    """文件移动到根目录后路径更新。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    added, updated, removed = _apply_changes(instance, [
        _change("f1", name="a.mkv", parents=["root"]),
    ])
    assert added == [] and removed == []
    assert [node.file_id for node in updated] == ["f1"]
    with instance._session() as session:
        row = session.scalar(
            select(plugin_module.TreeNode).where(
                plugin_module.TreeNode.file_id == "f1"
            )
        )
    assert row is not None and row.path == "/a.mkv"


def test_apply_changes_renames_folder_and_descendants(plugin_module: Any) -> None:
    """目录重命名后子树路径与深度同步更新。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    added, updated, removed = _apply_changes(instance, [
        _change("d1", name="Films", mime_type=FOLDER, parents=["root"]),
    ])
    assert added == [] and removed == []
    updated_ids = {node.file_id for node in updated}
    assert updated_ids == {"d1", "f1"}
    with instance._session() as session:
        rows = {
            row.file_id: row
            for row in session.scalars(select(plugin_module.TreeNode))
        }
    assert rows["d1"].path == "/Films/"
    assert rows["f1"].path == "/Films/a.mkv"
    assert rows["f1"].depth == rows["d1"].depth + 1


def test_apply_changes_removes_file_and_folder_tree(plugin_module: Any) -> None:
    """删除文件；删除目录时清理整棵子树。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    _, _, removed = _apply_changes(instance, [_change("f1", removed=True)])
    assert removed == [("f1", "/Movies/a.mkv")]
    with instance._session() as session:
        assert session.scalar(
            select(plugin_module.TreeNode).where(
                plugin_module.TreeNode.file_id == "f1"
            )
        ) is None

    _, _, removed = _apply_changes(instance, [_change("d1", removed=True)])
    assert {item[0] for item in removed} == {"d1"}
    with instance._session() as session:
        rows = list(session.scalars(select(plugin_module.TreeNode)))
    assert {row.file_id for row in rows} == {"root"}


def test_apply_changes_trash_respects_include_trashed(plugin_module: Any) -> None:
    """未开启包含回收站时，trashed 文件按删除处理。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    _, _, removed = _apply_changes(instance, [
        _change("f1", trashed=True, parents=["d1"]),
    ])
    assert removed == [("f1", "/Movies/a.mkv")]

    keep = _new_plugin(plugin_module, {"enabled": True, "include_trashed": True})
    _save(plugin_module, keep)
    added, updated, removed = _apply_changes(keep, [
        _change("f1", trashed=True, parents=["d1"]),
    ])
    assert removed == []
    assert updated and updated[0].trashed is True


def test_apply_changes_builds_missing_ancestors(plugin_module: Any) -> None:
    """父目录尚未入树时向上补建可连接根节点的目录。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    client = _FakeChangeClient({
        "d2": {
            "id": "d2",
            "name": "New",
            "mimeType": FOLDER,
            "parents": ["d1"],
        },
    })
    added, updated, removed = _apply_changes(instance, [
        _change("f3", name="c.mkv", parents=["d2"]),
    ], client)
    assert {node.file_id for node in added} == {"d2", "f3"}
    with instance._session() as session:
        rows = {
            row.file_id: row
            for row in session.scalars(select(plugin_module.TreeNode))
        }
    assert rows["d2"].path == "/Movies/New/"
    assert rows["f3"].path == "/Movies/New/c.mkv"
    assert removed == []


def test_apply_changes_ignores_out_of_root(plugin_module: Any) -> None:
    """根范围外的文件不写入。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    client = _FakeChangeClient({
        "outside": {
            "id": "outside",
            "name": "Outside",
            "mimeType": FOLDER,
            "parents": [],
        },
    })
    added, updated, removed = _apply_changes(instance, [
        _change("f4", name="d.mkv", parents=["outside"]),
    ], client)
    assert added == [] and updated == [] and removed == []


def test_apply_changes_removes_node_moved_out_of_root(
    plugin_module: Any,
) -> None:
    """已在树中的节点移出根范围后应删除，避免残留。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    client = _FakeChangeClient({
        "outside": {
            "id": "outside",
            "name": "Outside",
            "mimeType": FOLDER,
            "parents": [],
        },
    })
    added, updated, removed = _apply_changes(instance, [
        _change("f1", name="a.mkv", parents=["outside"]),
    ], client)
    assert added == [] and updated == []
    assert removed == [("f1", "/Movies/a.mkv")]
    with instance._session() as session:
        assert session.scalar(
            select(plugin_module.TreeNode).where(
                plugin_module.TreeNode.file_id == "f1"
            )
        ) is None


def test_apply_changes_falls_back_for_shortcut(plugin_module: Any) -> None:
    """快捷方式变更要求回退全量刷新。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    with pytest.raises(plugin_module._ChangesFallbackRequired):
        _apply_changes(instance, [
            _change("s1", name="link", mime_type=SHORTCUT, parents=["d1"]),
        ])


def test_apply_changes_falls_back_for_root_change(plugin_module: Any) -> None:
    """根节点自身变化要求回退全量刷新。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    with pytest.raises(plugin_module._ChangesFallbackRequired):
        _apply_changes(instance, [
            _change("root", name="Renamed", mime_type=FOLDER, parents=[]),
        ])


def test_apply_changes_rolls_back_on_fallback(plugin_module: Any) -> None:
    """回退全量时不得留下本批已写入的半成品。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    with pytest.raises(plugin_module._ChangesFallbackRequired):
        _apply_changes(instance, [
            _change("f9", name="x.mkv", parents=["root"]),
            _change("s1", name="link", mime_type=SHORTCUT, parents=["root"]),
        ])
    with instance._session() as session:
        row = session.scalar(
            select(plugin_module.TreeNode).where(
                plugin_module.TreeNode.file_id == "f9"
            )
        )
    assert row is None


class _FakeIngestClient:
    """增量入树用的假客户端。"""

    captured: Dict[str, Any] = {}
    error: Optional[BaseException] = None
    changes: List[Dict[str, Any]] = []

    def __init__(self, **kwargs: Any) -> None:
        pass

    def get_start_page_token(self, **kwargs: Any) -> str:
        return "start-token"

    def list_changes(self, **kwargs: Any) -> Any:
        type(self).captured["stop_event"] = kwargs.get("stop_event")
        if type(self).error is not None:
            raise type(self).error
        return list(type(self).changes), "next-token"

    def get_file(self, file_id: str, **kwargs: Any) -> Dict[str, Any]:
        """父链解析用：返回不在树中的根级文件。"""
        return {
            "id": file_id,
            "name": file_id,
            "mimeType": FOLDER,
            "parents": [],
        }

    def close(self) -> None:
        pass


def test_init_plugin_resets_stop_event(plugin_module: Any) -> None:
    """重新初始化后停止事件必须复位，否则增量同步会被误判为取消。"""
    instance = _new_plugin(plugin_module)
    assert instance._stop_event.is_set() is False
    instance.stop_service()
    assert instance._stop_event.is_set() is True
    instance.init_plugin({"enabled": True})
    assert instance._stop_event.is_set() is False


def test_changes_ingest_runs_after_init(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """初始化后的增量同步不应带着已 set 的停止事件。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    instance.save_data(plugin_module.CHANGES_CURSOR_KEY, {"page_token": "t0"})
    _FakeIngestClient.error = None
    _FakeIngestClient.captured = {}
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeIngestClient)
    assert instance._run_changes_ingest({}) is True
    stop_event = _FakeIngestClient.captured["stop_event"]
    assert stop_event is not None and stop_event.is_set() is False
    cursor = instance.get_data(plugin_module.CHANGES_CURSOR_KEY)
    assert cursor["page_token"] == "next-token"
    # 空 changes.list 不产生入树事件，只在 Kafka/增量同步状态里更新。
    assert all(
        event["trigger"] != "changes"
        for event in _ingest_events(instance, plugin_module)
    )


def test_changes_ingest_pagination_overrun_falls_back(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """分页超限时回退全量刷新且不推进游标。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    instance.save_data(plugin_module.CHANGES_CURSOR_KEY, {"page_token": "t0"})
    _FakeIngestClient.error = plugin_module.GDriveTreeChangesTruncated(
        "changes.list 超过 1 页"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeIngestClient)
    calls: List[bool] = []
    monkeypatch.setattr(
        instance, "start_refresh", lambda trigger="manual": calls.append(True) or True,
    )
    try:
        assert instance._run_changes_ingest({}) is False
    finally:
        _FakeIngestClient.error = None
    assert calls == [True]
    cursor = instance.get_data(plugin_module.CHANGES_CURSOR_KEY)
    assert cursor["page_token"] == "t0"
    assert "超过 1 页" in cursor["last_error"]


def test_changes_ingest_stopping_skips_fallback_refresh(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """停用过程中触发的回退不得再启动全量刷新线程。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    instance.save_data(plugin_module.CHANGES_CURSOR_KEY, {"page_token": "t0"})
    instance._stop_event.set()
    _FakeIngestClient.error = plugin_module.GDriveTreeChangesTruncated(
        "changes.list 超过 1 页"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeIngestClient)
    calls: List[bool] = []
    monkeypatch.setattr(
        instance, "start_refresh", lambda trigger="manual": calls.append(True) or True,
    )
    try:
        assert instance._run_changes_ingest({}) is False
    finally:
        _FakeIngestClient.error = None
    assert calls == []



# ----------------------------------------------------------------------
# 监控日志与仪表盘
# ----------------------------------------------------------------------
def _ingest_events(instance: Any, module: Any) -> List[Dict[str, Any]]:
    """读取入树事件列表。"""
    status = instance.get_data(module.INGEST_STATUS_KEY)
    return list((status or {}).get("events") or [])


def _node_payload(module: Any, file_id: str, path: str, *, is_dir: bool = False) -> Any:
    """构造一个建树节点。"""
    return module.TreeNodeData(
        file_id=file_id,
        parent_file_id="root",
        name=path.rstrip("/").rsplit("/", 1)[-1] or "root",
        mime_type=FOLDER if is_dir else "video/x-matroska",
        is_dir=is_dir,
        size=0 if is_dir else 10,
        modified_time=0.0,
        created_time=0.0,
        path=path,
        depth=1,
        md5="",
        trashed=False,
        shortcut_target_id="",
    )


def test_manual_refresh_records_ingest_event(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """手动刷新写入 trigger=manual 的事件和最近节点。"""
    instance = _new_plugin(plugin_module)
    _FakeClient.fail = False
    _FakeClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="user"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeClient)
    assert instance.start_refresh(trigger="manual") is True
    instance._thread.join(timeout=5)
    events = _ingest_events(instance, plugin_module)
    assert events
    assert events[0]["trigger"] == "manual"
    assert events[0]["trigger_label"] == "手动刷新"
    assert events[0]["added"] >= 1
    status = instance.get_data(plugin_module.INGEST_STATUS_KEY)
    assert status["recent_nodes"]
    assert status["recent_nodes"][0]["trigger"] == "manual"
    assert status["recent_nodes"][0]["action"] == "added"


def test_scheduler_records_trigger_and_status(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """定时入口写入 scheduler 事件与调度结果。"""
    instance = _new_plugin(plugin_module)
    _FakeClient.fail = False
    _FakeClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="user"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeClient)
    instance.refresh_from_scheduler()
    instance._thread.join(timeout=5)
    scheduler_status = instance.get_data(plugin_module.SCHEDULER_STATUS_KEY)
    assert scheduler_status["last_result"] == "started"
    assert scheduler_status["run_count"] == 1
    events = _ingest_events(instance, plugin_module)
    assert events[0]["trigger"] == "scheduler"
    assert events[0]["trigger_label"] == "定时刷新"


def test_failed_refresh_does_not_record_ingest_event(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """刷新失败只落 meta.error，不占用最新入树事件。"""
    instance = _new_plugin(plugin_module)
    _FakeClient.fail = True
    _FakeClient.error = plugin_module.GDriveTreeError("network down")
    _FakeClient.root_info = plugin_module.RootInfo(
        file_id="root", name="Root", drive_id="", corpora="user"
    )
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeClient)
    assert instance.start_refresh(trigger="manual") is True
    instance._thread.join(timeout=5)
    assert _ingest_events(instance, plugin_module) == []
    meta = instance._load_meta()
    assert meta["status"] == "failed"
    assert meta["error"] == "network down"


def test_strm_notify_status_is_saved(plugin_module: Any) -> None:
    """STRM 开启时保存最近一次通知内容。"""
    instance = _new_plugin(plugin_module)
    instance._strm_notify = True
    instance._strm_plugin_id = "GDriveStrm"
    node = _node_payload(plugin_module, "f1", "/Movies/a.mkv")
    change = plugin_module.change_from_nodes("refresh", added=[node])
    instance._publish_tree_change(change)
    status = instance.get_data(plugin_module.STRM_STATUS_KEY)
    assert status["ok"] is True
    assert status["target"] == "GDriveStrm"
    assert status["sample"] == ["/Movies/a.mkv"]


def test_strm_notify_disabled_writes_nothing(plugin_module: Any) -> None:
    """STRM 关闭时不写通知状态。"""
    instance = _new_plugin(plugin_module)
    instance._strm_notify = False
    node = _node_payload(plugin_module, "f1", "/Movies/a.mkv")
    instance._publish_tree_change(
        plugin_module.change_from_nodes("refresh", added=[node])
    )
    assert instance.get_data(plugin_module.STRM_STATUS_KEY) is None


def test_archive_upsert_records_event(plugin_module: Any) -> None:
    """归档补录写入 trigger=archive 的事件。"""
    instance = _new_plugin(plugin_module)
    node = _node_payload(plugin_module, "a1", "/电视剧/Show/", is_dir=True)
    instance._upsert_nodes([node], detail="归档记录 #7 → /电视剧/Show/")
    events = _ingest_events(instance, plugin_module)
    assert events[0]["trigger"] == "archive"
    assert "归档记录 #7" in events[0]["detail"]


def test_changes_ingest_records_event(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """Kafka 增量成功写入 trigger=changes 的事件。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    instance.save_data(plugin_module.CHANGES_CURSOR_KEY, {"page_token": "t0"})
    _FakeIngestClient.error = None
    _FakeIngestClient.changes = [
        _change("f2", name="b.mkv", parents=["d1"], size="20"),
    ]
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeIngestClient)
    try:
        assert instance._run_changes_ingest({"channel_id": "channel-123456"}) is True
    finally:
        _FakeIngestClient.changes = []
    events = _ingest_events(instance, plugin_module)
    assert events[0]["trigger"] == "changes"
    assert "topic=" in events[0]["detail"]
    assert "channel=channel-" in events[0]["detail"]
    status = instance.get_data(plugin_module.INGEST_STATUS_KEY)
    assert status["recent_nodes"][0]["path"] == "/Movies/b.mkv"
    assert status["recent_nodes"][0]["action"] == "added"


def test_changes_ingest_records_skip_stats(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """范围外变更计入跳过原因，并写入游标与日志。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    instance.save_data(plugin_module.CHANGES_CURSOR_KEY, {"page_token": "t0"})
    _FakeIngestClient.error = None
    _FakeIngestClient.changes = [
        _change("outside", name="x.mkv", parents=["other"]),
    ]
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeIngestClient)
    plugin_module.logger.messages.clear()
    try:
        assert instance._run_changes_ingest({}) is True
    finally:
        _FakeIngestClient.changes = []
    cursor = instance.get_data(plugin_module.CHANGES_CURSOR_KEY)
    assert cursor["last_change_count"] == 1
    assert cursor["last_added"] == 0
    assert cursor["last_skip_counts"]["outside_root"] == 1
    text = "\n".join(plugin_module.logger.messages)
    assert "changes.list 返回 1 条变更" in text
    assert "变更 #1" in text
    assert "fileId=outside" in text
    assert "跳过原因：不在树根范围=1" in text


def test_changes_ingest_logs_change_details(
    plugin_module: Any, monkeypatch: Any
) -> None:
    """拉取到变更时 INFO 日志输出变更摘要。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    instance.save_data(plugin_module.CHANGES_CURSOR_KEY, {"page_token": "t0"})
    _FakeIngestClient.error = None
    _FakeIngestClient.changes = [
        _change("f2", name="b.mkv", parents=["d1"], size="20"),
    ]
    monkeypatch.setattr(plugin_module, "GDriveTreeClient", _FakeIngestClient)
    plugin_module.logger.messages.clear()
    try:
        assert instance._run_changes_ingest({}) is True
    finally:
        _FakeIngestClient.changes = []
    text = "\n".join(plugin_module.logger.messages)
    assert "changes.list 返回 1 条变更" in text
    assert "name=b.mkv" in text
    assert "parents=[d1]" in text


def test_clear_records_event(plugin_module: Any) -> None:
    """清空操作写入 trigger=clear 的事件。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    instance.api_clear()
    events = _ingest_events(instance, plugin_module)
    assert events[0]["trigger"] == "clear"
    assert events[0]["removed"] == 3


def test_dashboard_falls_back_to_latest_tree_nodes(plugin_module: Any) -> None:
    """监控日志为空时用目录树最近入库节点兜底，不再显示“暂无”。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    instance.save_data(plugin_module.INGEST_STATUS_KEY, {})
    snapshot = instance._dashboard_snapshot()
    ingest = snapshot["ingest"]
    assert ingest.get("fallback") is True
    assert ingest["recent_nodes"]
    node = ingest["recent_nodes"][0]
    assert node["trigger_label"] == "未记录来源"
    assert node["action_label"] == "已在树中"
    assert node["path"]


def _collect_page(node: Any, components: List[str], texts: List[str]) -> None:
    """递归收集页面组件名与文本。"""
    if isinstance(node, dict):
        name = node.get("component")
        if isinstance(name, str):
            components.append(name)
        text = node.get("text")
        if isinstance(text, str):
            texts.append(text)
        for item in node.get("content") or []:
            _collect_page(item, components, texts)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _collect_page(item, components, texts)


def test_get_page_renders_dashboard(plugin_module: Any) -> None:
    """正常状态页面无 VAlert/分页，包含最新入树。"""
    instance = _new_plugin(plugin_module)
    _save(plugin_module, instance)
    page = instance.get_page()
    components: List[str] = []
    texts: List[str] = []
    _collect_page(page, components, texts)
    joined = " ".join(texts)
    assert "VAlert" not in components
    assert "最新入树" in joined
    assert "上一页" not in joined
    assert "下一页" not in joined
