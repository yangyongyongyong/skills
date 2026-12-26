# chrome-cdp-ws-daemon — Windows 适配说明

适配日期：2026-12-26（Windows 11 26100，PowerShell 5.1，Google Chrome 148.0.7778.217）

## 安装位置

- 技能目录：`C:\Users\yangliu\.codex\skills\chrome-cdp-ws-daemon\`
- 原始对照副本：`C:\Users\yangliu\.codex\skill-backups\chrome-cdp-ws-daemon-original\`
- Python：`C:\Users\yangliu\AppData\Local\Programs\Python\Python312\python.exe`（3.12.10，per-user）
- pip：25.0.1
- Python 依赖：`requests 2.34.2`、`websocket-client 1.9.2`、`PyYAML 6.0.5`
- 用户 PATH 已包含 `C:\Users\yangliu\AppData\Local\Programs\Python\Python312\Scripts\` 和 Python 根目录；新开的终端可直接使用 `python` / `pip`。

## 原版在 Windows 上的问题

1. **`socket.AF_UNIX` 不存在**：本机官方 Windows CPython 3.12.10 没有暴露 `socket.AF_UNIX`；原版 `daemon.py` 与 `cdp_client.py` 在创建/连接 `~/.chrome-cdp-daemon/.../cdp.sock` 时会直接失败。
2. **Chrome 用户目录只写了 macOS 路径**：`CHROME_USER_DATA_DIRS` 仅包含 `~/Library/Application Support/...`，无法发现 Windows 默认 Chrome 的 `DevToolsActivePort`。
3. **实例发现依赖 `ps -axo`**：Windows 没有 `ps`，因此无法通过 `--remote-debugging-port` 进程命令行发现临时实例或带独立 user-data-dir 的 Chrome。
4. **PID 存活/孤儿检测依赖 POSIX 语义**：`os.kill(pid, 0)` 在 Windows 上不可靠，`ps` 也不可用，`status/stop/restart` 无法正常识别孤儿 daemon。
5. **后台启动沿用了 POSIX 的 `start_new_session=True`**：Windows 上不会按预期脱离控制台；另外直接启动 `python.exe` 可能闪现控制台。
6. **`active-page` 被硬编码限制为 macOS**：实际 `page_manager.py` 已有跨平台的实时焦点/可见性探测逻辑，只是 CLI 与 `cdp_actions.get_active_page()` 的守卫没有放开。

## 本次最小修改

### `scripts/daemon.py`

- 新增 Windows Chrome 用户目录映射：`%LOCALAPPDATA%\Google\Chrome\User Data`、Beta/Dev/Canary/Chromium 对应目录。
- 新增跨平台进程枚举：Windows 用隐藏的 Windows PowerShell `Get-CimInstance Win32_Process` 获取 PID/CommandLine，POSIX 继续用 `ps`；Windows 命令行用 `CommandLineToArgvW` 拆分，避免反斜杠被 `shlex` 吞掉。实例发现时会跳过带 `--type=` 的 Chromium renderer/GPU 子进程。
- Windows 本地 IPC 改为 **仅监听 `127.0.0.1` 的临时端口 + 每次启动随机 256-bit token**；端点信息以 JSON 原子写入 `%USERPROFILE%\.chrome-cdp-daemon\<instance>\cdp.ipc.json`。POSIX 仍保持原来的 Unix Socket（`cdp.sock`）。所有 Windows 请求都带 token 并由服务端校验。
- Windows PID 存活检查改用 Win32 `OpenProcess` + `GetExitCodeProcess`；孤儿 daemon 查找复用跨平台进程枚举。
- 后台 daemon 在 Windows 优先用 `pythonw.exe`，并加 `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`；POSIX 继续用 `start_new_session=True`。
- 日志、PID 文件与 IPC 文本统一 UTF-8，避免中文错误信息在 Windows 默认代码页下写日志失败。
- 解除 `active-page` CLI 的 macOS 限制（使用已有的跨平台实时探测）。
- macOS 专用 AppleScript 自动点击授权弹窗、Swift/CGWindowList 代码保留，但 Windows 不会触发（`auth-click-test` 在 Windows 返回 `unsupported`）。

### `scripts/cdp_client.py`

- 与 `daemon.py` 对齐 Windows 端点路径 `cdp.ipc.json`、回环 TCP 连接和 token 认证；POSIX 分支保持不变。
- SDK 启动子进程时，Windows 使用 `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`，POSIX 使用 `start_new_session=True`。
- 显式传入 `instance=` 且运行文件已存在时走快路径，避免每次 SDK 调用都重新执行实例发现。
- 实例发现子进程在 Windows 上不弹控制台窗口。

### `scripts/cdp_actions.py`

- `get_active_page()` 解除 macOS 限制，改为调用 daemon 的跨平台实时焦点探测。
- `get_active_tab_info()` 仍依赖 macOS Swift/AppleScript，保持仅 macOS 可用。

### `SKILL.md`

- 增加本 Windows 说明的链接，并修正 `active-page` / 运行时端点说明。

## 日常使用（PowerShell）

先列出当前可连接的 Chrome CDP 实例并复制 `instance_id`：

```powershell
$py     = "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
$script = "$env:USERPROFILE\.codex\skills\chrome-cdp-ws-daemon\scripts\daemon.py"

& $py $script instance list
```

下面的 `<instance-id>` 替换成上一步输出里的值（例如 `user-data-9222` 或 `chrome-profile-9222`）。启动、测试和查询示例：

```powershell
& $py $script start   --instance <instance-id>
& $py $script status  --instance <instance-id>
& $py $script test    --instance <instance-id>

& $py $script list-pages --instance <instance-id>
& $py $script active-page --instance <instance-id>
& $py $script eval-js 'document.title' --instance <instance-id>
& $py $script snapshot -i -c --json --max-output 3000 --instance <instance-id>
& $py $script cookies inspect 'https://example.com/' --json --instance <instance-id>
& $py $script cookies get 'https://example.com/' --json --instance <instance-id>

& $py $script stop --instance <instance-id>
```

不想每条命令都带 `--instance`，可在当前 PowerShell 会话设置：

```powershell
$env:CHROME_CDP_INSTANCE = '<instance-id>'
& $py $script list-pages
& $py $script eval-js 'document.title'
& $py $script stop
```

也可以在该文件中固定默认实例（多实例时很有用）：

```text
%USERPROFILE%\.chrome-cdp-daemon\config.json
{
  "default_instance": "<instance-id>"
}
```

> PowerShell 引号提示：`eval-js` 表达式里若有单引号，在 PowerShell 单引号字符串中写成两个单引号，例如
> `& $py $script eval-js 'document.cookie=''name=value; path=/''; document.cookie' --instance <instance-id>`。

### Python SDK 示例

```powershell
$env:CHROME_CDP_INSTANCE = '<instance-id>'
& $py -c "import sys; sys.path.insert(0, r'C:\Users\yangliu\.codex\skills\chrome-cdp-ws-daemon\scripts'); from cdp_client import cdp_call, get_cookies; from cdp_actions import list_pages, get_active_page; print(cdp_call('Browser.getVersion')); print(list_pages()); print(get_active_page()); print(get_cookies('https://example.com/'))"
```

## 连接自己日常使用的 Chrome

1. **Chrome 144+ 的推荐方式（本机是 148）**：在日常 Chrome 打开 `chrome://inspect/#remote-debugging`，启用 “Allow remote debugging” / “允许远程调试”，按页面提示确认。一般切换后立即生效，不需要关掉已有窗口；如果页面没有出现对应选项，确认 Chrome 已更新到 144+ 后重启浏览器再打开该页面。随后运行 `instance list`，默认 profile 的实例应可被发现。
2. **独立调试实例方式（不改默认 profile）**：Chrome 136+ 会忽略默认 user-data-dir 上的 `--remote-debugging-port`，所以必须指定一个独立目录。示例（仅关闭你自己启动的这个调试实例，不要结束日常 Chrome）：

```powershell
& "C:\Program Files\Google\Chrome\Application\chrome.exe" `
  --remote-debugging-port=9222 `
  --user-data-dir="$env:LOCALAPPDATA\ChromeCdpProfile"
```

首次在该窗口登录需要的站点后，cookie 会保存在该独立 profile 中。下次仍用同一 `--user-data-dir` 和端口启动，才能复用登录态。不要在 Chrome 运行时复制默认 profile 的数据库文件。

3. **是否需要重启**：用 `chrome://inspect` 开关通常无需重启；独立端口方式如果该独立实例已在运行，需要先退出这个调试实例再带参数启动（不能影响日常 Chrome）。Chrome 完全退出后 CDP 不可用；重新打开 Chrome 后，daemon 会在下一次显式 CDP 操作时重新连接，必要时执行 `restart --instance <instance-id>`。
4. **安全提醒**：CDP 打开后，本机同用户进程可以控制浏览器、读取登录态。只在需要时开启，不用时关闭调试开关或停止独立调试实例。

## 本次实测结果

测试使用独立临时 profile 启动 Chrome 148.0.7778.217 的 headless 实例（端口 9222），未修改、未关闭用户默认 Chrome：

- `instance list --json`：发现 `chrome-profile-9222`，`source=remote_debugging_port`，端口 9222。
- `start --instance chrome-profile-9222`：`CDP daemon started and ready, pid=9584`。
- `status --instance ...`：`ws_connected=true`，`cdp_mode=remote_debugging_port`，`connection_session_id` 非空。
- `test --instance ...`：`ok=true`，`product=Chrome/148.0.7778.217`，`protocol_version=1.3`，`pages=1`。
- `list-pages`：`https://example.com/ — Example Domain`，targetId `1657C5ED...`。
- `eval-js 'document.title'`：`Example Domain`。
- `active-page`：`source=live_focus`，返回同一页面。
- `eval-js` 设置 `document.cookie` 后：`cookies inspect` 返回 1 条脱敏元信息，`cookies get` 返回 `{"cdp_daemon_test":"ok"}`。
- `snapshot -i -c --json`：返回交互元素 `@e1 [a] "Learn more"`。
- Python SDK：`cdp_call/get_cookies/list_pages/get_active_page` 全部成功。
- `restart` 后 `test` 仍成功；`stop` 输出 `CDP daemon stopped`，随后 `status` 输出 `Not running`，无残留 daemon 进程。
- 测试结束后只关闭临时 Chrome profile 实例。

## 遗留问题 / 注意

- Windows 上本地 IPC 是“回环 TCP + 随机 token + 用户目录端点文件”的替代实现，不是 Unix Socket；端点文件含本机 IPC token，请勿分享或提交到仓库。
- macOS 专有的 Chrome 授权弹窗自动点击和 Swift 前台窗口标题读取在 Windows 不可用；Windows 需要用户按上面步骤手动允许远程调试。
- 命令行操作若未设置 `CHROME_CDP_INSTANCE`、未写 `default_instance`、也未传 `--instance`，`start/test/restart` 可按唯一实例自动选择，但后续数据命令建议显式传 `--instance` 或设置环境变量，避免不同实例间串连。
- `auth-click-test` 在 Windows 返回 `unsupported: only macOS supports AppleScript auto-click`，属于预期行为。

## Windows 自动点击 Chrome「允许远程调试」弹窗（2026-12-26 补）

- 原版自动点击仅 macOS（AppleScript）；Windows 上 _start_auth_prompt_autoclicker 直接 return None，daemon 的 auth_autoclick_enabled 为 false，Chrome 的「要允许远程调试吗？」弹窗没人点，ws 连接 15s 超时。
- 新增 scripts/win_auth_autoclick.ps1（UIAutomation：在 Chrome_WidgetWin_1 窗口内找 ControlType=Button、Name 为「允许」或「Allow」的按钮并 Invoke）。
- daemon.py：_start_auth_prompt_autoclicker 在 win32 下用 powershell.exe -NoProfile -ExecutionPolicy Bypass -File 启动该 watcher（CREATE_NO_WINDOW）；_run_auth_prompt_autoclick_test 也支持 win32；status 的 auth_autoclick_enabled 对 win32 为 true。
- 验证：daemon start 后自动点击弹窗，ws_connected=true，0 次连接失败。
