# GDriveStrm 生效目录过滤

> 父任务：`12-11-gdrivestrm-metadata-scope`。本子任务负责可独立验收的「生范围过滤」能力；元数据下载由兄弟任务实现。

## Goal

只对用户配置的「生效目录」生成 `.strm` 与下载元数据；未命中目录完全忽略，并在后续整树对账时清理已移出生效范围的旧文件。

## Background

- 现有「通知源路径前缀」（`strm_notify.parse_source_prefixes` / `matches_source_prefix`）已经实现完整源路径、完整路径段匹配，可直接复用。
- 同步有整树（diff/full）与事件（added/updated/removed）两条路径，过滤策略不同。
- 清理依赖「目标集合不包括旧记录」：`StrmSyncer.full_sync` 会自动删除不在 targets 中的记录。

## Requirements

- R1 新增配置 `scope_prefixes`（生效目录），逗号/分号/换行分隔，默认空。
- R2 匹配基准为 `tree_node.path` 完整源路径，与通知前缀语义完全一致；空配置 = 全部生效。
- R3 整树同步：过滤 `build_targets` 输入；未命中目录不产生目标，旧记录按 `cleanup` 清理。
- R4 事件同步：只过滤 `added` / `updated`；`removed` 必须继续按记录清理，不能因为节点在范围外而留下孤儿文件。
- R5 元数据子任务必须复用同一过滤函数，不允许出现两套语义。
- R6 配置修改后不强制触发同步；由下一次定时/手动/事件同步收敛，README 说明。
- R7 详情页/日志显示当前生效目录数量；配置表单 hint 给出示例。

## Non-Goals

- 不实现元数据下载。
- 不改变通知前缀配置与通知行为。
- 不改变输出目录结构、`.strm` 内容、截断规则。

## Acceptance Criteria

- [ ] 配置 `/我的网盘/影视/电影` 时，只有该前缀下（含自身）的目标进入同步；`/我的网盘/影视/电影2` 不命中。
- [ ] 配置多个值、前后空格、尾斜杠、反斜杠混用时，归一化结果稳定。
- [ ] 空配置行为与改造前完全一致（回归现有测试）。
- [ ] 事件 `removed` 在范围外仍能删除历史记录；不产生误删。
- [ ] 把目录从前缀中移除后，下一次差量/全量同步清理其 `.strm`（`cleanup=on`）；`cleanup=off` 时计入 skipped 并保留。
- [ ] `pytest tests/v3/gdrivestrm -q` 全绿。
- [ ] README 配置表与 FAQ 更新。

## Notes

- 父任务已确认：匹配基准就是目录树完整源路径，和通知源路径前缀保持同一逻辑。
- 版本号由用户决定，不自行 bump。
