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
