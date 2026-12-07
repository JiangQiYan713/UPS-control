# UPS Control Portable 2.5.0-rc.11

## 2.5.0-rc.11 面板交互与布局测试版

- HTTPS 受控节点区在未选节点时禁用相关操作。脚本编辑改用弹窗，保留语法高亮和未保存修改提示。
- 事件与通知在宽屏分栏显示，两张表分别滚动。供电事件支持按类别、记录和关键词筛选，范围为最近 300 条。
- 运行概览缩小卡片间距，宽屏并排展示供电趋势及监测和通知状态。

## 2.5.0-rc.10 Windows 节点验签超时

节点执行器 `1.3.2` 用二进制文件连接 OpenSSH 验签的标准输入和输出，避免在 Windows SSH 会话里等待管道关闭。监控机先通过 SSH 查询节点版本，节点已运行当前或更新版本时直接返回版本检查结果。仍使用旧验签器且推送报超时的 Windows 节点，可在 HTTPS 面板下载对应节点 ZIP，以管理员身份运行 `py -3 manage.py install` 一次。

## 2.5.0-rc.9 Windows 节点验签与主机名

节点执行器 `1.3.1` 以二进制方式保存 OpenSSH 验签所用的临时签名和公钥文件，保留旧版 OpenSSH 要求的 LF 换行。此修复覆盖 SSH 推送、节点拉取及网页脚本保存。旧 Windows 执行器若已卡在验签，请在升级监控机后，从 HTTPS 面板下载对应节点 ZIP，在节点上用管理员权限执行一次 `py -3 manage.py install`。

“配置查看 → 持续监测 → 主机名称”显示监控机当前的系统主机名。通知标签仍由各自的通知配置决定。

HTTPS 的“安全关机 → 安全关机策略”可分别为全部节点确认关机和等待节点关机超时选择监控机动作。`auto` 沿用原有默认行为，启用了笔记本模式时保持运行，其余情况关闭监控机。显式选择可覆盖自动行为。保存后从下次安全关机生效，演练模式照常模拟流程。

## 2.5.0-rc.8 节点关机脚本编辑

- HTTPS 的“安全关机 → 受控节点”可编辑受管节点上已有的 SH、BAT、CMD。编辑区标出注释、变量、字符串和常用关键字。节点验证签名及文件版本，保存前在脚本同目录写入带时间的 `.bak`，然后原子替换。SH 保存前检查 Bash 语法。读取、检查和保存均无需运行关机脚本。
- 节点执行器 `1.3.0` 及以上支持编辑。新版部署包首次安装时准备默认脚本，Windows 安装及网页推送会修复安装目录和默认 BAT/CMD 的所有者及 ACL。修复范围限于 `C:\UPS-Node` 安装目录及这两个默认脚本。
- 旧节点无法拉取更新时，可在 HTTPS 页面按设备下载专属 ZIP。包内沿用设备标识，更新地址使用当前面板地址。CLI 也可用 `device repackage <设备名> --refresh-update-url` 读取当前面板配置，或用 `--update-url` 手工指定节点可访问的地址。节点仍需运行一次包内安装命令。

## 2.5.0-rc.7 网页节点管理

- 运行概览分别显示网络探测和 SSH/脚本检查。HTTPS 管理员可在“安全关机 → 受控节点”选择任一设备，点击“检查连接”，结果与 `nutdash device check` 使用相同检查。
- “推送签名更新”通过 SSH 向当前选中的受管节点发送签名执行器。仅更新 `actions.py`，节点核对签名和版本后再替换。它不会修改供其它节点定时拉取的更新源。节点先要运行 `1.2.0` 或更新版本。已安装但版本较旧的节点，可在监控机执行 `sudo nutdash device publish`，再在节点执行 `manage.py update confirm` 或等定时拉取。离线包可从新生成的节点 ZIP 重装执行器。
- 受管 Windows 节点可通过 HTTPS 测试、预览、保存 `C:\UPS-Node` 内的 BAT/CMD 路径。自定义脚本及目录须仅允许 Administrators 和 SYSTEM 写入且由其中之一拥有。这里只测试路径和权限。旧 Windows SSH/BAT 条目可做连接检查，接入受管模式后可修改路径及推送。

## 2.5.0-rc.6 节点重新打包

已有节点可以按设备名重新生成部署包。旧 Windows 节点可用现有 SSH 连接传送 ZIP，安装时沿用已有 BAT 的内容并在原条目上切换为受管模式。

## 2.5.0-rc.5 Matrix 只读查询与节点诊断

- Matrix 正文默认显示监控机当前系统 hostname。可在 Matrix 配置的 host_label 字段中自定义名称。命令轮询默认关闭，启用方式见 botconfig/README.md。确认 UPS 转电池后，默认将查询间隔从 30 秒延长到 120 秒。
- Linux/NAS 路径管理会分别报告 SSH 连接或认证错误、旧节点版本和节点文件路径错误。运行概览里的“在线”来自 ping 或 SSH 端口探测，脚本检查还会用实际 SSH 账号验证节点。自定义路径填受控节点上的绝对路径，工作目录以外的目录须在节点的 script-roots.json 中批准。
- 旧 Windows 条目继续使用 SSH BAT 兼容模式。条目包含原有 bat 路径，且没有通过节点包登记的 node_id 时，可以用 OpenSSH Server 和监控机公钥继续工作。用 nutdash device check 检查认证及远端 BAT 路径。

## 2.5.0-rc.4 Linux / NAS 关机脚本路径

USB 扫描兼容 nut-scanner 写在配置行末尾的备用驱动注释。

默认使用节点上的 `/opt/ups-node/safe_shutdown.sh`。设备列表的“关机脚本”列显示节点的默认位置或已配置路径。HTTPS 管理员可在“安全关机 → Linux / NAS 节点关机脚本”中测试路径、预览文件前 8 KiB 或保存路径。节点通过 SSH 应答，保存成功后立即生效。脚本放在受控节点上，由节点管理员维护。留空后保存恢复默认。已配置的自定义路径出错时，节点会报告失败。

其他目录由节点管理员在 `/opt/ups-node/script-roots.json` 中事先批准，格式例如 `["/srv/ups-scripts"]`。文件和上级目录必须由 root 持有，普通用户没有写权限。脚本须为实际存在的普通 `.sh` 文件，保存时校验 Bash 语法。已有节点通过签名分发更新到 1.1.0 执行器后，即可使用网页配置。

新节点安装时生成 `/opt/ups-node/safe_shutdown.exam.sh`，用来检查选定的脚本或系统回退命令。运行 `sudo /opt/ups-node/safe_shutdown.exam.sh` 进行检查。

## 2.5.0-rc.3 用 nutdash 接入 UPS

| 命令 | 用途 |
|---|---|
| `nutdash ups list` | 显示当前监控目标和状态，列出本机 NUT 提供的 UPS。 |
| `nutdash ups scan` | 用 `nut-scanner -U` 扫描本机 USB。这一步只读。 |
| `nutdash ups regist` | 交互式选择本机已配置的 UPS，或扫描并配置新 USB UPS。 |
| `nutdash ups unregist` | 确认后解除监控目标并暂停采集，保留历史数据和 NUT 系统配置。 |

已有远程 NUT 时，运行 `nutdash ups regist 名称@地址`，例如 `nutdash ups regist ladis@192.0.2.30`。命令会先读取 UPS 状态，再保存目标。直接传本地名称时默认使用 `127.0.0.1`。

自动配置 USB 需要本机的 NUT 服务端、`nut-scanner` 和 systemd。若没有现成的 NUT UPS，`regist` 会提示选择 USB UPS 和名称（默认 `ladis`）。确认后新增 NUT 设备段。仅当 NUT 的 MODE 为 `none` 时，改为 `standalone`。本机驱动和服务启动失败，或 UPS 状态读不通时，恢复原配置。NUT 处于 `netclient` 或使用定制配置时，可以先手动配置，再按 `名称@地址` 注册。

注册或注销后，正在运行的 UPS Control 服务会重新加载。停止中的服务保持停止，配置在下次启动时生效。当前只监控一个 UPS。新的目标从新的采样状态开始判断断电事件。

## 2.5.0-rc.2 全局命令与节点分发

新安装会将 `nutdash` 链接到 `/usr/local/bin`。已有部署升级后，执行一次 `sudo bash install-cli.sh`。在任何目录执行 `nutdash` 可查看用法。监控服务目录应由管理员管理。运维命令需要管理员权限。普通账户运行时，`nutdash` 会调用系统 sudo；看帮助和检查更新可直接执行。自定义数据目录可在子命令前用 `--data /绝对路径` 指定。

- `nutdash start` 在服务已运行时直接返回。`reload` 停止再启动，重新读取配置。`autostart disable [confirm]` 只关闭开机自启；`stop [confirm]` 才停止运行中的监控服务。
- `device check` 仅检查连接。`device shutdown` 和 `device shutdownall` 会真的执行节点关机，即使配置为演练。批量命令只处理已启用节点，并不会关监控机。省略 `confirm` 时需要交互确认。
- `nutdash update check` 查询 GitHub Releases；正式版本只追踪正式版，RC 可接收更新的 RC 或正式版。`sudo nutdash update confirm` 仅接收带 GitHub SHA-256 的官方部署 ZIP，校验清单后停止服务、切换程序目录并重启，启动失败时恢复旧程序。备份路径会打印出来。ZIP 方式安装才支持此命令，数据目录和外置密码保留。
- 关机倒计时默认仍是 300 秒，节点等待默认 600 秒。请在实际 UPS 续航和业务关机耗时确认后再调整现场配置。

### 卸载和笔记本节电

- `nutdash uninstall` 会提示输入 `confirm`，也可以直接运行 `nutdash uninstall confirm`。卸载停止监控，移除该部署的开机自启和全局命令入口，清理通过安装清单校验的程序文件。配置、数据库、日志、密钥、节点包、外置 HTTPS 密码和本地自定义文件保留。Git 工作区保留源文件。
- 默认 `laptop_power_saver` 为 `auto`，检测到 Linux 内置电池时启用。也可以在 `UPS-Control-data/config/settings.json` 中设为 `enabled` 或 `disabled`，重启后生效。
- UPS 确认进入电池供电（`OB`）时，通过 Linux `powerprofilesctl` 切换到 `power-saver`。确认市电恢复（`OL`）后恢复此前的配置。短暂失联时继续保持节电。该功能独立于负载关机的倒计时、低电量阈值和演练模式。
- 启用笔记本模式时，实际执行流程只关负载节点，笔记本保持监控以记录复电。请确保系统安装了 `power-profiles-daemon`，并按值守需求配置合盖和空闲的睡眠策略。面板“笔记本节电”显示当前状态。

例如，登记一台 Linux 节点并开启节点更新：

```bash
sudo nutdash device create backup-01 linux --ip 192.0.2.21 --update-url https://ups.example.org:8765
sudo nutdash reload
```

生成的 ZIP 位于 `UPS-Control-data/node-export/`。每台节点各生成一份，包内包含节点标识、地址、监控机公钥与指纹、更新签名公钥以及平台通用的安装和执行脚本。请一次性将 ZIP 拷到对应节点，解压到仅管理员可写的临时目录后，按包内 README 安装。更新后二进制执行逻辑从签名更新源获取，无需再搬运 ZIP。若不提供 `--ip`，命令会交互询问。默认尝试使用监控机上次成功启动的局域网监听地址。若该地址是回环或通配地址，请提供 `--update-url`，或用 `--offline` 明确关闭更新。Windows 默认 SSH 账户为 Administrator，可通过 `--user` 选择本机已有的管理员账户。Linux/NAS 使用 root 的受限公钥入口。可用 `--ssh-source` 将该公钥限制到监控机的固定来源 IP。

`sudo nutdash device publish` 将当前监控机程序包中的节点执行器版本指定为最新版并签名。面板的 `/node-updates/current.json` 只提供这一通用签名包。HTTPS 节点使用随包分发、仅能下载更新的独立凭据。一份签名更新可供所有兼容节点使用。只有签名正确且版本更高时，节点才会安装。监控机中的两套私钥均保存在管理数据目录内。发布新版时提高 `node/actions.py` 的版本号，再部署到监控机并执行 publish。节点包对系统管理工具的依赖和 NAS 适用范围见包内 README。

### 已有节点重新打包

`sudo nutdash device repackage '设备名'` 按现有条目生成专属 ZIP，保留设备配置和已有的节点标识。已有旧包时沿用更新地址、离线状态和 SSH 来源限制，可用 `--update-url` 或 `--offline` 调整本次安装包。若旧包已丢失，按监控机当前监听地址推断更新地址，也可显式指定。

对仅有 SSH 公钥和 BAT 的 Windows 条目，操作顺序如下。

1. 在监控机执行 `sudo nutdash device repackage '设备名' --update-url https://监控机地址:端口`。把 ZIP 拷到对应节点。需要传送时可加 `--push`，它用该条目现有的 SSH 账号、端口和密钥，经 SFTP 把 ZIP 放到 BAT 同级目录，不会解压或安装。监控机须已经信任节点的 SSH 主机密钥，节点须允许 SFTP 且目标目录可写。传送失败时可从 `UPS-Control-data/node-export/` 手动取包。HTTPS 更新包含专用下载凭据，请限制访问。
2. 在 BAT 所在目录下新建一个仅管理员可写的子目录解压，也可以用其他仅管理员可写的临时目录。在解压目录打开管理员终端，运行 `py -3 manage.py install --adopt-legacy`。安装会读取旧配置中的 BAT 路径，将脚本复制到 `C:\UPS-Node\safe_shutdown.bat`（原脚本为 `.cmd` 时则为 `safe_shutdown.cmd`），并备份再替换该监控机已有的普通公钥授权。脚本由 SYSTEM 在后台从安装目录执行。原脚本依赖桌面、相对路径或同目录文件时，先确认这些依赖可以在新环境正常工作。
3. 安装成功后，在监控机执行 `sudo nutdash device activate '设备名'`，再执行 `sudo nutdash reload`。`activate` 通过 SSH 检查节点标识及是否读到复制后的脚本，检查通过才在原条目上加入节点标识，原有地址、账号、端口、BAT 路径和启用状态保留。安装更换 SSH 授权以后，原有 SSH 关机方式会失效，安排在市电正常时连续完成安装、切换和重载。原来启用前台运行的设备，确认脚本可在 SYSTEM 后台运行后，安装和切换时各加 `--allow-background`。

已接入受管模式的节点使用受限 SSH 公钥，重新生成包后可手动传送；仅更新执行器时使用签名更新即可。

## 2.5.0-rc.1 面板访问方式

首次启动后，从数据目录的 `config/web.example.json` 复制为 `config/web.json`，按需修改后重启服务：

```json
{
  "mode": "https",
  "host": "127.0.0.1",
  "port": 8765
}
```

- `http` 提供无需登录的只读面板。若要供局域网访问，把 `host` 改成监控机的固定 IPv4 地址。
- `https` 对页面、API 和 CSV 一律要求浏览器输入用户名 `admin` 与密码，已认证后可按本版说明修改受控 Linux/NAS 的脚本路径。启动前，在 **`UPS-Control/` 的上一级目录** 创建 `UPS-Control-password.txt`，写入一行 UTF-8 密码。文件须由服务账户拥有且权限为 `0600`。使用启动脚本时服务账号为 root。密码文件独立于代码包及数据目录，修改后重启生效。
- HTTPS 可使用数据目录 `config/tls.crt` 和 `config/tls.key` 下已有的证书和私钥。缺少证书时，启动脚本会生成本地自签名证书。请在输入密码前为客户端配置可信证书，证书须与访问地址匹配。
- `config/web.json` 存在时，此文件决定唯一的监听地址、端口和协议，优先于命令参数、`start2.sh` 的默认局域网地址和 `run.conf`。缺少该文件时沿用原来的启动参数。旧部署使用 `--tls` 也需要创建密码文件。配置或密码有误时，HTTPS 启动失败。

安装、升级或运行后，可用 `sudo bash status.sh` 查看实际监听地址。在目录结构中，密码文件与 `UPS-Control/` 同级：

```text
部署目录/
  UPS-Control/
  UPS-Control-data/
  UPS-Control-password.txt
```

## 2.4.2 变更：bat 可在 Windows 桌面上前台运行

- 设备配置新增 `"foreground": true`：关机时 bat 在该电脑的**桌面上前台运行**，能看到窗口，效果与双击相同，也不再受 SSH 超时影响（以前通过 SSH 后台运行，超过 `command_timeout_seconds` 会被 Windows 连同 SSH 会话一起结束）。
- 原理：Windows 的 SSH 服务无法直接把程序显示到桌面，程序改为通过 SSH 让 Windows 自带的任务计划在已登录的桌面会话中启动 bat（任务名 `UPS-Control-Shutdown`，自动创建，Windows 上无需手动设置）。
- 该用户未登录桌面或前台启动失败时自动改为后台执行。`devices-check` 会显示当前是否已登录桌面；`device-shutdown` 同样按此方式执行。
- 不加该项时行为与以前相同。


## 2.4.1 变更：单独测试“关闭一台 Windows”、bat 不再反复执行

- 新增命令，**只运行安全关机里“让一台 Windows 执行 bat 并确认关机”这一步**，不用断电、不看 dry-run/live、不关服务器本机，服务运行中也能用：
  ```bash
  sudo python3 UPS-Control/app.py device-shutdown 办公室电脑          # 名称或 IP；会要求输入设备名确认
  sudo python3 UPS-Control/app.py device-shutdown 192.168.31.21 --yes  # 不询问
  sudo python3 UPS-Control/app.py device-shutdown 办公室电脑 --no-wait  # 只执行 bat，不等关机
  ```
  逐行显示进度（检测、执行 bat、结果、确认离线），与断电后的流程完全相同（同样的 SSH 参数、超时、重试、离线确认）；Ctrl+C 停止等待；记录在 `logs/device-shutdown.log`。只想检查连接、不执行 bat 仍用 `devices-check`。
- **bat 只要执行到了就不再重复执行**：以前 bat 返回非 0（例如已预约关机时再次 `shutdown /s` 返回 1190）会被当作失败，每 30 秒重跑一次，Windows 反复弹关机提示。现在只有 SSH 连不上或找不到 bat 才重试；bat 返回非 0 会在状态里注明，然后只等待设备关机。


## 2.4 变更：Linux 开机自启（可选）、关机前先断开数据库

- 新增 `autostart.sh`，**不再需要 MCSManager**（MCSManager 跑在会被 bat 关掉的机器上时尤其如此）：
  - `sudo bash UPS-Control/autostart.sh on`：注册 systemd 服务 `ups-control.service`，开机自动运行（入口 `start2.sh`，等待 192.168.31.60 就绪），并立即启动；如有手动启动（后台/MCSManager）的服务，先停掉再接管。加 `--local` 改用 `start.sh`。
  - `sudo bash UPS-Control/autostart.sh off`：取消自启并停止；`autostart.sh status`：查看。
  - 设置后照常用 `start.sh` / `start2.sh` / `stop.sh` / `status.sh`，它们自动改为 `systemctl start/stop`，不会出现第二个服务。日志：`journalctl -u ups-control -f`（完整日志仍在 `logs/app.log`）。
  - 开机时网络或 UPS 驱动未就绪导致启动失败，会每 10 秒重试；安全关机完成后的正常退出不会被重新拉起。
  - 升级不用重新执行 on：`stop.sh` → 解压覆盖 → `start.sh`。
- **实际执行（live）的最后一步改为**：其他设备全部确认关机（或等满 `device_wait_seconds`）→ `before_shutdown.sh` → 停止采集/通知线程并**断开数据库**（WAL 写回主库）→ 执行 `shutdown.sh` 关闭本机 → 服务退出。数据库在关机命令之前就已安全关闭；`shutdown.sh` 的执行结果只写入 `logs/app.log`，网页“脚本执行记录”中显示为“已交给系统关机”。演练模式不变。
- 下次开机后已完成的关机流程不会续跑，主页回到“无任务计划”。


## 2.3 变更：网页外观、主题、多端适配、图表悬停、Matrix 消息模板

- **4 种主题**，页面右上角切换：默认白、默认黑、甜酷日间、甜酷夜间（紫粉霓虹、像素爱心、故障条）。选择保存在当前浏览器，不改服务器配置；首次打开跟随系统深浅色。系统开启“减少动态效果”时关闭动画。
- **PC / Pad / 手机适配**：Pad 竖屏侧边栏收成图标栏；手机顶部吸顶导航、可横向滑动，指标两列，表格可横向滑动，触控目标加大，Android 下拉框不触发页面缩放，兼容刘海屏安全区。修复长页面时侧边栏背景不到底。
- **折线图**：按实际宽度绘制（手机上文字清晰）；鼠标悬停、手指点按或滑动、键盘左右键，显示该时间点的数值、完整时间和 UPS 状态；首页每 30 秒自动刷新。
- **Matrix 消息格式可自定义**：`botconfig/matrix.json` 的 `template` / `templates` 支持占位符，详见数据目录 `botconfig/README.md`；`sudo python3 app.py matrix-preview` 预览（不发送）。不配置时格式与以前完全相同。

## 2.2.0 变更：前台运行，可交给 MCSManager 管理

- `start.sh` / `start2.sh` 新增 `--foreground`：服务在前台运行，**进程存活即“运行中”，进程退出即“已停止”**，面板能正确显示状态。不加该参数时与以前一样放到后台、脚本立即返回。
- 前台运行时：事件（断电、来电、倒计时、安全关机、通信中断等）和错误实时输出到控制台；控制台输入 `status` 显示一行当前状态，输入 `stop` 停止；Ctrl+C / SIGTERM 同样正常收尾退出。网页轮询请求不刷屏，完整日志仍在数据目录 `logs/app.log`。
- 安全关机完成后服务自行退出，面板会显示为已停止。
- `stop.sh` / `status.sh` 对前台运行的实例同样有效。

## 用 MCSManager 管理

在 MCSManager 新建实例（类型选通用/任意控制台程序），按下面填写：

| 项目 | 填写 |
|---|---|
| 工作目录 | `UPS-Control` 的**上级目录**（这样在面板的文件管理里也能编辑 `UPS-Control-data` 里的配置） |
| 启动命令 | `bash UPS-Control/start2.sh --foreground`（本机测试用 `bash UPS-Control/start.sh --foreground`） |
| 关闭命令 | `stop`（默认的 `^C` 也可以） |
| 输入/输出编码 | UTF-8 |

- 若工作目录直接指向 `UPS-Control`，启动命令写 `bash start2.sh --foreground` 即可。
- **MCSManager 守护进程需要以 root 运行**（Linux 一键安装默认就是 root）：读取 UPS、远程关机、执行 shutdown.sh 都需要 root。
- 在面板里**一定要带 `--foreground`**：不带时脚本把服务放到后台就退出，面板会显示“已停止”，但服务其实还在跑。
- “随守护进程自动启动”开不开由你决定：开了等于开机自启（start2.sh 开机时最多等 60 秒 DHCP）。“崩溃自动重启”可以开；注意被中断的安全关机重启后不会续跑（设计如此）。
- 同一时间只能运行一个：已经用命令行 `start.sh` 在后台启动时，面板里启动会提示“服务已在运行”并退出，先 `sudo bash stop.sh`。
- 升级：面板里停止实例 → 在上级目录解压覆盖新 zip → 启动实例。

## 2.1.0 变更：程序与配置/数据分开存放

- 压缩包解压出的文件夹固定叫 **`UPS-Control/`**（不再带版本号），里面只有程序。全部配置和数据放在它旁边的 **`UPS-Control-data/`**：

  ```text
  某个目录/
    UPS-Control/          程序（升级时用新 zip 解压覆盖）
    UPS-Control-data/     配置与数据（升级不动它）
  ```
- **升级**：`sudo bash stop.sh` → 在同一个上级目录执行 `unzip -o UPS-Control-Portable-v新版本.zip` → `sudo bash start.sh`（或 start2.sh）。配置、设备列表、SSH 密钥、脚本、数据库、日志都不受影响。
- 首次启动自动创建 `UPS-Control-data/`，把 `templates/` 里的示例与默认脚本复制进去。之后**只改数据目录里的文件**；程序包里的 `templates/` 只是模板。数据目录里的 `README.md` 和 `*.example.*` 每次启动刷新为新版说明，其余文件（你的 json、脚本、密钥）从不覆盖。
- **从 2.0 及以前升级**（数据在程序包里）：
  - 旧版文件夹（如 `UPS-Control-Portable-v2.0.0/`）和新的 `UPS-Control/` 并排放：先在旧目录 `sudo bash stop.sh`，再在新目录执行 `sudo bash import-old.sh ../UPS-Control-Portable-v2.0.0`，把旧配置和历史数据**复制**到数据目录（旧目录不改动），然后 `sudo bash start.sh`。首次启动时如果发现这样的旧目录会给出提示。
  - 如果直接把新程序解压/覆盖进了带旧数据的文件夹：start.sh 会自动把包内的 config、data、botconfig、shutdown、scripts、logs、backups 移到数据目录，并在 `UPS-Control-data/logs/layout-migration.log` 记录。
  - 两种方式都只往空数据目录迁移，数据目录已有数据时拒绝，不会覆盖；旧版服务仍在运行时也拒绝。
- 可用 `sudo UPS_DATA_DIR=/绝对路径 bash start.sh` 把数据目录放到别处（stop.sh / status.sh 要带同样的变量）。数据目录不能放在程序目录里面。
- 网页底部显示当前数据目录和程序目录。脚本新增环境变量 `UPS_DATA_DIR`。

## 2.0.0 变更（不兼容 1.x 的关机逻辑与网页登录）

- **断电倒计时 → 安全关机**：市电断开后进入“断电倒计时”（默认 5 分钟），期间恢复供电自动取消；超时（或倒计时中 UPS 报告低电量）进入“安全关机”，**此后恢复供电也不会中止**：通过 SSH 登录 `shutdown/shutdown.json` 列出的每台 Windows 设备执行指定 bat，反复检测直到全部确认关机（最多等 10 分钟），然后执行本机 `before_shutdown.sh`、`shutdown.sh` 并关闭自身服务。详见 `shutdown/README.md`。
- **网页无需登录、只读**：去掉管理员密码；网页只显示状态、记录和配置，不能修改。所有配置在服务器上编辑文件后重启服务生效。
- **主页最显眼位置显示 UPS 工作状态**：无任务计划 / 断电倒计时中（剩余时间）/ 安全关机进行中（各设备进度）。
- **默认 HTTP**：install.sh、start.sh、start2.sh 默认都不启用 HTTPS（仍可加 `--tls`）。
- 默认演练（`"mode": "dry-run"`）：走完全部流程并记录，但不执行 bat、不关机；确认后改为 `live`。
- 新增 `sudo python3 app.py devices-check`（检查每台设备的 ping、SSH 免密登录、bat 是否存在，不执行 bat）和 `plan-check`。
- Matrix 默认推送新增：进入安全关机、其他设备已关机/服务器开始关机、安全关机被中断。
- 删除：管理员密码与 reset-password、网页编辑设置/脚本、演练按钮、旧的 shutdown_after_seconds / 关机前 OB 复查 / 来电取消关机逻辑。

## 1.2.0 变更

- 新增 **Matrix 事件通知**，可替代邮件：在 `botconfig/matrix.json` 填写服务器、机器人账号、密码和聊天室，start.sh / start2.sh 启动后，断电、来电、低电量等事件会自动发到该聊天室。详见 `botconfig/README.md`。
- Matrix 与邮件共用投递队列：失败自动重试，网络恢复后补发，网页“事件与投递”可看到状态和错误原因；同一条通知重试不会在聊天室里重复出现。
- `sudo python3 app.py matrix-test` 发送一条测试消息；`sudo python3 app.py matrix-check` 只检查配置格式。启动时 start.sh 会显示 Matrix 是否启用；配置有误只提示，不阻止监控。
- 网页概览“通知状态”显示 Matrix 状态。

## 1.1.1 变更

- 新增 `start2.sh`：用于 DHCP 静态分配为 192.168.31.60 的局域网服务器，只在该地址上提供网页，供同一局域网设备访问。启动前确认本机已获得该地址（最多等 60 秒），ufw 未放行端口时给出提示，不修改防火墙。不在该服务器上运行时会拒绝启动，属预期行为。

## 1.1.0 变更

- 取消 systemd 注册和开机自启；主机重启后需进入本目录执行 `sudo bash start.sh` 才开始监控。
- `start.sh` 改为后台运行（记录 `runtime/app.pid`，记住上次启动参数到 `config/run.conf`）。
- 新增 `stop.sh`（同时关闭网页与监控）和 `status.sh`。
- `install.sh` 不再生成 systemd 单元，并清理旧版本留下的自启注册。

面向 shibainu-MS-TZZ-H610M / LADIS UPS 的本地网页管理包。中文界面，离线运行，无 pip/npm 依赖。Python 3.8+、现有 NUT（含 `/usr/bin/upsc`），默认不开机自启（需要时 `sudo bash autostart.sh on`，见 2.4）；默认 HTTP、网页无需登录且只读；远程关闭 Windows 设备使用系统 ssh（openssh-client）。

## 三步部署

1. 在服务器的**最终存放位置**解压整个 ZIP，然后进入 `UPS-Control`。首次启动会在旁边创建 `UPS-Control-data`。请先留好磁盘空间，不要在服务运行时搬动目录。
2. 从这个目录执行：

   ```bash
   sudo bash install.sh --host 0.0.0.0 --port 8765
   ```

   （在 192.168.31.60 那台服务器上，之后用 `sudo bash start2.sh` 启动。）
3. 打开 `http://192.168.31.60:8765`，无需登录。主页顶部显示 UPS 工作状态。
4. 安全关机：按 `UPS-Control-data/shutdown/README.md` 填写 `UPS-Control-data/shutdown/shutdown.json`、在每台 Windows 上开启 SSH 并加入本机公钥、放置关机 bat，执行 `sudo python3 app.py devices-check` 检查，再重启服务生效。默认演练。
5. 通知：按 `UPS-Control-data/botconfig/README.md` 填写 `UPS-Control-data/botconfig/matrix.json`，执行 `sudo python3 app.py matrix-test` 确认能收到消息，再重启服务生效。

若仅本机访问，使用 `sudo bash install.sh`，默认只监听 `http://127.0.0.1:8765`。默认 HTTP 无需登录，能查看设备列表和事件。需要限制访问时请配置 HTTPS 密码模式。两个模式均为只读。安装不会调整路由器、防火墙或公网访问策略。

**安装动作：**初始化数据目录 → 在线备份旧数据并导入事件 → 停止旧自定义监视器/执行器 → 再备份并补导入停止前最后一批事件 → 通过 start.sh 首次启动新版 → 检查成功后禁用旧自定义服务的自启动。迁移失败时会停止切换或恢复旧服务。**原文件不删除**，这是为回退保留的原始副本；新版不再把业务数据写入原目录。旧版服务原先 active/enabled 状态会被记录。

现有 `nut-driver`、`nut-server` / `upsd` 继续提供 USB 数据；安装不重写 `/etc/nut`，不启用被屏蔽的 `nut-monitor`。网页服务启动即启动采集、事件检测、邮件和自动化后台线程，**关闭网页标签页或终端不会停止记录**。**默认不开机自启**（可用 `autostart.sh on` 开启）：未开启时，重启主机后必须执行 `sudo bash start.sh` 才会重新开始监控；执行 `sudo bash stop.sh` 同时关闭网页和监控。仅双击 HTML 不会启动服务。

## 目录结构

```text
UPS-Control/                    程序（升级时整包覆盖，不存放任何配置和数据）
  app.py / core.py / layout.py   程序源代码
  start.sh / start2.sh / stop.sh / status.sh / import-old.sh
  templates/                    数据目录的初始模板（示例配置、默认脚本、说明）
  web/                          离线前端
UPS-Control-data/               配置与数据（升级不动）
  README.txt                    本目录说明
  config/settings.json          采样参数、SMTP 与脚本超时配置（0600）
  config/tls.crt / tls.key       本地 HTTPS 证书与私钥（仅使用 --tls 时生成）
  shutdown/shutdown.json         安全关机设置与设备列表（从 shutdown.example.json 复制）
  shutdown/id_ed25519(.pub)      登录 Windows 设备用的 SSH 密钥（首次启动自动生成）
  shutdown/known_hosts           各设备的 SSH 主机密钥
  config/web.json               可选的面板协议、监听地址和端口
  config/run.conf               上次成功启动的监听地址/端口/TLS
  botconfig/matrix.json          Matrix 通知配置（含密码，0600；从 matrix.example.json 复制）
  data/ups.sqlite3               新事件、连续采样、邮件队列、脚本任务、审计
  data/migration-report.json     旧版迁移和策略检查报告
  backups/legacy-时间/           原数据库一致性备份、旧代码、配置、日志
  scripts/*.sh                  本机事件脚本与关机脚本（在服务器上编辑）
  scripts/history/              修改前脚本版本
  logs/app.log*                 应用轮转日志
  logs/service-stderr.log        启动错误日志
  runtime/                      锁、PID、Matrix 登录缓存、脚本快照与执行输出
```

数据目录默认是 `app.py` 所在目录旁边的 `UPS-Control-data`（或 `UPS_DATA_DIR`），**不依据运行命令时的工作目录**。本包不在 `/etc/systemd/system/` 注册任何服务（旧版本留下的注册会在安装时清理）；OS 的 NUT 二进制和现有配置仍属于系统组件。安装不会复制一个 Python 环境或 NUT USB 驱动到包里。

脚本可以管理主机业务，因而能够主动操作包外服务；请让自定义脚本自己的日志/临时文件写到 `$UPS_DATA_DIR` 或 `$TMPDIR`，**不要写进程序目录**（升级覆盖时会丢）。脚本的工作目录是数据目录。

连续采样默认每 2 秒、保留 90 天；事件、邮件、审计不会因采样清理而删除。长时间保留可能占用数 GB，请按磁盘空间调整保留天数和采样间隔。SQLite 删除过期行后会复用空闲页，不承诺数据库文件立即缩小。图表使用时间桶展示，CSV 导出相应范围最多最近 100,000 条原始样本。

## 旧数据和原断电处理逻辑

迁移工具在**你运行安装的服务器上**读取：

- `/var/lib/ups-event-watch/`，包括 `events.sqlite3`、workload-plan.json；
- `/var/lib/ups-shutdown-dryrun/`，包括 rehearsal.sqlite3；
- `/usr/local/lib/ups-event-watch/` 下的完整 Python 模块；
- `/etc/ups-event-watch/`、`/etc/ups-shutdown-dryrun/`、`/etc/ups-executor/`，以及 `/etc/ups*.json`、`/etc/ups*.conf`；
- `/etc/nut/`、已知的旧测试/事件日志及 runtime.json；
- 旧自定义服务、nut-monitor 的单元定义和启用/运行状态。

SQLite 使用 `Connection.backup()`，包含 WAL 中已提交数据，并检查备份完整性。迁移不能简单复制一个正在使用的 `.sqlite3` 主文件。旧事件按原 event_id 幂等导入，保留时间、is_test、载荷和原上报状态；**不为旧事件补发邮件，不将旧 OL 快照伪造成新实时采样**。rehearsal.sqlite3 以原库归档，旧演练记录不混充为真实断电事件。重复迁移不会重复导入同一事件。

当前提供的历史材料能确认：旧版监视器是 `logs only`，执行器是 `probe only`，标准 upsmon 没有运行，脚本有默认 dry-run policy、状态确认和通信失败区分。**材料只有 agent 前 200 行，没有完整的 shutdown_guard、ups_shutdown_dryrun、ups_workload_plan、ups_executor 及实际配置，无法在交付前验证旧版的具体关机阈值和业务停止顺序。**

为此，迁移会原样归档这些模块，解析 JSON 配置（报告中隐藏 token/password），提取涉及 shutdown/poweroff/dry-run/grace/timeout 的代码行与行号，在网页“迁移与审计”展示。它是代码证据报告，**不通过导入/执行旧模块进行检查，也不把猜测的旧阈值写入新策略**。旧代码里可能还有其他依赖文件或特定业务约束，需要根据报告核对。新的脚本模板提供了相同阶段的编辑入口；旧 workload-plan 保留在归档里，不会未经核对自动执行其任务。

若你有额外的旧配置文件不在这些路径，先将它加入 `migrate.py` 的 sources 清单再迁移。备份中可能含旧令牌，保持整个目录仅管理员可读；不要把安装后的私有目录上传公开仓库或公开分享。

## 断电处理（2.0）

| 主页状态 | 何时进入 | 发生什么 |
|---|---|---|
| 无任务计划 | 市电正常 / 倒计时被取消 | 持续采样 |
| 断电倒计时中 | 连续两次有效样本确认 OB | 记录事件、执行 on_battery.sh；倒计时（默认 300 秒）内确认 OL 即取消，执行 on_restore.sh |
| 安全关机进行中 | 倒计时结束，或倒计时中 UPS 报告 LB（可关闭） | 并行 SSH 执行每台设备的 bat → 每 5 秒检测，连续 3 次 ping 与 SSH 端口都无响应才算已关机 → 全部关机或等待超过 600 秒 → 发通知（最多等 20 秒）→ before_shutdown.sh → shutdown.sh → 关闭自身服务 |

- **安全关机一旦开始，恢复供电不会中止**，before_shutdown.sh 失败也会继续执行 shutdown.sh。只有执行 `sudo bash stop.sh` 能中断；之后再启动服务**不会续跑**，而是重新判断供电（仍在断电则重新开始倒计时），并记录“安全关机流程被中断”。
- 倒计时期间 UPS 通信中断不会取消倒计时（最后确认的是电池供电），到点照常进入安全关机。通信中断本身不会触发倒计时。
- 设备 SSH 连接失败（未开机、密钥错误等）每 30 秒重试；设备开始时就无响应视为已关机。超时仍在线的设备会写进通知和事件记录。
- 演练模式下每台设备只检测在线状态、显示“演练 · 未执行”，本机脚本记为 dry-run，不关机、不退出服务；恢复供电后回到“无任务计划”。
- 常规模式下，默认 shutdown.sh 的实际动作是 `systemctl poweroff`；不会命令 UPS 切断输出，不会自动设置来电开机。**注意**：若关机过程中市电已恢复，主机关机后不会因来电而自动开机（因为市电没有再断），需要手动开机或配置 WOL。
- 安全关机的设备检测和本机脚本都在服务进程内执行（root 权限）；请确保只有管理员能修改部署目录。

## 邮件

- 支持多个邮箱、逐个设置断电/恢复供电/低电量/通信事件/关机条件/脚本结果。
- 支持 SSL 或 STARTTLS，校验证书；可使用邮箱服务商的 SMTP 授权码。
- SMTP 在独立线程执行，不阻塞采样和事件检测。每位收件人独立状态，失败指数退避重试，最大间隔 1 小时；成功的收件人不随其他人的失败一起重发。
- 断电连带网络/路由器/运营商不可用时，无法承诺当时即刻寄出，任务会保存在包内，网络恢复后补发。服务器在断电时关机，则需主机恢复运行后才能继续重试；建议让网络设备也接 UPS。
- “SMTP 已接收”表示邮件服务器接受，不能保证邮箱最终入箱。若寄出后、记账前进程崩溃，可能重发同一 Message-ID 的邮件，这是 SMTP 无法原子提交的边界。
- 日志保留错误类型和 SMTP 状态码，不输出授权码。历史错误不会因此被误判成现在仍断网。

## 本机脚本

五个固定的 Bash 脚本：on_battery.sh、on_restore.sh、on_low_battery.sh（随事件执行）以及 before_shutdown.sh、shutdown.sh（安全关机最后执行）。在服务器上直接编辑 `scripts/` 下的文件，可用 `bash -n scripts/xxx.sh` 检查语法；网页“安全关机”页可查看当前内容和执行记录。`config/settings.json` 的 `automation.enabled_hooks` 可停用某个脚本，`automation.script_timeout_seconds` 为单个脚本超时。

可用环境变量：`UPS_DATA_DIR`（数据目录）、`UPS_PACKAGE_DIR`（程序目录）、`UPS_EVENT_FILE`、`UPS_EVENT_TYPE`、`UPS_EVENT_ID`、`UPS_DRY_RUN`（实际执行为 0）、`TMPDIR`。实际执行时脚本以 root 运行。

## 管理、备份、回退

```bash
cd /path/to/UPS-Control
# 启动（后台运行；不带参数沿用上次的地址/端口/TLS）
sudo bash start.sh
sudo bash start.sh --host 0.0.0.0 --port 8765          # 加 --tls 则用 HTTPS
# 停止：网页与 UPS 监控一起关闭
sudo bash stop.sh
# 查看是否在运行
sudo bash status.sh
# 局域网服务器（DHCP 静态分配 192.168.31.60）：只监听该地址，局域网设备访问 http://192.168.31.60:8765
# 开机后 DHCP 未完成时最多等 60 秒；不会修改防火墙，ufw 未放行端口时会给出提示
sudo bash start2.sh
# 检查配置 / 设备连接（不执行 bat）
sudo python3 app.py plan-check
sudo python3 app.py devices-check
# 修改 UPS-Control-data 里的 shutdown/shutdown.json、botconfig/matrix.json、config/settings.json 后重启生效
sudo bash stop.sh && sudo bash start2.sh
# 升级：停止 → 解压覆盖程序目录 → 启动（在 UPS-Control 的上级目录执行 unzip）
sudo bash stop.sh && (cd .. && unzip -o UPS-Control-Portable-v新版本.zip) && sudo bash start.sh
# 回退旧服务；保留新旧全部数据
sudo bash uninstall.sh
```

备份：停止服务后复制整个 `UPS-Control-data` 即可（程序目录随时可以用 zip 重新解压），或对运行中的 data/ups.sqlite3 使用 SQLite backup API；不要只复制 SQLite 主文件。搬迁时把两个目录一起移到新位置再执行 start.sh，并核对自定义脚本有没有硬编码旧绝对路径。


## 验证

```bash
bash verify.sh
```

测试覆盖：断电/恢复去抖、通信故障区分、重启计时、恢复取消关机、低电量宽限、演练不执行/不发邮件、脚本校验/版本、关机前实时确认、前置失败阻断、逐收件人重试、含 WAL 的幂等迁移、认证/CSRF/实际执行门控。测试使用临时模拟数据和 SMTP，不会向实际负责人发送邮件或执行真实关机。

实机 USB 读数、真实邮箱 SMTP、断电网络连通性、业务停止脚本和真正关机，需要在你的服务器完成受控验收。交付环境没有连接到那台服务器，交付 ZIP 不包含未提供的真实数据库或邮箱授权码。

参考：NUT upsc https://networkupstools.org/docs/man/upsc.html ；Python SQLite https://docs.python.org/3/library/sqlite3.html ；SMTP https://docs.python.org/3/library/smtplib.html 。
