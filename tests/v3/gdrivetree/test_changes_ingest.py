"""changes_ingest 纯逻辑单测。"""

from __future__ import annotations

from _plugin_loader import load_module

ingest = load_module("changes_ingest")

page_token_from_resource_uri = ingest.page_token_from_resource_uri
resolve_cursor = ingest.resolve_cursor
parse_cursor = ingest.parse_cursor
merge_cursor = ingest.merge_cursor
node_from_file = ingest.node_from_file
rewrite_subtree_path = ingest.rewrite_subtree_path
is_change_removal = ingest.is_change_removal
parent_ids = ingest.parent_ids
subtree_prefix = ingest.subtree_prefix

FOLDER = "application/vnd.google-apps.folder"
SHORTCUT = "application/vnd.google-apps.shortcut"


def test_page_token_from_resource_uri() -> None:
    """从 resource_uri 提取 pageToken。"""
    uri = (
        "https://www.googleapis.com/drive/v3/changes?alt=json"
        "&includeItemsFromAllDrives=true&pageToken=26089&supportsAllDrives=true"
    )
    assert page_token_from_resource_uri(uri) == "26089"
    assert page_token_from_resource_uri("") == ""
    assert page_token_from_resource_uri("https://example.com/") == ""


def test_resolve_cursor_priority() -> None:
    """增量游标 > 订阅状态 > resource_uri。"""
    notification = {"resource_uri": "https://x/changes?pageToken=msg-token"}
    assert resolve_cursor(
        {"page_token": "cursor"}, {"page_token": "webhook"}, notification,
    ) == "cursor"
    assert resolve_cursor(
        {}, {"page_token": "webhook"}, notification,
    ) == "webhook"
    assert resolve_cursor({}, {}, notification) == "msg-token"
    assert resolve_cursor({}, {}, {}) == ""


def test_cursor_parse_and_merge() -> None:
    """游标字段归一化与推进。"""
    cursor = parse_cursor({"page_token": "t1", "last_change_count": "3"})
    assert cursor["page_token"] == "t1"
    assert cursor["last_change_count"] == 3
    merged = merge_cursor(cursor, page_token="t2", change_count=5, error="")
    assert merged["page_token"] == "t2"
    assert merged["last_change_count"] == 5
    assert merged["last_sync_at"]
    stats = parse_cursor({
        "last_added": "2",
        "last_updated": 1,
        "last_skip_counts": {"outside_root": "3", "unchanged": 0},
    })
    assert stats["last_added"] == 2
    assert stats["last_updated"] == 1
    assert stats["last_skip_counts"] == {"outside_root": 3, "unchanged": 0}
    merged = merge_cursor(
        cursor,
        page_token="t3",
        change_count=1,
        applied={"added": 0, "updated": 0, "removed": 0},
        skip_counts={"outside_root": 1},
        error="",
    )
    assert merged["last_added"] == 0
    assert merged["last_skip_counts"] == {"outside_root": 1}


def test_node_from_file_file_and_folder() -> None:
    """文件/目录节点路径与深度。"""
    file_node = node_from_file(
        {
            "id": "f1",
            "name": "a.mkv",
            "mimeType": "video/x-matroska",
            "size": "10",
            "modifiedTime": "2026-12-11T00:00:00.000Z",
            "createdTime": "2026-12-10T00:00:00.000Z",
            "md5Checksum": "abc",
        },
        parent_path="/Movies/",
        parent_id="d1",
        depth=2,
    )
    assert file_node is not None
    assert file_node.path == "/Movies/a.mkv"
    assert file_node.depth == 2
    assert file_node.size == 10
    assert file_node.md5 == "abc"

    folder_node = node_from_file(
        {
            "id": "d2",
            "name": "TV",
            "mimeType": FOLDER,
        },
        parent_path="/",
        parent_id="root",
        depth=1,
    )
    assert folder_node is not None
    assert folder_node.is_dir is True
    assert folder_node.path == "/TV/"


def test_node_from_file_native_doc_and_shortcut() -> None:
    """Google 原生文档大小为 0；快捷方式保留 targetId。"""
    doc = node_from_file(
        {
            "id": "doc1",
            "name": "sheet",
            "mimeType": "application/vnd.google-apps.spreadsheet",
            "size": "999",
        },
        parent_path="/",
        parent_id="root",
        depth=1,
    )
    assert doc is not None and doc.size == 0
    shortcut = node_from_file(
        {
            "id": "s1",
            "name": "link",
            "mimeType": SHORTCUT,
            "shortcutDetails": {"targetId": "target-1"},
        },
        parent_path="/",
        parent_id="root",
        depth=1,
    )
    assert shortcut is not None
    assert shortcut.shortcut_target_id == "target-1"


def test_node_from_file_rejects_incomplete() -> None:
    """缺少 id/name/mimeType 时返回 None。"""
    assert node_from_file({}, parent_path="/", parent_id="root", depth=1) is None
    assert node_from_file(
        {"id": "f1"}, parent_path="/", parent_id="root", depth=1,
    ) is None


def test_rewrite_subtree_path() -> None:
    """目录改名/移动后后代路径重写。"""
    assert rewrite_subtree_path(
        "/Movies/a.mkv",
        old_prefix="/Movies/",
        new_prefix="/Films/",
    ) == "/Films/a.mkv"
    assert rewrite_subtree_path(
        "/Movies/Sub/b.mkv",
        old_prefix="/Movies/",
        new_prefix="/Films/",
    ) == "/Films/Sub/b.mkv"
    assert rewrite_subtree_path(
        "/Other/a.mkv",
        old_prefix="/Movies/",
        new_prefix="/Films/",
    ) is None
    assert subtree_prefix("/Movies") == "/Movies/"


def test_is_change_removal() -> None:
    """removed 与回收站语义。"""
    assert is_change_removal({"removed": True}, include_trashed=False) is True
    trashed = {
        "changeType": "file",
        "file": {"trashed": True},
    }
    assert is_change_removal(trashed, include_trashed=False) is True
    assert is_change_removal(trashed, include_trashed=True) is False
    assert is_change_removal(
        {"changeType": "file", "file": {"trashed": False}},
        include_trashed=False,
    ) is False
    assert is_change_removal(
        {"changeType": "drive"}, include_trashed=False,
    ) is False


def test_parent_ids() -> None:
    """parents 兼容字符串与列表。"""
    assert parent_ids({"parents": ["a", "b"]}) == ["a", "b"]
    assert parent_ids({"parents": "a"}) == ["a"]
    assert parent_ids({}) == []
