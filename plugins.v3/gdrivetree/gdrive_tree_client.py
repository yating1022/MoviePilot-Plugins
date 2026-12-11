"""Google Drive 目录树抓取与变更订阅客户端。

负责 OAuth 刷新、``files.list`` 全量分页，以及 ``changes.watch`` /
``channels.stop`` 的变更通知订阅；不依赖 MoviePilot 宿主。
HTTP 传输层可在测试中注入，默认延迟导入 ``httpx2``，回退 ``httpx``。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from .errors import (
    GDriveTreeAuthError,
    GDriveTreeCancelled,
    GDriveTreeChangesTruncated,
    GDriveTreeError,
)
from .tree_builder import FOLDER_MIME, SHORTCUT_MIME

TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_API = "https://www.googleapis.com/drive/v3"
SCOPE_DRIVE = "https://www.googleapis.com/auth/drive"

ROOT_FIELDS = "id,name,mimeType,driveId,parents,shortcutDetails"
FILE_FIELDS = (
    "id,name,mimeType,parents,size,modifiedTime,createdTime,"
    "md5Checksum,trashed,driveId,shortcutDetails"
)
RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_RETRIES = 3

CHANGE_FILE_FIELDS = (
    "id,name,mimeType,parents,size,modifiedTime,createdTime,"
    "md5Checksum,trashed,driveId,shortcutDetails"
)
CHANGE_LIST_FIELDS = (
    "nextPageToken,newStartPageToken,"
    f"changes(changeType,fileId,removed,time,file({CHANGE_FILE_FIELDS}))"
)


@dataclass(frozen=True, slots=True)
class RootInfo:
    """解析后的树根信息。"""

    file_id: str
    name: str
    drive_id: str
    corpora: str


class _HttpxTransport:
    """基于 httpx2（缺失时回退 httpx）的同步传输层。"""

    def __init__(self, timeout: float) -> None:
        try:
            import httpx2 as httpx  # type: ignore[import-not-found]
        except ImportError:  # pragma: no cover - 宿主通常提供 httpx2
            import httpx  # type: ignore[no-redef]
        self._client = httpx.Client(timeout=timeout)

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        """发送一次同步 HTTP 请求。"""
        return self._client.request(
            method=method,
            url=url,
            params=params,
            data=data,
            headers=headers,
        )

    def close(self) -> None:
        """关闭底层连接池。"""
        self._client.close()


def _to_int(value: Any, default: int) -> int:
    """把配置值转成整数并做下限保护。"""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


class GDriveTreeClient:
    """Google Drive 只读客户端：OAuth 刷新、根解析、全量分页。"""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        timeout: float = 60,
        transport: Optional[Any] = None,
    ) -> None:
        """
        保存凭据并准备传输层；构造期不发网络请求。

        :param client_id: Google OAuth client_id
        :param client_secret: Google OAuth client_secret
        :param refresh_token: 已授权的 refresh_token
        :param timeout: HTTP 超时秒数
        :param transport: 可注入的传输层，需提供 request/close
        """
        self.client_id = str(client_id or "").strip()
        self.client_secret = str(client_secret or "").strip()
        self.refresh_token = str(refresh_token or "").strip()
        self.timeout = max(5.0, float(timeout or 60))
        self._transport = transport or _HttpxTransport(self.timeout)
        self._access_token = ""
        self._expires_at = 0.0
        self._token_lock = threading.RLock()

    # ------------------------------------------------------------------
    # OAuth2
    # ------------------------------------------------------------------
    def refresh_access_token(
        self,
        force: bool = False,
        stop_event: Optional[Any] = None,
    ) -> str:
        """
        刷新并缓存 access_token。

        :param force: 忽略缓存强制刷新
        :param stop_event: 可选中止事件
        :return: 可用 access_token
        :raises GDriveTreeAuthError: 凭据缺失或 Google 拒绝刷新
        """
        with self._token_lock:
            now = time.monotonic()
            if not force and self._access_token and now < self._expires_at:
                return self._access_token
            if not self.refresh_token:
                raise GDriveTreeAuthError(
                    "尚未配置 refresh_token，请先在 GDriveStorage 完成 Google 授权"
                )
            if not self.client_id or not self.client_secret:
                raise GDriveTreeAuthError(
                    "GDriveStorage 缺少 client_id/client_secret，请先完成配置"
                )
            payload = {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": self.refresh_token,
                "grant_type": "refresh_token",
            }
            try:
                response = self._request(
                    "POST",
                    TOKEN_URL,
                    data=payload,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    auth=False,
                    retry=True,
                    stop_event=stop_event,
                )
            except GDriveTreeError as err:
                raise GDriveTreeAuthError(
                    f"刷新 access_token 失败，refresh_token 可能已失效：{err}"
                ) from err
            data = self._json(response)
            access_token = str(data.get("access_token") or "")
            if not access_token:
                raise GDriveTreeAuthError(
                    "Google 未返回 access_token，refresh_token 可能已失效"
                )
            expires_in = _to_int(data.get("expires_in"), 3600)
            self._access_token = access_token
            self._expires_at = time.monotonic() + max(60, expires_in - 60)
            return access_token

    # ------------------------------------------------------------------
    # Drive 读取
    # ------------------------------------------------------------------
    def get_file(self, file_id: str, fields: str = ROOT_FIELDS) -> Dict[str, Any]:
        """
        读取单个文件/文件夹元数据。

        :param file_id: 文件 ID；``root`` 表示账号根
        :param fields: 需要的字段
        :return: 元数据字典
        """
        response = self._request(
            "GET",
            f"{DRIVE_API}/files/{quote(str(file_id), safe='')}",
            params={"fields": fields, "supportsAllDrives": "true"},
        )
        return self._json(response)

    def resolve_root(
        self,
        root_folder_id: str,
        fallback_name: str = "",
    ) -> RootInfo:
        """
        解析配置的根目录，处理 ``root`` 别名、快捷方式和共享盘。

        :param root_folder_id: GDriveStorage 的 root_folder_id
        :param fallback_name: 元数据缺少名称时使用的显示名
        :return: 真实根 ID、名称与 corpora
        """
        current = str(root_folder_id or "root").strip() or "root"
        seen: set[str] = set()
        meta: Dict[str, Any] = {}
        for _ in range(4):
            if current in seen:
                raise GDriveTreeError("根目录快捷方式形成循环，无法解析")
            seen.add(current)
            try:
                meta = self.get_file(current)
            except GDriveTreeError as err:
                if err.status_code in (403, 404):
                    raise GDriveTreeError(
                        f"根目录无法访问（ID={current}）：{err}；"
                        "请检查 GDriveStorage 的 root_folder_id 与共享盘权限",
                        status_code=err.status_code,
                    ) from err
                raise
            if str(meta.get("mimeType") or "") != SHORTCUT_MIME:
                break
            target = str((meta.get("shortcutDetails") or {}).get("targetId") or "")
            if not target:
                raise GDriveTreeError("根目录是快捷方式，但缺少 targetId")
            current = target
        else:
            raise GDriveTreeError("根目录快捷方式层级过深，无法解析")

        file_id = str(meta.get("id") or current)
        mime_type = str(meta.get("mimeType") or "")
        if mime_type and mime_type != FOLDER_MIME:
            raise GDriveTreeError(
                f"根目录不是文件夹（ID={file_id}，mimeType={mime_type}）；"
                "请把 GDriveStorage 的 root_folder_id 指向文件夹"
            )
        drive_id = str(meta.get("driveId") or "")
        return RootInfo(
            file_id=file_id,
            name=str(meta.get("name") or fallback_name or "/"),
            drive_id=drive_id,
            # 没有 driveId 时用 allDrives：既覆盖「我的云端硬盘」，也覆盖
            # 「共享给我」的文件夹和用户可访问的共享盘，避免只抓到根节点。
            corpora="drive" if drive_id else "allDrives",
        )

    def list_all(
        self,
        *,
        corpora: str = "user",
        drive_id: str = "",
        include_trashed: bool = False,
        max_pages: int = 2000,
        max_files: Optional[int] = None,
        stop_event: Optional[Any] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """
        分页拉取可枚举范围内的全部文件元数据。

        :param corpora: ``user`` 或 ``drive``
        :param drive_id: 共享盘 ID（corpora=drive 时必填）
        :param include_trashed: 是否包含回收站文件
        :param max_pages: 最大页数保护
        :param max_files: 最大文件数保护（在分页过程中提前中止）
        :param stop_event: 可选 ``threading.Event``，置位后中止
        :return: (文件元数据列表, 请求页数)
        """
        if corpora == "drive" and not drive_id:
            raise GDriveTreeError("共享盘模式缺少 driveId，无法列举文件")
        files: List[Dict[str, Any]] = []
        pages = 0
        page_token: Optional[str] = None
        seen_tokens: set[str] = set()
        max_pages = max(1, int(max_pages or 1))

        while True:
            if stop_event is not None and stop_event.is_set():
                raise GDriveTreeCancelled("刷新已被主动中止")
            if pages >= max_pages:
                raise GDriveTreeError(
                    f"分页超过上限 {max_pages} 页，已中止；请缩小根目录范围或调大 max_pages"
                )
            params: Dict[str, Any] = {
                "fields": f"nextPageToken,incompleteSearch,files({FILE_FIELDS})",
                "pageSize": 1000,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if corpora == "drive":
                params["corpora"] = "drive"
                params["driveId"] = drive_id
            elif corpora == "allDrives":
                params["corpora"] = "allDrives"
            else:
                params["corpora"] = "user"
            if not include_trashed:
                params["q"] = "trashed = false"
            if page_token:
                params["pageToken"] = page_token
            response = self._request(
                "GET", f"{DRIVE_API}/files", params=params, stop_event=stop_event
            )
            data = self._json(response)
            if data.get("incompleteSearch"):
                raise GDriveTreeError(
                    "Google Drive 返回不完整的搜索结果（incompleteSearch=true），"
                    "本次快照可能缺失节点，已中止"
                )
            pages += 1
            for raw in data.get("files") or []:
                if not isinstance(raw, dict):
                    continue
                if not include_trashed and raw.get("trashed"):
                    continue
                files.append(raw)
            if max_files is not None and len(files) > max_files:
                raise GDriveTreeError(
                    f"文件数超过上限 {max_files}，已中止；请缩小根目录范围或调大 max_nodes"
                )
            next_token = data.get("nextPageToken")
            if not next_token:
                return files, pages
            token_text = str(next_token)
            if token_text in seen_tokens:
                raise GDriveTreeError("Google Drive 分页令牌重复，已中止以避免死循环")
            seen_tokens.add(token_text)
            page_token = token_text

    def find_child(self, parent_id: str, name: str) -> Optional[Dict[str, Any]]:
        """
        在指定目录下按名称查找子项（用于归档记录只提供路径时补元数据）。

        :param parent_id: 父目录 ID
        :param name: 文件/目录名
        :return: 元数据；不存在返回 None
        """
        query = (
            f"'{self._escape_query(parent_id)}' in parents "
            f"and name = '{self._escape_query(name)}' and trashed = false"
        )
        params: Dict[str, Any] = {
            "q": query,
            "fields": f"files({FILE_FIELDS})",
            "pageSize": 100,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "corpora": "allDrives",
        }
        data = self._json(
            self._request("GET", f"{DRIVE_API}/files", params=params)
        )
        files = data.get("files") or []
        for item in files:
            if isinstance(item, dict):
                return item
        return None

    @staticmethod
    def _escape_query(value: Any) -> str:
        """转义 Drive 查询字符串中的反斜杠和单引号。"""
        return str(value).replace("\\", "\\\\").replace("'", "\\'")

    def list_children(
        self,
        parent_id: str,
        *,
        max_pages: int = 5,
        stop_event: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """
        列出目录直接子项，用于名称容错匹配。

        只按父目录过滤，不按名称过滤；归档路径中的名字与云端名称存在全角/半角、
        空白等差异时，先取回子项再在本地做归一化比较。

        :param parent_id: 父目录 ID
        :param max_pages: 最大分页数，防止异常目录拖慢归档
        :param stop_event: 可选 ``threading.Event``，置位后中止
        :return: 子项元数据列表
        :raises GDriveTreeError: 父目录 ID 为空、分页超限或请求失败
        """
        identifier = str(parent_id or "").strip()
        if not identifier:
            raise GDriveTreeError("列举子项时父目录 ID 为空")
        query = (
            f"'{self._escape_query(identifier)}' in parents "
            "and trashed = false"
        )
        files: List[Dict[str, Any]] = []
        page_token = ""
        seen_tokens: set[str] = set()
        for _ in range(max(1, int(max_pages or 1))):
            if stop_event is not None and stop_event.is_set():
                raise GDriveTreeCancelled("列举子项已被主动中止")
            params: Dict[str, Any] = {
                "q": query,
                "fields": f"nextPageToken,files({FILE_FIELDS})",
                "pageSize": 1000,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                "corpora": "allDrives",
            }
            if page_token:
                params["pageToken"] = page_token
            data = self._json(
                self._request(
                    "GET", f"{DRIVE_API}/files", params=params,
                    stop_event=stop_event,
                )
            )
            for raw in data.get("files") or []:
                if isinstance(raw, dict):
                    files.append(raw)
            next_token = str(data.get("nextPageToken") or "")
            if not next_token:
                return files
            if next_token in seen_tokens:
                raise GDriveTreeError("Google Drive 分页令牌重复，已中止列举子项")
            seen_tokens.add(next_token)
            page_token = next_token
        raise GDriveTreeError(
            f"目录 {identifier} 子项超过 {max_pages} 页，已中止列举"
        )

    # ------------------------------------------------------------------
    # 变更通知订阅
    # ------------------------------------------------------------------
    def get_start_page_token(
        self,
        *,
        drive_id: str = "",
        supports_all_drives: bool = True,
        stop_event: Optional[Any] = None,
    ) -> str:
        """
        获取变更日志起始游标。

        :param drive_id: 共享盘 ID；为空表示用户级
        :param supports_all_drives: 是否声明支持共享盘
        :param stop_event: 可选中止事件
        :return: ``startPageToken``
        :raises GDriveTreeError: Google 未返回游标
        """
        params: Dict[str, Any] = {}
        if drive_id:
            params["driveId"] = drive_id
        if supports_all_drives:
            params["supportsAllDrives"] = "true"
        response = self._request(
            "GET",
            f"{DRIVE_API}/changes/startPageToken",
            params=params,
            stop_event=stop_event,
        )
        data = self._json(response)
        token = str(data.get("startPageToken") or "").strip()
        if not token:
            raise GDriveTreeError("Google 未返回 startPageToken，无法订阅变更通知")
        return token

    def watch_changes(
        self,
        *,
        page_token: str,
        address: str,
        channel_id: str,
        token: str = "",
        expiration_ms: int = 0,
        drive_id: str = "",
        include_items_from_all_drives: bool = True,
        supports_all_drives: bool = True,
        stop_event: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        注册 Google Drive 变更通知渠道。

        :param page_token: ``getStartPageToken`` 返回的游标
        :param address: 中转站 Webhook URL（HTTPS）
        :param channel_id: 本次渠道 ID，续期时必须更换
        :param token: 可选路由 Token，Google 通过 Header 原样回传
        :param expiration_ms: 期望到期时间（毫秒时间戳）
        :param drive_id: 共享盘 ID；为空表示用户级
        :param include_items_from_all_drives: 用户级订阅时包含共享盘条目
        :param supports_all_drives: 是否声明支持共享盘
        :param stop_event: 可选中止事件
        :return: Google 返回的 Channel 字典
        :raises GDriveTreeError: 参数非法或 Google 未返回渠道 ID
        """
        page_token = str(page_token or "").strip()
        address = str(address or "").strip()
        channel_id = str(channel_id or "").strip()
        if not page_token:
            raise GDriveTreeError("changes.watch 缺少 pageToken")
        if not address:
            raise GDriveTreeError("changes.watch 缺少中转站地址")
        if not channel_id or len(channel_id) > 64:
            raise GDriveTreeError("changes.watch 渠道 ID 为空或超过 64 字符")
        params: Dict[str, Any] = {"pageToken": page_token}
        if supports_all_drives:
            params["supportsAllDrives"] = "true"
        if drive_id:
            params["driveId"] = drive_id
        elif include_items_from_all_drives:
            params["includeItemsFromAllDrives"] = "true"
        payload: Dict[str, Any] = {
            "id": channel_id,
            "type": "web_hook",
            "address": address,
        }
        token = str(token or "").strip()
        if token:
            payload["token"] = token[:256]
        if expiration_ms and int(expiration_ms) > 0:
            payload["expiration"] = int(expiration_ms)
        response = self._request(
            "POST",
            f"{DRIVE_API}/changes/watch",
            params=params,
            data=json.dumps(payload, ensure_ascii=False),
            headers={"Content-Type": "application/json; charset=UTF-8"},
            stop_event=stop_event,
        )
        data = self._json(response)
        if not str(data.get("id") or "").strip():
            raise GDriveTreeError("Google 未返回 webhook 渠道 ID")
        return data

    def stop_channel(
        self,
        *,
        channel_id: str,
        resource_id: str,
        stop_event: Optional[Any] = None,
    ) -> None:
        """
        停止一个变更通知渠道。

        :param channel_id: 渠道 ID
        :param resource_id: Google 返回的 resourceId
        :param stop_event: 可选中止事件
        :raises GDriveTreeError: 参数缺失或请求失败
        """
        channel_id = str(channel_id or "").strip()
        resource_id = str(resource_id or "").strip()
        if not channel_id or not resource_id:
            raise GDriveTreeError("停止渠道缺少 channel_id 或 resource_id")
        payload = {"id": channel_id, "resourceId": resource_id}
        self._request(
            "POST",
            f"{DRIVE_API}/channels/stop",
            data=json.dumps(payload, ensure_ascii=False),
            headers={"Content-Type": "application/json; charset=UTF-8"},
            stop_event=stop_event,
        )

    def list_changes(
        self,
        *,
        page_token: str,
        page_size: int = 1000,
        max_pages: int = 20,
        stop_event: Optional[Any] = None,
    ) -> Tuple[List[Dict[str, Any]], str]:
        """
        拉取变更日志分页。

        :param page_token: ``getStartPageToken`` 或上次的 ``newStartPageToken``
        :param page_size: 每页条数，最大 1000
        :param max_pages: 最大页数保护
        :param stop_event: 可选中止事件
        :return: ``(changes, newStartPageToken)``
        :raises GDriveTreeChangesTruncated: 分页超限或响应结构不完整，需回退全量
        :raises GDriveTreeError: 游标为空
        """
        token = str(page_token or "").strip()
        if not token:
            raise GDriveTreeError("changes.list 缺少 pageToken")
        size = max(1, min(1000, int(page_size or 1000)))
        pages = max(1, int(max_pages or 1))
        changes: List[Dict[str, Any]] = []
        seen_tokens: set[str] = set()
        for _ in range(pages):
            if stop_event is not None and stop_event.is_set():
                raise GDriveTreeCancelled("拉取变更已被主动中止")
            params: Dict[str, Any] = {
                "pageToken": token,
                "pageSize": size,
                "includeRemoved": "true",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                "spaces": "drive",
                "fields": CHANGE_LIST_FIELDS,
            }
            data = self._json(
                self._request(
                    "GET",
                    f"{DRIVE_API}/changes",
                    params=params,
                    stop_event=stop_event,
                )
            )
            for item in data.get("changes") or []:
                if isinstance(item, dict):
                    changes.append(item)
            next_token = str(data.get("nextPageToken") or "")
            if next_token:
                if next_token in seen_tokens:
                    raise GDriveTreeChangesTruncated(
                        "changes.list 分页令牌重复，已中止"
                    )
                seen_tokens.add(next_token)
                token = next_token
                continue
            new_start = str(data.get("newStartPageToken") or "")
            if not new_start:
                raise GDriveTreeChangesTruncated(
                    "changes.list 未返回 newStartPageToken"
                )
            return changes, new_start
        raise GDriveTreeChangesTruncated(
            f"changes.list 超过 {pages} 页，已中止；请缩小范围或提高上限"
        )

    def close(self) -> None:
        """关闭传输层。"""
        try:
            self._transport.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Any] = None,
        headers: Optional[Dict[str, str]] = None,
        auth: bool = True,
        retry: bool = True,
        stop_event: Optional[Any] = None,
    ) -> Any:
        """发送请求；网络错误/401/429/5xx/403 限流按策略重试。"""
        refreshed = False
        attempt = 0
        while True:
            if stop_event is not None and stop_event.is_set():
                raise GDriveTreeCancelled("刷新已被主动中止")
            request_headers = dict(headers or {})
            if auth:
                request_headers["Authorization"] = (
                    f"Bearer {self.refresh_access_token(stop_event=stop_event)}"
                )
            try:
                response = self._transport.request(
                    method,
                    url,
                    params=params,
                    data=data,
                    headers=request_headers,
                )
            except Exception as err:
                if retry and attempt < MAX_RETRIES:
                    attempt += 1
                    self._sleep(attempt, stop_event)
                    continue
                raise GDriveTreeError(f"请求 Google Drive 失败：{err}") from err
            status = int(getattr(response, "status_code", 0) or 0)
            if status == 401 and auth and not refreshed:
                refreshed = True
                self.refresh_access_token(force=True, stop_event=stop_event)
                continue
            retryable = status in RETRY_STATUS or self._is_rate_limited(response)
            if retryable and retry and attempt < MAX_RETRIES:
                attempt += 1
                self._sleep(attempt, stop_event)
                continue
            if status >= 400:
                self._raise_for_response(response)
            return response

    @staticmethod
    def _sleep(attempt: int, stop_event: Optional[Any]) -> None:
        """指数退避；可中止时用 Event.wait。"""
        delay = min(2 ** attempt, 8)
        if stop_event is not None:
            if stop_event.wait(delay):
                raise GDriveTreeCancelled("刷新已被主动中止")
        else:
            time.sleep(delay)

    @staticmethod
    def _is_rate_limited(response: Any) -> bool:
        """判断 403 是否为限流/后端瞬时错误。"""
        if int(getattr(response, "status_code", 0) or 0) != 403:
            return False
        try:
            payload = response.json()
        except Exception:
            return False
        if not isinstance(payload, dict):
            return False
        error = payload.get("error")
        if isinstance(error, dict):
            reasons = {
                str(item.get("reason"))
                for item in (error.get("errors") or [])
                if isinstance(item, dict) and item.get("reason")
            }
            if reasons & {"rateLimitExceeded", "userRateLimitExceeded", "backendError"}:
                return True
            message = str(error.get("message") or "").lower()
        else:
            message = str(error or payload.get("error_description") or "").lower()
        return "rate limit" in message or "quota" in message

    def _raise_for_response(self, response: Any) -> None:
        """把 Google 错误响应转换成可读异常。"""
        status = int(getattr(response, "status_code", 0) or 0)
        payload: Dict[str, Any] = {}
        try:
            parsed = response.json()
            if isinstance(parsed, dict):
                payload = parsed
        except Exception:
            payload = {}
        error = payload.get("error")
        reasons: List[str] = []
        if isinstance(error, dict):
            message = str(error.get("message") or "").strip()
            reasons = [
                str(item.get("reason"))
                for item in (error.get("errors") or [])
                if isinstance(item, dict) and item.get("reason")
            ]
        else:
            # OAuth 令牌端点使用 {"error": "invalid_grant", ...}
            message = str(
                error
                or payload.get("error_description")
                or getattr(response, "text", "")
                or ""
            ).strip()
        reason_text = f"（{reasons[0]}）" if reasons else ""
        detail = (message or "Google 未返回错误详情")[:400]
        if status == 401:
            raise GDriveTreeAuthError(
                f"Google Drive 认证失败 HTTP 401{reason_text}：{detail}",
                status_code=status,
            )
        raise GDriveTreeError(
            f"Google Drive 请求失败 HTTP {status}{reason_text}：{detail}",
            status_code=status,
        )

    @staticmethod
    def _json(response: Any) -> Dict[str, Any]:
        """解析响应 JSON；解析失败抛统一错误。"""
        try:
            parsed = response.json()
        except Exception:
            try:
                parsed = json.loads(getattr(response, "text", "") or "{}")
            except Exception as err:
                raise GDriveTreeError("Google Drive 返回了无法解析的响应") from err
        if not isinstance(parsed, dict):
            raise GDriveTreeError("Google Drive 返回的响应不是 JSON 对象")
        return parsed
