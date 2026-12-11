"""Google Drive 元数据下载客户端。

复用 ``GDriveStorage`` 的 OAuth 凭据，通过 ``files/{id}?alt=media`` 流式下载
单个文件；HTTP 传输层可注入，默认延迟导入 ``httpx2``，缺失时回退 ``httpx``。
本模块不依赖 MoviePilot 宿主，也不在导入期发起网络请求。
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence
from urllib.parse import quote

TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_API = "https://www.googleapis.com/drive/v3"
# 可重试的 HTTP 状态：限流与服务端临时故障
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
CHUNK_SIZE = 1024 * 1024
# 下载媒体流需要比普通 API 更长的读超时
DOWNLOAD_TIMEOUT_SECONDS = 300.0
# 默认重试 3 次，指数退避
DEFAULT_RETRY_DELAYS = (1.0, 2.0, 4.0)


class GDriveDownloadError(Exception):
    """元数据下载失败。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = bool(retryable)


class GDriveDownloadAuthError(GDriveDownloadError):
    """授权缺失或 refresh_token 失效。"""


class _Unauthorized(Exception):
    """内部信号：收到 401，需要强制刷新 token 后重试一次。"""


class _HttpxTransport:
    """基于 httpx2（缺失时回退 httpx）的同步传输层。"""

    def __init__(self, timeout: float) -> None:
        try:
            import httpx2 as httpx  # type: ignore[import-not-found]
        except ImportError:  # pragma: no cover - 宿主通常提供 httpx2
            import httpx  # type: ignore[no-redef]
        self._client = httpx.Client(timeout=timeout, follow_redirects=True)

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        """发送一次非流式请求。"""
        return self._client.request(
            method=method, url=url, params=params, data=data, headers=headers
        )

    def stream(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        """发起一次流式请求，返回上下文管理器。"""
        kwargs: Dict[str, Any] = {"params": params, "headers": headers}
        if timeout is not None:
            kwargs["timeout"] = timeout
        return self._client.stream(method, url, **kwargs)

    def close(self) -> None:
        """关闭底层连接池。"""
        self._client.close()


def _discard(path: Path) -> None:
    """静默删除临时文件。"""
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _status_code(response: Any) -> int:
    """读取响应状态码，缺失时按 0 处理。"""
    try:
        return int(getattr(response, "status_code", 0) or 0)
    except (TypeError, ValueError):
        return 0


class GDriveDownloadClient:
    """Google Drive 只读下载客户端。"""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        timeout: float = 60.0,
        transport: Optional[Any] = None,
        retry_delays: Sequence[float] = DEFAULT_RETRY_DELAYS,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """
        保存凭据并准备传输层；构造期不发网络请求。

        :param client_id: Google OAuth client_id
        :param client_secret: Google OAuth client_secret
        :param refresh_token: 已授权的 refresh_token
        :param timeout: HTTP 超时秒数
        :param transport: 可注入传输层，需提供 request/stream/close
        :param retry_delays: 每次重试前的等待秒数
        :param sleep: 测试可注入的等待函数
        """
        self.client_id = str(client_id or "").strip()
        self.client_secret = str(client_secret or "").strip()
        self.refresh_token = str(refresh_token or "").strip()
        self.timeout = max(5.0, float(timeout or 60))
        self._transport = transport or _HttpxTransport(self.timeout)
        self._retry_delays = tuple(float(delay) for delay in retry_delays)
        self._sleep = sleep
        self._access_token = ""
        self._expires_at = 0.0
        self._token_lock = threading.RLock()

    # ------------------------------------------------------------------
    # OAuth2
    # ------------------------------------------------------------------
    def refresh_access_token(
        self, force: bool = False, stop_event: Optional[Any] = None
    ) -> str:
        """
        刷新并缓存 access_token。

        :param force: 忽略缓存强制刷新
        :param stop_event: 可选中止事件
        :return: 可用 access_token
        :raises GDriveDownloadAuthError: 凭据缺失或 Google 拒绝刷新
        :raises InterruptedError: 收到停止信号
        """
        with self._token_lock:
            self._check_stop(stop_event)
            if (
                not force
                and self._access_token
                and time.monotonic() < self._expires_at
            ):
                return self._access_token
            if not self.refresh_token:
                raise GDriveDownloadAuthError(
                    "尚未配置 refresh_token，请先在 GDriveStorage 完成 Google 授权"
                )
            if not self.client_id or not self.client_secret:
                raise GDriveDownloadAuthError(
                    "GDriveStorage 缺少 client_id/client_secret，请先完成配置"
                )
            payload = {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": self.refresh_token,
                "grant_type": "refresh_token",
            }
            attempt = 0
            while True:
                try:
                    response = self._transport.request(
                        "POST",
                        TOKEN_URL,
                        data=payload,
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded"
                        },
                    )
                except InterruptedError:
                    raise
                except Exception as err:
                    if attempt < len(self._retry_delays):
                        self._wait(attempt, stop_event)
                        attempt += 1
                        continue
                    raise GDriveDownloadAuthError(
                        f"刷新 access_token 失败：{err}"
                    ) from err
                status = _status_code(response)
                # 限流/服务端临时故障可重试；其余状态按授权失败处理
                if (
                    status in RETRY_STATUS
                    and attempt < len(self._retry_delays)
                ):
                    self._wait(attempt, stop_event)
                    attempt += 1
                    continue
                break
            if status != 200:
                raise GDriveDownloadAuthError(
                    f"刷新 access_token 失败（HTTP {status}），"
                    "refresh_token 可能已失效，请重新授权 GDriveStorage"
                )
            try:
                data = response.json()
            except Exception as err:
                raise GDriveDownloadAuthError(
                    f"解析 access_token 响应失败：{err}"
                ) from err
            token = str((data or {}).get("access_token") or "").strip()
            if not token:
                raise GDriveDownloadAuthError(
                    "Google 未返回 access_token，refresh_token 可能已失效"
                )
            try:
                expires_in = int((data or {}).get("expires_in") or 3600)
            except (TypeError, ValueError):
                expires_in = 3600
            self._access_token = token
            self._expires_at = time.monotonic() + max(60, expires_in - 60)
            return token

    # ------------------------------------------------------------------
    # 下载
    # ------------------------------------------------------------------
    def download(
        self,
        file_id: str,
        target: Path,
        *,
        stop_event: Optional[Any] = None,
        max_bytes: Optional[int] = None,
    ) -> int:
        """
        流式下载到目标路径，使用固定短临时名 + ``os.replace`` 原子落盘。

        :param file_id: Google Drive 文件 ID
        :param target: 本地目标文件
        :param stop_event: 可选中止事件
        :param max_bytes: 可选体积上限，超出即中止
        :return: 实际写入字节数
        :raises GDriveDownloadError: 下载失败（重试耗尽）
        :raises GDriveDownloadAuthError: 授权失败
        :raises InterruptedError: 收到停止信号
        """
        identifier = str(file_id or "").strip()
        if not identifier:
            raise GDriveDownloadError("缺少 Google Drive 文件 ID")
        path = Path(target)
        self._check_stop(stop_event)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as err:
            raise GDriveDownloadError(f"创建目录失败：{err}") from err
        # 固定短临时名，绝不拼接原文件名：原名可能已接近 255 字节上限
        temporary = path.parent / f".gdrivestrm-meta-{uuid.uuid4().hex}.tmp"
        retries = 0
        refreshed = False
        while True:
            self._check_stop(stop_event)
            try:
                token = self.refresh_access_token(stop_event=stop_event)
                written = self._stream_to(
                    identifier, temporary, token, stop_event, max_bytes
                )
            except _Unauthorized:
                _discard(temporary)
                if refreshed:
                    raise GDriveDownloadAuthError(
                        "下载被拒绝（401），重新授权后仍未通过，"
                        "请重新授权 GDriveStorage"
                    )
                refreshed = True
                self.refresh_access_token(force=True, stop_event=stop_event)
                continue
            except InterruptedError:
                _discard(temporary)
                raise
            except GDriveDownloadError as err:
                _discard(temporary)
                if err.retryable and retries < len(self._retry_delays):
                    self._wait(retries, stop_event)
                    retries += 1
                    continue
                raise
            except Exception as err:
                _discard(temporary)
                if retries < len(self._retry_delays):
                    self._wait(retries, stop_event)
                    retries += 1
                    continue
                raise GDriveDownloadError(f"下载失败：{err}") from err
            try:
                os.replace(temporary, path)
            except OSError as err:
                _discard(temporary)
                raise GDriveDownloadError(f"写入目标文件失败：{err}") from err
            return written

    def close(self) -> None:
        """关闭底层连接池。"""
        close = getattr(self._transport, "close", None)
        if close is not None:
            try:
                close()
            except Exception:  # pragma: no cover - 关闭异常忽略
                pass

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _stream_to(
        self,
        file_id: str,
        temporary: Path,
        token: str,
        stop_event: Optional[Any],
        max_bytes: Optional[int],
    ) -> int:
        """把一个文件的媒体流写入临时文件，返回字节数。"""
        url = f"{DRIVE_API}/files/{quote(file_id, safe='')}"
        headers = {"Authorization": f"Bearer {token}"}
        params = {"alt": "media", "supportsAllDrives": "true"}
        context = self._transport.stream(
            "GET",
            url,
            params=params,
            headers=headers,
            timeout=max(self.timeout, DOWNLOAD_TIMEOUT_SECONDS),
        )
        with context as response:
            status = _status_code(response)
            if status == 401:
                raise _Unauthorized()
            if status in RETRY_STATUS:
                raise GDriveDownloadError(
                    f"Google Drive 下载失败（HTTP {status}）",
                    status_code=status,
                    retryable=True,
                )
            if status != 200:
                raise GDriveDownloadError(
                    f"Google Drive 下载失败（HTTP {status}）",
                    status_code=status,
                )
            written = 0
            with open(temporary, "wb") as handle:
                for chunk in response.iter_bytes(CHUNK_SIZE):
                    self._check_stop(stop_event)
                    if not chunk:
                        continue
                    written += len(chunk)
                    if max_bytes is not None and written > max_bytes:
                        raise GDriveDownloadError(
                            "下载体积超出预期（源大小可能异常），已中止"
                        )
                    handle.write(chunk)
            return written

    def _wait(self, retries: int, stop_event: Optional[Any]) -> None:
        """在重试前等待，可被停止信号打断。"""
        delay = self._retry_delays[retries]
        if delay <= 0:
            self._check_stop(stop_event)
            return
        if stop_event is not None and hasattr(stop_event, "wait"):
            if stop_event.wait(delay):
                raise InterruptedError("下载已中止")
            return
        self._sleep(delay)
        self._check_stop(stop_event)

    @staticmethod
    def _check_stop(stop_event: Optional[Any]) -> None:
        """检查停止信号。"""
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("下载已中止")
