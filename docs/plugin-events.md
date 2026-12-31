# 插件通知与渠道授权事件

通过 `app.sdk.events` 注册处理器并导入载荷模型。广播事件提供结果快照，修改快照不会改变宿主状态。链式事件按优先级依次处理，宿主只读取约定字段。六个事件都是进程内事件，不保证重启后重放。需要持久审计时，插件须自行保存必要的脱敏信息。

## 通知事件

`EventType.NoticeMessage` 保持原有兼容行为。需要稳定生命周期语义时使用下面的事件。

| 事件 | 类型 | 用途 |
| --- | --- | --- |
| `EventType.NotificationPrepared` | 广播 | `NotificationEventData`，观察路由准备、排队、接管或取消 |
| `EventType.NotificationSent` | 广播 | `NotificationEventData`，观察一次实际发送的结果 |
| `ChainEventType.NotificationIntercept` | 链式 | `NotificationInterceptEventData`，普通通知投递前可改写展示字段或取消当前路由 |

通知按路由发布。立即发送通常从 `prepared` 进入发送结果。延迟发送还会报告 `queued`，出队尝试前不会发布 `NotificationSent`。预处理时插件接管的路由标为 `handled`，取消的路由标为 `cancelled`，两者都不会继续调用宿主发送。持久投递恢复可能复用已保存的预处理结果，插件应允许一次通知对应多次投递尝试。

| 发送状态 | 含义 |
| --- | --- |
| `confirmed` | 至少一个分段获得渠道确认，其余分段确认或跳过 |
| `sent` | 发送调用返回，未获得分段回执 |
| `unknown` | 存在结果未知的分段 |
| `skipped` | 所有分段都跳过 |
| `failed` | 发送异常、显式返回 `False` 或分段失败，`error` 为 `delivery_failed` |

分段失败优先于未知，未知优先于确认。`success` 仅在 `confirmed` 时为 `True`，在 `failed` 或 `cancelled` 时为 `False`，其余为空。渠道确认不代表用户已读。

同步和异步拦截只回写 `title`、`text`、`image`、`poster`、`link`、`parse_mode`。设置 `cancel=True` 可取消当前路由。接收人、渠道、授权、任务归属和历史记录标志由宿主控制。强制私聊、审批回执与任务结果跳过此拦截，新增广播省略这些消息的展示内容和用户 ID。

```python
from app.sdk.events import eventmanager
from app.schemas.types import ChainEventType, EventType


@eventmanager.register(ChainEventType.NotificationIntercept, priority=20)
def redact_notification(event):
    if event.event_data.text:
        event.event_data.text = event.event_data.text.replace("内部地址", "已隐藏")


@eventmanager.register(EventType.NotificationSent)
def audit_notification(event):
    payload = event.event_data
    print(payload.status, payload.success, payload.source)
```

## 渠道授权事件

| 事件 | 类型 | 用途 |
| --- | --- | --- |
| `EventType.ChannelAuthorizationRequested` | 广播 | `ChannelAuthorizationEventData`，显式申请完成后观察新建或复用的成员记录 |
| `EventType.ChannelAuthorizationChanged` | 广播 | `ChannelAuthorizationEventData`，审批、停用、拒绝、删除或权限调整提交后观察变更 |
| `ChainEventType.ChannelAuthorizationIntercept` | 链式 | `ChannelAuthorizationInterceptEventData`，申请、批准或增权前否决操作，或收窄本次可授予的能力 |

授权广播仅在对应事务成功提交后发布。重复申请的 `reused` 为 `True`。删除事件的 `status` 为 `deleted`，`scopes` 为空，变更前的状态、角色和能力保存在 `previous_status`、`previous_role` 和 `previous_scopes`。载荷不含内部业务账号身份、关联码或登录令牌。

- `request` 在申请登记前运行，可用 `cancel=True` 和 `reason` 拒绝申请。此时尚未读取成员，不能据此判断是否首次申请。申请和批准分别提交，批准被否决时已有的申请仍保留。
- `approve` 和 `update` 分别用于批准和已授权普通成员的增权。宿主取管理员指定范围与链式事件最终 `scopes` 的交集。角色、审批状态和成员身份由宿主决定。管理员角色本身不受普通成员能力列表限制。
- 拒绝、停用、删除、管理员降级和普通成员纯减权只发布提交后的广播。管理员直接管理已有成员时也不会重复触发申请拦截。
- 插件审核在写事务外执行。单条和批量写入都核对原成员版本，版本冲突返回 HTTP 409。批量批准任一项被否决或发生冲突，整批成员变更和审批回执均不提交。

```python
from app.sdk.events import eventmanager
from app.schemas.types import ChainEventType, EventType


@eventmanager.register(ChainEventType.ChannelAuthorizationIntercept, priority=10)
def restrict_library(event):
    if event.event_data.action in {"approve", "update"}:
        event.event_data.scopes = [
            scope for scope in event.event_data.scopes if scope != "library"
        ]


@eventmanager.register(EventType.ChannelAuthorizationChanged)
def record_authorization_change(event):
    payload = event.event_data
    print(payload.action, payload.member_id, payload.scopes)
```

链式处理器应快速、幂等，保留已有的取消标志及其他处理器已收窄的范围。事件总线隔离处理器异常，否决操作须显式设置 `cancel=True`。插件应避免记录消息正文、链接和完整用户标识。

## 本地媒体库播放控制

已安装的可信插件可通过 app.sdk.playback 注册播放策略。它只约束显式登记的成员，且只能收紧现有本地分库权限。其他媒体服务器和文件管理权限不变。成员由宿主验明身份，客户端设备信息仅供展示。SDK 不接收媒体路径或登录凭据。

- configure_policy(owner, member_ids, authorize) 以插件实例 ID 为 owner，原子替换策略。插件暂时停止时调用 suspend_policy(owner, authorize) 保留成员保护。管理员明确删除规则时传空成员列表。卸载插件也会移除对应策略。设置更改会撤销受影响的受控会话。
- authorize(PlaybackRequest) 在起播、续租或恢复时运行，返回 PlaybackDecision。任何拒绝都生效，多策略只能缩短授权。返回零表示拒绝。回调应快速，在插件自己的短事务内完成原子额度预留及幂等校验。
- list_active_sessions(member_id=None) 返回不可变快照。terminate_session(session_id, reason) 撤销会话并保留终态，重复调用不更改原因。插件自建的管理接口须校验管理员。

客户端在本地媒体清单请求加入 playback_control=1。有 playback_lease 时必须在租约到期或收到终态后停止实际解码器，且只使用清单提供的同源流。POST /api/v1/mediaserver/playback/{session_id} 接受序号及 renew、pause、resume 和 stop 操作。GET 同一路径长轮询等待终态。两者都要求当前成员认证。客户端以发出请求时的单调时钟为锚，再加回执中的 remaining_ms。观看进度上报及离线补报不能延续租约。续期重新校验分库授权及所选版本。新配置生效前已签发的无租约播放不再取得后续媒体字节，客户端已经缓冲的内容无法通过控制会话撤销，规则完整生效需要重新打开这类播放。

### 控制接口的使用约定

- 受控成员访问清单必须声明查询参数 `playback_control=1`，音乐 POST 也可使用 `X-MP-Playback-Control: 1`。旧客户端收到 403 和 `X-MP-Playback-Error: playback_upgrade_required`。无规则或未安装插件的成员继续使用原协议。
- 策略回调读取 `request.context` 中的会话、成员、条目、版本、标题、季集、平台和设备标识。用 `(context.session_id, sequence)` 作为每次授权的幂等键。只对 `duration_ms - remaining_ms` 的正数部分预留新增用量。最长授权 15 秒，按每个客户端独立计量。
- `playback_events(after, member_id)` 按游标读取最近 2048 条受控事件。依次覆盖 ready、started、progress、paused、resumed、stopped，快照含最近位置和停止原因。首次续期视为起播。进程重启后从零读取，若序号出现缺口，重新查询活跃会话。使用该接口轮询不会延长租约。
- `configure_policy(..., changed=[member_id])` 在回调不变时仅撤销变动成员和新增、移出范围的会话。策略检查失败只影响该策略已登记的成员。会话登记在单个宿主进程中，重启后需要重新获取清单。
- 管理路由使用 `auth="bear"` 和 `Depends(app.sdk.playback_admin.require_playback_admin)`，依赖返回管理员主键及可管理的本地普通成员，拒绝渠道代理。规则、用量、审计由插件自己持久化，宿主不提供第二套分库授权。
