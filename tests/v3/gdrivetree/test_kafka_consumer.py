"""Kafka 消费者运行时纯逻辑与适配器单测。"""

from __future__ import annotations

import json
import time
import types

from _plugin_loader import load_module

kafka = load_module("kafka_consumer")

normalize_settings = kafka.normalize_settings
parse_notification = kafka.parse_notification
notification_key = kafka.notification_key
NotificationFilter = kafka.NotificationFilter
ConsumerRuntime = kafka.ConsumerRuntime
build_consumer = kafka.build_consumer


def _settings(**overrides):
    raw = {
        "kafka_enabled": True,
        "kafka_brokers": "kafka1:9092, kafka2:9092",
        "kafka_topic": "gdrive-changes",
        "kafka_group_id": "gdrivetree",
        "kafka_client_id": "gdrivetree",
        "kafka_debounce_ms": 100,
        "kafka_poll_timeout_ms": 100,
    }
    raw.update(overrides)
    return normalize_settings(raw)


def _notification(**overrides):
    data = {
        "provider": "google-drive",
        "channel_token": "",
        "channel_id": "35207f16fa094c6ebf950bc0cc025dea",
        "resource_id": "r1",
        "resource_uri": (
            "https://www.googleapis.com/drive/v3/changes"
            "?alt=json&pageToken=26089&supportsAllDrives=true"
        ),
        "resource_state": "change",
        "message_number": 1277920,
        "channel_expiration": "Sat, 12 Dec 2026 02:37:23 GMT",
        "received_at": "2026-12-11T02:58:42Z",
    }
    data.update(overrides)
    return data


def test_normalize_settings() -> None:
    """broker/topic 拆分、默认值与 clamp。"""
    settings = _settings(kafka_expiration=None)
    assert settings.brokers == ("kafka1:9092", "kafka2:9092")
    assert settings.topic == "gdrive-changes"
    assert settings.ready is True
    assert settings.validation_error() == ""

    clamped = normalize_settings({
        "kafka_enabled": True,
        "kafka_brokers": "kafka:9092",
        "kafka_topic": "t",
        "kafka_debounce_ms": 99999,
        "kafka_max_changes": 1,
    })
    assert clamped.debounce_ms == 5000
    assert clamped.max_changes == 100


def test_validation_errors() -> None:
    """缺少 broker/topic 或 SASL 凭据时给出可读错误。"""
    assert "broker" in normalize_settings({"kafka_enabled": True}).validation_error()
    assert "topic" in normalize_settings({
        "kafka_enabled": True,
        "kafka_brokers": "k:9092",
    }).validation_error()
    assert "SASL" in normalize_settings({
        "kafka_enabled": True,
        "kafka_brokers": "k:9092",
        "kafka_topic": "t",
        "kafka_security_protocol": "SASL_SSL",
    }).validation_error()


def test_parse_notification_sample() -> None:
    """真实消息样例可解析。"""
    parsed = parse_notification(json.dumps(_notification()).encode("utf-8"))
    assert parsed is not None
    assert parsed["channel_id"] == "35207f16fa094c6ebf950bc0cc025dea"
    assert parsed["message_number"] == 1277920
    assert "pageToken=26089" in parsed["resource_uri"]


def test_parse_notification_invalid() -> None:
    """非法 JSON 或缺少必需字段返回 None。"""
    assert parse_notification(b"not json") is None
    assert parse_notification({}) is None
    assert parse_notification({"provider": "google-drive"}) is None


def test_notification_key() -> None:
    """幂等键包含渠道与消息号。"""
    parsed = parse_notification(_notification())
    assert notification_key(parsed) == (
        "35207f16fa094c6ebf950bc0cc025dea:1277920"
    )


def test_filter_accepts_change_and_skips_sync() -> None:
    """sync 不触发；匹配 channel_id 的 change 触发一次。"""
    traffic = NotificationFilter(lambda: ["cid-1"])
    change = parse_notification(_notification(channel_id="cid-1"))
    assert traffic.accept(change) == (True, "change")
    assert traffic.accept(change) == (False, "duplicate")
    sync = parse_notification(
        _notification(channel_id="cid-1", resource_state="sync")
    )
    assert traffic.accept(sync) == (False, "sync")


def test_filter_rejects_other_channel_and_provider() -> None:
    """非本渠道/非 Google Drive 消息不触发。"""
    traffic = NotificationFilter(lambda: ["cid-1"])
    other = parse_notification(_notification(channel_id="cid-2"))
    assert traffic.accept(other) == (False, "channel")
    foreign = parse_notification(_notification(provider="other"))
    assert traffic.accept(foreign) == (False, "provider")


def test_filter_accepts_matching_token_when_channel_unknown() -> None:
    """Token 匹配时可接受未知 channel_id。"""
    traffic = NotificationFilter(lambda: [], lambda: "gdrivetree:main")
    parsed = parse_notification(
        _notification(channel_id="manual", channel_token="gdrivetree:main")
    )
    assert traffic.accept(parsed) == (True, "change")


class _FakeRecord:
    def __init__(self, value: bytes) -> None:
        self.value = value
        self.key = b"k"
        self.topic = "t"
        self.partition = 0
        self.offset = 1


def test_confluent_adapter_configures_consumer() -> None:
    """confluent 适配器配置自动提交关闭与 poll 上限。"""
    captured = {}

    class FakeConsumer:
        def __init__(self, conf):
            captured.update(conf)
            self._messages = []

        def subscribe(self, topics):
            captured["topics"] = topics

        def poll(self, timeout):
            return None

        def commit(self, asynchronous=False):
            captured["commit"] = asynchronous

        def close(self):
            captured["closed"] = True

    module = types.SimpleNamespace(Consumer=FakeConsumer)
    adapter = kafka._ConfluentAdapter(_settings(), module)
    assert captured["enable.auto.commit"] is False
    assert captured["max.poll.interval.ms"] == 600000
    assert captured["topics"] == ["gdrive-changes"]
    adapter.commit()
    assert captured["commit"] is False
    adapter.close()
    assert captured["closed"] is True


def test_kafka_python_adapter_poll() -> None:
    """kafka-python poll 结果翻转为单条消息。"""
    captured = {}

    class FakeConsumer:
        def __init__(self, topic, **kwargs):
            captured.update(kwargs)
            captured["topic"] = topic

        def poll(self, timeout_ms=0, max_records=1):
            return {("t", 0): [_FakeRecord(json.dumps(_notification()).encode())]}

        def commit(self):
            captured["committed"] = True

        def close(self):
            captured["closed"] = True

    module = types.SimpleNamespace(KafkaConsumer=FakeConsumer)
    adapter = kafka._KafkaPythonAdapter(_settings(), module)
    message = adapter.poll(0.1)
    assert message["error"] is None
    assert message["offset"] == 1
    assert captured["enable_auto_commit"] is False
    assert captured["max_poll_interval_ms"] == 600000


def test_build_consumer_prefers_confluent(monkeypatch) -> None:
    """confluent 可用时优先使用。"""
    marker = object()
    monkeypatch.setattr(kafka, "_import_confluent", lambda: marker)
    monkeypatch.setattr(kafka, "_import_kafka_python", lambda: None)
    adapters = []
    monkeypatch.setattr(
        kafka, "_ConfluentAdapter",
        lambda settings, module: adapters.append(module) or object(),
    )
    _, backend = build_consumer(_settings())
    assert backend == "confluent_kafka"
    assert adapters == [marker]


def test_build_consumer_falls_back(monkeypatch) -> None:
    """confluent 缺失时回退 kafka-python。"""
    def _missing():
        raise ImportError("no confluent")

    marker = object()
    monkeypatch.setattr(kafka, "_import_confluent", _missing)
    monkeypatch.setattr(kafka, "_import_kafka_python", lambda: marker)
    adapters = []
    monkeypatch.setattr(
        kafka, "_KafkaPythonAdapter",
        lambda settings, module: adapters.append(module) or object(),
    )
    _, backend = build_consumer(_settings())
    assert backend == "kafka-python"
    assert adapters == [marker]


def test_build_consumer_reports_missing_dependency(monkeypatch) -> None:
    """两个后端都缺失时报可读错误。"""
    def _missing():
        raise ImportError("missing")

    monkeypatch.setattr(kafka, "_import_confluent", _missing)
    monkeypatch.setattr(kafka, "_import_kafka_python", _missing)
    try:
        build_consumer(_settings())
    except kafka.KafkaConsumerError as err:
        assert "confluent-kafka" in str(err)
    else:  # pragma: no cover
        raise AssertionError("expected KafkaConsumerError")


class _ScriptedAdapter:
    """按脚本返回消息并记录提交。"""

    def __init__(self, messages):
        self.messages = list(messages)
        self.commits = 0
        self.closed = False

    def poll(self, timeout):
        if self.messages:
            return self.messages.pop(0)
        return None

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_runtime_processes_change_and_commits(monkeypatch) -> None:
    """变更消息触发回调并提交 offset；sync 被跳过。"""
    change = {
        "value": json.dumps(_notification(channel_id="cid-1")).encode(),
        "error": None,
    }
    sync = {
        "value": json.dumps(
            _notification(channel_id="cid-1", resource_state="sync")
        ).encode(),
        "error": None,
    }
    adapter = _ScriptedAdapter([change, sync])
    monkeypatch.setattr(kafka, "build_consumer", lambda settings: (adapter, "fake"))
    calls = []
    runtime = ConsumerRuntime(
        _settings(),
        lambda notification: calls.append(notification) or True,
        channel_ids_provider=lambda: ["cid-1"],
    )
    runtime.start()
    assert _wait_until(lambda: calls)
    runtime.stop(timeout=2)
    assert len(calls) == 1
    assert calls[0]["message_number"] == 1277920
    assert adapter.commits >= 1
    assert adapter.closed is True


def test_runtime_does_not_commit_on_failure(monkeypatch) -> None:
    """回调失败时不提交 offset，便于重试。"""
    change = {
        "value": json.dumps(_notification(channel_id="cid-1")).encode(),
        "error": None,
    }
    adapter = _ScriptedAdapter([change])
    monkeypatch.setattr(kafka, "build_consumer", lambda settings: (adapter, "fake"))
    runtime = ConsumerRuntime(
        _settings(),
        lambda notification: False,
        channel_ids_provider=lambda: ["cid-1"],
    )
    runtime.start()
    assert _wait_until(lambda: adapter.commits == 0 and not adapter.messages)
    time.sleep(0.05)
    runtime.stop(timeout=2)
    assert adapter.commits == 0


def test_runtime_inherits_contextvars(monkeypatch) -> None:
    """后台线程继承调用方的 ContextVar（宿主插件日志等级绑定）。"""
    change = {
        "value": json.dumps(_notification(channel_id="cid-1")).encode(),
        "error": None,
    }
    adapter = _ScriptedAdapter([change])
    monkeypatch.setattr(kafka, "build_consumer", lambda settings: (adapter, "fake"))
    level_var = kafka.contextvars.ContextVar("test_plugin_level", default="none")
    seen = []
    runtime = ConsumerRuntime(
        _settings(),
        lambda notification: seen.append(level_var.get()) or True,
        channel_ids_provider=lambda: ["cid-1"],
    )
    level_var.set("DEBUG")
    runtime.start()
    assert _wait_until(lambda: seen)
    runtime.stop(timeout=2)
    assert seen == ["DEBUG"]
