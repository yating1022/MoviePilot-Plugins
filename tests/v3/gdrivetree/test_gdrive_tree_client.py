"""GDriveTreeClient 的无网络单元测试。"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pytest

from _plugin_loader import load_module

client_module = load_module("gdrive_tree_client")
errors = load_module("errors")

GDriveTreeClient = client_module.GDriveTreeClient
GDriveTreeError = errors.GDriveTreeError
GDriveTreeAuthError = errors.GDriveTreeAuthError
GDriveTreeCancelled = errors.GDriveTreeCancelled
GDriveTreeChangesTruncated = errors.GDriveTreeChangesTruncated

FOLDER = "application/vnd.google-apps.folder"
SHORTCUT = "application/vnd.google-apps.shortcut"


class FakeResponse:
    """客户端实际读取的最小响应对象。"""

    def __init__(
        self,
        status_code: int = 200,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Dict[str, Any]:
        """返回预设 JSON。"""
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    @property
    def text(self) -> str:
        """返回 JSON 文本。"""
        return json.dumps(self._payload or {})


class FakeTransport:
    """按顺序返回预设响应，并记录调用参数。"""

    def __init__(self, responses: List[Any]) -> None:
        self.responses = list(responses)
        self.calls: List[Dict[str, Any]] = []
        self.closed = False

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> FakeResponse:
        """返回下一个预设响应。"""
        self.calls.append({
            "method": method,
            "url": url,
            "params": params,
            "data": data,
            "headers": headers,
        })
        if not self.responses:
            raise AssertionError("unexpected request")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        """记录关闭。"""
        self.closed = True


def _token(token: str = "access-1") -> FakeResponse:
    """构造令牌响应。"""
    return FakeResponse(payload={"access_token": token, "expires_in": 3600})


def _make_client(transport: FakeTransport) -> Any:
    """构造注入了 FakeTransport 的客户端。"""
    return GDriveTreeClient(
        client_id="cid",
        client_secret="secret",
        refresh_token="refresh",
        transport=transport,
    )


def test_resolve_root_alias() -> None:
    """root 别名解析为真实 ID，使用 user corpora。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"id": "REALROOT", "name": "My Drive", "mimeType": FOLDER}),
    ])
    root = _make_client(transport).resolve_root("root")
    assert root.file_id == "REALROOT"
    assert root.corpora == "allDrives"
    assert root.drive_id == ""
    assert transport.calls[1]["url"].endswith("/files/root")


def test_resolve_root_shared_drive_folder() -> None:
    """根带 driveId 时选择 drive corpora。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={
            "id": "F1",
            "name": "Shared",
            "mimeType": FOLDER,
            "driveId": "D1",
        }),
    ])
    root = _make_client(transport).resolve_root("F1")
    assert root.corpora == "drive"
    assert root.drive_id == "D1"


def test_resolve_root_shortcut_follows_target() -> None:
    """根是快捷方式时跟随 targetId。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={
            "id": "SC",
            "name": "Shortcut",
            "mimeType": SHORTCUT,
            "shortcutDetails": {"targetId": "T1"},
        }),
        FakeResponse(payload={
            "id": "T1",
            "name": "Target",
            "mimeType": FOLDER,
            "driveId": "D1",
        }),
    ])
    root = _make_client(transport).resolve_root("SC")
    assert root.file_id == "T1"
    assert root.corpora == "drive"
    assert transport.calls[2]["url"].endswith("/files/T1")


def test_list_all_paginates_and_filters_trashed() -> None:
    """分页拼接并过滤回收站文件。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={
            "files": [{"id": "1", "name": "a"}, {"id": "2", "trashed": True}],
            "nextPageToken": "next",
        }),
        FakeResponse(payload={"files": [{"id": "3", "name": "c"}]}),
    ])
    files, pages = _make_client(transport).list_all(max_pages=10)
    assert [item["id"] for item in files] == ["1", "3"]
    assert pages == 2
    first_query = transport.calls[1]["params"]
    assert first_query["q"] == "trashed = false"
    assert first_query["corpora"] == "user"
    assert first_query["pageSize"] == 1000
    assert transport.calls[2]["params"]["pageToken"] == "next"


def test_list_all_drive_corpora() -> None:
    """共享盘模式带 driveId。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"files": []}),
    ])
    _make_client(transport).list_all(corpora="drive", drive_id="D1")
    params = transport.calls[1]["params"]
    assert params["corpora"] == "drive"
    assert params["driveId"] == "D1"


def test_list_all_all_drives_corpora() -> None:
    """allDrives 模式同时覆盖我的云端硬盘与共享盘。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"files": []}),
    ])
    _make_client(transport).list_all(corpora="allDrives")
    params = transport.calls[1]["params"]
    assert params["corpora"] == "allDrives"
    assert "driveId" not in params


def test_list_all_rejects_duplicate_token() -> None:
    """分页令牌重复时中止，避免死循环。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"files": [], "nextPageToken": "same"}),
        FakeResponse(payload={"files": [], "nextPageToken": "same"}),
    ])
    with pytest.raises(GDriveTreeError):
        _make_client(transport).list_all(max_pages=10)


def test_list_all_respects_max_pages() -> None:
    """超过页数上限时抛错。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"files": [], "nextPageToken": "next"}),
    ])
    with pytest.raises(GDriveTreeError):
        _make_client(transport).list_all(max_pages=1)


def test_list_all_respects_stop_event() -> None:
    """stop_event 置位时立即中止，不发请求。"""
    import threading

    event = threading.Event()
    event.set()
    transport = FakeTransport([])
    with pytest.raises(GDriveTreeCancelled):
        _make_client(transport).list_all(stop_event=event)
    assert transport.calls == []


def test_401_refreshes_token_and_retries() -> None:
    """401 时强制刷新令牌并重试一次。"""
    transport = FakeTransport([
        _token("access-1"),
        FakeResponse(status_code=401, payload={"error": {"message": "expired"}}),
        _token("access-2"),
        FakeResponse(payload={"files": []}),
    ])
    files, pages = _make_client(transport).list_all()
    assert files == []
    assert pages == 1
    assert len(transport.calls) == 4
    assert transport.calls[3]["headers"]["Authorization"] == "Bearer access-2"


def test_invalid_grant_raises_auth_error() -> None:
    """refresh_token 失效（OAuth 错误体）时抛授权错误。"""
    transport = FakeTransport([
        FakeResponse(
            status_code=400,
            payload={
                "error": "invalid_grant",
                "error_description": "Token has been expired or revoked.",
            },
        ),
    ])
    with pytest.raises(GDriveTreeAuthError):
        _make_client(transport).list_all()


def test_root_must_be_folder() -> None:
    """根指向文件时明确报错。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={
            "id": "F1",
            "name": "a.mkv",
            "mimeType": "video/x-matroska",
        }),
    ])
    with pytest.raises(GDriveTreeError) as excinfo:
        _make_client(transport).resolve_root("F1")
    assert "不是文件夹" in str(excinfo.value)


def test_resolve_root_404_includes_root_id() -> None:
    """根目录 404 时错误信息包含根 ID。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(
            status_code=404,
            payload={"error": {"message": "File not found", "errors": [{"reason": "notFound"}]}},
        ),
    ])
    with pytest.raises(GDriveTreeError) as excinfo:
        _make_client(transport).resolve_root("BADID")
    assert "BADID" in str(excinfo.value)
    assert excinfo.value.status_code == 404


def test_incomplete_search_aborts() -> None:
    """incompleteSearch=true 时中止，避免假完整快照。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"files": [], "incompleteSearch": True}),
    ])
    with pytest.raises(GDriveTreeError):
        _make_client(transport).list_all()


def test_max_files_aborts() -> None:
    """分页过程中文件数超限时提前中止。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={
            "files": [{"id": "1"}, {"id": "2"}],
        }),
    ])
    with pytest.raises(GDriveTreeError):
        _make_client(transport).list_all(max_files=1)


def test_network_error_is_retried(monkeypatch: Any) -> None:
    """传输层异常按指数退避重试。"""
    monkeypatch.setattr(
        client_module.GDriveTreeClient, "_sleep", staticmethod(lambda attempt, event: None)
    )
    transport = FakeTransport([
        _token(),
        ConnectionError("connection reset"),
        FakeResponse(payload={"files": []}),
    ])
    files, pages = _make_client(transport).list_all()
    assert files == []
    assert pages == 1
    assert len(transport.calls) == 3


def test_403_rate_limit_is_retried(monkeypatch: Any) -> None:
    """403 限流按指数退避重试。"""
    monkeypatch.setattr(
        client_module.GDriveTreeClient, "_sleep", staticmethod(lambda attempt, event: None)
    )
    transport = FakeTransport([
        _token(),
        FakeResponse(
            status_code=403,
            payload={"error": {
                "message": "Rate Limit Exceeded",
                "errors": [{"reason": "rateLimitExceeded"}],
            }},
        ),
        FakeResponse(payload={"files": []}),
    ])
    files, pages = _make_client(transport).list_all()
    assert files == []
    assert pages == 1
    assert len(transport.calls) == 3


def test_missing_refresh_token_rejected() -> None:
    """没有 refresh_token 时直接报授权错误。"""
    client = GDriveTreeClient(
        client_id="cid",
        client_secret="secret",
        refresh_token="",
        transport=FakeTransport([]),
    )
    with pytest.raises(GDriveTreeAuthError):
        client.refresh_access_token()


def test_find_child_by_name() -> None:
    """按父目录和名称查询子项。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"files": [{"id": "f1", "name": "a.mkv"}]}),
    ])
    meta = _make_client(transport).find_child("parent-1", "a.mkv")
    assert meta["id"] == "f1"
    params = transport.calls[1]["params"]
    assert params["corpora"] == "allDrives"
    assert "'parent-1' in parents" in params["q"]
    assert "name = 'a.mkv'" in params["q"]


def test_list_children_queries_by_parent_only() -> None:
    """列举子项只按父目录过滤，不按名称过滤。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"files": [{"id": "f1", "name": "a.mkv"}]}),
    ])
    files = _make_client(transport).list_children("parent-1")
    assert [item["id"] for item in files] == ["f1"]
    params = transport.calls[1]["params"]
    assert "'parent-1' in parents" in params["q"]
    assert "name =" not in params["q"]
    assert params["corpora"] == "allDrives"
    assert params["pageSize"] == 1000
    assert params["supportsAllDrives"] == "true"
    assert params["includeItemsFromAllDrives"] == "true"
    assert "files(" in params["fields"]
    assert "nextPageToken" in params["fields"]


def test_list_children_stops_after_max_pages() -> None:
    """超过最大页数时中止，避免异常目录拖慢归档。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"files": [], "nextPageToken": "t2"}),
        FakeResponse(payload={"files": [], "nextPageToken": "t3"}),
    ])
    with pytest.raises(GDriveTreeError):
        _make_client(transport).list_children("parent-1", max_pages=2)


def test_list_children_follows_page_token() -> None:
    """分页令牌存在时继续列举。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"files": [{"id": "f1", "name": "a"}], "nextPageToken": "t2"}),
        FakeResponse(payload={"files": [{"id": "f2", "name": "b"}]}),
    ])
    files = _make_client(transport).list_children("parent-1")
    assert [item["id"] for item in files] == ["f1", "f2"]
    assert transport.calls[2]["params"]["pageToken"] == "t2"


def test_list_children_rejects_page_loop() -> None:
    """分页令牌重复时中止，避免死循环。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"files": [], "nextPageToken": "t2"}),
        FakeResponse(payload={"files": [], "nextPageToken": "t2"}),
    ])
    with pytest.raises(GDriveTreeError):
        _make_client(transport).list_children("parent-1")


def test_close_closes_transport() -> None:
    """close 传递到传输层。"""
    transport = FakeTransport([])
    _make_client(transport).close()
    assert transport.closed is True


def test_get_start_page_token() -> None:
    """起始游标携带共享盘参数并返回 token。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"startPageToken": "cursor-1"}),
    ])
    token = _make_client(transport).get_start_page_token(drive_id="drive-1")
    assert token == "cursor-1"
    call = transport.calls[1]
    assert call["method"] == "GET"
    assert call["url"].endswith("/changes/startPageToken")
    assert call["params"]["driveId"] == "drive-1"
    assert call["params"]["supportsAllDrives"] == "true"


def test_get_start_page_token_rejects_empty_response() -> None:
    """Google 未返回游标时抛错。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={}),
    ])
    with pytest.raises(GDriveTreeError):
        _make_client(transport).get_start_page_token()


def test_watch_changes_sends_json_channel() -> None:
    """注册渠道使用 JSON body，并声明共享盘范围。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={
            "kind": "api#channel",
            "id": "channel-1",
            "resourceId": "resource-1",
            "resourceUri": "https://www.googleapis.com/drive/v3/changes",
            "expiration": "1765584000000",
        }),
    ])
    response = _make_client(transport).watch_changes(
        page_token="cursor-1",
        address="https://relay.example.com/hook",
        channel_id="channel-1",
        token="gdrivetree:main",
        expiration_ms=1765584000000,
    )
    assert response["id"] == "channel-1"
    call = transport.calls[1]
    assert call["method"] == "POST"
    assert call["url"].endswith("/changes/watch")
    assert call["params"]["pageToken"] == "cursor-1"
    assert call["params"]["supportsAllDrives"] == "true"
    assert call["params"]["includeItemsFromAllDrives"] == "true"
    assert "driveId" not in call["params"]
    assert call["headers"]["Content-Type"].startswith("application/json")
    body = json.loads(call["data"])
    assert body == {
        "id": "channel-1",
        "type": "web_hook",
        "address": "https://relay.example.com/hook",
        "token": "gdrivetree:main",
        "expiration": 1765584000000,
    }


def test_watch_changes_drive_scoped_omits_all_drives_flag() -> None:
    """指定共享盘时不传 includeItemsFromAllDrives。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"id": "channel-1", "resourceId": "r1"}),
    ])
    _make_client(transport).watch_changes(
        page_token="cursor-1",
        address="https://relay.example.com/hook",
        channel_id="channel-1",
        drive_id="drive-1",
    )
    params = transport.calls[1]["params"]
    assert params["driveId"] == "drive-1"
    assert "includeItemsFromAllDrives" not in params


def test_watch_changes_rejects_invalid_channel() -> None:
    """渠道 ID 超过 64 字符时本地拒绝。"""
    transport = FakeTransport([_token()])
    with pytest.raises(GDriveTreeError):
        _make_client(transport).watch_changes(
            page_token="cursor-1",
            address="https://relay.example.com/hook",
            channel_id="x" * 65,
        )


def test_stop_channel_sends_json_body() -> None:
    """停止渠道发送 id/resourceId。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={}),
    ])
    _make_client(transport).stop_channel(
        channel_id="channel-1",
        resource_id="resource-1",
    )
    call = transport.calls[1]
    assert call["method"] == "POST"
    assert call["url"].endswith("/channels/stop")
    assert json.loads(call["data"]) == {
        "id": "channel-1",
        "resourceId": "resource-1",
    }
    assert call["headers"]["Content-Type"].startswith("application/json")


def test_list_changes_paginates_and_returns_token() -> None:
    """changes.list 分页并返回 newStartPageToken。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={
            "changes": [{"fileId": "f1"}],
            "nextPageToken": "p2",
        }),
        FakeResponse(payload={
            "changes": [{"fileId": "f2"}],
            "newStartPageToken": "next-start",
        }),
    ])
    changes, token = _make_client(transport).list_changes(page_token="start")
    assert [item["fileId"] for item in changes] == ["f1", "f2"]
    assert token == "next-start"
    first = transport.calls[1]["params"]
    assert first["pageToken"] == "start"
    assert first["includeRemoved"] == "true"
    assert first["supportsAllDrives"] == "true"
    assert first["includeItemsFromAllDrives"] == "true"
    assert "changes(" in first["fields"]
    assert transport.calls[2]["params"]["pageToken"] == "p2"


def test_list_changes_requires_new_start_token() -> None:
    """缺少 newStartPageToken 时抛错，避免游标断档。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"changes": []}),
    ])
    with pytest.raises(GDriveTreeChangesTruncated):
        _make_client(transport).list_changes(page_token="start")


def test_list_changes_stops_after_max_pages() -> None:
    """超过最大页数时中止。"""
    transport = FakeTransport([
        _token(),
        FakeResponse(payload={"changes": [], "nextPageToken": "p2"}),
        FakeResponse(payload={"changes": [], "nextPageToken": "p3"}),
    ])
    with pytest.raises(GDriveTreeChangesTruncated):
        _make_client(transport).list_changes(
            page_token="start", max_pages=2,
        )


def test_list_changes_rejects_empty_page_token() -> None:
    """pageToken 为空时本地拒绝。"""
    transport = FakeTransport([])
    with pytest.raises(GDriveTreeError):
        _make_client(transport).list_changes(page_token="")
