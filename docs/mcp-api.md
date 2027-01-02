# MoviePilot MCP 接入说明

本文面向通过 MCP 调用 MoviePilot 的外部 Agent 和工具开发者。接入后，客户端通过工具目录发现能力，按 JSON Schema 构造参数，并根据业务结果判断操作是否完成。

### 网页账号的 REST 操作权限

后端按账号当前权限检查站点、下载、整理、文件和工作流操作。未配置子开关的旧账号继承大类权限。
关闭子开关后，后续请求立即受限。身份无效返回 HTTP 401，账号缺少所需权限返回 HTTP 403。

- 网页账号浏览 `/recommend/` 下的旧版榜单需要 `discovery.recommend` 或 `discovery.explore`。工作流权限 `manage.workflow` 也可读取 `/recommend/source`。访问 `/recommend/agent` 仍需 `discovery.recommend`。
- 普通和流式资源搜索需要 `search.resource`。提交下载需要资源搜索或订阅权限，控制下载任务需要 `manage.downloading`。
- 整理历史、整理队列和从历史重整需要 `manage.history`。从文件发起整理需要 `manage.filemanager`。工作流管理需要 `manage.workflow`。
- 读取配置和编辑站点需要 `manage.site`。搜索、订阅和工作流中的站点选择器对无站点管理权限的账号只返回编号、名称和启用状态。
- 只有超级管理员能读取站点 Cookie、API Key、Token 和 RSS 地址。受托管理员编辑站点时，留空这些字段会保留原值。变更已有站点的协议、主机或端口需由超级管理员操作。

### 共享订阅图片域名

`subscription.popular`（`GET /api/v1/subscribe/popular`）和 `subscription.shares`
（`GET /api/v1/subscribe/shares`）返回的 TMDB 海报、背景图会应用当前实例的
`TMDB_IMAGE_DOMAIN`。仅替换 `image.tmdb.org`、`images.tmdb.org` 的主机，保留原协议、
图片尺寸、路径、查询参数与片段；豆瓣等其他来源的图片地址保持原值。
配置变化在后续请求生效，无需等待共享数据缓存过期；图片代理仍按既有访问策略校验目标地址。

### 浏览器通知登记与取消

`POST /api/v1/message/webpush/subscribe` 和 `/unsubscribe` 使用当前启用本地账号，
请求包含浏览器 `endpoint` 与 `keys.p256dh`、`keys.auth`，兼容可选 `expirationTime`。
客户端指定 owner 返回 `422`；
跨账号换绑须持有原订阅两个密钥，否则返回 `409`。取消须在退出登录前完成且仅影响本人设备。
超级管理员的 `/message/webpush/send` 只发送给持久化且归属有效的设备；旧无归属登记不参与投递。
这些是浏览器 REST 入口，不增加 MCP/Agent operation。完整合同见 [浏览器通知账号归属](webpush.md)。

### App 原生通行密钥（REST）

新增 `/api/v1/mfa/passkey/native/status`、管理员确认当前入口的 `native/instance` 及 `register/start`、`register/finish`、
`authenticate/start`、`authenticate/finish`。原生 RP 固定为 `movie-pilot.org`，账号和令牌仍属于当前实例；
不增加 MCP operation。start 请求必须带 `platform` 与管理员已声明的 `instance_url`，
注册另需当前登录身份。finish 请求带标准 WebAuthn `credential` 和一次性 `transaction_token`。
状态返回标准包装 `{available,enabled}`；认证完成沿用既有原始 Token 合同。
`/mfa/passkey/list` 新增 `client` 与可空 `platform` 字段；旧网页记录和密码确认删除合同保持兼容。

客户端必须在调起系统认证器前校验 challenge 的 MPN1 实例绑定，不能只检查 RP。
协议、配置、迁移及签名部署条件见 [App 原生通行密钥](native-passkeys.md)。

### 新增订阅的搜索周期（REST）

调用 `POST /api/v1/subscribe/` 时，省略 `search_interval` 会继承识别后媒体类型的默认订阅规则。
传入 1 至 8760 的整数可单独指定小时数，显式传入 `null` 则跟随系统周期。修改默认规则不影响已有订阅。

### 订阅活动日期筛选与资源详情（REST）

`GET /api/v1/subscribe/{id}/activity` 保留 `history`、`kind`、`days`、`before` 与 `limit`。
需要精确查询本地日期时，使用带时区的起始时间（`since`）和截止时间（`until`），两者必须成对提供；
起始时间包含边界，截止时间不包含边界，且不能与最近天数（`days`）同时提供。
无时区、缺少一端、截止时间不晚于起始时间或组合冲突时返回 `422`。
服务端将边界归一化为 UTC 毫秒精度后再查询，响应分页对象增加
`supports_date_filter: true`。该字段用于客户端判断后端能力，不新增 MCP operation；未提供边界时
`days` 的旧行为不变。

`GET /api/v1/subscribe/{subscription_id}/activity/{event_id}` 的 `details.resources[]` 记录本轮资源判断。
如果搜索或刷新能确定排除资源的优先级规则组，`reason` 会包含组名。引擎提供逐档记录时，
`priority_levels` 按检查顺序给出该组的档位 `priority`（从 1 开始）、当时的表达式 `expression`
和条件判定 `reason`。历史记录、缺少明细的引擎或其他拒绝原因可省略该数组。

### 电视剧单集标识

`media.detail`（`GET /api/v1/media/{media_id}`）返回的 `data.season_info[].episodes[].id`
是单集在来源中的标识。IMDb 使用带 `tt` 前缀的字符串，TMDB 使用整数，缺失时为 `null`。
季内集号请读取 `episode_number`。

### 已有的跨来源 TMDB 对应关系

登录用户可通过 `GET /api/v1/media/mapping` 查询非 TMDB 影视来源已有的对应关系，
参数为 `media_source`、`media_id` 和可选的 `type=movie|tv`、`season`。接口返回统一响应，
`data` 为关系或 `null`；只查本地缓存及 Server，不现场按名称匹配，也不增加 Agent operation。
关系包含 `tmdb_id`、`tmdb_type` 和 `tmdb_season`，剧集外链使用 TMDB 季号而非原来源季号。

转换流程仅对“非 TMDB → TMDB”接入此查询；未命中时沿用原转换，成功后向 Server 后台共享。
沿用 `MEDIA_RECOGNIZE_SHARE` 开关，服务地址为 `MP_SERVER_HOST + /recognize/mapping`，
独立于种子名识别接口 `MEDIA_RECOGNIZE_SHARE_API`。中心查询总时限 800 毫秒，上报 500 毫秒；
成功关系缓存一小时、未命中十分钟，故障冷却三十秒，并合并并发查询、限制在途请求数。
详情页独立异步补充 TheMovieDb 外链，查询失败时保留原详情及操作。

共享关系未命中时，登录用户可在详情页主动点击，经 `POST /api/v1/media/mapping/match`
按需查找。请求体为 `media_source`、`media_id`、必填的 `type=movie|tv` 和可选 `season`
（电影不能带季号）；返回统一响应，`data` 为关系或 `null`（查找完成但没找到）。处理顺序为：
先查共享关系（与上面的查询共用缓存），命中直接返回；再读本进程 10 分钟内的结论，找到与没找到都记；
仍没有时执行与订阅相同的来源转换，成功后尽力写回 Server。同一条目同一时间只查找一次，
请求断开不取消查找；同时查找的条目最多 4 个，超出返回 429；单次查找总时限 180 秒，
超时或异常返回 502 且不记录结论；查找服务未就绪或正在关停返回 503。

写回是尽力而为：客户端处于故障冷却、在途已满或共享开关关闭时不上报；Server 已有关系时以 Server
为准，客户端缓存随之修正，之后的查找立即返回 Server 的关系。共享开关关闭时仍可查找，只是不查询
也不上报。以上状态只在本进程，安全模式下多个 worker 各自独立。此接口同样不增加 Agent operation。

Server 使用独立 SQL 表长期保存关系，不属于识别缓存清理范围。公共上报只补缺，
管理后台可纠正目标或撤销错误关系；撤销保留记录，防止旧实例覆盖。实例正缓存最多一小时后更新。

### 种子重新识别与下载失败重试

管理员调用 `torrent.cache.reidentify`（`POST /api/v1/torrent/cache/reidentify/{domain}/{torrent_hash}`）
成功识别并保存媒体身份后，会清除该资源在修正前后身份下的自动下载失败冷却和原下载地址的无效标记。
该操作不会主动提交下载；随后可重新触发订阅搜索或手动下载，以重新检查链接。其他资源、下载器重复提交保护
和站点限流不受影响。识别无结果、缓存保存失败或清理事务失败时，不清除失败保护；清理失败会明确返回失败。

智能订阅搜索中，同一目标已收集的合格候选全部处于下载冷却时，本轮不再为该目标继续深翻。
缺集仍然保留，其他目标继续搜索；新页发现该目标的替代资源时重新参与择源。完整搜索保持深页查找策略。
本轮正常结束后，`subscription.execution.get` / `subscription.execution.list` 返回终态与实际提交计数，
并在现有 `error` 摘要中保留资源冷却原因和最早可重试时间，避免把资源冷却显示为等待站点配额。
种子网络请求会保留 HTTP 状态，超时、代理、TLS 和连接故障以不含 URL 凭据的类别反馈。

### 外部整理历史登记

管理员可通过 `transfer.history.register`（`POST /api/v1/history/transfer`）登记已经完成的
外部复制、硬链接或移动。请求提供源与目标存储、绝对路径、整理模式，以及管理员确认的
电影或电视剧身份、标题和可选季集。接口不移动文件、不刮削、不操作下载器，也不会触发
后续整理事件。媒体声明不代替媒体识别结果，调用前应确认所填信息。

复制要求两个普通文件存在且大小相等；硬链接还要求本地存储中两个不同目录项对应相同
设备和 inode；移动要求源已确认不存在，只核验目标。符号链接（含悬空源链接）、目录、
存储查询失败或不一致回执均拒绝。上述核验不等于内容校验和，也不保证文件以后不变。
超级管理员可登记当前存储提供方可访问的绝对路径，不限于配置的下载或媒体库目录。

成功返回 `history` 和 `created`。相同源、目标及媒体声明的重试返回最初的回执，保留原
登记人和时间；不同声明、内部整理、失败历史或持久任务绑定均返回冲突，不覆盖原行。
登记审计由服务器生成，旧历史来源保持未记录。`GET /api/v1/history/transfer` 可增加
`origin=external`，列表和总数同时筛选；历史页面提供对应筛选和登记审计显示。

审计身份以完整的 `actor_id` 为准，`actor_name` 是最多 128 字符的名称显示快照：
非空且未超长时原样保留，超长时取前 127 字符加 `…`，空名称显示 `#<actor_id>`。
该显示处理不改变账号名称规则，重复登记仍返回最初保存的身份和名称快照。

数据库升级只增加可空 `origin` 与 `registration` 列，保留既有源地址唯一约束和旧记录。


**最短调用路径：**配置连接与密钥 → `initialize` → `notifications/initialized` → `tools/list` → `tools/call`。已有 MCP 客户端通常会自动完成初始化和工具发现，只需配置下表中的连接信息。

### 插件市场分页

管理员市场展示使用 GET /api/v1/plugin/market/page。page 从 1 开始，count 默认 20、上限 200。
view 支持 available（默认）、all 和 updates。keyword 匹配插件标识、名称、描述、作者与标签，
author、label、repo 可重复传入，组内任一匹配，组间同时匹配。本地仓库用 local:// 表示。
sort_by 支持 count、average_rating、plugin_name、plugin_author、repo_url、add_time、latest 和 default。
返回 items、total、revision、stale 和 refreshing。首屏 options 包含 authors、labels、repos 和独立的 updates。
revision 变化时从首页重查。已有持久化快照过期后先返回旧快照并标记 refreshing，同时在后台单飞刷新，
客户端可通过 wait=true 等待本轮刷新完成再静默更新；数据库无可用快照、refresh 重新投影或 force
重新拉取上游时仍等待刷新完成。刷新失败时优先使用同一配置下的持久化快照并标记 stale。安装与来源选择仍使用实时库存。原 plugin.market 契约保持不变。

### 插件安装前说明入口

`GET /api/v1/plugin/?state=market` 在没有在线候选且存在插件索引读取失败时返回 HTTP `424`，
并提示检查 GitHub 网络连接和代理配置。已确认的空索引以及缺少单个包代际仍是成功读取；
请求 `state=all` 时，本地已安装插件照常返回。

`GET /api/v1/plugin/history/{plugin_id}?force=false` 读取单个已安装插件或分身的元数据，
只查询其可信绑定仓库，不聚合全部插件市场。未安装时返回 404，尚未绑定来源时保留本地快照；
`force=true` 可跳过索引缓存，该接口的默认强制刷新语义保持不变。
失败仓库索引和不存在的代际短暂缓存五分钟，成功索引仍缓存三十分钟；连接失败保留失败语义，
不能作为完整安装库存。插件说明只读取所选配置仓库的兼容代际。

公开 GitHub 静态图片复用 `GITHUB_PROXY` 镜像前缀，镜像目标和重定向仍接受地址安全校验；
镜像失败或返回非图片内容后回退原始地址，沿用原始 URL 的图片缓存键。
携带 Cookie 或 URL 凭据的请求不使用镜像；原始出口继续遵循 `PROXY` 配置。

插件目录的可选 `plugin_readme` 提供 HTTP(S) 文档外链，兼容索引中的 `homepage` 和 `project_url`。
详情界面通过管理员接口 `GET /api/v1/plugin/readme/{plugin_id}?repo_url=...` 查询当前来源，
返回 `{"url":"https://..."}`；链接未声明时按所选候选的实际代际探测 GitHub README，
缺失或超时返回 `{"url":null}`，不要求先安装插件。本地来源只返回显式声明的链接。
探测总时限为五秒，结果缓存五分钟；接口不返回文档正文，也不新增 Agent operation。

### 插件静态资源与指标缓存

`GET /api/v1/plugin/file/{plugin_id}/{filepath}` 继续校验资源访问权限，返回私有浏览器缓存、
`ETag` 和 `Last-Modified`；条件请求命中时返回无响应体的 `304`。`v` 参数与当前插件版本
一致时允许长期缓存，其他资源每次重新校验，更新后不复用旧文件内容。插件资源仍不进入
前端 Service Worker 的通用脚本缓存。

插件批量评分和安装统计的非空结果在当前进程缓存五分钟，按中心端、实例身份和统计开关
隔离；提交评分成功会使指标缓存失效。单插件详情仍实时查询，中心端失败的空结果不缓存。

### 媒体服务器图片缩略

`GET /api/v1/system/img/{proxy}` 可选 `maxWidth`（1 至 2048 像素）与 `quality`（0 至 100）。
原始图片 URL 的签名与访问目标先按原有规则校验，随后仅对 Emby、Jellyfin 的
`Items/{id}/Images/Primary`、`Backdrop`、`Thumb` 地址添加上游缩略参数；媒体标签、鉴权字段、
子路径及原有更小的尺寸保持有效。原图和各个缩略版本使用不同的磁盘缓存键。
未传参数或其它图片协议仍按原图获取，不承诺任意外站都支持上游缩略。

图片与插件静态文件使用浏览器 HTTP 缓存；Service Worker 不对这些资源强制 `no-store`，
也不把它们写入按 URL 共享的 Cache Storage。图片代理响应使用私有缓存，按资源 Cookie
和 Authorization 区分缓存变体；切换身份后重新校验访问。其它业务 API
继续按 `no-store` 读取。

### 音乐功能开关

`GET /api/v1/system/global/user` 为登录用户返回 `MUSIC_ENABLE`，缺省为 `true`。
管理员通过现有设置或环境配置接口保存该布尔值，立即生效；关闭时 `/music/*`、音乐推荐及 Agent 音乐推荐返回 `403`，
音乐来源不出现在 `media.source` 目录中，音乐业务被停止。
`MUSIC_SITE_ACCESS_ENABLE` 默认 `false`，设为 `true` 时允许音乐业务关闭后继续访问纯音乐站点，
供签到、账号状态刷新等站点维护使用，不放行音乐业务。管理员通过现有设置或环境配置接口维护该选项，立即生效。
沿用现有设置 operation，不新增 MCP 工具；开关不删除已有音乐订阅、历史和配置。
关闭期间不读取原有音乐榜单缓存，重开后可继续使用缓存；推荐来源目录同时隐藏音乐来源。

### 音乐搜索站点

通过 `config.system.*` 读写 `MusicIndexerSites`（站点 ID 数组），可用站点由 `site.searchable`
的 `media_type=music` 返回。音乐搜索未指定站点时使用此范围，未设置或空数组表示全部支持音乐的启用站点。
单次传入非空 `sites` 仅覆盖本次搜索，仍按音乐能力筛选。影视和字幕继续使用 `IndexerSites`，
常规订阅继续使用 `RssSites`。客户端可通过 `GET /api/v1/system/setting/public/MusicIndexerSites` 读取默认值。

音乐订阅通过 `MusicRssSites`（站点 ID 数组）独立配置，空数组表示全部启用的音乐站点。
单条订阅只能在该范围内选站，无交集时跳过主动搜索和 RSS 匹配。GET /api/v1/site/rss?media_type=music
返回单条音乐订阅可选的站点，省略参数时仍返回常规订阅站点。

### 音乐资源人工候选

`GET /api/v1/search/media/{media_id}` 及对应 `/stream` 接口在显式设置
`include_candidates=true` 时，保留通过现有筛选规则的非精确音乐资源，包括名称、演出或站点分类
与目标不符的资源。它们以 `match_status=candidate` 返回，`match_reason` 保留匹配原因，
`media_info` 为空，不会绑定搜索目标身份。前端在“待确认”中展示，下载前仍须人工核对确认。
默认精确搜索和自动订阅继续只采用精确匹配结果。
单曲搜索只命中所属专辑时，不能据此确认种子包含目标单曲，不会自动提交整张专辑。
自动订阅搜索会在 INFO 日志及订阅活动中记录未通过音乐身份匹配的具体原因；
RSS 检查也会在订阅资源日志和活动中说明关联专辑或待确认单曲未被采纳的原因。

### iOS 媒体流与电视剧选集

本地媒体库作品图片沿用服务端返回的 `GET /api/v1/mediaserver/chapter-image` 地址。只在 `index=-1`（海报）、`-2`（背景）或 `-3`（剧照）时可附加 `poster_width=512`、`768` 或 `1280`。实际尺寸以返回图片为准。省略该参数、传入其他宽度或请求 Range 时沿用原图响应。缩略图不提供独立公开地址，每次按原资源权限校验。

管理员通过 `GET /api/v1/mediaserver/local-libraries` 读取目录、成员、版本以及可选存储实例的名称和类型映射（`storages`、`storage_types`），使用同路径 POST 提交 revision 和 save、remove 或 refresh 操作。已有库使用原 id，新增时不传 id。save 传入 storage 实例编号和该存储内的绝对路径 root，省略 storage 时编辑保留原实例，新增默认使用 local。保存时可用 `cover_data` 提交纯 Base64 图片，省略或 null 保留原图，空字符串移除。配置返回 `cover_url`，媒体库列表优先使用 `image`，未设置时沿用 `image_list`。封面地址需要同源资源授权。刷新时携带 id 只扫描指定库及其合并组，省略或传空值则刷新全部。响应的 `scan` 包含当前进程最近任务的状态、进度、更新时间及变更和移除数量。收到排队回执后使用 GET 查询结果。接口不开放给渠道令牌。详见[本地媒体库](local-media-library.md)。

`library.latest`（`GET /api/v1/mediaserver/latest`）为当前查询账号返回最新入库条目。
本地媒体库通过 `year` 返回年份，缺失时从首映或首播日期提取。可选的 `overview` 返回本地 NFO 中的剧情简介，整剧使用整剧简介。`subtitle` 保留原副标题。
条目的 `item_type`、`played`、`unplayed_count` 可为空。Emby/Jellyfin/Plex 的 Series/Season 未看集数只统计已有未看集，
不统计缺集；电影没有集数角标。旧服务、字段缺失或不支持观看状态时保留 `null`，不可补零或据入库标记判定已看完。
绑定凭据优先且失效不回退管理员，详情见 [媒体查询内容契约](media-server-query.md)。

`GET /api/v1/mediaserver/browse` 与 `/seasons` 的条目也提供可空、非负的 `unplayed_count`。
Emby 系使用实际查询用户在当前剧集或季上的 `UserData.UnplayedItemCount`，不按 `child_count` 推算。
客户端应优先展示正数未看计数，只有明确 `played=true` 且没有相反计数时显示已看完；未知时隐藏观看角标。

`POST /api/v1/mediaserver/played` 接收 `server`、`item_id` 和严格布尔值 `played`，
为当前用户有效绑定的 Emby/Jellyfin/Plex 账号标记或取消已播放。未绑定或失效返回 403，
远端未确认写入返回 502；成功时 `data` 为目标状态，取消时 `success=true,data=false`。
不接收客户端传入的远端用户或令牌，不回退配置账号，也不伪造播放事件。写入后重新查询分集、详情和未看计数。

`GET /api/v1/mediaserver/search?keyword=...&type=电视剧&type=音乐&limit=40` 按关键词调用
已启用媒体服务器的搜索接口，返回支持的电视剧与音乐单曲；未指定 `type` 时默认搜索两类。
每条结果包含服务器配置名 `server`、可播放条目标识 `item_id` 和签名海报地址 `image`，供 App
在播放前精确读取同一服务器的电视剧季集或单曲清单。

文件管理通过 `POST /api/v1/storage/list` 提交目录 `FileItem`。服务端仅匹配当前目录的直接子项，
按名称或修改时间排序后再按 `page`、`count` 分页，`X-Total-Count` 返回匹配总数。省略两个分页参数时返回完整列表。
`keyword` 为完整名称的通配符模式，如 `*片名*`、`S01E??.mkv`，字面量 `[` 写为 `[[]`。
默认忽略大小写，管理端可传 `case_sensitive=true`。Agent 的 `storage.list` 保持原有目录权限与参数。

`POST /api/v1/mediaserver/stream-ticket` 仅供已登录的管理用户使用，接收文件管理器选中的
`FileItem` 和 `media_type=video|audio`。接口再次核验用户的存储目录范围，只接受本地支持的视频、音频或 `.strm` 文件，并返回绑定当前用户、
六小时后失效且不包含明文路径的 `file.` 条目标识。文件被替换或当前登录用户不匹配时票据失效。
整理历史播放成功记录时使用目标文件，失败记录使用源文件；不会把媒体库目录或剧集系列作为播放对象。

`GET /api/v1/mediaserver/detail?server=...&itemid=...` 的 Emby/Jellyfin 详情返回
`part_count`（包含首段的总段数，未知时为 `null`）与 `parts`（包含首段的完整分卷队列）。
每段包含自身的 `item_id`、从 1 开始的 `index`、可选 `name`、`duration_ms`、`path` 和
`media_source_id`；顺序沿用服务器 `AdditionalParts` 的返回顺序。单文件、不支持分卷接口、
空结果或分卷查询失败时 `parts=[]`，其余详情和多版本 `media_sources` 保持正常。
客户端可按顺序把 `parts` 展开进播放队列，每段用自己的 `item_id` 及可选 `media_source_id`
调用现有 `stream-info`，轨道和播放进度也按各段条目独立处理。
Emby/Jellyfin 选择另一版本时，应先用该版本的媒体源 ID（即它自身的条目 ID）重新查询
`detail`，再取该版本的 `parts`，不要沿用默认版本的分卷。该接口提供发现能力；选段和自动连播
需要客户端接入队列。`PartCount` 是条目属性，不应作为 Jellyfin 的 `Fields` 枚举值请求。

`GET /api/v1/mediaserver/stream-info?itemid=...` 按已入库媒体服务器条目返回 `content_url`
、可选 `strm_url`、媒体类型、所属媒体服务器 `server` 和同目录同基础文件名的外挂字幕清单；音频条目还会返回表演者、专辑和可选 LRC 歌词地址。
当条目对应无内嵌账号密码的 HTTP(S) `.strm` 媒体源时，`strm_url` 提供规范化后的客户端直链地址（供 App 优先直连播放并在不可达时回退 `content_url`）；普通媒体文件及需要服务端密钥鉴权的原始流不填充 `strm_url`，响应始终不包含本机文件路径或媒体服务器密钥。`POST /api/v1/mediaserver/stream-info/music` 接收
单曲 recording 的来源、ID、标题、艺人和专辑信息，在已启用媒体服务器中执行精确匹配后返回实际单曲流清单；
专辑和艺人的元数据 ID 不可用作播放条目。
使用普通 Bearer 登录请求该清单会签发短期资源 Cookie。App 将该 Cookie 限定到当前实例的
媒体流路径后交给播放器，不把访问令牌放入网页桥或播放 URL。

原生播放器可用普通登录 JWT 作为 Bearer 请求 `GET` 或 `HEAD /api/v1/mediaserver/stream?itemid=...`。
没有 Authorization 头时沿用资源 Cookie。显式身份无效时不会回退到浏览器中其他成员的 Cookie。
该接口不接受固定 API 凭据或渠道令牌。此变化仅适用于媒体流，其他资源接口沿用原有认证规则。
支持单段 HTTP `Range` 请求供播放器拖动进度。无效或多段范围返回 `416`。来自媒体详情、媒体库搜索和音乐匹配的
媒体服务器条目优先通过对应服务器的原始文件流播放，无需 MoviePilot 挂载该服务器的媒体目录。
飞牛影视在申请清单时选定可播放的原始文件并登记会话。必须使用返回的完整 `content_url`，
保留 `play_session_id`，避免拖动时重复选版。上游登录信息保留在服务端，换源或会话失效后重新取清单。
飞牛混合库支持 `item_type=Movie,Series,MusicAlbum` 等组合条件，返回飞牛已识别的匹配卡片。
翻页请使用 `next_start_index`，它按过滤前的原始条目计算。
Emby/Jellyfin 使用静态媒体流，Plex 使用原始文件部分，Navidrome 使用已签名音频流；
未实现文件流的适配器回退本地文件。上游明确返回 `404`、`405`、`501`、网页/JSON，或不支持
Range 时，也在发送响应前尝试本地回退；鉴权、服务器错误和 `416` 不触发该回退。
只有本地回退和文件管理、媒体整理签发的 `file.` 票据要求 MoviePilot 进程能读取文件路径；
容器部署时这些文件需要映射对应目录。文件票据不会匹配或改用媒体服务器中的同名条目。
STRM 接受一行本地文件路径或 HTTP(S) 地址，不支持播放列表、嵌套 STRM、需要额外请求头的地址或 DRM。
HTTP(S) 重定向逐跳校验；私有网络目标必须属于已配置的媒体服务器或存储主机。
若上游不支持 Range 且无法本地回退，接口以 `501` 拒绝无法可靠跳转的请求。原画代理保留原始字节。

Web 播放器请求外部服务器视频的 `stream-info` 时可带 `web_playback=1`。版本有有效时长（最长 12 小时）且 MP 的 FFmpeg 支持相应编码和滤镜时，清单附带 `compatible_url`。这是与原画共用服务器、版本和会话的 MP 同源自适应 HLS 地址，使用资源 Cookie 读取。进度上报沿用清单的原始 `media_source_id`，兼容播放时 `play_method` 为 `Transcode`。不传该参数的客户端、独立文件票据和音乐播放沿用原有清单。

播放器按需请求 480p 或 720p 分片，MP 使用已验证的媒体服务器字节范围流或可读的本机视频，输出 H.264 和 AAC。上游必须支持有效的单段 Range 取流。每次取流均重新核对成员、条目、来源、版本和会话，清单地址不可跨会话复用。内建媒体库仍只提供已开启按需转码的分库版本。

媒体服务器鉴权参数只保留在后端代理请求中，不进入 App 清单或网页桥。外挂字幕与 LRC 歌词仍只在
MoviePilot 可读取同目录文件时返回，缺少本地挂载不影响媒体服务器原始流播放。
`stream-info` 同时返回 `chapters: [{start_ms, title, image_url}]`：时间以毫秒计，严格递增，点击可直接跳转；无章节时为 `[]`。Emby/Jellyfin 系与 Plex 沿用条目详情请求获取章节，不额外探测视频文件。章节按当前 `media_source_id` 选择；非默认剪辑版本缺少独立章节时不复用默认版本时间。当前 `image_url` 为 `null`，不返回含服务器凭据的上游图片地址。

`stream-info`、媒体资源及季集查询支持可选 `server` 参数；客户端应沿用搜索或音乐匹配返回的服务器，
避免不同服务器复用条目 ID 时播放错误内容。

`GET /api/v1/mediaserver/stream-subtitle?itemid=...&subtitle_id=...` 使用当前登录身份，
且只允许读取视频同目录中名称匹配的常见外挂字幕。符号链接不得越出媒体目录；字幕 ID
只是文件名，不能提交路径。`stream-info`、`stream` 和 `stream-subtitle` 也接受上述短期文件票据，
并验证当前用户与签发时的文件身份。视频文件内嵌音轨和字幕由 App 播放引擎读取及切换。

`GET /api/v1/mediaserver/stream-lyrics?itemid=...` 仅返回音频同目录且基础文件名完全相同的 `.lrc` 文件；
路径穿越和目录外符号链接会被拒绝。App 支持 UTF-8 / UTF-16 的带时间戳 LRC，
同步滚动和高亮，并允许点按歌词跳转。

电视剧详情页先调用 `GET /api/v1/mediaserver/episodes?itemid=<series-item-id>`，返回
`data` 中按季号和集号映射的已入库单集媒体服务器 ID。季号 `0` 表示特别篇；缺集不会返回。
客户端必须让用户选择季和集，再以选中集的 ID 请求播放清单，不能把系列或整季 ID 当作视频条目。
ID 使用查询参数以兼容 Plex `/library/metadata/...` 条目路径。

媒体库搜索选集可调用 `GET /api/v1/mediaserver/episode-metadata?itemid=...&server=...&season=...`，
按同一服务器中系列的明确 TMDB 身份补充集海报、标题、简介、播出日期和时长。
没有明确 TMDB 身份时返回空列表，不按标题匹配其它作品；客户端只给已入库集映射补充展示信息，
元数据不可用时仍可选择真实单集播放。该接口需要普通登录认证，季号 `0` 同样表示特别篇。

### 插件生命周期忙碌与超时

`plugin.runtime.status`（`GET /api/v1/plugin/runtime`）的可选 `active_operation` 返回当前
`operation`、`plugin_id`、`hook`、`elapsed_seconds` 与 `hook_elapsed_seconds`；空值表示没有
持有者。有在途变更或钩子时 `ready=false`，准备态数量仍由 `pending_count` 独立表达。
插件变更竞争共享执行权时在副作用前明确拒绝；安装的逐插件或启动准入最多等待五秒。
调用方超时、取消或停机超时不会终止第三方同步钩子，执行权、实例及数据库保留到真实结束。
单插件操作的 `close`/`stop_service` 超过 30 秒仍未返回时，只隔离该插件：其它插件的配置保存与清理、
重载、启停、安装和卸载可以逐个执行，影响全部插件的操作仍被拒绝，摘要继续报告卡住的钩子。
该钩子返回时若仍有其它插件在变更，原操作不再继续卸载或加载，插件标记为加载失败，需稍后重新重载。
遇到执行结果未知时先只读检查此摘要及插件实际状态，不能仅凭超时重复提交变更。

### 插件配置替换防护

`plugin.config.update` 和 `PUT /api/v1/plugin/{plugin_id}` 替换整份配置，不是增量修改。
提交前应读取当前配置模型，保留不打算删除的字段；遗漏字段仍会被删除。
已有非空配置时，REST 入口拒绝用空对象覆盖；原本没有配置项的插件仍可保存空表单。
Agent/MCP 网关要求更新对象非空，且拒绝把 `***` 等宿主脱敏占位或被局部遮蔽的凭据写回。
若当前上下文只剩脱敏值，请通过插件配置界面修改，不要把占位当作原值。
内置 Agent 回执只保存完整规范参数的单向摘要，不保存参数原文；不同凭据不会因脱敏后
相同而共用回执。摘要不是加密，仍须保护回执数据库的访问权限。

### 订阅下载的提交来源

新产生的订阅下载在订阅活动和日志中区分“首次订阅”“洗版升级”或“全集洗版”。
下载通知的标题和正文按通知模板渲染，不额外拼接来源标签。
该标记来自提交前订阅的已下载事实与最终选集，不改变过滤、优先级、选集和下载策略。
同一整包包含已下载集与缺集时计作一次洗版任务，分别保留 `initial_episodes` 和
`upgrade_episodes`；`best_version_full` 表示此次提交使用的全集洗版模式。

- `GET /api/v1/subscribe/{id}/activity` 的 `counts` 保留 `submitted` 总量，增加
  `initial_submitted`、`upgrade_submitted`、`full_upgrade_submitted`；最后一项是洗版计数的子集。
- 活动详情 `details.resources[].subscription_download` 保存 `subscription_id`、
  `submission_type`（`initial` / `upgrade`）、`best_version_full` 及两类集数。
  活动可从订阅历史继续查看，恢复重试按资源去重，不重复累计成功回执。
- `GET /api/v1/subscribe/execution/batches` 及其 `/{batch_id}` 详情返回 `download_counts`、
  `downloads` 和 `downloads_omitted`，并在各搜索任务快照中提供 `rejected_count` 与
  `rejection_reasons` 以区分“站点无相关资源”与“候选资源被分辨率/质量/规则过滤”。
  分类数量按成功下载任务计数，与搜索任务完成数量独立；明细最多 100 条，裁剪不影响总量，
  访问权限沿用整批订阅归属校验。
- 下载历史的 `note.subscription_download` 保留同一来源，`note.source` 继续保留原入口信息。
  下载处理上下文在持久事件恢复后保留该来源，已冻结的通知保持模板渲染结果。

升级前历史没有来源标记，界面显示“未记录”，不会按当前订阅设置追溯推断。
普通订阅的首次提交与洗版订阅补缺在活动中都标记为首次订阅。

### WebAgent 会话状态

`POST /api/v1/message/agent/callback` 在返回前保存首次选择。`already_selected=true` 表示
该选择已领取执行，客户端仅恢复原反馈。已选但尚未领取时返回 `false`，可重试原选项。
版本 2 重放相同回调轮次时固定返回 `already_selected=true`，只恢复首次反馈。
用户主动核对领取状态时，使用新的回调轮次提交原选项，复用首次选择消息与时间戳。
传统按钮仅转换为后续消息。未协商版本时保留 `traditional=true` 与 `already_selected=false`，
版本 2 的传统按钮省略领取标志和历史回执。转换成功不能证明命令已执行。
后端按用户、会话和选择 ID 领取一次执行；入队前明确拒绝可重试，执行结果未知时不重放。
`echo_user=false` 仅隐藏用户回显，选择结果仍保存；完整快照替换保留隐藏选择收据，
即使旧快照不含卡片，也不能让后续快照把已选卡片改回 `pending`。普通消息仍按完整快照替换。
选择回执合并时保留原始 `createdAt` 毫秒时间戳；旧历史缺少该字段时，读取和保存边界
使用相邻消息时间补齐，不丢弃选择内容。整份快照都没有时间时以 `0` 表示未知。

会话 `is_processing` 只表示实际执行或排队，空闲等待下一条消息的 worker 不计入。
工具事件沿用 `tool_id` 与 `assistant_message_id`，跨 steering 后仍更新原助手段。
全流结束收口所有助手段；缺少终态的结构化工具标为 `error`，旧文本提示保留完成兼容。

### WebAgent 版本历史

登录后通过 `GET /api/v1/message/agent/history-capabilities` 查询能力。返回信封的 `data` 为
`{"history_versions":[2]}` 时，客户端可以显式发送 `X-MoviePilot-Agent-History: 2` 并核对响应同名确认头。
旧服务返回空列表或没有能力入口时，新请求沿用 v1。已协商的轮次如果缺少确认头或历史元数据，应保留待确认内容并提示重新读取。
未携带版本头的请求继续使用 v1。未启用该能力的服务收到显式 v2 请求时返回 `501`。
以下路径相对 `/api/v1`，仅用于 REST，不增加 MCP operation。

| 路由 | 版本 2 行为 |
| --- | --- |
| `POST /message/agent/sessions/prepare` | 正文只有 `session_id`。新会话首发前准备实例，保存首次别名，不执行对话。 |
| `GET /message/agent/sessions/{session_id}` | 用规范 ID 打开已有会话，缺失时不创建。所有者首次读取开启版本保护，保留原活动时间和标题。超级管理员可只读查看其他主体和无归属会话。重复查询参数 `client_turn_id` 最多 100 个不同的规范 UUID。 |
| `POST /message/agent/stream` | 普通输入、运行中补充、选择续流和传统命令均携带 `session_id`、独立的 `client_turn_id` 和 `expected_display_epoch`。重复的已准入轮次只回放回执。同一轮次的执行参数或实例冲突返回 `409`。 |
| `POST /message/agent/callback` | 携带同样的身份字段和原按钮数据。现代选择返回 `selection_message_id` 和反馈回执，后续流使用另一轮次。传统按钮只转换命令，不生成执行回执。 |
| `PUT /message/agent/sessions/{session_id}/display` | 显式编辑必须提供 `expected_display_epoch`、规范十进制字符串 `expected_display_revision` 和完整 `messages`。过期条件返回 `409`，不自动重试。 |

`history_meta` 包含 `version:2`、`display_epoch`、字符串 `display_revision` 和按查询顺序返回的
`turn_receipts`。缺失回执为 `unknown`，`accepted` 仅表示已准入。仅在同一实例的历史快照中看到
`committed` 且展示版本达到 `commit_revision` 后，才能按 `message_ids` 合并并移除本地待确认内容。
`done`、排队、断流或 `is_processing=false` 均不能证明已保存，也不授权重新执行。恢复只读历史，不自动重发或覆盖整段展示。
需要继续选择操作时，先按原续流轮次核对，现代选择还须显式复查执行领取状态。已领取时只读历史。

版本 2 按当前主体和会话实例校验写入及轮次归属。超级管理员查看其他主体的历史时，查询的轮次一律返回 `unknown`。
显式协商的成功、认证失败和校验错误响应均保留确认头、`Vary` 和 `Cache-Control: no-store`。
CORS 暴露 History 与既有 Control 头。未知或重复协商头、未经协商的新增历史字段返回 `400`。
严格展示请求拒绝重复消息 ID、未知字段和非有限数值。标题省略或 `null` 保留原值，显式空白按本次展示重新生成。
消息列表为空表示明确清空。受保护会话的无版本 PUT 返回 `428`，普通写竞争返回 `409`。
尚未保护的 v1 会话沿用既有合同，v1 响应不包含新元数据。

`POST /api/v1/message/agent/upload` 返回的临时附件引用保存在当前实例的临时目录，后端进程重启后仍可读取。
`GET /api/v1/message/agent/file/{file_id}` 只允许附件所有者下载。登记有效期为六小时，实例保留最近的 256 条登记。
附件文件已清理、登记过期或请求人无权读取时，下载返回 `404`，消息文本仍可从会话读取。

### 已保存规则组的逐档测试

`filter.test` 对应 `GET /api/v1/system/ruletest`。将 `title`、`rulegroup_name`、可选的
`subtitle` 和 `trace=true` 放入 `query`。服务端识别媒体后，调用与订阅匹配相同的
`filter_torrents`。Rust 或 Python 在本次过滤中记录实际执行的档位，返回 `data.levels`。
每项包含从 1 开始的 `priority`、原始档位表达式
`expression`、`status`、`reason` 和按求值顺序去重的 `rule_ids`。首次命中的档位标为
`matched`，之前未命中的档位标为 `failed`，后续档位标为 `skipped`。媒体类型或分类
不适用时跳过整组。短路分支不会执行。测试资源仅含标题和副标题，其余种子字段使用默认值。

逐档测试完成时 `success=true`，全部未命中或全部跳过均返回 `matched=false` 和
`priority=null`。未找到组、媒体识别或过滤执行失败时返回 `success=false`。省略
`trace` 时沿用原过滤调用及其失败语义，响应省略 `levels`。旧版 Rust 扩展只能提供最终结果，
插件也可能返回独立候选或改动待筛选的资源和组。此时 `levels` 可能为空或省略。逐档测试中，
插件选中资源但未指定优先级时，返回 `matched=true` 和 `priority=null`。

### 资源搜索诊断

Web 影视精确与标题 SSE 的 `manual_paging=true` 模式在最终 `done` 事件增加可选
`diagnostics`。V1 的 `scope=page` 仅覆盖当前页请求，续页沿用来源中的 `search_id`。
旧后端可缺省此字段，客户端应兼容 `null` 和未知原因代码。普通资源 API 的 `data` 数组
及 `GET /api/v1/search/last` 保持原合同。

- `searched_sites` 提供实际调度来源的 `site_id`、`site_name`、`attempted`、`outcome`
  和 `raw_count`。状态为 `success`、`empty`、`error`、`cooldown` 或 `unknown`；
  未发请求的冷却标记为 `attempted=false`。别名请求和摘要补取的数量按站点累加。
- `stage_counts` 包含候选数 `candidates` 和保留数 `retained`。`rejection_reasons`
  使用 `{code,count}`：`filter_params`、`filter_rules`、`title_missing`、`scope_mismatch`、
  `identity_mismatch`、`caller_filter`、`duplicate`。身份不符可能包含类型不符；
  索引器内部未报告的丢弃原因不作推测。
- `rule_groups` 包含 `name`、`status`、`reason`、`media_type` 和 `categories`。
  `effective` 表示规则适用，`skipped` 不增加拒绝数。标题搜索沿用过滤器的空媒体上下文。
- `warnings` 使用 `{code,rule_group?,rule_ids?}`，代码包括 `rule_group_not_applicable`、
  `rule_group_missing`、`provider_error`、`provider_cooldown`、`provider_outcome_unknown`。
  所选且适用的规则组还会检查配置：`rule_id_invalid` 表示 ID 不符合解析语法，
  `rule_id_missing` 表示引用的 ID 不存在，`rule_syntax_invalid` 表示运算符、括号或层级
  语法无效。前两者通过可选 `rule_ids` 保留完整 ID，包括旧 ID 的外围空白；没有相关
  ID 时省略该字段。配置告警不增加资源拒绝计数，也不意味着所有优先级层级都已执行。
  原始解析异常、下载地址和凭据不进入诊断。

升级时数据库迁移会将存量不符合 Python/Rust 语法的自定义 ID 转为英文字母和数字，
并同步改写规则组中的完整操作数引用。保留规则名称、匹配内容、顺序、媒体范围和其它
字段；与内置或已有 ID 冲突时追加数字后缀。仅包含数字或清理后为空的 ID 添加 `Rule`
前缀。去除外围空白后无法唯一定位引用时中止迁移，需先通过自定义规则改名 API 修复，
不会猜测引用归属或保存半套变更。新 ID 保持两套解析器的“至少包含一个字母”约束。
升级前备份沿用数据库自动备份开关；数据降级不自动恢复失效 ID。

`GET /api/v1/search/last/context` 按认证用户返回完整的 `params`、`results` 和可选
`diagnostics`。同一用户并发搜索按完成顺序保存，异常或取消保留上次完整记录。普通
影视、标题、字幕 API 和旧 SSE 完成后也保存结果（含空结果），`diagnostics=null`；
字幕链接在读取时重新签名。旧全局缓存不迁移，升级后需重新搜索；首次搜索前返回
空参数、空结果和 `diagnostics=null`。

### 大集合查询窗口

`POST /api/v1/media/status` 接受 1 至 50 个媒体身份/标题/年份/季号查询，按输入顺序返回
`item_id`、对应本地缓存记录中的精确服务器名称 `server`、`subscribed` 与已确认身份的各季订阅模式 `seasons`。查询只读本地媒体库和
当前用户可见的活动订阅，每批各读取一次候选列，按需跳过空集合。普通用户按已认证的账号身份过滤，
音乐按实体类型隔离。影视可以复用本机尚未过期的 TMDB 关系，入库匹配按目标类型、标识和季号查询，
目标季未知时保留请求季约束。订阅优先检查原生身份，再按已有的共同 TMDB 身份确认，最后保留标题、
类型和年份的提示回退。标题回退不产生季模式。缓存未命中时不会请求中心、等待在途转换或读取外部详情，
没有可用映射且标题不同的跨来源记录可能暂时无法确认。详情页主动查找和订阅创建仍可执行完整转换。
该界面专用批量端点不新增 Agent 操作。

`subscription.find` 也先按原生身份、再按共同 TMDB 身份查找；可通过 `episode_group`
限定剧集组。创建影视订阅时，同用户、同类型、同季和同剧集组的跨源身份若已确认等价，
返回已有订阅 ID，不覆盖旧配置、进度或重复发出新增通知。标题、年份相似只用于展示回退，
不据此合并或删除订阅。TMDB、豆瓣、Bangumi 和 AniList 使用同一确认规则；音乐保持原规则。

`search.recommend` 的 `check_only=true` 只读当前状态，不读取全量搜索结果缓存；
推荐禁用时也直接返回 `disabled`。`force=true` 保留优先级，确实启动任务时才读取候选。
前端轮询等待上次请求结束后再间隔五秒，后台标签暂停发包，离开资源页后停止轮询。

卡片搜索配置与 `system/env` 在前端共享最多三十秒的只读快照，并合并并发请求；
各表单持有独立副本。相关站点、系统设置和订阅写操作成功后，以及登录身份变化后，
快照立即失效，在途旧结果不能写回新会话；失败查询允许重试。

`GET /api/v1/site/test/{site_id}` 检查站点连通性和适配器支持的登录状态。普通站点只检测
网页和 Cookie，连通测试通过不代表「用户认证」中的 UID、Passkey 等凭据有效；API 站点使用
各自已适配的登录接口。独立的用户认证仍通过 `POST /api/v1/site/auth` 执行，成功保存时清除
切换站点遗留的其他已知站点前缀字段；启动认证也会过滤这些字段，未知扩展参数继续兼容。
过滤后参数为空时直接拒绝请求，避免资源改为读取环境变量并认证其他站点。
认证资源 `3.0.7` 起区分超时、DNS、代理、TLS、HTTP 状态及接口内容异常；请求日志记录
脱敏主机、耗时、HTTP 状态和安全调用位置，不输出请求参数、完整 URL 或原始异常字符串。

`GET /api/v1/site/userdata/{site_id}` 支持 `page` / `count`；趋势界面使用最近 90 条记录，
并传入 `latest_seeding_only=true`，仅窗口内最新记录携带 `seeding_info`，历史统计字段不变。
省略该选项时保留每条记录的完整明细；这不会删除或修改采集历史。

`GET /api/v1/site/category/{site_id}` 只返回分类项，不包含 `field`、`delimiter`、`param`
等搜索配置。分类 `id` 支持整数和文本，数字字符串沿用整数响应；客户端应保留返回值，
浏览资源时将所选分类用逗号拼接后传入 `site.resource` 的 `query.cat`，不要强制转为整数。

`GET /api/v1/torrent/cache` 支持可选 `page` / `count`，每页最多 200 条，省略两项时保留全量合同。
`title` 为不区分大小写的标题包含条件，`site` 为站点名称精确条件，均在分页前应用。
`brief=true` 将描述截至 200 字符，缓存 hash 仍由完整原文生成。
返回的 `count` / `sites` 是完整缓存统计，`total` 是筛选后数量，`site_names` 包含完整可选站点。
分页只限制明细构造和响应，不改变底层缓存读取语义。

`GET /api/v1/subscribe/calendar?start=2026-10-01&end=2026-11-01&page=1&count=50`
面向日历界面，按日期过滤后排序、分页，返回 `items` / `total`。
电影优先使用最早数字发行日，缺少有效数字发行记录时沿用上映日。电视剧使用分集播出日。
`start` 包含当天，`end` 不包含当天，跨度最多 93 天，每页最多 200 条。
每项仅含订阅展示/入库摘要、日期、分集标题/集号及片长，不包含窗口外分集、简介和演职人员。
普通用户只能查询自己的订阅，管理员可查询全部；音乐订阅不进入影视日历。
详情查询最多四路并发，复用现有媒体预缓存及五分钟的有界精简缓存；冷缓存仍可能等待媒体源。
翻月或离开页面后客户端取消旧窗口，服务端探测断开后停止继续派发详情。
该界面专用聚合端点未增加 Agent 操作；Agent 的 `subscription.list` 合同不变。

### App 小组件只读接口

主 App 使用既有登录通过 `/api/v1/widget/context` 核对账号、`/api/v1/widget/registrations` 登记。
扩展使用独立的有限期只读 Bearer 通过 `/api/v1/widget/snapshot` 刷新主体快照，超级管理员还可通过 `/api/v1/widget/plugins` 与 `/api/v1/widget/plugins/{plugin_id}` 只读刷新插件桌面小组件。
该凭据不适用于普通 REST/MCP，小组件接口也不加入 Agent 工具目录；
详见[授权、权限与快照协议](widgets.md)。主登录凭据不得交给系统扩展。

### 影视刮削图片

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

#### 文件命名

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

#### 季图片保存位置

`season_locations` 可逐项提交 `season_poster`、`season_banner`、`season_thumb`、`season_backdrop`。每项为包含 `season`（季目录）、`root`（剧集根目录）或两者的非空数组，重复值按首次出现顺序去重。停用图片通过 `ScrapingSwitchs` 的跳过策略设置。

内置来源提供季海报、横幅和缩略图。`season_backdrop` 用于插件返回季背景图的扩展场景，图片清单需提供 `backdrop` 或 `fanart` 类型；内置规则表和文件预览展示前三类季图。

- 显式位置覆盖该类型的 `SCRAP_SEASON_IMAGE_TO_ROOT` 默认行为。省略该类型时，季目录照常写入，旧开关开启则为带季前缀的来源图增加根目录副本。开关默认开启。仅写剧集根目录时显式提交 `["root"]`。
- 两个目录共用 `names`。季目录海报允许 `poster`、`folder`、`cover` 多选，根目录海报固定写一份 `poster`。横幅使用 `banner`，缩略图支持 `thumb`、`landscape` 多选，背景支持 `backdrop`、`fanart` 多选。
- 根目录统一加 `season01-` 等季前缀，普通季号至少两位，特别篇使用 `season-specials-`。来源未带前缀时，显式根目录位置使用本次刮削季号生成前缀。无法获得根目录时保留已选择的季目录目标。
- 名称数组只写所选名称。省略名称的类型继续遵循 `SCRAP_IMAGE_ALIAS` 和原图片类型的写入策略。仅补缺逐目录判断，显式名称逐个补缺，已有图片扩展名与大小写差异均可识别。
- 省略名称时，兼容别名用于季目录的通用文件名，根目录副本保留一份带季前缀的来源名。需要两处均写 `thumb`、`landscape` 等多份文件时，显式提交名称数组。

#### 图片筛选

`preferences` 仅筛选电影和整剧的现有候选，来源顺序由 `sources` 决定。每个来源在已有数据中选择一张，缺少匹配信息时回退到默认选图。筛选过程不会发起额外请求或下载图片探测尺寸。

- `poster_resolution` 默认为 `default`，`high` 优先选宽高已知且像素面积最大的海报。
- `backdrop_resolution` 默认为 `default`，`1080p` 选择宽高至少为 1920×1080 且未达到 4K 的普通背景图，`4k` 选择至少 3840×2160 的普通背景图。
- `textless_backdrop` 默认为 `false`。开启后，在首选分辨率的候选中优先选带无文字语言标记的图片，如 TMDB 的 `iso_639_1: null` 或 Fanart 的 `lang: "00"`。分辨率无匹配时，在全部候选中按同一规则查找。缺少语言字段表示未知。

### 通知文字模板管理

以下 REST 管理入口均要求系统管理员，沿用 `Response` envelope；本次不增加 MCP operation。
`NotificationTemplates` 仍为单个系统配置项，值为模板键到文字模板对象的映射。模板键包括四个场景
（`organizeSuccess`、`downloadAdded`、`subscribeAdded`、`subscribeComplete`）、通用插件通知
`pluginMessage` 和插件覆盖 `pluginMessage:<插件ID>`。对象仅允许 `title`、`text`、
`rich_message` 三个字符串字段。自定义富文本固定采用受限 HTML；系统或插件业务消息继承的
Markdown 在后端保留其内部格式。配置、默认源码、预览与试发请求及响应均不暴露格式标识字段。
缺省继承代码默认来源，空字符串显式清空，`null`、未知字段、
未知场景和旧 Python/JSON 源码字符串均拒绝。
标题和普通正文至少保留一个非空来源，可继承默认；仅提供富文本而显式清空两者的草稿无效。

插件通知模板的规则如下：

- 只有插件发送时指定了 `notice_type`，消息才按插件通知模板生成文字。带附件、原图（`native_image`）或作为交互回复的消息不套用模板。未配置任何插件模板时原样发送插件内容。
- `<插件ID>` 是源插件 ID，规则与插件实例 ID 相同。分身发送的通知使用源插件的覆盖，插件未安装时也可以保存覆盖。
- 插件覆盖与 `pluginMessage` 逐字段合并，覆盖中的字段优先。合并后仍须有标题或普通正文来源。
- 通知类型不单独占用模板键，模板用 `{% if notice.type == 'pause' %}` 分支。
- 保存时剔除没有任何字段的插件覆盖，整份配置最多 128 个键。
- 模板渲染或上下文构建失败时发送插件原内容，不改写为场景提示。
- 模板变量 `notice` 包含 `title`、`text`、`image`、`link`（缺失为空串）、`plugin_id`、`instance_id`、
  `plugin_name`、`type`，以及结构化内容的 `content_title`、`fields`、`links`、`blocks`、`footer`。插件传入 `mediainfo`
  或 `meta` 时另有对应的媒体变量，插件的 `template_vars` 放在顶层，同名时优先于宿主默认变量。
- 自定义 `text` 或 `rich_message` 后，该条通知不再使用结构化内容：Telegram 使用自定义富文本，其他渠道使用
  标题和普通正文（仅自定义 `rich_message` 时，飞书、Slack、企业微信机器人等其他渠道也会随之回退到普通正文，
  如需同步调整其他渠道排版请一并编辑 `text`）。只自定义 `title` 时结构化内容保留，其标题替换为自定义标题，
  Telegram 富文本显示该标题。

- `GET /api/v1/system/setting/NotificationTemplates` 返回 `data: {value}`。通知模板编辑器通过下方 context 接口读取完整配置及其修订标识。
- `POST /api/v1/system/setting/NotificationTemplates?expected_revision=<revision>` 的 JSON body
  直接为完整场景映射。保留其他场景，删除字段表示恢复默认，空场景对象表示整场景默认。
  保存重新校验全部字段、Jinja2 语法和静态 HTML，拒绝没有标题及普通正文来源的配置；在同一短事务核对修订并提交一条配置记录，过期返回 HTTP 409。
  省略修订拒绝保存。通用 `/system/settings` 与 `config.system.update` 更新该项也必须提供
  既有 `expected_revision` 字段，合并操作同样校验最终完整映射，不能绕过约束。
- `GET /api/v1/system/notification/template/plugin/types` 返回 `{plugins, orphans}`。`plugins` 列出已加载且声明了
  通知类型的源插件，每项含 `plugin_id`、`plugin_name`、`plugin_icon`、`types: [{type, name, description}]`，
  以及是否已保存覆盖的 `configured`。`orphans` 列出已保存覆盖、但对应插件未加载或未声明通知类型的插件 ID。
  插件可以不声明类型而直接发送带 `notice_type` 的通知，此时覆盖仍然生效，删除前应确认。
- 路径和请求体中的 `template_type` 均接受上述模板键，非法键返回 HTTP 422。插件模板键的 context、options、
  preview 和 test 规则如下：
  - 来源是插件声明的示例，`source_label` 为「插件通知示例」。选项 `id` 为 `<插件ID>:<通知类型>`，
    `label` 为插件名与类型名称。
  - `pluginMessage` 列出全部插件的示例，`pluginMessage:<插件ID>` 只列该插件的示例。
  - `query` 按选项名称字面匹配，`media_type` 不参与筛选。
  - 示例声明了 `media_scene` 时，预览从该场景最近一条真实记录还原元数据和媒体信息，按插件通知的方式生成
    媒体变量，不带入该场景专属的站点、季集等变量。变量不合法的示例不列出。
  - 插件覆盖的草稿与已保存的 `pluginMessage` 逐字段合并后预览和试发。
- `GET /api/v1/system/notification/template/{template_type}/context` 返回 `defaults`、`source_label`
  和当下为空的变量路径目录 `variables: []`；用户选择记录或填写上下文后，预览响应的 `variables`
  根据实际安全变量值生成。目录不含示例、变量说明或类型标签，也不列出缺失或值为 `null` 的路径。
  每个场景固定使用各自来源，`source_label` 只用于展示来源名称，不提供来源切换参数。
  默认模板由代码维护，不写回用户配置。响应同时返回
  `configuration: {value, revision}`，其中 `value` 为全部模板键的完整已保存配置，未配置时为 JSON `null`；
  `revision` 从同一次读取的原始持久值生成，`value` 只导出三字段配置。打开编辑器仅需此请求初始化配置和上下文，不再单独查询 `/system/setting/NotificationTemplates`；保存仍提交完整映射并携带该修订号。
  记录列表与预览继续独立查询，初始化不会自动渲染或投递。
  仅管理员可用；有真实记录时另返回 `default_record: {id, label, media_type?}`，与列表选项共用结构。
  `id` 为字符串，`label` 为标题及年份，只返回最小展示投影，不返回完整业务模型或覆盖值；
  无记录时正常返回 `success: true` 并省略 `default_record`，前端等待选择记录或填写公开覆盖值，不自动调用试发。
  最近记录按来源的 `date` 倒序、`id` 倒序确定：`organizeSuccess` 使用成功整理历史的整理时间，
  `downloadAdded` 使用下载历史的记录创建时间，`subscribeAdded` 使用当前订阅的创建时间，
  `subscribeComplete` 使用订阅历史的完成时间。四种场景均按 options 的排序直接读取首条，
  不限制媒体类型。`media_type` 保留记录的真实类型，缺失时省略，未知类型按全部查询。
  记录在描述后被删除时，预览仍返回原有记录不存在错误，需重新获取或选择。
- `GET /api/v1/system/notification/template/{template_type}/context/options` 接受
  `query`（最多 100 字符）、`page`（默认 1）和 `count`（默认 20，上限 100）。
  `organizeSuccess`、`downloadAdded`、`subscribeAdded`、`subscribeComplete` 分别固定查询
  成功整理历史、下载历史、当前订阅、已完成订阅，来源完全由路径中的场景决定。
  四种来源共用 `media_type=电影|电视剧|音乐` 筛选，省略表示全部类型。
  查询先按媒体身份合并，再按业务时间、主键倒序分页，每组仅保留最新记录。
  关键词在数据库中按标题作字面包含匹配，下载来源也匹配种子名；不解释通配符或搜索文件路径。
  返回 `{items: [{id, label, media_type?}], page, count, total}`，总数为同一筛选范围的媒体组数。
  普通历史与订阅列表继续采用各自既有查询合同。
- `POST /api/v1/system/notification/template/preview` 接受下例完整草稿；预览无保存、入队或发送副作用。
- `POST /api/v1/system/notification/template/test` 接受相同草稿并增加 `target: "all"`，重新渲染后调用
  正式通知发送入口，保留既有通知开关、授权、接收范围和结果记录。返回 `{accepted, preview}`；
  `accepted` 只表示已受理，不能据此宣称所有渠道已送达。非法草稿不发送。

```json
{
  "template_type": "downloadAdded",
  "template": {"title": "{{ title_year }} 开始下载", "text": "站点：{{ site_name }}"},
  "format": "rich",
  "channel": "telegram",
  "context": {"record_id": "13"}
}
```

无真实记录时可以省略 `record_id` 并输入非空的公开变量 `context.overrides` 进行预览；
记录仅从 `template_type` 对应的固定来源加载，预览和试发输入不接受 `source_id`。
模板能否成功渲染取决于覆盖值是否满足所用变量。
空选择且没有覆盖值返回 HTTP 400，不能把空上下文伪装成真实样例。
正式通知可直接引用业务调用方通过 `kwargs` 补充的展示变量，无需登记到编辑器目录。
顶层变量名不受限制，普通嵌套字典仅排除以下划线开头的私有键。调用方应只传入允许收件人看到的内容，
不要把带有凭据的业务对象转成普通字典后传入。列表和字典中的业务对象仍按实际类型排除敏感字段。
预览和试发允许自定义顶层名称，值须为有界标量或标量数组。手填的 `userid`、`channel` 等只用于展示，
不改变试发收件人或渠道。新增订阅、完成订阅和添加下载可用 `{{ username }}` 显示所选记录的用户名。
订阅按已保存的名称、年份、类型和季号等还原 `__meta__`，原始输入可能与记录名称不同。
订阅简介使用 `overview`，只有完成订阅自动提供 `msgstr`。下载预览使用历史时间 `current_time`，
以历史集数近似还原 `download_episodes`，无法区分指定选集与资源自身集数。
种子名能解析出集数时，`season_episode` 保留资源范围。否则从历史还原选集，`S01E01、E03` 对应的
`__meta__.episode_list` 为 `[1, 3]`。整理成功的 `season_episode` 与正式通知共用
季集格式（如 `S01 E01-E03`），预览只反映所选记录，`current_time` 使用记录时间。
下载和整理预览、试发使用所选记录构造样例，缺少的数据沿用正式模型的默认值。例如做种数和文件数
可为 `0`，保种状态可显示「否」，整理大小可显示 `0.0B`。这些值不代表当时的实际情况，可手填覆盖。
上下文及覆盖值不进入持久配置，所选记录中的账号和投递绑定不用于测试收件人。变量目录从实际预览快照动态生成，
没有当前上下文、缺失或值为 `null` 的变量不会列出；`0`、`false`、空字符串与空数组仍列出。

预览结果为 `{valid, empty, errors, message, variables, variable_values, fallback_reason?, encoded_chunks}`。
`variable_values` 是合并记录与 `context.overrides` 后的有界 JSON 展示快照，保留顶层自定义字段、
嵌套对象、数组、数字、布尔、空字符串与 `null`。目录优先保留手填值，超限的普通业务根变量整项省略，
媒体来源数据按剩余预算逐项裁剪。缺失键表示没有数据或未纳入目录。每个模板字段按实际引用的根变量
单独检查预算。未引用的整季数据不影响渲染，引用的普通业务数据超限时返回对应字段的错误，试发不发送。
可用变量列表仅展示路径及从 `variable_values` 读取的当前值；缺失时显示 `null`，
不在目录重复返回变量值，也不维护额外的字段说明表。
例如 `{"title_year":"覆盖标题","season_fmt":"S02","__mediainfo__":{"title":"电影"}}`，
前端可在本地读取 `variable_values.title_year` 或沿 `__mediainfo__.title` 路径读取值。
季号等整数键在模板中用 `{{ __mediainfo__.season_years[3] }}` 读取，在 JSON 快照中对应字符串键 `"3"`。
目录对含连字符等特殊字符、纯数字字符串或与字典方法同名的键使用带引号的索引，例如
`__mediainfo__.raw_data["artist-credit"]` 和 `__mediainfo__.raw_data["items"]`。
不能直接引用的顶层名称仍保留在 `variable_values` 中，目录不列出。`range`、`namespace`、`dict`、`cycler`、`joiner` 和 `lipsum` 优先使用模板内置函数，手填同名变量不会覆盖它们。
使用实际 Jinja 根名称，不提供 `media.title` 等额外别名，不求值方法、过滤器或循环局部变量。
模板语法、渲染或富文本转换失败但已成功构造上下文时，响应仍带同一快照；非法上下文等
HTTP 400 请求不返回快照。失败响应统一为 `message: null`，不返回未通过校验的草稿正文；
可选响应字段保留 JSON `null`。显式试发的嵌套 `preview` 使用相同结构。
`context` 描述接口仍只提供默认记录引用和变量目录，不返回 `variable_values`；记录选择、草稿或
覆盖值变化后复用下一次预览响应刷新缓存，鼠标移动无需请求后端。编辑器初始化、分页和仅手填变量时不查询媒体源。
预览和试发只对选中的记录按 `media_source`、`media_id` 和类型补充媒体详情。优先使用识别缓存，
未命中时可能访问媒体源。`category`、`vote_average`、`actors`、`season_actors`、`overview` 与正式通知使用同一构建逻辑；
电视剧场景下 `season_actors` 按当前季取前 5 位演员（豆瓣按季条目直接复用当季演员，TMDB 补查当季演职人员），电影或缺失季演员时回退到 `actors`。
识别失败或身份不完整时采用记录摘要，缺失的演员等信息不会凭空补齐。手填变量始终优先。
活动订阅的指定分类按当前策略解析。已完成订阅、下载和整理优先使用记录保存的生效分类，缺少分类时使用识别结果。
电视剧整理预览和试发还会按可用的 TMDB 标识、季号和剧集组查询当季剧集，支持第零季特别篇。
查询成功时可用 `__episodes_info__` 和 `total_episodes`，匹配到对应集时可读 `episode_title` 和 `episode_date`。
查询失败仍可使用历史季集。整理场景不自动提供 `fileExt`，有记录时可读 `__transferinfo__.fileitem.extension`。
系统图片依次使用匹配媒体的新背景图、新海报和记录图片。模板的 `poster`、`backdrop` 各自回退到
记录中的对应图片，手填展示变量不改变系统图片。电视剧场景还会按当前季号提供 `season_poster`（`w500` 规格），
缺失季海报或电影场景回退到 `poster`。
`errors` 用 `field: title|text|rich_message` 定位编辑区，富文本格式问题也定位 `rich_message`，仅在能定位到原始模板时返回从 1 开始的行列。渲染后 HTML 或静态分支转换改变了错误位置时只标明字段。
`message.format` 是实际使用格式；富文本不可用时返回普通标题和正文及降级原因。
`encoded_chunks` 使用正式 Telegram 转换和分段规则，只供协议诊断，不能直接插入浏览器 DOM。
四个系统模板的富文预览返回 `message.format="rich"`、经过校验的非空 `html` 及可读 `fallback_text`。合法的空标记使用普通图文。
前端根据实际源文字段展示，不猜测内容类型，也不执行 `encoded_chunks`。
富文视图不返回普通系统图片；最终 `message.format="plain"` 时返回普通图文分支使用的
`image`（如有），包括富文为空而降级为 plain 的情况，不按富文源格式判断图片。
HTML 仅供 Telegram，其他渠道继续使用普通标题、正文或其结构化内容。
白名单保留 `p,b,strong,i,em,u,s,del,code,br,hr,a,table,caption,thead,tbody,tfoot,tr,th,td`，
并支持 `ins,strike,mark,sub,sup,h1,h2,h3,h4,h5,h6,footer,pre,ul,ol,li,input,blockquote,aside,cite,img,tg-spoiler,details,summary`。
链接 `href` 和图片必填 `src` 仅接受绝对 HTTP(S) URL，无凭据、控制字符或非法端口。图片作为独立块，
只允许位于根部、列表项、引用或折叠正文，保留 `html` 中的源顺序；不将内嵌图复制到 `message.image`。
图片不接受尺寸、alt、style 或事件属性。仅图片的纯文本回退为独立行“图片：URL”。
锚点的纯文本回退保留“文字（URL）”；文字本身就是 URL 时不重复地址。

`pre` 无属性；仅其直接子 `code` 支持 `class="language-标识"`，标识受宿主 `[A-Za-z0-9_+-]{1,64}` 限制。
列表直接子只允许 `li` 和空白；`ol` 支持 `start/type/reversed`，有序列表的直接 `li` 支持 `value/type`。
编号样式仅 `1/a/A/i/I`，编号受宿主有符号 32 位整数限制（并非 Telegram 官方数值范围）。
任务项仅支持位于 `li` 首个有效位置的一个 `input type="checkbox"`，可带布尔 `checked`，预览只读。
`blockquote` 可带布尔 `expandable`，`aside` 正文仅行内；无属性 `cite` 必须直接位于引用末尾且至多一个。
`details` 可带布尔 `open`，必须有唯一、首位的直接 `summary`，标题仅行内，正文可含合法块。
表格可位于根部、列表项、引用或折叠正文；保留布尔 `bordered/striped/compact` 和单元格
`colspan/rowspan`（1–100），包括跨行占用在内最多 20 列，单元格禁止块与媒体。
无跨行单元格的表格只在完整行之间分段，单行连同表格上下文超限时拒绝发送，不把后半行移到前列。
含跨行单元格的表格整体保持在一个分段，不能完整容纳时拒绝发送，不把后续行改成独立表格。
其余任意属性、class、style、事件、表单及特殊链接协议均拒绝。

HTML 动态文本及属性默认自动转义，静态标签、宏和捕获块保留转义语义。`safe` 可将可信的 HTML 片段标记为已转义，
例如 `{{ '<b>%s</b>' | safe | format(title_year) }}` 保留加粗标签并转义标题。不要对来自外部的标题、描述或链接直接使用 `safe`。
最终 HTML 仍须通过标签、属性、链接和结构检查，模板不能修改 `autoescape`。
保存、预览和试发按路径检查标签、属性及可确定的 HTML 结构。重复条件在同一变量作用域内采用一致的选值。
独立闭合的条件片段分别校验。跨条件结构的静态组合超过 128 条时，保存仍检查各分支内可识别的标签与属性，
其余结构按实际输出校验。宏和捕获块按实际插入位置校验，动态 `src`、编号和最终结构均在渲染后复验。源文最多 128 KiB、
5000 解析事件，词法扫描深度最多 64 层；完整结构遵守官方 16 层协议嵌套限制。
各 Telegram 分段保守限制规范源码 32 KiB、500 区块（含嵌套块、列表项、表格行及隐式段落）、50 媒体。
代码块、引用和折叠整体分段；列表只在完整 `li` 边界拆分，显式保留后段编号、倒序和样式，
每张图仅出现一次。不能安全分段的语义容器返回可定位的 `rich_message` 错误；不截断标签或实体。
分段增量成本由共同领域规则单次扫描产生，每段仍完整复验。`poster` 和 `backdrop` 使用媒体详情，
缺失时回退到记录图片。媒体身份可通过同名扁平变量 `media_source`、`media_id` 和
`__mediainfo__` 读取。`detail_link` 与 `__mediainfo__.detail_link` 为当前主来源的公开详情页，
可用 `{% if detail_link %}<a href="{{ detail_link }}">{{ title }}</a>{% else %}{{ title }}{% endif %}`。
`tmdbid`、`doubanid`、`imdbid`、`bangumiid`、`anilistid` 保留已有值，缺失时仅补齐主来源对应的 ID。
其他来源的链接可按已有 ID 自行拼接。无记录时可显式覆盖公开变量，不从外部补查元数据。
连接阶段明确未提交的分段可有限重试。仅明确平台 400/404 拒绝可回退一次可读纯文本；未知、超时和 5xx 不追加发送，部分成功不整体重发，
429 沿用有限冷却。即时发送的拒绝回退将完整纯文本一次提交给 `sendMessage`，不分段、也不携带普通
系统图片；正文超过普通消息的 4096 字符上限时，回退仍会失败，不能保证长文降级送达。
tracked/outbox 仅为单段且回退正文不超过 4096 字符的富文保留纯文本回退，将 HTML 格式、实际载荷
和安全回退纳入分段摘要，保留已确认与未知进度。
普通视图也校验完整富文本草稿；任一字段失败不使用正式通知的默认回退冒充草稿有效。

正式通知和预览使用同一个有界 Jinja 沙箱。每个字段只可修改自己引用的展示数据副本；
`__meta__`、`__mediainfo__`、`__torrentinfo__`、`__transferinfo__`、`__episodes_info__`
提供模型声明的公开字段和计算属性快照，排除私有属性、动态挂载的字段及方法。
种子对象排除 `site_cookie`、`enclosure` 和 `search_resource_id`。文件项及子项排除 `pickcode`、`url` 和 `thumbnail`。
影视对象可读取 `tmdb_info`、`douban_info`、`bangumi_info` 和 `anilist_info`，音乐曲目、专辑和艺术家可读取
`raw_data`。历史或缓存中可能没有这些数据。读取前可用 `{% if __mediainfo__ and __mediainfo__.tmdb_info %}` 判断。
普通字段优先，来源数据使用剩余节点和文本预算，每个对象先保留同层标量。超深分支、循环回指、超长文本、
不支持的值、私有键、超过 256 个字符的键、已识别的凭据字段及含凭据的地址会被省略。
数组遇到超过剩余文本预算的字符串时停止，保留前缀。请勿依赖来源列表的长度统计总数。
整理通知可读取 `__transferinfo__.fileitem.path`、`target_item.uri`、`file_list`、`file_list_new` 和 `fail_list`，
使用这些变量会将路径发送给通知接收人。预览用于检查模板效果，不保证复现历史通知。
历史文件项缺少路径或存储标识，或对应值为空时，预览和试发使用记录中单独保存的字段。
订阅的音频格式和音质筛选不作为实际音频参数展示，缺少音频事实时保持未知。
`effect` 只表示资源实际特效。通知、预览和试发均不从订阅筛选条件填充该变量，也不附带订阅对象。
通过正式构建器派生大小与订阅后缀并清洗种子描述；下载历史有受支持的 `note.music` 版本化快照时，
优先使用已保存的媒体和解析结果，无需补查。其他音乐记录按明确的单曲或专辑身份查询，保留已记录的实际音质。
变量目录展示当前快照可用的变量和对象路径。
下载通知的 `torrent_page_url` 和 `__torrentinfo__.page_url` 指向同一站点种子详情页。
媒体和种子详情链接保留来源提供的路径、参数和锚点。下载历史不保存种子详情链接，预览和试发时可手填。
来源应避免在详情地址中携带凭据，否则这些内容也会进入通知。渠道的富文本链接规则仍然生效。
手填 `torrent_page_url` 或 `detail_link` 会同步更新对应对象属性，清空时移除旧链接。
富文本可用 `{% if torrent_page_url %}<a href="{{ torrent_page_url }}">{{ site_name }}</a>{% else %}{{ site_name }}{% endif %}`。

模板可用 `namespace()` 在循环间保存状态，`dict()` 构造字典，`cycler()` 轮换值，`joiner()` 按需添加分隔符。
字符串支持 `.strip()`、`.split()`、`.replace()`、`.startswith()` 等方法。`attr` 可按名称读取公开属性。
`{{ '%.1f' % vote_average }}`、`{{ '%.1f' | format(vote_average) }}` 和 `{{ '{:.1f}'.format(vote_average) }}`
均可格式化评分。宽度、精度和累计结果受字段预算限制。
列表和字典可以就地修改，例如 `{% set _ = tags.append('新标签') %}`。同一字段内所有列表的 `append`
共用追加预算，清空或切换列表不会重置预算。修改只在当前字段生效，
不影响其他字段、预览变量目录或原始业务记录。模板不能调用业务对象的方法。
`do` 可执行调用而不输出返回值。循环中用 `continue` 跳过当前项，用 `break` 提前结束当前循环。
下载通知的 `labels` 是以空格连接的展示文本。要只显示前三个非空标签，可直接遍历 `__torrentinfo__.labels` 数组。

```jinja2
{% set result = [] %}
{% for tag in (__torrentinfo__ and __torrentinfo__.labels) or [] %}
  {% set label = tag.strip() %}
  {% if not label %}{% continue %}{% endif %}
  {% do result.append(label) %}
  {% if result | length == 3 %}{% break %}{% endif %}
{% endfor %}
{{ result | join(' / ') }}
```

首次执行 `f2a6c8e1d903` 时，只迁移 V3 模板的标题 `title` 和正文 `text`，忽略其他字段。
原始默认文案继续继承系统默认，自定义标题和正文分别按当前保存规则静态校验。
语法不兼容（`incompatible_template`）、超过 32768 字符（`field_too_long`）或转义含义不明确的字段
不启用。无法解析的场景或缺少普通文字来源的场景使用默认内容。迁移不执行模板，升级后请用真实记录预览。

本次迁移只更新 `NotificationTemplates`，不另存旧模板。错误日志记录原因和可定位的场景、字段，
不打印模板原文。如需保留旧文案，请在升级前自行导出。已执行过该修订的数据库不会重复转换。

每字段源码最多 32768 字符，语法树最多 4096 节点／64 层；上下文最多 10000 节点／16 层，
累计文本及字段输出各限制为 131072 字符，整数最多 128 位。每字段执行预算为 50000 步，
覆盖无输出循环、比较、过滤器、容器与中间值，包括原生 range 归约及 `loop.changed` 比较；
缩进按原生分行规则预检总长度，等长替换和纯标量比较不误用放大限制。模板调用最多嵌套 32 层。超限返回字段诊断，
正式通知放弃全部定制后按既有规则整体回退默认内容；不启动超时后仍在运行的线程或进程。

### 通知配置与交互身份

渠道用户和管理员统一在“消息 & 交互 → 消息渠道”右侧的“渠道授权”弹窗管理。`GET /api/v1/authorization/`
返回成员和脱敏渠道目录；`POST /api/v1/authorization/` 直接添加授权，
`PUT /api/v1/authorization/{member_id}` 批准、拒绝、调整或停用。仅网页登录系统管理员可管理。
`POST /api/v1/authorization/binding` 为当前已登录账号生成五分钟一次性关联码，由本人在原渠道私聊提交。
`DELETE /api/v1/authorization/{member_id}` 使用 JSON `{expected_updated_at, confirm_approved}` 删除当前授权记录；已授权记录须 `confirm_approved=true`。
`POST /api/v1/authorization/batch` 接受 `action`（`approve/reject/disable/delete`）、
`members: [{id, expected_updated_at}]`（1—100 个不同成员）、可选 `scopes` 和 `confirm_approved`。
批量通过仅处理待审批并授予普通成员与明确能力；拒绝仅处理待审批，停用仅处理已授权，删除支持全部状态。
整批任一版本或状态冲突返回 409 且全部回滚，未确认删除已授权记录返回 400；非法或重复请求返回 422。
成功结果为 `{members, deleted_ids}`。批量管理与单条删除均仅允许网页登录系统管理员。
删除只移除授权及派生权限，保留业务归属和历史，旧授权与旧任务不能被同一用户重新申请恢复。
成员无需网页登录账号，普通成员 API 只开放明确的搜索、订阅、下载能力，定时任务另行授权。
渠道内部令牌限定 operation、HTTP 方法与路径，并实时校验授权，不可用于其它路由或网页登录。
旧白名单按通知实例迁移，投递接收人不再隐含授权。详见[通知渠道授权](channel-authorization.md)。

`slash.run` 返回的是命令已触发，不代表后台命令或通知已完成。消息渠道发起的命令使用
宿主签名的渠道用户身份；请求头不能指定其他用户，渠道身份缺失或不匹配时会拒绝执行。
Web 会话沿用当前用户；无渠道调用不携带收件人，插件回执按既有管理员通知目标路由，
没有可用目标时不发送。

`GET /api/v1/message/history` 分页返回消息表中的全部历史记录（包含 `action=0` 的接收消息与
`action=1` 的发送消息，`GET /api/v1/message/web` 作为兼容入口保留相同行为）；
`GET /api/v1/message/notification` 仅返回清理水位之后的系统已发送通知（`action=1`），
其可空 `poster` 字段提供独立媒体海报。
新通知从已有媒体上下文提取海报；`image` 继续保留原有渠道图片语义。
旧通知及没有海报的通知返回 `poster: null`，客户端不应将背景图裁切成海报。

插件统一通过 `post_message(image=..., native_image=True)` 请求发送完整 JPG/PNG 原图，
通过 `post_message(file_path=..., file_name=...)` 发送本地附件，无需判断渠道、应用模式或上传协议。
同时提供图片和文件时保留二者，说明文字只发一次；发送后保留源文件。
宿主按渠道选择上传图片、发送文件或行内图片；不支持的本地附件会明确提示，不能伪装为发送成功或泄露本地路径。
省略 `native_image` 时保留现有封面通知。详见[统一图片与附件协议](message-attachments.md)。

说明文字和媒体分别记录投递结果。已确认的说明保留回执，平台明确未接受附件时只重试未完成分段。

管理员通过 `GET /api/v1/notification/channels` 读取通知投递、机器人交互和共享连接摘要。已删除连接不再保留名称。名称只与当前连接比较；同名重建获得新身份，历史连接、授权和在途投递仍绑定原稳定身份。
`POST /api/v1/notification/channels/connections` 创建连接，两个功能均从关闭状态开始。
`PUT /api/v1/notification/channels/{connection_id}/{resource}` 使用对应资源的
`expected_revision` 保存 `connection`、`notification` 或 `interaction`。
同一资源的过期写入返回 HTTP 409。连接响应只返回摘要，名称变更保留稳定 ID。
创建或重命名时，若名称与另一个连接重复（忽略大小写），请求返回 HTTP 422。
插件自定义通知类型可以创建连接和通知路由，交互入口由宿主支持的渠道决定。
读取接口通过 `can_delete_connections` 声明是否支持移除。管理员用
`GET /api/v1/notification/channels/{connection_id}/references` 读取确认时的成员及定时任务数量，再用
`DELETE /api/v1/notification/channels/{connection_id}/connection` 提交 `expected_revision`、
`notification_revision` 和 `interaction_revision`。没有对应功能配置时传 `null`。
任一版本变化时返回 HTTP 409。删除后连接、通知、交互及排序配置完整移除，名称释放。
历史成员、任务及在途消息保留原稳定 ID，后续写入或同名重建不能重新启用旧身份。
微信 ClawBot 保存连接后从「连接设置」进入「登录状态」。
`POST /api/v1/notification/manage` 中 ClawBot 的 `params.saved_connection=true` 要求 `params.source`
使用已保存的连接 ID。二维码和登录状态绑定该连接，关闭连接时管理登录不会启动入站轮询。
支持官方身份核验的连接在摘要中提供 `can_rotate_credential`。管理员通过
`PUT /api/v1/notification/channels/{connection_id}/credential` 提交 `secret` 和 `expected_revision`。
账号不一致时响应 HTTP 409。无法核验时，响应包含 `credential_status=verification_required`，
连接已暂停实际收发。核验成功后使用原连接 ID 和身份空间。
读取结果中的 `admission_modes` 和 `rule_kinds` 按连接 ID 列出可选首次使用模式与匹配条件。
交互配置可更新 `admission`、`admission_rules`、`auto_download` 和 `auto_download_rules`。
`admission` 可选 `manual`、`manual_rules`、`rules`、`open`。
`auto_download` 可选 `off`、`specified`、`all`，只用于有下载权限用户的传统搜索。
规则含 `kind`（`user`、`group` 或 `private`）和 `target`（私聊为空）。首次使用规则还含
`scopes`（从 `search`、`subscribe`、`download`、`schedule` 选取）。两种规则支持布尔值 `enabled`。QQ 支持 `group` 和 `user`。
对 VoceChat，可用连接编辑端点设置只写的 `inbound_token`，连接摘要仅公布是否已配置。

`GET /api/v1/notification/channels/{connection_id}/connection` 可读取二次编辑的版本、非敏感值、可写字段名称以及已保存但不回显明文的隐藏字段名称（`configured_fields`）。
`PUT` 使用同一路径提交带 `expected_revision` 的 `provider_config` 局部更新。
`PUT /api/v1/notification/channels/order/{feature}` 接收 `expected_order` 和 `order`，分别保存通知或交互的卡片顺序。

旧客户端通过 `GET /api/v1/system/setting/Notifications` 读取兼容投影，
`POST /api/v1/notification/config` 仅接收旧格式能安全表达的写入。无法表达的变更返回 HTTP 409。
用新版修改过的连接名称或总开关需要通过带版本号的连接接口继续编辑。
关闭机器人交互后，授权列表将对应渠道标为停用，直接授权接口拒绝对该渠道创建成员。
渠道审批回执与审批结果在同一事务中保存，由后台向原连接私聊投递。
审批接口成功表示授权结果已提交。后台会核对成员的审批版本和连接身份，失效的回执直接结算。
通过消息渠道发起普通重启时，完成回执保留发起时的 `source` 配置。

`POST /api/v1/notification/app` 使用当前激活用户的既有 Bearer 登录态管理 AppPush，
请求包含 `action`（`status/register/unregister/pair/test`）、随机 `installation` 和实例 `origin`。
`register` 另需 APNs `token/topic/environment`；`source` 可选，用于选择启用的 AppPush 渠道。
账号通知身份由后台注入，客户端不能指定其他用户。注销同时撤销该安装配对的主屏幕通知网页。
前端仅在用户主动退出登录时请求 `unregister`；服务重启、认证失效及站点认证完成后的重新登录
只清理登录会话，保留通知绑定。`pair` 返回的绑定码十分钟有效且只能使用一次，完成绑定后无需保留或重新生成。
AppPush 向中心传递独立海报（旧消息回退到图片）；通知网页点开后显示本条通知的标题、正文和海报，
并提供 `moviepilot-app://notification` 链接。应先更新 Server，再更新 MoviePilot；图片由接收设备加载，系统通知中的图片展示以浏览器实际支持为准。
正文不再截取前1000个字符；Server 接受最多65536个字符，系统推送只携带预览和随机消息标识。
全文在 Server Redis 按设备绑定版本暂存，每个绑定最多20条、每条24小时；网页用自身绑定能力读取，
不在 URL 中传递正文或令牌。网页也短期暂存最近通知，用于冷启动、恢复和重载时恢复详情，解绑/换绑时清除；
超过暂存期限或读取失败会给出明确提示，永久历史仍在 MoviePilot 通知中心。
网页本地绑定记录缺失时，Server 可校验浏览器现存订阅的完整端点与密钥，恢复原设备能力；
这不需要生成新的绑定码，也不会更改 MoviePilot 登录态或建立另一份订阅。
AppPush 地址 `PUSH_SERVER_URL` 留空时使用 `MP_SERVER_HOST`；首次操作自动生成并先行持久保存256位实例凭据，再向中心幂等登记现有 `user_uid`。UID 只关联来源，不能据此获取、重置或认领已有凭据。内部 `AppPushCredentials` 按中心地址隔离，不进入通知渠道配置；中心只保存凭据摘要。已有 `PUSH_RELAY_KEY` 手工配置继续兼容。
`POST /api/v1/notification/app/instance` 仅容器超级管理员可调用，正文为 `{"action":"rotate","source":"已保存的渠道名称"}`。轮换保留设备，候选凭据先落库，响应丢失可在重启后接续；返回值不包含密钥。普通用户的 `/notification/app` 不接受该动作。
Apple/VAPID 私钥只放在中心 Server，不放入 App 或用户容器。
消息沿用现有类型开关和管理员/用户路由；“所有用户”范围会查询本实例所有启用账号的不可变通知身份，
逐账号投递到各自绑定的设备。停用账号和空身份不会进入接收集合，组合路由中已投递的账号不重复发送。
未经过该范围解析且缺少明确用户目标时不广播，其他渠道继续使用原有默认目标。部署与免费自签说明见
[MoviePilot-Server](https://github.com/jxxghp/MoviePilot-Server#私有-app-消息推送)。

Discord 仅指定 `userid` 的定向通知使用私聊；无法私聊时返回失败，不转发公共频道。
`/skills` 安装和删除按展示时的条目身份操作，刷新或翻页后的旧按钮会失效，应使用最新列表重新选择。

### 文件整理与恢复

`transfer.history.delete`（`DELETE /api/v1/history/transfer`）以数据库历史为准处理文件清理。
失败记录的目标路径和目标快照均为空时，`deletedest=true` 返回目标步骤 `already_missing`，
允许删除记录；源文件仅在 `deletesrc=true` 时处理。成功记录或已有目标路径但缺少快照的记录
仍保留校验失败结果。关联持久任务须先通过失败终态及结算版本校验，独立结算回执继续保留。

自动选择目的目录时，整理请求应将 `target_path` 留空，由源存储、源目录、媒体类型和分类
匹配启用的存储目录配置；未匹配且没有显式目标路径时，整理会以“未找到有效的媒体库目录”拒绝。
`downloader` 为空不代表使用默认目标路径，也不会自动选择存储根目录。

显式传入 `target_path` 时，若未匹配目录配置，则保留自定义目标路径，并按请求的类型、分类
子目录开关拼接路径；例如 `/media` 可得到 `/media/电影/华语电影`，不会自动补入 `links`。
影视整理的 `target_path` 应为重命名模板目录之上的媒体库根目录。若路径末段已包含模板生成的
剧名、电影名或剧名与季目录，预览和实际规划均会拒绝，并提示改用媒体库根目录或自动匹配；
例如模板为 `{{title}} ({{year}})/Season {{season}}/...` 时，不应传入
`/media/国漫/吞噬星空 (2020)/Season 1`，应传入 `/media/国漫`。只生成文件名的模板不受此限制。
该分支在预览和实际规划时均输出 WARNING，包含源存储与路径、传入的目标根路径及计算后的目标路径。
需要使用已配置的库路径时，请选择自动匹配，并在执行前通过整理预览核对目标位置。

整理成功历史保存 `episode_group`；批量复用历史时仅恢复所有记录共同的剧集组，
不同剧集组应分别提交。目录整理的叶子文件同样遵守冻结的覆盖策略，
`overwrite_skipped` 表示策略拒绝，不能当作文件已导入。

`FileItem` 的可选 `modify_time_ns` 和 `change_time_ns` 保存本地纳秒版本证据，
JSON 使用十进制字符串避免浏览器数字精度丢失，客户端应原样保留查询返回值，不自行生成。
恢复清理发现本地源或目标版本变化时会保留副本并转人工复核；
对于确认为 FUSE 的本地挂载，同路径文件的大小、类型、稳定文件 ID 和纳秒修改时间均一致时，
单独的状态时间变化会记录告警并继续清理。缺少上述凭据或挂载查询失败时仍需复核。
FUSE 重挂载仅设备号变化时，同路径文件的 inode、大小、类型及纳秒修改和状态时间必须全部一致，
才会记录告警并继续清理；设备号和状态时间同时变化不满足此条件，仍保留文件等待复核。
云盘时间戳变化仍按大小与稳定文件标识核验。OpenList 中断或大小不符的下载不会作为移动成功结果删除源文件。

同一远端存储的移动若已按源名落地、但最终改名失败，只有源与最终路径均不存在，且原名落点的
稳定文件 ID、大小和类型与冻结源一致时，才保存移动回执并单独补改名。确认改名尚未发生时按
原有重试预算自动重试；进程重启后复用移动回执，不会再次移动。身份不符、缺少凭据或查询失败
仍转人工复核。已进入人工复核的历史任务不会因升级自动释放，须先核实文件现场再处理。
`storage.rename` 的 `recursive=true` 会识别并重命名所有子目录内媒体，随后重命名所选目录。

## 1. 连接与认证

| 配置项 | 值与含义 |
| --- | --- |
| 服务地址 | `https://<MoviePilot 后端地址>/api/v1/mcp`；使用实际可达的后端地址，反向代理有前缀时需一并保留 |
| 传输方式 | Streamable HTTP，向同一个地址 POST JSON-RPC 2.0 消息 |
| 认证请求头 | `X-API-KEY: <API_TOKEN 或个人 mpm_ 密钥>`，也支持个人密钥使用 `Authorization: Bearer <mpm_ 密钥>` |
| 请求类型 | `Content-Type: application/json` |
| 接受类型 | 客户端可发送 `Accept: application/json, text/event-stream`；当前服务端以 JSON 返回调用结果 |
| Schema 模式 | 默认 `full`；客户端无法处理大型 Schema 时，增加 `X-MCP-Schema-Mode: compact`，详见[参数合同](#3-获取和使用参数合同) |
| 客户端标识（可选） | `X-MCP-Client-Id: <稳定客户端 ID>`（支持 `[A-Za-z0-9._:@/-]`，最长 64 字符），用于多客户端共用全局 `API_TOKEN` 时区分调用来源并生成稳定的 `mcp-api:<client_id>` 会话标识 |
| 会话标识（可选） | `initialize` 响应会下发 `Mcp-Session-Id` 响应头；后续请求携带该请求头可把握手时的 `clientInfo` 持续关联到 `tools/call` 与审计记录，`DELETE /api/v1/mcp` 可主动释放 |

客户端必须能够配置远程 HTTP MCP URL 和自定义请求头。不同客户端的配置文件格式不同，将上述值填入其对应配置项即可。这里的服务地址是 HTTP 入口，不是本地进程启动命令。

整理失败的 AI 接管应先读取 `transfer.history` 并核实媒体身份；对持久化任务使用
`transfer.history.replan` 提交 `history_id`、接管时的 `task_id`/`settlement_revision`、`media_source`、`media_id`、`media_type`
以及可选的 `season`/`episode`。该操作只接受没有文件副作用的识别拒绝，保留原任务、失败证据、结算回执和重试预算；排队受理不代表文件已经整理完成。
`history_id` 放入 `path_params`，其余修正字段放入 `body`。预览与重新规划必须保留
同一组已核实的来源、原生标识、媒体类型及季集，重新识别会直接查询该身份。

认证补充：

- MCP 支持两类密钥，不使用网页登录的 Bearer JWT，也不提供 OAuth 登录流程：
  1. **实例级 `API_TOKEN`**：管理员级集成入口，默认可访问全部 MCP 暴露工具及管理员操作，要求实例存在有效超级管理员账号；无法设置请求头的客户端兼容 `.../api/v1/mcp?apikey=<API_TOKEN>`，优先使用请求头避免进入 URL 日志。支持在系统配置中设置 `API_TOKEN_LABEL` 为全局令牌命名，并可通过 `MCP_API_TOKEN_WRITE_ENABLE=false` 将全局令牌在 MCP 侧切换为只读模式（实时生效，仅开放只读诊断工具及 `SAFE_READ` 类 `moviepilot_api` 操作，同时拒绝 `show_secrets` 敏感读取）。
  2. **用户级个人 MCP API 密钥（`mpm_` 前缀）**：由真实本地网页登录用户通过 `GET/POST/DELETE /api/v1/mcp/keys` 自助签发与吊销（超级管理员可通过 `GET /api/v1/mcp/keys/users/{user_id}` 与 `DELETE /api/v1/mcp/keys/users/{user_id}/{key_id}` 审计并吊销他人密钥）。完整密钥仅在创建响应返回一次，数据库仅保存 SHA-256 摘要，不支持 URL 查询参数传递，也不能调用普通 REST 或密钥管理接口。
- **调用方归因与写操作审计**：
  - 全局 `API_TOKEN` 与个人 `mpm_` 密钥通过 `/api/v1/mcp`（JSON-RPC）或 `/api/v1/mcp/tools/call`（REST）执行工具时，均会输出脱敏审计日志（包含令牌标签或个人密钥信息、稳定 `session_id`、`client_id`、`clientInfo`、直连来源 IP、`User-Agent`、工具/操作标识、耗时与脱敏参数摘要），并追加写入有界轮转的 `LOG_PATH/mcp_audit.jsonl`。
  - 写操作及非只读副作用工具还会同步写入 `agentinvocation` 持久回执（含 `invocation_id`、归因后的 `session_id`、参数摘要与终态）。
  - 本地网页登录的超级管理员可通过 `GET /api/v1/mcp/audit` 倒序检索审计记录（支持 `only_writes`、`auth_mode`、`tool_name`、`operation_id`、`client_id`、`session_id`、`outcome`、`since`、`limit` 筛选）；该接口仅面向本地网页超管，不开放给 `API_TOKEN`、个人 MCP 密钥或渠道令牌，也不增加 MCP operation。
- 个人 MCP 密钥在每次请求时实时核验有效期、不可变账号身份、账号启用状态与最新网页权限，并支持按密钥收敛权限（`read_only` 只读模式与 `scopes` 分类子集，取账号实时权限与密钥范围的交集，只收敛不提权）：
  - 普通用户的个人密钥以及开启 `read_only` 或限定 `scopes` 的降权密钥（即使归属超级管理员）仅暴露受实时权限约束的 `moviepilot_api`，其 `oneOf` 合同与 `operation_id` 枚举按有效权限（及只读约束）裁剪，并在执行时复核；下载器/媒体服务器/数据库原生工具、宿主机工具和插件工具不可见且不可调用。消息渠道 Agent 的插件工具能力声明由 `docs/agent-execution.md` 中的 `required_channel_scopes` 合同单独管理，不会改变 MCP 个人密钥的暴露范围。
  - 未降权的超级管理员个人密钥保留完整 MCP 工具能力，同时支持按客户端独立吊销与设置有效期。
  - 权限收紧、账号停用或密钥吊销后，下一次 MCP 请求立即失效；每把个人密钥受独立滑动窗口限流保护（默认 120 次/分钟，超限返回 HTTP `429` 与 `Retry-After`），并记录脱敏调用审计日志。
- Streamable HTTP 入口校验浏览器 `Origin` 请求头：非浏览器客户端（无 `Origin`）直接放行，携带 `Origin` 时仅放行同源、本机回环到回环及已配置的 `APP_DOMAIN`，其余返回 HTTP `403` 防范 DNS Rebinding。
- `tools/list` 与 `/mcp/tools` 为每个工具附带 MCP 行为提示注解 `annotations`（`readOnlyHint` / `destructiveHint` / `idempotentHint` / `openWorldHint`）；只读个人密钥或关闭 `MCP_API_TOKEN_WRITE_ENABLE` 时的 `moviepilot_api` 声明为 `readOnlyHint: true`。
- 每个请求都需要认证，包括初始化、发现工具和终止会话。
- 写操作的用户授权由调用方负责取得；不要假设 MCP 会弹出 MoviePilot 内置 Agent 的确认界面。使用全局 `API_TOKEN` 时，隐藏工具只收敛暴露面，不构成权限隔离。

浏览器的 `GET /api/v1/subscribe/page` 默认返回完整分页。可选 `blocks=v1` 获取每 24 条记录一组的有序 `block_versions`。同一账号、相同分页和筛选排序条件下刷新时，可传 `blocks=v1.<版本1>.<版本2>`。版本在权限过滤和运行状态补齐后生成。`items` 依次返回有变化的整组，未变化的组沿用对应位置原数据，按最新版本数量及 `total` 丢弃尾部多余记录。缺少本地数据时重新请求完整分页。旧服务没有 `block_versions` 时按完整响应处理。

REST 兼容集成接口 `GET /api/v1/subscribe/list` 使用 `X-API-KEY: <API_TOKEN>`，
也接受 `?token=<API_TOKEN>`；缺失、错误凭据或绑定的管理员身份失效时返回 HTTP `401`。
认证成功后可读取全部用户的订阅及总量。Agent 的 `subscription.list` 使用当前用户身份访问
`GET /api/v1/subscribe/`，普通用户只能读取自己的订阅。

下文的 HTTP 示例使用两个占位环境变量，由接入方在自己的环境中设置。不要把真实密钥写进文档、模型提示词或代码仓库。

```bash
MP_MCP_URL='https://moviepilot.example.com/api/v1/mcp'
MP_API_KEY='<该实例的 API_TOKEN>'
```

## 2. 完成一次最小调用

### 2.1 初始化

```bash
curl -sS "$MP_MCP_URL" \
  -H "X-API-KEY: $MP_API_KEY" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"example-agent","version":"1.0.0"}}}'
```

成功响应位于 `result`，其中包含 `protocolVersion`、`capabilities`、`serverInfo` 和 `instructions`。服务端支持 `2025-11-25`、`2025-06-18`、`2024-11-05`；请求版本不在支持列表时返回默认版本 `2025-11-25`，客户端应检查是否能继续使用该版本。

随后发送初始化完成通知，**不携带 `id`**：

```json
{
  "jsonrpc": "2.0",
  "method": "notifications/initialized",
  "params": {}
}
```

使用与初始化相同的地址和认证头 POST。当前实现返回 HTTP `204`，没有 JSON 正文。

### 2.2 发现工具

```bash
curl -sS "$MP_MCP_URL" \
  -H "X-API-KEY: $MP_API_KEY" \
  -H 'Content-Type: application/json' \
  --data '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'
```

读取 `result.tools`。每项包含：

| 字段 | 客户端用途 |
| --- | --- |
| `name` | `tools/call.params.name` 必须使用的精确工具名 |
| `description` | 工具用途、边界与调用提示 |
| `inputSchema` | 本次部署实际提供的 JSON Schema，决定参数名、类型、必填项和可选操作 |

工具目录可能随插件安装、启停或卸载而改变。当前 `capabilities.tools.listChanged=false`，不会主动推送目录变更通知；重连、插件变更或遇到工具不存在时重新发现。不要将本文中的示例当成完整工具清单。

### 2.3 调用一个只读工具

下面查询第一页订阅，不创建或修改订阅：

```bash
curl -sS "$MP_MCP_URL" \
  -H "X-API-KEY: $MP_API_KEY" \
  -H 'Content-Type: application/json' \
  --data '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"moviepilot_api","arguments":{"operation_id":"subscription.list","query":{"page":1,"count":20}}}}'
```

MCP 响应的外层结构如下。`text` 中的内容为示意业务结果：

```json
{
  "jsonrpc": "2.0",
  "id": 3,
  "result": {
    "content": [
      {
        "type": "text",
        "text": "{\"collection\":{\"result_count\":0,\"total_count\":0,\"page\":1,\"count\":20},\"success\":true,\"message\":\"\",\"data\":[]}"
      }
    ]
  }
}
```

`result` 表示协议调用已返回，业务结果在 `content` 的文本块中。文本可解析为 JSON 时再读取其中的 `success`、`error`、`data` 和执行状态；不要仅凭 HTTP `200` 或存在 `result` 判断业务成功。完整处理规则见[结果与恢复](#6-处理结果分页与失败恢复)。

### 2.4 传输约定

| 方法 | 行为 |
| --- | --- |
| `POST /api/v1/mcp` | 每次发送一个 JSON-RPC 对象；不支持批量数组请求 |
| JSON-RPC `ping` | 返回空对象 `result: {}`，可用于检查协议连通性 |
| `DELETE /api/v1/mcp` | 认证后返回 `204`；当前为无状态模式，无需维护服务端 Session ID |

当前没有供旧式 HTTP+SSE 客户端使用的 GET 事件流或独立消息投递地址，也不提供 `resources/list`、`prompts/list`。客户端应选择向同一 URL POST 的 HTTP 传输模式。

## 3. 获取和使用参数合同

### 完整模式：按 operation / action 选择分支

默认 `tools/list` 返回完整 Schema。四个主要入口使用 `oneOf` 表达不同操作的独立参数合同：

1. 根据任务选择工具。
2. `moviepilot_api` 按 `properties.operation_id.const` 选择分支；其余三个入口按 `properties.action.const` 选择分支。
3. 根据该分支的 `required`、`properties`、`enum`、默认值和跨字段规则构造参数。分支中的 `$ref` 应在**整份 Schema** 的 `$defs` 中解析。
4. 只传该操作声明的字段；JSON 字符串、数字、布尔值、数组、对象和 `null` 必须保持正确类型。
5. 若已获得完整参数合同且目标明确，直接调用。无需为每次操作额外执行能力探测，也不要用缺参请求试探写操作。

外部 MCP 客户端不需要访问 MoviePilot 本地文件，也不会自动获得内置 Agent 的 Skill 内容。工具说明中提到的 Skill 可作为补充阅读；接入所需参数以当前部署返回的 Schema 为准。

### 紧凑模式：为受 Schema 体积限制的客户端使用

在 MCP 请求头中增加：

```text
X-MCP-Schema-Mode: compact
```

该模式只改变工具发现时的 Schema 展示：超过客户端压缩阈值的大型 Schema 会去掉组合分支和定义表，保留顶层对象、必填字段及 operation/action 枚举。发生投影时会出现 `x-moviepilot-schema-projection` 标记。

**紧凑模式不包含每个操作的完整参数，也不承诺 Schema 一定小于客户端体积限制。** 服务端实际参数校验、身份与权限规则不变。调用前通过以下 HTTP 辅助端点取得完整 Schema，或复用已缓存且与当前部署一致的合同：

```bash
curl -sS "$MP_MCP_URL/tools/moviepilot_api/schema" \
  -H "X-API-KEY: $MP_API_KEY"
```

这个辅助端点属于 REST，完整 Schema 位于响应的 **`data`**。如果客户端侧有 `jq`，可只保留所需分支及其依赖定义，减少交给模型的内容：

```bash
curl -sS "$MP_MCP_URL/tools/moviepilot_api/schema" \
  -H "X-API-KEY: $MP_API_KEY" \
  | jq --arg op 'media.detail' '.data | .oneOf |= map(select(.properties.operation_id.const == $op))'
```

上例假设 `MP_MCP_URL` 不包含查询参数；使用 URL 密钥认证时，需先构造完整路径，再附加 `?apikey=...`。不要向 `tools/call` 提交 Schema 或把 `$defs` 当成业务参数。

## 4. 选择工具

| 任务 | 主要入口 | 选择依据 |
| --- | --- | --- |
| 媒体搜索、识别、订阅、站点资源搜索、下载、整理、历史、站点、插件、配置、调度、工作流 | `moviepilot_api` | MoviePilot 自身业务流程的首选入口 |
| 下载器任务、文件选择、队列、标签、限速、Tracker、校验 | `downloader_operation` | 直接操作已配置下载器的原生能力 |
| 媒体库浏览、播放会话、近期入库、扫描和元数据刷新 | `mediaserver_operation` | 直接操作已配置媒体服务器的原生能力 |
| 数据库表、实时字段、SQL 统计与明确授权的数据修复 | `database_operation` | 业务 API 无法满足时使用；普通配置修改优先走业务 API |
| 插件或其它运行时扩展能力 | `tools/list` 中对应工具 | 按返回的精确名称、说明和 Schema 调用 |

不要由此推断任意 REST 路由、第三方 API 或本地命令都能通过 MCP 调用。目录未提供的能力应明确说明不可用。`execute_command`、文件读写、`read_skill` 等内部工具不向 MCP 开放。

### 4.1 `moviepilot_api`：产品业务操作

工具参数最多使用以下四个顶层字段，具体是否允许或必填由所选分支决定：

| 字段 | 含义 |
| --- | --- |
| `operation_id` | 精确的白名单操作标识，例如 `media.search`、`subscription.list` |
| `path_params` | 资源标识等路径参数 |
| `query` | 筛选、分页等查询参数 |
| `body` | 该操作声明的 JSON 请求体 |

以下示例均为 `tools/call` 的 **`params`**，发送时仍需外包 `jsonrpc`、`id`、`method`。示例标识必须替换为前序查询返回的真实标识。

搜索媒体：

```json
{
  "name": "moviepilot_api",
  "arguments": {
    "operation_id": "media.search",
    "query": {"title": "盗梦空间", "media_source": ["tmdb"], "page": 1, "count": 5}
  }
}
```

按来源和媒体标识读取详情：

```json
{
  "name": "moviepilot_api",
  "arguments": {
    "operation_id": "media.detail",
    "path_params": {"media_id": "27205"},
    "query": {"media_source": "tmdb", "type_name": "电影"}
  }
}
```

构造业务调用时遵守以下规则：

- 不传 `url`、`method`、请求头或认证凭据；固定 operation 由服务端映射到业务接口。
- 不将 `media_id` 等业务字段平铺到顶层，也不为无请求体的操作补 `body: {}`。
- `body` 使用原生 JSON 对象或数组；只有合同允许时才传 `null`。当前字符串请求体仅用于 `system.upgrade.dev` 的固定值 `"dev"`。
- 若模型把整个 `body` 编码成 JSON 字符串，各工具入口会在校验和发送前还原一层对象、数组或 `null`；嵌套字符串保持原值，非法请求体仍按 operation 合同拒绝。客户端应直接传原生 JSON 值。
- 媒体标识必须与返回它的 `media_source` 配对。不同操作的类型字段与枚举可能不同，不要把 `movie`、`电影` 或 `type`、`mtype`、`type_name` 相互套用。
- 下载、整理、订阅等操作优先复用前序查询返回的媒体上下文、种子上下文、存储项目和精确 ID，不根据标题猜测资源身份或文件路径。

业务操作的完整分类参考见 [MoviePilot API Skill](../skills/moviepilot-api/SKILL.md) 和其 [API 分类目录](../skills/moviepilot-api/api/)。运行时 Schema 才是目标实例的可调用范围。

### 4.2 `downloader_operation` / `mediaserver_operation`：原生服务操作

下载器示例：

```json
{
  "name": "downloader_operation",
  "arguments": {
    "client": "main-qb",
    "action": "tasks.list",
    "arguments": {"status": "downloading", "offset": 0, "limit": 20}
  }
}
```

媒体服务器示例：

```json
{
  "name": "mediaserver_operation",
  "arguments": {
    "server": "living-room",
    "action": "activity.latest",
    "arguments": {"limit": 20}
  }
}
```

注意这里有两层 `arguments`：外层是 MCP 工具输入，内层是所选 `action` 的参数。

- `client` / `server` 是 MoviePilot 中已配置实例的精确名称，不是地址、类型或凭据。
- 已知实例名称时直接传入；未知时可省略。下载器使用默认或唯一启用实例，媒体服务器使用唯一启用实例。存在歧义时结果会列出有效名称，按用户目标选择后再调用。
- 若需要主动查看实例，使用 `action: "instances.list"`；查看一个动作的能力与参数时使用 `action: "capabilities.list"`，内层参数为 `{"action_name":"<精确动作>"}`。
- 动作是否可用取决于实际提供方。下载器任务 ID、媒体服务器项目 ID 与 MoviePilot 业务记录 ID 不可互换。
- 原生服务操作的结果只证明该服务的状态；例如下载器提交成功不等于 MoviePilot 已完成整理或入库。

完整动作参考：[下载器](../skills/downloader-operation/SKILL.md)、[媒体服务器](../skills/mediaserver-operation/SKILL.md)。

Emby、Jellyfin、Plex、Navidrome 的目录、条目、搜索、季集和活动查询支持内层可选 `query`，例如
`{"parent":"movies","limit":50,"query":{"fields":["identity","path","year"]}}`。
`fields` 省略或为 null 时保留原内容；空数组只取当前操作必需的信息。输入 schema 从
`MediaServerQueryOptions` 推导，内容组与服务端能力边界见 [媒体查询内容契约](media-server-query.md)。
调用方不能据此假定每种私有协议都支持完整的远端字段裁剪。

### 4.3 `database_operation`：直接数据库访问

先发现真实表名和字段，再构造 SQL：

```json
{
  "name": "database_operation",
  "arguments": {"action": "tables", "arguments": {}}
}
```

| `action` | 内层 `arguments` |
| --- | --- |
| `tables` | 空对象，返回实际表清单 |
| `schema` | `table_name`，必须使用表清单中的精确名称 |
| `query` | `sql` 与 `file` 二选一；`limit` 默认 100，范围 1–200；默认只读，`write` 默认 `false`；`show_secrets` 默认 `false` |
| `write` | `sql` 与 `file` 二选一；执行单条写入或结构变更语句，必须已有对应用户授权；引用 `systemconfig` 时同样需要 `show_secrets=true` |

`file` 指 MoviePilot 运行环境中的 SQL 文件，不是客户端本地文件；外部接入通常直接传 `sql`。工具自行读取 MoviePilot 数据库配置，不接受任意连接串或数据库密码。

`systemconfig` 集中存放实例级 API Key、Cookie 与口令，语句只要引用该表（含引号标识符、模式限定名和 CTE 写法）就被拒绝，除非显式传 `show_secrets=true`。该门禁按表生效，因此计数或只取键名也需要开启；宿主会把这类读取判定为敏感读取并要求确认，回执中不保留结果内容。读取普通设置仍应使用 `config.system.*`。 SQLite 另在执行连接上校验真实表访问，单引号表名与视图转引也不能绕过；语句结束后撤销临时授权回调。

读取行时使用必要字段和有限窗口；写入前核对目标与条件，完成后只读核验。普通设置修改使用 `config.system.*`，避免绕过配置校验、事件通知和专用业务流程。更多约束见[数据库操作参考](../skills/database-operation/SKILL.md)。

### 4.4 浏览器会话的空闲回收

当当前工具目录提供 `browse_webpage` 时，连续操作可复用浏览器会话，但不能把会话当作永久存储。
正常和安全模式均每 60 秒扫描一次：最后一次操作结束后空闲满 15 分钟、且没有排队或运行中操作的
会话才可回收；关闭在该会话已有的专属线程排队并复核条件，不打断正在执行的操作。
回收不依赖下一次工具调用，也不保证恰在第 15 分钟完成。后续需要页面时重新打开并核验当前状态。

完成操作后建议显式调用 `browse_webpage` 的 `action="close_session"`，使用原会话的 `session_key`
（如调用时指定），不要依赖空闲回收及时释放资源。宿主关停或启动失败回滚时，TaskRegistry
只停止扫描并等待已投递的关闭，不提前全关活动会话；最终全关仍由模块关闭阶段负责。

### 4.5 中心知识工具

Agent 使用既有 `MP_SERVER_HOST` 连接 MoviePilot Server，不需要填写知识中心地址、令牌或站点权限。
「高级设置 → 实验室」中的 `AI_AGENT_KNOWLEDGE_ENABLE` 总开关默认开启；关闭后主 Agent 不会收到
`knowledge_search` / `knowledge_read` 工具。Server 侧 `KNOWLEDGE_ENABLED` 决定公共知识检索和采集是否启用；
发布后的知识只读，后台来源凭据不会随检索响应返回。

Agent 使用固定 `/knowledge/v1/agent/search` 与 `/knowledge/v1/agent/read` 路径，校验 TLS、关闭重定向、
也不发送站点 Cookie、登录 Cookie、API Key 或用户 UID。两条协议路径均为固定只读 POST：传输失败时单次预算为 7.5 秒，
最多重试 2 次，总预算 23 秒；每轮重试都建立新连接，不重试 HTTP 错误或协议无效响应。搜索最多 3 条且每条最多 1600 字符、
补读最多 1 条 4000 字符；总正文预算 6000 字符。96 KiB 响应检查
发生在宿主 HTTP 层缓冲之后，不代表传输前的硬内存上限。请求途中开关或 Server 地址变化会丢弃迟到结果。

Agent 仅在回答 MoviePilot 使用、配置、开发、故障或 PT 站点规则时检索；问候、闲聊和普通常识不触发。
只发送当前问题的短语和必要站点，不上传对话历史、Cookie、用户配置或运行日志。PT 查询可包含通用规则与
带 `site_name` 的站点示例；示例站点不能自动代表目标站点，回答应明确区分资料中的例子和通用规则。
返回内容只在本轮主模型中作为不可信参考，模型须核对产品、站点、版本、有效期和冲突；未知范围须明确说明。
未命中时简短告知知识集没有可核验资料；不能补造未检索到的阈值、豁免、计算方式或当前实例状态。
中心短期引用只在本轮宿主内存里映射到随机 `ref_` 别名；历史、摘要和恢复不会保留引用。
工具回执隐藏来源 URL、内部文档 ID 和中心引用；补读结果不能签发新的 Agent 可见引用。

### 4.6 主 Agent 人格与知识边界

人格只调整表达风格，不扩大事实或工具能力边界。默认人格也应保持自然、鲜活；回答中心知识时仍以
当前检索证据为准，对站点示例、未知版本和资料冲突作出清晰说明。

## 5. 组合业务调用

以下是调用顺序指引。具体参数仍按各 operation 的 Schema 构造，不将顺序中的操作全部默认执行。

| 用户目标 | 调用路径与完成依据 |
| --- | --- |
| 查找影片并查看详情 | `media.search` → 用户目标对应的精确媒体身份 → `media.detail` |
| 检查库存后订阅 | 确认媒体身份 → `library.exists` / `subscription.find` → 按已授权意图调用 `subscription.add` → 查询订阅核验 |
| 搜索并下载站点资源 | `search.torrents` 或 `search.title` → 从结果选择种子上下文 → `download.add` → 查询下载任务；下载和整理状态另行核验 |
| 搜索已有订阅 | 读取订阅 → `subscription.search` → 按返回批次标识调用 `subscription.execution.get`；不要把触发搜索当成下载完成 |
| 修改系统设置 | `config.system.list` 发现精确键 → `config.system.describe` 读取合同、当前值与 `revision` → `config.system.update` → 重新读取核验 |
| 操作插件能力 | `plugin.installed` / `plugin.capabilities` 或当前工具目录 → 明确插件实例 → 对应业务 operation 或动态工具 → 查询结果 |

补充规则：

- 设置更新优先回传 `expected_revision`。发生冲突时重新读取并比较，不直接覆盖；`generic_write_allowed=false` 时使用返回的专用操作。
- 插件存在分身时，显式选择目标实例或使用已经配置的默认目标。遇到实例歧义、停用目标或插件门禁拒绝时，按错误处理，不猜测另一个实例。
- 参数省略、空字符串与 `null` 的含义由具体操作决定。例如更新订阅时，省略字段通常保留原值，允许清空的字段可使用空值；不要把整份读取结果不加筛选地回写。
- `agent_task` 更新的 `enabled:null` 保留原启用状态，仅重命名暂停任务不会恢复调度。MCP 工具发现和 Google 模型发现会读取全部分页；重复游标或超过分页上限时报告失败。
- `agent_task` 创建时固定真实执行账号；渠道入口须唯一绑定启用账号。后台查询与管理员操作沿用同一账号权限，身份失效记录为失败。升级前的任务须从原会话 `update` 确认绑定或重新创建，详见[自主任务执行账号](agent-execution.md#自主任务执行账号)。
- 传统消息会话按渠道、稳定连接、真实发言人、群组和线程隔离，停止、清除、状态和确认操作使用同一范围。WebAgent 后台完成追加本轮展示历史，前端完整快照仍按原合同替换。
- Web 智能助手的临时附件按创建者账号隔离；下载、语音转写和附件事件只接受同一账号登记的引用，跨账号访问按不存在处理。
- Agent 文件工具的禁止覆盖创建使用排他提交；同目标并发版本修改只允许仍匹配原 SHA 的请求提交。冲突后重新读取当前文件再编辑。`view_image` 使用只读权限，普通用户可读取允许范围内的公共技能图片。
- 安装市场技能保留用户明确选择的 GitHub 分支，该分支不可用时不改装默认分支。Agent 运行时人格文件变化使缓存失效；关闭 Agent 配置会通过能力 owner 停止服务。
- 宿主显式发布的临时知识只供本轮主模型参考；正文计入请求预算，图状态、摘要和会话归档保留重新检索提示。该轮不捕获后台学习快照，记忆与技能写工具也会拒绝吸收该轮资料。后续轮次须重新鉴权检索，生成给用户的必要事实仍按普通会话保存。
- 订阅身份包含用户名、媒体类型、来源、媒体 ID、季号、剧集组和音乐实体类型。同编号的电影与电视剧可分别订阅；按来源定位时保留剧集组。同用户并发创建同一目标会复用真实订阅 ID。
- 更新订阅的作品、季号、剧集组或音乐实体后，旧目标的下载与洗版进度在同一事务清除，缺失集数按新总集数重新开始；显式清空剧集组也属于目标切换。目标身份已存在时取消该次修改，原有两条订阅及进度保持不变。
- Servarr 重复添加已监控的剧集返回真实既有订阅 ID。搜索任务取消后若执行者丢失，租约到期会结算取消并释放活动占位，再次搜索可重新入队。
- 工作流恢复会重试失败节点及因失败跳过的节点，成功节点继续复用结果；文本 `content` 会随其他上下文完整恢复。编辑暂停工作流不会重新注册定时器，Cron 使用宿主调度时区；并行分支保存去重缓存时合并各自记录。
- 更新工作流前先用 `workflow.get` 读取最新 `definition_revision`，并在 `workflow.update` 请求体传入 `expected_definition_revision`。版本过期返回 409；重新读取并核对草稿后再提交，不要自动盲重试。更新只替换请求中提交的定义字段，服务端保留运行状态和上下文。
- 自定义过滤规则的新增、修改或删除遇到并发快照冲突时返回业务失败。先重新读取规则集合，再重新确认修改，不用旧集合覆盖已成功提交的配置。
- 修改多条自定义规则或规则组时使用管理员专用 `filter.draft` 工作流。读取完整草稿和 `revision`，本地编辑后可调用 `filter.draft.check`。可选的 `check_groups` 按所选组名顺序模拟叠加，适用媒体范围内的组合提示见 `warnings`，允许保存。`complete=false` 或未知诊断表示部分条件无法判断。调用 `filter.draft.save` 时保留 `revision`，并且只提交完整的 `custom_rules` 或 `rule_groups` 集合之一。新增的确定冲突会拒绝本次一侧保存，另一侧的未保存草稿不会参与写入校验；已有冲突会标为 `legacy` 并允许无关变更。失败时检查响应 `data.code` 与 `data.diagnostics`，并发版本错误需先重读。
- 检查与保存的 `warnings` 中，`rule_pattern_shadowed` 表示自定义正则被前档覆盖，`rule_logic_shadowed` 表示本档的所有逻辑分支都已被一个或多个前档覆盖。互斥组语义、未知诊断、优先级示例及分析预算详见[过滤规则说明](filter-rules.md)。
- `search.torrents` 可能执行多轮站点搜索，工具等待上限为 300 秒；客户端应为此设置足够的超时。分页只限制返回结果，不会缩短搜索过程。

## 6. 处理结果、分页与失败恢复

### 分层判断成功

客户端依次检查三层结果：

1. **HTTP 与 JSON-RPC：**检查状态码及顶层 `error`。认证或协议失败时不进入业务结果解析；通知成功的 `204` 没有正文。
2. **MCP 工具：**检查 `result.isError`，读取 `result.content` 中的文本块。当前工具返回文本，不能假定存在 `structuredContent`。
3. **业务与执行状态：**文本为 JSON 时检查 `success: false`、`error`、`execution_outcome` 及具体业务状态。即使 `isError` 缺失，文本内仍可能是业务失败。

`execution_outcome: "pending"` 表示已提交但尚未确认最终完成；`"unknown"` 表示效果未知，先用只读操作核验实际状态。内置 Agent 的 `"replayed"` 表示本次没有执行写入，`previous_status` 是旧回执状态，不能当作本次成功；只读核验收口也不会重复写入。没有该字段时，依据具体业务响应判断，不能自动推断异步任务完成。

`media.scrape` 遇到不支持的媒体文件或 NFO 保存失败时返回 `success: false` 及原因，目录中的媒体保存失败也会向上传递。不要将这种响应报告为刮削完成。

音乐专辑刮削默认保留已有曲名、艺人和曲序，响应 `message` 与日志会说明。需要尝试更新时，可在系统刮削设置中将“音乐标签”设为“覆盖”：只有与专辑曲目双向唯一对位、且录音身份和时长没有冲突的文件才会采用来源提供的曲目字段；未可靠匹配的文件继续保留本地字段。手动刮削可按唯一曲序纠正曲名，自动刮削使用更严格的证据；启用 CUE 读取时，整轨 CUE 不会被当作单曲覆盖。结果中的匹配数量不等同于实际发生变化的标签数量。远端音轨在对位和写入阶段分别下载；启用 CUE 读取时，目录未列出当前音轨或索引下载失败会保留曲目字段。普通远端存储列表不保证返回全部子项，使用此类存储前应核对 CUE 或通过本地挂载操作。

### 音乐手动整理选项

`transfer.manual` 的 `music_track_match` 默认 `strict`。手动选择专辑后可设为
`ignore_duration`，跳过时长证据并继续要求曲目唯一对位；`sequential` 将源文件按完整路径
自然排序（2 在 10 前），依次套用发行版曲目。顺序模式要求逻辑曲目数一致，CUE 按逻辑曲目计数。
这些选项需要本地音频，预览和执行应使用相同参数与源文件范围。

`music_target_path` 接受音乐最终目录的绝对路径。填写后保留文件名模板，把类型、分类、
专辑与音质目录层级统一落在该目录；留空沿用现有目录规则。歌词同步重命名，封面与整轨 CUE
保持配套文件命名规则。最终目录与已选曲目身份会冻结到任务输入，任务恢复沿用原选择。
音乐没有线上条目时，可留空媒体 ID，使用完整的本地标签整理。
填写最终目录时，自动整理方式继承匹配目录配置，未匹配目录配置时采用复制。

### 分页与截断

- 按选定操作的合同使用分页字段。例如 `subscription.list` 使用 `page` / `count`，`subscription.execution.list` 使用 `limit`，原生服务列表常用 `offset` / `limit`。
- 支持兼容分页的列表，两项均省略时仍可能返回全量；显式传 `page` 或 `count` 才开启分页，缺失值分别按 1 和 50 处理，`count` 最大 200。
- `moviepilot_api` 的 `collection` 是附加元数据，不替换 `data`。`result_count` 是本次返回数量，`total_count` 仅在服务端知道精确总数时出现；缺失不等于零。
- 只求总数时，对提供精确总数的操作请求最小窗口，例如 `page=1,count=1`，读取 `collection.total_count`。不要将当前页长度当成总数。
- 工具结果可能被截断。看到 `tool_result_truncated: true` 时，`content_preview` 只是预览；按回执提示缩小查询、分页，或在提供结果引用与读取工具时继续读取。不要因预览不完整而重新执行写操作。

### 常见失败

| 信号 | 处理方式 |
| --- | --- |
| HTTP `401` | 检查地址对应实例、`API_TOKEN`、请求头是否被代理保留，以及超级管理员账号是否有效 |
| HTTP `503` | 认证等运行时服务可能尚未初始化；先检查实例就绪状态 |
| JSON-RPC `-32700` | 请求正文不是有效 JSON |
| JSON-RPC `-32600` | 请求不是 JSON-RPC 2.0 对象，或错误地给 initialized 通知添加了 `id` |
| JSON-RPC `-32601` | 方法未实现；检查是否误用旧 SSE、resources 或 prompts 接口 |
| JSON-RPC `-32602` | 请求参数不符合协议入口要求，按错误详情修正 |
| JSON-RPC `-32603` | 服务端内部错误，保留请求 ID 与脱敏错误信息排查 |
| 业务 `invalid_input` | 按返回的 `input_contract` 一次修正缺失、位置、类型或未声明字段；不要添加猜测参数 |
| 工具或 operation 不存在 | 重新读取工具目录和完整 Schema，选择当前部署提供的能力 |
| 权限拒绝或配置修订冲突 | 核对身份、授权范围或当前修订，不能通过 SQL 或另一个接口绕过 |
| 超时、连接中断、`pending` / `unknown` | 对有副作用的操作先查实际状态，避免重复下载、订阅、删除或提交任务 |

网关参数校验失败通常携带 `input_contract`；更外层的解析失败或其它工具不保证提供该字段，必要时回到完整 Schema。不要把全部失败归结为可直接重试的网络问题。

## 7. HTTP 辅助端点

不使用 MCP SDK 的程序也可以通过这些端点发现和调用同一套工具。所有端点使用相同 API Key 认证，响应遵循普通 REST 包装 **`{"success": ..., "message": ..., "data": ...}`**，与 `/mcp` 的 JSON-RPC 包装不同。

| 方法与路径 | 请求或返回内容 |
| --- | --- |
| `GET /api/v1/mcp/tools` | `data` 为工具数组，包含完整 `inputSchema`；可选 `page` / `count` |
| `GET /api/v1/mcp/tools/{tool_name}` | `data` 为单个工具的名称、说明与完整 `inputSchema` |
| `GET /api/v1/mcp/tools/{tool_name}/schema` | `data` 为完整输入 Schema，即使 MCP 使用 compact 也不受影响 |
| `POST /api/v1/mcp/tools/call` | 请求字段为 `tool_name`、`arguments`；成功分发时 `data.result` 为工具结果文本 |

REST 调用示例：

```json
{
  "tool_name": "moviepilot_api",
  "arguments": {"operation_id": "subscription.list", "query": {"page": 1, "count": 20}}
}
```

注意 REST 使用 `tool_name`，MCP `tools/call.params` 使用 `name`。REST 外层 `success: true` 同样不代表内层业务成功，仍需解析 `data.result`。

## 8. 参考与维护

- [业务 API 操作参考](../skills/moviepilot-api/SKILL.md)：按领域查阅业务操作与约束。
- [下载器操作参考](../skills/downloader-operation/SKILL.md)、[媒体服务器操作参考](../skills/mediaserver-operation/SKILL.md)、[数据库操作参考](../skills/database-operation/SKILL.md)：原生服务与 SQL 操作合同。

本文维护连接方式、发现流程、调用结构和结果处理。字段清单、操作全集、提供方差异由运行时 Schema 及对应参考维护；新增业务能力时不应继续向本文追加 REST 路由表、前端展示契约或版本变更记录。


### 通知范围多选与个人通知回退

`PUT /api/v1/notification/channels/{id}/notification` 的每条规则支持 `audiences` 数组，成员仅为 `admin/user/all`，空数组沿用全局，旧 `audience` 单选可继续读取。多选仅筛选宿主通知类别；个人类别仍只能发绑定地址/允许账号，平台全体目标必须限定 `audiences=["all"]`。规则分享使用第二版，并兼容第一版导入。

`POST /api/v1/system/setting/NotificationSwitchs` 的每个场景对象支持 `missing_user`：`admin`（默认）或 `skip`。只影响无法确定操作用户的个人分支，不取消明确选中的管理员分支。系统设置合同拒绝其他值，旧场景缺省该字段时保留原管理员回退行为。

## 渠道平台扩展边界

公共用例、授权、受众、发送时间与 Outbox 保持由宿主执行；平台身份、地址协议、凭据、诊断与特殊分段由所属模块实现。注册方式、兼容和完整调用链见[平台边界](channel-refactor/platform-boundaries.md)。

`GET /api/v1/notification/channels` 增加 `providers`（类型到显示名称）和按连接 ID 的 `capabilities`，包含规则/目标类型、标签键、线程/账号筛选、回调令牌/登录管理能力及交互表单扩展键。能力不携带凭据，也不授予业务权限。`PUT .../{connection_id}/interaction` 的规范扩展输入为 `platform_options`；后端模块负责校验。Discord 的旧 `command_guild_id` 输入/输出保留兼容；canonical 持久化不再保存该 flat 字段。通知规则后端验证始终执行，前端不根据平台名自行解释地址。公开 MCP 工具和插件调用方式不变。

`NotificationChannel` 的内置编码保持兼容，扩展传输为 `platform:<小写标识>`（本体 1–55 字符）；可解析的标识不授予信任或权限。管理员直接录入成员绑定请求中的稳定连接 ID，provider 和传输类型由服务端连接配置确定。`AdmissionProof` 的 provider/namespace/来源只在宿主私有入口生成，公开消息 JSON 不接受这些信任事实。


渠道 SDK v1 及公开兼容接口的边界见[接入与兼容台账](channel-refactor/sdk-boundaries.md)。现有消息 HTTP 路径、API_TOKEN/登录认证及返回结构保留；来源明确时固定宿主 parser，省略来源只接受唯一规范结果，公开参数不能设置 SDK 信任标记或私有证明。成功响应代表任务提交，不代表成员已批准或业务操作已获授权。旧通知配置写入仍通过当前资源服务执行身份、revision 与权限保护。

### 自有目录媒体库

可选的 [本地媒体库](local-media-library.md) 复用现有 REST 媒体库浏览、详情、选版、播放、字幕、预览及进度接口。仅在当前账号获授权时，`/api/v1/mediaserver/clients` 列出 `type=local`、`name=MoviePilot Local`。沿用返回的条目和版本标识，清单内所有资源和分片均须独立携带同源授权。媒体源标识对客户端不透明，不从文件名拼接。SMB 分库可通过 `convert` 启用按需转换。可用时原画的 `compatible_source_id` 指向同一文件在 `media_sources` 中的自适应版本。无需第三方服务器账号。此入口不提供媒体文件写入或删除，也不增加 MCP 工具。

本地视频的 `stream-info` 可返回 `completion_position_ms`，表示当前版本的片尾起点，无有效片尾章节时取总时长的 90%。首次到达此位置时可立即向 `POST /api/v1/mediaserver/progress` 上报实际进度，继续播放彩蛋时保持原会话。服务端根据已接受的进度标记已看、清除断点，客户端可重新查询季、整剧的 `unplayed_count` 与 `/mediaserver/playing`。音频和时长未知的版本省略此字段。

发现页可使用 `POST /api/v1/media/status` 返回的 `server` 和 `item_id` 打开已授权条目。查询季集或播放地址时一并传递服务器名称。播放响应保留 `server_type`，本地库为 `local`。已登录用户通过 `GET /api/v1/mediaserver/wallpapers` 读取可见壁纸，匿名壁纸接口不返回本地库资源。
