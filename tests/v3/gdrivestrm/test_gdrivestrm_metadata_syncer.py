"""metadata_syncer 的文件系统同步测试（假下载器）。"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from _gdrivestrm_loader import load_module

syncer_module = load_module("metadata_syncer")
mapper = load_module("metadata_mapper")
download_module = load_module("gdrive_download")
EXTENSIONS = mapper.parse_metadata_extensions(None)
GDriveDownloadError = download_module.GDriveDownloadError


class FakeDownloader:
    """记录调用并把预设内容写入目标。"""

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
        """写入文件；按 file_id 注入错误。"""
        self.calls.append({
            "file_id": file_id,
            "target": Path(target),
            "max_bytes": max_bytes,
        })
        error = self.errors.get(file_id)
        if error is not None:
            raise error
        data = self.contents.get(file_id, b"x")
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        Path(target).write_bytes(data)
        return len(data)


def _target(
    rel_path: str,
    *,
    file_id: str = "f1",
    size: int = 10,
    modified_time: float = 1.0,
    source_path: str = "",
    shortcut: str = "",
) -> Any:
    """构造元数据目标。"""
    return mapper.MetadataTarget(
        rel_path=rel_path,
        source_file_id=file_id,
        source_path=source_path or f"/{rel_path}",
        size=size,
        modified_time=modified_time,
        shortcut_target_id=shortcut,
    )


def _record(
    rel_path: str,
    *,
    file_id: str = "f1",
    size: int = 10,
    modified_time: float = 1.0,
    source_path: str = "",
) -> Any:
    """构造元数据记录。"""
    return syncer_module.MetadataRecordData(
        rel_path=rel_path,
        source_file_id=file_id,
        source_path=source_path or f"/{rel_path}",
        size=size,
        modified_time=modified_time,
    )


def _node(
    path: str,
    *,
    file_id: str = "f1",
    size: int = 10,
    modified_time: float = 1.0,
    is_dir: bool = False,
    shortcut: str = "",
) -> Dict[str, Any]:
    """构造事件节点载荷。"""
    return {
        "file_id": file_id,
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "size": size,
        "modified_time": modified_time,
        "shortcut_target_id": shortcut,
        "is_dir": is_dir,
    }


def test_full_sync_writes_nested_files(tmp_path: Path) -> None:
    """全量同步创建目录链并写入元数据。"""
    downloader = FakeDownloader({"f1": b"nfo", "f2": b"jpg"})
    root = tmp_path / "out"
    syncer = syncer_module.MetadataSyncer(root, downloader)
    outcome = syncer.full_sync(
        {
            "A/B/E01.nfo": _target("A/B/E01.nfo", file_id="f1"),
            "A/B/poster.jpg": _target("A/B/poster.jpg", file_id="f2"),
        },
        {},
    )
    assert (root / "A" / "B" / "E01.nfo").read_bytes() == b"nfo"
    assert (root / "A" / "B" / "poster.jpg").read_bytes() == b"jpg"
    assert [item.rel_path for item in outcome.added] == [
        "A/B/E01.nfo",
        "A/B/poster.jpg",
    ]
    assert outcome.downloaded_bytes == 6
    assert outcome.errors == []


def test_full_sync_is_idempotent(tmp_path: Path) -> None:
    """记录一致且文件存在时跳过，不改 mtime。"""
    root = tmp_path / "out"
    downloader = FakeDownloader({"f1": b"data"})
    syncer = syncer_module.MetadataSyncer(root, downloader)
    first = syncer.full_sync({"A/a.nfo": _target("A/a.nfo")}, {})
    records = {item.rel_path: item for item in first.added}
    written = root / "A" / "a.nfo"
    before = written.stat().st_mtime_ns
    second = syncer.full_sync({"A/a.nfo": _target("A/a.nfo")}, records)
    assert second.added == []
    assert second.skipped == 1
    assert written.stat().st_mtime_ns == before
    assert len(downloader.calls) == 1


def test_source_change_downloads_again(tmp_path: Path) -> None:
    """源 size/mtime 变化时重新下载并产出 updated。"""
    root = tmp_path / "out"
    downloader = FakeDownloader({"f1": b"v1"})
    syncer = syncer_module.MetadataSyncer(root, downloader)
    first = syncer.full_sync({"A/a.nfo": _target("A/a.nfo", size=2)}, {})
    records = {item.rel_path: item for item in first.added}
    downloader.contents["f1"] = b"v2"
    outcome = syncer.full_sync(
        {"A/a.nfo": _target("A/a.nfo", size=2, modified_time=2.0)}, records
    )
    assert [item.rel_path for item in outcome.updated] == ["A/a.nfo"]
    assert (root / "A" / "a.nfo").read_bytes() == b"v2"


def test_missing_local_file_redownloads(tmp_path: Path) -> None:
    """记录存在但本地文件被移除时重新下载。"""
    root = tmp_path / "out"
    downloader = FakeDownloader({"f1": b"data"})
    syncer = syncer_module.MetadataSyncer(root, downloader)
    syncer.full_sync({"A/a.nfo": _target("A/a.nfo")}, {})
    (root / "A" / "a.nfo").unlink()
    outcome = syncer.full_sync(
        {"A/a.nfo": _target("A/a.nfo")},
        {"A/a.nfo": _record("A/a.nfo")},
    )
    assert [item.rel_path for item in outcome.updated] == ["A/a.nfo"]
    assert (root / "A" / "a.nfo").read_bytes() == b"data"


def test_existing_same_size_file_is_adopted(tmp_path: Path) -> None:
    """无记录但本地同名且大小一致：接管为记录，不下载。"""
    root = tmp_path / "out"
    local = root / "A" / "a.nfo"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"0123456789")
    downloader = FakeDownloader()
    syncer = syncer_module.MetadataSyncer(root, downloader)
    outcome = syncer.full_sync({"A/a.nfo": _target("A/a.nfo", size=10)}, {})
    assert [item.rel_path for item in outcome.added] == ["A/a.nfo"]
    assert downloader.calls == []
    assert local.read_bytes() == b"0123456789"


def test_existing_different_size_file_is_not_overwritten(
    tmp_path: Path,
) -> None:
    """无记录且本地同名大小不同：报错且不覆盖。"""
    root = tmp_path / "out"
    local = root / "A" / "a.nfo"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"user-file")
    downloader = FakeDownloader()
    syncer = syncer_module.MetadataSyncer(root, downloader)
    outcome = syncer.full_sync({"A/a.nfo": _target("A/a.nfo", size=10)}, {})
    assert outcome.added == []
    assert len(outcome.errors) == 1
    assert "未覆盖" in outcome.errors[0]
    assert downloader.calls == []
    assert local.read_bytes() == b"user-file"


def test_cleanup_removes_stale_and_empty_dirs(tmp_path: Path) -> None:
    """清理开启时删除源已消失的记录文件并回收空目录。"""
    root = tmp_path / "out"
    downloader = FakeDownloader({"old": b"old", "new": b"new"})
    syncer = syncer_module.MetadataSyncer(root, downloader, cleanup=True)
    first = syncer.full_sync(
        {"Old/deep/old.nfo": _target("Old/deep/old.nfo", file_id="old")},
        {},
    )
    records = {item.rel_path: item for item in first.added}
    outcome = syncer.full_sync(
        {"New/new.nfo": _target("New/new.nfo", file_id="new")},
        records,
    )
    assert outcome.removed == ["Old/deep/old.nfo"]
    assert not (root / "Old").exists()
    assert (root / "New" / "new.nfo").exists()


def test_cleanup_off_keeps_stale(tmp_path: Path) -> None:
    """清理关闭时保留记录文件并计入跳过。"""
    root = tmp_path / "out"
    downloader = FakeDownloader()
    syncer = syncer_module.MetadataSyncer(root, downloader, cleanup=False)
    (root / "Old").mkdir(parents=True)
    (root / "Old" / "a.nfo").write_bytes(b"x")
    outcome = syncer.full_sync(
        {}, {"Old/a.nfo": _record("Old/a.nfo", size=1)}
    )
    assert outcome.removed == []
    assert outcome.skipped == 1
    assert (root / "Old" / "a.nfo").exists()


def test_download_error_does_not_block_other_files(tmp_path: Path) -> None:
    """单文件失败只记账，其余文件继续下载。"""
    root = tmp_path / "out"
    downloader = FakeDownloader(
        {"f2": b"ok"}, {"f1": GDriveDownloadError("boom")}
    )
    syncer = syncer_module.MetadataSyncer(root, downloader)
    outcome = syncer.full_sync(
        {
            "A/a.nfo": _target("A/a.nfo", file_id="f1"),
            "A/b.nfo": _target("A/b.nfo", file_id="f2"),
        },
        {},
    )
    assert [item.rel_path for item in outcome.added] == ["A/b.nfo"]
    assert len(outcome.errors) == 1
    assert "A/a.nfo" in outcome.errors[0]


def test_unsafe_target_path_is_rejected(tmp_path: Path) -> None:
    """越界相对路径直接报错，不写盘。"""
    root = tmp_path / "out"
    downloader = FakeDownloader()
    syncer = syncer_module.MetadataSyncer(root, downloader)
    outcome = syncer.full_sync({"/etc/passwd": _target("/etc/passwd")}, {})
    assert outcome.added == []
    assert len(outcome.errors) == 1
    assert downloader.calls == []


def test_cancelled_before_sync(tmp_path: Path) -> None:
    """停止信号已置位时不下载并标记取消。"""
    stop = threading.Event()
    stop.set()
    downloader = FakeDownloader()
    syncer = syncer_module.MetadataSyncer(
        tmp_path / "out", downloader, stop_event=stop
    )
    outcome = syncer.full_sync({"A/a.nfo": _target("A/a.nfo")}, {})
    assert outcome.cancelled is True
    assert downloader.calls == []


def test_concurrent_results_are_sorted(tmp_path: Path) -> None:
    """并发下载后结果仍按 rel_path 稳定排序。"""
    root = tmp_path / "out"
    downloader = FakeDownloader(
        {f"f{i}": f"data{i}".encode() for i in range(6)}
    )
    syncer = syncer_module.MetadataSyncer(
        root, downloader, max_workers=4
    )
    targets = {
        f"D{index}/a.nfo": _target(f"D{index}/a.nfo", file_id=f"f{index}")
        for index in range(6)
    }
    outcome = syncer.full_sync(targets, {})
    assert [item.rel_path for item in outcome.added] == sorted(targets)
    assert len(downloader.calls) == 6


def test_apply_changes_downloads_in_scope_only(tmp_path: Path) -> None:
    """事件新增只下载生效目录内的元数据。"""
    root = tmp_path / "out"
    downloader = FakeDownloader({"in": b"in", "out": b"out"})
    syncer = syncer_module.MetadataSyncer(root, downloader)
    records: Dict[str, Any] = {}
    outcome = syncer.apply_changes(
        [
            _node("/媒体库/电影/a.nfo", file_id="in"),
            _node("/媒体库/电影2/b.nfo", file_id="out"),
        ],
        [],
        [],
        root_path="/",
        extensions=EXTENSIONS,
        records=records,
        scopes=("/媒体库/电影",),
    )
    assert (root / "媒体库" / "电影" / "a.nfo").exists()
    assert not (root / "媒体库" / "电影2" / "b.nfo").exists()
    assert [item.rel_path for item in outcome.added] == ["媒体库/电影/a.nfo"]
    assert set(records) == {"媒体库/电影/a.nfo"}


def test_apply_changes_removed_ignores_scope(tmp_path: Path) -> None:
    """事件删除不受生效目录限制。"""
    root = tmp_path / "out"
    local = root / "媒体库" / "电影2" / "b.nfo"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"x")
    downloader = FakeDownloader()
    syncer = syncer_module.MetadataSyncer(root, downloader)
    records = {
        "媒体库/电影2/b.nfo": _record(
            "媒体库/电影2/b.nfo", file_id="f2", size=1
        )
    }
    outcome = syncer.apply_changes(
        [],
        [],
        [{"file_id": "f2", "path": "/媒体库/电影2/b.nfo"}],
        root_path="/",
        extensions=EXTENSIONS,
        records=records,
        scopes=("/媒体库/电影",),
    )
    assert outcome.removed == ["媒体库/电影2/b.nfo"]
    assert not local.exists()
    assert records == {}


def test_apply_changes_rename_moves_record(tmp_path: Path) -> None:
    """同一文件 ID 改名时删除旧路径并下载新路径。"""
    root = tmp_path / "out"
    old_local = root / "A" / "a.nfo"
    old_local.parent.mkdir(parents=True)
    old_local.write_bytes(b"x")
    downloader = FakeDownloader({"f1": b"new"})
    syncer = syncer_module.MetadataSyncer(root, downloader)
    records = {"A/a.nfo": _record("A/a.nfo", source_path="/A/a.nfo")}
    outcome = syncer.apply_changes(
        [],
        [_node("/B/b.nfo", file_id="f1")],
        [],
        root_path="/",
        extensions=EXTENSIONS,
        records=records,
    )
    assert outcome.removed == ["A/a.nfo"]
    assert not old_local.exists()
    assert (root / "B" / "b.nfo").read_bytes() == b"new"
    assert records["B/b.nfo"].source_file_id == "f1"
    assert "A/a.nfo" not in records


def test_apply_changes_updated_to_non_metadata_removes_old(
    tmp_path: Path,
) -> None:
    """文件改名为非元数据后缀时移除旧记录文件。"""
    root = tmp_path / "out"
    old_local = root / "A" / "a.nfo"
    old_local.parent.mkdir(parents=True)
    old_local.write_bytes(b"x")
    downloader = FakeDownloader()
    syncer = syncer_module.MetadataSyncer(root, downloader)
    records = {"A/a.nfo": _record("A/a.nfo")}
    outcome = syncer.apply_changes(
        [],
        [_node("/A/a.mkv", file_id="f1")],
        [],
        root_path="/",
        extensions=EXTENSIONS,
        records=records,
    )
    assert outcome.removed == ["A/a.nfo"]
    assert not old_local.exists()
    assert records == {}


def test_apply_changes_same_path_new_file_id_redownloads(
    tmp_path: Path,
) -> None:
    """同一路径被新文件 ID 替换时必须覆盖，不能按未记录文件拒绝。"""
    root = tmp_path / "out"
    local = root / "A" / "a.nfo"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"old")
    downloader = FakeDownloader({"f2": b"newer"})
    syncer = syncer_module.MetadataSyncer(root, downloader)
    records = {
        "A/a.nfo": _record(
            "A/a.nfo", file_id="f1", size=3, source_path="/A/a.nfo"
        )
    }
    outcome = syncer.apply_changes(
        [],
        [_node("/A/a.nfo", file_id="f2", size=5, modified_time=2.0)],
        [],
        root_path="/",
        extensions=EXTENSIONS,
        records=records,
    )
    assert outcome.errors == []
    assert [item.rel_path for item in outcome.updated] == ["A/a.nfo"]
    assert downloader.calls[0]["file_id"] == "f2"
    assert local.read_bytes() == b"newer"
    assert records["A/a.nfo"].source_file_id == "f2"


def test_apply_changes_uses_shortcut_download_id(tmp_path: Path) -> None:
    """快捷方式使用目标文件 ID 下载，记录保留节点 ID。"""
    root = tmp_path / "out"
    downloader = FakeDownloader({"real": b"data"})
    syncer = syncer_module.MetadataSyncer(root, downloader)
    records: Dict[str, Any] = {}
    syncer.apply_changes(
        [_node("/A/poster.jpg", file_id="shortcut", shortcut="real")],
        [],
        [],
        root_path="/",
        extensions=EXTENSIONS,
        records=records,
    )
    assert downloader.calls[0]["file_id"] == "real"
    assert records["A/poster.jpg"].source_file_id == "shortcut"


def test_progress_callback_reports_done_and_total(tmp_path: Path) -> None:
    """下载期间按完成数回调进度，最后一次 done 等于 total。"""
    root = tmp_path / "out"
    downloader = FakeDownloader(
        {"f1": b"111", "f2": b"222", "f3": b"333"}
    )
    events: List[Dict[str, Any]] = []
    syncer = syncer_module.MetadataSyncer(
        root, downloader, progress=events.append
    )
    targets = {
        "A/a.nfo": _target("A/a.nfo", file_id="f1", size=3),
        "A/b.nfo": _target("A/b.nfo", file_id="f2", size=3),
        "A/c.nfo": _target("A/c.nfo", file_id="f3", size=3),
    }
    outcome = syncer.full_sync(targets, {})

    assert len(outcome.added) == 3
    assert events, "应有进度回调"
    assert events[-1]["done"] == 3
    assert events[-1]["total"] == 3
    assert events[-1]["added"] == 3
    assert events[-1]["downloaded_bytes"] == 9
    done_values = [event["done"] for event in events]
    assert done_values == sorted(done_values)


def test_progress_callback_errors_do_not_break_sync(tmp_path: Path) -> None:
    """进度回调自身异常不能拖垮同步。"""
    root = tmp_path / "out"
    downloader = FakeDownloader({"f1": b"111"})

    def broken(_: Dict[str, Any]) -> None:
        raise RuntimeError("progress boom")

    syncer = syncer_module.MetadataSyncer(
        root, downloader, progress=broken
    )
    outcome = syncer.full_sync(
        {"A/a.nfo": _target("A/a.nfo", file_id="f1", size=3)},
        {},
    )
    assert [item.rel_path for item in outcome.added] == ["A/a.nfo"]

