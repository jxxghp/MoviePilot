# 内置平台协议实现

各模块通过既有宿主清单声明 provider 与兼容传输类型；连接的身份空间和实际入口信任由宿主另外绑定。平台只产生规范主体、会话、地址和能力事实，不批准成员或授予业务操作。

| provider | 兼容传输类型 | 交互入口 | 协议 owner |
| --- | --- | --- | --- |
| `apppush` | `AppPush` | 无 | [平台实现](../../app/modules/apppush/channel.py) |
| `dingtalk` | `钉钉` | 无 | [平台实现](../../app/modules/dingtalk/channel.py) |
| `discord` | `Discord` | 有 | [平台实现](../../app/modules/discord/channel.py) |
| `feishu` | `飞书` | 有 | [平台实现](../../app/modules/feishu/channel.py) |
| `qqbot` | `QQ` | 有 | [平台实现](../../app/modules/qqbot/channel.py) |
| `slack` | `Slack` | 有 | [平台实现](../../app/modules/slack/channel.py) |
| `synologychat` | `SynologyChat` | 有 | [平台实现](../../app/modules/synologychat/channel.py) |
| `telegram` | `Telegram` | 有 | [平台实现](../../app/modules/telegram/channel.py) |
| `vocechat` | `VoceChat` | 有 | [平台实现](../../app/modules/vocechat/channel.py) |
| `webpush` | `WebPush` | 无 | [平台实现](../../app/modules/webpush/channel.py) |
| `wechat` | `微信` | 有 | [平台实现](../../app/modules/wechat/channel.py) |
| `wechatclawbot` | `微信ClawBot` | 有 | [平台实现](../../app/modules/wechatclawbot/channel.py) |

凭据约束、专属表单、身份诊断和特殊附件分段归各平台实现；公共授权、规则、受众限制、Outbox 与重试继续由宿主独立执行。

同一目录保留全部 12 个内置平台。第三方网关、缺少认证材料的连接按平台能力限制规则选项；能力声明本身不是认证证明。

各平台认证、提交方法和协议应答见 [SDK 接入清单](sdk-boundaries.md#内置渠道接入清单)。仅通知连接不启动交互。平台按目标和分段报告确认结果，重试遵循[投递与恢复规则](delivery.md)。

## Telegram、Slack、Discord 与飞书

Telegram 轮询、Slack Socket Mode、Discord Gateway 和飞书长连接完成协议认证后，只向绑定的进程内接收器提交事件。未就绪、停机或提交失败时返回诊断，不改走 HTTP。Telegram 恢复投递时保留原话题，Slack 由模块处理原图与按钮分段。Discord 的命令服务器选项由模块校验并写入 `platform_options`。

## QQ 与 VoceChat

QQ Gateway 认证入站绑定连接 ID、provider、身份空间和解析 owner，再提交到已装配的宿主 SDK 接收器；缺身份、拒绝、停机和提交失败不切换旧 HTTP 路径。VoceChat 保留公开 HTTP 回调，由本平台验证令牌、解释个人/群组编码并返回规范事实。两者均由公共核心独立审批和授权，不共享原始平台身份。

QQ 对明确协议拒绝、未知发送结果与已确认分段分别处理，恢复保留冻结计划且不重复已确认内容。VoceChat 显式私聊必须具备个人目标，失败不能回退群组或广播。必要旧插件入口按显式兼容适配保留，不能注入可信证明。

Agent 定时任务默认私聊发送结果。管理员可在「设置 → 消息 & 交互」中编辑已保存的 QQ 连接，开启「群定时任务结果回原群」（`QQ_TASK_RESULT_TO_GROUP`）。在该连接的 QQ 群发起、有原群记录的定时任务，执行结果和失败信息会发送到发起群，群成员均可看到。私聊创建的任务继续私聊。发送前会重新核对成员定时权限和连接身份，关闭开关后待发结果恢复私聊。

QQ 广播通知目标优先级默认保持私聊优先（`QQ_BROADCAST_TARGET_PRIORITY="private"`，无个人目标时回退群聊）。管理员可在 QQ 连接编辑中将其设为 `group`，使 `post_message`、`post_medias_message`、`post_torrents_message` 在同时存在个人与群通知目标且未指定显式收件人时优先发往群聊（无群目标再回退私聊）；强制私聊投递仍始终优先个人目标。

## 企业微信与微信 ClawBot

自建应用继续使用公开 HTTP 回调，由企业微信模块验证协议认证、解析个人/群组身份和消息事实；宿主按当前连接固定解析 owner，再独立执行审批、规则与业务授权。智能机器人 WebSocket 在本连接认证后只使用绑定的进程内 SDK 接收器，缺身份、停机或提交失败不回环 HTTP。

应用与机器人保持独立的发送对象和文本格式。平台按目标及分段反馈确认，恢复遵循公共冻结计划、分段标识、原会话及已确认进度。凭据诊断和身份格式归企业微信模块，公共能力声明不授予权限。

ClawBot 使用 iLink 登录。关闭连接时取消在途长轮询，线程退出后才确认关闭。文件后端将登录状态保存在配置卷的 `cache/wechatclawbot` 目录，并在首次读取时迁移 `temp` 中的旧状态。重启时，已登录且启用交互的连接按稳定 ID 恢复轮询。

## Synology Chat、钉钉与 AppPush

Synology Chat 的交互保留公开 HTTP 回调，由平台验证令牌并解析个人身份；宿主按当前连接固定 owner，再执行公共审批与授权。钉钉和 AppPush 提供通知投递能力，不通过能力声明或缺少认证材料的载荷启用交互。

各模块验证并编码平台地址，逐目标报告实际确认结果。中转 HTTP 拒绝与 Retry-After 随真实发送适配传递，公共 Outbox 负责冻结目标、已确认进度与重试；恢复不能扩大受众或重复已确认内容。

## Web Push

设备登记绑定登录账号。切号换绑、发送前复核与迟到回执处理见[浏览器设备登记](delivery.md#浏览器设备登记)。
