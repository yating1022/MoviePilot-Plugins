"""STRM 通知分组的纯逻辑测试。"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins.v3" / "gdrivestrm"
PACKAGE_NAME = "gdrivestrm_notify_under_test"


@pytest.fixture(scope="module")
def notify_module():
    """加载 strm_notify 纯逻辑模块。"""
    if PACKAGE_NAME in sys.modules:
        yield sys.modules[PACKAGE_NAME]
        return
    package = types.ModuleType(PACKAGE_NAME)
    package.__path__ = [str(PLUGIN_DIR)]  # type: ignore[attr-defined]
    sys.modules[PACKAGE_NAME] = package
    spec = importlib.util.spec_from_file_location(
        f"{PACKAGE_NAME}.strm_notify", PLUGIN_DIR / "strm_notify.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"{PACKAGE_NAME}.strm_notify"] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(f"{PACKAGE_NAME}.strm_notify", None)
    sys.modules.pop(PACKAGE_NAME, None)


def _addition(module: Any, rel: str, source: str, size: int = 100):
    return module.StrmAddition(rel_path=rel, source_path=source, size=size)


def test_groups_by_season(notify_module: Any) -> None:
    """同一季度的文件聚成一组，不同季度分开。"""
    additions = [
        _addition(
            notify_module,
            "/Show/Season 3/1.strm",
            "/媒体库/Show (2023)/Season 3/Show.S03E01.mkv",
        ),
        _addition(
            notify_module,
            "/Show/Season 3/2.strm",
            "/媒体库/Show (2023)/Season 3/Show.S03E02.mkv",
        ),
        _addition(
            notify_module,
            "/Show/Season 4/1.strm",
            "/媒体库/Show (2023)/Season 4/Show.S04E01.mkv",
        ),
    ]
    groups = notify_module.group_additions(additions)
    assert len(groups) == 2
    assert groups[0].season_label == "Season 3"
    assert len(groups[0].additions) == 2
    assert groups[0].series_dir == "/媒体库/Show (2023)"
    assert groups[1].season_label == "Season 4"


def test_groups_without_season_dir(notify_module: Any) -> None:
    """没有季度目录时按所在目录分组，季度标签为空。"""
    additions = [
        _addition(notify_module, "/Movies/a.strm", "/媒体库/电影/a.mkv"),
        _addition(notify_module, "/Movies/b.strm", "/媒体库/电影/b.mkv"),
    ]
    groups = notify_module.group_additions(additions)
    assert len(groups) == 1
    assert groups[0].season_label == ""
    assert groups[0].series_dir == "/媒体库/电影"


def test_episode_labels_from_names(notify_module: Any) -> None:
    """从文件名解析 SxxExx 与「第N集」两种写法。"""
    labels = notify_module.episode_labels([
        "Show.S03E01.1080p.mkv",
        "Show.2017.S03E02.第2集.mkv",
        "某剧.第5集.mkv",
        "Show.S03E01.另一版本.mkv",
    ])
    assert labels == ["S03E01", "S03E02", "第5集"]


def test_episode_labels_fallback(notify_module: Any) -> None:
    """无法识别集数时按序号编号，避免空列表。"""
    labels = notify_module.episode_labels(["a.mkv", "b.mkv"])
    assert labels == ["第1个文件", "第2个文件"]


def test_build_notification_uses_media_info(notify_module: Any) -> None:
    """有整理历史信息时，标题带年份、正文带类型与海报。"""
    group = notify_module.group_additions([
        _addition(
            notify_module,
            "/x/1.strm",
            "/媒体库/某剧 (2023)/Season 2/某剧.S02E01.mkv",
            size=2048,
        )
    ])[0]
    media = notify_module.StrmMediaInfo(
        title="某剧", year="2023", image="https://img/p.jpg", media_type="电视剧"
    )
    message = notify_module.build_notification(group, media)
    assert message.title == "某剧 (2023) 第 2 季 第1集 已生成 STRM"
    assert message.image == "https://img/p.jpg"
    assert "类型：电视剧" in message.text
    assert "集数：S02E01" in message.text
    assert "2.0KB" in message.text


def test_build_notification_episode_range_in_title(notify_module: Any) -> None:
    """连续多集在标题里折叠为区间。"""
    additions = [
        _addition(
            notify_module,
            f"/x/{episode}.strm",
            f"/媒体库/某剧 (2023)/Season 3/某剧.S03E{episode:02d}.mkv",
        )
        for episode in [4, 1, 3, 2, 2]
    ]
    group = notify_module.group_additions(additions)[0]
    message = notify_module.build_notification(group, None)
    assert message.title == "某剧 (2023) 第 3 季 第1-4集 已生成 STRM"


def test_build_notification_discrete_episodes_in_title(notify_module: Any) -> None:
    """离散多集在标题里用顿号连接并升序展示。"""
    additions = [
        _addition(
            notify_module,
            f"/x/{episode}.strm",
            f"/媒体库/某剧 (2023)/Season 2/某剧.S02E{episode:02d}.mkv",
        )
        for episode in [6, 1, 3]
    ]
    group = notify_module.group_additions(additions)[0]
    message = notify_module.build_notification(group, None)
    assert message.title == "某剧 (2023) 第 2 季 第1、3、6集 已生成 STRM"


def test_build_notification_mixed_episode_ranges_in_title(notify_module: Any) -> None:
    """连续区间与离散集号混合时，连续部分折叠为区间。"""
    additions = [
        _addition(
            notify_module,
            f"/x/{episode}.strm",
            f"/媒体库/某剧 (2023)/Season 1/某剧.S01E{episode:02d}.mkv",
        )
        for episode in [1, 2, 4, 6, 7, 8]
    ]
    group = notify_module.group_additions(additions)[0]
    message = notify_module.build_notification(group, None)
    assert message.title == "某剧 (2023) 第 1 季 第1-2、4、6-8集 已生成 STRM"


def test_build_notification_title_keeps_season_when_no_episode(
    notify_module: Any,
) -> None:
    """有季度目录但无法识别集号时，标题退回只带季。"""
    additions = [
        _addition(notify_module, "/x/1.strm", "/媒体库/某剧 (2023)/Season 3/a.mkv"),
        _addition(notify_module, "/x/2.strm", "/媒体库/某剧 (2023)/Season 3/b.mkv"),
    ]
    group = notify_module.group_additions(additions)[0]
    message = notify_module.build_notification(group, None)
    assert message.title == "某剧 (2023) 第 3 季 已生成 STRM"


def test_build_notification_movie_title_unchanged(notify_module: Any) -> None:
    """无季度目录时标题保持现状，不追加集数。"""
    additions = [
        _addition(
            notify_module,
            "/x/1.strm",
            "/媒体库/电影/某电影 (2023)/某电影 (2023).mkv",
        ),
    ]
    group = notify_module.group_additions(additions)[0]
    message = notify_module.build_notification(group, None)
    assert message.title == "某电影 (2023) 已生成 STRM"


def test_build_notification_falls_back_to_dir_name(notify_module: Any) -> None:
    """没有整理历史信息时用目录名，且不报错。"""
    group = notify_module.group_additions([
        _addition(notify_module, "/x/1.strm", "/媒体库/某剧 (2023)/Season 2/a.mkv")
    ])[0]
    message = notify_module.build_notification(group, None)
    assert message.title.startswith("某剧 (2023)")
    assert message.image == ""


def test_max_episodes_truncated(notify_module: Any) -> None:
    """集数过多时截断并给出总数。"""
    additions = [
        _addition(
            notify_module,
            f"/x/{index}.strm",
            f"/媒体库/Show/Season 1/Show.S01E{index:02d}.mkv",
        )
        for index in range(1, 21)
    ]
    group = notify_module.group_additions(additions)[0]
    message = notify_module.build_notification(group, None)
    assert "等 20 个" in message.text


def test_collect_notifications_uses_loader(notify_module: Any) -> None:
    """媒体信息通过 loader 注入；同一路径只查一次不重复。"""
    calls = []

    def loader(paths):
        calls.append(list(paths))
        return {paths[0]: notify_module.StrmMediaInfo(title="注入标题", year="2023")}

    messages = notify_module.collect_notifications(
        [_addition(notify_module, "/x/1.strm", "/媒体库/Show/Season 1/a.mkv")],
        media_loader=loader,
    )
    assert calls and len(calls) == 1
    assert messages[0].title.startswith("注入标题 (2023)")


def test_collect_notifications_handles_loader_failure(notify_module: Any) -> None:
    """loader 抛错时仍发送，只是缺少海报与标题。"""

    def loader(paths):
        raise RuntimeError("boom")

    messages = notify_module.collect_notifications(
        [_addition(notify_module, "/x/1.strm", "/媒体库/Show/Season 1/a.mkv")],
        media_loader=loader,
    )
    assert len(messages) == 1
    assert "已生成 STRM" in messages[0].title


def test_collect_notifications_summary_when_too_many(
    notify_module: Any,
) -> None:
    """分组超过上限时追加一条汇总消息。"""
    additions = [
        _addition(notify_module, f"/x/{index}.strm", f"/媒体库/Show{index}/a.mkv")
        for index in range(1, 15)
    ]
    messages = notify_module.collect_notifications(additions, media_loader=lambda p: {})
    assert len(messages) == notify_module.MAX_NOTIFY_GROUPS + 1
    assert messages[-1].title == "已批量生成 STRM"


def test_collect_notifications_empty(notify_module: Any) -> None:
    """没有新增时不产生任何通知。"""
    assert notify_module.collect_notifications([]) == []


def test_parse_source_prefixes_normalizes(notify_module: Any) -> None:
    """前缀配置统一正斜杠、去尾斜杠、去重并跳过空项。"""
    assert notify_module.parse_source_prefixes(
        " /媒体库/电影/ , ;\\媒体库\\电视剧\n\n/媒体库/电影 "
    ) == ("/媒体库/电影", "/媒体库/电视剧")
    assert notify_module.parse_source_prefixes("") == ()
    assert notify_module.parse_source_prefixes(None) == ()
    # 单独一个根斜杠等价于不限制
    assert notify_module.parse_source_prefixes("/") == ()


def test_matches_source_prefix_segment_aware(notify_module: Any) -> None:
    """按完整路径段匹配，前缀相近的兄弟目录不应误命中。"""
    prefixes = notify_module.parse_source_prefixes("/媒体库/动漫")
    assert notify_module.matches_source_prefix("/媒体库/动漫/A/a.mkv", prefixes)
    assert notify_module.matches_source_prefix("/媒体库/动漫", prefixes)
    assert not notify_module.matches_source_prefix("/媒体库/动漫2/a.mkv", prefixes)
    assert not notify_module.matches_source_prefix("/媒体库/电影/a.mkv", prefixes)
    # 无前缀配置时不过滤
    assert notify_module.matches_source_prefix("/任意/路径.mkv", ())


def test_collect_notifications_filters_by_source_prefix(
    notify_module: Any,
) -> None:
    """只保留源路径命中前缀的新增项。"""
    additions = [
        _addition(notify_module, "/x/1.strm", "/媒体库/电视剧/Show/Season 1/E01.mkv"),
        _addition(notify_module, "/x/2.strm", "/其他/Show/Season 1/E02.mkv"),
        _addition(notify_module, "/x/3.strm", "/媒体库/电视剧2/Other/E01.mkv"),
    ]
    messages = notify_module.collect_notifications(
        additions,
        media_loader=lambda paths: {},
        source_prefixes=["/媒体库/电视剧"],
    )
    assert len(messages) == 1
    assert "Show" in messages[0].title


def test_collect_notifications_prefix_no_match_returns_empty(
    notify_module: Any,
) -> None:
    """全部未命中前缀时不产生通知。"""
    messages = notify_module.collect_notifications(
        [_addition(notify_module, "/x/1.strm", "/别的目录/a.mkv")],
        media_loader=lambda paths: {},
        source_prefixes=("/媒体库/电影",),
    )
    assert messages == []
