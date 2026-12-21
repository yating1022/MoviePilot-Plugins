# Scenario: STRM 生成通知

## 1. Scope / Trigger

适用于 `plugins.v3/gdrivestrm` 在新增 `.strm` 后向宿主发送通知：

- 新增/修改 `strm_notify.py`、`GDriveStrm._notify_additions`；
- 出现「生成了 STRM 却没有通知」；
- 通知渠道刷屏、或想调整消息卡片文案。

## 2. Signatures

```python
# plugins.v3/gdrivestrm/strm_notify.py
MAX_NOTIFY_GROUPS = 10
MAX_EPISODES_PER_MESSAGE = 12

StrmAddition(rel_path: str, source_path: str, size: int = 0)
StrmGroup(series_dir: str, season_label: str, additions: list[StrmAddition])
StrmMediaInfo(title="", year="", image="", media_type="")
StrmNotification(title: str, text: str, image: str = "")

group_additions(additions: Iterable[StrmAddition]) -> List[StrmGroup]
episode_labels(paths: Iterable[str]) -> List[str]
parse_source_prefixes(raw: Any) -> Tuple[str, ...]
matches_source_prefix(path: str, prefixes: Iterable[str]) -> bool
build_notification(group, media=None, *, file_count=None) -> StrmNotification
load_transfer_media(paths: Iterable[str]) -> Dict[str, StrmMediaInfo]
collect_notifications(additions, *, media_loader=None, max_groups=10,
                      source_prefixes=()) -> List[StrmNotification]

# plugins.v3/gdrivestrm/__init__.py
GDriveStrm._notify_additions(outcome: SyncOutcome) -> None
```

## 3. Contracts

- 只在**新增**（`SyncOutcome.added`）时通知；更新与删除不通知，避免对账时刷屏。
- 分组键是「剧集目录 + 季度目录」：路径形如
  `.../某剧 (2023)/Season 3/E01.mkv` 时，剧集目录是 `Season 3` 的父目录，
  季度标签是该目录名；没有季度目录时季度标签为空串，按所在目录分组。
- 消息类型必须是 `MessageType.Plugin`（插件）。宿主 `check_message` 会按每个
  渠道配置的 `switchs` 过滤消息类型，未勾选「整理入库」的渠道会**静默丢弃**
  `MessageType.Organize`；插件类消息应使用「插件」类型，与 `u115autoupload` 一致。
- 卡片样式不依赖消息类型：渠道只要收到 `image` 就按带图卡片发送；
  `ctype` 不要设置，避免宿主模板覆盖我们拼好的标题正文。
- 海报与标题按目标路径查宿主整理历史（`transferhistory.dest`），
  `title / year / image / type` 直接取记录字段；查不到时退回目录名，通知仍然发出。
- 单条卡片标题形如 `某剧 (2023) 第 3 季 第1-4集 已生成 STRM`：有季度目录且能从
  文件名解析集号时，在季之后追加具体集数描述。集号复用集数解析规则，去重升序；
  单集 `第5集`，连续区间 `第1-4集`，离散用顿号 `第1、3、6集`，混合时折叠
  `第1-2、4、6-8集`。无季度目录或组内无可识别集号时保持原格式
  `某剧 (2023) 第 3 季 已生成 STRM` / `某电影 (2023) 已生成 STRM`。
- 单次同步最多发 `MAX_NOTIFY_GROUPS(10)` 条分组卡片；
  超出的分组合并成一条 `已批量生成 STRM` 汇总。
- 单条卡片最多列 `MAX_EPISODES_PER_MESSAGE(12)` 个集数，超出追加 `等 N 个`。
- 集数优先解析 `SxxExx`，其次 `第N集`、`EPN`；都无法识别时按 `第N个文件` 编号。
- 开关 `notify` 默认关闭；关闭时不构建任何通知。
- 配置 `notify_source_prefixes` 限定通知范围：在分组**之前**按源路径
  （`source_path`，缺失时退回 `rel_path`）过滤。前缀按完整路径段匹配，
  `/媒体库/动漫` 命中 `/媒体库/动漫/X` 但不命中 `/媒体库/动漫2/X`；
  配置为空（含单独的 `/`）表示不过滤。全部未命中时不发消息，只写一条
  INFO 跳过日志。
- 通知失败只写日志，**不得**让同步失败或回滚元数据。
- `load_transfer_media` 的宿主导入失败必须返回空表，不许抛错。

## 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| `notify=false` | 直接返回，不发消息 |
| 本次没有新增 | 直接返回，不发消息 |
| 整理历史查不到该路径 | 用目录名做标题，海报为空，照常发送 |
| 整理历史接口导入失败/抛错 | 整体降级为「无媒体信息」，照常发送 |
| 分组数 > 10 | 前 10 组各发一条，剩余合并成汇总 |
| 单组集数 > 12 | 展示前 12 个并追加 `等 N 个` |
| 组内有季度目录但无法识别集号 | 标题只保留季，如 `某剧 (2023) 第 3 季 已生成 STRM` |
| 无季度目录（电影等） | 标题保持 `某电影 (2023) 已生成 STRM`，不追加集数 |
| 渠道未勾选「插件」消息类型 | 宿主静默丢弃，插件日志仍显示已发送（宿主侧无回执） |
| 新增项全部不在 `notify_source_prefixes` 内 | 不发消息，写 INFO 跳过日志 |
| `post_message` 抛异常 | 记日志并继续发送其余卡片，同步状态不受影响 |

## 5. Good / Base / Bad Cases

- Good：一次同步新增某剧 `Season 3` 的 12 集 →
  一条卡片，标题 `某剧 (2023) 第 3 季 第1-12集 已生成 STRM`，带海报。
- Base：新增 3 部电影（无季度目录）→ 组内按目录分组，季度部分省略。
- Bad：逐个文件发一条消息 → 一次全量同步可能发出上千条，必须分组。

## 6. Tests Required

- `tests/v3/gdrivestrm/test_strm_notify.py`
  - 季度分组、无季度目录分组、集数解析与兜底编号；
  - 有/无媒体信息时的标题与海报；标题集数描述（单集/连续区间/离散/混合/去重排序/无法识别兜底）；集数截断；
  - loader 注入、loader 抛错降级、超过上限的汇总、空输入；
  - 前缀解析规整、按路径段匹配、前缀过滤与全部未命中。
- `tests/v3/gdrivestrm/test_gdrivestrm_runtime.py`
  - `notify=true` 时按季发一条、`notify` 默认关闭；
  - 没有新增时不发。

## 7. Wrong vs Correct

#### Wrong

```python
for item in outcome.added:
    self.post_message(mtype=MessageType.Plugin, title=item.rel_path)
```

#### Correct

```python
messages = collect_notifications(additions)   # 按剧集+季度聚合、有上限
for message in messages:
    self.post_message(
        mtype=MessageType.Plugin,
        title=message.title,
        text=message.text,
        image=message.image or None,
    )
```
