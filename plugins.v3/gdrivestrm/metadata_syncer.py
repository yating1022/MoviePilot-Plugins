"""把目录树中的元数据文件对账下载到 STRM 输出目录。

只依赖标准库与 ``metadata_mapper``；下载器与输出根以依赖注入方式提供，
便于在临时目录中使用假下载器做单元测试。
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Tuple

from .gdrive_download import GDriveDownloadAuthError, GDriveDownloadError
from .metadata_mapper import (
    MetadataTarget,
    build_metadata_target,
    is_metadata_name,
)
from .path_scope import matches_path_prefix
from .strm_mapper import TreeFile, extension_of

# 实际下载体积保护：允许源大小 10% + 1MB 的偏差
_SIZE_TOLERANCE_RATIO = 1.1
_SIZE_TOLERANCE_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class MetadataRecordData:
    """已下载元数据的记录。"""

    rel_path: str
    source_file_id: str
    source_path: str
    size: int = 0
    modified_time: float = 0.0


@dataclass
class MetadataOutcome:
    """一次元数据同步的结果，调用方据此持久化记录。"""

    added: List[MetadataRecordData] = field(default_factory=list)
    updated: List[MetadataRecordData] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    skipped: int = 0
    errors: List[str] = field(default_factory=list)
    cancelled: bool = False
    downloaded_bytes: int = 0


@dataclass(frozen=True, slots=True)
class _Verdict:
    """单个目标的差量判定。"""

    action: str  # skip / adopt / download / error
    record: Optional[MetadataRecordData] = None
    error: str = ""


class MetadataSyncer:
    """元数据文件系统同步器。"""

    def __init__(
        self,
        root: Path,
        downloader: Any,
        *,
        cleanup: bool = True,
        max_workers: int = 4,
        stop_event: Optional[threading.Event] = None,
        progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        """
        :param root: STRM 输出根目录（元数据与 .strm 同根）
        :param downloader: 提供 ``download(file_id, target, stop_event, max_bytes)``
        :param cleanup: 是否删除源已消失的记录文件
        :param max_workers: 全量同步的并发下载数
        :param stop_event: 可选停止信号
        :param progress: 进度回调，收到 done/total/新增/更新/跳过/错误/流量
        """
        self.root = Path(root)
        self.downloader = downloader
        self.cleanup = bool(cleanup)
        self.max_workers = max(1, int(max_workers or 1))
        self.stop_event = stop_event
        self.progress = progress

    # ------------------------------------------------------------------
    # 全量 / 事件
    # ------------------------------------------------------------------
    def full_sync(
        self,
        targets: Dict[str, MetadataTarget],
        records: Dict[str, MetadataRecordData],
    ) -> MetadataOutcome:
        """
        按完整目标集合对账：差量下载、清理失效、回收空目录。

        :param targets: rel_path → 元数据目标
        :param records: rel_path → 已有记录
        :return: 同步结果
        """
        outcome = MetadataOutcome()
        pending: List[Tuple[MetadataTarget, Optional[MetadataRecordData]]] = []
        total = len(targets)
        done = 0
        for relative in sorted(targets):
            if self._stopped(outcome):
                _sort_outcome(outcome)
                return outcome
            target = targets[relative]
            verdict = self._inspect(target, records.get(relative))
            if verdict.action == "skip":
                outcome.skipped += 1
            elif verdict.action == "adopt":
                outcome.added.append(self._record_data(target))
            elif verdict.action == "error":
                outcome.errors.append(verdict.error)
            else:
                pending.append((target, verdict.record))
                continue
            done += 1
            self._emit_progress(done, total, outcome)
        if pending:
            self._run_downloads(pending, outcome, total, done)
            if outcome.cancelled:
                _sort_outcome(outcome)
                return outcome
        else:
            self._emit_progress(total, total, outcome)

        for relative in sorted(records):
            if relative in targets:
                continue
            if self._stopped(outcome):
                _sort_outcome(outcome)
                return outcome
            if self.cleanup:
                self._remove_record(relative, outcome)
            else:
                outcome.skipped += 1
        _sort_outcome(outcome)
        return outcome

    def apply_changes(
        self,
        added: Iterable[dict],
        updated: Iterable[dict],
        removed: Iterable[dict],
        *,
        root_path: str,
        extensions: FrozenSet[str],
        records: Dict[str, MetadataRecordData],
        scopes: Iterable[str] = (),
    ) -> MetadataOutcome:
        """
        只处理事件携带的变更节点，不扫描整棵树。

        :param added: 新增节点载荷
        :param updated: 更新节点载荷
        :param removed: 删除节点载荷
        :param root_path: 目录树根路径
        :param extensions: 元数据后缀集合
        :param records: 已有记录，方法内会同步更新
        :param scopes: 生效目录前缀；只过滤新增/更新，删除仍照常清理
        :return: 同步结果
        """
        outcome = MetadataOutcome()
        by_file, by_path = self._build_indexes(records)

        for node in added:
            if self._stopped(outcome):
                _sort_outcome(outcome)
                return outcome
            if not _is_file_node(node):
                continue
            path = str(node.get("path") or "")
            if not matches_path_prefix(path, scopes):
                continue
            if not is_metadata_name(
                str(node.get("name") or "") or path, extensions
            ):
                # 非元数据节点没有历史记录，无需清理
                continue
            self._apply_node(
                node,
                root_path,
                extensions,
                records,
                by_file,
                by_path,
                outcome,
            )

        for node in updated:
            if self._stopped(outcome):
                _sort_outcome(outcome)
                return outcome
            if not _is_file_node(node):
                continue
            path = str(node.get("path") or "")
            if not matches_path_prefix(path, scopes):
                continue
            if not is_metadata_name(
                str(node.get("name") or "") or path, extensions
            ):
                self._remove_matches(node, records, by_file, by_path, outcome)
                continue
            self._apply_node(
                node,
                root_path,
                extensions,
                records,
                by_file,
                by_path,
                outcome,
            )

        for node in removed:
            if self._stopped(outcome):
                _sort_outcome(outcome)
                return outcome
            self._remove_matches(
                node, records, by_file, by_path, outcome, only_cleanup=True
            )
        _sort_outcome(outcome)
        return outcome

    # ------------------------------------------------------------------
    # 内部：应用单个节点
    # ------------------------------------------------------------------
    def _apply_node(
        self,
        node: dict,
        root_path: str,
        extensions: FrozenSet[str],
        records: Dict[str, MetadataRecordData],
        by_file: Dict[str, List[str]],
        by_path: Dict[str, List[str]],
        outcome: MetadataOutcome,
    ) -> None:
        """把单个新增/更新节点下载到磁盘并维护索引。"""
        path = str(node.get("path") or "")
        target = build_metadata_target(
            _tree_file(node), root_path, extensions
        )
        if target is None:
            outcome.errors.append(f"{path}: 无法映射为元数据目标")
            return
        # 同一文件 ID 改名/移动：先移除旧路径
        for old_relative in list(by_file.get(target.source_file_id, [])):
            if old_relative == target.rel_path:
                continue
            old = records.get(old_relative)
            if old is None or not self.cleanup:
                continue
            if not self._remove_record(old_relative, outcome):
                continue
            records.pop(old_relative, None)
            self._unindex(old_relative, old, by_file, by_path)
        old = records.get(target.rel_path)
        # 同一路径被新的文件 ID 替换：旧记录不再代表该文件，但本地文件仍是
        # 本插件记录的，可以安全覆盖；强制下载，避免按 size/mtime 误跳过或
        # 被「未记录同名文件」规则拒绝。
        replaced = (
            old is not None and old.source_file_id != target.source_file_id
        )
        record = self._ensure_target(target, old, outcome, force=replaced)
        if record is not None:
            if replaced and record.source_file_id != old.source_file_id:
                self._unindex(target.rel_path, old, by_file, by_path)
            records[target.rel_path] = record
            self._index_record(target.rel_path, record, by_file, by_path)

    def _ensure_target(
        self,
        target: MetadataTarget,
        record: Optional[MetadataRecordData],
        outcome: MetadataOutcome,
        *,
        force: bool = False,
    ) -> Optional[MetadataRecordData]:
        """确保单个目标存在且为最新版本，返回最新记录。

        :param force: 跳过差量判定直接下载（同路径换文件 ID 时使用）
        """
        verdict = self._inspect(target, record, force=force)
        if verdict.action == "skip":
            outcome.skipped += 1
            return record
        if verdict.action == "error":
            outcome.errors.append(verdict.error)
            return record
        if verdict.action == "adopt":
            data = self._record_data(target)
            outcome.added.append(data)
            return data
        try:
            written = self._download_one(target)
        except InterruptedError:
            outcome.cancelled = True
            return record
        except GDriveDownloadAuthError:
            # 授权问题需要让整次元数据阶段失败，由调用方给出可读提示
            raise
        except GDriveDownloadError as err:
            outcome.errors.append(f"{target.rel_path}: {err}")
            return record
        except Exception as err:  # pragma: no cover - 防御性兜底
            outcome.errors.append(f"{target.rel_path}: 下载失败 {err}")
            return record
        data = self._record_data(target)
        if record is None:
            outcome.added.append(data)
        else:
            outcome.updated.append(data)
        outcome.downloaded_bytes += int(written or 0)
        return data

    def _inspect(
        self,
        target: MetadataTarget,
        record: Optional[MetadataRecordData],
        *,
        force: bool = False,
    ) -> _Verdict:
        """对一个目标做差量判定，不触发下载。"""
        path = self._absolute(target.rel_path)
        if not self._inside(path):
            return _Verdict("error", record, f"{target.rel_path}: 路径越界，跳过")
        if force:
            # 已确认是本插件记录内文件：换 ID 视为源变化，必须重新下载
            return _Verdict("download", record)
        try:
            exists = path.is_file()
        except OSError as err:
            return _Verdict(
                "error", record, f"{target.rel_path}: 读取本地文件失败 {err}"
            )
        if record is not None:
            unchanged = (
                int(record.size or 0) == int(target.size or 0)
                and abs(
                    float(record.modified_time or 0.0)
                    - float(target.modified_time or 0.0)
                )
                <= 1e-6
            )
            if unchanged and exists:
                return _Verdict("skip", record)
            return _Verdict("download", record)
        if not exists:
            return _Verdict("download", None)
        # 没有记录但本地已有同名文件
        try:
            local_size = int(path.stat().st_size)
        except OSError as err:
            return _Verdict(
                "error", None, f"{target.rel_path}: 读取本地文件失败 {err}"
            )
        if local_size == int(target.size or 0):
            # 大小一致，视为已下载，接管为记录而不覆盖
            return _Verdict("adopt", None)
        return _Verdict(
            "error",
            None,
            f"{target.rel_path}: 存在未记录的同名文件（大小不一致），未覆盖",
        )

    # ------------------------------------------------------------------
    # 内部：并发下载
    # ------------------------------------------------------------------
    def _run_downloads(
        self,
        pending: List[Tuple[MetadataTarget, Optional[MetadataRecordData]]],
        outcome: MetadataOutcome,
        total: int = 0,
        done: int = 0,
    ) -> None:
        """并发下载待处理目标，边完成边更新进度；结果最后统一排序。"""
        executor = ThreadPoolExecutor(
            max_workers=min(self.max_workers, max(1, len(pending)))
        )
        futures: Dict[Any, Tuple[MetadataTarget, Optional[MetadataRecordData]]] = {}
        try:
            for target, record in pending:
                if self._stopped(outcome):
                    break
                future = executor.submit(self._download_one, target)
                futures[future] = (target, record)
            for future in as_completed(futures):
                target, record = futures[future]
                done += 1
                try:
                    written = future.result()
                except InterruptedError:
                    outcome.cancelled = True
                    self._emit_progress(done, total, outcome)
                    continue
                except GDriveDownloadAuthError:
                    self._emit_progress(done, total, outcome)
                    raise
                except GDriveDownloadError as err:
                    outcome.errors.append(f"{target.rel_path}: {err}")
                    self._emit_progress(done, total, outcome)
                    continue
                except Exception as err:  # pragma: no cover - 防御性兜底
                    outcome.errors.append(
                        f"{target.rel_path}: 下载失败 {err}"
                    )
                    self._emit_progress(done, total, outcome)
                    continue
                data = self._record_data(target)
                if record is None:
                    outcome.added.append(data)
                else:
                    outcome.updated.append(data)
                outcome.downloaded_bytes += int(written or 0)
                self._emit_progress(done, total, outcome)
        finally:
            executor.shutdown(wait=True)

    def _emit_progress(
        self,
        done: int,
        total: int,
        outcome: MetadataOutcome,
    ) -> None:
        """把当前进度交给调用方；回调异常不影响同步。"""
        if self.progress is None:
            return
        try:
            self.progress(
                {
                    "done": int(done),
                    "total": int(total),
                    "added": len(outcome.added),
                    "updated": len(outcome.updated),
                    "removed": len(outcome.removed),
                    "skipped": outcome.skipped,
                    "errors": len(outcome.errors),
                    "downloaded_bytes": outcome.downloaded_bytes,
                    "cancelled": outcome.cancelled,
                }
            )
        except Exception:  # pragma: no cover - 进度回调不能拖垮同步
            return

    def _download_one(self, target: MetadataTarget) -> int:
        """下载单个目标，返回写入字节数。"""
        max_bytes: Optional[int] = None
        if int(target.size or 0) > 0:
            max_bytes = (
                int(int(target.size) * _SIZE_TOLERANCE_RATIO)
                + _SIZE_TOLERANCE_BYTES
            )
        return int(
            self.downloader.download(
                target.download_file_id,
                self._absolute(target.rel_path),
                stop_event=self.stop_event,
                max_bytes=max_bytes,
            )
            or 0
        )

    @staticmethod
    def _record_data(target: MetadataTarget) -> MetadataRecordData:
        """由目标构造记录。"""
        return MetadataRecordData(
            rel_path=target.rel_path,
            source_file_id=target.source_file_id,
            source_path=target.source_path,
            size=int(target.size or 0),
            modified_time=float(target.modified_time or 0.0),
        )

    # ------------------------------------------------------------------
    # 内部：记录索引与删除
    # ------------------------------------------------------------------
    def _build_indexes(
        self, records: Dict[str, MetadataRecordData]
    ) -> Tuple[Dict[str, List[str]], Dict[str, List[str]]]:
        """按文件 ID 与源路径建立记录索引。"""
        by_file: Dict[str, List[str]] = {}
        by_path: Dict[str, List[str]] = {}
        for relative, record in records.items():
            by_file.setdefault(record.source_file_id, []).append(relative)
            by_path.setdefault(record.source_path, []).append(relative)
        return by_file, by_path

    @staticmethod
    def _index_record(
        relative: str,
        record: MetadataRecordData,
        by_file: Dict[str, List[str]],
        by_path: Dict[str, List[str]],
    ) -> None:
        """把记录加入索引。"""
        files = by_file.setdefault(record.source_file_id, [])
        if relative not in files:
            files.append(relative)
        paths = by_path.setdefault(record.source_path, [])
        if relative not in paths:
            paths.append(relative)

    @staticmethod
    def _unindex(
        relative: str,
        record: Optional[MetadataRecordData],
        by_file: Dict[str, List[str]],
        by_path: Dict[str, List[str]],
    ) -> None:
        """把记录移出索引。"""
        if record is None:
            return
        for index, key in (
            (by_file, record.source_file_id),
            (by_path, record.source_path),
        ):
            items = index.get(key)
            if not items:
                continue
            remaining = [item for item in items if item != relative]
            if remaining:
                index[key] = remaining
            else:
                index.pop(key, None)

    def _remove_matches(
        self,
        node: dict,
        records: Dict[str, MetadataRecordData],
        by_file: Dict[str, List[str]],
        by_path: Dict[str, List[str]],
        outcome: MetadataOutcome,
        *,
        only_cleanup: bool = False,
    ) -> None:
        """按文件 ID 删除匹配记录；无 ID 时只按路径匹配无 ID 记录。"""
        file_id = str(node.get("file_id") or "")
        source_path = str(node.get("path") or "")
        matches: set = set()
        if file_id:
            for relative in by_file.get(file_id, []):
                record = records.get(relative)
                if record is None:
                    continue
                if record.source_file_id and record.source_file_id != file_id:
                    continue
                matches.add(relative)
        elif source_path:
            for relative in by_path.get(source_path, []):
                record = records.get(relative)
                if record is None or record.source_file_id:
                    continue
                matches.add(relative)
        for relative in list(matches):
            if not self.cleanup:
                if only_cleanup:
                    outcome.skipped += 1
                continue
            record = records.get(relative)
            if not self._remove_record(relative, outcome):
                continue
            records.pop(relative, None)
            self._unindex(relative, record, by_file, by_path)

    def _remove_record(self, relative: str, outcome: MetadataOutcome) -> bool:
        """删除单个记录文件；成功返回 True。"""
        path = self._absolute(relative)
        if not self._inside(path):
            outcome.errors.append(f"{relative}: 路径越界，跳过删除")
            return False
        suffix = extension_of(relative)
        if not suffix or suffix == "strm":
            # 只删除元数据记录；.strm 由 STRM 同步器负责
            outcome.errors.append(f"{relative}: 非元数据文件，跳过删除")
            return False
        try:
            if path.exists():
                path.unlink()
        except OSError as err:
            outcome.errors.append(f"{relative}: 删除失败 {err}")
            return False
        outcome.removed.append(relative)
        self._prune(relative)
        return True

    # ------------------------------------------------------------------
    # 内部：路径与停止信号
    # ------------------------------------------------------------------
    def _absolute(self, relative: str) -> Path:
        """把 POSIX 相对路径转换为绝对路径。"""
        return self.root.joinpath(*PurePosixPath(relative).parts)

    def _inside(self, path: Path) -> bool:
        """判断路径是否位于输出根内。"""
        try:
            root = self.root.resolve()
            return path.resolve().is_relative_to(root)
        except (OSError, ValueError):
            return False

    def _prune(self, relative: str) -> None:
        """自底向上删除空目录，不触碰输出根及其外部。"""
        parent = PurePosixPath(relative).parent
        while str(parent) not in (".", "/", ""):
            if any(part in ("..", "/", "\\") for part in parent.parts):
                return
            candidate = self.root.joinpath(*parent.parts)
            if not self._inside(candidate):
                return
            try:
                candidate.rmdir()
            except OSError:
                return
            parent = parent.parent

    def _stopped(self, outcome: MetadataOutcome) -> bool:
        """检查停止信号。"""
        if self.stop_event is not None and self.stop_event.is_set():
            outcome.cancelled = True
            return True
        return False


def _sort_outcome(outcome: MetadataOutcome) -> None:
    """按 rel_path 稳定排序新增/更新结果，错误也排序保证测试稳定。"""
    outcome.added.sort(key=lambda item: item.rel_path)
    outcome.updated.sort(key=lambda item: item.rel_path)
    outcome.errors.sort()


def _is_file_node(node: Any) -> bool:
    """判断事件节点是否为文件。"""
    return isinstance(node, dict) and not bool(node.get("is_dir"))


def _tree_file(node: dict) -> TreeFile:
    """把事件节点还原为 TreeFile。"""
    return TreeFile(
        file_id=str(node.get("file_id") or ""),
        name=str(node.get("name") or ""),
        path=str(node.get("path") or ""),
        size=int(node.get("size") or 0),
        modified_time=float(node.get("modified_time") or 0.0),
        shortcut_target_id=str(node.get("shortcut_target_id") or ""),
    )
