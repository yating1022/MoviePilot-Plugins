# Journal - fruits (Part 1)

> AI development session journal
> Started: 2026-11-13

---



## Session 1: U115 插件详情页告警裁切与分页刷新修复

**Date**: 2026-11-13
**Task**: U115 插件详情页告警裁切与分页刷新修复
**Branch**: `main`

### Summary

定位并修复两项详情页缺陷：Vuetify VAlert 在固定高度 flex 容器中被 flex-basis:0% 压扁导致文字裁切，改为 flex:0 0 auto；页面按钮接口只返回两键响应被宿主 data client 判为非法 envelope，导致页面不刷新，统一为 success/message/data 三键。新增 .trellis/spec/plugin-v3/page-api-envelope.md 固化宿主页面契约，并在跨层思考指南中加入触发入口。

### Main Changes

- Detailed change bullets were not supplied; see the summary above.

### Git Commits

| Hash | Message |
|------|---------|
| `875352e` | (see git log) |

### Testing

- Validation was not recorded for this session.

### Status

[OK] **Completed**

### Next Steps

- None - task complete


## Session 2: Google STRM 管理插件与目录树事件联动

**Date**: 2026-11-24
**Task**: Google STRM 管理插件与目录树事件联动
**Branch**: `main`

### Summary

新增 GDriveStrm 插件：读取 GDriveTree 目录树生成 STRM，支持事件增量、定时与全量同步；GDriveTree 增加 tree.changed 定向事件与失败隔离，修复归档目标路径拼接、父链回退与缺失父目录递归补建；补充全链路日志与跨插件事件规范；165 项测试通过，用户验证通过。

### Main Changes

- Detailed change bullets were not supplied; see the summary above.

### Git Commits

| Hash | Message |
|------|---------|
| `66d8329` | (see git log) |
| `c4c77c1` | (see git log) |
| `ebf7df5` | (see git log) |
| `304f378` | (see git log) |
| `2dd56a6` | (see git log) |
| `44f5d0f` | (see git log) |
| `8e0cbd0` | (see git log) |
| `96e41f0` | (see git log) |
| `a6a6a6e` | (see git log) |

### Testing

- Validation was not recorded for this session.

### Status

[OK] **Completed**

### Next Steps

- None - task complete


## Session 3: GDriveStorage 配置同步：定时/手动推送与接收端接口文档

**Date**: 2026-11-24
**Task**: GDriveStorage 配置同步：定时/手动推送与接收端接口文档
**Branch**: `feat/gdrive-config-sync`

### Summary

为 GDriveStorage 增加配置同步：5 个配置项、GDriveStorageSync 定时服务、/sync/push 手动 API、四字段 JSON 推送、2xx 判定、非阻塞锁与状态持久化；输出 docs/gdrive-config-sync-api.md 供接收端实现；新增 plugin-v3 主动推送规范。版本 1.1.4，插件测试 69、全仓 189 通过。

### Main Changes

- Detailed change bullets were not supplied; see the summary above.

### Git Commits

| Hash | Message |
|------|---------|
| `0db5f3e` | (see git log) |
| `da9d20d` | (see git log) |
| `349da74` | (see git log) |

### Testing

- Validation was not recorded for this session.

### Status

[OK] **Completed**

### Next Steps

- None - task complete


## Session 4: 收尾：修正根 README 版本并合入 main

**Date**: 2026-11-24
**Task**: 收尾：修正根 README 版本并合入 main
**Branch**: `main`

### Summary

补正根 README 中 GDriveStorage 版本至 1.1.4 与配置同步说明；将全部改动 fast-forward 合入 main 并推送，删除误建的 feat/gdrive-config-sync 远程与本地分支。插件测试 69 通过。

### Main Changes

- Detailed change bullets were not supplied; see the summary above.

### Git Commits

| Hash | Message |
|------|---------|
| `3129a68` | (see git log) |

### Testing

- Validation was not recorded for this session.

### Status

[OK] **Completed**

### Next Steps

- None - task complete


## Session 5: GDriveStrm 本地路径内容与 GDriveTree 归档名称容错

**Date**: 2026-11-25
**Task**: GDriveStrm 本地路径内容与 GDriveTree 归档名称容错
**Branch**: `main`

### Summary

GDriveStrm 新增 content_mode/path_prefix 配置，支持写入本地挂载路径并自动重写旧 STRM；GDriveTree 归档入树在精确名称查询失败后改为子项归一化匹配（全角标点、大小写、空白、零宽字符），仅唯一命中采用，歧义时输出候选名；补充两层规范文档与 221 项测试。

### Main Changes

- Detailed change bullets were not supplied; see the summary above.

### Git Commits

| Hash | Message |
|------|---------|
| `9a4d752` | (see git log) |
| `80064ff` | (see git log) |
| `b6532e2` | (see git log) |
| `f1f36d6` | (see git log) |

### Testing

- Validation was not recorded for this session.

### Status

[OK] **Completed**

### Next Steps

- None - task complete


## Session 6: GDriveStrm 通知修复与源路径前缀配置

**Date**: 2026-12-03
**Task**: GDriveStrm 通知修复与源路径前缀配置
**Branch**: `main`

### Summary

通知改用插件消息类型修复渠道过滤；新增通知源路径前缀配置，按完整路径段过滤非媒体库目录；255 项测试通过。

### Main Changes

## Goal

修复 GDriveStrm 生成 STRM 后通知收不到，并支持按目录树源路径前缀限定通知范围。

## Root Cause

宿主 `app/modules/__init__.py` 的 `check_message` 会按每个通知渠道配置的
`switchs` 过滤消息类型；原实现使用 `MessageType.Organize`（整理入库），
未勾选该类型的渠道会把消息静默丢弃，而插件 `post_message` 不报错，
日志仍显示「已发送」。

## Changes

- 通知消息类型改为 `MessageType.Plugin`（插件），与 `u115autoupload` 一致；
  卡片样式不依赖消息类型，海报仍正常发送。
- 新增配置 `notify_source_prefixes`：逗号/分号/换行分隔，作用于目录树的
  源路径（`source_path`，缺失时退回 `rel_path`），按完整路径段匹配；
  留空（含单独的 `/`）表示不过滤。
- 过滤在分组之前执行；全部未命中时只写一条 INFO 跳过日志。
- 版本 `1.1.0` → `1.1.1`（消息类型修复）→ `1.2.0`（前缀配置）。
- 同步更新插件 README、根 README、`package.v3.json` 与
  `.trellis/spec/plugin-v3/strm-notification.md`。

## Testing

- `python -m pytest tests/v3 -q` → 255 passed。
- 新增测试覆盖：前缀解析规整、完整路径段匹配（不误命中相近目录）、
  过滤后分组、全部未命中、运行时前缀过滤。

## Git Commits

| Hash | Message |
|------|---------|
| `0d36a2d` | fix(gdrivestrm): 通知改用插件消息类型，修复渠道过滤导致收不到 |
| `fc1bbb6` | feat(gdrivestrm): 新增通知源路径前缀配置 |

## Status

[OK] Completed — 已推送 main。

## Notes

- 使用前需在通知渠道勾选「插件」消息类型。
- 通知源路径前缀填写目录树中的云端路径，例如 `/媒体库/电影,/媒体库/电视剧`。


### Git Commits

| Hash | Message |
|------|---------|
| `0d36a2d` | (see git log) |
| `fc1bbb6` | (see git log) |

### Testing

- Validation was not recorded for this session.

### Status

[OK] **Completed**

### Next Steps

- None - task complete


## Session 7: GDriveTree 归档增量识别存储实例 ID

**Date**: 2026-12-10
**Task**: GDriveTree 归档增量识别存储实例 ID
**Branch**: `main`

### Summary

定位 MoviePilot 宿主升级后整理历史 dest_storage 从 gdrive 变为 storage-xxx 实例 ID，导致 GDriveTree 归档轮询与 TransferComplete 事件全部过滤新记录、只能等每日全量刷新才入树。新增 _gdrive_storage_instance_ids()，优先用 app.sdk.services.StorageHelper、缺失时回退系统存储配置，按显示名匹配 gdrive 实例；单实例可回退、多实例不猜测。版本升至 1.2.8，补 5 个回归测试，267 项测试通过；线上更新后每轮回补 50 条归档、failed=0。

### Main Changes

- Detailed change bullets were not supplied; see the summary above.

### Git Commits

| Hash | Message |
|------|---------|
| `6d188ca` | (see git log) |

### Testing

- Validation was not recorded for this session.

### Status

[OK] **Completed**

### Next Steps

- None - task complete


## Session 8: GDriveStrm 生效目录过滤实现

**Date**: 2026-12-11
**Task**: GDriveStrm 生效目录过滤实现
**Branch**: `main`

### Summary

新增 path_scope 共享前缀解析/匹配，整树与 tree.changed 事件按生效目录过滤，removed 仍清理；补充配置、表单、详情页、README、规范与 99 项测试；已推送 main。

### Main Changes

- Detailed change bullets were not supplied; see the summary above.

### Git Commits

| Hash | Message |
|------|---------|
| `c62cf81` | (see git log) |

### Testing

- Validation was not recorded for this session.

### Status

[OK] **Completed**

### Next Steps

- None - task complete


## Session 9: GDriveStrm 元数据下载与 1.3.0 发布

**Date**: 2026-12-11
**Task**: GDriveStrm 元数据下载与 1.3.0 发布
**Branch**: `main`

### Summary

新增 metadata_record/metadata_meta、元数据映射、OAuth 下载客户端与差量同步；复用 GDriveStorage 授权，下载 nfo/图片/字幕并支持重试、原子写、接管、清理与失败隔离；版本号 1.2.1->1.3.0。

### Main Changes

- Detailed change bullets were not supplied; see the summary above.

### Git Commits

| Hash | Message |
|------|---------|
| `d2fdbbe` | (see git log) |

### Testing

- Validation was not recorded for this session.

### Status

[OK] **Completed**

### Next Steps

- None - task complete


## Session 10: GDriveStrm 元数据下载进度补丁 1.3.1

**Date**: 2026-12-11
**Task**: GDriveStrm 元数据下载进度补丁 1.3.1
**Branch**: `main`

### Summary

1.3.1 补充元数据下载进度：阶段开始立即写真实目标数，下载期间每 5 秒输出完成/目标、新增/更新/跳过/错误/流量/耗时，详情页实时刷新；目标为 0 时输出后缀分布与生效目录内文件数；新增进度回调与异常隔离测试。

### Main Changes

- Detailed change bullets were not supplied; see the summary above.

### Git Commits

| Hash | Message |
|------|---------|
| `53faab7` | (see git log) |

### Testing

- Validation was not recorded for this session.

### Status

[OK] **Completed**

### Next Steps

- None - task complete
