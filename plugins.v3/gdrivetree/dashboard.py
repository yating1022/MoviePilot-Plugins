"""GDriveTree 详情页仪表盘渲染（纯逻辑）。

把 ``__init__._dashboard_snapshot()`` 组装的数据渲染为 MoviePilot 可识别的
Vuetify 组件树。只使用仓库中已有使用证据的组件，卡片与进度条用 ``div``
配合 Vuetify 主题 CSS 变量实现，避免引入未验证组件。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .telemetry import SKIP_REASON_LABELS

STATUS_LABELS = {
    "idle": "空闲",
    "running": "刷新中",
    "success": "成功",
    "failed": "失败",
    "cancelled": "已中止",
}

STATUS_COLORS = {
    "idle": "info",
    "running": "info",
    "success": "success",
    "failed": "error",
    "cancelled": "warning",
}

CARD_STYLE = (
    "height: 100%; width: 100%; padding: 12px 14px; border-radius: 12px; "
    "background: rgba(var(--v-theme-surface-variant), 0.35); "
    "border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); "
    "box-sizing: border-box;"
)

MUTED_STYLE = "color: rgba(var(--v-theme-on-surface), 0.65);"

EMPTY_STYLE = (
    "padding: 12px; border-radius: 8px; text-align: center; "
    "background: rgba(var(--v-theme-surface-variant), 0.25); "
    "color: rgba(var(--v-theme-on-surface), 0.6);"
)


# ----------------------------------------------------------------------
# 基础组件
# ----------------------------------------------------------------------
def _chip(text: str, color: str) -> dict:
    """构建状态标签。"""
    return {
        "component": "VChip",
        "props": {
            "color": color,
            "size": "small",
            "variant": "tonal",
        },
        "text": text,
    }


def _button(
    text: str,
    icon: str,
    path: str,
    api_prefix: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    disabled: bool = False,
) -> dict:
    """构建调用插件 API 的按钮。"""
    return {
        "component": "VBtn",
        "props": {
            "variant": "tonal",
            "color": "primary",
            "size": "small",
            "prepend-icon": icon,
            "disabled": bool(disabled),
        },
        "text": text,
        "events": {
            "click": {
                "api": f"{api_prefix}{path}",
                "method": "post",
                "params": params or {},
            },
        },
    }


def _metric(label: str, value: str, title: str = "") -> dict:
    """构建指标块。"""
    return {
        "component": "div",
        "props": {
            "style": (
                "min-width: 150px; padding: 10px 12px; border-radius: 10px; "
                "background: rgba(var(--v-theme-surface-variant), 0.3);"
            ),
        },
        "content": [
            {
                "component": "div",
                "props": {"class": "text-caption", "style": MUTED_STYLE},
                "text": label,
            },
            {
                "component": "div",
                "props": {
                    "class": "text-body-2 font-weight-medium",
                    "style": "word-break: break-all;",
                    "title": str(title or value),
                },
                "text": value,
            },
        ],
    }


def _progress(percent: float, color: str = "success") -> dict:
    """构建纯 div 进度条。"""
    value = max(0.0, min(100.0, float(percent or 0)))
    return {
        "component": "div",
        "props": {
            "style": (
                "height: 6px; margin-top: 6px; border-radius: 9999px; "
                "overflow: hidden; background: rgba(var(--v-theme-on-surface), 0.14);"
            ),
        },
        "content": [{
            "component": "div",
            "props": {
                "style": (
                    f"height: 100%; width: {value:.1f}%; border-radius: 9999px; "
                    f"background: rgb(var(--v-theme-{color}));"
                ),
            },
        }],
    }


def _row(label: str, value: str, title: str = "") -> dict:
    """构建卡片内的一行键值。"""
    return {
        "component": "div",
        "props": {
            "class": "d-flex align-start justify-space-between ga-3 text-body-2",
            "style": "min-height: 20px;",
        },
        "content": [
            {
                "component": "span",
                "props": {"class": "flex-shrink-0", "style": MUTED_STYLE},
                "text": label,
            },
            {
                "component": "span",
                "props": {
                    "class": "text-right",
                    "style": "word-break: break-all;",
                    "title": str(title or value),
                },
                "text": value,
            },
        ],
    }


def _card(
    title: str,
    chip_text: str,
    chip_color: str,
    rows: Sequence[dict],
    *,
    progress: Optional[dict] = None,
    hint: str = "",
) -> dict:
    """构建一张监控卡片（VCol 包裹）。"""
    card_content: List[dict] = [
        {
            "component": "div",
            "props": {
                "class": "d-flex align-center justify-space-between ga-2 mb-2",
            },
            "content": [
                {
                    "component": "span",
                    "props": {"class": "text-subtitle-2 font-weight-medium"},
                    "text": title,
                },
                _chip(chip_text, chip_color),
            ],
        },
    ]
    card_content.extend(rows)
    if progress is not None:
        card_content.append(progress)
    if hint:
        card_content.append({
            "component": "div",
            "props": {
                "class": "text-caption mt-2",
                "style": MUTED_STYLE,
            },
            "text": hint,
        })
    return {
        "component": "VCol",
        "props": {"cols": 12, "md": 6, "lg": 4, "class": "d-flex"},
        "content": [{
            "component": "div",
            "props": {"style": CARD_STYLE},
            "content": card_content,
        }],
    }


def _td(text: Any, *, title: Any = None, max_width: str = "420px") -> dict:
    """构建截断表格单元格。"""
    value = str(text if text not in (None, "") else "-")
    return {
        "component": "td",
        "props": {
            "style": (
                f"max-width: {max_width}; overflow: hidden; "
                "text-overflow: ellipsis; white-space: nowrap;"
            ),
            "title": str(title or value),
        },
        "text": value,
    }


def _table(headers: Sequence[str], rows: Sequence[dict], *, max_height: str = "260px") -> dict:
    """构建带 sticky 表头的紧凑表格。"""
    return {
        "component": "div",
        "props": {
            "style": f"max-height: {max_height}; overflow: auto;",
        },
        "content": [{
            "component": "VTable",
            "props": {"density": "compact", "hover": True},
            "content": [
                {
                    "component": "thead",
                    "props": {
                        "style": (
                            "position: sticky; top: 0; z-index: 1; "
                            "background: rgb(var(--v-theme-surface));"
                        ),
                    },
                    "content": [{
                        "component": "tr",
                        "content": [
                            {"component": "th", "text": header}
                            for header in headers
                        ],
                    }],
                },
                {"component": "tbody", "content": list(rows)},
            ],
        }],
    }


def _empty(text: str) -> dict:
    """构建空状态。"""
    return {
        "component": "div",
        "props": {"style": EMPTY_STYLE},
        "text": text,
    }


# ----------------------------------------------------------------------
# 格式化
# ----------------------------------------------------------------------
def _format_size(size: Any) -> str:
    """把字节数格式化为易读文本。"""
    value = float(max(0, int(size or 0)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}TB"


def _format_seconds(seconds: Any) -> str:
    """把秒数格式化为易读文本。"""
    value = float(max(0.0, float(seconds or 0)))
    if value < 60:
        return f"{value:.1f}s"
    minutes, rest = divmod(value, 60)
    if minutes < 60:
        return f"{int(minutes)}m {rest:.0f}s"
    hours, minutes = divmod(int(minutes), 60)
    return f"{hours}h {minutes}m"


def _format_remaining(seconds: Any) -> str:
    """把剩余秒数格式化为天/小时/分钟。"""
    try:
        value = int(seconds)
    except (TypeError, ValueError):
        value = 0
    if value <= 0:
        return "已过期"
    days, rest = divmod(value, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    parts: List[str] = []
    if days:
        parts.append(f"{days} 天")
    if hours:
        parts.append(f"{hours} 小时")
    if minutes and not days:
        parts.append(f"{minutes} 分钟")
    return " ".join(parts) or "不足 1 分钟"


def _percent(remaining: Any, total: Any) -> float:
    """计算剩余比例。"""
    try:
        left = float(remaining)
        whole = float(total)
    except (TypeError, ValueError):
        return 0.0
    if whole <= 0:
        return 0.0
    return max(0.0, min(100.0, left / whole * 100.0))


def _status_chip(meta: Dict[str, Any]) -> Tuple[str, str]:
    """返回目录树状态标签与颜色。"""
    status = str(meta.get("status") or "idle")
    return STATUS_LABELS.get(status, status), STATUS_COLORS.get(status, "info")


# ----------------------------------------------------------------------
# 仪表盘区块
# ----------------------------------------------------------------------
def _actions(snapshot: Dict[str, Any], api_prefix: str) -> dict:
    """构建顶部操作区。"""
    enabled = bool(snapshot.get("enabled"))
    actions = snapshot.get("actions") or {}
    buttons: List[dict] = [
        _button("立即刷新", "mdi-refresh", "/refresh", api_prefix, disabled=not enabled),
        _button("刷新仪表盘", "mdi-sync", "/status", api_prefix),
        _button("清空数据", "mdi-delete-sweep", "/clear", api_prefix, disabled=not enabled),
    ]
    if actions.get("archive"):
        buttons.insert(2, _button(
            "扫描归档", "mdi-history", "/archive/scan", api_prefix,
            disabled=not enabled,
        ))
    if actions.get("webhook"):
        buttons.append(_button(
            "重建 Webhook", "mdi-webhook", "/webhook/resubscribe", api_prefix,
            disabled=not enabled,
        ))
    return {
        "component": "div",
        "props": {"class": "d-flex flex-wrap ga-2 mb-3"},
        "content": buttons,
    }


def _overview(snapshot: Dict[str, Any]) -> dict:
    """构建顶部概览指标。"""
    meta = snapshot.get("meta") or {}
    status_text, status_color = _status_chip(meta)
    node_count = int(meta.get("node_count") or 0)
    dir_count = int(meta.get("dir_count") or 0)
    file_count = int(meta.get("file_count") or 0)
    items = [
        _metric("总状态", status_text, status_text),
        _metric("最后成功", str(meta.get("last_success_at") or "-")),
        _metric("节点", f"{node_count}（目录 {dir_count} / 文件 {file_count}）"),
        _metric("总大小", str(meta.get("total_size_text") or "-")),
    ]
    # 用状态色点缀总状态
    items[0]["content"][1]["props"]["style"] = (
        f"word-break: break-all; color: rgb(var(--v-theme-{status_color}));"
    )
    return {
        "component": "div",
        "props": {"class": "d-flex flex-wrap ga-2 mb-3"},
        "content": items,
    }


def _scheduler_card(snapshot: Dict[str, Any]) -> dict:
    """定时刷新卡片。"""
    scheduler = snapshot.get("scheduler") or {}
    status = scheduler.get("status") or {}
    meta = snapshot.get("meta") or {}
    enabled = bool(scheduler.get("enabled"))
    running = str(meta.get("status") or "") == "running"
    stale = bool(scheduler.get("stale"))
    last_result = str(status.get("last_result") or "")
    meta_status = str(meta.get("status") or "")
    if not snapshot.get("enabled"):
        chip_text, chip_color = "插件未启用", "warning"
    elif not enabled:
        chip_text, chip_color = "未开启", "info"
    elif running:
        chip_text, chip_color = "刷新中", "info"
    elif stale:
        chip_text, chip_color = "疑似未生效", "error"
    elif meta_status == "failed":
        chip_text, chip_color = "上次刷新失败", "error"
    elif meta_status == "cancelled":
        chip_text, chip_color = "上次已中止", "warning"
    elif last_result:
        chip_text, chip_color = _result_label(last_result), (
            "success" if last_result == "started" else "warning"
        )
    else:
        chip_text, chip_color = "等待首次调度", "warning"
    rows = [
        _row("间隔", f"{scheduler.get('interval_hours') or '-'} 小时"),
        _row("上次调度", str(status.get("last_attempt_at") or "-")),
        _row("调度结果", _result_label(last_result)),
        _row("预计下次", str(scheduler.get("next_run_at") or "等待首次调度")),
        _row("累计触发", str(status.get("run_count") or 0)),
    ]
    if stale:
        rows.append(_row("提醒", "已超过预计触发时间，请检查宿主调度器"))
    if status.get("last_error"):
        rows.append(_row("错误", str(status.get("last_error")), status.get("last_error")))
    return _card(
        "定时刷新", chip_text, chip_color, rows,
        hint="预计值 = 上次调度/服务注册时间 + 间隔，不是宿主调度器的精确 next_run_time。",
    )


def _result_label(result: str) -> str:
    """调度结果标签。"""
    return {
        "started": "已启动",
        "busy": "正在运行",
        "error": "异常",
    }.get(result, result or "-")


def _strm_card(snapshot: Dict[str, Any]) -> dict:
    """STRM 通知卡片。"""
    strm = snapshot.get("strm") or {}
    status = strm.get("status") or {}
    enabled = bool(strm.get("enabled"))
    if not snapshot.get("enabled"):
        chip_text, chip_color = "插件未启用", "warning"
    elif not enabled:
        chip_text, chip_color = "未开启", "info"
    elif not status.get("time"):
        chip_text, chip_color = "等待通知", "info"
    elif status.get("ok"):
        chip_text, chip_color = "已提交", "success"
    else:
        chip_text, chip_color = "发送失败", "error"
    if status.get("full"):
        content = f"全量信号 · {int(status.get('node_count') or 0)} 个节点（无逐条明细）"
    else:
        content = (
            f"新增 {int(status.get('added') or 0)} · "
            f"更新 {int(status.get('updated') or 0)} · "
            f"删除 {int(status.get('removed') or 0)}"
        )
    sample = status.get("sample") or []
    rows = [
        _row("目标插件", str(strm.get("target") or "-")),
        _row("最近发送", str(status.get("time") or "-")),
        _row("事件类型", str(status.get("kind") or "-")),
        _row("通知内容", content),
        _row("样例路径", str(sample[0]) if sample else "-", str(sample[0]) if sample else "-"),
    ]
    if status.get("error"):
        rows.append(_row("错误", str(status.get("error")), status.get("error")))
    return _card(
        "STRM 通知", chip_text, chip_color, rows,
        hint="已提交宿主事件总线，无法确认 STRM 是否已消费或处理成功。",
    )


def _webhook_card(snapshot: Dict[str, Any]) -> dict:
    """Webhook 订阅卡片。"""
    webhook = snapshot.get("webhook") or {}
    state = webhook.get("state") or {}
    enabled = bool(webhook.get("enabled"))
    has_channel = bool(state.get("has_channel"))
    remaining = state.get("remaining_seconds")
    try:
        remaining_value = int(remaining or 0)
    except (TypeError, ValueError):
        remaining_value = 0
    if not snapshot.get("enabled"):
        chip_text, chip_color = "插件未启用", "warning"
    elif not enabled:
        chip_text, chip_color = "未开启", "info"
    elif not has_channel:
        chip_text, chip_color = "未建立", "warning"
    elif remaining_value <= 0:
        chip_text, chip_color = "已过期", "error"
    elif state.get("last_error"):
        chip_text, chip_color = "最近有错误", "warning"
    else:
        chip_text, chip_color = "有效", "success"
    channel = str(state.get("channel_id") or "")
    rows = [
        _row("渠道", f"{channel[:12]}…" if len(channel) > 12 else (channel or "-"), channel),
        _row("到期", str(state.get("expires_at") or "-")),
        _row("剩余", _format_remaining(remaining_value)),
        _row("pageToken", "已保存" if state.get("page_token_present") else "缺失"),
        _row("续期提前", f"{int(webhook.get('renew_before_seconds') or 0) // 60} 分钟"),
        _row("检查间隔", f"{int(webhook.get('check_interval_seconds') or 0) // 60} 分钟"),
    ]
    if state.get("last_error"):
        rows.append(_row("错误", str(state.get("last_error")), state.get("last_error")))
    progress = None
    if enabled and has_channel:
        progress = _progress(
            _percent(remaining_value, webhook.get("expiration_seconds")),
            "error" if remaining_value <= 0 else "success",
        )
    return _card(
        "Webhook", chip_text, chip_color, rows,
        progress=progress,
        hint="剩余有效期为渠道到期时间与当前时间的差值。",
    )


def _kafka_card(snapshot: Dict[str, Any]) -> dict:
    """Kafka 消费卡片。"""
    kafka = snapshot.get("kafka") or {}
    status = kafka.get("status") or {}
    enabled = bool(kafka.get("enabled"))
    config_error = str(kafka.get("config_error") or "")
    if not snapshot.get("enabled"):
        chip_text, chip_color = "插件未启用", "warning"
    elif not enabled:
        chip_text, chip_color = "未开启", "info"
    elif config_error:
        chip_text, chip_color = "配置错误", "error"
    elif not kafka.get("runtime_alive"):
        chip_text, chip_color = "未运行", "warning"
    elif status.get("connected"):
        chip_text, chip_color = "已连接", "success"
    else:
        chip_text, chip_color = "未连接", "warning"
    rows = [
        _row("后端", str(status.get("backend") or "-")),
        _row("Topic", str(kafka.get("topic") or "-")),
        _row("已处理", str(status.get("processed") or 0)),
        _row("跳过", str(status.get("skipped") or 0)),
        _row("最近消息", str(status.get("last_message_at") or "-")),
        _row("最近触发", str(status.get("last_trigger_at") or "-")),
    ]
    if config_error:
        rows.insert(0, _row("配置错误", config_error, config_error))
    if status.get("last_error"):
        rows.append(_row("错误", str(status.get("last_error")), status.get("last_error")))
    return _card(
        "Kafka", chip_text, chip_color, rows,
        hint="配置错误优先于连接状态展示。",
    )


def _format_skip_counts(raw: Any) -> str:
    """把跳过原因统计格式化为中文文本。"""
    if not isinstance(raw, dict):
        return "-"
    parts: List[str] = []
    for reason, label in SKIP_REASON_LABELS.items():
        try:
            count = int(raw.get(reason) or 0)
        except (TypeError, ValueError):
            count = 0
        if count > 0:
            parts.append(f"{label} {count}")
    for reason, value in raw.items():
        if reason in SKIP_REASON_LABELS:
            continue
        try:
            count = int(value or 0)
        except (TypeError, ValueError):
            count = 0
        if count > 0:
            parts.append(f"{reason} {count}")
    return "，".join(parts) if parts else "无"


def _changes_card(snapshot: Dict[str, Any]) -> dict:
    """增量同步卡片。"""
    changes = snapshot.get("changes") or {}
    status = changes.get("status") or {}
    if not snapshot.get("enabled"):
        chip_text, chip_color = "插件未启用", "warning"
    elif status.get("last_error"):
        chip_text, chip_color = "错误", "error"
    elif status.get("page_token"):
        chip_text, chip_color = "已保存", "success"
    else:
        chip_text, chip_color = "未建立", "warning"
    rows = [
        _row("游标", "已保存" if status.get("page_token") else "未建立"),
        _row("最近同步", str(status.get("last_sync_at") or "-")),
        _row("最近变更", f"{int(status.get('last_change_count') or 0)} 条"),
        _row(
            "本次应用",
            f"新增 {int(status.get('last_added') or 0)} · "
            f"更新 {int(status.get('last_updated') or 0)} · "
            f"删除 {int(status.get('last_removed') or 0)}",
        ),
        _row("跳过原因", _format_skip_counts(status.get("last_skip_counts"))),
    ]
    if status.get("last_error"):
        rows.append(_row("错误", str(status.get("last_error")), status.get("last_error")))
    return _card(
        "增量同步", chip_text, chip_color, rows,
        hint="游标由 Kafka 变更通知或全量刷新维护。",
    )


def _archive_card(snapshot: Dict[str, Any]) -> dict:
    """归档增量卡片。"""
    archive = snapshot.get("archive") or {}
    last_scan = archive.get("last_scan") or {}
    counts = archive.get("counts") or {}
    enabled = bool(archive.get("enabled"))
    if not snapshot.get("enabled"):
        chip_text, chip_color = "插件未启用", "warning"
    elif not enabled:
        chip_text, chip_color = "未开启", "info"
    elif last_scan.get("error"):
        chip_text, chip_color = "扫描失败", "error"
    elif last_scan.get("time"):
        chip_text, chip_color = "正常", "success"
    else:
        chip_text, chip_color = "等待扫描", "info"
    rows = [
        _row("间隔", f"{archive.get('interval_minutes') or '-'} 分钟"),
        _row("最近扫描", str(last_scan.get("time") or "-")),
        _row(
            "扫描 / 新增 / 失败",
            f"{int(last_scan.get('scanned') or 0)} / "
            f"{int(last_scan.get('processed') or 0)} / "
            f"{int(last_scan.get('failed') or 0)}",
        ),
        _row(
            "已处理 / 失败 / 待处理",
            f"{int(counts.get('done') or 0)} / "
            f"{int(counts.get('failed') or 0)} / "
            f"{int(counts.get('pending') or 0)}",
        ),
    ]
    if last_scan.get("error"):
        rows.append(_row("错误", str(last_scan.get("error")), last_scan.get("error")))
    return _card(
        "归档增量", chip_text, chip_color, rows,
        hint="归档补录会写入「最新入树」的来源「归档入树」。",
    )


def _snapshot_card(snapshot: Dict[str, Any]) -> dict:
    """目录树快照卡片。"""
    meta = snapshot.get("meta") or {}
    status_text, status_color = _status_chip(meta)
    rows = [
        _row("节点", str(int(meta.get("node_count") or 0))),
        _row("目录 / 文件", f"{int(meta.get('dir_count') or 0)} / {int(meta.get('file_count') or 0)}"),
        _row("总大小", str(meta.get("total_size_text") or "-")),
        _row("最大深度", str(int(meta.get("max_depth") or 0))),
        _row("页数", str(int(meta.get("page_count") or 0))),
        _row("耗时", _format_seconds(meta.get("duration_seconds"))),
        _row("最后成功", str(meta.get("last_success_at") or "-")),
    ]
    if meta.get("error"):
        rows.append(_row("最近错误", str(meta.get("error")), meta.get("error")))
    return _card(
        "目录树快照", status_text, status_color, rows,
        hint="以上为最近一次成功刷新或增量写入后的统计。",
    )


def _monitor_grid(snapshot: Dict[str, Any]) -> dict:
    """构建监控卡片栅格。"""
    return {
        "component": "VRow",
        "props": {"class": "mb-3"},
        "content": [
            _scheduler_card(snapshot),
            _strm_card(snapshot),
            _webhook_card(snapshot),
            _kafka_card(snapshot),
            _changes_card(snapshot),
            _archive_card(snapshot),
            _snapshot_card(snapshot),
        ],
    }


def _event_block(event: Dict[str, Any]) -> dict:
    """构建一条最近入树事件摘要。"""
    if event.get("full"):
        summary = (
            f"{event.get('mode_label') or '全量信号'} · "
            f"{int(event.get('node_count') or 0)} 个节点"
        )
    else:
        summary = (
            f"新增 {int(event.get('added') or 0)} · "
            f"更新 {int(event.get('updated') or 0)} · "
            f"删除 {int(event.get('removed') or 0)}"
        )
    content: List[dict] = [
        {
            "component": "div",
            "props": {"class": "d-flex flex-wrap align-center ga-2"},
            "content": [
                {
                    "component": "span",
                    "props": {"class": "text-caption", "style": MUTED_STYLE},
                    "text": str(event.get("time") or "-"),
                },
                _chip(str(event.get("trigger_label") or "-"), "primary"),
                {
                    "component": "span",
                    "props": {"class": "text-caption", "style": MUTED_STYLE},
                    "text": str(event.get("mode_label") or ""),
                },
                {
                    "component": "span",
                    "props": {"class": "text-body-2"},
                    "text": summary,
                },
            ],
        },
    ]
    detail = str(event.get("detail") or "")
    if detail:
        content.append({
            "component": "div",
            "props": {"class": "text-body-2 mt-1"},
            "text": detail,
        })
    error = str(event.get("error") or "")
    if error:
        content.append({
            "component": "div",
            "props": {
                "class": "text-caption mt-1",
                "style": "color: rgb(var(--v-theme-error)); word-break: break-all;",
            },
            "text": error,
        })
    return {
        "component": "div",
        "props": {
            "style": (
                "padding: 8px 10px; border-radius: 8px; "
                "background: rgba(var(--v-theme-surface-variant), 0.35);"
            ),
        },
        "content": content,
    }


def _latest_ingest(snapshot: Dict[str, Any]) -> dict:
    """构建“最新入树”区块。"""
    ingest = snapshot.get("ingest") or {}
    events = list(ingest.get("events") or [])
    recent = list(ingest.get("recent_nodes") or [])
    chips: List[dict] = [
        {
            "component": "span",
            "props": {"class": "text-subtitle-2 font-weight-medium"},
            "text": "最新入树",
        },
        _chip(f"事件 {len(events)}", "info"),
        _chip(f"最近变更 {len(recent)}", "info"),
    ]
    content: List[dict] = [{
        "component": "div",
        "props": {"class": "d-flex flex-wrap align-center ga-2 mb-2"},
        "content": chips,
    }]
    if ingest.get("fallback"):
        content.append({
            "component": "div",
            "props": {"class": "text-caption mb-2", "style": MUTED_STYLE},
            "text": "以下为目录树中最近入库的节点；监控日志没有逐条来源记录，无法确定具体触发方式。",
        })
    if events:
        content.append({
            "component": "div",
            "props": {"class": "d-flex flex-column ga-2 mb-3"},
            "content": [_event_block(event) for event in events[:5]],
        })
    else:
        content.append(_empty("暂无入树事件。空通知与无变化刷新不会记录。"))

    content.append({
        "component": "div",
        "props": {"class": "text-subtitle-2 font-weight-medium mt-2 mb-1"},
        "text": "最近新增 / 更新 / 删除节点",
    })
    if recent:
        headers = ["时间", "路径", "动作", "类型", "来源 / 方式", "大小"]
        rows: List[dict] = []
        for node in recent[:20]:
            type_chip = _chip(
                "目录" if node.get("is_dir") else "文件",
                "warning" if node.get("is_dir") else "info",
            )
            source = " · ".join(part for part in (
                str(node.get("trigger_label") or ""),
                str(node.get("mode_label") or ""),
            ) if part)
            rows.append({
                "component": "tr",
                "content": [
                    _td(node.get("time") or "-", max_width="140px"),
                    _td(node.get("path") or "-", title=node.get("path"), max_width="420px"),
                    _td(node.get("action_label") or "-", max_width="80px"),
                    {"component": "td", "content": [type_chip]},
                    _td(source or "-", max_width="180px"),
                    _td(_format_size(node.get("size")), max_width="100px"),
                ],
            })
        content.append(_table(headers, rows, max_height="240px"))
    else:
        content.append(_empty("目录树暂无节点，点击「立即刷新」生成目录树。"))

    return {
        "component": "div",
        "props": {"style": CARD_STYLE, "class": "mb-2"},
        "content": content,
    }


def build_dashboard(snapshot: Dict[str, Any], api_prefix: str) -> List[dict]:
    """
    构建详情页仪表盘组件树。

    :param snapshot: ``GDriveTree._dashboard_snapshot()`` 返回值
    :param api_prefix: 例如 ``plugin/GDriveTree``
    :return: 可直接交给 ``get_page()`` 的内容列表
    """
    return [
        _actions(snapshot, api_prefix),
        _overview(snapshot),
        _monitor_grid(snapshot),
        _latest_ingest(snapshot),
    ]
