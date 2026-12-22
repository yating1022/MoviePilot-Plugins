"""U115AutoUpload 普通上传期间补做秒传探测的测试。"""

from __future__ import annotations

import importlib.util
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest
from sqlalchemy.orm import DeclarativeBase

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins.v3" / "u115autoupload"
PLUGIN_PATH = PLUGIN_DIR / "__init__.py"
PACKAGE_NAME = "u115autoupload_reprobe_under_test"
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
    "app.runtime",
    "app.runtime.stop",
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


class _StubPluginBase:
    """宿主 _PluginBase 的最小替身。"""

    def __init__(self) -> None:
        self._data: Dict[str, Any] = {}

    def save_data(self, key: str, value: Any, plugin_id: Optional[str] = None) -> None:
        """模拟插件数据保存。"""
        self._data[key] = value

    def get_data(self, key: Optional[str] = None, plugin_id: Optional[str] = None) -> Any:
        """模拟插件数据读取。"""
        return self._data.get(key) if key else dict(self._data)


class _FakeRuntimeStop:
    """宿主 runtime_stop_state 替身，记录取消/消费调用。"""

    def __init__(self) -> None:
        self.stop_paths: List[str] = []
        self.consume_paths: List[str] = []

    def stop_transfer(self, path: str) -> None:
        """记录取消请求。"""
        self.stop_paths.append(path)

    def consume_transfer_stop(self, path: str) -> bool:
        """记录消费请求并返回是否命中。"""
        self.consume_paths.append(path)
        if path in self.stop_paths:
            self.stop_paths.remove(path)
            return True
        return False


def _declarative_base() -> type[DeclarativeBase]:
    """构造独立的声明式基类。"""

    class Base(DeclarativeBase):
        pass

    return Base


def _install_stubs(runtime_stop: _FakeRuntimeStop) -> None:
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
    runtime = types.ModuleType("app.runtime")
    stop_module = types.ModuleType("app.runtime.stop")

    class _FileItem:
        def __init__(self, **kwargs: Any) -> None:
            for name, value in kwargs.items():
                setattr(self, name, value)

    plugins._PluginBase = _StubPluginBase
    schema_file.FileItem = _FileItem
    schema_types.MessageType = type("_MessageType", (), {"Plugin": "Plugin"})
    database.plugin_declarative_base = _declarative_base
    logging_module.logger = _StubLogger()
    sdk_scheduler.add_plugin_once_job = lambda *args, **kwargs: True
    sdk_scheduler.remove_plugin_once_job = lambda *args, **kwargs: None
    sdk_services.StorageHelper = type("_StorageHelper", (), {})
    stop_module.runtime_stop_state = runtime_stop
    schemas.file = schema_file
    schemas.types = schema_types
    app.plugins = plugins
    app.schemas = schemas
    app.sdk = sdk
    app.runtime = runtime
    runtime.stop = stop_module
    sys.modules.update(
        {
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
            "app.runtime": runtime,
            "app.runtime.stop": stop_module,
        }
    )


@pytest.fixture(scope="module")
def plugin_module() -> Any:
    """加载插件模块并恢复宿主模块。"""
    runtime_stop = _FakeRuntimeStop()
    saved = {name: sys.modules.get(name) for name in STUB_NAMES + (PACKAGE_NAME,)}
    _install_stubs(runtime_stop)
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


def _file_item(plugin_module: Any, name: str = "movie.mkv") -> Any:
    """构造一个文件项。"""
    return plugin_module.FileItem(
        storage="u115",
        fileid="file-1",
        path=f"/target/{name}",
        type="file",
        name=name,
        basename="movie",
        extension="mkv",
        pickcode="pick-1",
        size=1024,
        modify_time=0,
    )


def _local_file(tmp_path: Path, name: str = "movie.mkv") -> Path:
    """创建一个测试用本地文件。"""
    path = tmp_path / name
    path.write_bytes(b"x" * 1024)
    return path


class _FakeApi:
    """只实现 upload 的 115 适配器替身。"""

    def __init__(self, upload_func: Callable[..., Any]) -> None:
        self.upload_func = upload_func
        self.upload_calls = 0
        self.upload_started = threading.Event()

    def upload(self, target_dir: Any, local_path: Path, new_name: Optional[str] = None):
        """调用测试注入的上传实现。"""
        self.upload_calls += 1
        self.upload_started.set()
        return self.upload_func(target_dir, local_path, new_name)


def test_normal_upload_finishes_before_reprobe_interval(
    plugin_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """普通上传在补探测间隔前完成时不再补探测。"""
    local_path = _local_file(tmp_path)
    target_dir = plugin_module.FileItem(path="/target", fileid="dir-1")
    item = _file_item(plugin_module)
    probe_calls: List[Dict[str, Any]] = []

    def fake_probe(*args: Any, **kwargs: Any) -> Any:
        probe_calls.append(kwargs)
        return None

    monkeypatch.setattr(plugin_module, "probe_rapid_upload_once", fake_probe)

    def upload_func(*args: Any) -> Any:
        time.sleep(0.02)
        return item

    api = _FakeApi(upload_func)
    result = plugin_module.rapid_upload_with_retry(
        api,
        target_dir,
        local_path,
        retry_times=1,
        retry_interval=0,
        reprobe_interval=0.5,
        stop_requester=lambda path: True,
    )
    assert result.method == "normal"
    assert result.item is item
    assert len(probe_calls) == 1


def test_reprobe_miss_then_hit_cancels_normal_upload(
    plugin_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """补探测先未命中后命中时取消普通上传并返回补探测结果。"""
    local_path = _local_file(tmp_path)
    target_dir = plugin_module.FileItem(path="/target", fileid="dir-1")
    rapid_item = _file_item(plugin_module)
    stop_requested = threading.Event()
    stop_paths: List[Path] = []
    probe_calls: List[Dict[str, Any]] = []

    def fake_probe(*args: Any, **kwargs: Any) -> Any:
        probe_calls.append(kwargs)
        if len(probe_calls) < 3:
            return None
        return rapid_item

    monkeypatch.setattr(plugin_module, "probe_rapid_upload_once", fake_probe)

    def upload_func(*args: Any) -> Any:
        assert stop_requested.wait(timeout=2)
        # 模拟宿主在分片边界消费取消标记后返回 None
        return None

    def stop_requester(path: Path) -> bool:
        stop_paths.append(path)
        stop_requested.set()
        return True

    api = _FakeApi(upload_func)
    result = plugin_module.rapid_upload_with_retry(
        api,
        target_dir,
        local_path,
        retry_times=1,
        retry_interval=0,
        reprobe_interval=0.05,
        stop_requester=stop_requester,
    )
    assert result.method == "rapid_rescue"
    assert result.item is rapid_item
    assert result.rapid_attempt == 0
    assert result.rescue_attempt == 2
    assert result.stop_requested is True
    assert result.normal_elapsed >= 0.05
    assert stop_paths == [local_path]
    assert len(probe_calls) == 3
    # 补探测复用同一个 SHA1 缓存值
    sha1_values = {call.get("file_sha1") for call in probe_calls}
    preid_values = {call.get("file_preid") for call in probe_calls}
    assert len(sha1_values) == 1 and len(preid_values) == 1


def test_retry_times_zero_skips_reprobe(
    plugin_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """秒传探测次数为 0 时直接普通上传，不安排补探测。"""
    local_path = _local_file(tmp_path)
    target_dir = plugin_module.FileItem(path="/target", fileid="dir-1")
    item = _file_item(plugin_module)
    probe_calls: List[Any] = []

    def fake_probe(*args: Any, **kwargs: Any) -> Any:
        probe_calls.append(args)
        return None

    monkeypatch.setattr(plugin_module, "probe_rapid_upload_once", fake_probe)
    api = _FakeApi(lambda *args: item)
    result = plugin_module.rapid_upload_with_retry(
        api,
        target_dir,
        local_path,
        retry_times=0,
        retry_interval=0,
        reprobe_interval=0.05,
        stop_requester=lambda path: True,
    )
    assert result.method == "normal"
    assert result.item is item
    assert probe_calls == []


def test_reprobe_hit_after_normal_completed_prefers_rapid(
    plugin_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """补探测命中时普通上传恰好已完成，仍以秒传结果为准并清理取消标记。"""
    local_path = _local_file(tmp_path)
    target_dir = plugin_module.FileItem(path="/target", fileid="dir-1")
    normal_item = _file_item(plugin_module)
    rapid_item = _file_item(plugin_module)
    probe_calls: List[Any] = []
    cleared: List[Path] = []
    stop_paths: List[Path] = []

    def fake_probe(*args: Any, **kwargs: Any) -> Any:
        probe_calls.append(args)
        if len(probe_calls) == 1:
            return None
        time.sleep(0.08)
        return rapid_item

    monkeypatch.setattr(plugin_module, "probe_rapid_upload_once", fake_probe)
    monkeypatch.setattr(
        plugin_module, "_clear_transfer_stop", lambda path: cleared.append(path)
    )

    def upload_func(*args: Any) -> Any:
        time.sleep(0.05)
        return normal_item

    def stop_requester(path: Path) -> bool:
        stop_paths.append(path)
        return True

    api = _FakeApi(upload_func)
    result = plugin_module.rapid_upload_with_retry(
        api,
        target_dir,
        local_path,
        retry_times=1,
        retry_interval=0,
        reprobe_interval=0.03,
        stop_requester=stop_requester,
    )
    assert result.method == "rapid_rescue"
    assert result.item is rapid_item
    assert result.rescue_attempt == 1
    assert stop_paths == [local_path]
    assert cleared == [local_path]


def test_reprobe_exception_does_not_abort_upload(
    plugin_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """补探测抛异常时继续普通上传并在下一个周期继续探测。"""
    local_path = _local_file(tmp_path)
    target_dir = plugin_module.FileItem(path="/target", fileid="dir-1")
    item = _file_item(plugin_module)
    finish_upload = threading.Event()
    probe_calls: List[Any] = []

    def fake_probe(*args: Any, **kwargs: Any) -> Any:
        probe_calls.append(args)
        index = len(probe_calls)
        if index == 1:
            return None
        if index == 2:
            raise RuntimeError("probe boom")
        finish_upload.set()
        return None

    monkeypatch.setattr(plugin_module, "probe_rapid_upload_once", fake_probe)

    def upload_func(*args: Any) -> Any:
        assert finish_upload.wait(timeout=2)
        return item

    api = _FakeApi(upload_func)
    result = plugin_module.rapid_upload_with_retry(
        api,
        target_dir,
        local_path,
        retry_times=1,
        retry_interval=0,
        reprobe_interval=0.03,
        stop_requester=lambda path: True,
    )
    assert result.method == "normal"
    assert result.item is item
    assert len(probe_calls) == 3


def test_stop_unsupported_waits_normal_upload_and_uses_rapid(
    plugin_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """宿主不支持取消时等待普通上传结束，但仍以秒传结果为准。"""
    local_path = _local_file(tmp_path)
    target_dir = plugin_module.FileItem(path="/target", fileid="dir-1")
    normal_item = _file_item(plugin_module)
    rapid_item = _file_item(plugin_module)
    probe_calls: List[Any] = []

    def fake_probe(*args: Any, **kwargs: Any) -> Any:
        probe_calls.append(args)
        if len(probe_calls) == 1:
            return None
        return rapid_item

    monkeypatch.setattr(plugin_module, "probe_rapid_upload_once", fake_probe)

    def upload_func(*args: Any) -> Any:
        time.sleep(0.08)
        return normal_item

    api = _FakeApi(upload_func)
    result = plugin_module.rapid_upload_with_retry(
        api,
        target_dir,
        local_path,
        retry_times=1,
        retry_interval=0,
        reprobe_interval=0.03,
        stop_requester=lambda path: False,
    )
    assert result.method == "rapid_rescue"
    assert result.item is rapid_item
    assert result.stop_requested is False
    assert result.normal_elapsed >= 0.08


def test_rescue_method_and_notification_text(plugin_module: Any) -> None:
    """记录方式文本和通知需说明取消原因与最终上传方式。"""
    plugin = plugin_module.U115AutoUpload()
    plugin._notify = True
    plugin._rapid_retry = 3
    sent: List[Dict[str, Any]] = []
    plugin.post_message = lambda **kwargs: sent.append(kwargs)

    method_text = plugin._U115AutoUpload__method_text("rapid_rescue:20:2")
    assert method_text == "秒传（普通上传第20分钟补探测命中）"

    uploaded = _file_item(plugin_module)
    plugin._U115AutoUpload__notify_success(
        Path("/downloads/movie.mkv"),
        uploaded,
        1024,
        "rapid_rescue:20:2",
        0,
        1234.5,
        rescue_attempt=2,
        normal_elapsed=1200.0,
        stop_requested=True,
    )
    assert len(sent) == 1
    text = sent[0]["text"]
    assert "方式：秒传（普通上传第 20 分钟补探测命中）" in text
    assert "第 2 次补探测命中" in text
    assert "已取消普通上传任务" in text
    assert "并以秒传结果完成上传" in text

    plugin._U115AutoUpload__notify_success(
        Path("/downloads/movie.mkv"),
        uploaded,
        1024,
        "rapid_rescue:10:1",
        0,
        650.0,
        rescue_attempt=1,
        normal_elapsed=600.0,
        stop_requested=False,
    )
    assert len(sent) == 2
    assert "不支持取消普通上传" in sent[1]["text"]
    assert "以秒传结果为准" in sent[1]["text"]
