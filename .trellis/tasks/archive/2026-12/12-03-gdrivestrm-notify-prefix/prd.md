# GDriveStrm 通知修复与源路径前缀配置

## Goal

1. 修复 GDriveStrm 生成 STRM 后发送的通知在用户侧收不到的问题。
2. 新增「通知源路径前缀」配置，允许只对目录树源路径命中指定前缀的新增 STRM 发送通知，过滤没有媒体信息的非媒体库目录。

## Background

- 原实现使用 `MessageType.Organize`（整理入库）。宿主 `app/modules/__init__.py`
  的 `check_message` 会按每个通知渠道配置的 `switchs` 过滤消息类型；
  未勾选「整理入库」的渠道会静默丢弃消息，插件日志仍显示已发送。
- 用户有部分目录生成的 STRM 没有媒体信息，希望只对媒体库目录发通知。

## Requirements

- R1：通知改用 `MessageType.Plugin`（插件），与 `u115autoupload` 一致；
  卡片样式不依赖消息类型，保留海报。
- R2：新增配置项 `notify_source_prefixes`，逗号/分号/换行分隔。
- R3：前缀作用于目录树源路径（`source_path`，缺失时退回 `rel_path`），
  按完整路径段匹配：`/媒体库/动漫` 命中 `/媒体库/动漫/X`，
  不命中 `/媒体库/动漫2/X`。
- R4：留空（含单独的 `/`）表示不过滤，保持原行为。
- R5：过滤发生在分组之前；全部未命中时不发消息，仅写 INFO 跳过日志。
- R6：同步更新 README、`package.v3.json`、通知规范与测试。

## Acceptance Criteria

- [x] 通知以「插件」类型发送，渠道勾选「插件」后可收到带图卡片。
- [x] `notify_source_prefixes` 在配置页可填写并持久化。
- [x] 仅源路径命中前缀的新增 STRM 进入通知分组。
- [x] 未配置前缀时行为与之前一致（全部通知）。
- [x] 全部未命中时无消息发送，并记录跳过日志。
- [x] `python -m pytest tests/v3 -q` 全部通过。

## Delivery

- `0d36a2d` fix(gdrivestrm): 通知改用插件消息类型，修复渠道过滤导致收不到
- `fc1bbb6` feat(gdrivestrm): 新增通知源路径前缀配置

## Notes

- 轻量任务，PRD-only；实现与验证已完成。
