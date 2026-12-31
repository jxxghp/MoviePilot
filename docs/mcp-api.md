# Lite MCP API

Lite 提供独立的 MCP Streamable HTTP 服务，不依赖 Agent 智能助手、LLM 或外部工具工厂。

## 入口

MCP 入口为 `POST /api/v1/mcp`。请求使用 JSON-RPC 2.0，支持 `initialize`、`ping`、
`tools/list` 和 `tools/call`。`DELETE /api/v1/mcp` 用于结束客户端会话。

`tools/list` 返回一个 `moviepilot_api` 工具。该工具的 `oneOf` Schema 覆盖 Lite 注册的完整
MoviePilot API operation，调用方只能选择固定 `operation_id`，并提交对应的 `path_params`、
`query` 和 `body`。服务按已认证主体的权限裁剪工具发现结果，并对每次调用重新检查授权。

其中 `recommendation.list` 提供媒体和音乐榜单，`site.cookie.set` 保存已有的站点 Cookie。
AI 搜索推荐、斜杠命令、AI 重做和重规划、浏览器自动登录随 Lite 裁剪。

管理员可通过 `filter.draft` 读取版本化草稿，使用 `filter.draft.check` 检查冲突，使用 `filter.draft.save` 按版本独立保存自定义规则或规则组。详见[过滤规则](filter-rules.md)。

网页账号访问 `/recommend/list` 需要推荐权限。旧版榜单允许推荐或探索权限，工作流管理权限也可读取 `/recommend/source`。

## 订阅活动资源详情

通过 REST 查询 GET /api/v1/subscribe/{subscription_id}/activity/{event_id} 时，
排除原因可以包含优先级规则组名。引擎提供逐档记录时，priority_levels 会按检查顺序给出档位、表达式和原因。
历史记录和缺少明细的结果可省略该字段。

开启 trace=true 后，filter.test 使用和订阅匹配相同的过滤调用并返回实际执行的档位。
旧版 Rust 扩展或插件独立返回的结果可能没有明细。

## 认证

全局管理员集成使用 `X-API-KEY: API_TOKEN`。兼容调用也可以使用 `?apikey=`。

网页登录用户可以在个人资料的账号安全菜单中签发个人 MCP API 密钥。个人密钥以 `mpm_` 开头，
只能通过 `X-API-KEY` 或 `Authorization: Bearer` 请求头发送。个人密钥不接受 URL 查询参数，也
不能调用普通 REST API。服务每次请求重新读取账号状态和权限，账号停用或权限变化会立即生效。

个人密钥支持以下收敛选项：

- 只读模式只允许安全读取 operation。
- 权限分类可以限制为发现、搜索、订阅或受托管理，实际权限取账号权限与密钥分类的交集。
- 有效期最长 3650 天，每个账号最多同时保留 20 把有效密钥。

完整明文只在创建响应中出现一次。数据库只保存 SHA-256 摘要，密钥吊销后立即失效。

## 全局写操作开关

`MCP_API_TOKEN_WRITE_ENABLE=false` 时，全局 `API_TOKEN` 只能调用安全只读 operation。个人密钥
仍按自己的只读开关和实时账号权限判断。

## 插件市场分页

管理员市场展示使用 GET /api/v1/plugin/market/page。page 从 1 开始，count 默认 20、上限 200。
view 支持 available（默认）、all 和 updates。keyword 匹配插件标识、名称、描述、作者与标签，
author、label、repo 可重复传入，组内任一匹配，组间同时匹配。本地仓库用 local:// 表示。
sort_by 支持 count、average_rating、plugin_name、plugin_author、repo_url、add_time、latest 和 default。
返回 items、total、revision 和 stale。首屏 options 包含 authors、labels、repos 和独立的 updates。
revision 变化时从首页重查。refresh 重新投影当前索引，force 重新拉取上游。刷新失败时优先使用
同一配置下的持久化快照并标记 stale。安装与来源选择仍使用实时库存。原 plugin.market 契约保持不变。

## 订阅分页分块版本

浏览器的 `GET /api/v1/subscribe/page` 默认返回完整分页。可选 `blocks=v1` 获取每 24 条记录一组的有序 `block_versions`。同一账号、相同分页和筛选排序条件下刷新时，可传 `blocks=v1.<版本1>.<版本2>`。版本在权限过滤和运行状态补齐后生成。`items` 依次返回有变化的整组，未变化的组沿用对应位置原数据，按最新版本数量及 `total` 丢弃尾部多余记录。缺少本地数据时重新请求完整分页。旧服务没有 `block_versions` 时按完整响应处理。
