# GDriveStrm 元数据下载

> 父任务：`12-11-gdrivestrm-metadata-scope`。本子任务负责可独立验收的「元数据下载」能力；生效目录过滤由兄弟任务实现，本任务消费其过滤结果。

## Goal

把目录树中命中元数据后缀的文件（jpg、nfo、字幕等）按相对路径下载到 STRM 输出目录，供 Emby/Jellyfin 与 `.strm` 一起识别；支持差量、清理、失败隔离与详情页观测。

## Background

- 插件当前只生成 `.strm`，README 明确不下载 nfo/封面/字幕。
- 媒体服务器读取的是输出目录，不是网盘挂载点，因此两种 STRM 内容模式都必须下载元数据。
- `GDriveStorage` 已有 OAuth 配置；GDriveTree 演示了通过 `get_config(plugin_id)` 复用；GDriveStorage 的 `download` 演示了 `alt=media` 流式下载。
- `tree_node` 已有 `size/modified_time/shortcut_target_id`，足够做差量；`tree_source` 无需改 SQL。

## Requirements

- R1 新增配置：
  - `metadata_enabled`（下载元数据，默认开启）。
  - `metadata_extensions`（默认 `nfo jpg jpeg png webp srt ass ssa sub`；逗号/空格/换行分隔；留空视为关闭）。
  - `source_plugin_id`（授权来源插件 ID，默认 `GDriveStorage`）。
- R2 命中后缀的文件按相对树根的原路径落盘；与同目录是否存在视频无关。
- R3 下载复用 `GDriveStorage` 的 `client_id/client_secret/refresh_token`，只读；缺失时跳过元数据阶段并给出可读错误，不影响 STRM。
- R4 差量：记录 `size` + `modified_time` 一致且本地文件存在则跳过；变化或缺失则下载覆盖。
- R5 失败隔离：单文件失败重试 3 次后记错误并继续；不得让整次同步失败或回滚已写 `.strm`。
- R6 清理：只删本插件记录过且源节点已消失的文件；不碰用户文件；空目录回收与 `.strm` 共用同步器的 prune 语义。
- R7 安全：路径越界、`..`、绝对路径拒绝；本地未记录同名文件大小不一致时跳过并告警，不静默覆盖。
- R8 四种同步入口（事件/定时/立即/全量）都覆盖元数据；分别统计。
- R9 详情页展示元数据状态、错误与统计；README/发布描述更新（版本号用户决定）。

## Non-Goals

- 不实现生效目录过滤（兄弟任务）。
- 不改造 GDriveTree/GDriveStorage。
- 不下载视频文件本体；不转码；不处理 Google 原生文档导出。
- 不引入新依赖；传输层沿用宿主 httpx2/httpx。

## Acceptance Criteria

- [ ] 模拟树含 `E01.mkv/E01.nfo/poster.jpg/E01.zh.srt`，同步后输出目录出现 `E01.strm/E01.nfo/poster.jpg/E01.zh.srt`。
- [ ] 重复同步时元数据文件 mtime 不变（跳过）；源 size/mtime 变化后重下并产出 updated。
- [ ] 删除源节点后，`cleanup=on` 删除记录内元数据并回收空目录；用户手动文件不受影响。
- [ ] 本地已有同名未记录文件且大小不同：不覆盖、记 error；大小相同：接管为记录、不下载。
- [ ] 401/403/429/500/超时场景：`.strm` 同步仍为 success，详情页显示元数据错误。
- [ ] 关闭 `metadata_enabled` 或清空后缀后行为与改造前一致。
- [ ] `pytest tests/v3/gdrivestrm -q` 全绿；静态契约测试通过。
- [ ] README 功能、配置表、FAQ 与 `package.v3.json` 描述/历史更新（版本号用户确认）。

## Notes

- 父任务已确认：两种 STRM 内容模式都必须下载元数据。
- 性能提示：默认开启后首次同步会批量下载，README 建议先用「生效目录」圈定媒体库。
