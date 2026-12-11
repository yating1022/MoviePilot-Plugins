"""Kafka 变更通知消费者（无 MoviePilot 宿主依赖）。

只负责消费中转站消息、过滤本插件的 Google Drive 变更通知、做幂等与
合并触发，并在回调成功后提交 offset。真正的变更拉取由回调实现。

优先使用 ``confluent_kafka``，缺失时回退 ``kafka-python``；两者都缺失时
抛 :class:`KafkaConsumerError`，由宿主侧记录状态并保持其他功能可用。
"""

from __future__ import annotations

import importlib
import contextvars
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

DEFAULT_GROUP_ID = "gdrivetree"
DEFAULT_CLIENT_ID = "gdrivetree"
DEFAULT_DEBOUNCE_MS = 500
DEFAULT_POLL_TIMEOUT_MS = 1000
DEFAULT_MAX_POLL_INTERVAL_MS = 600_000
MAX_DEBOUNCE_MS = 5_000
MAX_POLL_TIMEOUT_MS = 5_000
MAX_EXTRA_CHANNEL_IDS = 20
DEDUPE_TTL_SECONDS = 3_600
DEDUPE_MAX_ENTRIES = 10_000
MAX_ERROR_LEN = 500
SECURITY_PROTOCOLS = {"PLAINTEXT", "SSL", "SASL_PLAINTEXT", "SASL_SSL"}


class KafkaConsumerError(Exception):
    """Kafka 依赖缺失、配置非法或连接失败。"""


def _clamp_int(value: Any, low: int, high: int, default: int) -> int:
    """把配置值转成整数并夹在区间内。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _split_csv(value: Any) -> Tuple[str, ...]:
    """把逗号分隔文本拆成去重元组。"""
    if isinstance(value, (list, tuple)):
        items = [str(item) for item in value]
    else:
        items = str(value or "").split(",")
    result: list[str] = []
    for item in items:
        text = item.strip()
        if text and text not in result:
            result.append(text)
    return tuple(result)


@dataclass(frozen=True, slots=True)
class KafkaSettings:
    """归一化后的 Kafka 消费配置。"""

    enabled: bool
    brokers: Tuple[str, ...]
    topic: str
    group_id: str
    client_id: str
    security_protocol: str
    sasl_mechanism: str
    sasl_username: str
    sasl_password: str
    extra_channel_ids: Tuple[str, ...]
    debounce_ms: int
    poll_timeout_ms: int
    max_changes_pages: int
    max_changes: int

    @property
    def ready(self) -> bool:
        """配置是否足以启动消费者。"""
        return bool(self.enabled and self.brokers and self.topic)

    def validation_error(self) -> str:
        """返回配置错误；可用时为空字符串。"""
        if not self.enabled:
            return ""
        if not self.brokers:
            return "未配置 Kafka broker 地址"
        if not self.topic:
            return "未配置 Kafka topic"
        if self.security_protocol.startswith("SASL"):
            if not self.sasl_mechanism:
                return "SASL 模式缺少 mechanism"
            if not self.sasl_username or not self.sasl_password:
                return "SASL 模式缺少用户名或密码"
        return ""


def normalize_settings(raw: Dict[str, Any]) -> KafkaSettings:
    """
    归一化 Kafka 配置。

    :param raw: 插件配置字典
    :return: 稳定类型的配置
    """
    protocol = str(raw.get("kafka_security_protocol") or "PLAINTEXT").upper()
    if protocol not in SECURITY_PROTOCOLS:
        protocol = "PLAINTEXT"
    extra_ids = _split_csv(raw.get("kafka_extra_channel_ids"))
    return KafkaSettings(
        enabled=bool(raw.get("kafka_enabled")),
        brokers=_split_csv(raw.get("kafka_brokers")),
        topic=str(raw.get("kafka_topic") or "").strip(),
        group_id=str(raw.get("kafka_group_id") or DEFAULT_GROUP_ID).strip()
        or DEFAULT_GROUP_ID,
        client_id=str(raw.get("kafka_client_id") or DEFAULT_CLIENT_ID).strip()
        or DEFAULT_CLIENT_ID,
        security_protocol=protocol,
        sasl_mechanism=str(raw.get("kafka_sasl_mechanism") or "").strip(),
        sasl_username=str(raw.get("kafka_username") or "").strip(),
        sasl_password=str(raw.get("kafka_password") or ""),
        extra_channel_ids=extra_ids[:MAX_EXTRA_CHANNEL_IDS],
        debounce_ms=_clamp_int(
            raw.get("kafka_debounce_ms"),
            100,
            MAX_DEBOUNCE_MS,
            DEFAULT_DEBOUNCE_MS,
        ),
        poll_timeout_ms=_clamp_int(
            raw.get("kafka_poll_timeout_ms"),
            100,
            MAX_POLL_TIMEOUT_MS,
            DEFAULT_POLL_TIMEOUT_MS,
        ),
        max_changes_pages=_clamp_int(
            raw.get("kafka_max_changes_pages"), 1, 200, 20
        ),
        max_changes=_clamp_int(
            raw.get("kafka_max_changes"), 100, 100_000, 20_000
        ),
    )


def parse_notification(value: Any) -> Optional[Dict[str, Any]]:
    """
    解析 Kafka 消息体。

    :param value: 原始消息（bytes/str/dict）
    :return: 归一化通知；非法时返回 None
    """
    data: Any = value
    if isinstance(value, (bytes, bytearray)):
        try:
            data = json.loads(value.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
    elif isinstance(value, str):
        try:
            data = json.loads(value)
        except json.JSONDecodeError:
            return None
    if not isinstance(data, dict):
        return None
    provider = str(data.get("provider") or "").strip()
    state = str(data.get("resource_state") or "").strip()
    channel_id = str(data.get("channel_id") or "").strip()
    if not provider or not state or not channel_id:
        return None
    try:
        number = int(data.get("message_number") or 0)
    except (TypeError, ValueError):
        number = 0
    return {
        "provider": provider,
        "channel_token": str(data.get("channel_token") or ""),
        "channel_id": channel_id,
        "resource_id": str(data.get("resource_id") or ""),
        "resource_uri": str(data.get("resource_uri") or ""),
        "resource_state": state,
        "message_number": number,
        "channel_expiration": str(data.get("channel_expiration") or ""),
        "received_at": str(data.get("received_at") or ""),
        "raw": data,
    }


def notification_key(notification: Dict[str, Any]) -> str:
    """返回幂等键：channel_id + message_number。"""
    return (
        f"{notification.get('channel_id') or ''}:"
        f"{notification.get('message_number') or 0}"
    )


class NotificationFilter:
    """按 provider / resource_state / 渠道归属过滤，并做内存幂等。"""

    def __init__(
        self,
        channel_ids_provider: Callable[[], Iterable[str]],
        token_provider: Optional[Callable[[], str]] = None,
        *,
        ttl_seconds: int = DEDUPE_TTL_SECONDS,
        max_entries: int = DEDUPE_MAX_ENTRIES,
    ) -> None:
        self._channel_ids_provider = channel_ids_provider
        self._token_provider = token_provider or (lambda: "")
        self._ttl_seconds = max(60, int(ttl_seconds))
        self._max_entries = max(100, int(max_entries))
        self._seen: "OrderedDict[str, float]" = OrderedDict()
        self._lock = threading.Lock()

    def accept(self, notification: Dict[str, Any]) -> Tuple[bool, str]:
        """
        判断消息是否应触发同步。

        :param notification: :func:`parse_notification` 的结果
        :return: ``(是否触发, 原因)``
        """
        if notification.get("provider") != "google-drive":
            return False, "provider"
        if notification.get("resource_state") == "sync":
            return False, "sync"
        accepted_ids = {
            str(item) for item in (self._channel_ids_provider() or ()) if item
        }
        token = str(self._token_provider() or "")
        channel_id = str(notification.get("channel_id") or "")
        message_token = str(notification.get("channel_token") or "")
        if channel_id not in accepted_ids and not (
            token and message_token and message_token == token
        ):
            return False, "channel"
        key = notification_key(notification)
        now = time.monotonic()
        with self._lock:
            self._purge(now)
            expiry = self._seen.get(key)
            if expiry is not None and expiry > now:
                return False, "duplicate"
            self._seen[key] = now + self._ttl_seconds
            self._seen.move_to_end(key)
            while len(self._seen) > self._max_entries:
                self._seen.popitem(last=False)
        return True, "change"

    def _purge(self, now: float) -> None:
        """清理过期幂等键。"""
        while self._seen:
            key, expiry = next(iter(self._seen.items()))
            if expiry > now:
                break
            self._seen.popitem(last=False)


class _ConsumerAdapter:
    """统一消费端接口。"""

    def poll(self, timeout: float) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def commit(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


def _import_confluent() -> Any:
    """延迟导入 confluent_kafka，便于测试替换。"""
    return importlib.import_module("confluent_kafka")


def _import_kafka_python() -> Any:
    """延迟导入 kafka-python，便于测试替换。"""
    return importlib.import_module("kafka")


class _ConfluentAdapter(_ConsumerAdapter):
    """confluent-kafka 适配器。"""

    def __init__(self, settings: KafkaSettings, module: Any) -> None:
        conf: Dict[str, Any] = {
            "bootstrap.servers": ",".join(settings.brokers),
            "group.id": settings.group_id,
            "client.id": settings.client_id,
            "enable.auto.commit": False,
            "auto.offset.reset": "earliest",
            "max.poll.interval.ms": DEFAULT_MAX_POLL_INTERVAL_MS,
            "security.protocol": settings.security_protocol,
        }
        if settings.security_protocol.startswith("SASL"):
            conf["sasl.mechanism"] = settings.sasl_mechanism
            conf["sasl.username"] = settings.sasl_username
            conf["sasl.password"] = settings.sasl_password
        self._consumer = module.Consumer(conf)
        self._consumer.subscribe([settings.topic])

    def poll(self, timeout: float) -> Optional[Dict[str, Any]]:
        """返回统一消息字典。"""
        message = self._consumer.poll(max(0.0, float(timeout)))
        if message is None:
            return None
        error = message.error()
        if error is not None:
            return {"error": str(error)}
        return {
            "value": message.value(),
            "key": message.key(),
            "topic": message.topic(),
            "partition": message.partition(),
            "offset": message.offset(),
            "error": None,
        }

    def commit(self) -> None:
        """同步提交 offset。"""
        self._consumer.commit(asynchronous=False)

    def close(self) -> None:
        """关闭消费者。"""
        self._consumer.close()


class _KafkaPythonAdapter(_ConsumerAdapter):
    """kafka-python 适配器。"""

    def __init__(self, settings: KafkaSettings, module: Any) -> None:
        kwargs: Dict[str, Any] = {
            "bootstrap_servers": list(settings.brokers),
            "group_id": settings.group_id,
            "client_id": settings.client_id,
            "enable_auto_commit": False,
            "auto_offset_reset": "earliest",
            "max_poll_interval_ms": DEFAULT_MAX_POLL_INTERVAL_MS,
            "security_protocol": settings.security_protocol,
        }
        if settings.security_protocol.startswith("SASL"):
            kwargs["sasl_mechanism"] = settings.sasl_mechanism
            kwargs["sasl_plain_username"] = settings.sasl_username
            kwargs["sasl_plain_password"] = settings.sasl_password
        self._consumer = module.KafkaConsumer(settings.topic, **kwargs)

    def poll(self, timeout: float) -> Optional[Dict[str, Any]]:
        """把 kafka-python 的 poll 结果翻转为单条消息。"""
        batches = self._consumer.poll(
            timeout_ms=max(0, int(timeout * 1000)),
            max_records=1,
        )
        for _, records in (batches or {}).items():
            for record in records or ():
                return {
                    "value": record.value,
                    "key": record.key,
                    "topic": record.topic,
                    "partition": record.partition,
                    "offset": record.offset,
                    "error": None,
                }
        return None

    def commit(self) -> None:
        """提交 offset。"""
        self._consumer.commit()

    def close(self) -> None:
        """关闭消费者。"""
        self._consumer.close()


def build_consumer(settings: KafkaSettings) -> Tuple[_ConsumerAdapter, str]:
    """
    按可用依赖构建消费者。

    :param settings: Kafka 配置
    :return: ``(适配器, 后端名)``
    :raises KafkaConsumerError: 配置不可用或依赖缺失
    """
    problem = settings.validation_error()
    if problem:
        raise KafkaConsumerError(problem)
    if not settings.ready:
        raise KafkaConsumerError("Kafka 消费未启用或配置不完整")
    try:
        module = _import_confluent()
    except ImportError:
        module = None
    if module is not None:
        return _ConfluentAdapter(settings, module), "confluent_kafka"
    try:
        module = _import_kafka_python()
    except ImportError as err:
        raise KafkaConsumerError(
            "未安装 Kafka 客户端库：请安装 confluent-kafka 或 kafka-python"
        ) from err
    return _KafkaPythonAdapter(settings, module), "kafka-python"


class ConsumerRuntime:
    """后台消费线程：轮询、合并、回调、提交。"""

    def __init__(
        self,
        settings: KafkaSettings,
        on_change: Callable[[Dict[str, Any]], bool],
        *,
        channel_ids_provider: Callable[[], Iterable[str]],
        token_provider: Optional[Callable[[], str]] = None,
        on_status: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.settings = settings
        self._on_change = on_change
        self._on_status = on_status
        self._filter = NotificationFilter(
            channel_ids_provider, token_provider,
        )
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._adapter: Optional[_ConsumerAdapter] = None
        self._status: Dict[str, Any] = {
            "connected": False,
            "backend": "",
            "last_message_at": "",
            "last_trigger_at": "",
            "processed": 0,
            "skipped": 0,
            "last_error": "",
        }
        self._status_lock = threading.Lock()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> bool:
        """启动后台线程；已在运行返回 False。"""
        if self._thread is not None and self._thread.is_alive():
            return False
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=contextvars.copy_context().run,
            args=(self._run,),
            name="GDriveTree-kafka",
            daemon=True,
        )
        self._thread.start()
        return True

    def stop(self, timeout: float = 10.0) -> None:
        """请求停止并等待线程退出。"""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, float(timeout)))
        self._thread = None

    def is_alive(self) -> bool:
        """线程是否仍在运行。"""
        return bool(self._thread is not None and self._thread.is_alive())

    def snapshot(self) -> Dict[str, Any]:
        """返回状态副本。"""
        with self._status_lock:
            return dict(self._status)

    # ------------------------------------------------------------------
    # 线程主体
    # ------------------------------------------------------------------
    def _run(self) -> None:
        """消费循环。"""
        try:
            adapter, backend = build_consumer(self.settings)
        except Exception as err:
            self._set_status(connected=False, last_error=str(err))
            return
        self._adapter = adapter
        self._set_status(connected=True, backend=backend, last_error="")
        pending: Optional[Dict[str, Any]] = None
        backoff = 1.0
        try:
            while not self._stop.is_set():
                try:
                    if pending is None:
                        pending = self._poll_pending()
                        if pending is None:
                            continue
                    if self._stop.is_set():
                        break
                    if self._process(pending):
                        pending = None
                        backoff = 1.0
                    else:
                        self._stop.wait(backoff)
                        backoff = min(60.0, backoff * 2)
                except Exception as err:
                    self._set_status(
                        last_error=f"消费异常：{err}"[:MAX_ERROR_LEN],
                    )
                    self._stop.wait(1.0)
        finally:
            try:
                adapter.close()
            except Exception:
                pass
            self._adapter = None
            self._set_status(connected=False)

    def _poll_pending(self) -> Optional[Dict[str, Any]]:
        """轮询并合并一个变更窗口。"""
        message = self._poll_once()
        if message is None:
            return None
        if message.get("error"):
            self._set_status(last_error=str(message["error"])[:MAX_ERROR_LEN])
            self._stop.wait(1.0)
            return None
        parsed = parse_notification(message.get("value"))
        if parsed is None:
            self._bump("skipped")
            self._commit_safe()
            return None
        accepted, reason = self._filter.accept(parsed)
        if not accepted:
            self._bump("skipped")
            if reason in {"sync", "duplicate", "provider", "channel"}:
                self._commit_safe()
            return None
        self._set_status(last_message_at=_now_text())
        deadline = time.monotonic() + self.settings.debounce_ms / 1000.0
        latest = parsed
        while not self._stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            more = self._poll_once(remaining)
            if more is None:
                break
            if more.get("error"):
                break
            parsed_more = parse_notification(more.get("value"))
            if parsed_more is None:
                continue
            accepted_more, _ = self._filter.accept(parsed_more)
            if accepted_more:
                latest = parsed_more
                deadline = time.monotonic() + self.settings.debounce_ms / 1000.0
        return latest

    def _process(self, notification: Dict[str, Any]) -> bool:
        """调用回调；成功提交 offset。"""
        try:
            ok = bool(self._on_change(notification))
        except Exception as err:
            self._set_status(last_error=str(err)[:MAX_ERROR_LEN])
            return False
        if not ok:
            self._set_status(last_error="增量同步失败，等待重试")
            return False
        self._bump("processed")
        self._set_status(last_trigger_at=_now_text(), last_error="")
        self._commit_safe()
        return True

    def _poll_once(self, timeout: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """安全地调用一次 poll。"""
        adapter = self._adapter
        if adapter is None:
            return None
        seconds = (
            self.settings.poll_timeout_ms / 1000.0
            if timeout is None
            else max(0.0, float(timeout))
        )
        try:
            return adapter.poll(seconds)
        except Exception as err:
            self._set_status(last_error=str(err)[:MAX_ERROR_LEN])
            return {"error": str(err)}

    def _commit_safe(self) -> None:
        """提交 offset，失败只记录状态。"""
        adapter = self._adapter
        if adapter is None:
            return
        try:
            adapter.commit()
        except Exception as err:
            self._set_status(last_error=f"提交 offset 失败：{err}"[:MAX_ERROR_LEN])

    def _bump(self, key: str) -> None:
        """增加计数。"""
        with self._status_lock:
            self._status[key] = int(self._status.get(key) or 0) + 1
        self._emit_status()

    def _set_status(self, **fields: Any) -> None:
        """更新状态并通知宿主。"""
        with self._status_lock:
            self._status.update(fields)
        self._emit_status()

    def _emit_status(self) -> None:
        """把状态快照交给宿主。"""
        if self._on_status is None:
            return
        try:
            self._on_status(self.snapshot())
        except Exception:
            pass


def _now_text() -> str:
    """当前本地时间文本。"""
    return time.strftime("%Y-%m-%d %H:%M:%S")
