"""GDriveStrm 实例级测试：宿主桩 + 两个 SQLite 库。"""

from __future__ import annotations

import importlib.util
import queue
import sys
import threading
import types
from pathlib import Path
from queue import Empty
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import StaticPool

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins.v3" / "gdrivestrm"
PLUGIN_PATH = PLUGIN_DIR / "__init__.py"
PACKAGE_NAME = "gdrivestrm_plugin_under_test"
STUB_NAMES = (
    "app",
    "app.schemas",
    "app.schemas.types",
    "app.sdk",
    "app.sdk.config",
    "app.sdk.database",
    "app.sdk.events",
    "app.sdk.logging",
    "app.sdk.plugin",
)
URL_TEMPLATE = (
    "https://www.googleapis.com/drive/v3/files/"
    "{fileId}?alt=media&supportsAllDrives=true"
)


class _StubEventType:
    """宿主 EventType 的最小替身。"""

    PluginTriggered = "plugin.triggered"


class _StubMessageType:
    """宿主 MessageType 的最小替身。"""

    Organize = "整理入库"
    Plugin = "插件"


class _StubEventManager:
    """宿主 eventmanager 的最小替身。"""

    def register(self, *args: Any, **kwargs: Any):
        """返回保持原函数不变的装饰器。"""

        def decorator(func):
            return func

        return decorator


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


class _Database:
    """插件库句柄的最小替身。"""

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
    """宿主 _PluginBase 的最小替身，按 plugin_id 路由数据库。"""

    def __init__(self) -> None:
        self._databases: Dict[str, _Database] = {}
        self._data: Dict[str, Any] = {}
        self.messages: List[Dict[str, Any]] = []

    def post_message(self, **kwargs: Any) -> None:
        """记录发送的通知。"""
        self.messages.append(kwargs)

    def get_config(self, plugin_id: Optional[str] = None) -> Any:
        """返回预设配置。"""
        return None

    def get_database(self, plugin_id: Optional[str] = None) -> _Database:
        """按插件 ID 返回数据库句柄。"""
        key = plugin_id or type(self).__name__
        if key not in self._databases:
            self._databases[key] = _Database()
        return self._databases[key]

    def save_data(self, key: str, value: Any, plugin_id: Optional[str] = None) -> None:
        """模拟数据保存。"""
        self._data[key] = value

    def get_data(self, key: Optional[str] = None, plugin_id: Optional[str] = None) -> Any:
        """模拟数据读取。"""
        return self._data.get(key) if key else dict(self._data)

    def del_data(self, key: str, plugin_id: Optional[str] = None) -> Any:
        """模拟数据删除。"""
        return self._data.pop(key, None)


class _FakeDownloader:
    """记录调用并写入预设内容，避免真实网络请求。"""

    def __init__(
        self,
        contents: Optional[Dict[str, bytes]] = None,
        errors: Optional[Dict[str, Exception]] = None,
    ) -> None:
        self.contents = contents or {}
        self.errors = errors or {}
        self.calls: List[Dict[str, Any]] = []

    def download(
        self,
        file_id: str,
        target: Path,
        *,
        stop_event: Any = None,
        max_bytes: Optional[int] = None,
    ) -> int:
        """写入元数据；按 file_id 注入错误。"""
        self.calls.append({"file_id": file_id, "target": Path(target)})
        error = self.errors.get(file_id)
        if error is not None:
            raise error
        data = self.contents.get(file_id, b"meta")
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        Path(target).write_bytes(data)
        return len(data)

    def close(self) -> None:
        """模拟关闭。"""


def _declarative_base() -> type[DeclarativeBase]:
    """构造独立的声明式基类。"""

    class Base(DeclarativeBase):
        pass

    return Base


def _install_stubs(config_path: Path) -> None:
    """在 sys.modules 中安装 app.* 桩。"""
    app = types.ModuleType("app")
    schemas = types.ModuleType("app.schemas")
    schema_types = types.ModuleType("app.schemas.types")
    sdk = types.ModuleType("app.sdk")
    config = types.ModuleType("app.sdk.config")
    database = types.ModuleType("app.sdk.database")
    events = types.ModuleType("app.sdk.events")
    logging_module = types.ModuleType("app.sdk.logging")
    plugin_module = types.ModuleType("app.sdk.plugin")
    schema_types.EventType = _StubEventType
    schema_types.MessageType = _StubMessageType
    config.settings = SimpleNamespace(CONFIG_PATH=config_path)
    database.plugin_declarative_base = _declarative_base
    events.Event = object
    events.eventmanager = _StubEventManager()
    logging_module.logger = _StubLogger()
    plugin_module._PluginBase = _StubPluginBase
    schemas.types = schema_types
    sdk.config = config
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
        "app.sdk.config": config,
        "app.sdk.database": database,
        "app.sdk.events": events,
        "app.sdk.logging": logging_module,
        "app.sdk.plugin": plugin_module,
    })


@pytest.fixture(scope="module")
def plugin_module(tmp_path_factory: Any):
    """加载插件包并恢复宿主模块。"""
    config_path = tmp_path_factory.mktemp("config")
    saved = {name: sys.modules.get(name) for name in STUB_NAMES + (PACKAGE_NAME,)}
    _install_stubs(config_path)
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


def _seed_tree(database: _Database, nodes: List[Dict[str, Any]], root_path: str = "/") -> None:
    """建目录树表并写入节点。"""
    with database.engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE IF NOT EXISTS tree_meta (id INTEGER PRIMARY KEY, root_path TEXT)")
        )
        connection.execute(
            text("INSERT OR REPLACE INTO tree_meta (id, root_path) VALUES (1, :path)"),
            {"path": root_path},
        )
        connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS tree_node (file_id TEXT, name TEXT, path TEXT, "
                "size INTEGER, modified_time REAL, shortcut_target_id TEXT, is_dir BOOLEAN)"
            )
        )
        for node in nodes:
            connection.execute(
                text(
                    "INSERT INTO tree_node (file_id, name, path, size, modified_time, "
                    "shortcut_target_id, is_dir) VALUES (:file_id, :name, :path, :size, "
                    ":modified_time, :shortcut_target_id, :is_dir)"
                ),
                {
                    "file_id": node.get("file_id", ""),
                    "name": node.get("name", ""),
                    "path": node.get("path", ""),
                    "size": node.get("size", 0),
                    "modified_time": node.get("modified_time", 0.0),
                    "shortcut_target_id": node.get("shortcut_target_id", ""),
                    "is_dir": node.get("is_dir", False),
                },
            )


def _video(file_id: str, path: str, name: str = "") -> Dict[str, Any]:
    """构造视频节点。"""
    return {
        "file_id": file_id,
        "name": name or path.rsplit("/", 1)[-1],
        "path": path,
        "size": 10,
        "modified_time": 1.0,
        "is_dir": False,
    }


def _new_plugin(
    module: Any,
    output: Path,
    downloader: Optional[_FakeDownloader] = None,
    **overrides: Any,
) -> Any:
    """创建实例、装配两个库并建表。"""
    instance = module.GDriveStrm()
    instance._databases["GDriveStrm"] = _Database()
    instance._databases["GDriveTree"] = _Database()
    config = {
        "enabled": True,
        "output_dir": str(output),
        "event_watch": True,
        "cleanup": True,
    }
    config.update(overrides)
    instance.init_plugin(config)
    module.StrmMeta.metadata.create_all(instance._databases["GDriveStrm"].engine)
    # 测试直接调用 _execute，停掉后台线程并换一个空队列，避免执行时序不确定
    instance.stop_service()
    instance._queue = queue.Queue()
    # 注入假下载器：默认成功写入，避免任何真实网络请求
    instance._download_factory = lambda: (
        downloader if downloader is not None else _FakeDownloader()
    )
    return instance


def _run(instance: Any, job: Dict[str, Any], module: Any) -> None:
    """同步执行一个作业。"""
    instance._execute(job, threading.Event())


def _event(payload: Dict[str, Any], **overrides: Any) -> Any:
    """构造 PluginTriggered 事件对象。"""
    data = {
        "plugin_id": "GDriveTree",
        "event_name": "tree.changed",
        "data": payload,
    }
    data.update(overrides)
    return SimpleNamespace(event_data=data)


def test_full_sync_maps_tree_to_strm(tmp_path: Path, plugin_module: Any) -> None:
    """全量同步按树结构生成 STRM，过滤非视频。"""
    instance = _new_plugin(plugin_module, tmp_path / "out")
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        {"file_id": "d1", "name": "A", "path": "/A/", "is_dir": True},
        _video("f1", "/A/B/a.mkv"),
        {"file_id": "f2", "name": "a.srt", "path": "/A/B/a.srt", "is_dir": False},
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    written = tmp_path / "out" / "A" / "B" / "a.strm"
    assert written.read_text(encoding="utf-8") == URL_TEMPLATE.replace(
        "{fileId}", "f1"
    )
    assert not (tmp_path / "out" / "A" / "B" / "a.srt.strm").exists()
    meta = instance._load_meta()
    assert meta["status"] == "success"
    assert meta["record_count"] == 1
    assert meta["target_count"] == 1


def test_full_sync_writes_local_path_content(
    tmp_path: Path, plugin_module: Any
) -> None:
    """路径模式：内容为前缀加相对目录树根的路径。"""
    instance = _new_plugin(
        plugin_module,
        tmp_path / "out",
        content_mode="path",
        path_prefix="/home/googleDevice",
    )
    _seed_tree(
        instance._databases["GDriveTree"], [_video("f1", "/A/B/C/a.mkv")]
    )
    _run(instance, {"kind": "full"}, plugin_module)
    written = tmp_path / "out" / "A" / "B" / "C" / "a.strm"
    assert written.read_text(encoding="utf-8") == (
        "/home/googleDevice/A/B/C/a.mkv"
    )
    assert instance._load_meta()["status"] == "success"


def test_path_mode_requires_prefix(tmp_path: Path, plugin_module: Any) -> None:
    """路径模式未配置前缀时中止同步，不写文件。"""
    instance = _new_plugin(
        plugin_module,
        tmp_path / "out",
        content_mode="path",
        path_prefix="",
    )
    _seed_tree(instance._databases["GDriveTree"], [_video("f1", "/A/a.mkv")])
    _run(instance, {"kind": "full"}, plugin_module)
    meta = instance._load_meta()
    assert meta["status"] == "failed"
    assert "路径前缀" in meta["error"]
    assert not (tmp_path / "out" / "A" / "a.strm").exists()


def test_switch_to_path_mode_rewrites_url_content(
    tmp_path: Path, plugin_module: Any
) -> None:
    """从直链切换到路径模式后，旧 STRM 内容被重写。"""
    instance = _new_plugin(plugin_module, tmp_path / "out")
    _seed_tree(instance._databases["GDriveTree"], [_video("f1", "/A/a.mkv")])
    _run(instance, {"kind": "full"}, plugin_module)
    written = tmp_path / "out" / "A" / "a.strm"
    assert written.read_text(encoding="utf-8").startswith("https://")

    instance._content_mode = "path"
    instance._path_prefix = "/home/googleDevice"
    _run(instance, {"kind": "diff"}, plugin_module)
    assert written.read_text(encoding="utf-8") == "/home/googleDevice/A/a.mkv"
    assert instance._load_meta()["status"] == "success"


def test_full_sync_is_idempotent(tmp_path: Path, plugin_module: Any) -> None:
    """重复全量同步不改变已一致文件的 mtime。"""
    instance = _new_plugin(plugin_module, tmp_path / "out")
    _seed_tree(instance._databases["GDriveTree"], [_video("f1", "/a.mkv")])
    _run(instance, {"kind": "full"}, plugin_module)
    written = tmp_path / "out" / "a.strm"
    before = written.stat().st_mtime_ns
    _run(instance, {"kind": "full"}, plugin_module)
    assert written.stat().st_mtime_ns == before
    assert instance._load_meta()["skipped_count"] == 1


def test_event_adds_and_removes_strm(tmp_path: Path, plugin_module: Any) -> None:
    """事件新增生成 STRM，事件删除清理 STRM。"""
    instance = _new_plugin(plugin_module, tmp_path / "out")
    _seed_tree(instance._databases["GDriveTree"], [_video("f1", "/A/a.mkv")])
    _run(instance, {"kind": "full"}, plugin_module)
    written = tmp_path / "out" / "A" / "a.strm"
    assert written.exists()

    plugin_module.logger.messages.clear()
    added = {
        "file_id": "f2",
        "name": "b.mkv",
        "path": "/A/b.mkv",
        "is_dir": False,
        "size": 1,
        "modified_time": 1.0,
    }
    _run(instance, {"kind": "event", "payload": {"added": [added]}}, plugin_module)
    assert (tmp_path / "out" / "A" / "b.strm").exists()
    logs = "\n".join(plugin_module.logger.messages)
    assert "新增 STRM" in logs
    assert "A/b.strm" in logs

    plugin_module.logger.messages.clear()
    removed = {"file_id": "f1", "path": "/A/a.mkv"}
    _run(instance, {"kind": "event", "payload": {"removed": [removed]}}, plugin_module)
    assert not written.exists()
    assert "删除 STRM" in "\n".join(plugin_module.logger.messages)
    assert instance._load_meta()["removed_count"] == 1


def test_event_removal_keeps_file_when_cleanup_off(
    tmp_path: Path, plugin_module: Any
) -> None:
    """清理关闭时事件删除不删文件。"""
    instance = _new_plugin(plugin_module, tmp_path / "out", cleanup=False)
    _seed_tree(instance._databases["GDriveTree"], [_video("f1", "/A/a.mkv")])
    _run(instance, {"kind": "full"}, plugin_module)
    written = tmp_path / "out" / "A" / "a.strm"
    _run(
        instance,
        {"kind": "event", "payload": {"removed": [{"file_id": "f1", "path": "/A/a.mkv"}]}},
        plugin_module,
    )
    assert written.exists()


def test_diff_repairs_missing_file(tmp_path: Path, plugin_module: Any) -> None:
    """增量对账补齐被外部删除的 STRM。"""
    instance = _new_plugin(plugin_module, tmp_path / "out")
    _seed_tree(instance._databases["GDriveTree"], [_video("f1", "/A/a.mkv")])
    _run(instance, {"kind": "full"}, plugin_module)
    written = tmp_path / "out" / "A" / "a.strm"
    written.unlink()
    _run(instance, {"kind": "diff"}, plugin_module)
    assert written.exists()


def test_missing_meta_keeps_existing_files(
    tmp_path: Path, plugin_module: Any
) -> None:
    """目录树未建树时状态失败且不清空已有文件。"""
    instance = _new_plugin(plugin_module, tmp_path / "out")
    _seed_tree(instance._databases["GDriveTree"], [_video("f1", "/A/a.mkv")])
    _run(instance, {"kind": "full"}, plugin_module)
    written = tmp_path / "out" / "A" / "a.strm"
    assert written.exists()
    with instance._databases["GDriveTree"].engine.begin() as connection:
        connection.execute(text("DELETE FROM tree_meta"))
    _run(instance, {"kind": "diff"}, plugin_module)
    assert written.exists()
    assert instance._load_meta()["status"] == "failed"


def test_handler_filters_other_plugins(tmp_path: Path, plugin_module: Any) -> None:
    """其他插件或事件名的事件被忽略。"""
    instance = _new_plugin(plugin_module, tmp_path / "out")
    instance.on_plugin_triggered(_event({"added": []}, plugin_id="Other"))
    with pytest.raises(Empty):
        instance._queue.get_nowait()
    instance.on_plugin_triggered(_event({"added": []}, event_name="other.changed"))
    with pytest.raises(Empty):
        instance._queue.get_nowait()
    instance.on_plugin_triggered(_event({"added": []}))
    job = instance._queue.get_nowait()
    assert job["kind"] == "event"
    assert "收到目录树事件" in "\n".join(plugin_module.logger.messages)


def test_invalid_template_aborts_without_writing(
    tmp_path: Path, plugin_module: Any
) -> None:
    """模板缺少占位符时中止同步，不写文件也不清理旧文件。"""
    instance = _new_plugin(
        plugin_module, tmp_path / "out", url_template="https://example.test/x"
    )
    _seed_tree(instance._databases["GDriveTree"], [_video("f1", "/A/a.mkv")])
    _run(instance, {"kind": "full"}, plugin_module)
    meta = instance._load_meta()
    assert meta["status"] == "failed"
    assert "{fileId}" in meta["error"]
    assert not (tmp_path / "out" / "A" / "a.strm").exists()


def test_output_dir_change_skips_cleanup_at_new_root(
    tmp_path: Path, plugin_module: Any
) -> None:
    """切换输出目录后不删除新根目录中的用户文件，并重置记录。"""
    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"
    instance = _new_plugin(plugin_module, out1)
    _seed_tree(instance._databases["GDriveTree"], [_video("f1", "/A/a.mkv")])
    _run(instance, {"kind": "full"}, plugin_module)
    assert (out1 / "A" / "a.strm").exists()
    user_file = out2 / "User" / "keep.strm"
    user_file.parent.mkdir(parents=True)
    user_file.write_text("user-owned", encoding="utf-8")
    instance._output_dir = str(out2)
    _run(instance, {"kind": "diff"}, plugin_module)
    assert user_file.exists()
    assert (out2 / "A" / "a.strm").exists()
    assert instance._load_meta()["output_dir"] == str(out2.resolve())
    assert instance._load_meta()["record_count"] == 1


def test_name_swap_event_persists_without_unique_conflict(
    tmp_path: Path, plugin_module: Any
) -> None:
    """两个文件互换路径时，同一次事件不能触发 rel_path 唯一约束。"""
    instance = _new_plugin(plugin_module, tmp_path / "out")
    _seed_tree(
        instance._databases["GDriveTree"],
        [_video("X", "/x.mkv"), _video("Y", "/y.mkv")],
    )
    _run(instance, {"kind": "full"}, plugin_module)
    assert (tmp_path / "out" / "x.strm").exists()
    assert (tmp_path / "out" / "y.strm").exists()
    _run(
        instance,
        {
            "kind": "event",
            "payload": {
                "updated": [
                    {"file_id": "X", "name": "y.mkv", "path": "/y.mkv", "is_dir": False},
                    {"file_id": "Y", "name": "x.mkv", "path": "/x.mkv", "is_dir": False},
                ]
            },
        },
        plugin_module,
    )
    assert instance._load_meta()["status"] == "success"
    records = instance._load_records()
    assert records["x.strm"].source_file_id == "Y"
    assert records["y.strm"].source_file_id == "X"
    assert "Y" in (tmp_path / "out" / "x.strm").read_text(encoding="utf-8")
    assert "X" in (tmp_path / "out" / "y.strm").read_text(encoding="utf-8")


def test_merge_jobs_prefers_full_and_diff() -> None:
    """合并规则：full > diff > 事件；超大事件升级为 diff。"""
    module = sys.modules.get(PACKAGE_NAME)
    assert module is not None
    assert module.GDriveStrm._merge_jobs([{"kind": "diff"}, {"kind": "full"}]) == {
        "kind": "full"
    }
    assert module.GDriveStrm._merge_jobs([{"kind": "diff"}, {"kind": "event"}]) == {
        "kind": "diff"
    }
    merged = module.GDriveStrm._merge_jobs([
        {"kind": "event", "payload": {"added": [{"file_id": "1"}], "full": False}}
    ])
    assert merged["kind"] == "event"
    assert merged["payload"]["added"] == [{"file_id": "1"}]


def test_scope_prefixes_filter_full_sync(
    tmp_path: Path, plugin_module: Any
) -> None:
    """生效目录只对命中的源路径生成 STRM，相近兄弟目录被忽略。"""
    instance = _new_plugin(
        plugin_module, tmp_path / "out", scope_prefixes="/媒体库/电影"
    )
    assert instance._scope_prefixes == ("/媒体库/电影",)
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _video("f1", "/媒体库/电影/a.mkv"),
        _video("f2", "/媒体库/电影2/b.mkv"),
        _video("f3", "/其他/c.mkv"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    out = tmp_path / "out"
    assert (out / "媒体库" / "电影" / "a.strm").exists()
    assert not (out / "媒体库" / "电影2" / "b.strm").exists()
    assert not (out / "其他" / "c.strm").exists()
    assert instance._load_meta()["target_count"] == 1


def test_scope_prefixes_default_allows_all(
    tmp_path: Path, plugin_module: Any
) -> None:
    """未配置生效目录时行为与改造前一致。"""
    instance = _new_plugin(plugin_module, tmp_path / "out")
    assert instance._scope_prefixes == ()
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _video("f1", "/媒体库/电影/a.mkv"),
        _video("f2", "/其他/c.mkv"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    out = tmp_path / "out"
    assert (out / "媒体库" / "电影" / "a.strm").exists()
    assert (out / "其他" / "c.strm").exists()


def test_scope_removal_cleans_old_files_on_next_sync(
    tmp_path: Path, plugin_module: Any
) -> None:
    """把目录移出生效范围后，下一次整树对账清理其旧 STRM。"""
    instance = _new_plugin(plugin_module, tmp_path / "out")
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _video("f1", "/媒体库/电影/a.mkv"),
        _video("f2", "/媒体库/电影2/b.mkv"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    out = tmp_path / "out"
    assert (out / "媒体库" / "电影2" / "b.strm").exists()

    instance._scope_prefixes = ("/媒体库/电影",)
    _run(instance, {"kind": "diff"}, plugin_module)
    assert (out / "媒体库" / "电影" / "a.strm").exists()
    assert not (out / "媒体库" / "电影2" / "b.strm").exists()
    assert instance._load_meta()["removed_count"] == 1


def test_event_removed_ignores_scope(
    tmp_path: Path, plugin_module: Any
) -> None:
    """事件删除不受生效目录限制，范围外记录仍会清理。"""
    instance = _new_plugin(plugin_module, tmp_path / "out")
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _video("f1", "/媒体库/电影/a.mkv"),
        _video("f2", "/媒体库/电影2/b.mkv"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    out = tmp_path / "out"
    outside = out / "媒体库" / "电影2" / "b.strm"
    assert outside.exists()

    instance._scope_prefixes = ("/媒体库/电影",)
    _run(
        instance,
        {
            "kind": "event",
            "payload": {
                "removed": [{"file_id": "f2", "path": "/媒体库/电影2/b.mkv"}]
            },
        },
        plugin_module,
    )
    assert not outside.exists()
    assert (out / "媒体库" / "电影" / "a.strm").exists()


def test_event_added_respects_scope(
    tmp_path: Path, plugin_module: Any
) -> None:
    """事件新增按生效目录过滤，范围外节点不写 STRM。"""
    instance = _new_plugin(
        plugin_module, tmp_path / "out", scope_prefixes="/媒体库/电影"
    )
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
    ])
    _run(
        instance,
        {
            "kind": "event",
            "payload": {
                "added": [
                    {
                        "file_id": "in",
                        "name": "a.mkv",
                        "path": "/媒体库/电影/a.mkv",
                        "is_dir": False,
                    },
                    {
                        "file_id": "out",
                        "name": "b.mkv",
                        "path": "/媒体库/电影2/b.mkv",
                        "is_dir": False,
                    },
                ]
            },
        },
        plugin_module,
    )
    out = tmp_path / "out"
    assert (out / "媒体库" / "电影" / "a.strm").exists()
    assert not (out / "媒体库" / "电影2" / "b.strm").exists()


def test_notify_sends_media_card_per_season(
    tmp_path: Path, plugin_module: Any, monkeypatch: Any
) -> None:
    """开启通知后，按剧集+季度发送媒体卡片。"""
    monkeypatch.setattr(
        plugin_module,
        "collect_notifications",
        lambda additions, source_prefixes=(): [
            plugin_module.strm_notify.build_notification(
                plugin_module.strm_notify.group_additions(additions)[0]
            )
        ],
    )
    instance = _new_plugin(plugin_module, tmp_path / "out", notify=True)
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        {"file_id": "d1", "name": "Show (2023)", "path": "/媒体库/Show (2023)/", "is_dir": True},
        {"file_id": "d2", "name": "Season 3", "path": "/媒体库/Show (2023)/Season 3/", "is_dir": True},
        _video("f1", "/媒体库/Show (2023)/Season 3/Show.S03E01.mkv"),
        _video("f2", "/媒体库/Show (2023)/Season 3/Show.S03E02.mkv"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    assert len(instance.messages) == 1
    message = instance.messages[0]
    assert message["mtype"] == "插件"
    assert "已生成 STRM" in message["title"]
    assert "第 3 季" in message["title"]
    assert "第1-2集" in message["title"]
    assert "共 2 个文件" in message["text"]


def test_notify_respects_source_prefixes(
    tmp_path: Path, plugin_module: Any
) -> None:
    """配置源路径前缀后，只有命中的新增文件才发通知。"""
    instance = _new_plugin(
        plugin_module,
        tmp_path / "out",
        notify=True,
        notify_source_prefixes="/媒体库/电视剧",
    )
    assert instance._notify_source_prefixes == ("/媒体库/电视剧",)
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _video("f1", "/媒体库/电视剧/A/a.mkv"),
        _video("f2", "/其他目录/B/b.mkv"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    assert len(instance.messages) == 1
    assert "A" in instance.messages[0]["title"]


def test_notify_disabled_by_default(tmp_path: Path, plugin_module: Any) -> None:
    """默认关闭通知：生成 STRM 时不发消息。"""
    instance = _new_plugin(plugin_module, tmp_path / "out")
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _video("f1", "/A/a.mkv"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    assert instance.messages == []


def test_notify_skips_when_nothing_added(
    tmp_path: Path, plugin_module: Any
) -> None:
    """没有新增文件时即使开启通知也不发送。"""
    instance = _new_plugin(plugin_module, tmp_path / "out", notify=True)
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _video("f1", "/A/a.mkv"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    instance.messages.clear()
    # 第二次全量：文件内容一致，没有新增
    _run(instance, {"kind": "full"}, plugin_module)
    assert instance.messages == []


# ----------------------------------------------------------------------
# 元数据下载
# ----------------------------------------------------------------------
def _meta(
    file_id: str,
    path: str,
    *,
    size: int = 10,
    modified_time: float = 1.0,
    shortcut: str = "",
) -> Dict[str, Any]:
    """构造元数据文件节点。"""
    return {
        "file_id": file_id,
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "size": size,
        "modified_time": modified_time,
        "shortcut_target_id": shortcut,
        "is_dir": False,
    }


def test_full_sync_downloads_metadata(
    tmp_path: Path, plugin_module: Any
) -> None:
    """全量同步同时写出 STRM 与 nfo/jpg/字幕，快捷方式用目标 ID。"""
    downloader = _FakeDownloader({
        "v1": b"mkv",
        "n1": b"<nfo/>",
        "p1": b"jpeg-bytes",
        "s1": b"subtitle",
        "real": b"shortcut-bytes",
    })
    instance = _new_plugin(plugin_module, tmp_path / "out", downloader=downloader)
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _video("v1", "/媒体库/电影/E01.mkv"),
        _meta("n1", "/媒体库/电影/E01.nfo"),
        _meta("p1", "/媒体库/电影/poster.jpg"),
        _meta("s1", "/媒体库/电影/E01.zh.srt"),
        _meta("sc", "/媒体库/电影/link.jpg", shortcut="real"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    base = tmp_path / "out" / "媒体库" / "电影"
    assert (base / "E01.strm").exists()
    assert (base / "E01.nfo").read_bytes() == b"<nfo/>"
    assert (base / "poster.jpg").read_bytes() == b"jpeg-bytes"
    assert (base / "E01.zh.srt").read_bytes() == b"subtitle"
    assert (base / "link.jpg").read_bytes() == b"shortcut-bytes"
    assert {call["file_id"] for call in downloader.calls} >= {
        "n1", "p1", "s1", "real",
    }
    assert instance._load_meta()["status"] == "success"
    metadata_meta = instance._load_metadata_meta()
    assert metadata_meta["status"] == "success"
    assert metadata_meta["added_count"] == 4
    assert metadata_meta["record_count"] == 4


def test_metadata_is_idempotent_and_tracks_source_change(
    tmp_path: Path, plugin_module: Any
) -> None:
    """重复同步跳过未变化的元数据，源变化后重新下载。"""
    downloader = _FakeDownloader({"n1": b"<nfo/>", "p1": b"jpeg"})
    instance = _new_plugin(plugin_module, tmp_path / "out", downloader=downloader)
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _meta("n1", "/A/E01.nfo"),
        _meta("p1", "/A/poster.jpg"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    written = tmp_path / "out" / "A" / "E01.nfo"
    before = written.stat().st_mtime_ns
    _run(instance, {"kind": "full"}, plugin_module)
    assert written.stat().st_mtime_ns == before
    assert instance._load_metadata_meta()["skipped_count"] == 2

    with instance._databases["GDriveTree"].engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE tree_node SET size = 5, modified_time = 9.0 "
                "WHERE file_id = 'n1'"
            )
        )
    _run(instance, {"kind": "diff"}, plugin_module)
    metadata_meta = instance._load_metadata_meta()
    assert metadata_meta["updated_count"] == 1
    assert metadata_meta["skipped_count"] == 1


def test_metadata_failure_is_isolated_from_strm(
    tmp_path: Path, plugin_module: Any
) -> None:
    """单文件下载失败只记错误，STRM 仍为成功。"""
    downloader = _FakeDownloader(
        errors={"n1": plugin_module.GDriveDownloadError("boom")}
    )
    instance = _new_plugin(plugin_module, tmp_path / "out", downloader=downloader)
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _video("v1", "/A/E01.mkv"),
        _meta("n1", "/A/E01.nfo"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    assert (tmp_path / "out" / "A" / "E01.strm").exists()
    assert instance._load_meta()["status"] == "success"
    metadata_meta = instance._load_metadata_meta()
    assert metadata_meta["status"] == "failed"
    assert metadata_meta["error_count"] >= 1
    assert "E01.nfo" in metadata_meta["error"]
    assert not (tmp_path / "out" / "A" / "E01.nfo").exists()


def test_metadata_partial_failure_keeps_success(
    tmp_path: Path, plugin_module: Any
) -> None:
    """部分文件失败时其余照常下载，阶段状态仍为成功并记录错误。"""
    downloader = _FakeDownloader(
        errors={"n1": plugin_module.GDriveDownloadError("boom")}
    )
    instance = _new_plugin(plugin_module, tmp_path / "out", downloader=downloader)
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _meta("n1", "/A/bad.nfo"),
        _meta("n2", "/A/good.nfo"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    out = tmp_path / "out" / "A"
    assert not (out / "bad.nfo").exists()
    assert (out / "good.nfo").exists()
    metadata_meta = instance._load_metadata_meta()
    assert metadata_meta["status"] == "success"
    assert metadata_meta["added_count"] == 1
    assert metadata_meta["error_count"] == 1


def test_metadata_auth_failure_marks_stage_failed(
    tmp_path: Path, plugin_module: Any
) -> None:
    """授权缺失时元数据阶段失败，STRM 不受影响。"""

    def _raise_auth() -> Any:
        raise plugin_module.GDriveDownloadAuthError("缺少 refresh_token")

    instance = _new_plugin(plugin_module, tmp_path / "out")
    instance._download_factory = _raise_auth
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _video("v1", "/A/E01.mkv"),
        _meta("n1", "/A/E01.nfo"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    assert (tmp_path / "out" / "A" / "E01.strm").exists()
    assert instance._load_meta()["status"] == "success"
    metadata_meta = instance._load_metadata_meta()
    assert metadata_meta["status"] == "failed"
    assert "refresh_token" in metadata_meta["error"]


def test_metadata_disabled_or_empty_extensions(
    tmp_path: Path, plugin_module: Any
) -> None:
    """关闭开关或清空后缀时不下载元数据，行为与改造前一致。"""
    for index, overrides in enumerate((
        {"metadata_enabled": False},
        {"metadata_extensions": ""},
    )):
        downloader = _FakeDownloader()
        out = tmp_path / f"out-{index}"
        instance = _new_plugin(
            plugin_module,
            out,
            downloader=downloader,
            **overrides,
        )
        _seed_tree(instance._databases["GDriveTree"], [
            {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
            _video("v1", "/A/E01.mkv"),
            _meta("n1", "/A/E01.nfo"),
        ])
        _run(instance, {"kind": "full"}, plugin_module)
        assert (out / "A" / "E01.strm").exists()
        assert not (out / "A" / "E01.nfo").exists()
        assert downloader.calls == []
        assert instance._load_metadata_meta() == {}


def test_metadata_cleanup_removes_recorded_only(
    tmp_path: Path, plugin_module: Any
) -> None:
    """源节点消失后删除记录内元数据，用户手动文件不受影响。"""
    downloader = _FakeDownloader()
    instance = _new_plugin(plugin_module, tmp_path / "out", downloader=downloader)
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _video("v1", "/A/E01.mkv"),
        _meta("n1", "/A/E01.nfo"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    out = tmp_path / "out" / "A"
    assert (out / "E01.nfo").exists()
    user_file = out / "user.nfo"
    user_file.write_bytes(b"user")

    with instance._databases["GDriveTree"].engine.begin() as connection:
        connection.execute(
            text("DELETE FROM tree_node WHERE file_id = 'n1'")
        )
    _run(instance, {"kind": "diff"}, plugin_module)
    assert not (out / "E01.nfo").exists()
    assert user_file.read_bytes() == b"user"
    metadata_meta = instance._load_metadata_meta()
    assert metadata_meta["removed_count"] == 1
    assert metadata_meta["record_count"] == 0


def test_metadata_respects_scope_prefixes(
    tmp_path: Path, plugin_module: Any
) -> None:
    """元数据同样受生效目录约束。"""
    downloader = _FakeDownloader()
    instance = _new_plugin(
        plugin_module,
        tmp_path / "out",
        downloader=downloader,
        scope_prefixes="/媒体库/电影",
    )
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _meta("in", "/媒体库/电影/a.nfo"),
        _meta("out", "/媒体库/电影2/b.nfo"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    out = tmp_path / "out"
    assert (out / "媒体库" / "电影" / "a.nfo").exists()
    assert not (out / "媒体库" / "电影2" / "b.nfo").exists()
    assert instance._load_metadata_meta()["record_count"] == 1


def test_event_added_downloads_metadata(
    tmp_path: Path, plugin_module: Any
) -> None:
    """事件新增元数据节点时立即下载。"""
    downloader = _FakeDownloader()
    instance = _new_plugin(plugin_module, tmp_path / "out", downloader=downloader)
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
    ])
    _run(
        instance,
        {
            "kind": "event",
            "payload": {
                "added": [_meta("n1", "/A/E01.nfo")],
            },
        },
        plugin_module,
    )
    assert (tmp_path / "out" / "A" / "E01.nfo").exists()
    assert instance._load_metadata_meta()["added_count"] == 1


def test_clear_removes_metadata_records_but_keeps_files(
    tmp_path: Path, plugin_module: Any
) -> None:
    """清空记录时同时清掉元数据记录，但不删除磁盘文件。"""
    downloader = _FakeDownloader()
    instance = _new_plugin(plugin_module, tmp_path / "out", downloader=downloader)
    _seed_tree(instance._databases["GDriveTree"], [
        {"file_id": "root", "name": "Root", "path": "/", "is_dir": True},
        _video("v1", "/A/E01.mkv"),
        _meta("n1", "/A/E01.nfo"),
    ])
    _run(instance, {"kind": "full"}, plugin_module)
    written = tmp_path / "out" / "A" / "E01.nfo"
    assert written.exists()
    assert instance._load_metadata_meta()["record_count"] == 1

    result = instance.api_clear()
    assert result["success"] is True
    assert result["data"]["metadata_deleted"] == 1
    assert instance._load_metadata_records() == {}
    assert instance._load_metadata_meta()["status"] == "idle"
    assert written.exists()
