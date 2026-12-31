"""chrome-cdp-ws-daemon 性能优化、短时缓存、孤儿防呆与契约导出单测。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import ssl
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cdp_client  # noqa: E402
import daemon  # noqa: E402
from page_manager import PageManager  # noqa: E402


class FakeSlowLockCdp:
    """模拟带有可观测 refresh 与禁止阻塞 eval 的 CDP 连接。"""

    def __init__(self, pages: list[dict], *, refresh_pages: list[dict] | None = None) -> None:
        """初始化页面缓存与刷新统计。"""
        self._pages = list(pages)
        self._refresh_pages = list(refresh_pages if refresh_pages is not None else pages)
        self.refresh_calls = 0
        self._network_event_handler = None
        self._target_event_handler = None

    def get_pages(self) -> list[dict]:
        """返回线程安全页面缓存副本。"""
        return list(self._pages)

    def refresh_pages_cache(self, timeout_sec: float = 2.5) -> list[dict]:
        """模拟带短超时刷新 Target.getTargets。"""
        self.refresh_calls += 1
        self._pages = list(self._refresh_pages)
        return list(self._pages)


class TabListNonBlockingTests(unittest.TestCase):
    """验证 tab_list / _get_page_info / metrics 不阻塞守护进程锁。"""

    def test_tab_list_uses_pages_cache_without_js_eval(self) -> None:
        """多标签页场景下 list_tab_bindings 直接读 pages_cache，绝不触发逐页 Runtime.evaluate。"""
        pages = [
            {"targetId": f"TID_{i:04d}", "url": f"https://app{i}.example.com", "title": f"Tab {i}", "type": "page"}
            for i in range(60)
        ]
        cdp = FakeSlowLockCdp(pages)
        with tempfile.TemporaryDirectory() as tmp:
            pm = PageManager(cdp)
            pm._tab_aliases_path = Path(tmp) / "tab_aliases.json"
            pm._tab_aliases = {"app1": "TID_0001", "app42": "TID_0042", "gone": "TID_9999"}
            pm._save_tab_aliases()
            with mock.patch.object(pm, "_evaluate", side_effect=AssertionError("tab_list must not call _evaluate")), \
                    mock.patch.object(pm, "_page_call_with_timeout", side_effect=AssertionError("tab_list must not eval")):
                resp = pm.list_tab_bindings()

        self.assertTrue(resp["ok"])
        self.assertEqual("pages_cache", resp["source"])
        self.assertEqual(2, resp["count"])
        self.assertEqual(["app1", "app42"], [b["alias"] for b in resp["bindings"]])
        self.assertEqual("Tab 42", resp["bindings"][1]["title"])
        # 仅缺失 gone 时合并刷新一次，不逐页刷新
        self.assertEqual(1, cdp.refresh_calls)

    def test_tab_list_empty_cache_does_not_wipe_aliases(self) -> None:
        """pages_cache 为空且刷新仍为空时，不应误删已有 tab_aliases.json。"""
        cdp = FakeSlowLockCdp([], refresh_pages=[])
        with tempfile.TemporaryDirectory() as tmp:
            pm = PageManager(cdp)
            pm._tab_aliases_path = Path(tmp) / "tab_aliases.json"
            pm._tab_aliases = {"keepme": "TID_0001"}
            pm._save_tab_aliases()
            resp = pm.list_tab_bindings()
            saved = json.loads(pm._tab_aliases_path.read_text(encoding="utf-8"))

        self.assertTrue(resp["ok"])
        self.assertEqual(0, resp["count"])
        self.assertEqual({"keepme": "TID_0001"}, saved)

    def test_metrics_is_non_blocking_when_cdp_lock_is_held(self) -> None:
        """主 WS 锁被占用期间，CdpConnection.metrics() 仍应毫秒级返回不卡死 ping。"""
        conn = daemon.CdpConnection(instance_selector="chrome-profile-9222")
        conn._selected_instance = {"instance_id": "chrome-profile-9222", "port": 9222}
        with conn._pages_cache_lock:
            conn._pages_cache["t1"] = {"targetId": "t1", "type": "page", "url": "https://a.test", "title": "A"}

        held = threading.Event()
        release = threading.Event()

        def hold_lock() -> None:
            """模拟慢请求占用 _lock。"""
            with conn._lock:
                held.set()
                release.wait(timeout=3.0)

        t = threading.Thread(target=hold_lock, daemon=True)
        t.start()
        self.assertTrue(held.wait(timeout=1.0))
        try:
            start = time.monotonic()
            m = conn.metrics()
            elapsed = time.monotonic() - start
        finally:
            release.set()
            t.join(timeout=1.0)

        self.assertLess(elapsed, 0.2)
        self.assertEqual(1, m["pages_cached"])
        self.assertEqual("chrome-profile-9222", m["instance_id"])

    def test_call_locked_enforces_deadline_on_event_flood(self) -> None:
        """持续收到事件帧时，_call_locked 必须在 timeout_sec 后超时退出而不是死等。"""

        class FloodWs:
            """持续返回 Target 事件帧从不返回匹配 id 的伪 WebSocket。"""

            def __init__(self) -> None:
                self.timeout = 60.0

            def gettimeout(self) -> float:
                """返回当前超时值。"""
                return self.timeout

            def settimeout(self, val: float) -> None:
                """记录设置的超时值。"""
                self.timeout = val

            def send(self, payload: str) -> None:
                """忽略发送内容。"""
                return None

            def recv(self) -> str:
                """模拟每 20ms 到达一帧事件。"""
                time.sleep(0.02)
                return json.dumps({"method": "Target.targetInfoChanged", "params": {"targetInfo": {"targetId": "x"}}})

        conn = daemon.CdpConnection()
        conn._ws = FloodWs()  # type: ignore[assignment]
        with self.assertRaises(TimeoutError):
            with conn._lock:
                conn._call_locked("Target.getTargets", timeout_sec=0.08)
        self.assertEqual(60.0, conn._ws.timeout)


class CookieCacheTlsAndOrphanTests(unittest.TestCase):
    """验证 Cookie 0600 缓存、TLS 1.2 辅助及孤儿/健康自检防呆。"""

    def setUp(self) -> None:
        """清理内存缓存，准备隔离环境。"""
        cdp_client.clear_cookie_cache()

    def test_cookie_cache_0600_reuse_disable_and_ttl(self) -> None:
        """验证 Cookie 内存+0600 文件缓存复用、显式禁用开关与 TTL 过期行为。"""
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cookie-cache"
            calls: list[dict] = []

            def fake_sock_send(socket_path: str, req: dict, timeout: float = 15) -> dict:
                """模拟 Unix Socket 响应。"""
                calls.append(req)
                if req.get("action") == "ping":
                    return {"ok": True, "instance_id": "inst-9222"}
                return {"ok": True, "cookies": [{"name": "SSO_USER_TOKEN", "value": "secret-tok-123"}]}

            with mock.patch.dict(os.environ, {"CDP_COOKIE_CACHE_DIR": str(cache_dir), "CDP_COOKIE_CACHE_DISABLE": "0"}), \
                    mock.patch.object(cdp_client, "_runtime_instance_ids", return_value=["inst-9222"]), \
                    mock.patch.object(cdp_client.Path, "exists", return_value=True), \
                    mock.patch.object(cdp_client, "_send_to_socket_path", side_effect=fake_sock_send):
                c1 = cdp_client.get_cookies("https://acl.example.com:7799/path", cache_ttl=30)
                rpc_count_after_first = sum(1 for r in calls if r.get("action") == "get_cookies_for_url")
                # 清空内存缓存后应命中 0600 磁盘缓存，无需再发 RPC
                with cdp_client._MEM_COOKIE_CACHE_LOCK:
                    cdp_client._MEM_COOKIE_CACHE.clear()
                c2 = cdp_client.get_cookies("https://acl.example.com:7799/other", cache_ttl=30)
                rpc_count_after_second = sum(1 for r in calls if r.get("action") == "get_cookies_for_url")

                # use_cache=False 应绕过缓存直接请求
                c3 = cdp_client.get_cookies("https://acl.example.com:7799/other", use_cache=False)
                rpc_count_after_bypass = sum(1 for r in calls if r.get("action") == "get_cookies_for_url")

            self.assertEqual({"SSO_USER_TOKEN": "secret-tok-123"}, c1)
            self.assertEqual(c1, c2)
            self.assertEqual(c1, c3)
            self.assertEqual(1, rpc_count_after_first)
            self.assertEqual(1, rpc_count_after_second)
            self.assertEqual(2, rpc_count_after_bypass)

            files = list(cache_dir.glob("cookies_*.json"))
            self.assertEqual(1, len(files))
            self.assertEqual(0o700, stat.S_IMODE(cache_dir.stat().st_mode))
            self.assertEqual(0o600, stat.S_IMODE(files[0].stat().st_mode))

            # 环境变量关闭缓存
            with mock.patch.dict(os.environ, {"CDP_COOKIE_CACHE_DIR": str(cache_dir), "CDP_COOKIE_CACHE_DISABLE": "1"}), \
                    mock.patch.object(cdp_client, "_runtime_instance_ids", return_value=["inst-9222"]), \
                    mock.patch.object(cdp_client.Path, "exists", return_value=True), \
                    mock.patch.object(cdp_client, "_send_to_socket_path", side_effect=fake_sock_send):
                cdp_client.get_cookies("https://acl.example.com:7799/other")
                rpc_count_after_env_disable = sum(1 for r in calls if r.get("action") == "get_cookies_for_url")
            self.assertEqual(3, rpc_count_after_env_disable)

            # 过期缓存自动失效
            cdp_client.clear_cookie_cache()
            cdp_client._write_cached_cookies("inst-9222", "https://acl.example.com:7799", {"A": "1"}, ttl=0.01)
            time.sleep(0.03)
            self.assertIsNone(cdp_client._read_cached_cookies("inst-9222", "https://acl.example.com:7799", ttl=0.01))

    def test_tls12_ssl_context_and_session(self) -> None:
        """create_tls12_ssl_context 应强制至少 TLS 1.2 并可挂载到 requests.Session。"""
        ctx = cdp_client.create_tls12_ssl_context(verify=True, min_tls_v12=True)
        if hasattr(ssl, "TLSVersion"):
            self.assertEqual(ssl.TLSVersion.TLSv1_2, ctx.minimum_version)
        sess = cdp_client.create_http_session(verify=False, min_tls_v12=True, cookies={"a": "1"})
        self.assertIsInstance(sess.adapters["https://"], cdp_client.Tls12HttpAdapter)
        self.assertEqual("1", sess.cookies.get("a"))

    def test_daemon_is_running_does_not_unlink_live_pid_on_timeout(self) -> None:
        """ping 超时但进程存活时，绝不能删除 socket/pid 制造孤儿进程。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            inst_dir = base / "chrome-profile-9222"
            inst_dir.mkdir(parents=True)
            sock_file = inst_dir / "cdp.sock"
            pid_file = inst_dir / "cdp.pid"
            sock_file.write_text("", encoding="utf-8")
            pid_file.write_text(str(os.getpid()), encoding="utf-8")

            with mock.patch.object(cdp_client, "DAEMON_BASE_DIR", base), \
                    mock.patch.object(cdp_client, "_resolve_instance", return_value="chrome-profile-9222"), \
                    mock.patch.object(cdp_client, "_send_to_socket_path", side_effect=TimeoutError("busy")):
                running = cdp_client._daemon_is_running_for_instance("chrome-profile-9222")

            self.assertTrue(running)
            self.assertTrue(sock_file.exists())
            self.assertTrue(pid_file.exists())

    def test_daemon_auto_resolves_single_healthy_runtime_instance(self) -> None:
        """未传 --instance 调用 status 时，应自动匹配唯一健康 runtime 实例而不是误报 Orphaned。"""
        orig_instance = daemon.CURRENT_INSTANCE_ID
        try:
            daemon._configure_runtime_instance("")
            fake_records = [
                {
                    "instance_id": "chrome-profile-9222",
                    "socket_exists": True,
                    "pid_exists": True,
                    "pid": 77474,
                    "pid_alive": True,
                    "healthy": True,
                }
            ]
            with mock.patch.object(daemon, "_runtime_instance_records", return_value=fake_records):
                resolved = daemon._resolve_existing_daemon_instance()
            self.assertEqual("chrome-profile-9222", resolved)
            self.assertEqual("chrome-profile-9222", daemon.CURRENT_INSTANCE_ID)
        finally:
            daemon._configure_runtime_instance(orig_instance)

    def test_daemon_auto_resolves_symlink_aliased_runtime_instance(self) -> None:
        """软链别名目录指向同一个 daemon socket/pid 时应合并去重为单个实例。"""
        orig_instance = daemon.CURRENT_INSTANCE_ID
        try:
            daemon._configure_runtime_instance("")
            fake_records = [
                {
                    "instance_id": "chrome-9222",
                    "ping_instance_id": "chrome-profile-9222",
                    "is_symlink": True,
                    "real_socket": "/tmp/chrome-profile-9222/cdp.sock",
                    "pid": 89048,
                    "pid_alive": True,
                    "healthy": True,
                },
                {
                    "instance_id": "chrome-profile-9222",
                    "ping_instance_id": "chrome-profile-9222",
                    "is_symlink": False,
                    "real_socket": "/tmp/chrome-profile-9222/cdp.sock",
                    "pid": 89048,
                    "pid_alive": True,
                    "healthy": True,
                },
            ]
            with mock.patch.object(daemon, "_runtime_instance_records", return_value=fake_records):
                resolved = daemon._resolve_existing_daemon_instance()
            self.assertEqual("chrome-profile-9222", resolved)
            self.assertEqual("chrome-profile-9222", daemon.CURRENT_INSTANCE_ID)
        finally:
            daemon._configure_runtime_instance(orig_instance)


class ContractExportTests(unittest.TestCase):
    """验证结构化 contract.json 构建、脱敏与 CLI 导出。"""

    def test_build_api_contract_normalizes_and_redacts_secrets(self) -> None:
        """contract.json 应包含完整 schema/sample 字段，并严格脱敏认证头与敏感载荷。"""
        with tempfile.TemporaryDirectory() as tmp:
            body_file = Path(tmp) / "resp.json"
            body_file.write_text(
                json.dumps({"success": True, "data": {"items": [{"id": 1, "name": "demo"}], "accessToken": "raw-secret"}}),
                encoding="utf-8",
            )
            requests_data = [
                {
                    "method": "GET",
                    "url": "https://acl.example.com:7799/acl/idaas/project/listAll?keyword=demo&token=leak123",
                    "status": 200,
                    "headers": {
                        "Cookie": "SSO_USER_TOKEN=supersecret; _csrf=abc",
                        "Authorization": "Bearer real-jwt-token",
                        "X-Requested-With": "XMLHttpRequest",
                    },
                    "responseHeaders": {"content-type": "application/json"},
                    "responseBodyFile": str(body_file),
                },
                {
                    "method": "POST",
                    "url": "https://acl.example.com:7799/acl/idaas/role/addWithApproval",
                    "status": 200,
                    "headers": {"Content-Type": "application/json", "X-Csrf-Token": "csrf-raw"},
                    "postData": json.dumps({"roleCode": "demo_role", "apiSecret": "dont-leak"}),
                    "responseBody": json.dumps({"success": True, "data": {"approvalOrderId": 1001}}),
                },
            ]

            contract = daemon._build_api_contract(requests_data, source="discover-api")
            self.assertEqual("1.0", contract["schemaVersion"])
            self.assertEqual("https://acl.example.com:7799", contract["baseUrl"])
            self.assertEqual(["SSO_USER_TOKEN", "_csrf"], contract["cookieKeys"])
            self.assertEqual(2, contract["endpointCount"])

            ep0, ep1 = contract["endpoints"]
            self.assertEqual("GET", ep0["method"])
            self.assertEqual("/acl/idaas/project/listAll", ep0["path"])
            self.assertEqual("demo", ep0["queryParams"]["keyword"]["sample"])
            self.assertEqual("<REDACTED>", ep0["queryParams"]["token"]["sample"])
            self.assertEqual("<FROM_CDP_COOKIE>", ep0["headersTemplate"]["Cookie"])
            self.assertEqual("<REDACTED>", ep0["headersTemplate"]["Authorization"])
            self.assertEqual("<REDACTED>", ep0["responseSample"]["data"]["accessToken"])
            self.assertEqual("object", ep0["responseSchema"]["type"])

            self.assertEqual("POST", ep1["method"])
            self.assertTrue(ep1["isWrite"])
            self.assertEqual("<REDACTED>", ep1["headersTemplate"]["X-Csrf-Token"])
            self.assertEqual("<REDACTED>", ep1["requestSample"]["apiSecret"])
            self.assertEqual("object", ep1["requestSchema"]["type"])

            serialized = json.dumps(contract, ensure_ascii=False)
            for secret in ("supersecret", "real-jwt-token", "leak123", "raw-secret", "csrf-raw", "dont-leak"):
                self.assertNotIn(secret, serialized)

    def test_cli_export_contract_writes_0600_json(self) -> None:
        """export-contract 与 network-capture export --contract 应写出 0600 JSON 文件。"""
        with tempfile.TemporaryDirectory() as tmp:
            cap_file = Path(tmp) / "capture.json"
            out_file = Path(tmp) / "contract.json"
            cap_file.write_text(
                json.dumps([
                    {
                        "method": "GET",
                        "url": "https://menu.example.com:7799/api/userInfo",
                        "status": 200,
                        "headers": {"Cookie": "SSO_USER_TOKEN=abc"},
                        "responseBody": json.dumps({"success": True, "result": {"name": "alice"}}),
                    }
                ]),
                encoding="utf-8",
            )
            old_argv = sys.argv
            stdout = io.StringIO()
            stderr = io.StringIO()
            try:
                sys.argv = ["daemon.py", "export-contract", "--file", str(cap_file), "--out", str(out_file), "--json"]
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    rc = daemon.main()
            finally:
                sys.argv = old_argv

            self.assertEqual(0, rc)
            self.assertTrue(out_file.is_file())
            self.assertEqual(0o600, stat.S_IMODE(out_file.stat().st_mode))
            payload = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(1, payload["endpointCount"])
            self.assertEqual("/api/userInfo", payload["endpoints"][0]["path"])


if __name__ == "__main__":
    unittest.main()
