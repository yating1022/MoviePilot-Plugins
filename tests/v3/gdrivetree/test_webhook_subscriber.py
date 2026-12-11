"""webhook_subscriber 纯逻辑单测（无网络、无宿主）。"""

from __future__ import annotations

import json

from _plugin_loader import load_module

webhook = load_module("webhook_subscriber")

normalize_settings = webhook.normalize_settings
url_problem = webhook.url_problem
config_fingerprint = webhook.config_fingerprint
new_channel_id = webhook.new_channel_id
parse_state = webhook.parse_state
empty_state = webhook.empty_state
has_channel = webhook.has_channel
is_due = webhook.is_due
remaining_seconds = webhook.remaining_seconds
build_watch_body = webhook.build_watch_body
build_state = webhook.build_state
merge_error = webhook.merge_error
state_summary = webhook.state_summary


def _base_config() -> dict:
    return {
        "webhook_enabled": True,
        "webhook_url": "https://relay.example.com/webhooks/gdrive",
        "webhook_token": "gdrivetree:main",
        "webhook_expiration_hours": 24,
        "webhook_renew_before_minutes": 60,
        "webhook_check_interval_minutes": 5,
    }


def test_normalize_defaults_and_clamps() -> None:
    """缺省值稳定，越界值被夹紧。"""
    settings = normalize_settings({})
    assert settings.enabled is False
    assert settings.url == ""
    assert settings.expiration_seconds == 24 * 3600
    assert settings.renew_before_seconds == 60 * 60
    assert settings.check_interval_seconds == 5 * 60

    clamped = normalize_settings({
        "webhook_expiration_hours": 999,
        "webhook_renew_before_minutes": 5000,
        "webhook_check_interval_minutes": 0,
    })
    assert clamped.expiration_seconds == 168 * 3600
    assert clamped.renew_before_seconds == 1440 * 60
    assert clamped.check_interval_seconds == 60


def test_normalize_token_is_trimmed_and_limited() -> None:
    """Token 去空白并限制长度。"""
    settings = normalize_settings({
        "webhook_token": "  " + "x" * 300 + "  ",
    })
    assert len(settings.token) == 256
    assert settings.token == "x" * 256


def test_url_problem() -> None:
    """只接受非空 HTTPS。"""
    assert url_problem("") == "未配置中转站 Webhook URL"
    assert "https://" in url_problem("http://relay.example.com/hook")
    assert url_problem("https://relay.example.com/hook") == ""


def test_fingerprint_changes_with_routing_config() -> None:
    """URL 或 Token 变化会改变指纹。"""
    base = normalize_settings(_base_config())
    other_url = normalize_settings({**_base_config(), "webhook_url": "https://b/hook"})
    other_token = normalize_settings({**_base_config(), "webhook_token": "gdrivetree:b"})
    assert config_fingerprint(base) != config_fingerprint(other_url)
    assert config_fingerprint(base) != config_fingerprint(other_token)
    assert config_fingerprint(base) == config_fingerprint(
        normalize_settings(_base_config())
    )


def test_channel_id_is_hex_and_short() -> None:
    """渠道 ID 满足 Google 的 64 字符限制。"""
    channel_id = new_channel_id()
    assert len(channel_id) == 32
    int(channel_id, 16)


def test_parse_state_defaults_and_values() -> None:
    """状态解析补齐字段并忽略脏值。"""
    assert parse_state(None) == empty_state()
    state = parse_state({
        "channel_id": "c1",
        "resource_id": "r1",
        "expiration_ms": "123",
        "page_token": "t1",
    })
    assert state["channel_id"] == "c1"
    assert state["resource_id"] == "r1"
    assert state["expiration_ms"] == 123
    assert state["page_token"] == "t1"


def test_is_due_windows() -> None:
    """无渠道、临期、过期都需要续期。"""
    now = 1_000_000
    state = {
        **empty_state(),
        "channel_id": "c1",
        "resource_id": "r1",
        "expiration_ms": now + 3600_000,
    }
    assert is_due(empty_state(), now, 60_000) is True
    assert is_due(state, now, 60_000) is False
    assert is_due(state, now + 3_570_000, 60_000) is True
    assert is_due(state, now + 3_600_000, 60_000) is True
    assert remaining_seconds(state, now) == 3600


def test_build_watch_body() -> None:
    """请求体包含地址、Token 与过期时间。"""
    settings = normalize_settings(_base_config())
    body = build_watch_body(settings, "channel-1", now_ms=1_000_000)
    assert body["id"] == "channel-1"
    assert body["type"] == "web_hook"
    assert body["address"] == settings.url
    assert body["token"] == settings.token
    assert body["expiration"] == 1_000_000 + settings.expiration_seconds * 1000


def test_build_state_from_watch_response() -> None:
    """响应字段映射到持久化状态。"""
    state = build_state(
        {
            "id": "c1",
            "resourceId": "r1",
            "resourceUri": "https://www.googleapis.com/drive/v3/changes",
            "expiration": "1765584000000",
        },
        page_token="cursor-1",
        fingerprint="fp-1",
        now_ms=1_000_000,
        fallback_expiration_ms=9_999_999,
    )
    assert state["channel_id"] == "c1"
    assert state["resource_id"] == "r1"
    assert state["expiration_ms"] == 1765584000000
    assert state["page_token"] == "cursor-1"
    assert state["config_fingerprint"] == "fp-1"
    assert state["last_error"] == ""


def test_build_state_uses_fallback_expiration() -> None:
    """响应缺少 expiration 时使用本地兜底。"""
    state = build_state(
        {"id": "c1", "resourceId": "r1"},
        page_token="t",
        fingerprint="fp",
        now_ms=1_000_000,
        fallback_expiration_ms=7_000_000,
    )
    assert state["expiration_ms"] == 7_000_000


def test_merge_error_preserves_channel() -> None:
    """记录错误不会丢失渠道信息。"""
    state = build_state(
        {"id": "c1", "resourceId": "r1", "expiration": "9"},
        page_token="t",
        fingerprint="fp",
        now_ms=1_000_000,
    )
    merged = merge_error(state, ValueError("boom"), 2_000_000)
    assert merged["channel_id"] == "c1"
    assert merged["last_error"] == "boom"
    assert merged["last_attempt_at"]


def test_state_summary_hides_secrets() -> None:
    """摘要不包含 Token 与 pageToken 明文。"""
    state = build_state(
        {"id": "c1", "resourceId": "r1", "expiration": "9000000"},
        page_token="secret-cursor",
        fingerprint="fp",
        now_ms=1_000_000,
    )
    summary = state_summary(state, 1_000_000)
    serialized = json.dumps(summary)
    assert "secret-cursor" not in serialized
    assert summary["page_token_present"] is True
    assert summary["has_channel"] is True
    assert summary["remaining_seconds"] == 8000
