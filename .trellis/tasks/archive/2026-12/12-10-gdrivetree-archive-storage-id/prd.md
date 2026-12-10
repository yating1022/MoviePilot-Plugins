# 修复归档增量无法识别存储实例 ID

## Goal

恢复 GDriveTree 的归档增量入树：整理完成事件和定时归档轮询都能把新归档到 Google Drive 的文件加入目录树，不再依赖每日全量刷新兜底。

## Background / Evidence

2026-12-04 09:53 宿主升级后，MoviePilot V3 的整理历史与 FileItem 把 `storage` 从存储类型名改成了系统存储实例 ID：

- `transferhistory.dest_storage='gdrive'` 最后一条：`id=9428`，2026-12-04 07:51
- `transferhistory.dest_storage='storage-64467283e0a9538c9863bfc89ddd1ade'` 第一条：`id=9429`，2026-12-05 03:01
- 系统存储配置：`{id: storage-64467283e0a9538c9863bfc89ddd1ade, type: gdrive, name: Google Drive}`
- 插件归档扫描状态（2026-12-10 16:19）：`scanned=4200, processed=0, skipped=4200`，说明轮询每 5 分钟都在跑，只是新记录被过滤。
- 凌晨归档 `transferhistory.id=9730/9731` 的 `dest_storage` 为实例 ID，未进入 `archive_link`；直到 09:54 全量刷新才入树。

当前 `_gdrive_storage_names()` 只返回 `{"gdrive", display_name}`，不包含实例 ID，导致：
1. `ArchiveSource` 在 `iter_records()` 中按 `dest_storage` 过滤时丢弃所有新记录；
2. `on_transfer_complete` 按 `target.storage` 过滤时丢弃实时事件。

## Requirements

- 归档目标的存储标识判定必须同时识别：`gdrive` 类型别名、配置的显示名、以及 `type=gdrive` 的系统存储实例 ID。
- 实例 ID 解析优先使用宿主 `StorageHelper.get_storagies()`；老版本宿主缺少该接口时降级读取 `SystemConfigKey.Storages`。
- 多条 gdrive 实例时优先按显示名匹配；若显式名称匹配不到且仅有一个 gdrive 实例，可采用该实例；存在多个且无名称匹配时不得猜测，避免跨账号误入树。
- 事件路径与轮询路径共用同一判定集合，修复后两条路径行为一致。
- 不改变目录树构建、路径匹配、去重与重试逻辑。

## Acceptance Criteria

- [ ] 单测覆盖：实例 ID、类型名、显示名三种标识都能通过归档增量判定。
- [ ] 单测覆盖：`StorageHelper` 不可用时会回退读取系统存储配置。
- [ ] 单测覆盖：多 gdrive 实例且名称不匹配时不误选其他实例。
- [ ] 现有 gdrivetree 测试全部通过。
- [ ] 部署后可观察到归档扫描 `processed` 增加、`scanned` 覆盖新记录；新归档在 5 分钟轮询内入树（无需等全量刷新）。

## Notes

- 运行环境：OVH `moviepilot-v3` 容器，插件版本 1.2.7。
- 相关文件：`plugins.v3/gdrivetree/__init__.py`（`_gdrive_storage_names`、`on_transfer_complete`）、`plugins.v3/gdrivetree/archive_source.py`。
