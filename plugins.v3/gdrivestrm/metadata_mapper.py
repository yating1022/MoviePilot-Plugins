"""元数据文件映射的纯逻辑。

目录树中的 ``nfo`` / 图片 / 字幕等文件按原相对路径映射为本地下载目标，
与 ``.strm`` 映射完全独立；本模块不依赖 MoviePilot 宿主，也不访问网络或
文件系统，便于单独测试。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, Optional

from .path_scope import matches_path_prefix
from .strm_mapper import (
    TreeFile,
    extension_of,
    is_safe_rel_path,
    shorten_rel_path,
    strip_root_path,
)

# 默认下载的元数据后缀；视频本体不在其中
DEFAULT_METADATA_EXTENSIONS = "nfo jpg jpeg png webp srt ass ssa sub"
# 永远不当作元数据处理的后缀（.strm 由 STRM 同步器负责）
_NEVER_EXTENSIONS = frozenset({"strm"})
_SPLIT = re.compile(r"[,;\s]+")


def parse_metadata_extensions(raw: Any) -> FrozenSet[str]:
    """
    解析元数据后缀白名单。

    与 ``strm_mapper.parse_extensions`` 风格一致，但语义不同：

    - ``None`` 返回默认后缀集合；
    - 空字符串 / 空序列返回空集合，表示关闭元数据下载；
    - 永远剔除 ``strm``，避免把 STRM 自身当作下载源。

    :param raw: 逗号/分号/空白分隔的字符串，或字符串序列
    :return: 小写、不带前导点的后缀集合
    """
    if raw is None:
        return frozenset(DEFAULT_METADATA_EXTENSIONS.split())
    if isinstance(raw, (list, tuple, set, frozenset)):
        parts: Iterable[str] = (str(item) for item in raw)
    else:
        parts = _SPLIT.split(str(raw))
    extensions = set()
    for part in parts:
        text = str(part or "").strip().lower().lstrip(".")
        if text and text not in _NEVER_EXTENSIONS:
            extensions.add(text)
    return frozenset(extensions)


def is_metadata_name(name: Any, extensions: FrozenSet[str]) -> bool:
    """
    判断文件名是否命中元数据后缀白名单。

    :param name: 文件名或路径
    :param extensions: 已归一化的后缀集合
    :return: 命中返回 True
    """
    suffix = extension_of(name)
    return bool(suffix and suffix in extensions)


@dataclass(frozen=True, slots=True)
class MetadataTarget:
    """一个待下载的元数据目标。

    ``source_file_id`` 保留目录树节点自身 ID；快捷方式的真实下载 ID 存在
    ``shortcut_target_id``，通过 :attr:`download_file_id` 取得。
    """

    rel_path: str
    source_file_id: str
    source_path: str
    size: int = 0
    modified_time: float = 0.0
    shortcut_target_id: str = ""

    @property
    def download_file_id(self) -> str:
        """返回实际下载使用的 Google Drive 文件 ID。"""
        return str(
            self.shortcut_target_id or self.source_file_id or ""
        ).strip()


def build_metadata_target(
    tree_file: TreeFile,
    root_path: Any,
    extensions: FrozenSet[str],
) -> Optional[MetadataTarget]:
    """
    把一个树文件映射为元数据下载目标。

    :param tree_file: 目录树文件节点
    :param root_path: 目录树根路径
    :param extensions: 元数据后缀集合
    :return: 目标；不匹配或路径非法时返回 None
    """
    if not is_metadata_name(tree_file.name or tree_file.path, extensions):
        return None
    relative = strip_root_path(tree_file.path, root_path)
    if not relative or not is_safe_rel_path(relative):
        return None
    # 保留原后缀；超长段按与 .strm 相同的规则截断，保证可落盘
    rel_path = shorten_rel_path(relative)
    if not rel_path or not is_safe_rel_path(rel_path):
        return None
    return MetadataTarget(
        rel_path=rel_path,
        source_file_id=str(tree_file.file_id or "").strip(),
        source_path=str(tree_file.path or ""),
        size=int(tree_file.size or 0),
        modified_time=float(tree_file.modified_time or 0.0),
        shortcut_target_id=str(tree_file.shortcut_target_id or "").strip(),
    )


def build_metadata_targets(
    files: Iterable[TreeFile],
    root_path: Any,
    extensions: FrozenSet[str],
    *,
    scopes: Iterable[str] = (),
) -> Dict[str, MetadataTarget]:
    """
    构建 rel_path → 元数据目标 的映射。

    :param files: 目录树文件节点
    :param root_path: 目录树根路径
    :param extensions: 元数据后缀集合
    :param scopes: 生效目录前缀；节点完整源路径未命中时跳过
    :return: 以相对路径为键的目标字典（同名冲突时后者覆盖）
    """
    targets: Dict[str, MetadataTarget] = {}
    for tree_file in files:
        if not matches_path_prefix(tree_file.path, scopes):
            continue
        target = build_metadata_target(tree_file, root_path, extensions)
        if target is not None:
            targets[target.rel_path] = target
    return targets
