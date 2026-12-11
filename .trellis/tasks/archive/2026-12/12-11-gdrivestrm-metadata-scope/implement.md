# GDriveStrm 元数据下载与生效目录过滤 — 执行计划

## 顺序

1. `12-11-gdrivestrm-effective-dirs`（先落过滤语义，圈定下载范围，避免先批量下载再过滤）。
2. `12-11-gdrivestrm-metadata-download`（在过滤后的目标集合上做下载）。
3. 父任务组合回归、文档与发布清单。

两个子任务可并行开发，但合并前必须按上述顺序验证；父任务不与子任务争用同一分支（均在 `main`）。

## 阶段 1：生效目录过滤（子任务 A）

- [ ] 新增 `path_scope.py`，迁移 — 不改变 — 前缀解析与匹配语义。
- [ ] `strm_notify.py` 改为复用 `path_scope`，保留导出符号。
- [ ] `_normalize_config` / `get_form` / 默认值新增 `scope_prefixes`。
- [ ] `strm_mapper.build_targets(..., scopes=())` 与 `StrmSyncer.apply_changes(..., scopes=())` 接入过滤。
- [ ] `_execute_locked` 把 `self._scope_prefixes` 传给整树与事件两条路径。
- [ ] 单测：段匹配、空配置、事件 added/updated/removed 过滤、清理收敛。
- [ ] README 配置表与说明。

验证：`python -m pytest tests/v3/gdrivestrm -q`

## 阶段 2：元数据下载（子任务 B）

- [ ] `metadata_mapper.py`：默认后缀、解析、`MetadataTarget`、`build_metadata_targets(..., scopes=())`。
- [ ] `gdrive_download.py`：token 刷新、流式下载、重试、原子写、停止信号。
- [ ] `metadata_syncer.py`：full_sync / apply_changes、差量、清理、统计。
- [ ] 新增 `MetadataRecord` / `MetadataMeta` 并加入 `get_database_models()`。
- [ ] `_normalize_config` / `get_form` 新增 `metadata_enabled`、`metadata_extensions`、`source_plugin_id`。
- [ ] `_execute_locked` 接入元数据阶段；持久化与 `MetadataMeta`。
- [ ] 详情页状态与错误；README 功能/配置/FAQ。
- [ ] 单测：mapper、downloader（fake transport）、syncer（临时目录）、契约。

验证：`python -m pytest tests/v3/gdrivestrm -q`

## 阶段 3：组合回归（父任务）

- [ ] 用同一棵含 `mkv + nfo + jpg + srt`、含范围内/范围外目录的模拟树跑全量同步。
- [ ] 断言：范围外零文件；范围内 STRM 与元数据齐全；重复同步幂等。
- [ ] 删除源节点后清理；关闭清理后保留。
- [ ] 事件增量、定时同步、立即同步、全量同步四条入口冒烟。
- [ ] 授权缺失、429、超时三种失败场景不影响 STRM 成功状态。
- [ ] `python ./.trellis/scripts/task.py validate <task>` 对三个任务均通过。
- [ ] README / `package.v3.json` 文案统一（版本号用户确认后再改）。

## 评审门

- 每个子任务完成前：`trellis-check` 或等价人工审查（规范、测试、跨层数据流）。
- 合并顺序：子任务 A → 子任务 B → 父任务回归。
- 任何 schema、配置键、API 变更必须在父子 PRD/design 同步更新后再实现。

## 回滚点

- A 完成后：只回退 `path_scope.py` 与调用点，元数据未开始。
- B 完成后：回退插件目录；新增表可保留（旧版本不读取）。
- 发布前保留一次 `git diff` 全量审查，确认无版本号被自行 bump。
