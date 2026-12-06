# UPS Control 节点部署包

执行器 `1.3.0` 支持从 HTTPS 管理页编辑已存在的关机脚本。节点签名验证通过后检查原文件的版本，SH 通过 Bash 语法检查才会保存。节点在脚本同目录保留原始内容的 `.bak` 文件，再原子替换脚本。编辑区可打开至多 64 KiB 的文本脚本，Windows 会沿用旧脚本的编码和换行。安装时会为新节点准备默认脚本，Windows 还会设定安装目录及默认 BAT/CMD 的所有者和 ACL。

本包仅用于登记的节点。安装时会核对该节点 IP、平台和监控机公钥指纹。需要 Python 3.8+、启用的 OpenSSH Server 和本机管理员权限。监控机和节点的 OpenSSH 客户端工具须支持 `ssh-keygen -Y sign/verify`，以使用自动更新。

- **Windows**：从仅管理员可写的解压目录，在管理员终端执行 `py -3 manage.py install`。请使用管理员账户的系统级 Python，SYSTEM 必须能运行同一份解释器。节点使用 Windows OpenSSH 默认的管理员密钥文件 `%ProgramData%\ssh\administrators_authorized_keys`。安装后文件在 `C:\UPS-Node`。安装器注册无定时触发器的关机任务，由已授权 SSH 请求启动。
- **Linux**：用 `sudo python3 manage.py install`。安装到 `/opt/ups-node`，要求系统的 `/usr/bin/python3` 和 `ip` 命令。当前使用 root 的受限公钥入口，SSH 配置须允许 root 使用公钥登录（例如 `PermitRootLogin prohibit-password`），并读取默认的 `/root/.ssh/authorized_keys`。安装器不更改 sshd 配置。
- **NAS**：仅支持兼容上述 Linux 约定的 NAS。自定义 SSH 权限、文件系统或开机机制的型号需适配。使用 systemd 时可注册内置自动更新定时器。其他系统可用厂商的任务调度功能，以管理员身份定期执行 `python3 /opt/ups-node/manage.py update confirm`。安装时使用 `--no-autostart` 可跳过自动注册任务。

先在节点执行 `manage.py exam`，再从监控机运行 `nutdash device check <节点名称>`。这两个操作只检查标识、可达性和脚本，不会关机。Linux 自定义脚本会做 Bash 语法检查。Windows 仅检查文件是否可用，BAT/CMD 的业务副作用需通过节点自己的演练方案验证。

Linux/NAS 安装时会创建 `/opt/ups-node/safe_shutdown.exam.sh`。它调用节点的 `exam` 检查步骤，可用 `sudo /opt/ups-node/safe_shutdown.exam.sh` 运行。

Linux/NAS 的默认关机脚本是 `/opt/ups-node/safe_shutdown.sh`。HTTPS 管理页可保存其他路径。要允许使用节点工作目录以外的脚本，在节点的 `/opt/ups-node/script-roots.json` 写入批准的目录数组，例如 `["/srv/ups-scripts"]`。节点会在保存及执行时验证路径，不接受符号链接、普通用户可写的路径或 `*.exam.sh`。留空保存可恢复默认路径。

节点可在安装目录配置 Linux `safe_shutdown.sh` 或 Windows `safe_shutdown.bat` / `safe_shutdown.cmd`。Windows 同时存在两者时优先使用 `.cmd`。这些脚本以本机管理员权限运行，更新执行器时保留。没有自定义脚本时，节点调用系统关机命令。节点本地执行命令和从监控机执行真实关机前，都应确认服务和数据已准备好。

执行器 1.2.0 支持在 HTTPS 管理页测试、预览和保存 Windows 安装目录内的 BAT/CMD 路径。选择的脚本和安装目录应由 Administrators 或 SYSTEM 拥有，且普通账户不能写入。管理员可在文件安全属性中核对权限，也可用 `icacls <脚本或目录> /setowner *S-1-5-32-544` 将所有者设为内置的 Administrators 组。测试会验证路径和权限，无需运行脚本。

旧 Windows 节点的迁移包包含原 BAT 路径。用 `py -3 manage.py install --adopt-legacy` 接入，安装器会复制原脚本并只迁移监控机对应的普通公钥条目，原授权文件备份在 `C:\UPS-Node\authorized_keys.before-nutdash`。升级后的脚本从安装目录以 SYSTEM 身份执行。原条目使用桌面前台模式时，核对脚本可以后台运行再给安装命令加 `--allow-background`。安装成功后立刻在监控机执行 `nutdash device activate <设备名>`（原为前台也要加 `--allow-background`），再执行 `nutdash reload` 完成切换。

`manage.py revoke` 仅撤销本包的 SSH 公钥条目。`manage.py autostart enable|disable` 控制定期更新任务。OpenSSH 服务的自启动由操作系统单独管理。Linux/NAS 非 systemd 系统请用厂商的任务调度界面。

如果节点包配置了更新 URL，安装器默认注册每六小时运行一次的更新任务。`manage.py update check` 只检查版本，`manage.py update confirm` 下载并应用已签名的新执行器。TLS 连接检查正常的证书链和主机名。HTTPS 随包提供的下载凭据仅用于节点更新接口。若包内含监控机公用证书，节点同时信任该证书。更新使用包内固定的签名公钥，校验通过并且版本更高才原子替换 `actions.py`。节点标识、公钥授权、管理工具、自定义脚本都存放在执行器之外。更新联网失败会让任务返回失败，下次定时任务会重试；已装的执行器仍可用于关机。

执行器 1.2.0 起可由 HTTPS 管理员通过 SSH 推送同样的签名更新，只更新选中的节点。这条路径使用现有受限 SSH 入口，无需节点访问更新 URL。旧执行器先通过上述拉取方式更新一次，或从新部署包重装。
