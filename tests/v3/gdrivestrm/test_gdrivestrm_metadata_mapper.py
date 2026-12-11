"""metadata_mapper 的后缀解析与目标映射测试。"""

from __future__ import annotations

from _gdrivestrm_loader import load_module

mapper = load_module("metadata_mapper")
strm_mapper = load_module("strm_mapper")


def _file(
    path: str,
    *,
    file_id: str = "f1",
    size: int = 10,
    modified_time: float = 1.0,
    shortcut: str = "",
) -> object:
    """构造目录树文件节点。"""
    return strm_mapper.TreeFile(
        file_id=file_id,
        name=path.rsplit("/", 1)[-1],
        path=path,
        size=size,
        modified_time=modified_time,
        shortcut_target_id=shortcut,
    )


def test_parse_default_extensions() -> None:
    """None 返回默认后缀集合，且不含视频。"""
    parsed = mapper.parse_metadata_extensions(None)
    assert parsed == frozenset(
        "nfo jpg jpeg png webp srt ass ssa sub".split()
    )
    assert "mkv" not in parsed


def test_parse_blank_disables_metadata() -> None:
    """空字符串与空序列表示关闭，不回落默认。"""
    assert mapper.parse_metadata_extensions("") == frozenset()
    assert mapper.parse_metadata_extensions("   ") == frozenset()
    assert mapper.parse_metadata_extensions([]) == frozenset()


def test_parse_normalizes_and_removes_strm() -> None:
    """分隔符、大小写、前导点与 strm 都被规整。"""
    parsed = mapper.parse_metadata_extensions(
        " .NFO; jpg\nwebp  STRM, sub "
    )
    assert parsed == frozenset({"nfo", "jpg", "webp", "sub"})


def test_parse_accepts_sequence() -> None:
    """也接受序列输入。"""
    assert mapper.parse_metadata_extensions(["nfo", ".SRT", "strm"]) == (
        frozenset({"nfo", "srt"})
    )


def test_build_target_keeps_relative_path() -> None:
    """元数据按原相对路径落盘，字段完整。"""
    target = mapper.build_metadata_target(
        _file("/A/B/E01.nfo", size=8, modified_time=2.5),
        "/",
        mapper.parse_metadata_extensions(None),
    )
    assert target is not None
    assert target.rel_path == "A/B/E01.nfo"
    assert target.source_file_id == "f1"
    assert target.source_path == "/A/B/E01.nfo"
    assert target.size == 8
    assert target.modified_time == 2.5


def test_build_target_strips_root_and_ignores_video() -> None:
    """目录树根被裁剪；视频与非白名单后缀不产生目标。"""
    extensions = mapper.parse_metadata_extensions(None)
    rooted = mapper.build_metadata_target(
        _file("/GDrive/A/poster.jpg"), "/GDrive/", extensions
    )
    assert rooted is not None
    assert rooted.rel_path == "A/poster.jpg"
    assert (
        mapper.build_metadata_target(
            _file("/A/E01.mkv"), "/", extensions
        )
        is None
    )


def test_build_target_uses_shortcut_target_for_download() -> None:
    """快捷方式记录自身文件 ID，下载时取目标 ID。"""
    target = mapper.build_metadata_target(
        _file("/A/poster.jpg", file_id="shortcut", shortcut="real"),
        "/",
        mapper.parse_metadata_extensions(None),
    )
    assert target is not None
    assert target.source_file_id == "shortcut"
    assert target.download_file_id == "real"


def test_build_target_rejects_unsafe_path() -> None:
    """越界、``..`` 与绝对路径被拒绝。"""
    extensions = mapper.parse_metadata_extensions(None)
    assert (
        mapper.build_metadata_target(
            _file("/../escape.nfo"), "/", extensions
        )
        is None
    )
    tree_file = strm_mapper.TreeFile(
        file_id="f",
        name="x.nfo",
        path="/abs.nfo",
        size=1,
    )
    assert (
        mapper.build_metadata_target(
            tree_file, "relative-root", extensions
        )
        is None
    )


def test_build_target_shortens_long_segment() -> None:
    """超长文件名被逐段截断，同时保留原后缀。"""
    long_name = "あ" * 150 + ".nfo"  # 450 字节，超过单名上限
    target = mapper.build_metadata_target(
        _file("/A/" + long_name), "/", mapper.parse_metadata_extensions(None)
    )
    assert target is not None
    segment = target.rel_path.rsplit("/", 1)[-1]
    assert segment.endswith(".nfo")
    assert len(segment.encode("utf-8")) <= strm_mapper.SEGMENT_BUDGET_BYTES


def test_build_targets_filters_scope_and_dedupes() -> None:
    """生效目录按源路径过滤；同一相对路径后者覆盖前者。"""
    extensions = mapper.parse_metadata_extensions(None)
    targets = mapper.build_metadata_targets(
        [
            _file("/媒体库/电影/a.nfo", file_id="f1"),
            _file("/媒体库/电影2/b.nfo", file_id="f2"),
            _file("/媒体库/电影/a.nfo", file_id="f3"),
        ],
        "/",
        extensions,
        scopes=("/媒体库/电影",),
    )
    assert set(targets) == {"媒体库/电影/a.nfo"}
    assert targets["媒体库/电影/a.nfo"].source_file_id == "f3"
