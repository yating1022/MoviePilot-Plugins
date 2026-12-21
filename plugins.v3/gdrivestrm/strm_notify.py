"""把新生成的 STRM 汇总成媒体卡片通知。

只做分组与文案拼装；宿主整理历史的读取集中在这里，便于在无宿主环境测试。
分组按「剧集目录 + 季目录」进行，避免逐文件发消息把通知渠道刷屏。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from .path_scope import matches_path_prefix, parse_path_prefixes

# 一次同步最多发送多少条分组通知；超出部分合并成一条汇总消息
MAX_NOTIFY_GROUPS = 10
# 单条消息里最多列出的集数
MAX_EPISODES_PER_MESSAGE = 12

# 保留原符号名，语义与 path_scope 完全一致；供外部引用与既有测试兼容。
parse_source_prefixes = parse_path_prefixes
matches_source_prefix = matches_path_prefix

_SEASON_DIR = re.compile(r"^(?:Season\s*(\d+)|S(\d+)|第(\d+)季)$", re.IGNORECASE)
_EPISODE_IN_NAME = re.compile(
    r"(?:S(\d{1,3})\s*E(\d{1,4})|第\s*(\d{1,4})\s*集|EP?\s*(\d{1,4}))",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class StrmAddition:
    """一条新增 STRM 的最小信息。"""

    rel_path: str
    source_path: str
    size: int = 0


@dataclass(slots=True)
class StrmGroup:
    """按剧集与季度聚合的一组新增 STRM。"""

    series_dir: str
    season_label: str
    additions: List[StrmAddition] = field(default_factory=list)

    @property
    def size(self) -> int:
        """本组新增文件的总字节数。"""
        return sum(item.size for item in self.additions)

    @property
    def sample_path(self) -> str:
        """用于查询整理历史的代表路径。"""
        if not self.additions:
            return ""
        newest = max(self.additions, key=lambda item: item.size)
        return newest.source_path or newest.rel_path


@dataclass(frozen=True, slots=True)
class StrmMediaInfo:
    """从宿主整理历史补到的媒体信息。"""

    title: str = ""
    year: str = ""
    image: str = ""
    media_type: str = ""


@dataclass(frozen=True, slots=True)
class StrmNotification:
    """一条待发送的媒体卡片。"""

    title: str
    text: str
    image: str = ""


def _split_source(path: str) -> Tuple[str, str]:
    """
    把文件路径拆成「剧集目录」与「季度标签」。

    ``/媒体库/电视剧/日漫/某剧 (2023)/Season 3/E01.mkv`` →
    ``("/媒体库/电视剧/日漫/某剧 (2023)", "Season 3")``。

    :param path: 云端或 STRM 相对路径
    :return: (剧集目录, 季度标签；无季度目录时为空串)
    """
    pure = PurePosixPath(str(path or "").replace("\\", "/"))
    parts = [part for part in pure.parts if part not in ("/", "")]
    if not parts:
        return "", ""
    if len(parts) >= 2 and _SEASON_DIR.match(parts[-2]):
        return "/" + "/".join(parts[:-2]), parts[-2]
    return "/" + "/".join(parts[:-1]), ""


def group_additions(additions: Iterable[StrmAddition]) -> List[StrmGroup]:
    """
    按剧集目录与季度聚合新增 STRM。

    :param additions: 新增 STRM 列表
    :return: 按添加顺序排列的分组
    """
    groups: Dict[Tuple[str, str], StrmGroup] = {}
    for item in additions:
        series_dir, season = _split_source(item.source_path or item.rel_path)
        key = (series_dir, season)
        group = groups.get(key)
        if group is None:
            group = StrmGroup(series_dir=series_dir, season_label=season)
            groups[key] = group
        group.additions.append(item)
    return list(groups.values())


def _parse_episode_name(name: str) -> Optional[Tuple[Optional[int], int]]:
    """从文件名解析 (季号, 集号)；无法识别季号时返回 None，集号缺失时返回 None。"""
    match = _EPISODE_IN_NAME.search(str(name or ""))
    if not match:
        return None
    episode = match.group(2) or match.group(3) or match.group(4)
    if not episode:
        return None
    season = int(match.group(1)) if match.group(1) else None
    return season, int(episode)


def _episode_numbers(paths: Iterable[str]) -> List[int]:
    """提取并去重集号，按升序返回。"""
    numbers: set = set()
    for raw in paths:
        name = PurePosixPath(str(raw or "").replace("\\", "/")).stem
        parsed = _parse_episode_name(name)
        if parsed is not None:
            numbers.add(parsed[1])
    return sorted(numbers)


def episode_labels(paths: Iterable[str]) -> List[str]:
    """
    从文件名提取集数标签；无法识别时按顺序编号。

    :param paths: 文件路径列表
    :return: 去重后的可读集数标签
    """
    labels: List[str] = []
    for index, raw in enumerate(paths, start=1):
        name = PurePosixPath(str(raw or "").replace("\\", "/")).stem
        parsed = _parse_episode_name(name)
        if parsed is None:
            labels.append(f"第{index}个文件")
            continue
        season, episode = parsed
        if season is not None:
            labels.append(f"S{season:02d}E{episode:02d}")
        else:
            labels.append(f"第{episode}集")
    # 去重但保留首次出现顺序
    seen: set = set()
    result: List[str] = []
    for label in labels:
        if label in seen:
            continue
        seen.add(label)
        result.append(label)
    return result


def _format_episode_part(numbers: Iterable[int]) -> str:
    """把升序集号列表转换为「第1-4集」「第1、3、6集」这类标题片段。"""
    ordered = sorted(set(numbers))
    if not ordered:
        return ""
    tokens: List[str] = []
    start = previous = ordered[0]
    for number in ordered[1:]:
        if number == previous + 1:
            previous = number
            continue
        tokens.append(f"{start}-{previous}" if start != previous else str(start))
        start = previous = number
    tokens.append(f"{start}-{previous}" if start != previous else str(start))
    return "第" + "、".join(tokens) + "集"


def _season_text(label: str) -> str:
    """把季度目录名转换为展示文本。"""
    match = _SEASON_DIR.match(label or "")
    if not match:
        return label
    number = match.group(1) or match.group(2) or match.group(3)
    return f"第 {int(number)} 季" if number else label


def _format_size(size: int) -> str:
    """字节数转可读文本。"""
    value = float(max(0, int(size or 0)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}TB"


def build_notification(
    group: StrmGroup,
    media: Optional[StrmMediaInfo] = None,
    *,
    file_count: Optional[int] = None,
) -> StrmNotification:
    """
    把一组新增 STRM 拼装成媒体卡片文案。

    :param group: 分组
    :param media: 整理历史补到的媒体信息，可为空
    :param file_count: 覆盖计数的文件数；用于汇总消息
    :return: 标题、正文与海报
    """
    series_name = _series_display_name(group.series_dir)
    title_part = (media.title if media and media.title else series_name) or "未知剧集"
    if media and media.year:
        title_part = f"{title_part} ({media.year})"
    season_part = _season_text(group.season_label)
    headline_parts = [title_part, season_part]
    if group.season_label:
        episode_part = _format_episode_part(
            _episode_numbers(item.source_path or item.rel_path for item in group.additions)
        )
        if episode_part:
            headline_parts.append(episode_part)
    headline_parts.append("已生成 STRM")
    headline = " ".join(part for part in headline_parts if part).strip()

    count = file_count if file_count is not None else len(group.additions)
    labels = episode_labels(item.source_path or item.rel_path for item in group.additions)
    if len(labels) > MAX_EPISODES_PER_MESSAGE:
        shown = "、".join(labels[:MAX_EPISODES_PER_MESSAGE])
        shown += f" 等 {len(labels)} 个"
    else:
        shown = "、".join(labels)

    lines = [f"共 {count} 个文件，大小：{_format_size(group.size)}"]
    if shown:
        lines.append(f"集数：{shown}")
    if media and media.media_type:
        lines.append(f"类型：{media.media_type}")
    lines.append(f"目录：{group.series_dir or '-'}")
    return StrmNotification(
        title=headline,
        text="\n".join(lines),
        image=(media.image if media else "") or "",
    )


def build_summary_notification(
    groups: List[StrmGroup], total_groups: int
) -> StrmNotification:
    """
    分组过多时发送一条汇总消息，避免刷屏。

    :param groups: 实际发送明细的分组
    :param total_groups: 本次同步涉及的分组总数
    :return: 汇总卡片
    """
    total_files = sum(len(group.additions) for group in groups)
    total_size = sum(group.size for group in groups)
    names = [_series_display_name(group.series_dir) for group in groups][:5]
    text_lines = [
        f"本次同步涉及 {total_groups} 个剧集，共 {total_files} 个文件，"
        f"大小：{_format_size(total_size)}",
    ]
    if names:
        text_lines.append("包含：" + "、".join(name for name in names if name))
    return StrmNotification(
        title="已批量生成 STRM",
        text="\n".join(text_lines),
    )


def _series_display_name(series_dir: str) -> str:
    """从剧集目录取展示名。"""
    pure = PurePosixPath(str(series_dir or ""))
    return pure.name or str(series_dir or "")


def load_transfer_media(paths: Iterable[str]) -> Dict[str, StrmMediaInfo]:
    """
    按目标路径批量读取宿主整理历史的媒体信息。

    宿主没有在 ``app.sdk`` 暴露整理历史读取接口，这里集中封装内部导入；
    失败时返回空表，通知仍会以目录名发出。

    :param paths: 目标文件路径（整理历史的 ``dest``）
    :return: 路径 → 媒体信息；查不到的路径不在结果中
    """
    wanted = [str(path) for path in paths if str(path or "").strip()]
    if not wanted:
        return {}
    try:
        from app.db.oper.transferhistory import TransferHistoryOper
        from app.schemas.query import QueryPageRequest, TransferHistoryFilter
    except ImportError:
        return {}
    result: Dict[str, StrmMediaInfo] = {}
    try:
        oper = TransferHistoryOper()
    except Exception:
        return {}
    for path in wanted:
        try:
            records, _total = oper.query(
                TransferHistoryFilter(dest=path),
                QueryPageRequest(page=1, count=1),
            )
        except Exception:
            continue
        if not records:
            continue
        record = records[0]
        result[path] = StrmMediaInfo(
            title=str(getattr(record, "title", "") or ""),
            year=str(getattr(record, "year", "") or ""),
            image=str(getattr(record, "image", "") or ""),
            media_type=str(getattr(record, "type", "") or ""),
        )
    return result


def collect_notifications(
    additions: Iterable[StrmAddition],
    *,
    media_loader: Optional[Callable[[List[str]], Dict[str, StrmMediaInfo]]] = None,
    max_groups: int = MAX_NOTIFY_GROUPS,
    source_prefixes: Iterable[str] = (),
) -> List[StrmNotification]:
    """
    由新增 STRM 生成待发送的媒体卡片列表。

    :param additions: 本次新增的 STRM
    :param media_loader: 媒体信息加载函数，默认读取宿主整理历史
    :param max_groups: 最多发送多少条分组卡片
    :param source_prefixes: 只通知源路径命中这些前缀的新增；为空表示不过滤
    :return: 通知列表（可能为空）
    """
    wanted = tuple(source_prefixes or ())
    source_items = [
        item
        for item in additions
        if matches_source_prefix(item.source_path or item.rel_path, wanted)
    ]
    groups = group_additions(source_items)
    if not groups:
        return []
    loader = media_loader or load_transfer_media
    try:
        media_map = loader([group.sample_path for group in groups[:max_groups]])
    except Exception:
        media_map = {}
    if not isinstance(media_map, dict):
        media_map = {}

    notifications: List[StrmNotification] = []
    for group in groups[:max_groups]:
        media = media_map.get(group.sample_path)
        if not isinstance(media, StrmMediaInfo):
            media = None
        notifications.append(build_notification(group, media))
    if len(groups) > max_groups:
        notifications.append(
            build_summary_notification(groups[max_groups:], len(groups))
        )
    return notifications
