# 断电安全关机配置

## 流程

| 网页主页状态 | 含义 |
|---|---|
| **无任务计划** | 市电正常 |
| **断电倒计时中** | 检测到市电断开，开始倒计时（默认 300 秒）。倒计时内恢复供电 → 取消，回到“无任务计划” |
| **安全关机进行中** | 断电超过倒计时（或 UPS 报告低电量）。**此后恢复供电也不会中止**：<br>1. 同时登录列表中每台设备执行指定 bat；<br>2. 反复检测，直到确认每台都已关机（ping 和 SSH 端口都无响应，连续 3 次）；<br>3. 全部关机，或等待超过 `device_wait_seconds`（默认 600 秒）后，服务器执行 `scripts/before_shutdown.sh`、`scripts/shutdown.sh`（默认 `systemctl poweroff`），并关闭自身服务。 |

- 只有执行 `sudo bash stop.sh` 才能中断安全关机。之后再启动服务时**不会自动续跑**，而是重新判断供电状态，避免来电后把刚开机的设备再关掉。
- 网页只能查看状态，所有配置都在服务器上修改，**修改后需重启服务**：在程序目录（UPS-Control）执行 `sudo bash stop.sh && sudo bash start.sh`。
- 本 README 和 *.example.* 位于数据目录，由程序每次启动时更新；你的 shutdown.json、密钥不会被覆盖，升级程序也不受影响。

## 1. 填写设备列表

```bash
sudo cp shutdown/shutdown.example.json shutdown/shutdown.json
sudo nano shutdown/shutdown.json
```

| 字段 | 说明 |
|---|---|
| `mode` | `dry-run` 演练（默认）：走完倒计时和安全关机流程、记录每一步，但不执行 bat、不关机。确认无误后改为 `live` |
| `countdown_seconds` | 断电倒计时，默认 300 秒（5 分钟） |
| `low_battery_immediate` | 倒计时中 UPS 报告低电量时立即进入安全关机，默认 `true` |
| `device_wait_seconds` | 安全关机时最多等待其他设备关机多久，默认 600 秒；超时则记录未关机的设备，服务器照常关机 |
| `check_interval_seconds` / `offline_confirm_checks` | 每 5 秒检测一次；连续 3 次无响应才算已关机 |
| `command_timeout_seconds` / `retry_seconds` | 执行 bat 的超时；SSH 连接失败时每 30 秒重试 |
| `devices[].name` | 显示名称 |
| `devices[].ip` | 设备的静态 IP |
| `devices[].user` | Windows 登录用户名（建议管理员账号，普通账号远程执行 `shutdown` 可能被拒绝） |
| `devices[].bat` | 设备上关机 bat 的完整路径，JSON 里反斜杠要写两个：`"C:\\ups\\shutdown.bat"` |
| `devices[].port` | SSH 端口，默认 22 |
| `devices[].enabled` | `false` 时跳过这台设备 |
| `devices[].foreground` | `true`：在该设备的**桌面上前台运行 bat**，能看到 bat 窗口，效果与双击相同（默认 `false`：后台运行，看不到窗口）。详见下方“前台执行” |

## 2. 在每台 Windows 上开启 SSH（管理员 PowerShell）

```powershell
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Start-Service sshd
Set-Service -Name sshd -StartupType Automatic
```

安装会自动创建防火墙规则放行 TCP 22。

## 3. 把服务器公钥加到 Windows

服务器上第一次执行 `sudo bash start.sh`（或 start2.sh）会自动生成 `shutdown/id_ed25519`，查看公钥：

```bash
sudo cat shutdown/id_ed25519.pub
```

**管理员账号**（Administrators 组成员）——公钥写入 `C:\ProgramData\ssh\administrators_authorized_keys`（管理员 PowerShell）：

```powershell
Add-Content -Path C:\ProgramData\ssh\administrators_authorized_keys -Value 'ssh-ed25519 AAAA...（整行公钥）'
icacls.exe "C:\ProgramData\ssh\administrators_authorized_keys" /inheritance:r /grant "Administrators:F" /grant "SYSTEM:F"
```

**普通账号**——写入 `C:\Users\<用户名>\.ssh\authorized_keys`。

## 4. 放置关机 bat

参考 `shutdown/windows-shutdown.example.bat`，复制到每台设备的 `bat` 路径（如 `C:\ups\shutdown.bat`）。bat 里可以先停止业务服务，最后执行 `shutdown /s /f /t 5`。

## 5. 检查连接（不会执行 bat）

```bash
cd UPS-Control   # 程序目录
sudo python3 app.py devices-check
```

逐台显示 ping、SSH 端口、免密登录、bat 是否存在。

## 前台执行（foreground）

Windows 的 SSH 服务启动的程序只能在后台会话运行，**无法直接显示到桌面**（Windows 的会话隔离，与权限无关）。
`"foreground": true` 时，服务器通过 SSH 让 Windows 自带的任务计划程序在你的桌面会话里启动 bat：

1. 检查 `user` 是否已登录这台电脑的桌面；
2. 已登录：创建/更新任务 `UPS-Control-Shutdown`（管理员权限、只在已登录桌面运行）并立即运行，bat 窗口出现在桌面上，SSH 立刻返回，bat 不受 SSH 超时影响；
3. 未登录（没有桌面可显示）或前台启动失败：自动改为后台执行，关机不会落空。

Windows 上无需任何手动设置。要求 `user` 就是平时登录桌面的那个账号。

## 5.1 单独测试关闭一台设备（会真的执行 bat）

不用断电，只运行“执行 bat → 等待确认关机”这一步（与断电后的流程相同，不关服务器本机）：

```bash
sudo python3 UPS-Control/app.py device-shutdown 办公室电脑   # 名称或 IP；--yes 不询问，--no-wait 不等待关机
```

记录在数据目录 `logs/device-shutdown.log`。bat 最后一行请写 `exit /b 0`；通过 SSH 运行时不能用 `timeout` 等待，用 `ping -n 31 127.0.0.1 >nul` 代替。

第一次连接会记录设备的主机密钥到 `shutdown/known_hosts`；设备重装系统后需删除该文件中对应的行。

## 6. 演练与正式启用

1. 保持 `"mode": "dry-run"`，重启服务，拔掉 UPS 市电输入：主页依次显示“断电倒计时中”→（5 分钟后）“安全关机进行中”，每台设备显示“演练：未执行 bat”，服务器脚本显示 dry-run。恢复市电后回到“无任务计划”。
2. 再测一次“倒计时内恢复供电”，确认倒计时被取消。
3. 确认无误后改为 `"mode": "live"`，重启服务。建议在维护窗口实测一次真实关机。
