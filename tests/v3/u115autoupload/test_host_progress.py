"""U115AutoUpload 宿主进度判定测试：验证残留进度快照不会永久阻塞上传。"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import StaticPool

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins.v3" / "u115autoupload"
PLUGIN_PATH = PLUGIN_DIR / "__init__.py"
PACKAGE_NAME = "u115autoupload_under_test"
STUB_NAMES = (
    "app",
    "app.plugins",
    "app.schemas",
    "app.schemas.file",
    "app.schemas.types",
    "app.sdk",
    "app.sdk.database",
    "app.sdk.logging",
    "app.sdk.scheduler",
    "app.sdk.services",
    "app.foundation",
    "app.foundation.crypto",
    "app.runtime",
    "app.runtime.progress",
)


class _StubLogger:
    """记录日志的宿主 logger 替身。"""

    def __init__(self) -> None:
        self.messages: List[str] = []

    def debug(self, *args: Any, **kwargs: Any) -> None:
        self.messages.append(" ".join(str(arg) for arg in args))

    info = debug
    warning = debug
    warn = debug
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
        self._database = _StubDatabase()
        self._data: Dict[str, Any] = {}

    def get_database(self, plugin_id: Optional[str] = None) -> _StubDatabase:
        """返回实例库。"""
        return self._database

    def save_data(self, key: str, value: Any, plugin_id: Optional[str] = None) -> None:
        """模拟插件数据保存。"""
        self._data[key] = value

    def get_data(self, key: Optional[str] = None, plugin_id: Optional[str] = None) -> Any:
        """模拟插件数据读取。"""
        return self._data.get(key) if key else dict(self._data)


class _FakeProgressHelper:
    """宿主 ProgressHelper 的最小替身，维护单个进度快照。"""

    _snapshots: Dict[str, Dict[str, Any]] = {}
    end_calls: List[str] = []

    def __init__(self, key: str) -> None:
        self.key = key

    def get(self) -> Optional[Dict[str, Any]]:
        """返回当前快照副本。"""
        snapshot = self._snapshots.get(self.key)
        return dict(snapshot) if snapshot else None

    def end(self, text: str = "", data: Any = None, value: Any = 100) -> None:
        """记录调用并关闭快照。"""
        _FakeProgressHelper.end_calls.append(self.key)
        snapshot = self._snapshots.get(self.key)
        if snapshot is None:
            return
        snapshot["enable"] = False
        if value is not None:
            snapshot["value"] = value


def _declarative_base() -> type[DeclarativeBase]:
    """构造独立的声明式基类。"""

    class Base(DeclarativeBase):
        pass

    return Base


def _install_stubs() -> None:
    """在 sys.modules 中安装 app.* 桩。"""
    app = types.ModuleType("app")
    plugins = types.ModuleType("app.plugins")
    schemas = types.ModuleType("app.schemas")
    schema_file = types.ModuleType("app.schemas.file")
    schema_types = types.ModuleType("app.schemas.types")
    sdk = types.ModuleType("app.sdk")
    database = types.ModuleType("app.sdk.database")
    logging_module = types.ModuleType("app.sdk.logging")
    sdk_scheduler = types.ModuleType("app.sdk.scheduler")
    sdk_services = types.ModuleType("app.sdk.services")
    foundation = types.ModuleType("app.foundation")
    crypto = types.ModuleType("app.foundation.crypto")
    runtime = types.ModuleType("app.runtime")
    progress = types.ModuleType("app.runtime.progress")

    class _FileItem:
        def __init__(self, **kwargs: Any) -> None:
            for name, value in kwargs.items():
                setattr(self, name, value)

    class _HashUtils:
        @staticmethod
        def md5(data: Any) -> str:
            import hashlib

            if isinstance(data, str):
                data = data.encode("utf-8")
            return hashlib.md5(data).hexdigest()

    plugins._PluginBase = _StubPluginBase
    schema_file.FileItem = _FileItem
    schema_types.MessageType = type("_MessageType", (), {"Plugin": "Plugin"})
    database.plugin_declarative_base = _declarative_base
    logging_module.logger = _StubLogger()
    sdk_scheduler.add_plugin_once_job = lambda *args, **kwargs: True
    sdk_scheduler.remove_plugin_once_job = lambda *args, **kwargs: None
    sdk_services.StorageHelper = type("_StorageHelper", (), {})
    crypto.HashUtils = _HashUtils
    progress.ProgressHelper = _FakeProgressHelper
    schemas.file = schema_file
    schemas.types = schema_types
    app.plugins = plugins
    app.schemas = schemas
    app.foundation = foundation
    app.runtime = runtime
    app.sdk = sdk
    foundation.crypto = crypto
    runtime.progress = progress
    sys.modules.update({
        "app": app,
        "app.plugins": plugins,
        "app.schemas": schemas,
        "app.schemas.file": schema_file,
        "app.schemas.types": schema_types,
        "app.sdk": sdk,
        "app.sdk.database": database,
        "app.sdk.logging": logging_module,
        "app.sdk.scheduler": sdk_scheduler,
        "app.sdk.services": sdk_services,
        "app.foundation": foundation,
        "app.foundation.crypto": crypto,
        "app.runtime": runtime,
        "app.runtime.progress": progress,
    })


@pytest.fixture(scope="module")
def plugin_module():
    """加载插件模块并恢复宿主模块。"""
    saved = {name: sys.modules.get(name) for name in STUB_NAMES + (PACKAGE_NAME,)}
    _install_stubs()
    try:
        spec = importlib.util.spec_from_file_location(PACKAGE_NAME, PLUGIN_PATH)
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


@pytest.fixture()
def fresh_progress():
    """每个用例前清空宿主进度桩。"""
    _FakeProgressHelper._snapshots.clear()
    _FakeProgressHelper.end_calls.clear()
    yield _FakeProgressHelper
    _FakeProgressHelper._snapshots.clear()
    _FakeProgressHelper.end_calls.clear()


def _snapshot(value: float, enable: bool = True) -> Dict[str, Any]:
    return {"enable": enable, "value": value, "text": "", "data": {}}


def test_track_host_upload_without_snapshot(plugin_module: Any) -> None:
    """没有宿主进度时认为没有上传。"""
    assert plugin_module._track_host_upload(None, None, 100.0, 900.0) == (False, None)


def test_track_host_upload_disabled_snapshot(plugin_module: Any) -> None:
    """进度快照已关闭时认为没有上传。"""
    active, state = plugin_module._track_host_upload(
        _snapshot(30, enable=False), None, 100.0, 900.0
    )
    assert active is False
    assert state is None


def test_track_host_upload_finished_snapshot(plugin_module: Any) -> None:
    """进度已到 100% 但没被结束时视为已完成。"""
    active, state = plugin_module._track_host_upload(
        _snapshot(100), None, 100.0, 900.0
    )
    assert active is False
    assert state is None


def test_track_host_upload_progressing(plugin_module: Any) -> None:
    """进度值变化说明上传仍在推进。"""
    active, state = plugin_module._track_host_upload(_snapshot(10), None, 100.0, 900.0)
    assert active is True
    assert state == {"value": 10.0, "since": 100.0, "stale": False}
    active, state = plugin_module._track_host_upload(_snapshot(20), state, 200.0, 900.0)
    assert active is True
    assert state == {"value": 20.0, "since": 200.0, "stale": False}


def test_track_host_upload_stale_after_window(plugin_module: Any) -> None:
    """进度值长时间不变后判定为残留快照。"""
    _, state = plugin_module._track_host_upload(_snapshot(42), None, 100.0, 900.0)
    active, state = plugin_module._track_host_upload(_snapshot(42), state, 900.0, 900.0)
    assert active is True
    active, state = plugin_module._track_host_upload(_snapshot(42), state, 1000.0, 900.0)
    assert active is False
    assert state["stale"] is True


def test_track_host_upload_stale_stays_stale(plugin_module: Any) -> None:
    """已判定残留的快照在进度值不变时持续放行。"""
    _, state = plugin_module._track_host_upload(_snapshot(42), None, 100.0, 900.0)
    _, state = plugin_module._track_host_upload(_snapshot(42), state, 1000.0, 900.0)
    active, state = plugin_module._track_host_upload(_snapshot(42), state, 2000.0, 900.0)
    assert active is False
    assert state["stale"] is True


def test_track_host_upload_closed_grace(plugin_module: Any) -> None:
    """进度值不变超过窗口后判定残留（句柄不可用时的兜底路径）。"""
    _, state = plugin_module._track_host_upload(
        _snapshot(42), None, 100.0, 900.0
    )
    active, state = plugin_module._track_host_upload(
        _snapshot(42), state, 700.0, 900.0
    )
    assert active is True
    active, state = plugin_module._track_host_upload(
        _snapshot(42), state, 1000.0, 900.0
    )
    assert active is False
    assert state["stale"] is True


def test_host_upload_active_releases_stale_snapshot(
    plugin_module: Any, fresh_progress: Any, monkeypatch: Any
) -> None:
    """识别到残留快照后主动结束宿主进度，后续扫描可以正常上传。"""
    monkeypatch.setattr(plugin_module, "_process_has_open_file", lambda _p: False)
    instance = plugin_module.U115AutoUpload()
    path = Path("/tmp/u115-stale-test.mkv")
    key = module_md5(plugin_module, path.as_posix())
    fresh_progress._snapshots[key] = _snapshot(42)

    # 第一次检查就应判定残留，不能要求先观察一轮
    assert instance._U115AutoUpload__host_upload_active(path) is False
    assert key in fresh_progress.end_calls
    assert fresh_progress._snapshots[key]["enable"] is False


def test_process_has_open_file_detects_handles(
    plugin_module: Any, tmp_path: Path
) -> None:
    """能区分本进程是否打开着给定文件；/proc 不可用时返回 None。"""
    target = tmp_path / "handled.mkv"
    target.write_bytes(b"x")
    with open(target, "rb") as handle:
        assert handle.read(1)
        result = plugin_module._process_has_open_file(target)
        if result is None:
            return  # 平台没有 /proc，跳过该断言
        assert result is True
    result = plugin_module._process_has_open_file(target)
    assert result is not None and result is False


def test_host_upload_active_keeps_live_upload(
    plugin_module: Any, fresh_progress: Any, monkeypatch: Any
) -> None:
    """本进程仍持有文件句柄时，保持「宿主上传中」的判定。"""
    monkeypatch.setattr(plugin_module, "_process_has_open_file", lambda _p: True)
    instance = plugin_module.U115AutoUpload()
    path = Path("/tmp/u115-live-test.mkv")
    key = module_md5(plugin_module, path.as_posix())
    fresh_progress._snapshots[key] = _snapshot(42)

    assert instance._U115AutoUpload__host_upload_active(path) is True
    assert fresh_progress.end_calls == []


def test_host_upload_active_unknown_fallback(
    plugin_module: Any, fresh_progress: Any, monkeypatch: Any
) -> None:
    """无法确认句柄时退回进度值跟踪；停滞超窗口后放行。"""
    monkeypatch.setattr(plugin_module, "_process_has_open_file", lambda _p: None)
    instance = plugin_module.U115AutoUpload()
    path = Path("/tmp/u115-unknown-test.mkv")
    key = module_md5(plugin_module, path.as_posix())
    fresh_progress._snapshots[key] = _snapshot(42)

    assert instance._U115AutoUpload__host_upload_active(path) is True
    instance._host_progress_state[path.as_posix()]["since"] -= 10000
    assert instance._U115AutoUpload__host_upload_active(path) is False
    assert key in fresh_progress.end_calls


def test_host_progress_state_persists(
    plugin_module: Any, fresh_progress: Any, monkeypatch: Any
) -> None:
    """跟踪状态写入插件数据，重载后可继续累计时间。"""
    monkeypatch.setattr(plugin_module, "_process_has_open_file", lambda _p: None)
    instance = plugin_module.U115AutoUpload()
    path = Path("/tmp/u115-persist-test.mkv")
    key = module_md5(plugin_module, path.as_posix())
    fresh_progress._snapshots[key] = _snapshot(42)

    assert instance._U115AutoUpload__host_upload_active(path) is True
    stored = instance.get_data(plugin_module.HOST_PROGRESS_DATA_KEY)
    assert str(path.as_posix()) in stored

    reloaded = plugin_module.U115AutoUpload()
    reloaded.save_data(plugin_module.HOST_PROGRESS_DATA_KEY, stored)
    reloaded._U115AutoUpload__load_host_progress_state()
    assert str(path.as_posix()) in reloaded._host_progress_state


def test_host_progress_state_prunes_expired(plugin_module: Any) -> None:
    """超过保留期的跟踪状态在加载时被丢弃。"""
    instance = plugin_module.U115AutoUpload()
    expired_since = plugin_module.time.time() - plugin_module.HOST_PROGRESS_STATE_TTL_SECONDS - 10
    instance.save_data(
        plugin_module.HOST_PROGRESS_DATA_KEY,
        {"/tmp/expired.mkv": {"value": 1.0, "since": expired_since, "stale": False}},
    )
    instance._U115AutoUpload__load_host_progress_state()
    assert instance._host_progress_state == {}


def module_md5(plugin_module: Any, value: str) -> str:
    """按插件使用的算法计算进度键。"""
    from app.foundation.crypto import HashUtils

    return HashUtils.md5(value)
