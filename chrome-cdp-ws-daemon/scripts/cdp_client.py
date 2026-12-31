"""Chrome CDP Daemon 客户端 SDK。

其他 skill 使用示例：

    # 方式1：获取指定 URL 的 cookie
    from cdp_client import get_cookies
    cookies = get_cookies("https://bdp-cn.tuya-inc.com:7799")
    # cookies = {"_csrf": "xxx", "OPS_USER_TOKEN": "yyy", ...}

    # 可选登录态探测：失败时静默返回空 dict，不启动 daemon
    from cdp_client import try_get_cookies
    cookies = try_get_cookies("https://example.com")

    # 方式2：执行任意 CDP 命令
    from cdp_client import cdp_call
    result = cdp_call("Target.getTargets")
    # result = {"targetInfos": [...]}

    # 方式3：获取全部 cookie（不过滤域名）
    from cdp_client import get_all_cookies
    all_cookies = get_all_cookies()

导入本 SDK、查询状态不会启动 daemon，也不会连接 Chrome。
默认情况下，get_cookies/cdp_call 仅连接已运行的 daemon；如需自动启动，显式传 auto_start=True。
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Mapping

# ---------------------------------------------------------------------------
# 路径（与 daemon.py 保持一致）
# ---------------------------------------------------------------------------
DAEMON_BASE_DIR = Path.home() / ".chrome-cdp-daemon"

# daemon.py 的路径（同目录下）
_DAEMON_SCRIPT = str(Path(__file__).resolve().parent / "daemon.py")

# Python 解释器
_PYTHON = os.environ.get("CDP_DAEMON_PYTHON", "") or sys.executable or "python3"

# 短时 Cookie 缓存（内存 + 0600 本地受限文件，默认 60 秒）
_DEFAULT_COOKIE_CACHE_TTL = 60.0
_MEM_COOKIE_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
_MEM_COOKIE_CACHE_LOCK = threading.Lock()
_NON_INSTANCE_DIRS = frozenset({
    "cache",
    "cookie-cache",
    "capture-flows",
    "capture-guides",
    "snapshot-baselines",
})


def _sanitize_instance_segment(value: str) -> str:
    """把实例字段转换成稳定路径片段。"""
    text = "".join(
        ch.lower() if ch.isalnum() else "-"
        for ch in str(value or "").strip()
    )
    text = "-".join(part for part in text.split("-") if part)
    return text[:80] or "default"


def _instance_paths(instance: str = "") -> dict[str, str]:
    """按实例返回 daemon 运行时文件路径。"""
    runtime_dir = DAEMON_BASE_DIR / _sanitize_instance_segment(instance or "default")
    return {
        "dir": str(runtime_dir),
        "socket": str(runtime_dir / ("cdp.ipc.json" if sys.platform == "win32" else "cdp.sock")),
        "pid": str(runtime_dir / "cdp.pid"),
        "log": str(runtime_dir / "cdp.log"),
    }


def _runtime_instance_ids() -> list[str]:
    """只从 runtime 目录枚举已有 daemon 实例，不探测 Chrome、不连接浏览器。"""
    if not DAEMON_BASE_DIR.is_dir():
        return []
    ids: list[str] = []
    try:
        children = sorted(DAEMON_BASE_DIR.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    for item in children:
        if not item.is_dir() or item.name in _NON_INSTANCE_DIRS:
            continue
        if (item / ("cdp.ipc.json" if sys.platform == "win32" else "cdp.sock")).exists() or (item / "cdp.sock").exists() or (item / "cdp.pid").exists():
            ids.append(item.name)
    return ids


def _read_pid_file(pid_path: str) -> int | None:
    """安全读取 PID 文件中的整数进程号。"""
    try:
        raw = Path(pid_path).read_text(encoding="utf-8").strip()
        return int(raw) if raw else None
    except Exception:
        return None


def _is_pid_alive(pid: int | None) -> bool:
    """检查指定进程号是否仍然存活。"""
    if not pid or pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except Exception:
        return False


def _send_to_socket_path(socket_path: str, req: dict, timeout: float = 15) -> dict:
    """直接向指定本地 IPC 端点发送请求；不做实例发现（POSIX 为 Unix Socket，Windows 为回环 TCP）。"""
    payload: dict[str, Any] = req
    if sys.platform == "win32":
        endpoint = json.loads(Path(socket_path).read_text(encoding="utf-8"))
        if not isinstance(endpoint, dict) or endpoint.get("transport") != "tcp":
            raise RuntimeError("invalid Windows IPC endpoint file")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((str(endpoint.get("host") or "127.0.0.1"), int(endpoint["port"])))
        payload = {**req, "_ipc_token": str(endpoint.get("token") or "")}
    else:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(socket_path)
    try:
        sock.sendall(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
        data = b""
        while len(data) < 1024 * 1024:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
            if b"\n" in data:
                break
        return json.loads(data.split(b"\n", 1)[0].decode("utf-8"))
    finally:
        sock.close()


def _discover_instances() -> list[dict[str, Any]]:
    """复用 daemon.py 的实例发现逻辑，避免 SDK 自己猜实例。"""
    try:
        run_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "timeout": 15,
            "check": False,
        }
        if sys.platform == "win32":
            run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            [_PYTHON, _DAEMON_SCRIPT, "instance", "list", "--json"],
            **run_kwargs,
        )
    except Exception as exc:
        raise RuntimeError(f"调用 daemon.py instance list 失败: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(detail or "实例发现失败")
    try:
        payload = json.loads(proc.stdout or "{}")
    except Exception as exc:
        raise RuntimeError(f"实例发现输出不是合法 JSON: {exc}") from exc
    instances = payload.get("instances", [])
    return [item for item in instances if isinstance(item, dict)]


def _find_single_live_runtime_instance() -> str | None:
    """无显式实例时优先检查唯一在线 runtime socket（按真实 socket 与 instance_id 去重），避免每次拉起子进程。"""
    live_by_key: dict[str, str] = {}
    for runtime_id in _runtime_instance_ids():
        paths = _instance_paths(runtime_id)
        sock_path = Path(paths["socket"])
        if not sock_path.exists():
            continue
        real_sock = str(sock_path.resolve())
        try:
            resp = _send_to_socket_path(paths["socket"], {"action": "ping"}, timeout=1.5)
            if resp.get("ok"):
                inst_id = str(resp.get("instance_id") or runtime_id)
                dedup_key = f"inst:{inst_id}" if resp.get("instance_id") else f"sock:{real_sock}"
                live_by_key.setdefault(dedup_key, inst_id)
        except TimeoutError:
            pid = _read_pid_file(paths["pid"])
            if _is_pid_alive(pid):
                dedup_key = f"pid:{pid}" if pid else f"sock:{real_sock}"
                live_by_key.setdefault(dedup_key, runtime_id)
        except Exception:
            continue
    if len(live_by_key) == 1:
        return next(iter(live_by_key.values()))
    return None


def _resolve_instance(instance: str = "") -> str:
    """解析 SDK 本次操作应使用的实例 ID。"""
    chosen = str(instance or os.environ.get("CHROME_CDP_INSTANCE", "") or "").strip()
    if not chosen:
        live_single = _find_single_live_runtime_instance()
        if live_single:
            return live_single
    else:
        paths = _instance_paths(chosen)
        if Path(paths["socket"]).exists():
            try:
                resp = _send_to_socket_path(paths["socket"], {"action": "ping"}, timeout=1.5)
                if resp.get("ok"):
                    return str(resp.get("instance_id") or chosen)
            except TimeoutError:
                if _is_pid_alive(_read_pid_file(paths["pid"])):
                    return chosen
            except Exception:
                pass

    instances = _discover_instances()
    if chosen:
        direct = [item for item in instances if item.get("instance_id") == chosen]
        if direct:
            return str(direct[0]["instance_id"])
        alias_hit = [item for item in instances if chosen in (item.get("aliases") or [])]
        if alias_hit:
            return str(alias_hit[0]["instance_id"])
        if chosen.isdigit():
            by_port = [
                item for item in instances
                if int(item.get("port") or 0) == int(chosen)
            ]
            if len(by_port) == 1:
                return str(by_port[0]["instance_id"])
        paths = _instance_paths(chosen)
        if Path(paths["socket"]).exists() or Path(paths["pid"]).exists():
            return chosen
        raise RuntimeError(f"未找到匹配的 Chrome CDP 实例: {chosen}")
    if not instances:
        raise RuntimeError("未发现可用的 Chrome CDP 实例，请先打开带 CDP 的 Chrome 实例")
    if len(instances) > 1:
        lines = [
            "检测到多个 Chrome CDP 实例，请显式传入 instance 或设置 CHROME_CDP_INSTANCE：",
        ]
        for index, item in enumerate(instances, 1):
            lines.append(
                f"[{index}] {item.get('instance_id', '')} "
                f"port={item.get('port', '')} "
                f"user_data_dir={item.get('user_data_dir', '') or '-'}"
            )
        raise RuntimeError("\n".join(lines))
    return str(instances[0]["instance_id"])


# ---------------------------------------------------------------------------
# 底层通信
# ---------------------------------------------------------------------------
def _send_to_daemon(req: dict, timeout: float = 15, instance: str = "") -> dict:
    """向 daemon 发送一个请求并返回响应。"""
    resolved_instance = _resolve_instance(instance)
    paths = _instance_paths(resolved_instance)
    return _send_to_socket_path(paths["socket"], req, timeout=timeout)


def _dispatch_to_resolved_daemon(req: dict, *, timeout: float = 15, instance: str = "") -> dict:
    """在已知实例 ID 时直接发送请求；若测试 mock 了 _send_to_daemon 则兼容转发。"""
    if _send_to_daemon is not _ORIG_SEND_TO_DAEMON:
        return _send_to_daemon(req, timeout=timeout, instance=instance)
    paths = _instance_paths(instance)
    return _send_to_socket_path(paths["socket"], req, timeout=timeout)


def _daemon_is_running() -> bool:
    """判断默认实例的 daemon 是否正在运行。"""
    return _daemon_is_running_for_instance("")


def _daemon_is_running_for_instance(instance: str = "", *, _resolved: bool = False) -> bool:
    """判断指定实例的 daemon 是否正在运行（存活进程忙碌时不误删 socket/pid）。"""
    resolved_instance = instance if (_resolved and instance) else _resolve_instance(instance)
    paths = _instance_paths(resolved_instance)
    sock_path = Path(paths["socket"])
    pid = _read_pid_file(paths["pid"])
    pid_alive = _is_pid_alive(pid)

    if not sock_path.exists():
        return False
    try:
        resp = _send_to_socket_path(paths["socket"], {"action": "ping"}, timeout=3)
        return bool(resp.get("ok", False))
    except TimeoutError:
        # daemon 正在处理耗时 CDP 请求时，绝不能删除仍在运行进程的 socket/pid
        return pid_alive or (pid is None and sock_path.exists())
    except Exception:
        if pid_alive:
            return True
        # 仅确认进程已死亡时清理残留 socket 与 pid
        try:
            os.unlink(paths["socket"])
        except FileNotFoundError:
            pass
        try:
            os.unlink(paths["pid"])
        except FileNotFoundError:
            pass
        return False


def _start_daemon(instance: str = "") -> None:
    """启动 daemon 进程。"""
    resolved_instance = _resolve_instance(instance)
    if _daemon_is_running_for_instance(resolved_instance, _resolved=True):
        return

    paths = _instance_paths(resolved_instance)
    Path(paths["dir"]).mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["CHROME_CDP_INSTANCE"] = resolved_instance

    popen_kwargs: dict[str, Any] = {
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
        "env": env,
        "close_fds": True,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True
    with open(paths["log"], "a", encoding="utf-8", errors="replace") as log_fp:
        subprocess.Popen(
            [_PYTHON, _DAEMON_SCRIPT, "start", "--instance", resolved_instance],
            stdout=log_fp,
            **popen_kwargs,
        )

    for _ in range(30):
        time.sleep(0.5)
        if _daemon_is_running_for_instance(resolved_instance, _resolved=True):
            return
    raise RuntimeError(f"CDP daemon 启动超时，查看日志: {paths['log']}")


def ensure_daemon(auto_start: bool = False, instance: str = "") -> str:
    """确保 daemon 在运行。

    默认不自动启动后台 daemon，避免仅加载 skill/导入 SDK 就触发 Chrome 授权弹窗。
    只有调用方明确传入 auto_start=True 时，才会拉起 daemon。
    """
    resolved_instance = _resolve_instance(instance)
    if not _daemon_is_running_for_instance(resolved_instance, _resolved=True):
        if not auto_start:
            raise RuntimeError(
                "CDP daemon 未运行。为避免自动触发 Chrome 授权弹窗，"
                "SDK 默认不启动后台 daemon；请先手动运行 daemon.py start/test，"
                "或在本次显式 CDP 操作中传 auto_start=True。"
            )
        _start_daemon(resolved_instance)
    return resolved_instance


_ORIG_ENSURE_DAEMON = ensure_daemon
_ORIG_SEND_TO_DAEMON = _send_to_daemon


# ---------------------------------------------------------------------------
# 短时 Cookie 缓存（内存 + 0600 本地文件）与 TLS 1.2 辅助
# ---------------------------------------------------------------------------
def _cookie_cache_dir() -> Path:
    """返回 Cookie 本地缓存目录路径（权限 0700）。"""
    override = (os.environ.get("CDP_COOKIE_CACHE_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return DAEMON_BASE_DIR / "cookie-cache"


def _cookie_cache_disabled() -> bool:
    """判断是否通过环境变量显式禁用了 Cookie 缓存。"""
    flag = (os.environ.get("CDP_COOKIE_CACHE_DISABLE") or "").strip().lower()
    return flag in {"1", "true", "yes", "on"}


def _effective_cookie_cache_ttl(cache_ttl: float | None) -> float:
    """计算生效的 Cookie 缓存 TTL（秒）；<= 0 表示禁用。"""
    if cache_ttl is not None:
        try:
            return float(cache_ttl)
        except (TypeError, ValueError):
            return 0.0
    raw = (os.environ.get("CDP_COOKIE_CACHE_TTL") or "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            return _DEFAULT_COOKIE_CACHE_TTL
    return _DEFAULT_COOKIE_CACHE_TTL


def _cookie_origin_key(url: str) -> str:
    """将目标 URL 归一化为 scheme://netloc 缓存键。"""
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return str(url or "").strip().lower()


def _cookie_cache_file(instance_key: str, origin_key: str) -> Path:
    """计算指定实例与域名对应的 0600 缓存文件路径。"""
    digest = hashlib.sha256(f"{instance_key}|{origin_key}".encode("utf-8")).hexdigest()[:24]
    return _cookie_cache_dir() / f"cookies_{digest}.json"


def _read_cached_cookies(instance_key: str, url: str, ttl: float) -> dict[str, str] | None:
    """读取未过期的内存或 0600 本地 Cookie 缓存；失败或过期返回 None。"""
    if ttl <= 0:
        return None
    origin_key = _cookie_origin_key(url)
    mem_key = (instance_key or "default", origin_key)
    now = time.time()

    with _MEM_COOKIE_CACHE_LOCK:
        mem_entry = _MEM_COOKIE_CACHE.get(mem_key)
        if mem_entry is not None:
            expires_at = float(mem_entry.get("expires_at") or 0.0)
            cached_at = float(mem_entry.get("cached_at") or 0.0)
            cookies = mem_entry.get("cookies")
            if expires_at > now and (now - cached_at) <= ttl and isinstance(cookies, dict) and cookies:
                return dict(cookies)
            _MEM_COOKIE_CACHE.pop(mem_key, None)

    cache_file = _cookie_cache_file(instance_key or "default", origin_key)
    if not cache_file.is_file():
        return None
    try:
        payload = json.loads(cache_file.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return None
        expires_at = float(payload.get("expires_at") or 0.0)
        cached_at = float(payload.get("cached_at") or 0.0)
        raw_cookies = payload.get("cookies")
        if expires_at <= now or (now - cached_at) > ttl or not isinstance(raw_cookies, dict) or not raw_cookies:
            try:
                cache_file.unlink()
            except OSError:
                pass
            return None
        cookies = {str(k): str(v) for k, v in raw_cookies.items() if str(k).strip() and v is not None}
        if not cookies:
            return None
        with _MEM_COOKIE_CACHE_LOCK:
            _MEM_COOKIE_CACHE[mem_key] = {
                "cached_at": cached_at,
                "expires_at": expires_at,
                "cookies": dict(cookies),
            }
        return dict(cookies)
    except Exception:
        return None


def _write_cached_cookies(instance_key: str, url: str, cookies: dict[str, str], ttl: float) -> None:
    """将 Cookie 写入进程内存与 0600 受限本地缓存文件。"""
    if ttl <= 0 or not cookies:
        return
    origin_key = _cookie_origin_key(url)
    norm_instance = instance_key or "default"
    mem_key = (norm_instance, origin_key)
    now = time.time()
    expires_at = now + ttl
    clean_cookies = {str(k): str(v) for k, v in cookies.items() if str(k).strip() and v is not None}
    if not clean_cookies:
        return

    with _MEM_COOKIE_CACHE_LOCK:
        _MEM_COOKIE_CACHE[mem_key] = {
            "cached_at": now,
            "expires_at": expires_at,
            "cookies": dict(clean_cookies),
        }

    cache_dir = _cookie_cache_dir()
    cache_file = _cookie_cache_file(norm_instance, origin_key)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(cache_dir, 0o700)
        payload = json.dumps(
            {
                "instance": norm_instance,
                "origin": origin_key,
                "cached_at": now,
                "expires_at": expires_at,
                "cookies": clean_cookies,
            },
            ensure_ascii=False,
        )
        fd, tmp_name = tempfile.mkstemp(prefix=".cookies_", suffix=".tmp", dir=str(cache_dir))
        try:
            os.chmod(tmp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(payload)
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, cache_file)
            os.chmod(cache_file, 0o600)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except Exception:
        pass


def clear_cookie_cache(url: str = "", instance: str = "") -> int:
    """清理内存与本地 0600 Cookie 缓存，返回删除的条目数量。"""
    removed = 0
    origin_filter = _cookie_origin_key(url) if url else ""
    inst_filter = str(instance or "").strip()

    with _MEM_COOKIE_CACHE_LOCK:
        for key in list(_MEM_COOKIE_CACHE.keys()):
            k_inst, k_origin = key
            if inst_filter and k_inst != inst_filter:
                continue
            if origin_filter and k_origin != origin_filter:
                continue
            _MEM_COOKIE_CACHE.pop(key, None)
            removed += 1

    cache_dir = _cookie_cache_dir()
    if cache_dir.is_dir():
        for item in cache_dir.glob("cookies_*.json"):
            try:
                if origin_filter or inst_filter:
                    data = json.loads(item.read_text(encoding="utf-8"))
                    if inst_filter and data.get("instance") != inst_filter:
                        continue
                    if origin_filter and data.get("origin") != origin_filter:
                        continue
                item.unlink()
                removed += 1
            except Exception:
                continue
    return removed


def create_tls12_ssl_context(
    *,
    verify: bool = True,
    ca_bundle: str | None = None,
    min_tls_v12: bool = True,
) -> ssl.SSLContext:
    """构造强制 TLS 1.2+ 的 SSLContext，兼容内网网关避免 SSLEOFError。"""
    if verify:
        ctx = ssl.create_default_context(cafile=ca_bundle)
    else:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    if min_tls_v12 and hasattr(ssl, "TLSVersion"):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


try:
    from requests.adapters import HTTPAdapter as _RequestsHTTPAdapter  # type: ignore
except Exception:  # pragma: no cover
    _RequestsHTTPAdapter = object  # type: ignore


class Tls12HttpAdapter(_RequestsHTTPAdapter):  # type: ignore[misc]
    """为 requests.Session 注入 TLS 1.2+ SSLContext 的 HTTPS 适配器。"""

    def __init__(
        self,
        *,
        verify: bool = True,
        ca_bundle: str | None = None,
        min_tls_v12: bool = True,
        **kwargs: Any,
    ) -> None:
        """初始化适配器并保存 TLS 上下文构造参数。"""
        self._tls_verify = verify
        self._tls_ca_bundle = ca_bundle
        self._min_tls_v12 = min_tls_v12
        self._ssl_context = create_tls12_ssl_context(
            verify=verify,
            ca_bundle=ca_bundle,
            min_tls_v12=min_tls_v12,
        )
        super().__init__(**kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> Any:
        """为 urllib3 PoolManager 挂载 TLS 1.2+ SSLContext。"""
        kwargs["ssl_context"] = self._ssl_context
        return super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args: Any, **kwargs: Any) -> Any:
        """为代理连接池同样挂载 TLS 1.2+ SSLContext。"""
        kwargs["ssl_context"] = self._ssl_context
        return super().proxy_manager_for(*args, **kwargs)


def create_http_session(
    *,
    verify: bool = True,
    ca_bundle: str | None = None,
    min_tls_v12: bool = True,
    cookies: Mapping[str, str] | None = None,
) -> Any:
    """创建已挂载 TLS 1.2+ 适配器与可选内存 Cookie 的 requests.Session。"""
    import requests

    session = requests.Session()
    session.verify = ca_bundle if (verify and ca_bundle) else verify
    if callable(getattr(session, "mount", None)):
        session.mount(
            "https://",
            Tls12HttpAdapter(verify=verify, ca_bundle=ca_bundle, min_tls_v12=min_tls_v12),
        )
    if cookies:
        session.cookies.update({str(k): str(v) for k, v in cookies.items()})
    return session


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------
def get_all_cookies(auto_start: bool = False, instance: str = "") -> list[dict]:
    """获取浏览器所有 cookie（跨所有域名）。

    返回原始 cookie 列表，每个元素包含 name, value, domain, path 等字段。

    .. warning::
        此函数返回浏览器全量 cookie（通常 500~1000+ 条）。
        直接将全量 cookie 拼接到 HTTP 请求头会导致 Cookie 头体积过大，
        部分服务器（如 nginx）会返回 400 Bad Request。

        **业务代码中请使用 get_cookies(url)** 只获取目标域名的 cookie，
        而不是直接调用此函数。

        此函数仅适用于 CLI 展示、调试分析等内部场景。
    """
    resolved_instance = ensure_daemon(auto_start=auto_start, instance=instance)
    resp = _dispatch_to_resolved_daemon({"action": "get_cookies"}, instance=resolved_instance)
    if not resp.get("ok"):
        raise RuntimeError(f"get_cookies failed: {resp.get('error', '?')}")
    return resp.get("cookies", [])


def get_cookies(
    url: str,
    auto_start: bool = False,
    instance: str = "",
    *,
    use_cache: bool = True,
    cache_ttl: float | None = None,
) -> dict[str, str]:
    """获取指定 URL 域名的 cookie（支持内存与 0600 短时缓存及显式禁用开关）。

    :param url: 目标 URL，如 "https://bdp-cn.tuya-inc.com:7799"
    :param auto_start: daemon 未运行时是否显式自动启动
    :param instance: 可选 Chrome 实例 ID/alias/端口
    :param use_cache: 是否启用短时缓存（默认 True，传 False 可强制实时读取）
    :param cache_ttl: 缓存有效期（秒）；<= 0 时关闭缓存
    :return: {cookie_name: cookie_value} 字典
    :raises RuntimeError: daemon 不可用或无匹配 cookie
    """
    ttl = _effective_cookie_cache_ttl(cache_ttl)
    rpc_mocked = (ensure_daemon is not _ORIG_ENSURE_DAEMON) or (_send_to_daemon is not _ORIG_SEND_TO_DAEMON)
    cache_enabled = bool(use_cache) and not _cookie_cache_disabled() and ttl > 0 and not rpc_mocked

    cache_instance = str(instance or os.environ.get("CHROME_CDP_INSTANCE", "") or "").strip()
    if cache_enabled:
        if not cache_instance:
            cache_instance = _find_single_live_runtime_instance() or "default"
        cached = _read_cached_cookies(cache_instance, url, ttl)
        if cached:
            return cached

    resolved_instance = ensure_daemon(auto_start=auto_start, instance=instance)
    resp = _dispatch_to_resolved_daemon(
        {"action": "get_cookies_for_url", "url": url},
        instance=resolved_instance,
    )
    if not resp.get("ok"):
        raise RuntimeError(f"get_cookies({url}) failed: {resp.get('error', '?')}")
    raw_cookies = resp.get("cookies", [])
    cookies: dict[str, str] = {}
    for item in raw_cookies:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        if name:
            cookies[name] = str(item.get("value", ""))

    if not cookies:
        raise RuntimeError(f"未读取到 {url} 的 cookie，请确认已在浏览器登录")

    if cache_enabled:
        _write_cached_cookies(resolved_instance, url, cookies, ttl)
        if cache_instance and cache_instance != resolved_instance:
            _write_cached_cookies(cache_instance, url, cookies, ttl)
    return cookies


def try_get_cookies(
    url: str,
    auto_start: bool = False,
    instance: str = "",
    *,
    use_cache: bool = True,
    cache_ttl: float | None = None,
) -> dict[str, str]:
    """尽力获取指定 URL 的 cookie；失败时返回空 dict，便于下游 skill 静默降级。

    该函数仍然遵守 `auto_start=False` 默认值：daemon 未运行时不会自动启动，
    也不会连接 Chrome 或触发授权弹窗。
    """
    try:
        if use_cache is True and cache_ttl is None:
            return get_cookies(url, auto_start=auto_start, instance=instance)
        return get_cookies(
            url,
            auto_start=auto_start,
            instance=instance,
            use_cache=use_cache,
            cache_ttl=cache_ttl,
        )
    except Exception:
        return {}


def get_cookie_header(
    url: str,
    auto_start: bool = False,
    instance: str = "",
    *,
    use_cache: bool = True,
    cache_ttl: float | None = None,
) -> str:
    """获取适合 requests/curl 复用的 Cookie 头值（不含 `Cookie:` 前缀）。"""
    if use_cache is True and cache_ttl is None:
        cookies = get_cookies(url, auto_start=auto_start, instance=instance)
    else:
        cookies = get_cookies(
            url,
            auto_start=auto_start,
            instance=instance,
            use_cache=use_cache,
            cache_ttl=cache_ttl,
        )
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


def try_get_cookie_header(
    url: str,
    auto_start: bool = False,
    instance: str = "",
    *,
    use_cache: bool = True,
    cache_ttl: float | None = None,
) -> str:
    """尽力获取 Cookie 头值；失败时返回空字符串。"""
    try:
        return get_cookie_header(
            url,
            auto_start=auto_start,
            instance=instance,
            use_cache=use_cache,
            cache_ttl=cache_ttl,
        )
    except Exception:
        return ""


def get_storage(
    key: str = "",
    storage: str = "local",
    target: str = "active",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """读取指定页面的 localStorage 或 sessionStorage。

    :param key: 为空时返回全部 key；非空时只返回指定 key
    :param storage: "local" 或 "session"
    :param target: 页面标识，默认 active
    :param auto_start: daemon 未运行时是否显式自动启动
    """
    resolved_instance = ensure_daemon(auto_start=auto_start, instance=instance)
    resp = _dispatch_to_resolved_daemon({
        "action": "local_storage_get",
        "key": key,
        "storage": storage,
        "target": target,
    }, instance=resolved_instance)
    if not resp.get("ok"):
        raise RuntimeError(f"get_storage({storage}:{key}) failed: {resp.get('error', '?')}")
    return resp


def get_auth_material(
    url: str,
    target: str = "active",
    key_filter: str = "",
    capture_file: str = "",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """汇总目标站点的认证材料，SDK 默认返回真实值供业务代码使用。

    返回包含 cookie、localStorage、sessionStorage 和最近抓包认证 header。
    CLI 为安全默认会脱敏；SDK 面向下游 skill，返回 reveal=True 的结果。
    """
    resolved_instance = ensure_daemon(auto_start=auto_start, instance=instance)
    resp = _dispatch_to_resolved_daemon({
        "action": "auth_material",
        "url": url,
        "target": target,
        "key_filter": key_filter,
        "file": capture_file,
        "reveal": True,
    }, instance=resolved_instance)
    if not resp.get("ok"):
        raise RuntimeError(f"get_auth_material({url}) failed: {resp.get('error', '?')}")
    return resp


def request_auth_token(
    request_url: str,
    method: str = "GET",
    body: str = "",
    headers: dict[str, Any] | None = None,
    cookie_url: str = "",
    extract: str = "",
    header_templates: list[str] | None = None,
    timeout: int = 30,
    verify: bool = True,
    target: str = "active",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """用浏览器 cookie 请求任意 token 接口，SDK 默认返回真实 token。

    :param request_url: token 接口 URL
    :param method: HTTP 方法
    :param body: JSON 字符串或普通文本请求体
    :param headers: 额外请求头
    :param cookie_url: cookie 读取 URL；为空时使用 request_url 的 origin
    :param extract: dotted path / $.path，例如 data.token
    :param header_templates: 如 ["Authorization=TUYA {token}"]
    :param verify: requests SSL verify 参数
    """
    resolved_instance = ensure_daemon(auto_start=auto_start, instance=instance)
    resp = _dispatch_to_resolved_daemon({
        "action": "auth_token",
        "request_url": request_url,
        "method": method,
        "body": body,
        "headers": headers or {},
        "cookie_url": cookie_url,
        "extract": extract,
        "header_templates": header_templates or [],
        "timeout": timeout,
        "verify": verify,
        "target": target,
        "reveal": True,
    }, timeout=max(15, timeout + 10), instance=resolved_instance)
    if not resp.get("ok"):
        raise RuntimeError(f"request_auth_token({request_url}) failed: {resp.get('error', '?')}")
    return resp


def cdp_call(
    method: str,
    params: dict[str, Any] | None = None,
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """执行任意 CDP 命令。

    :param method: CDP 方法名，如 "Target.getTargets"
    :param params: CDP 方法参数
    :param auto_start: daemon 未运行时是否显式自动启动
    :return: CDP 响应的 result 字段
    """
    resolved_instance = ensure_daemon(auto_start=auto_start, instance=instance)
    req: dict[str, Any] = {"action": "cdp_call", "method": method}
    if params:
        req["params"] = params
    resp = _dispatch_to_resolved_daemon(req, instance=resolved_instance)
    if not resp.get("ok"):
        raise RuntimeError(f"cdp_call({method}) failed: {resp.get('error', '?')}")
    return resp.get("result", {})


def daemon_status(instance: str = "") -> dict:
    """查询 daemon 状态；无参时只看 runtime socket，不探测 Chrome。"""
    if not str(instance or os.environ.get("CHROME_CDP_INSTANCE", "") or "").strip():
        statuses = []
        seen_keys: set[str] = set()
        for runtime_id in _runtime_instance_ids():
            paths = _instance_paths(runtime_id)
            if not Path(paths["socket"]).exists():
                key = f"runtime:{runtime_id}"
                if key not in seen_keys:
                    seen_keys.add(key)
                    statuses.append({"runtime_instance": runtime_id, "running": False})
                continue
            try:
                resp = _send_to_socket_path(paths["socket"], {"action": "ping"}, timeout=3)
                key = str(resp.get("instance_id") or runtime_id)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                statuses.append({"runtime_instance": runtime_id, "running": bool(resp.get("ok")), **resp})
            except Exception as exc:
                key = f"runtime:{runtime_id}"
                if key not in seen_keys:
                    seen_keys.add(key)
                    statuses.append({"runtime_instance": runtime_id, "running": False, "error": str(exc)})
        if len(statuses) == 1:
            return statuses[0]
        return {"running": any(bool(item.get("running")) for item in statuses), "instances": statuses}

    resolved_instance = _resolve_instance(instance)
    if not _daemon_is_running_for_instance(resolved_instance, _resolved=True):
        return {"runtime_instance": resolved_instance, "running": False}
    resp = _dispatch_to_resolved_daemon({"action": "ping"}, timeout=3, instance=resolved_instance)
    return {"runtime_instance": resolved_instance, "running": True, **resp}


def stop_daemon(instance: str = "") -> None:
    """停止 daemon。"""
    resolved_instance = _resolve_instance(instance)
    if not _daemon_is_running_for_instance(resolved_instance, _resolved=True):
        return
    try:
        _dispatch_to_resolved_daemon({"action": "stop"}, timeout=5, instance=resolved_instance)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 页面级 API（高级操作）
# ---------------------------------------------------------------------------
def page_call(
    target: str,
    method: str,
    params: dict[str, Any] | None = None,
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """在指定页面上执行 CDP 命令。

    :param target: 目标页面标识（"active" / targetId / "url:keyword"）
    :param method: CDP 方法名
    :param params: CDP 参数
    """
    resolved_instance = ensure_daemon(auto_start=auto_start, instance=instance)
    req: dict[str, Any] = {
        "action": "page_call",
        "target": target,
        "method": method,
    }
    if params:
        req["params"] = params
    resp = _dispatch_to_resolved_daemon(req, instance=resolved_instance)
    if not resp.get("ok"):
        raise RuntimeError(f"page_call({method}) failed: {resp.get('error', '?')}")
    return resp.get("result", {})


def _page_action(action: str, auto_start: bool = False, instance: str = "", **kwargs) -> dict:
    """高级页面动作的统一请求封装。"""
    resolved_instance = ensure_daemon(auto_start=auto_start, instance=instance)
    req: dict[str, Any] = {"action": action, **kwargs}
    resp = _send_to_daemon(req, timeout=30, instance=resolved_instance)
    if not resp.get("ok"):
        raise RuntimeError(f"{action} failed: {resp.get('error', '?')}")
    return resp


def snapshot(
    target: str = "active",
    scope: str | None = None,
    include_cursor: bool = False,
    compact: bool = False,
    depth: int | None = None,
    include_urls: bool = False,
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """获取页面可交互元素快照（带 @eN 引用）。"""
    kw: dict[str, Any] = {"target": target}
    if scope:
        kw["scope"] = scope
    if include_cursor:
        kw["include_cursor"] = True
    if compact:
        kw["compact"] = True
    if depth is not None:
        kw["depth"] = depth
    if include_urls:
        kw["include_urls"] = True
    return _page_action("snapshot", auto_start=auto_start, instance=instance, **kw)


def click(
    ref: str, target: str = "active", auto_start: bool = False,
    dblclick: bool = False, right: bool = False,
    at: tuple[int, int] | None = None,
    instance: str = "",
) -> dict:
    """点击元素（CDP 原生鼠标事件）。"""
    kw: dict = {"ref": ref, "target": target}
    if dblclick:
        kw["dblclick"] = True
    if right:
        kw["right"] = True
    if at:
        kw["at"] = list(at)
    return _page_action("click", auto_start=auto_start, instance=instance, **kw)


def click_text(
    text: str, target: str = "active", tag: str = "",
    nth: int = 1, dblclick: bool = False, right: bool = False,
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """通过文本内容查找并点击元素（无需先 snapshot）。"""
    kw: dict = {"text": text, "target": target}
    if tag:
        kw["tag"] = tag
    if nth != 1:
        kw["nth"] = nth
    if dblclick:
        kw["dblclick"] = True
    if right:
        kw["right"] = True
    return _page_action("click_text", auto_start=auto_start, instance=instance, **kw)


def activate(target: str = "active", auto_start: bool = False, instance: str = "") -> dict:
    """将指定 tab 切换到前台。"""
    return _page_action("activate", auto_start=auto_start, instance=instance, target=target)


def open_tab(
    url: str,
    wait_ms: int = 3000,
    activate: bool = True,
    alias: str = "",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """打开新标签页；alias 非空时同时绑定为 tab:alias，并自动进入固定分组 CDP自动化。"""
    kw: dict[str, Any] = {"url": url, "wait_ms": wait_ms, "activate": activate}
    if alias:
        kw["alias"] = alias
    return _page_action("open_tab", auto_start=auto_start, instance=instance, **kw)


def close_tab(target: str = "active", auto_start: bool = False, instance: str = "") -> dict:
    """关闭标签页。"""
    return _page_action("close_tab", auto_start=auto_start, instance=instance, target=target)


def tab_bind(name: str, target: str = "active", auto_start: bool = False, instance: str = "") -> dict:
    """给标签页绑定别名；后续可用 target='tab:name' 精确引用。"""
    return _page_action("tab_bind", auto_start=auto_start, instance=instance, name=name, target=target)


def tab_get(name: str, auto_start: bool = False, instance: str = "") -> dict:
    """读取单个标签页别名绑定。"""
    return _page_action("tab_get", auto_start=auto_start, instance=instance, name=name)


def tab_list(auto_start: bool = False, instance: str = "") -> dict:
    """列出当前 daemon 内存中的标签页别名绑定。"""
    return _page_action("tab_list", auto_start=auto_start, instance=instance)


def tab_remove(name: str, auto_start: bool = False, instance: str = "") -> dict:
    """删除标签页别名绑定。"""
    return _page_action("tab_remove", auto_start=auto_start, instance=instance, name=name)


def group_create(
    name: str,
    targets: list[str] | None = None,
    color: str = "",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """创建标签页群组。"""
    kw: dict = {"name": name, "color": color}
    if targets:
        kw["targets"] = targets
    return _page_action("group_create", auto_start=auto_start, instance=instance, **kw)


def group_add(name: str, targets: list[str], auto_start: bool = False, instance: str = "") -> dict:
    """向群组添加标签页。"""
    return _page_action("group_add", auto_start=auto_start, instance=instance, name=name, targets=targets)


def group_list(name: str = "", auto_start: bool = False, instance: str = "") -> dict:
    """列出群组。"""
    return _page_action("group_list", auto_start=auto_start, instance=instance, name=name)


def group_close(name: str, auto_start: bool = False, instance: str = "") -> dict:
    """关闭群组（关闭所有标签页）。"""
    return _page_action("group_close", auto_start=auto_start, instance=instance, name=name)


def group_delete(name: str, auto_start: bool = False, instance: str = "") -> dict:
    """删除群组定义（不关闭标签页）。"""
    return _page_action("group_delete", auto_start=auto_start, instance=instance, name=name)


def group_activate(name: str, auto_start: bool = False, instance: str = "") -> dict:
    """切换到群组第一个标签页。"""
    return _page_action("group_activate", auto_start=auto_start, instance=instance, name=name)


def group_move(name: str, targets: list[str], auto_start: bool = False, instance: str = "") -> dict:
    """移入群组（从其它组移出）。"""
    return _page_action("group_move", auto_start=auto_start, instance=instance, name=name, targets=targets)


def group_close_tabs(name: str, targets: list[str], auto_start: bool = False, instance: str = "") -> dict:
    """关闭群组内指定标签页。"""
    return _page_action("group_close_tabs", auto_start=auto_start, instance=instance, name=name, targets=targets)


def fill(
    ref: str,
    text: str,
    clear: bool = True,
    target: str = "active",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """填充 input/textarea。"""
    return _page_action(
        "fill", auto_start=auto_start,
        instance=instance,
        ref=ref, text=text, clear=clear, target=target,
    )


def select(
    ref: str,
    value: str,
    by_label: bool = False,
    search_text: str | None = None,
    target: str = "active",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """选择下拉框选项。

    对 searchable 的自定义下拉，可用 search_text 指定先输入的筛选词；
    不传时会在需要时默认回退为输入 value 本身。
    """
    kw: dict[str, Any] = {
        "ref": ref,
        "value": value,
        "by_label": by_label,
        "target": target,
    }
    if search_text is not None:
        kw["search_text"] = search_text
    return _page_action("select", auto_start=auto_start, instance=instance, **kw)


def check(
    ref: str, target: str = "active", auto_start: bool = False, instance: str = ""
) -> dict:
    """勾选 checkbox。"""
    return _page_action("check", auto_start=auto_start, instance=instance, ref=ref, target=target)


def press(
    key: str,
    ref: str | None = None,
    target: str = "active",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """发送按键事件。"""
    kw: dict[str, Any] = {"key": key, "target": target}
    if ref:
        kw["ref"] = ref
    return _page_action("press", auto_start=auto_start, instance=instance, **kw)


def scroll(
    direction: str = "down",
    amount: int = 500,
    selector: str | None = None,
    target: str = "active",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """滚动页面。"""
    kw: dict[str, Any] = {"direction": direction, "amount": amount, "target": target}
    if selector:
        kw["selector"] = selector
    return _page_action("scroll", auto_start=auto_start, instance=instance, **kw)


def wait_for(
    selector: str | None = None,
    text: str | None = None,
    timeout_ms: int = 10000,
    target: str = "active",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """等待元素或文本出现。"""
    kw: dict[str, Any] = {"timeout_ms": timeout_ms, "target": target}
    if selector:
        kw["selector"] = selector
    if text:
        kw["text"] = text
    return _page_action("wait", auto_start=auto_start, instance=instance, **kw)


def get_text(
    ref: str | None = None,
    target: str = "active",
    auto_start: bool = False,
    instance: str = "",
) -> str:
    """获取元素或页面文本。"""
    kw: dict[str, Any] = {"target": target}
    if ref:
        kw["ref"] = ref
    resp = _page_action("get_text", auto_start=auto_start, instance=instance, **kw)
    return resp.get("text", "")


def get_url(target: str = "active", auto_start: bool = False, instance: str = "") -> str:
    """获取页面 URL。"""
    resp = _page_action("get_url", auto_start=auto_start, instance=instance, target=target)
    return resp.get("url", "")


def get_title(target: str = "active", auto_start: bool = False, instance: str = "") -> str:
    """获取页面标题。"""
    resp = _page_action("get_title", auto_start=auto_start, instance=instance, target=target)
    return resp.get("title", "")


def screenshot(
    path: str = "",
    target: str = "active",
    annotate: bool = False,
    full_page: bool = False,
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """保存页面截图；annotate=True 时叠加 @ref 编号标注。"""
    return _page_action(
        "screenshot",
        auto_start=auto_start,
        instance=instance,
        path=path,
        target=target,
        annotate=annotate,
        full_page=full_page,
    )


# ---------------------------------------------------------------------------
# 网络抓包 API
# ---------------------------------------------------------------------------
def network_capture_start(
    target: str = "active", auto_start: bool = False, instance: str = ""
) -> dict:
    """开始网络抓包，记录页面发出的 API 请求。"""
    return _page_action("network_capture_start", auto_start=auto_start, instance=instance, target=target)


def network_capture_peek(
    target: str = "active", auto_start: bool = False, instance: str = ""
) -> dict:
    """读取当前抓包快照，不停止抓包也不清空缓冲区。"""
    return _page_action("network_capture_peek", auto_start=auto_start, instance=instance, target=target)


def network_capture_stop(
    target: str = "active",
    get_body: bool = False,
    body_mode: str = "",
    wait_ms: int = 0,
    idle_ms: int = 0,
    max_bodies: int = 0,
    max_body_bytes: int = 0,
    method_filter: str = "",
    url_filter: str = "",
    exclude_domain: str = "",
    status_filter: str = "",
    until_match: str = "",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """停止网络抓包，返回捕获的 API 请求列表。

    :param get_body: 兼容旧调用；未显式设置 body_mode 时用它决定是否拉取 body
    :param body_mode: body 抓取策略，支持 none / filtered / all
    :param wait_ms: 固定等待窗口，适合已知慢接口
    :param idle_ms: 网络空闲窗口，适合 SPA 动态请求
    :param max_bodies: 限制最多抓取多少个响应 body
    :param max_body_bytes: 限制 body 大小，超过阈值直接跳过
    :param method_filter: stop 阶段预过滤 body 抓取范围
    :param url_filter: stop 阶段预过滤 body 抓取范围
    :param exclude_domain: stop 阶段排除域名
    :param status_filter: stop 阶段按状态码过滤
    :param until_match: 命中关键字后提前结束等待
    :return: {"ok": True, "count": N, "requests": [...]}
    """
    return _page_action(
        "network_capture_stop", auto_start=auto_start,
        instance=instance,
        target=target,
        get_body=get_body,
        body_mode=body_mode,
        wait_ms=wait_ms,
        idle_ms=idle_ms,
        max_bodies=max_bodies,
        max_body_bytes=max_body_bytes,
        method_filter=method_filter,
        url_filter=url_filter,
        exclude_domain=exclude_domain,
        status_filter=status_filter,
        until_match=until_match,
    )


def network_fetch(
    url: str,
    method: str = "GET",
    headers: dict | None = None,
    body: str = "",
    target: str = "active",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """在页面上下文中执行 fetch（自动带 cookie）。

    :return: {"ok": True, "status": 200, "statusText": "OK", "headers": {...}, "body": ...}
    """
    req: dict = {"url": url, "method": method}
    if headers:
        req["headers"] = headers
    if body:
        req["body"] = body
    return _page_action(
        "network_fetch", auto_start=auto_start,
        instance=instance,
        target=target, **req,
    )


def network_replay(
    index: int = 1,
    target: str = "active",
    override_url: str = "",
    override_method: str = "",
    override_body: str = "",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """重放抓包文件中的第 N 个请求。

    :param index: 请求序号（从 1 开始）
    :return: {"ok": True, "replayed_index": N, "status": 200, "body": ...}
    """
    return _page_action(
        "network_replay", auto_start=auto_start,
        instance=instance,
        target=target, index=index,
        override_url=override_url,
        override_method=override_method,
        override_body=override_body,
    )


# ---------------------------------------------------------------------------
# Monaco / CodeMirror 编辑器操作
# ---------------------------------------------------------------------------

def editor_get(target: str = "active", auto_start: bool = False, instance: str = "") -> dict:
    """读取 Monaco/CodeMirror 编辑器当前内容。

    :return: {"ok": True, "type": "monaco"|"codemirror5"|"codemirror6"|"textarea", "value": "..."}
    """
    return _page_action("editor_get", auto_start=auto_start, instance=instance, target=target)


def editor_set(
    text: str,
    target: str = "active",
    append: bool = False,
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """设置编辑器内容（整段写入）。Ctrl+A 全选后 Input.insertText 替换。

    :param append: True 时追加到末尾，False 时全选后替换
    :return: {"ok": True, "length": N, "append": bool}
    """
    return _page_action(
        "editor_set", auto_start=auto_start,
        instance=instance,
        target=target, text=text, append=append,
    )


def editor_type(
    text: str,
    target: str = "active",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """在编辑器中逐字符输入（模拟真实打字，触发 autocomplete）。

    :return: {"ok": True, "length": N}
    """
    return _page_action(
        "editor_type", auto_start=auto_start,
        instance=instance,
        target=target, text=text,
    )


# ---------------------------------------------------------------------------
# 图标搜索 / 点击
# ---------------------------------------------------------------------------

def find_icon(
    query: str,
    target: str = "active",
    region: str = "",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """通过 title / aria-label / anticon class 搜索图标按钮。

    :return: {"ok": True, "matches": [...], "count": N}
    """
    return _page_action(
        "find_icon", auto_start=auto_start,
        instance=instance,
        target=target, query=query, region=region,
    )


def click_icon(
    query: str,
    target: str = "active",
    region: str = "",
    nth: int = 1,
    dblclick: bool = False,
    right: bool = False,
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """通过图标属性搜索并点击按钮。

    :return: {"ok": True, "tag": "...", "title": "...", "at": [x, y]}
    """
    return _page_action(
        "click_icon", auto_start=auto_start,
        instance=instance,
        target=target, query=query, region=region,
        nth=nth, dblclick=dblclick, right=right,
    )


def scan_tooltips(
    target: str = "active",
    region: str = "",
    scope: str = "",
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """扫描区域内图标按钮，逐个 hover 收集 tooltip 文字。

    :param region: 九宫格区域限定（top-left / top / top-right / ...）
    :param scope: CSS 选择器限定扫描范围
    :return: {"ok": True, "buttons": [{"tooltip", "icon", "tag", "x", "y", ...}], "count": N}
    """
    return _page_action(
        "scan_tooltips", auto_start=auto_start,
        instance=instance,
        target=target, region=region, scope=scope,
    )


# ---------------------------------------------------------------------------
# 拖拽
# ---------------------------------------------------------------------------

def drag(
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    target: str = "active",
    steps: int = 10,
    hold_ms: int = 100,
    auto_start: bool = False,
    instance: str = "",
) -> dict:
    """鼠标拖拽操作。

    :param start_x, start_y: 起点坐标
    :param end_x, end_y: 终点坐标
    :param steps: 移动分几步（越多越平滑）
    :param hold_ms: 按下后等待毫秒数（长按识别）
    :return: {"ok": True, "from": [sx, sy], "to": [ex, ey], "steps": N}
    """
    return _page_action(
        "drag", auto_start=auto_start,
        instance=instance,
        target=target,
        start_x=start_x, start_y=start_y,
        end_x=end_x, end_y=end_y,
        steps=steps, hold_ms=hold_ms,
    )
