"""防焦点抢占与静默建连回归测试。

复现并锁定两类核心故障路径：
1. _auth_prompt_applescript 不得包含无条件 `set frontmost to true`，避免后台巡检强行把 Chrome 置顶；
2. 固定调试端口模式（port / remote_debugging_port / scheme2_remote_debugging_port）建连与重连时，
   CdpConnection._connect_locked() 不得调用 _start_auth_prompt_autoclicker()，且非 port 模式受
   AUTH_AUTO_CLICK_ENABLED 控制。
"""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import daemon  # noqa: E402


class FakeWebSocket:
    """模拟最小可用的 CDP WebSocket 对象。"""

    def __init__(self) -> None:
        """初始化伪造连接与状态字段。"""
        self.timeout = None
        self.sent: list[str] = []
        self.closed = False
        self._responses: list[str] = []

    def settimeout(self, value: float) -> None:
        """记录超时设置。"""
        self.timeout = value

    def send(self, payload: str) -> None:
        """记录发送的 CDP 请求并准备对应响应。"""
        import json

        self.sent.append(payload)
        req = json.loads(payload)
        method = req.get("method")
        mid = req.get("id")
        if method == "Browser.getVersion":
            result = {"product": "Chrome/158.0.0.0"}
        elif method == "Target.setDiscoverTargets":
            result = {}
        elif method == "Target.getTargets":
            result = {"targetInfos": []}
        else:
            result = {}
        self._responses.append(json.dumps({"id": mid, "result": result}))

    def recv(self) -> str:
        """返回下一条预设的 CDP 响应。"""
        return self._responses.pop(0)

    def close(self) -> None:
        """标记连接已关闭。"""
        self.closed = True


class AuthPromptScriptTests(unittest.TestCase):
    """校验授权弹窗 AppleScript 不会主动置顶 Chrome。"""

    def test_auth_prompt_applescript_has_no_set_frontmost(self) -> None:
        """生成的 AppleScript 不得包含 set frontmost，仅后台检查 sheets 并 AXPress。"""
        script = daemon._auth_prompt_applescript(15.0)
        self.assertNotIn("set frontmost", script.lower())
        self.assertNotIn("frontmost to true", script.lower())
        self.assertIn("sheets of winObj", script)
        self.assertIn('perform action "AXPress"', script)


class FixedPortAutoclickGateTests(unittest.TestCase):
    """校验固定端口模式建连零 AppleScript 干扰，非固定端口模式受开关控制。"""

    def test_is_fixed_port_cdp_mode(self) -> None:
        """识别 port / remote_debugging_port / scheme2_remote_debugging_port 与命令行标志。"""
        self.assertTrue(daemon._is_fixed_port_cdp_mode("port"))
        self.assertTrue(daemon._is_fixed_port_cdp_mode("remote_debugging_port"))
        self.assertTrue(daemon._is_fixed_port_cdp_mode("scheme2_remote_debugging_port"))
        self.assertTrue(
            daemon._is_fixed_port_cdp_mode(
                "devtools_active_port",
                {"command": "/Applications/Google Chrome --remote-debugging-port=9222"},
            )
        )
        self.assertFalse(daemon._is_fixed_port_cdp_mode("devtools_active_port"))
        self.assertFalse(daemon._is_fixed_port_cdp_mode("scheme1_devtools_active_port"))
        self.assertFalse(daemon._is_fixed_port_cdp_mode("pipe"))

    def test_connect_locked_skips_autoclicker_in_fixed_port_modes(self) -> None:
        """cdp_mode 为 port / remote_debugging_port 时，_connect_locked 不应调用 _start_auth_prompt_autoclicker。"""
        for mode in ("port", "remote_debugging_port", "scheme2_remote_debugging_port"):
            with self.subTest(cdp_mode=mode):
                conn = daemon.CdpConnection(instance_selector="9222")
                fake_ws = FakeWebSocket()
                selected = {"instance_id": "chrome-9222", "port": 9222, "source": mode}
                with mock.patch.object(
                    daemon,
                    "_discover_ws_url",
                    return_value=("ws://127.0.0.1:9222/devtools/browser/demo", mode, selected),
                ), mock.patch.object(
                    daemon,
                    "_start_auth_prompt_autoclicker",
                    side_effect=AssertionError(f"unexpected autoclicker for {mode}"),
                ), mock.patch.object(
                    daemon.websocket,
                    "create_connection",
                    return_value=fake_ws,
                ), mock.patch.object(
                    conn,
                    "_rebuild_pages_cache_after_connect",
                    return_value=None,
                ):
                    with conn._lock:
                        conn._connect_locked()

                self.assertEqual(mode, conn.metrics()["cdp_mode"])
                self.assertTrue(conn.metrics()["ws_connected"])

    def test_connect_locked_respects_auth_auto_click_flag_in_non_port_mode(self) -> None:
        """非 port 模式（如 pipe / devtools_active_port）应受 AUTH_AUTO_CLICK_ENABLED 控制。"""
        for mode in ("pipe", "devtools_active_port"):
            with self.subTest(cdp_mode=mode, enabled=True):
                conn = daemon.CdpConnection()
                fake_ws = FakeWebSocket()
                selected = {"instance_id": "chrome-default", "port": 9222, "source": mode}
                with mock.patch.object(daemon, "AUTH_AUTO_CLICK_ENABLED", True), \
                        mock.patch.object(daemon.sys, "platform", "darwin"), \
                        mock.patch.object(daemon, "_AUTH_WATCHER_PROC", None), \
                        mock.patch.object(
                            daemon,
                            "_discover_ws_url",
                            return_value=("ws://[::1]:9222/devtools/browser/demo", mode, selected),
                        ), \
                        mock.patch.object(daemon.subprocess, "Popen") as popen_mock, \
                        mock.patch.object(daemon.threading, "Thread") as thread_mock, \
                        mock.patch.object(daemon.websocket, "create_connection", return_value=fake_ws):
                    popen_mock.return_value = mock.MagicMock(poll=mock.MagicMock(return_value=None))
                    with conn._lock:
                        conn._connect_locked()

                self.assertEqual(1, popen_mock.call_count)
                cmd = popen_mock.call_args[0][0]
                self.assertEqual("osascript", cmd[0])
                self.assertNotIn("set frontmost", cmd[2].lower())
                self.assertGreaterEqual(thread_mock.call_count, 1)

            with self.subTest(cdp_mode=mode, enabled=False):
                conn = daemon.CdpConnection()
                fake_ws = FakeWebSocket()
                selected = {"instance_id": "chrome-default", "port": 9222, "source": mode}
                with mock.patch.object(daemon, "AUTH_AUTO_CLICK_ENABLED", False), \
                        mock.patch.object(daemon.sys, "platform", "darwin"), \
                        mock.patch.object(
                            daemon,
                            "_discover_ws_url",
                            return_value=("ws://[::1]:9222/devtools/browser/demo", mode, selected),
                        ), \
                        mock.patch.object(daemon.subprocess, "Popen") as popen_mock, \
                        mock.patch.object(daemon.websocket, "create_connection", return_value=fake_ws), \
                        mock.patch.object(conn, "_rebuild_pages_cache_after_connect", return_value=None):
                    with conn._lock:
                        conn._connect_locked()

                popen_mock.assert_not_called()

    def test_start_auth_prompt_autoclicker_direct_call_blocks_port_mode(self) -> None:
        """直接调用 _start_auth_prompt_autoclicker(cdp_mode='port') 也不应启动 osascript。"""
        with mock.patch.object(daemon, "AUTH_AUTO_CLICK_ENABLED", True), \
                mock.patch.object(daemon.sys, "platform", "darwin"), \
                mock.patch.object(daemon.subprocess, "Popen") as popen_mock:
            proc = daemon._start_auth_prompt_autoclicker(cdp_mode="port")
        self.assertIsNone(proc)
        popen_mock.assert_not_called()


class HorizontalFocusSafetyTests(unittest.TestCase):
    """横向护栏：确保核心脚本不存在隐藏的窗口层级抢占调用。"""

    def test_scripts_have_no_unexpected_focus_stealing_calls(self) -> None:
        """检查 scripts/*.py 无 set frontmost / Page.bringToFront / open -a，且 activateTarget 仅归属显式命令。"""
        for name in ("daemon.py", "page_manager.py", "cdp_client.py", "cdp_actions.py"):
            content = (SCRIPTS / name).read_text(encoding="utf-8")
            self.assertNotIn("set frontmost", content.lower(), msg=name)
            self.assertNotIn("Page.bringToFront", content, msg=name)
            self.assertNotIn("open -a", content, msg=name)

        pm_src = (SCRIPTS / "page_manager.py").read_text(encoding="utf-8")
        tree = ast.parse(pm_src)
        activate_call_funcs: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                seg = ast.get_source_segment(pm_src, node) or ""
                if "Target.activateTarget" in seg:
                    activate_call_funcs.append(node.name)
        self.assertEqual({"activate", "open_tab", "group_activate"}, set(activate_call_funcs))


if __name__ == "__main__":
    unittest.main()
