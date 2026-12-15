# Workflow APIs

Workflow definitions, actions, event types, execution, sharing, and lifecycle control.

## Operations

### `workflow.actions`
`GET /api/v1/workflow/actions`; policy effect: `safe_read`.
Purpose: 列出内置工作流动作定义及参数契约。
Identity scope: `admin`; required role: `system_admin`.
- `response`: `data` remains a list; omitting both `page` and `count` keeps the complete legacy result. `collection.result_count` reports the returned items and `collection.total_count` reports the exact pre-pagination total. For counts or summaries, send `page=1,count=1`, read `collection.total_count`, and do not fall back to a database query because the item preview was truncated.
- `path_params`: none
- `query`: `count` (integer|null): 旧版完整列表接口的可选每页条数；提供 page 或 count 即启用分页，此时省略 count 使用 50 条。; `page` (integer|null): 旧版完整列表接口的可选页码，从 1 开始；同时省略 page 和 count 时保留原有完整结果。
- `body`: none

### `workflow.create`
`POST /api/v1/workflow/`; policy effect: `reversible_write`.
Purpose: 根据完整定义创建一个工作流。
Identity scope: `admin`; required role: `system_admin`.
- `path_params`: none
- `query`: none
- `body`: `actions` (array<Action-Input>|null): 任务列表; `add_time` (string|null): 创建时间; `current_action` (string|null): 已执行动作; `definition_revision` (integer; default `0`; minimum `0.0`): 可编辑定义的条件写版本，不因运行状态变化递增; `description` (string|null): 工作流描述; `event_conditions` (object|null): 事件条件（JSON格式，用于过滤事件）; `event_type` (string|null): 事件类型（当trigger_type为event时使用）; `execution_config` (WorkflowExecutionConfig-Input|null): 工作流执行配置; `execution_state` (WorkflowExecutionState-Input|null): 工作流结构化执行状态; `flows` (array<ActionFlow-Input>|null): 任务流; `id` (integer|null): 工作流ID; `last_time` (string|null): 最后执行时间; `name` (string|null): 工作流名称; `result` (string|null): 任务执行结果; `run_count` (integer|null; default `0`): 已执行次数; `state` (string|null): 状态; `timer` (string|null): 定时器; `trigger_type` (string|null; default `timer`): 触发类型：timer-定时触发 event-事件触发 manual-手动触发

### `workflow.delete`
`DELETE /api/v1/workflow/{workflow_id}`; policy effect: `destructive_write`.
Purpose: 按持久化工作流标识删除一个已配置工作流。
Identity scope: `admin`; required role: `system_admin`.
- `path_params`: `workflow_id*` (integer): workflow.list 返回的持久化工作流标识。
- `query`: none
- `body`: none

### `workflow.event_types`
`GET /api/v1/workflow/event_types`; policy effect: `safe_read`.
Purpose: 列出可以触发工作流的事件类型。
Identity scope: `admin`; required role: `system_admin`.
- `response`: `data` remains a list; omitting both `page` and `count` keeps the complete legacy result. `collection.result_count` reports the returned items and `collection.total_count` reports the exact pre-pagination total. For counts or summaries, send `page=1,count=1`, read `collection.total_count`, and do not fall back to a database query because the item preview was truncated.
- `path_params`: none
- `query`: `count` (integer|null): 旧版完整列表接口的可选每页条数；提供 page 或 count 即启用分页，此时省略 count 使用 50 条。; `page` (integer|null): 旧版完整列表接口的可选页码，从 1 开始；同时省略 page 和 count 时保留原有完整结果。
- `body`: none

### `workflow.fork`
`POST /api/v1/workflow/fork`; policy effect: `external_side_effect`.
Purpose: 根据共享工作流定义创建一个本地工作流。
Identity scope: `admin`; required role: `system_admin`.
- `path_params`: none
- `query`: none
- `body`: `actions` (string|null): 任务列表(JSON字符串); `context` (string|null): 执行上下文(JSON字符串); `count` (integer|null; default `0`): 复用人次; `date` (string|null): 分享时间; `description` (string|null): 工作流描述; `event_conditions` (string|null): 事件条件; `event_type` (string|null): 事件类型; `flows` (string|null): 任务流(JSON字符串); `id` (integer|null): 分享ID; `name` (string|null): 工作流名称; `share_comment` (string|null): 分享说明; `share_title` (string|null): 分享标题; `share_uid` (string|null): 分享人唯一ID; `share_user` (string|null): 分享人; `timer` (string|null): 定时器; `trigger_type` (string|null): 触发类型

### `workflow.get`
`GET /api/v1/workflow/{workflow_id}`; policy effect: `safe_read`.
Purpose: 读取一个已配置工作流的完整定义及 definition_revision；更新前必须使用最新版本。
Identity scope: `admin`; required role: `system_admin`.
- `path_params`: `workflow_id*` (integer): workflow.list 返回的持久化工作流标识。
- `query`: none
- `body`: none

### `workflow.list`
`GET /api/v1/workflow/agent`; policy effect: `safe_read`.
Purpose: 列出已配置工作流及执行状态。
Identity scope: `bound_user`; required role: `user`.
- `response`: `data` remains a list; omitting both `page` and `count` keeps the complete legacy result. `collection.result_count` reports the returned items and `collection.total_count` reports the exact pre-pagination total. For counts or summaries, send `page=1,count=1`, read `collection.total_count`, and do not fall back to a database query because the item preview was truncated.
- `path_params`: none
- `query`: `count` (integer|null): 旧版完整列表接口的可选每页条数；提供 page 或 count 即启用分页，此时省略 count 使用 50 条。; `name` (string|null): 站点、存储项目、订阅或规则组的可读名称。; `page` (integer|null): 旧版完整列表接口的可选页码，从 1 开始；同时省略 page 和 count 时保留原有完整结果。; `state` (string(W,R,P,S,F,all); default `all`): 站点、订阅、市场或整理的当前状态筛选条件。; `trigger_type` (string(timer,event,manual,all); default `all`): 工作流触发方式筛选：timer、event、manual 或 all。
- `body`: none

### `workflow.pause`
`POST /api/v1/workflow/{workflow_id}/pause`; policy effect: `reversible_write`.
Purpose: 停用一个已配置工作流的自动执行。
Identity scope: `admin`; required role: `system_admin`.
- `path_params`: `workflow_id*` (integer): workflow.list 返回的持久化工作流标识。
- `query`: none
- `body`: none

### `workflow.plugin.actions`
`GET /api/v1/workflow/plugin/actions`; policy effect: `safe_read`.
Purpose: 列出已安装插件提供的工作流动作，可按插件标识筛选。
Identity scope: `admin`; required role: `system_admin`.
- `response`: `data` remains a list; omitting both `page` and `count` keeps the complete legacy result. `collection.result_count` reports the returned items and `collection.total_count` reports the exact pre-pagination total. For counts or summaries, send `page=1,count=1`, read `collection.total_count`, and do not fall back to a database query because the item preview was truncated.
- `path_params`: none
- `query`: `count` (integer|null): 旧版完整列表接口的可选每页条数；提供 page 或 count 即启用分页，此时省略 count 使用 50 条。; `page` (integer|null): 旧版完整列表接口的可选页码，从 1 开始；同时省略 page 和 count 时保留原有完整结果。; `plugin_id` (string|null): 精确的已安装插件或市场插件标识。
- `body`: none

### `workflow.reset`
`POST /api/v1/workflow/{workflow_id}/reset`; policy effect: `reversible_write`.
Purpose: 重置一个已配置工作流的定义和执行状态。
Identity scope: `admin`; required role: `system_admin`.
- `path_params`: `workflow_id*` (integer): workflow.list 返回的持久化工作流标识。
- `query`: none
- `body`: none

### `workflow.run`
`POST /api/v1/workflow/{workflow_id}/run`; policy effect: `external_side_effect`.
Purpose: 从起点或恢复点执行一个已配置工作流。
Identity scope: `admin`; required role: `system_admin`.
- `path_params`: `workflow_id*` (integer): workflow.list 返回的持久化工作流标识。
- `query`: `from_begin` (boolean|null; default `True`): 是否从工作流首个动作重新执行，而不恢复已有进度。
- `body`: none

### `workflow.share`
`POST /api/v1/workflow/share`; policy effect: `external_side_effect`.
Purpose: 把一个已配置工作流发布到 MoviePilot 分享服务。
Identity scope: `admin`; required role: `system_admin`.
- `path_params`: none
- `query`: none
- `body`: `actions` (string|null): 任务列表(JSON字符串); `context` (string|null): 执行上下文(JSON字符串); `count` (integer|null; default `0`): 复用人次; `date` (string|null): 分享时间; `description` (string|null): 工作流描述; `event_conditions` (string|null): 事件条件; `event_type` (string|null): 事件类型; `flows` (string|null): 任务流(JSON字符串); `id` (integer|null): 分享ID; `name` (string|null): 工作流名称; `share_comment` (string|null): 分享说明; `share_title` (string|null): 分享标题; `share_uid` (string|null): 分享人唯一ID; `share_user` (string|null): 分享人; `timer` (string|null): 定时器; `trigger_type` (string|null): 触发类型

### `workflow.share.delete`
`DELETE /api/v1/workflow/share/{share_id}`; policy effect: `external_side_effect`.
Purpose: 按分享标识删除一条共享工作流发布记录。
Identity scope: `admin`; required role: `system_admin`.
- `path_params`: `share_id*` (integer): 分享列表操作返回的持久化 MoviePilot Server 分享标识。
- `query`: none
- `body`: none

### `workflow.shares`
`GET /api/v1/workflow/shares`; policy effect: `safe_read`.
Purpose: 按名称和分页条件读取共享工作流。
Identity scope: `admin`; required role: `system_admin`.
- `response`: `data` remains a list and `collection.result_count` reports the returned items. `collection.total_count` is omitted because this endpoint or its upstream source does not expose a total.
- `path_params`: none
- `query`: `count` (integer|null; default `30`): 当前页最多返回的记录数。; `name` (string|null): 站点、存储项目、订阅或规则组的可读名称。; `page` (integer|null; default `1`): 从 1 开始的结果页码。
- `body`: none

### `workflow.start`
`POST /api/v1/workflow/{workflow_id}/start`; policy effect: `reversible_write`.
Purpose: 启用一个已配置工作流的自动执行。
Identity scope: `admin`; required role: `system_admin`.
- `path_params`: `workflow_id*` (integer): workflow.list 返回的持久化工作流标识。
- `query`: none
- `body`: none

### `workflow.update`
`PUT /api/v1/workflow/{workflow_id}`; policy effect: `reversible_write`.
Purpose: 使用 expected_definition_revision 条件替换工作流定义；版本冲突返回 409，不得盲目覆盖。
Identity scope: `admin`; required role: `system_admin`.
- `path_params`: `workflow_id*` (integer): workflow.list 返回的持久化工作流标识。
- `query`: none
- `body`: `actions` (array<Action-Input>|null): 动作节点定义；省略时保留当前节点; `description` (string|null): 工作流描述；省略时保留当前描述; `event_conditions` (object|null): 事件条件；省略时保留当前条件; `event_type` (string|null): 事件触发类型；省略时保留当前值; `execution_config` (WorkflowExecutionConfig-Input|null): 执行配置；省略时保留当前配置; `expected_definition_revision*` (integer; minimum `0.0`): 提交者读取到的可编辑定义版本；PUT 必须提供且与服务端当前版本一致; `flows` (array<ActionFlow-Input>|null): 动作连线定义；省略时保留当前连线; `name` (string|null): 工作流名称；省略时保留当前名称; `timer` (string|null): 定时触发表达式；省略时保留当前值; `trigger_type` (string|null): 触发类型；省略时保留当前类型

## Body Models

This category document is self-contained: the shared models below are included so the Agent does not need a second Skill document before calling the API.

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
