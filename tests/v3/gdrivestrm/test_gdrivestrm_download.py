"""GDriveDownloadClient 的无网络单元测试（假传输层）。"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import pytest

from _gdrivestrm_loader import load_module

download_module = load_module("gdrive_download")
GDriveDownloadClient = download_module.GDriveDownloadClient
GDriveDownloadError = download_module.GDriveDownloadError
GDriveDownloadAuthError = download_module.GDriveDownloadAuthError


class FakeResponse:
    """最小响应对象，覆盖客户端实际读取的属性。"""

    def __init__(
        self,
        status_code: int = 200,
        payload: Optional[Dict[str, Any]] = None,
        content: bytes = b"",
        on_chunk: Optional[Any] = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.content = content
        self._on_chunk = on_chunk

    def json(self) -> Dict[str, Any]:
        """返回预设 JSON。"""
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def iter_bytes(self, chunk_size: int = 0) -> Iterable[bytes]:
        """按块返回预设内容，可在每块后触发回调。"""
        if not self.content:
            return
        step = chunk_size if chunk_size and chunk_size > 0 else len(self.content)
        for offset in range(0, len(self.content), step):
            yield self.content[offset:offset + step]
            if self._on_chunk is not None:
                self._on_chunk()


class FakeStream:
    """流式响应上下文。"""

    def __init__(self, response: FakeResponse) -> None:
        self.response = response

    def __enter__(self) -> FakeResponse:
        return self.response

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class FakeTransport:
    """按顺序返回预设响应并记录调用。"""

    def __init__(self, responses: List[Any]) -> None:
        self.responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        """记录并返回下一个响应。"""
        self.calls.append({"method": method, "url": url, **kwargs})
        if not self.responses:
            raise AssertionError(f"unexpected request: {method} {url}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def stream(self, method: str, url: str, **kwargs: Any) -> FakeStream:
        """记录并返回下一个流式响应。"""
        self.calls.append({"method": method, "url": url, **kwargs})
        if not self.responses:
            raise AssertionError(f"unexpected stream: {method} {url}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return FakeStream(response)

    def close(self) -> None:
        """模拟关闭。"""


def _client(
    transport: FakeTransport,
    *,
    seed_token: bool = True,
    **overrides: Any,
) -> Any:
    """构造客户端；默认预置有效 access_token，避免刷新请求。"""
    params: Dict[str, Any] = {
        "client_id": "cid",
        "client_secret": "secret",
        "refresh_token": "refresh",
        "transport": transport,
        "retry_delays": (0.0, 0.0, 0.0),
    }
    params.update(overrides)
    client = GDriveDownloadClient(**params)
    if seed_token:
        client._access_token = "seed-token"
        client._expires_at = time.monotonic() + 3600
    return client


def _no_temp(path: Path) -> None:
    """断言目标目录没有残留临时文件。"""
    assert not [
        item for item in path.parent.iterdir()
        if item.name.startswith(".gdrivestrm-meta-")
    ]


def test_download_writes_file_and_returns_size(tmp_path: Path) -> None:
    """200 时原子写入目标并返回字节数。"""
    transport = FakeTransport([FakeResponse(200, content=b"abcdef")])
    client = _client(transport)
    target = tmp_path / "out" / "A" / "poster.jpg"
    written = client.download("f1", target)
    assert written == 6
    assert target.read_bytes() == b"abcdef"
    _no_temp(target)
    call = transport.calls[0]
    assert call["method"] == "GET"
    assert call["url"].endswith("/files/f1")
    assert call["params"] == {"alt": "media", "supportsAllDrives": "true"}
    assert call["headers"]["Authorization"] == "Bearer seed-token"
    # 媒体流使用更长的读超时，避免大文件在慢链路被提前掐断
    assert call["timeout"] >= 300.0


def test_download_quotes_file_id(tmp_path: Path) -> None:
    """文件 ID 被 URL 编码，避免拼进路径。"""
    transport = FakeTransport([FakeResponse(200, content=b"x")])
    client = _client(transport)
    client.download("a/b", tmp_path / "a.nfo")
    assert transport.calls[0]["url"].endswith("/files/a%2Fb")


def test_download_refreshes_on_401_and_retries(tmp_path: Path) -> None:
    """401 强制刷新 token 后重试一次。"""
    transport = FakeTransport([
        FakeResponse(401),
        FakeResponse(200, payload={"access_token": "new", "expires_in": 3600}),
        FakeResponse(200, content=b"data"),
    ])
    client = _client(transport)
    target = tmp_path / "a.nfo"
    assert client.download("f1", target) == 4
    assert target.read_bytes() == b"data"
    assert transport.calls[1]["method"] == "POST"
    assert "oauth2.googleapis.com/token" in transport.calls[1]["url"]


def test_download_401_twice_is_auth_error(tmp_path: Path) -> None:
    """刷新后仍 401 视为授权失败。"""
    transport = FakeTransport([
        FakeResponse(401),
        FakeResponse(200, payload={"access_token": "new", "expires_in": 3600}),
        FakeResponse(401),
    ])
    client = _client(transport)
    with pytest.raises(GDriveDownloadAuthError):
        client.download("f1", tmp_path / "a.nfo")
    assert not (tmp_path / "a.nfo").exists()
    _no_temp(tmp_path / "a.nfo")


def test_download_retries_429_then_succeeds(tmp_path: Path) -> None:
    """429 按退避重试，成功后不再报错。"""
    transport = FakeTransport([
        FakeResponse(429),
        FakeResponse(200, content=b"ok"),
    ])
    client = _client(transport)
    target = tmp_path / "a.srt"
    assert client.download("f1", target) == 2
    assert target.read_bytes() == b"ok"
    assert len(transport.calls) == 2


def test_download_retries_exhausted_cleans_temp(tmp_path: Path) -> None:
    """500 重试耗尽后抛错并清理临时文件。"""
    transport = FakeTransport([FakeResponse(500) for _ in range(4)])
    client = _client(transport)
    target = tmp_path / "srt" / "a.srt"
    with pytest.raises(GDriveDownloadError) as exc:
        client.download("f1", target)
    assert exc.value.status_code == 500
    assert not target.exists()
    _no_temp(target)


def test_download_non_retryable_status_fails_immediately(
    tmp_path: Path,
) -> None:
    """403 不重试，直接失败。"""
    transport = FakeTransport([FakeResponse(403)])
    client = _client(transport)
    with pytest.raises(GDriveDownloadError):
        client.download("f1", tmp_path / "a.nfo")
    assert len(transport.calls) == 1


def test_download_stops_before_request(tmp_path: Path) -> None:
    """停止信号已置位时立即中止，不发起请求。"""
    transport = FakeTransport([])
    client = _client(transport)
    stop = threading.Event()
    stop.set()
    with pytest.raises(InterruptedError):
        client.download("f1", tmp_path / "a.nfo", stop_event=stop)
    assert transport.calls == []


def test_download_stops_mid_stream(tmp_path: Path) -> None:
    """下载过程中响应停止信号，临时文件被清理。"""
    stop = threading.Event()
    response = FakeResponse(
        200, content=b"x" * (2 * 1024 * 1024), on_chunk=stop.set
    )
    transport = FakeTransport([response])
    client = _client(transport)
    target = tmp_path / "a.nfo"
    with pytest.raises(InterruptedError):
        client.download("f1", target, stop_event=stop)
    assert not target.exists()
    _no_temp(target)


def test_download_max_bytes_aborts(tmp_path: Path) -> None:
    """超过体积上限时中止并清理临时文件。"""
    transport = FakeTransport([FakeResponse(200, content=b"x" * 100)])
    client = _client(transport)
    target = tmp_path / "a.nfo"
    with pytest.raises(GDriveDownloadError):
        client.download("f1", target, max_bytes=10)
    assert not target.exists()
    _no_temp(target)


def test_missing_credentials_is_auth_error(tmp_path: Path) -> None:
    """缺少 refresh_token 时给出可读授权错误。"""
    transport = FakeTransport([])
    client = _client(transport, seed_token=False, refresh_token="")
    with pytest.raises(GDriveDownloadAuthError) as exc:
        client.download("f1", tmp_path / "a.nfo")
    assert "refresh_token" in str(exc.value)
    assert transport.calls == []


def test_token_refresh_failure_is_auth_error(tmp_path: Path) -> None:
    """token 刷新返回非 200 时视为授权失败。"""
    transport = FakeTransport([FakeResponse(400)])
    client = _client(transport, seed_token=False)
    with pytest.raises(GDriveDownloadAuthError):
        client.download("f1", tmp_path / "a.nfo")
    assert transport.calls[0]["method"] == "POST"
    # 400 属于非重试状态，立即失败
    assert len(transport.calls) == 1


def test_token_refresh_retries_transient_error(tmp_path: Path) -> None:
    """token 接口 500 属于临时故障，退避重试后继续下载。"""
    transport = FakeTransport([
        FakeResponse(500),
        FakeResponse(200, payload={"access_token": "new", "expires_in": 3600}),
        FakeResponse(200, content=b"data"),
    ])
    client = _client(transport, seed_token=False)
    target = tmp_path / "a.nfo"
    assert client.download("f1", target) == 4
    assert target.read_bytes() == b"data"
    assert [call["method"] for call in transport.calls] == [
        "POST", "POST", "GET",
    ]


def test_concurrent_downloads_refresh_token_once(tmp_path: Path) -> None:
    """并发下载共享同一个 token，只刷新一次。"""
    transport = FakeTransport(
        [FakeResponse(200, payload={
            "access_token": "new", "expires_in": 3600,
        })]
        + [FakeResponse(200, content=b"x") for _ in range(4)]
    )
    client = _client(transport, seed_token=False)
    failures: List[BaseException] = []

    def _download(index: int) -> None:
        try:
            client.download("f1", tmp_path / f"{index}.nfo")
        except Exception as err:  # 收集线程异常，避免被 join 吞掉
            failures.append(err)

    threads = [
        threading.Thread(target=_download, args=(index,))
        for index in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert failures == []
    posts = [call for call in transport.calls if call["method"] == "POST"]
    gets = [call for call in transport.calls if call["method"] == "GET"]
    assert len(posts) == 1
    assert len(gets) == 4
