# Search APIs

Title and torrent search result discovery and recommendation search.

## Operations

### `search.recommend`
`POST /api/v1/search/recommend`; policy effect: `external_side_effect`.
Purpose: 使用已配置推荐模型对种子搜索结果排序或推荐。
Identity scope: `bound_user`; required role: `user`.
- `path_params`: none
- `query`: none
- `body`: `check_only` (boolean; default `False`): 仅检查状态，不启动新任务; `filtered_indices` (array<integer>|null): 筛选后的索引列表; `force` (boolean; default `False`): 强制重新推荐，清除旧结果

### `search.results`
`GET /api/v1/search/last/context`; policy effect: `safe_read`.
Purpose: 读取最近一次种子搜索的上下文和结果集。
Identity scope: `bound_user`; required role: `user`.
- `path_params`: none
- `query`: none
- `body`: none
- `params` and `results` are saved together for the authenticated user. Legacy global caches are not restored; search again after upgrading.
- Optional Web `manual_paging=true` diagnostics use `scope=page` for the current page. `searched_sites` records attempted requests and outcomes; `stage_counts` and `rejection_reasons` record observed filtering. Skipped rule groups do not increase the resource rejection count.
- Ordinary searches and legacy streams save `diagnostics=null`, including empty results. Errors and cancellation preserve the previous complete snapshot.

### `search.title`
`GET /api/v1/search/title`; policy effect: `external_side_effect`.
Purpose: 直接按自由文本标题和可选媒体条件搜索种子站点。
Identity scope: `bound_user`; required role: `user`.
- `response`: `data` remains a list and `collection.result_count` reports the returned items. `collection.total_count` is omitted because this endpoint or its upstream source does not expose a total.
- `path_params`: none
- `query`: `keyword` (string|null): 发现设置或筛选存储项目时使用的不区分大小写子串。; `mtype` (string(movie,tv,music)|null): 操作要求的媒体类型或订阅历史分类。 Agent-facing values: movie,tv,music. Use this exact field name in its documented bucket.; `page` (integer|null; default `0`): 从 1 开始的结果页码。; `sites` (string|null): 搜索或订阅范围包含的精确站点标识。
- `body`: none

### `search.torrents`
`GET /api/v1/search/media/{media_id}`; policy effect: `safe_read`.
Purpose: 按规范媒体身份搜索种子站点。
Identity scope: `bound_user`; required role: `user`.
- `response`: `data` remains a list; omitting both `page` and `count` keeps the complete legacy result. `collection.result_count` reports the returned items and `collection.total_count` reports the exact pre-pagination total. For counts or summaries, send `page=1,count=1`, read `collection.total_count`, and do not fall back to a database query because the item preview was truncated.
- `execution`: Searches may run multiple title/alias rounds across configured sites. The inner Agent API request may wait up to 290 seconds and the Agent tool call is capped at 300 seconds, leaving 10 seconds for timeout handling and returning the result; the V3 MCP wrapper uses its existing configured timeout (600 seconds by default). `page` / `count` paginate the completed result and do not shorten site-search execution; do not issue a duplicate call while one is pending.
- `path_params`: `media_id*` (string): 来源原生媒体标识，始终与搜索返回的精确 media_source 配对。
- `query`: `area` (string|null; default `title`): 种子搜索流程使用的可选地区条件。; `count` (integer|null): 旧版完整列表接口的可选每页条数；提供 page 或 count 即启用分页，此时省略 count 使用 50 条。; `include_candidates` (boolean; default `False`): 是否包含待人工复核的未确认音乐资源和相关专辑，默认 false；候选没有目标媒体身份，不能自动下载。; `media_source*` (MediaSource): 元数据来源标识，保留与 media_id 一同返回的精确值。; `mtype` (string(movie,tv,music)|null): 操作要求的媒体类型或订阅历史分类。 Agent-facing values: movie,tv,music. Use this exact field name in its documented bucket.; `music_type` (string|null): 音乐身份层级：按操作支持范围选择 recording、album 或 artist。; `page` (integer|null): 旧版完整列表接口的可选页码，从 1 开始；同时省略 page 和 count 时保留原有完整结果。; `season` (string|null): 媒体、搜索、订阅或整理操作使用的季号。; `sites` (string|null): 搜索或订阅范围包含的精确站点标识。
- `body`: none
- **Agent note:** `media_id` is a **path** parameter and MUST be nested under `path_params`. Never flatten it to the top level or place it inside `query`, otherwise the gateway rejects with `invalid_input`. The same rule applies to every `*`-marked path parameter across this document set (`media_type`, `site_id`, …).

#### Candidate Selection and Empty-Result Retries

With `include_candidates=true`, manually reviewable music candidates also include resources rejected by automatic identity matching. `match_status` is `candidate`, `match_reason` retains the rejection reason (for example `title_mismatch`), and `media_info` is null. Do not treat them as confirmed matches or download them automatically; existing search filters still apply.

- When `media.search` returns multiple candidates, select based on **title matching the user's request AND `type` (movie/series) matching**; do not mechanically pick the first or an arbitrary candidate without comparison. If the first candidate happens to exactly match and its type is correct, you may use it directly; when several are close, prefer the higher-ranked / more popular one.
- `search.torrents` must be called with `media_source` + `media_id`, and both must come from the **same** recognition result — do not mix `source`/`id` from different candidates.
- Do not repeat an unchanged empty or failed search without new evidence. On failure, inspect and report the error; an unavailable source does not prove there are no resources.
- After a successful empty search, try another credible title/type/year match or `search.title` with the original title keywords, preserving the user's site and media constraints. Report the actual search scope and outcome without claiming exhaustive coverage.

## Body Models

This category document is self-contained: the shared models below are included so the Agent does not need a second Skill document before calling the API.

### `Action-Input`
工作流中的一个可执行动作节点。
- `branch_policy` (string|null): 多出边分支策略
- `concurrency_key` (string|null): 并发互斥键
- `data` (object|null): 参数
- `description` (string|null): 动作描述
- `fail_policy` (string|null): 动作失败后的工作流处理策略
- `id` (string|null): 动作ID
- `inputs` (array<string>|null): 动作输入声明
- `join_policy` (string|null): 多上游节点汇合策略
- `name` (string|null): 动作名称
- `outputs` (object|null): 动作输出声明
- `position` (ActionPosition-Input|null): 位置
- `retry` (ActionRetry-Input|null): 动作重试策略
- `timeout` (integer|null): 动作执行超时时间（秒）
- `type` (string|null): 动作类型 (类名)

### `ActionFlow-Input`
工作流动作节点间的一条有向连接。
- `animated` (boolean|null; default `True`): 是否动画流程
- `branch_policy` (string|null): 源节点分支策略
- `condition` (string|null): 流转条件表达式
- `data` (object|null): 流程扩展配置
- `id` (string|null): 流程ID
- `join_policy` (string|null): 目标节点汇合策略
- `source` (string|null): 源动作
- `target` (string|null): 目标动作

### `ActionPosition-Input`
工作流编辑器中的动作节点坐标，保留未知 JSON 扩展字段。
- `x` (number; default `0`): 工作流画布横坐标
- `y` (number; default `0`): 工作流画布纵坐标

### `ActionRetry-Input`
工作流动作的重试限制与时间设置，保留未知 JSON 扩展字段。
- `backoff` (number; default `1`; minimum `1.0`): 每次重试的等待时间增长倍数
- `interval` (number; default `0`; minimum `0.0`): 首次重试的等待时间，单位为秒
- `max_attempts` (integer; default `1`; minimum `1.0`): 最大执行次数，包含首次执行

### `ClassificationCategory`
包含媒体库路径和默认标签的稳定媒体分类定义。
- `enabled` (boolean; default `True`): 分类是否启用
- `id*` (string): 稳定分类 ID
- `labels` (array<string>): 分类默认附加标签
- `media_type*` (string): 分类适用的媒体类型
- `name*` (string): 分类显示名称
- `path` (array<string>): 相对于媒体类型根目录的路径段

### `ClassificationCondition`
自动媒体分类规则中的一个叶子条件。
- `field*` (string): 字段目录中的稳定字段 ID
- `operator*` (string(equals,not_equals,in,not_in,contains,starts_with,ends_with,gt,gte,lt,lte,between,contains_any,contains_all,contains_none,is_true,is_false,exists,not_exists)): 字段条件操作符
- `value` (string|integer|number|boolean|array<string|integer|number|boolean|null>|null): 条件期望值；存在性操作符可不提供

### `ClassificationConditionGroup-Input`
递归的 all、any 或 not 条件组。
- `all` (array<ClassificationCondition|ClassificationConditionGroup-Input>|null): 必须全部匹配的子节点
- `any` (array<ClassificationCondition|ClassificationConditionGroup-Input>|null): 至少一个匹配的子节点
- `not` (ClassificationCondition|ClassificationConditionGroup-Input|null): 需要取反的单个子节点

### `ClassificationFacts`
自动分类策略求值的规范化媒体事实。
- `extensions` (object): 按数据源命名空间隔离的插件扩展事实
- `field_sources` (object): 跨来源补充事实到实际 provider 的映射
- `identity*` (ClassificationIdentityFacts): 分类事实使用的稳定来源原生媒体身份。
- `media*` (ClassificationMediaFacts): 分类预览使用的媒体元数据输入。
- `music` (ClassificationMusicFacts|null): 音乐专用事实

### `ClassificationFactsPreviewInput`
直接提供给分类预览的规范化事实。
- `facts*` (ClassificationFacts): 分类预览时求值的规范化媒体事实。
- `kind` (string=facts; default `facts`): 预览输入类型

### `ClassificationIdentityFacts`
分类求值使用的稳定来源原生身份。
- `media_id*` (string): 当前数据源原生媒体 ID
- `media_source*` (string): 当前主身份数据源

### `ClassificationMediaFacts`
分类规则使用的规范化电影、电视剧或共用媒体事实。
- `adult` (boolean|null): 是否为成人内容
- `companies` (array<string>|null): 出品公司或工作室名称
- `content_rating` (string|null): 内容分级
- `countries` (array<string>|null): 标准国家或地区代码
- `genre_keys` (array<string>|null): MoviePilot 规范化类型键
- `genre_names` (array<string>|null): 数据源提供的类型名称
- `keywords` (array<string>|null): 数据源提供的影视关键词或标签
- `language` (string|null): 标准语言代码
- `networks` (array<string>|null): 电视台或播出平台名称
- `runtime` (integer|null): 影视时长，单位为分钟
- `title` (string|null): 标准媒体标题
- `type*` (string): 标准媒体类型
- `year` (integer|null): 标准发行或首播年份

### `ClassificationMediaPreviewInput`
提供给分类预览的选定媒体搜索结果。
- `kind` (string=media; default `media`): 预览输入类型
- `media*` (object): 从媒体搜索结果选择的媒体信息

### `ClassificationMusicFacts`
自动分类规则使用的音乐专用事实。
- `album_type` (string|null): 专辑主类型
- `artist_country` (string|null): 艺术家国家或地区
- `artists` (array<string>|null): 艺术家名称
- `entity_type` (string|null): 音乐实体类型
- `genres` (array<string>|null): 标准化音乐流派
- `release_status` (string|null): 发行状态
- `secondary_types` (array<string>|null): 专辑副类型
- `tags` (array<string>|null): 数据源音乐标签

### `ClassificationPolicy-Input`
完整且带版本的自动媒体分类策略。
- `categories` (array<ClassificationCategory>): 稳定分类定义列表
- `enrichment_mode` (string(primary_only,enrich_missing); default `primary_only`): 缺失标准事实的跨来源补充模式
- `fallbacks` (object): 各媒体类型的兜底分类 ID
- `field_aliases` (object): 字段值别名到规范值的映射
- `mode` (string=first_match; default `first_match`): 主分类规则求值模式
- `revision` (integer; default `0`; minimum `0.0`): 已发布策略修订号
- `rules` (array<ClassificationRule-Input>): 全局有序规则列表
- `schema_version` (integer=2; default `2`): 分类策略结构版本
- `updated_at` (string|null): 策略最后发布时间

### `ClassificationRule-Input`
一条有序自动媒体分类规则。
- `enabled` (boolean; default `True`): 规则是否启用
- `id*` (string): 稳定规则 ID
- `kind*` (string(category,label)): 规则输出类型
- `media_types` (array<string>): 规则适用的媒体类型
- `name*` (string): 规则显示名称
- `priority` (integer; default `0`): 服务端保存后的规则顺序投影
- `sources` (array<string>): 规则适用的数据源；空列表表示全部来源
- `target` (ClassificationTarget): 分类规则输出，包含分类标识及可选标签。
- `when*` (ClassificationCondition|ClassificationConditionGroup-Input): 规则的递归条件树

### `ClassificationTarget`
包含可选分类标识和附加标签的规则输出。
- `category_id` (string|null): 目标分类 ID
- `labels` (array<string>): 规则命中后附加的标签

### `CustomRuleDraft`
一条自定义规则；original_id 用于识别更新或删除前的原始记录。
- `conflict_groups` (array<string>; maximum items `32`): 可选互斥组；同一正向 AND 块不能选择同组的多个规则，最多 32 组，空列表按未设置处理
- `exclude` (string|null): 排除正则；超过 4096 个字符时静态分析返回未知
- `id` (string|null): 最终规则标识，仅含大小写英文字母和数字
- `include` (string|null): 包含正则；超过 4096 个字符时静态分析返回未知
- `name` (string|null): 规则显示名称
- `original_id` (string|null): 读取时的原规则标识；新增规则省略
- `publish_time` (string|null): 距离发布经过的分钟数；单值为最小等待时间，区间表示允许的时间范围
- `seeders` (string|null): 最少做种人数或含边界的人数范围；支持非负整数和 a-b 格式，空值不限制
- `size_range` (string|null): 单集平均文件大小，单位为 MiB；单个数值表示含边界的下限，a-b、>a、<a 均包含边界，空值不限制

### `FileItem-Input`
已配置存储提供方返回的一个文件或目录。
- `basename` (string|null): 不含扩展名的文件基本名称
- `change_time_ns` (integer|null): 本地状态变化时间的 Unix 纳秒值，JSON 使用十进制字符串；用于同路径清理核验，未提供时为 None
- `children` (array<FileItem-Input>|null): 子节点
- `drive_id` (string|null): 云盘驱动器标识
- `extension` (string|null): 文件后缀
- `fileid` (string|null): 存储服务分配的文件标识
- `modify_time` (number|null): 文件修改时间的 Unix 时间戳，单位为秒，未提供时为 None
- `modify_time_ns` (integer|null): 本地修改时间的 Unix 纳秒值，JSON 使用十进制字符串避免精度丢失；旧快照或远端未提供时为 None
- `name` (string|null): 文件名
- `parent_fileid` (string|null): 父ID
- `path` (string|null; default `/`): 文件路径
- `pickcode` (string|null): 115 文件下载提取码
- `size` (integer|null): 文件大小，单位为字节；目录或来源未提供时可为 None
- `storage` (string|null; default `local`): 存储实例 ID 或旧类型别名，默认 local 表示本地存储
- `thumbnail` (string|null): 缩略图
- `type` (string|null): 条目类型，dir 表示目录，file 表示文件
- `url` (string|null): 访问地址

### `FilterRuleGroupDraft`
一条完整规则组；original_name 用于原子迁移引用。
- `category` (string|null): 适用媒体类别 None-全部 对应二级分类
- `media_type` (string|null): 适用媒体类型 None-全部 电影/电视剧/音乐
- `name` (string|null): 最终规则组名称
- `original_name` (string|null): 读取时的原组名；新增规则组省略
- `rule_string` (string|null): 完整规则串；既有值可原样保留，新增或修改时最多 65536 个字符

### `JsonData-Input`
兼容 JSON 的任意辅助数据。
This runtime model has no directly writable fields.

### `MediaSource`
与来源原生媒体标识配对的规范元数据来源标识。
This runtime model has no directly writable fields.

### `MediaType`
MoviePilot 媒体类型。
This runtime model has no directly writable fields.

### `SubscriptionExecutionStatus`
订阅刷新执行状态和进度摘要。
- `batch_id` (string|null): 所属批次标识
- `can_cancel` (boolean; default `False`): 当前任务是否允许取消
- `current_site_id` (integer|null): 正在处理的站点标识
- `error` (string|null): 错误摘要
- `next_run_at` (string|null): 下次计划执行时间
- `phase*` (string): 当前执行阶段
- `source` (string|null): 触发本轮订阅执行的入口或来源
- `state*` (string): 当前业务状态
- `submitted_count` (integer; default `0`): 本次任务已添加的下载数量，用于区分已添加下载与暂无资源
- `task_id` (string|null): 任务标识
- `updated_at*` (string): 更新时间

### `TorrentInfo`
搜索返回的一个候选种子。
- `category` (string|null): 种子分类 电影/电视剧/音乐
- `date_elapsed` (string|null): 已过时间
- `description` (string|null): 种子副标题
- `downloadvolumefactor` (number|null): 下载统计倍率，例如 0 表示免费下载、0.5 表示按一半下载量计入统计
- `enclosure` (string|null): 种子链接
- `freedate` (string|null): 免费截止时间
- `freedate_diff` (string|null): 剩余免费时间
- `grabs` (integer|null; default `0`): 完成者
- `hit_and_run` (boolean|null; default `False`): 种子是否存在下载后做种义务
- `labels` (array<string>|null): 种子标签
- `media_id` (string|null): 数据源原生 ID
- `media_source` (MediaSource|null): 种子页面声明的媒体身份
- `page_url` (string|null): 详情页面
- `peers` (integer|null; default `0`): 下载者
- `pri_order` (integer|null; default `0`): 种子优先级
- `pubdate` (string|null): 发布时间
- `seeders` (integer|null; default `0`): 做种者
- `site` (integer|null): 站点ID
- `site_cookie` (string|null): 站点Cookie
- `site_downloader` (string|null): 站点下载器
- `site_name` (string|null): 站点名称
- `site_order` (integer|null; default `0`): 站点优先级
- `site_proxy` (boolean|null; default `False`): 站点是否使用代理
- `site_ua` (string|null): 站点UA
- `size` (number|null; default `0.0`): 种子包含的文件总大小，单位为字节
- `title` (string|null): 种子名称
- `uploadvolumefactor` (number|null): 上传统计倍率，例如 2 表示按实际上传量的两倍计入站点统计
- `volume_factor` (string|null): 促销

### `TransferRegistrationAudit`
服务器记录的外部登记操作者、UTC 时间和文件核验证据。
- `actor_id*` (integer; minimum `1.0`): 登记管理员的完整用户主键，身份以此字段为准
- `actor_name*` (string; minimum length `1`): 管理员名称显示快照，最多 128 字符；超长时取前 127 字符加省略号，空名称显示 #用户ID
- `registered_at*` (string): 服务器生成的 UTC ISO 登记时间
- `source_state*` (string(present,absent)): 核验时源文件存在或确认不存在
- `verification*` (string(matching_sizes,native_hardlink,destination_only)): 两端大小匹配、本地硬链接或仅目标存在；均不代表内容校验和

### `WorkflowExecutionConfig-Input`
工作流并发、汇合、分支和失败策略，保留未知 JSON 扩展字段。
- `max_workers` (integer|null): 最大并发动作数

### `WorkflowExecutionState-Input`
可恢复的持久化工作流执行状态。
- `errors` (object): 按动作标识保存的执行错误
- `nodes` (object): 按动作标识组织的持久化执行快照
- `outputs` (object): 按动作标识保存的输出数据
- `runtime` (WorkflowRuntimeState): 用于安全恢复的持久化工作流运行时元数据。
- `version` (integer; default `1`): 执行快照的数据结构版本

### `WorkflowRuntimeState`
完整的持久化工作流运行和进度状态。
- `attempts` (object): 按动作标识记录的执行尝试次数
- `errors` (object): 按动作标识组织的执行错误
- `finished_actions` (integer; default `0`): 已完成的工作流动作数量
- `node_states` (object): 按动作标识组织的运行状态
- `progress` (integer; default `0`): 当前完成百分比
- `running_tasks` (integer; default `0`): 当前运行中的工作流任务数量
