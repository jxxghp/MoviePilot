# 通用核心与平台实现边界

[渠道设计](design.md) · [内置平台](builtin-platforms.md) · [SDK 与兼容](sdk-boundaries.md)

## 四类身份与入口信任

| 概念 | 事实来源与职责 | 不承担的职责 |
| --- | --- | --- |
| provider | 既有模块清单 selector 的协议 owner，负责主体、地址、凭据与平台配置 | 不授予角色、审批状态或业务权限 |
| 传输类型 | `NotificationChannel` 保留内置名字和值；`platform:<标识>` 表达独立扩展类型，供消息和模块分派 | 类型可解析不等于已注册、已启用或已认证；不能把 Web/WebAgent 当成外部平台 |
| 连接身份 | 宿主创建的连接 ID 与不可变 identity_namespace，保存配置、授权、会话及投递归属 | 显示名称/source 可修改，不能作为入口认证凭据 |
| 入口信任来源 | SDK 先验证自身连接协议；宿主按连接找到 provider 和模块 ID，固定宿主 parser，创建私有 AdmissionProof | 报文中的 provider/channel/connection_id 或能力描述不能生成信任 |

扩展传输标识使用小写命名空间格式，标识本体 1–55 字符，总长不超过现有授权表 64 字符，不新增数据库迁移。OpenAPI 同时描述内置值和扩展格式。内置值、插件消息和既有持久化编码保持兼容。解析扩展类型不会把它加入内置成员迭代清单，也不会自动登记平台。

扩展解析返回不写入全局枚举映射的值对象，批量外部标识不会永久增长进程级缓存。同值的 `NotificationChannel` 对象保持相等和相同哈希，支持 JSON、复制和 pickle 往返及字典键；内置成员继续保持原单例和名称哈希，字符串不等于枚举。平台能力仍由既有模块清单显式注册，连接 owner 和独立授权照常复核；解析合法标识不产生平台、连接或权限。

不同 provider 可以共用传输类型。连接中的 provider 确定身份解析 owner；授权、申请、审批、账号关联、历史读取、任务复核、私聊和分段均使用已有连接上下文。只有无连接上下文的旧兼容函数才按传输类型查找；遇到多个候选时拒绝猜测。设置中连接名称唯一仍是宿主统一配置政策，不是平台身份或信任来源。

## 公共契约与注册

复用既有 `CapabilityRegistry` 与各模块 `capability.toml`：`metadata.channel_extension` 指向本模块 `channel:<Class>`，`channel_interaction` 只声明机器人入口。清单校验拒绝跨模块实现、非法扩展和非布尔声明。`ModuleChannelCatalog` 是同一注册表的只读投影，不维护另一套模块激活状态。目录在首次使用时装配并缓存纯清单，不持有凭据、客户端或成员权限。

应用端口位于 `app/application/messaging/channel/platform.py`，包根仅为精确懒门面，模块的无状态模板位于 `app/modules/_base/channel.py`；模板没有平台名称或协议分支。新增平台只在模块目录提供实现、清单和必要的专属表单。规范身份模型和仓储查询不随平台变化。`MessageAttachmentRead` 描述既有模块方法和参数，不增加第二种调度器；旧 `download_*` 方法与插件接口保留。

枚举目录时不创建 SDK 客户端或发起网络请求。平台通过 `ChannelPlatform` 提供身份、地址、凭据和诊断能力，`ChannelActor` 表达规范个人主体与可证明别名。仓储只接收应用层已经解析的候选身份，限定连接查询并拒绝多匹配。

## 统一政策与平台约束

| 宿主统一政策 | 所属平台的协议约束 |
| --- | --- |
| 只有明确连接和个人主体才能强制私聊，清除群组/线程/编辑上下文，禁止失败后回退广播，必须确认结果 | 私聊地址正则、个人/群组前后缀、单个用户编码 |
| 审批、角色、业务范围、归属、撤权与 namespace 复核 | 从已认证协议产生个人、会话和线程事实 |
| 通用令牌编辑接口的 32–256 字符输入要求和敏感值不回填；旧配置导入不会据此被重新归类为可信 | 专属配置键、平台密钥格式、凭据核验接口与更严格约束 |
| 通知受众、时间、Outbox 冻结清单和重试规则 | 地址编码、原生附件与历史分段的格式要求 |

通用 DTO 不再用 VoceChat、Telegram 或飞书专属说明解释通用入站令牌及消息格式提示。公开兼容字段仍保留，实际格式校验由模块执行；历史通知开关 DTO 和固定迁移的旧平台字段属于显式兼容边界，不用来描述新平台能力。

## 实现入口

| 维护内容 | 代码位置与约束 |
| --- | --- |
| 传输类型与注册 | [传输编码](../../app/schemas/types.py)与[注册适配](../../app/runtime/extensions/module/adapter.py)保留内置声明，按清单增量注册扩展 |
| 身份与授权 | [平台端口](../../app/application/messaging/channel/platform.py)提供协议事实，[授权服务](../../app/application/security/authorization.py)复核连接、成员与业务权限 |
| 入站分派 | [消息入口](../../app/chain/message.py)通过[模块分派器](../../app/runtime/extensions/module/dispatcher.py)固定连接所属宿主模块的解析器 |
| 配置和生命周期 | [启动层](../../app/startup/initializers/modules.py)按已保存的连接定位模块。模块在[平台模板](../../app/modules/_base/channel.py)上实现 `probe_identity`、`reconcile` 和 `manage`，负责凭据诊断与缓存管理 |
| 目标和分段 | 模块通过 `validate_target`、`bound_address`、`address_message` 校验和编码目标。Slack 使用 `split_notification` 处理原图和按钮，公共组合层分配稳定序号 |
| 会话与附件 | 模块通过 `conversation` 和 `attachment_reference` 解释会话及附件。Agent 可回退到通用文本渲染，渲染能力不参与授权 |
| 设置界面 | 通用表单读取 `providers` 和 `capabilities`，平台专属表单按扩展键加载 |

## 完整调用链

```mermaid
flowchart TD
    A[平台 SDK 或 HTTP 回调] --> B[所属模块验证协议/凭据并解析个人与会话]
    B --> C[宿主私有 AdmissionProof 与事件去重]
    C --> D[MessageChain 保留连接/群组/线程上下文]
    D --> E[授权应用服务：平台 actor 与 `conversation` 规范化]
    E --> F[纯领域校验个人主体、审批、范围、版本与归属]
    F --> G[UoW / Adapter / Oper：连接内规范候选身份与别名冲突查询]
    G --> H[当前账号权限与业务用例再次复核]
    H --> I[同事务 Outbox 业务意图]
    I --> J[公共受众/规则/发送时间与冻结计划]
    J --> K[模块地址编码及特殊分段]
    K --> L[稳定分段标识、内容摘要、平台发送回执]
    L --> M[保存确认进度；重试前复核权限及原身份空间]
```

身份的其他入口：管理员手工录入 → 授权服务 → 平台 actor → 领域个人校验 → 同一 UoW；账号关联 → 已验证私聊及一次性关联码 → 同一规范化申请入口 → 事务核对双方不可变账号身份；历史成员读取 → 规范候选身份查询 → 应用复核所读主体 → 当前权限核对。历史配置中的用户/群组规则在应用边界规范化；认证证明仅转换身份表示，不修改其连接、策略版本、私聊事实或有效期。拒绝/停用优先，平台能力不会授予搜索、下载或定时任务权限。

设置链：HTTP DTO → `ChannelSettingsService` → 模块专属字段校验 + 公共能力/受众约束 → 配置事务中 revision 比较 → 保存规范快照 → 发布配置失效 → 启动层编排重读/缓存对账。凭据诊断在事务外执行，但提交时再次比较连接 revision 与平台账号；无法确认身份暂停连接，其他账号的凭据拒绝安装。

通知链：已确定的宿主受众 → 公共规则和全局/规则时间交集 → 模块验证/编码目标 → 通用图文与文件组合 → 模块特殊分段 → 公共稳定编号 → Outbox 冻结连接/目标/规则/分段摘要 → 实际发送与确认。已确认段不重发，unknown 不盲目补发；新目标、跨线程、跨身份空间和未发送段内容变化仍拒绝。分段迁移不改变旧布局、序号偏移或摘要构造。

附件入站：模块声明的唯一 scheme owner 解释显式 URI（保留原混合附件/插件行为）；无显式平台 scheme 时由当前渠道扩展解释引用 → `MessageAttachmentRead` → Chain 调用既有 `run_module` 下载方法并注入原 source → 通用 bytes/data URL 转换与 Agent/STT。模块拥有 scheme 与引用格式，公共代码只按 URI scheme 查找唯一 owner，复用原 source 及既有模块下载边界；HTTP 与 data 通用路径仍使用原宿主网络策略。文本确认能力仅决定平台是否支持入口，Agent 会话匹配与授权仍独立执行。

## 升级、数据与公开兼容

`62c91ad8b057` 使用 `database/legacy/channel_resources_v1.py` 和最小固定 schema 的离线导入，不依赖应用配置服务、模块目录、可变 SDK 或平台网络。群地址隔离继续使用迁移内冻结格式。迁移 revision 不变，不要求已升级数据库重打标。运行时旧配置导入仍调用模块扩展；回归逐平台核对其最终结果与固定迁移一致。

规范交互策略只持久化 `platform_options`。Discord 读取旧 flat `command_guild_id`，公开读取仍附带该兼容字段，旧 PUT 输入由 Discord 模块规范化并验证；其他渠道不能借此设置 Discord 选项。旧记录中的空兼容字段可被读取，但未知的非空设置仍拒绝。未注册插件保持旧通知投影，不因缺少实现得到机器人或免审批能力。

账号名称可重用，连接身份空间、成员随机 ID 和不可变账号归属不可重用。别名冲突拒绝合并，群组不能成为个人，撤权、账号删除重建及轮换仍在执行和发送边界复核。凭据不出现在 `capabilities`、表单回填和兼容公开投影中。

## 架构约束与回归测试

[架构检查](../../scripts/architecture/channel_platforms.py)覆盖公共授权、仓储、渠道应用包、消息结构、附件组合、Chain 与启动层。平台协议代码应位于模块实现、客户端或清单适配器中，组合根负责装配，离线迁移只用固定算法。检查禁止公共层依赖具体平台实现、协议常量或凭据键，并跟踪局部别名、枚举、动态导入和字典查表。动态注册、能力映射和两个动态 provider 的兼容性比较允许保留。检查范围与反例见[架构测试](../../tests/contracts/architecture/test_channel_platform_architecture.py)。

[独立渠道回归](../../tests/integration/messaging/test_channel_platform_extensions.py)在保留全部内置平台的目录中注册 `platform:boundary-fixture`，使用合成协议与媒体搜索服务，执行真实宿主分派、申请、管理员 HTTP 审批、回执和规则授权。规则仅授予明确的操作范围，执行前由 `resolve_operation` 再次核对。用例覆盖无效签名、伪造连接、群组冒充、跨连接和跨群组、重放、撤权、共享传输类型的歧义，以及固定离线升级、附件兼容与 Slack 分段恢复。
