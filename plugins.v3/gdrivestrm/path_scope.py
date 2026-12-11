"""按完整源路径段匹配的目录范围前缀。

本模块不依赖 MoviePilot 宿主，供「生效目录过滤」与「通知源路径前缀」共用，
保证两处语义完全一致。前缀语义：

- 支持字符串或序列；逗号、分号、换行分隔多项；
- 反斜杠统一为正斜杠，补前导斜杠，压缩重复斜杠，去掉尾斜杠并去重；
- 单独一个 ``/`` 或空配置等价于「全部生效」；
- 按完整路径段匹配，``/媒体库/动漫`` 命中 ``/媒体库/动漫/X``，
  但不会误命中 ``/媒体库/动漫2/X``。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, List, Tuple

PREFIX_SPLIT = re.compile(r"[,;\n\r]+")


def parse_path_prefixes(raw: Any) -> Tuple[str, ...]:
    """
    解析路径前缀白名单。

    :param raw: 用户配置的原始字符串或序列
    :return: 规整后的前缀元组；空配置返回空元组（表示不做限制）
    """
    if raw is None:
        return ()
    if isinstance(raw, (list, tuple, set, frozenset)):
        parts: Iterable[str] = (str(item) for item in raw)
    else:
        parts = PREFIX_SPLIT.split(str(raw))
    prefixes: List[str] = []
    for part in parts:
        text = str(part or "").strip().replace("\\", "/")
        if not text:
            continue
        if not text.startswith("/"):
            text = "/" + text
        while "//" in text:
            text = text.replace("//", "/")
        text = text.rstrip("/")
        if not text:
            # 单独一个 "/" 视为「所有路径」，与空配置等价
            continue
        if text not in prefixes:
            prefixes.append(text)
    return tuple(prefixes)


def matches_path_prefix(path: str, prefixes: Iterable[str]) -> bool:
    """
    判断源路径是否落在任一前缀下。

    按完整路径段匹配：``/媒体库/动漫`` 命中 ``/媒体库/动漫/X`` 与
    ``/媒体库/动漫``，但不会误命中 ``/媒体库/动漫2/X``。

    :param path: 目录树中的源路径
    :param prefixes: ``parse_path_prefixes`` 的结果
    :return: 无前缀配置时恒为 True；否则命中任一前缀为 True
    """
    wanted = tuple(prefixes or ())
    if not wanted:
        return True
    target = str(path or "").strip().replace("\\", "/")
    if not target:
        return False
    if not target.startswith("/"):
        target = "/" + target
    while "//" in target:
        target = target.replace("//", "/")
    for prefix in wanted:
        if target == prefix or target.startswith(prefix + "/"):
            return True
    return False
