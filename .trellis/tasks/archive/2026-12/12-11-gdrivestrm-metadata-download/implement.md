# 元数据下载 — 执行清单

## 实现

- [ ] 新增 `metadata_mapper.py`（后缀、`MetadataTarget`、`build_metadata_targets`，复用 `path_scope`）。
- [ ] 新增 `gdrive_download.py`（oauth 刷新、流式下载、重试、原子写、停止信号、max_bytes）。
- [ ] 新增 `metadata_syncer.py`（full_sync/apply_changes、差量、接管规则、清理、并发、统计）。
- [ ] `__init__.py`：
  - [ ] `MetadataRecord` / `MetadataMeta` 模型与 `get_database_models()`。
  - [ ] 默认常量与配置归一化（`metadata_enabled`、`metadata_extensions`、`source_plugin_id`）。
  - [ ] `get_form()` 三个字段与默认值。
  - [ ] `_load_metadata_records` / `_persist_metadata` / `_reset_records` 扩展 / `_load_metadata_meta` / `_write_metadata_meta`。
  - [ ] `_execute_locked` 调用 `_execute_metadata`，失败隔离。
  - [ ] 详情页状态行、错误与日志。
- [ ] README：功能、配置表、同步方式、数据表、FAQ、说明中的「不生成 nfo/封面/字幕」改为已支持。
- [ ] `package.v3.json` 描述与 history 文案（版本号等用户确认后再改）。

## 测试

- [ ] `tests/v3/gdrivestrm/test_gdrivestrm_metadata_mapper.py`
- [ ] `tests/v3/gdrivestrm/test_gdrivestrm_download.py`
- [ ] `tests/v3/gdrivestrm/test_gdrivestrm_metadata_syncer.py`
- [ ] 扩展 `test_gdrivestrm_contract.py`：新表/配置键/禁用 import。
- [ ] 全量：`python -m pytest tests/v3/gdrivestrm -q`

## 验收

- [ ] 模拟树（视频 + nfo + jpg + srt + 快捷方式）与 fake 下载传输层跑通全量/事件。
- [ ] 幂等、清理、接管、失败隔离逐项断言。
- [ ] `python ./.trellis/scripts/task.py validate 12-11-gdrivestrm-metadata-download` 通过。

## 风险与回滚

- 首次开启会批量下载；README 提示先用生效目录圈定媒体库。
- 授权失效：仅元数据阶段失败，STRM 正常。
- 回滚插件目录；新增表可保留，旧版本不读取。
