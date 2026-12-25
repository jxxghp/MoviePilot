# 插件通知与渠道授权事件

插件可以通过 `app.sdk.events` 订阅宿主事件。事件总线仍按广播事件和链式事件区分处理方式。

## 通知事件

`EventType.NoticeMessage` 保持原有兼容行为。需要稳定生命周期语义时使用下面的事件。

| 事件 | 类型 | 用途 |
| --- | --- | --- |
| `EventType.NotificationPrepared` | 广播 | 通知完成发送前预处理，`status` 为 `prepared`、`handled` 或 `cancelled` |
| `EventType.NotificationSent` | 广播 | 通知投递调用完成，`status` 为 `sent` 或 `failed` |
| `ChainEventType.NotificationIntercept` | 链式 | 投递前修改标题、正文、图片、海报、链接和文本格式，或设置 `cancel=True` |

通知拦截事件不会回写路由目标、授权上下文、连接绑定、历史记录标志和任务归属。插件取消通知时，宿主不会调用消息渠道投递。广播事件只读，不能通过修改广播载荷改变投递结果。

```python
from app.sdk.events import eventmanager
from app.schemas.types import ChainEventType, EventType


@eventmanager.register(ChainEventType.NotificationIntercept, priority=20)
def redact_notification(event):
    event.event_data.text = event.event_data.text.replace("内部地址", "已隐藏")


@eventmanager.register(EventType.NotificationSent)
def audit_notification(event):
    payload = event.event_data
    print(payload.status, payload.success, payload.source)
```

## 渠道授权事件

| 事件 | 类型 | 用途 |
| --- | --- | --- |
| `EventType.ChannelAuthorizationRequested` | 广播 | 申请新建或复用渠道成员记录后观察申请结果 |
| `EventType.ChannelAuthorizationChanged` | 广播 | 审批、停用、拒绝、删除或权限调整提交后观察变更 |
| `ChainEventType.ChannelAuthorizationIntercept` | 链式 | 申请、审批或删除提交前否决操作，或收窄本次 `scopes` |

授权广播事件只在事务提交后发出。重复申请会将 `reused` 设为 `True`。事件载荷包含稳定成员身份、通知实例、平台发送者、状态、角色和能力范围，不包含内部业务账号身份、关联码或登录令牌。

授权拦截事件会保留系统管理员请求中的 `requested_status` 和 `requested_role`。宿主只接受事件处理器从 `scopes` 中移除能力的结果，并丢弃新增能力。设置 `cancel=True` 会使当前用例返回授权拦截错误，事务不会提交。插件不能通过此事件授予管理员角色、绕过网页系统管理员校验、绕过成员版本校验或恢复已删除成员。

```python
from app.sdk.events import eventmanager
from app.schemas.types import ChainEventType, EventType


@eventmanager.register(ChainEventType.ChannelAuthorizationIntercept, priority=10)
def restrict_library(event):
    if event.event_data.action == "approve":
        event.event_data.scopes = [
            scope for scope in event.event_data.scopes if scope != "library"
        ]


@eventmanager.register(EventType.ChannelAuthorizationChanged)
def record_authorization_change(event):
    payload = event.event_data
    print(payload.action, payload.member_id, payload.scopes)
```

插件应把链式事件处理器保持为快速、确定且幂等的逻辑。广播事件由事件总线隔离处理器异常，链式拦截只允许合同中明确的回写字段。
