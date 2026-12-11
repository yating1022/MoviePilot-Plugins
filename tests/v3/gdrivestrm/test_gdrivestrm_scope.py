"""path_scope 的解析与路径段匹配测试。"""

from __future__ import annotations

from typing import Any

from _gdrivestrm_loader import load_module

scope = load_module("path_scope")


def test_parse_path_prefixes_empty_means_all() -> None:
    """空配置与单独根斜杠都等价于「全部生效」。"""
    assert scope.parse_path_prefixes(None) == ()
    assert scope.parse_path_prefixes("") == ()
    assert scope.parse_path_prefixes("   ") == ()
    assert scope.parse_path_prefixes("/") == ()
    assert scope.parse_path_prefixes("///") == ()


def test_parse_path_prefixes_normalizes_and_dedupes() -> None:
    """多种分隔符、前后空格、尾斜杠与反斜杠均被规整，重复项去重。"""
    parsed = scope.parse_path_prefixes(
        " /我的网盘/影视/电影/ , ;\\我的网盘\\影视\\电视剧\n\n/我的网盘/影视/电影 "
    )
    assert parsed == ("/我的网盘/影视/电影", "/我的网盘/影视/电视剧")


def test_parse_path_prefixes_accepts_sequence() -> None:
    """也接受序列输入，并统一补前导斜杠。"""
    assert scope.parse_path_prefixes(["媒体库/电影", "/媒体库//电视剧/"]) == (
        "/媒体库/电影",
        "/媒体库/电视剧",
    )


def test_matches_path_prefix_segment_aware() -> None:
    """按完整路径段匹配：自身与子路径命中，相近兄弟目录不命中。"""
    prefixes = scope.parse_path_prefixes("/我的网盘/影视/电影")
    assert scope.matches_path_prefix("/我的网盘/影视/电影", prefixes)
    assert scope.matches_path_prefix("/我的网盘/影视/电影/a.mkv", prefixes)
    assert scope.matches_path_prefix("/我的网盘/影视/电影/子目录/a.mkv", prefixes)
    # 前缀相近但不构成完整路径段
    assert not scope.matches_path_prefix("/我的网盘/影视/电影2/a.mkv", prefixes)
    assert not scope.matches_path_prefix("/我的网盘/影视/电视剧/a.mkv", prefixes)


def test_matches_path_prefix_empty_prefixes_allows_all() -> None:
    """没有前缀配置时恒为 True，空路径在无限制下也通过。"""
    assert scope.matches_path_prefix("/任意/路径.mkv", ())
    assert scope.matches_path_prefix("", ())
    # 有配置时空路径不命中
    assert not scope.matches_path_prefix("", ("/媒体库",))


def test_matches_path_prefix_is_case_sensitive() -> None:
    """匹配保持大小写敏感，避免大小写不同的目录被误判。"""
    prefixes = scope.parse_path_prefixes("/Media/Movies")
    assert scope.matches_path_prefix("/Media/Movies/a.mkv", prefixes)
    assert not scope.matches_path_prefix("/media/movies/a.mkv", prefixes)


def test_matches_path_prefix_normalizes_target() -> None:
    """目标路径的反斜杠与重复斜杠先被归一化再匹配。"""
    prefixes = scope.parse_path_prefixes("/Media/Movies")
    assert scope.matches_path_prefix("\\Media\\\\Movies\\a.mkv", prefixes)


def test_multiple_prefixes_any_match() -> None:
    """命中任意一个前缀即通过。"""
    prefixes = scope.parse_path_prefixes("/媒体库/电影;/媒体库/电视剧")
    assert scope.matches_path_prefix("/媒体库/电影/a.mkv", prefixes)
    assert scope.matches_path_prefix("/媒体库/电视剧/b.mkv", prefixes)
    assert not scope.matches_path_prefix("/其他/c.mkv", prefixes)
