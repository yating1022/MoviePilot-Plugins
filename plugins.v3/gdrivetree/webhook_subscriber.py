"""Google Drive ``changes.watch`` 订阅的纯逻辑。

本模块不依赖 MoviePilot 宿主，也不发起网络请求：只负责配置归一化、
渠道 ID、状态序列化、到期判断与 API 摘要，便于单测与宿主解耦。
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict

DEFAULT_EXPIRATION_HOURS = 24
DEFAULT_RENEW_BEFORE_MINUTES = 60
DEFAULT_CHECK_INTERVAL_MINUTES = 5
MAX_TOKEN_LEN = 256
MAX_ERROR_LEN = 500

STATE_KEY = "webhook_state"

STATE_FIELDS = (
    "channel_id",
    "previous_channel_id",
    "resource_id",
    "resource_uri",
    "expiration_ms",
    "page_token",
    "config_fingerprint",
    "created_at",
    "renewed_at",
    "last_attempt_at",
    "last_error",
)


@dataclass(frozen=True, slots=True)
class WebhookSettings:
    """归一化后的 webhook 配置。"""

    enabled: bool
    url: str
    token: str
    expiration_seconds: int
    renew_before_seconds: int
    check_interval_seconds: int


def _clamp_int(value: Any, low: int, high: int, default: int) -> int:
    """把配置值转成整数并夹在区间内。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _to_int(value: Any, default: int = 0) -> int:
    """宽松地读取整数。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _format_ms(value: int) -> str:
    """把毫秒时间戳格式化为本地时间文本。"""
    if not value:
        return ""
    try:
        return datetime.fromtimestamp(value / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


def normalize_settings(raw: Dict[str, Any]) -> WebhookSettings:
    """
    归一化 webhook 配置。

    :param raw: 插件配置字典
    :return: 稳定类型的配置
    """
    enabled = bool(raw.get("webhook_enabled"))
    url = str(raw.get("webhook_url") or "").strip()
    token = str(raw.get("webhook_token") or "").strip()[:MAX_TOKEN_LEN]
    hours = _clamp_int(
        raw.get("webhook_expiration_hours"),
        1,
        168,
        DEFAULT_EXPIRATION_HOURS,
    )
    renew_minutes = _clamp_int(
        raw.get("webhook_renew_before_minutes"),
        5,
        1440,
        DEFAULT_RENEW_BEFORE_MINUTES,
    )
    check_minutes = _clamp_int(
        raw.get("webhook_check_interval_minutes"),
        1,
        60,
        DEFAULT_CHECK_INTERVAL_MINUTES,
    )
    expiration_seconds = hours * 3600
    # 提前续期时间不得超过有效期的一半，避免创建即续期。
    renew_before_seconds = min(
        renew_minutes * 60,
        max(60, expiration_seconds // 2),
    )
    return WebhookSettings(
        enabled=enabled,
        url=url,
        token=token,
        expiration_seconds=expiration_seconds,
        renew_before_seconds=renew_before_seconds,
        check_interval_seconds=check_minutes * 60,
    )


def url_problem(url: str) -> str:
    """
    校验中转站 URL。

    :param url: 中转站地址
    :return: 错误文本；合法时为空字符串
    """
    if not url:
        return "未配置中转站 Webhook URL"
    if not url.lower().startswith("https://"):
        return "中转站 Webhook URL 必须是 https://"
    if len(url) > 2048:
        return "中转站 Webhook URL 过长"
    return ""


def config_fingerprint(settings: WebhookSettings) -> str:
    """计算用于判断配置变化的短指纹。

    当前订阅为用户级（覆盖 My Drive 与可访问共享盘），
    因此路由配置只包含 URL 与 Token。
    """
    raw = "\n".join([settings.url, settings.token])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def new_channel_id() -> str:
    """生成满足 Google 长度限制的渠道 ID。"""
    return uuid.uuid4().hex


def empty_state() -> Dict[str, Any]:
    """返回空的状态字典。"""
    return {
        "channel_id": "",
        "previous_channel_id": "",
        "resource_id": "",
        "resource_uri": "",
        "expiration_ms": 0,
        "page_token": "",
        "config_fingerprint": "",
        "created_at": "",
        "renewed_at": "",
        "last_attempt_at": "",
        "last_error": "",
    }


def parse_state(raw: Any) -> Dict[str, Any]:
    """
    把插件数据中的原始值归一化为状态字典。

    :param raw: ``get_data`` 返回值
    :return: 带默认值的状态字典
    """
    state = empty_state()
    if not isinstance(raw, dict):
        return state
    for key in STATE_FIELDS:
        value = raw.get(key)
        if key == "expiration_ms":
            state[key] = max(0, _to_int(value, 0))
        else:
            state[key] = str(value or "")
    return state


def has_channel(state: Dict[str, Any]) -> bool:
    """判断状态中是否存在可用的渠道。"""
    return bool(
        state.get("channel_id")
        and state.get("resource_id")
        and _to_int(state.get("expiration_ms"), 0) > 0
    )


def is_due(state: Dict[str, Any], now_ms: int, renew_before_ms: int) -> bool:
    """
    判断是否需要创建或续期渠道。

    :param state: 当前状态
    :param now_ms: 当前毫秒时间戳
    :param renew_before_ms: 提前续期窗口
    :return: True 需要订阅/续期
    """
    if not has_channel(state):
        return True
    expiration = _to_int(state.get("expiration_ms"), 0)
    return expiration - now_ms <= max(0, renew_before_ms)


def remaining_seconds(state: Dict[str, Any], now_ms: int) -> int:
    """返回渠道剩余秒数。"""
    expiration = _to_int(state.get("expiration_ms"), 0)
    return max(0, (expiration - now_ms) // 1000)


def build_watch_body(
    settings: WebhookSettings,
    channel_id: str,
    now_ms: int,
) -> Dict[str, Any]:
    """
    构建 ``changes.watch`` 请求体。

    :param settings: webhook 配置
    :param channel_id: 新渠道 ID
    :param now_ms: 当前毫秒时间戳
    :return: Channel 字典
    """
    body: Dict[str, Any] = {
        "id": channel_id,
        "type": "web_hook",
        "address": settings.url,
    }
    if settings.token:
        body["token"] = settings.token
    if settings.expiration_seconds > 0:
        body["expiration"] = now_ms + settings.expiration_seconds * 1000
    return body


def build_state(
    watch: Dict[str, Any],
    *,
    page_token: str,
    fingerprint: str,
    now_ms: int,
    fallback_expiration_ms: int = 0,
    created_at: str = "",
    previous_channel_id: str = "",
) -> Dict[str, Any]:
    """
    把 ``changes.watch`` 响应转换为持久化状态。

    :param watch: Google 响应
    :param page_token: 首次获取的变更游标
    :param fingerprint: 配置指纹
    :param now_ms: 当前毫秒时间戳
    :param fallback_expiration_ms: 响应缺少 expiration 时的兜底
    :param created_at: 首次订阅时间；续期时保留原值
    :param previous_channel_id: 续期前的旧渠道 ID，供重叠期消息路由
    :return: 状态字典
    """
    expiration = _to_int(watch.get("expiration"), 0)
    if expiration <= 0:
        expiration = max(0, int(fallback_expiration_ms or 0))
    now_text = _format_ms(now_ms)
    return {
        "channel_id": str(watch.get("id") or ""),
        "previous_channel_id": str(previous_channel_id or ""),
        "resource_id": str(watch.get("resourceId") or ""),
        "resource_uri": str(watch.get("resourceUri") or ""),
        "expiration_ms": expiration,
        "page_token": str(page_token or ""),
        "config_fingerprint": str(fingerprint or ""),
        "created_at": str(created_at or now_text),
        "renewed_at": now_text,
        "last_attempt_at": now_text,
        "last_error": "",
    }


def merge_error(
    state: Dict[str, Any],
    error: Any,
    now_ms: int,
) -> Dict[str, Any]:
    """
    在不破坏渠道信息的前提下记录最近错误。

    :param state: 当前状态
    :param error: 异常或错误文本
    :param now_ms: 当前毫秒时间戳
    :return: 新状态字典
    """
    merged = dict(state)
    text = str(error or "").strip() or "未知错误"
    merged["last_error"] = text[:MAX_ERROR_LEN]
    merged["last_attempt_at"] = _format_ms(now_ms)
    return merged


def state_summary(state: Dict[str, Any], now_ms: int) -> Dict[str, Any]:
    """
    生成供 API 展示的摘要；不暴露 Token 与 pageToken 明文。

    :param state: 当前状态
    :param now_ms: 当前毫秒时间戳
    :return: 可 JSON 序列化的摘要
    """
    expiration = _to_int(state.get("expiration_ms"), 0)
    return {
        "channel_id": str(state.get("channel_id") or ""),
        "resource_id": str(state.get("resource_id") or ""),
        "resource_uri": str(state.get("resource_uri") or ""),
        "expires_at": _format_ms(expiration),
        "remaining_seconds": remaining_seconds(state, now_ms),
        "page_token_present": bool(state.get("page_token")),
        "created_at": str(state.get("created_at") or ""),
        "renewed_at": str(state.get("renewed_at") or ""),
        "last_attempt_at": str(state.get("last_attempt_at") or ""),
        "last_error": str(state.get("last_error") or ""),
        "has_channel": has_channel(state),
    }
