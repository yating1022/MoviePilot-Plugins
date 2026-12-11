# GDriveStrm 现状契约与改造落点（代码证据）

> 调研时间：2026-12-11。所有行号基于当前 `main`；实现前请以实际文件为准。

## 1. 入口与生命周期

- `plugins.v3/gdrivestrm/__init__.py:158` 起为插件类，`plugin_version = "1.2.1"`（版本号由用户决定，不自行 bump）。
- `init_plugin`（`__init__.py:181`）归一化配置并启动单个后台工作线程。
- `get_database_models`（`__init__.py:252`）当前返回 `[StrmMeta, StrmRecord]`。
- `get_form`（`__init__.py:311`）返回配置表单与默认值；现有配置键在 `_normalize_config`（`__init__.py:255`）。

## 2. 同步主链路

- `_execute_locked`（`__init__.py:733` 起）：
  - 校验内容模式/前缀/模板 → 解析输出目录。
  - 输出目录或树插件变化时 `_reset_records()` 并跳过本次清理。
  - `read_snapshot` + `build_targets` 走全量/差量；事件载荷走 `apply_changes`。
  - `_persist(outcome)` 写 `strm_record`；`_write_meta(...)` 写 `strm_meta`。
  - 最后 `_notify_additions(outcome)`。
- 事件入口 `on_plugin_triggered`（`__init__.py:584`）处理 `EventType.PluginTriggered` 的 `tree.changed`，载荷字段 `kind/full/added/updated/removed`。
- 工作线程 `_worker_loop`（`__init__.py:637`）+ `_merge_jobs`（`__init__.py:673`）串行执行并合并短时间事件。

## 3. 纯逻辑模块

### `strm_mapper.py`

- `TreeFile` 字段：`file_id/name/path/size/modified_time/shortcut_target_id`。
- `build_target`（约 300 行）只处理视频后缀，输出 `StrmTarget(rel_path, source_file_id, source_path, url, size, modified_time)`。
- `build_targets(files, root_path, extensions, url_template, content_mode, path_prefix)` 返回 `Dict[rel_path, StrmTarget]`。
- `strip_root_path` 去掉 `tree_meta.root_path`；`is_safe_rel_path` 拒绝 `..`/绝对路径/NUL。

### `strm_syncer.py`

- `StrmSyncer(root, cleanup, stop_event)`；`full_sync(targets, records, verify_content)` 与 `apply_changes(added, updated, removed, root_path, extensions, url_template, records, content_mode, path_prefix)`。
- `_ensure_target` 差量：记录 URL 一致且文件存在则跳过；否则读文件比较，必要时原子写。
- `_remove_record` 只删 `.strm`；`_prune` 自底向上回收空目录。
- 原子写临时名固定为 `.gdrivestrm-<uuid>.tmp`（`_write`），避免 255 字节限制。

### `strm_notify.py`

- `parse_source_prefixes(raw)`（约 78 行）：逗号/分号/换行分隔，补前导 `/`，去尾 `/`，`/` 视为空。
- `matches_source_prefix(path, prefixes)`（约 112 行）：完整路径段匹配；空配置恒 True。
- 这两个函数就是「生效目录」应复用的语义来源。

### `tree_source.py`

- `read_snapshot(database)` 只查 `tree_node` 的 `file_id,name,path,size,modified_time,shortcut_target_id WHERE is_dir=0`。
- 未读取 `mime_type`；元数据后缀判断足够，无需改 SQL。

## 4. 授权复用证据

- GDriveTree `_read_source_config`（`plugins.v3/gdrivetree/__init__.py:2248`）通过 `self.get_config(self._source_plugin_id)` 读取 `client_id/client_secret/refresh_token`。
- GDriveStorage 配置表单包含 `client_id`（`__init__.py:1806`）、`client_secret`（1817）、`refresh_token`（1834）。
- GDriveStorage 下载实现（`gdrive_client.py:1198`）使用 `GET {DRIVE_API}/files/{file_id}` + `alt=media&supportsAllDrives=true`，`stream` + `iter_bytes(1MB)` + 300s 超时，可直接参照。
- GDriveTree 的 httpx2 回退 httpx 传输层在 `gdrive_tree_client.py:57`，可照搬注入式设计。

## 5. 测试基线

- `tests/v3/gdrivestrm/_gdrivestrm_loader.py` 独立加载子模块，避免依赖宿主。
- `test_gdrivestrm_syncer.py` 使用 `tmp_path` 覆盖全量/事件/清理/幂等。
- `test_gdrivestrm_contract.py` 用 AST 检查禁用 import、API envelope 三键、`package.v3.json` 条目。
- 新模块必须能被 `_gdrivestrm_loader.load_module` 加载（不 import 宿主）。

## 6. 改造落点清单

| 目标 | 文件 |
| --- | --- |
| 共享前缀语义 | 新增 `path_scope.py`；`strm_notify.py` 复用 |
| 作用域过滤 | `strm_mapper.build_targets`、`strm_syncer.apply_changes` |
| 元数据映射 | 新增 `metadata_mapper.py` |
| 下载通道 | 新增 `gdrive_download.py` |
| 元数据同步 | 新增 `metadata_syncer.py` |
| 记录表 | `__init__.py` 新增 `MetadataRecord`/`MetadataMeta` |
| 配置/表单/详情页 | `__init__.py` |
| 文档/发布 | `README.md`、`package.v3.json`（版本号用户决定） |
