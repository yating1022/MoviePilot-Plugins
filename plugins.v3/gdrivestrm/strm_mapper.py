"""STRM 路径映射的纯逻辑。

本模块不依赖 MoviePilot 宿主，也不读写文件系统，便于单独测试。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, Optional

from .path_scope import matches_path_prefix

DEFAULT_URL_TEMPLATE = (
    "https://www.googleapis.com/drive/v3/files/"
    "{fileId}?alt=media&supportsAllDrives=true"
)
URL_PLACEHOLDER = "{fileId}"

# STRM 内容模式：Google Drive 直链，或本地挂载路径
CONTENT_MODE_URL = "url"
CONTENT_MODE_PATH = "path"
DEFAULT_CONTENT_MODE = CONTENT_MODE_URL
DEFAULT_PATH_PREFIX = ""

DEFAULT_VIDEO_EXTENSIONS = (
    "mkv mp4 avi ts m2ts mts iso rmvb wmv mov flv webm mpg mpeg m4v vob "
    "3gp f4v asf divx ogm ogv tp trp m2v mxf"
)
# 永远不会作为视频源处理的扩展名（避免 strm 套 strm）
_NEVER_EXTENSIONS = frozenset({"strm"})
_SPLIT = re.compile(r"[,;\s]+")

# ext4/xfs 等主流文件系统的单个文件名上限是 255 字节（UTF-8 计）。
# 预算再留 19 字节余量，便于后续在文件名上追加临时后缀或适配平台差异。
MAX_SEGMENT_BYTES = 255
SEGMENT_BUDGET_BYTES = 236
_SHORTEN_HASH_LENGTH = 8
# 截断时额外保留的原名结尾字节数，留住发布组/集数这类尾部标记
_SHORTEN_TAIL_BYTES = 32


@dataclass(frozen=True, slots=True)
class TreeFile:
    """目录树中的一个文件节点。"""

    file_id: str
    name: str
    path: str
    size: int = 0
    modified_time: float = 0.0
    shortcut_target_id: str = ""


@dataclass(frozen=True, slots=True)
class StrmTarget:
    """一个待写出的 STRM 目标。

    ``url`` 保存最终写入 ``.strm`` 的内容：URL 模式下是 Drive 直链，
    路径模式下是本地挂载路径；字段名沿用 ``url`` 以兼容数据库列。
    """

    rel_path: str
    source_file_id: str
    source_path: str
    url: str
    size: int = 0
    modified_time: float = 0.0


def normalize_root_path(value: Any) -> str:
    """
    把根路径归一化为以 ``/`` 开头和结尾的 POSIX 路径。

    :param value: 用户配置或 tree_meta 中的根路径
    :return: 例如 ``/``、``/GDrive/``
    """
    text = str(value or "/").strip().replace("\\", "/")
    if not text:
        text = "/"
    if not text.startswith("/"):
        text = "/" + text
    while "//" in text:
        text = text.replace("//", "/")
    if not text.endswith("/"):
        text += "/"
    return text


def parse_extensions(raw: Any) -> FrozenSet[str]:
    """
    解析后缀白名单。

    :param raw: 逗号/分号/空白分隔的字符串，或字符串序列
    :return: 小写、不带前导点的后缀集合
    """
    if raw is None:
        return frozenset(DEFAULT_VIDEO_EXTENSIONS.split())
    if isinstance(raw, (list, tuple, set, frozenset)):
        parts: Iterable[str] = (str(item) for item in raw)
    else:
        parts = _SPLIT.split(str(raw))
    extensions = set()
    for part in parts:
        text = str(part or "").strip().lower().lstrip(".")
        if text and text not in _NEVER_EXTENSIONS:
            extensions.add(text)
    return frozenset(extensions) or frozenset(
        DEFAULT_VIDEO_EXTENSIONS.split()
    )


def extension_of(name: Any) -> Optional[str]:
    """
    取文件名最后一个点之后的小写后缀。

    :param name: 文件名或路径
    :return: 后缀（不含点）；没有后缀时返回 None
    """
    text = str(name or "").strip().rstrip("/")
    base = text.rsplit("/", 1)[-1]
    if "." not in base:
        return None
    suffix = base.rsplit(".", 1)[-1].strip().lower()
    return suffix or None


def is_video_name(name: Any, extensions: FrozenSet[str]) -> bool:
    """
    判断文件名是否命中视频后缀白名单。

    :param name: 文件名或路径
    :param extensions: 已归一化的后缀集合
    :return: 命中返回 True
    """
    suffix = extension_of(name)
    return bool(suffix and suffix in extensions)


def is_safe_rel_path(value: Any) -> bool:
    """
    判断相对路径是否可以安全地拼接到输出根下。

    :param value: POSIX 风格相对路径
    :return: 安全返回 True
    """
    text = str(value or "")
    if not text or "\x00" in text or text.startswith("/"):
        return False
    for segment in text.split("/"):
        if segment in ("", ".", ".."):
            return False
    return True


def strip_root_path(tree_path: Any, root_path: Any) -> Optional[str]:
    """
    去掉目录树根路径前缀，得到相对树路径。

    :param tree_path: 节点在树中的完整路径
    :param root_path: ``tree_meta.root_path``
    :return: 相对路径；根节点或越界路径返回 None
    """
    path = str(tree_path or "").strip()
    if not path:
        return None
    if not path.startswith("/"):
        path = "/" + path
    root = normalize_root_path(root_path)
    root_body = root.rstrip("/")
    if path.rstrip("/") == root_body:
        return None
    if root == "/":
        relative = path.lstrip("/")
    elif path.startswith(root):
        relative = path[len(root):]
    elif path.rstrip("/") + "/" == root:
        return None
    else:
        return None
    relative = relative.strip("/")
    return relative or None


def render_url(template: Any, file_id: Any) -> Optional[str]:
    """
    按模板渲染 STRM 内容。

    :param template: 必须包含 ``{fileId}`` 的模板
    :param file_id: Drive 文件 ID
    :return: URL；模板或 ID 无效时返回 None
    """
    pattern = str(template or "").strip()
    identifier = str(file_id or "").strip()
    if not pattern or not identifier or URL_PLACEHOLDER not in pattern:
        return None
    return pattern.replace(URL_PLACEHOLDER, identifier)


def join_path_prefix(prefix: Any, relative: Any) -> str:
    """
    把路径前缀与相对路径拼成 STRM 内容。

    - 反斜杠统一为 POSIX 斜杠，合并重复斜杠，去掉前缀末尾斜杠；
    - 空前缀（或仅 ``/``）等价于根目录，结果以 ``/`` 开头；
    - 非空前缀原样保留（允许 ``D:/Media`` 这类挂载点），不强制补前导斜杠。

    :param prefix: 用户配置的本地路径前缀
    :param relative: 去掉目录树根后的相对路径，例如 ``A/B/C/a.mkv``
    :return: 拼接后的内容路径
    """
    text = str(prefix or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    text = text.rstrip("/")
    rel = str(relative or "").strip().lstrip("/")
    if not text:
        return "/" + rel
    return f"{text}/{rel}"


def _byte_length(text: str) -> int:
    """按 UTF-8 计算字符串占用的字节数。"""
    return len(text.encode("utf-8"))


def _truncate_to_bytes(text: str, limit: int) -> str:
    """从尾部截断字符串，保证 UTF-8 字节数不超过上限。"""
    if limit <= 0:
        return ""
    if _byte_length(text) <= limit:
        return text
    encoded = text.encode("utf-8")[:limit]
    # 逐字节回退，避免把多字节字符截成非法序列
    while encoded:
        try:
            return encoded.decode("utf-8")
        except UnicodeDecodeError:
            encoded = encoded[:-1]
    return ""


def _tail_to_bytes(text: str, limit: int) -> str:
    """从头部截断字符串，保证尾部 ``limit`` 字节以内。"""
    if limit <= 0 or not text:
        return ""
    if _byte_length(text) <= limit:
        return text
    encoded = text.encode("utf-8")[-limit:]
    # 逐字节丢弃，避免把多字节字符截成非法序列
    while encoded:
        try:
            return encoded.decode("utf-8")
        except UnicodeDecodeError:
            encoded = encoded[1:]
    return ""


def shorten_segment(
    segment: str, limit: int = SEGMENT_BUDGET_BYTES
) -> str:
    """
    把超长的单个路径段截断到字节上限内，保留头、尾与短哈希。

    - 原名已在预算内时原样返回，保证绝大多数文件不受影响；
    - 保留扩展名和结尾 ``_SHORTEN_TAIL_BYTES`` 字节（发布组、集数等），
      便于媒体服务器识别；
    - 截断结果的哈希基于原名，因此同一原名总是得到同一路径，
      重命名/重复同步都不会漂移；
    - 不同原名即使截断后的可读部分相同，也会因哈希不同而互不覆盖。

    :param segment: 单个文件名或目录名（不含 ``/``）
    :param limit: 允许的最大 UTF-8 字节数
    :return: 截断后的名字
    """
    if not segment or _byte_length(segment) <= limit:
        return segment
    suffix = ""
    stem = segment
    index = segment.rfind(".")
    if 0 < index and len(segment) - index <= 16:
        suffix = segment[index:]
        stem = segment[:index]
    digest = hashlib.sha1(segment.encode("utf-8")).hexdigest()[
        :_SHORTEN_HASH_LENGTH
    ]
    marker = f"~{digest}"
    available = limit - _byte_length(marker) - _byte_length(suffix)
    tail = _tail_to_bytes(stem, min(_SHORTEN_TAIL_BYTES, available // 2))
    head = _truncate_to_bytes(stem, max(available - _byte_length(tail), 0))
    return f"{head}{marker}{tail}{suffix}"


def shorten_rel_path(
    relative: str, limit: int = SEGMENT_BUDGET_BYTES
) -> str:
    """
    逐段截断超长相对路径，保证每一段都不超过字节上限。

    :param relative: POSIX 风格相对路径
    :param limit: 单段允许的最大 UTF-8 字节数
    :return: 逐段截断后的相对路径
    """
    if not relative:
        return relative
    return "/".join(
        shorten_segment(segment, limit) for segment in relative.split("/")
    )


def build_target(
    tree_file: TreeFile,
    root_path: Any,
    extensions: FrozenSet[str],
    url_template: str,
    *,
    content_mode: str = DEFAULT_CONTENT_MODE,
    path_prefix: str = DEFAULT_PATH_PREFIX,
) -> Optional[StrmTarget]:
    """
    把一个树文件映射为 STRM 目标。

    :param tree_file: 目录树文件节点
    :param root_path: 目录树根路径
    :param extensions: 视频后缀集合
    :param url_template: URL 模式下的内容模板
    :param content_mode: ``url`` 写直链；``path`` 写本地路径
    :param path_prefix: 路径模式下的本地挂载前缀
    :return: 目标；不匹配、路径非法或内容无法生成时返回 None
    """
    if not is_video_name(tree_file.name or tree_file.path, extensions):
        return None
    relative = strip_root_path(tree_file.path, root_path)
    if not relative or not is_safe_rel_path(relative):
        return None
    strm_path = relative.rsplit(".", 1)[0] + ".strm"
    # 先补 .strm 再截断，保证后缀不会被切掉；源相对路径不截断，
    # 留给内容（本地路径模式）和记录保持与目录树一致。
    strm_path = shorten_rel_path(strm_path)
    if content_mode == CONTENT_MODE_PATH:
        content: Optional[str] = join_path_prefix(path_prefix, relative)
    else:
        identifier = str(
            tree_file.shortcut_target_id or tree_file.file_id or ""
        ).strip()
        content = render_url(url_template, identifier)
    if not content:
        return None
    return StrmTarget(
        rel_path=strm_path,
        source_file_id=str(tree_file.file_id or "").strip(),
        source_path=str(tree_file.path or ""),
        url=content,
        size=int(tree_file.size or 0),
        modified_time=float(tree_file.modified_time or 0.0),
    )


def build_targets(
    files: Iterable[TreeFile],
    root_path: Any,
    extensions: FrozenSet[str],
    url_template: str,
    *,
    content_mode: str = DEFAULT_CONTENT_MODE,
    path_prefix: str = DEFAULT_PATH_PREFIX,
    scopes: Iterable[str] = (),
) -> Dict[str, StrmTarget]:
    """
    构建 rel_path → 目标 的映射。

    :param files: 目录树文件节点
    :param root_path: 目录树根路径
    :param extensions: 视频后缀集合
    :param url_template: URL 模式下的内容模板
    :param content_mode: ``url`` 写直链；``path`` 写本地路径
    :param path_prefix: 路径模式下的本地挂载前缀
    :param scopes: 生效目录前缀；节点完整源路径未命中时跳过
    :return: 以相对 STRM 路径为键的目标字典
    """
    targets: Dict[str, StrmTarget] = {}
    for tree_file in files:
        if not matches_path_prefix(tree_file.path, scopes):
            continue
        target = build_target(
            tree_file,
            root_path,
            extensions,
            url_template,
            content_mode=content_mode,
            path_prefix=path_prefix,
        )
        if target is not None:
            targets[target.rel_path] = target
    return targets
