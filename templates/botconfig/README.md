# Matrix 通知配置

1. 复制示例并填写：

   ```bash
   sudo cp botconfig/matrix.example.json botconfig/matrix.json
   sudo nano botconfig/matrix.json
   ```

2. 测试（服务运行与否都可以，会真的往聊天室发一条测试消息）：

   ```bash
   sudo python3 app.py matrix-test        # 在程序目录（UPS-Control）执行
   ```

3. 修改 matrix.json 后需重启服务才生效：在程序目录执行 `sudo bash stop.sh && sudo bash start.sh`（或 start2.sh）。本文件夹位于数据目录 UPS-Control-data，升级程序不会覆盖 matrix.json。

| 字段 | 说明 |
|---|---|
| `enabled` | `false` 时关闭 Matrix 通知 |
| `homeserver` | 服务器地址，如 `https://matrix.example.org`（Synapse 若跑在 8008 端口则写 `http://192.168.31.x:8008`） |
| `user` | 机器人账号，`@upsbot:example.org` 或只写 `upsbot` |
| `password` | 机器人账号密码 |
| `room` | 房间 ID（`!xxx:服务器`，Element：房间设置 → 高级）或别名（`#ups:服务器`） |
| `events` | 要推送的事件；可选值见下 |
| `msgtype` | `m.text`（默认，会触发提醒）或 `m.notice`（机器人通知样式，部分客户端不提醒） |
| `verify_tls` | 自签证书的服务器可设为 `false`（仅限可信局域网） |

| 单独可选项 | 说明 |
|---|---|
| host_label | Matrix 消息正文的自定义主机名称。留空时使用监控机当前系统 hostname |
| commands | 房间只读查询的配置对象 |

## 在房间查询 UPS

在现有 matrix.json 的顶层加入以下字段，并用 nutdash reload 重新加载设置：

    "commands": {
      "enabled": true,
      "poll_seconds": 30,
      "battery_poll_seconds": 120
    }

机器人仅轮询 room 指定的聊天室。发送 !nutdash 或 !nutdash status 可查看状态，!nutdash ups 查看采样，!nutdash devices 查看节点计数，!nutdash help 查看帮助。首次启用从当前消息位置开始，随后保存同步位置。机器人可读取未端到端加密的普通文本消息。确认 UPS 正在电池供电后，默认查询间隔由 30 秒延长到 120 秒。事件推送继续走独立的通知队列。

Matrix 聊天显示的发送者名称来自账号个人资料。消息正文中的 {host} 默认取当前系统 hostname。自定义消息模板里写死的文字请在 template 或 templates 中直接编辑。

可选事件：`power_on_battery` 市电断开、`power_restored` 市电恢复、`low_battery` 低电量、
`communication_lost` 通信中断、`communication_restored` 通信恢复、`safe_shutdown_started` 进入安全关机、
`safe_shutdown_finished` 其他设备已关机/服务器开始关机、`safe_shutdown_interrupted` 安全关机被中断、
`automation_result` 自动化执行结果、`service_started` 监测服务启动（默认不推送）。

注意：
- 先用自己的账号把机器人邀请进房间；机器人第一次发送时会自动接受邀请。公开房间可直接加入。
- 不支持端到端加密：加密房间里机器人的消息是明文，客户端会标注“未加密”。建议为告警单独建一个不加密的房间。
- 发送失败会自动重试（与邮件相同的排队机制），网页“事件与投递”里能看到状态和错误原因。
- 登录令牌缓存在 `runtime/matrix-session.json`；更换账号后会自动重新登录。
- matrix.json 含密码，start.sh 会把它设为仅 root 可读（0600）。

## 自定义消息格式（2.3 起）

在 matrix.json 里加 `template`（所有事件通用）和/或 `templates`（按事件单独设置，优先）。可以写成字符串，也可以写成字符串数组（每项一行）：

```json
"template": ["{icon} {label}｜{host}", "🕒 {time}", "{ups_line}", "{details}"],
"templates": {"power_restored": "{icon} 来电了！停电 {duration}，当前电量 {charge}%"}
```

常用占位符：`{icon}` `{label}` `{event}` `{host}` `{time}` `{date}` `{clock}` `{ups_line}` `{details}` `{status}` `{charge}` `{runtime_min}` `{input_voltage}` `{output_voltage}` `{load}` `{duration}`，以及事件信息 `{reason}` `{countdown}` `{devices}` 等。`{{` `}}` 输出大括号。只含占位符且替换后为空的行会自动去掉。写错占位符时启动会报配置错误（不影响监控）。

在程序目录执行 `sudo python3 app.py matrix-preview` 可用示例数据预览效果并列出全部占位符（不发送）。
