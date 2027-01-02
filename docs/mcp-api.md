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
返回 items、total、revision、stale 和 refreshing。首屏 options 包含 authors、labels、repos 和独立的 updates。
revision 变化时从首页重查。已有持久化快照过期后先返回旧快照并标记 refreshing，同时在后台单飞刷新，
客户端可通过 wait=true 等待本轮刷新完成再静默更新；数据库无可用快照、refresh 重新投影或 force
重新拉取上游时仍等待刷新完成。刷新失败时优先使用同一配置下的持久化快照并标记 stale。安装与来源选择仍使用实时库存。原 plugin.market 契约保持不变。

## 订阅分页分块版本

浏览器的 `GET /api/v1/subscribe/page` 默认返回完整分页。可选 `blocks=v1` 获取每 24 条记录一组的有序 `block_versions`。同一账号、相同分页和筛选排序条件下刷新时，可传 `blocks=v1.<版本1>.<版本2>`。版本在权限过滤和运行状态补齐后生成。`items` 依次返回有变化的整组，未变化的组沿用对应位置原数据，按最新版本数量及 `total` 丢弃尾部多余记录。缺少本地数据时重新请求完整分页。旧服务没有 `block_versions` 时按完整响应处理。

## 影视刮削图片

管理员可通过 `config.system.get` 或 `GET /api/v1/system/settings/describe/ScrapingArtwork` 读取配置。
响应中的 `setting_key` 和 `revision` 标识服务支持此项，首次读取的 `value` 可以为 `null`。
旧服务可能对未知的 `system/setting/{key}` 返回空值，客户端应通过 `describe` 识别能力。
REST 响应中 `data.definition.value_schema.properties` 暴露 `names`、`preferences` 和 `season_locations` 能力，首次读取可据此构建文件名多选、图片筛选和季图位置多选。

使用 `config.system.update` 或 `POST /api/v1/system/settings` 保存完整配置。以下示例让电影、整剧和季海报优先取 TMDB，整剧 Logo 优先取 Fanart。

```json
{
  "setting_key": "ScrapingArtwork",
  "operation": "replace",
  "expected_revision": "<读取返回的 revision>",
  "value": {
    "sources": {"movie_poster": "themoviedb", "tv_poster": "themoviedb", "season_poster": "themoviedb", "tv_logo": "fanart"},
    "names": {
      "movie_poster": ["poster", "video-poster"],
      "movie_backdrop": ["source"],
      "tv_thumb": ["thumb", "landscape"],
      "season_thumb": ["thumb", "landscape"],
      "episode_thumb": ["video-thumb"]
    },
    "season_locations": {"season_poster": ["season", "root"], "season_banner": ["root"], "season_thumb": ["season"]},
    "preferences": {"poster_resolution": "high", "backdrop_resolution": "1080p", "textless_backdrop": true}
  }
}
```

- `sources` 支持 `movie_` 和 `tv_` 下的 `poster`、`backdrop`、`logo`，以及 `season_poster`。取值为 `themoviedb` 或 `fanart`，首选模块关闭、当前刮削来源不适用或缺少图片地址时，按可用模块顺序补缺。指定类型按逻辑图片择一，普通背景和 4K 背景分别保留。省略键沿用模块合并顺序，清空 `sources` 可恢复全部来源默认值。
- `merge_dict` 浅合并顶层字段，变化的 `sources`、`names`、`season_locations` 或 `preferences` 要提交完整子对象。写入使用读取时的 `expected_revision`，成功后采用回执的 `saved_value`、`revision`。HTTP 409 表示配置已变化，应重新读取并合并本次编辑。
- 跳过、仅补缺、覆盖继续使用 `ScrapingSwitchs`，按来源图片类型判断。统一编辑缩略图策略时同时提交同层级的 `thumb` 和 `landscape`。兼容别名仅用于普通背景和缩略图。Fanart 刮削按 `FANART_LANG` 顺序选图，同语言优先点赞多的图片。选择 TMDB 后可用 `TMDB_LOCALE` 设置语言，`TMDB_SCRAP_ORIGINAL_IMAGE` 控制原语言图片优先。

### 文件命名

`names` 各项只接收非空数组。服务按选择顺序去重，逐个名称、逐个目录判断补缺，同一地址下载一次。省略键时继续应用 `SCRAP_IMAGE_ALIAS`，前端以“沿用默认设置”表示继承；该界面选项不写入名称数组。`source` 只能单选，按实际选中来源的默认名称写入一份。

| 设置键 | 数组允许的名称 | 支持单选 source |
| --- | --- | --- |
| `movie_poster` | `poster`、`folder`、`cover`、`movie`、`video`、`video-poster` | 否 |
| `movie_backdrop`、`tv_backdrop` | `backdrop`、`fanart` | 是 |
| `movie_logo`、`tv_logo` | `logo`、`clearlogo` | 是 |
| `movie_banner` | `banner` | 否 |
| `movie_thumb`、`tv_thumb` | `thumb`、`landscape` | 是 |
| `movie_clearart` | `clearart` | 否 |
| `movie_disc` | `disc`、`cdart` | 是 |
| `tv_poster`、`season_poster` | `poster`、`folder`、`cover` | 否 |
| `season_banner` | `banner` | 否 |
| `season_thumb` | `thumb`、`landscape` | 否 |
| `season_backdrop` | `backdrop`、`fanart` | 否 |
| `episode_thumb` | `video`、`video-thumb` | 否 |

电影的背景、标志、横幅、缩略图、透明艺术图和光盘图在数组中还可为表内名称加 `video-` 前缀。例：`Film.2025.mkv` 的 `video` 和 `video-fanart` 对应 `Film.2025` 和 `Film.2025-fanart`，扩展名由实际图片内容决定。初始化电影目录时按同级视频逐个展开，蓝光原盘或无视频目录使用目录名。NFO 和独立的 `background` 图片沿用各自的规则。

### 季图片保存位置

`season_locations` 可逐项提交 `season_poster`、`season_banner`、`season_thumb`、`season_backdrop`。每项为包含 `season`（季目录）、`root`（剧集根目录）或两者的非空数组，重复值按首次出现顺序去重。停用图片通过 `ScrapingSwitchs` 的跳过策略设置。

内置来源提供季海报、横幅和缩略图。`season_backdrop` 用于插件返回季背景图的扩展场景，图片清单需提供 `backdrop` 或 `fanart` 类型；内置规则表和文件预览展示前三类季图。

- 显式位置覆盖该类型的 `SCRAP_SEASON_IMAGE_TO_ROOT` 默认行为。省略该类型时，季目录照常写入，旧开关开启则为带季前缀的来源图增加根目录副本。开关默认开启。仅写剧集根目录时显式提交 `["root"]`。
- 两个目录共用 `names`。季目录海报允许 `poster`、`folder`、`cover` 多选，根目录海报固定写一份 `poster`。横幅使用 `banner`，缩略图支持 `thumb`、`landscape` 多选，背景支持 `backdrop`、`fanart` 多选。
- 根目录统一加 `season01-` 等季前缀，普通季号至少两位，特别篇使用 `season-specials-`。来源未带前缀时，显式根目录位置使用本次刮削季号生成前缀。无法获得根目录时保留已选择的季目录目标。
- 名称数组只写所选名称。省略名称的类型继续遵循 `SCRAP_IMAGE_ALIAS` 和原图片类型的写入策略。仅补缺逐目录判断，显式名称逐个补缺，已有图片扩展名与大小写差异均可识别。
- 省略名称时，兼容别名用于季目录的通用文件名，根目录副本保留一份带季前缀的来源名。需要两处均写 `thumb`、`landscape` 等多份文件时，显式提交名称数组。

### 图片筛选

`preferences` 仅筛选电影和整剧的现有候选，来源顺序由 `sources` 决定。每个来源在已有数据中选择一张，缺少匹配信息时回退到默认选图。筛选过程不会发起额外请求或下载图片探测尺寸。

- `poster_resolution` 默认为 `default`，`high` 优先选宽高已知且像素面积最大的海报。
- `backdrop_resolution` 默认为 `default`，`1080p` 选择宽高至少为 1920×1080 且未达到 4K 的普通背景图，`4k` 选择至少 3840×2160 的普通背景图。
- `textless_backdrop` 默认为 `false`。开启后，在首选分辨率的候选中优先选带无文字语言标记的图片，如 TMDB 的 `iso_639_1: null` 或 Fanart 的 `lang: "00"`。分辨率无匹配时，在全部候选中按同一规则查找。缺少语言字段表示未知。
