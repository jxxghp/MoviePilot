# 单元测试规范

本文档定义 MoviePilot 后端（`app/`）单元测试的统一约定：运行入口、隔离模型、编写规范、`unittest → pytest` 演进路线，以及排查测试问题的常用手段。目标是让 `tests/` 在 **CI / 全新环境**下可**离线、可重复、零外部依赖**地跑完。

## 运行入口：统一 pytest

pytest 是唯一运行入口。`tests/conftest.py` 在收集前完成隔离引导，因此任何方式启动 pytest 都会自动隔离。

```bash
# 串行全量
uv run --locked --no-sync pytest tests
# 单文件
uv run --locked --no-sync pytest tests/application/plugin/test_admission.py
# 单用例
uv run --locked --no-sync pytest tests/application/plugin/test_admission.py::test_same_source_update_preserves_binding_and_advances_payload
# 默认按文件预计耗时均衡为 4 片并行跑全量
uv run --locked --no-sync python tests/run.py
# 串行全量，便于调试或生成覆盖率
uv run --locked --no-sync python tests/run.py --serial
# 只跑指定分片，供 CI 复用
uv run --locked --no-sync python tests/run.py --shard 1/4
```

`tests/run.py` 的 runner 参数只有 `--serial`、`--shard N/TOTAL` 和 `--exclude-architecture-gate`；其余参数保持原顺序
透传给 pytest，例如 `python tests/run.py -q --maxfail=1`。分片使用受版本控制的
`tests/fixtures/durations.json` 慢文件耗时估算：按耗时降序，逐个分给预计总耗时最短的分片；
耗时相同时按路径、分片编号决定归属，片内仍按路径排序。新增或未记录文件使用 1 秒权重，
不依赖本机缓存，确保同一代码版本在本地与 CI 的文件集合和顺序一致。
运行器递归收集 `tests/**/test_*.py`。排除清单和耗时键均使用相对 `tests/` 的完整路径，
例如 `integration/plugin/test_enablement.py`；迁移已记录的慢文件时同步迁移其耗时键，
不同责任域中的同名文件不能共用一个 basename 权重或排除项。
耗时数据来自成功 Ubuntu/Python 3.14 Coverage 日志的逐文件进度时间戳（含续行），
只记录至少 3 秒的文件并向上取整；后续发现慢文件偏移时可依据成功 CI 日志更新。
`--exclude-architecture-gate` 跳过 `ARCHITECTURE_GATE_TESTS` 列出的架构测试文件，这些文件由 CI 的
`architecture` job 在同一进程内运行并共享全量扫描结果（`tests/support/architecture/cache.py`），覆盖率分片不再重复执行；
本地默认全量仍包含它们。
这些估算仅用于调度，不构成性能或覆盖率基线。

- 不再使用 `python -m unittest discover`：它不导入 `tests` 包、收不到纯函数用例，且绕过 `conftest.py` 的隔离。
- 不再依赖 `python tests/test_xxx.py` 直跑：所有 `if __name__ == "__main__": unittest.main()` 尾巴已移除。
- **复现 CI 用干净环境**：使用 `uv sync --locked` 从 `uv.lock` 创建环境，再以
  `uv run --locked --no-sync` 运行测试，避免本地额外包、未锁定解析结果或编译产物掩盖问题。

共享工作区的 `.venv-test` 与上述 `uv` 命令映射见 [开发环境设置](development-setup.md)；
`--no-sync` 不会验证已安装依赖是否匹配锁文件。

## 验证范围与维护者安排

Contributor 默认在提交前运行受影响测试与适用本地检查。依赖或锁文件、共享测试脚手架、数据库、
启动路径、跨模块生命周期、兼容层、大范围行为改动或维护者明确要求时，运行完整
`uv run --locked --no-sync python tests/run.py`。纯文档及其契约测试采用文本、结构、链接和
focused 测试验证，不要求启动产品全套测试。

已确认的维护者可按 `AGENTS.md` 明确调整验证范围、时机及交付顺序，复用仍有效的源码、锁文件、
脚手架和环境证据，也可先保存本地 anchor 再补检查。记录依据、未验证项和后续安排；HEAD 变化
本身不要求本地全量重跑，但实际变化使哪些证据失效，就重跑哪些检查。这不改变 GitHub Actions
按精确 merge tree/base 复用的实现合同，也不取消测试隔离或下述 TestCase 整文件迁移要求。

改动涉及的行为必须有可信验证。失败须判断是否由本次改动造成、加重或重新触达；无关失败用当前
目标 base 复现或其他充分证据说明，并按 `docs/rules/12-collaboration-and-distribution.md`
的已记录维护者决定处置。已预授权的同一范围无需逐次重问，缺少证据时保留未知，不伪报通过。

持久通知恢复由 `tests/integration/outbox/test_outbox_recovery.py` 使用临时 SQLite、真实线程及屏障验证：
整理事件阻塞时下载通知仍能完成、同类事件不会并行重复认领、在途租约续期、崩溃租约接管、
提交失败与取消后的重试，以及关闭超时保留资源。`tests/modules/telegram/test_telegram.py` 覆盖海报失败后的文本
兜底、会话/话题/按钮保留、429 不追加请求，以及发送失败不能被 outbox 当作成功确认。
海报上传网络失败时最多尝试三次，退避为 3、6 秒；短通知及 plain、HTML、MarkdownV2
长通知覆盖重试成功、耗尽后文本兜底、重试中被拒绝或遇到 429，验证顺序与正文完整性。
等待与 Bot API 均使用替身，不代表真实 Telegram 网络和 Docker 实例验收。

`tests/integration/outbox/test_outbox_event_isolation.py` 使用临时 SQLite、真实恢复线程和可释放屏障验证逐处理器
持久投递：慢处理器尚未返回时，其他处理器已经收到同批十二集；失败只重试对应投递，父消息
重放不重复展开或增加新订阅者。用例同时覆盖事务回滚、陈旧 attempt、租约续期、异步处理器、
重载窗口和关闭超时保留 owner。父事件完成表示投递记录已持久化，实际执行结果以
`event.handler.*` 子记录为准；这些离线测试不代表真实插件或媒体服务器验收。

AppPush 的所有用户范围由 `tests/integration/messaging/test_notification_routing_parity.py` 验证：下载、入库和订阅消息
经同步、异步与持久事件入口到达真实渠道；明确用户和管理员范围保持隔离，组合范围不重复发送。
`tests/integration/security/test_user_repository.py` 使用临时数据库验证接收集合只含启用账号的不可变身份，
`tests/modules/apppush/test_apppush.py` 验证无明确范围时不广播，以及单账号投递失败不阻断其他账号；投递 HTTP 均使用替身。

`tests/db/queries/test_db_error_diagnostics.py` 在临时 SQLite 的同步及异步连接池中注入
`SQLITE_IOERR_SHORT_READ`：失败事务保留原始异常、不自动重放写入，后续独立事务
使用新连接恢复；锁争用和约束错误不触发额外的连接失效。
`tests/integration/event/test_event_runtime_components.py` 验证 `SystemError` 处理器失败时只记日志，
不再调用通知回调或派生错误广播。此回归不模拟真实磁盘故障，也不保证持续 I/O 故障时数据库可用。

### 浏览器空闲回收与生命周期

`tests/integration/lifecycle/test_lifecycle_shutdown.py` 冻结“浏览器空闲回收”的正常/安全模式清单、模块与任务登记器依赖、
启动顺序和预算，保留真实 TaskRegistry 与扫描协程验证正常关闭及后段启动失败回滚。
登记器必须在模块释放前取消扫描，不能借取消提前全关活动浏览器；最终全关仍由
`modules.close_browser_sessions` 在托管资源释放前执行。

通用生命周期夹具打桩回收启动入口；专用用例隔离回收任务句柄、已投递关闭队列及扫描/全关边界，
并在失败路径取消等待任务、恢复原登记器和类状态，不启动真实浏览器。
空闲合同为每 60 秒扫描、最后操作结束满 15 分钟且没有排队/运行中操作才可回收；
专属线程内复核关闭和等待已投递关闭的并发细节由浏览器适配器测试负责，生命周期用例不代替真浏览器验收。

渠道授权夹具同时登记用户、回执 Outbox 和消息历史的水位；真实消息链产生的收件记录也必须在产生方用例结束时清理。撤权回归保留“获准文本写入历史、撤权后不再写入”的实际断言。跨文件复验应覆盖 CI 的 `--exclude-architecture-gate --shard 6/6` 顺序，不能仅依赖本地不同分片恰好不相邻，也不能通过过滤消息查询断言掩盖遗留数据。

## 隔离模型（`tests/conftest.py`）

收集任何测试模块、`import app.*` **之前**，conftest 完成两件事：

1. **临时库**：把 `CONFIG_DIR` 指向临时目录并 `init_db()` 建表。引擎本身已惰性创建（`import app.db` 不再连库），但 `settings` 在 `import app.runtime.config` 那一刻就把 `CONFIG_DIR` 读进字段并建好配置子目录，之后再改环境变量对 `settings.CONFIG_PATH` 毫无影响——引擎晚点才建，连的仍是真实 `user.db`。所以隔离必须早于首个牵入 `app.runtime.config` 的 import（`app.db` / `app.chain.*` 都会牵入）；空库会让运行期查表报 `no such table`，故必须建表。
2. **`app.application.site.sites` 垫片**：该模块由独立资源仓按平台下发，conftest 统一安装最小垫片，普通单测不会加载源码目录中的 `.so` / `.pyd`。兼容层会把旧插件的 `app.helper.sites` 导入路由到同一模块；真实制品由资源与 ABI 专项验收覆盖。

由此推出两条**硬规范**：

- 用例**不得**连接或写入真实数据库、不得读写真实 `config/`。需要的库状态在用例内构造。
- 用例**不得**依赖某个本地才有的动态模块副本；缺失的外部模块由 conftest 兜底或用例自行 mock。

`tests/integration/site/test_site_auth.py` 验证用户认证参数规范化、切换站点后过滤其他站点前缀、仅持久化成功
配置，以及启动认证的环境变量优先级。`tests/integration/site/test_site_chain_ports.py` 覆盖错误 HTTP 响应、
Cloudflare、空浏览器页面和通用检测的连通提示；这些检测不会验证用户认证页的 UID 或 Passkey。
认证扩展的传输诊断与各平台 ABI 由 MoviePilot-Build 的离线回放和编译资源验证负责。

`tests/integration/modules/test_module_manager_capability_adapter.py` 覆盖关闭音乐后的首次启动：
站点资源构造经域名协议回调时，复用正在启动的唯一模块目录，先就绪索引模块再连接媒体服务；
兼容目录仍保持原发现顺序，初始化中的候选实例不会提前对外可见。Emby 用户、服务器身份查询及
飞牛版本探测、登录和媒体库查询正常完成，纯音乐站点仍被阻断。分别验证资源先加载及模块先启动
两种顺序，HTTP 在会话边界回放；不依赖本机站点扩展或真实账号，不代替 Docker 与真实媒体服务验收。

## 外部依赖：一律 mock，零真实网络

季集选集由 `tests/integration/download/test_episode_file_selection.py`、`tests/integration/download/test_download_batch_phases.py` 和
`tests/integration/download/test_download_history_episode_mapping.py` 验证：S01E20 已识别为 S02E08 时，整包选中
真实第 20 集，候选集数检查与历史文件明细采用相同对应关系。仅使用标题与识别结果中明确、
等长的集号对应项，不根据季号猜测整包偏移；无对应依据时拒绝跨季同号文件，特别篇 S00
独立匹配。来源识别词已经修正的文件不重复换算，无集号附件继续保留。
选集失败只请求移除本次新增任务并保留文件，再由现有下载链记录退避、通知和尝试其它候选；
下载器拒绝清理时明确提示人工核查。已有任务只追加目标文件，规则见下文“种子下载重试回归”。
`tests/integration/modules/test_module_invocation_dispatcher.py` 同时验证旧插件下载器不接收新增可选的
`episode_selection` 时继续兼容。这些测试使用离线下载器替身，不代表真实 Docker 实例验收。

AniList 直接访问官方 GraphQL 接口，不再探测 `trace.moe/anilist/`。中文数据集保存在
`<CONFIG_DIR>/cache/anilist/anilist-chinese.sqlite`。首次使用可从同目录旧 JSON 流式迁移，按响应 ID 分批查询。有效期 24 小时，同步、异步查询和重建客户端
共用快照；配置 `GITHUB_PROXY` 时先直连镜像，失败再按 `PROXY` 访问原始 GitHub 地址。
下载失败保留过期数据并在五分钟后重试，无法创建目录或替换索引时，最多对 16 MiB 的下载启用内存回退。
`tests/modules/anilist/test_anilist_translations.py` 使用临时目录和下载替身验证重建客户端后的缓存复用、到期刷新、
坏缓存、磁盘故障、镜像回退、同步异步并发去重及取消后释放锁；不据此推断真实代理耗时。

高清杜比换域回归由 `tests/modules/indexer/test_hddolby_spider.py`、`tests/modules/indexer/test_hddolby_parser.py` 和
`tests/integration/site/test_site_connectivity.py` 验证：网页使用 `www.uhddolby.com` 时，搜索、用户资料和
做种统计仍可按资源的 `api_url` 访问 `api.hddolby.com`，并保留站点代理和认证配置。
API 连接失败或返回 HTTP 错误时，连通性提示指出实际接口主机；网页解析成功不能代替
API 验证。错误提示和搜索告警不得输出地址中的账号、密码或查询令牌。测试不使用真实站点凭据。

社区勋章使用 `tests/integration/community/test_community_medal_background.py` 验证启动主动预热、无人访问时的六小时
更新、失败后的自动重试及 TaskRegistry 关闭。外部下载或远端开关被屏障阻塞时，查询必须在
屏障释放前返回当前快照；冷启动通过 `refreshing` 表示后台尚未完成，不能把刷新锁或网络等待
转移到页面请求。`tests/integration/community/test_community_medals.py` 保留凭据隔离、有效开关和名单协议覆盖。

测试**禁止**发起任何真实外部请求，包括但不限于 TMDB（`api.themoviedb.org`）、LLM 目录（`models.dev`）、下载器、媒体服务器、MP 服务器（`movie-pilot.org` 的共享识别 API）、以及任意外链图片/资源。**验收标准是全量跑测零真实出站**。

两种标准做法：

**1. 在调用边界打桩**（外部客户端、helper、SDK 入口）：

```python
from unittest.mock import patch, AsyncMock

with patch.object(SomeModule, "fetch", new=AsyncMock(return_value=FAKE)):
    ...
```

**2. 外部 HTTP API 用「录制—回放」(cassette)**：一次性录制真实响应存入 `tests/fixtures/`，测试时按请求键回放，使识别/解析等逻辑仍由真实结构数据驱动，但全程离线。参考实现：`tests/modules/themoviedb/test_tmdb_recognize.py` + `tests/fixtures/tmdb_recognize_cassette.json`（在 `setUpModule` 中替换 TMDB 客户端的 HTTP 出入口；重新录制时临时包裹该出入口、跑一遍真实请求并落盘）。

> 注意：识别这类端到端流程往往不止一个外部出口。例如 TMDB 识别除了目录请求，链路层还会向 MP 服务器上报/查询「共享识别 API」——这类旁路出口必须一并打桩。用下文的 socket 探针确认确实零出站。

### 媒体库查询失败与订阅缺集

`tests/integration/mediaserver/test_mediaserver_existence_failure.py` 连接真实 Emby/Jellyfin 客户端、模块调度器、
缺集计算和订阅进度入口，仅替换 HTTP 与持久化出口。测试覆盖标题搜索、缓存回查、详情及
分集接口的无响应、HTTP 错误和无效条目结构，以及空库、服务恢复和多服务器部分失败。
失败时不写缺集进度、不完成订阅；媒体库恢复后按实际已有季集重新计算，保留订阅下载事实。
`tests/modules/trimemedia/test_trimemedia_coverage.py` 验证飞牛严格电视剧查询首次失败后等待 0.5 秒重试一次，
重试仍失败时继续抛出查询异常；普通未找到不触发重试。上述离线测试不代表真实媒体服务器
或报告者 Docker 实例验收。

### 详情页按需查找 TMDB 链接

`tests/integration/media/test_media_mapping_lookup.py` 注入假匹配、可控时钟和独立 `TaskRegistry`，验证共享关系
优先于本地记录（没找到后被订阅补齐、本地结果被 Server 修正）、10 分钟记录与 LRU 淘汰、
同条目合并、第 5 个不同条目被拒绝、请求断开后查找继续并占用名额、任务首次调度前被关停取消时
仍清理在途项、超时和异常不写记录，以及结论日志。Chain 方法用例覆盖豆瓣电影、豆瓣剧集、
Bangumi、AniList 与插件来源，确认返回值与上报关系一致；季匹配回退到整剧名称且 TMDB 详情未列出
所附季号时既不返回也不上报，订阅转换结果保持不变（`tests/integration/media/test_media_mapping.py` 同步覆盖上报路径）；
接口用例覆盖参数校验和 429/502/503 翻译。
新增 `app/application/server/lookup.py` 进入启动导入闭包，三个启动入口的模块数快照各增加 1；
仅更新该结构事实，原冷导入耗时记录与 3000ms 上限保留。上述用例不访问 TMDB、豆瓣或 Server。

### 飞书长会话流式卡片回归

`tests/modules/feishu/test_feishu.py` 在 CardKit API 边界模拟 `300309` / `200850`：重开同一卡片的
流式模式后补发完整累积文本，设置、文本和结束关闭共用严格递增的 sequence，
每次请求使用独立 UUID。恢复操作每次刷新最多尝试一次；恢复失败或普通更新失败时，
按 2、4、8、16、32、60 秒退避，之后保持 60 秒间隔。冷却期间不请求远端、不重复告警，
也不消耗序号；返回失败以保留 Agent 未发送文本，成功后清除退避状态。
用例通过虚拟时钟验证反复到期、恢复失败、异常、最新文本重试和卡片间隔离，不连接飞书。

### 存储与监控的边界回归

`tests/integration/transfer/test_transfer_safe_overwrite.py` 使用真实临时文件验证覆盖失败保留旧文件，
并在持久步骤边界模拟中断；copy、move、硬链接和软链接均须先完成新文件再替换旧目标。
恢复回归还需验证源文件被替换、新目标变成半文件、备份被替换以及历史清理的符号链接路径，
不能仅凭路径存在就删除源文件或旧备份。
远端状态不明保持人工复核，不能通过删除旧文件后盲目重试证明成功。

`tests/integration/transfer/test_transfer_remote_move_recovery.py` 使用真实临时文件和独立 SQLite 步骤账本回放
CloudDrive 的移动后改名失败，验证重新取得租约后仅补改名、移动及改名后的进程中断恢复、
旧最终路径回执兼容、并发替换与查询故障隔离，以及补改名意图不能脱离冻结计划和移动回执。
这些离线测试不代表真实 CloudDrive gRPC 通道或报告者的百文件并发场景已验收。

下载源移动后留下的悬空软链接应由本地存储先暂存私有链接再原子替换，覆盖绝对与相对链接、
四种覆盖策略、同步与持久执行、暂存失败和提升前后中断恢复。
有效相对链接须按链接所在目录解析，并继续遵守不覆盖及文件大小策略。
旧任务保留的目标不存在判定也须支持恢复，存储边界验证暂存失败、目标被其他任务改写
及严格查询故障时保留原目标，修复完成后清理本次私有链接。

已有目标与下载源共享本地 inode 时，同一组用例验证复制、移动、硬链接和软链接覆盖
均可完成，且不会遗留 `.mp-stage-*`、`.mp-backup-*`。恢复只继承已落账操作的文件身份，
移动删除源后还须保存共享备份的新状态时间。各步骤之间等长改写再还原 mtime 时，
必须隔离任务并保留现有副本；缺少源身份则在暂存前拒绝。历史临时文件仍按原任务凭据恢复，
不能仅凭名称或时间批量删除。这些临时文件测试不代表报告者 Docker 挂载目录的实际验收。

远程监控在本地按存储实例维护 SQLite。启动只读摘要，第一次轮询迁移旧 JSON。
内置存储按文件写入，跳过的目录按范围保留，失败根回滚且固定游标。首次与强制扫描
由宿主生成清单，只有索引构建进入已有 Worker。第三方插件仍接收原字典。
用例见 tests/integration/monitor/test_snapshot_index.py，包括真实子进程、异常中断和候选校验。

存储快照用例优先在 SDK 的目录列表、stat、类型查询和连接边界打桩，保留真实的路径映射、
文件项构造、快照遍历及轮询逻辑。仅替换 `snapshot_storage` 的返回值可以验证轮询器，
但不能证明存储适配器正确区分了空目录与查询失败。

`tests/modules/filemanager/test_smb_storage.py` 提供以下离线场景：

- 单共享和多共享下，祖先目录时间不变时仍发现后代新增、修改、保留旧 mtime 的文件移入和删除。
- 根目录、子目录、单个文件或类型查询失败时，不提交空快照或部分快照。
- 连接失效保留旧基线；恢复后发现新文件，再次轮询不重复派发。
- 真正清空的目录和确认不存在的根路径可以提交空快照。
- 完整遍历仍遵守递归深度上限，不因本次修复增加扫描频率。
- 断线、会话丢失、SDK 超时和 credits 耗尽时，查询清理当前主机的缓存会话并重试一次；
  重连失败后退避 30 秒，并发查询共用一次重连，旧代请求的迟到异常不清除新会话。
- 移动、复制和删除请求中途失败不自动重放；严格查询仍区分缺失、权限和连接错误。
- 真实 `smbclient` 缓存注册与删除逻辑确认旧连接确实被替换，关闭失效连接报错也能恢复。

这些场景使用离线 SDK 边界，不代表真实 SMB 服务器断线验收。为其他存储接入严格快照时，
应在其 SDK/API 边界复现同样的状态转换，并评估目录时间语义、分页和请求成本。

`tests/modules/filemanager/test_u115_storage.py` 在 115 API 边界验证目录时间不推进时的深层新增、修改、
保留旧时间的文件移入和删除，兼容空基线，并覆盖千条分页、递归深度和重复派发。
115 快照不再按目录时间剪枝；扫描间隔、深度和接口限流不变，但每轮可能增加目录列表请求。
这些用例不代表 115 已接入严格查询或验证了查询失败时的快照原子性。

### 存储严格查询回执回归

`tests/modules/filemanager/test_u115_storage.py` 在 OSS 和 115 API 边界模拟分片完成返回 203、HTTP 200 回调失败、
目录暂不可见及身份冲突，核对目标目录/名称、文件标识、精确字节数和可用的 SHA1。
身份未确认时保留源文件，不能合成成功元数据；跨存储移动只在核验成功后删除源文件。
`tests/integration/transfer/test_transfer_execution_runner.py` 使用独立数据库验证这种不确定结果持久进入人工复核，
通用路径查询不能把它降级为可重试失败，旧 worker 也不能再次上传。这些离线用例不代表真实
115 回调故障已复现或报告者 Docker 环境已验收。

`tests/integration/storage/test_storage_cleanup_receipts.py` 通过真实 StorageChain、模块调度器和 FileManager，
验证未知存储、未初始化模块、缺失模块和适配器不可用均保留整理历史。自定义存储提供方
放在插件优先路径或宿主前后顺序时，都须能传递明确的文件项/不存在回执；普通查询仍可返回空值。

## 种子下载重试回归

下载选集回归使用真实 qBittorrent/Transmission/rTorrent Module 与离线下载器端口，验证自定义识别词
从订阅计划一直传到下载器文件选择；目标集数不匹配或优先级未确认时不启动任务，不能写成功历史。
启动结果未知时尝试确认暂停；无法确认则明确要求检查下载器，不能宣称任务已停止。
已有下载任务只按原始种子 info 字节或磁力中的 v1/v2 哈希确认，名称与大小相同不能接管任务。
同一 hash 已有任务时按 `app/domain/torrent.py` 的 `decide_existing_task` 核验能否受理：自动流程（订阅、工作流、
插件）只把目标中尚未选中的文件设为下载，从不暂停、取消选择或删除；已暂停且目标未下完的任务拒绝，由订阅换种子；
MP 曾确认选中（下载历史 note 中的 `confirmed_selection`）、现在被取消的目标主文件按“被别人取消”拒绝。用户手动指定
种子（`download_single(user_specified=True)`）时重新选中被取消的目标，先追加再恢复暂停的任务。追加、恢复、移除
“已整理”与补写系统种子标签都要回读确认，未确认即失败；拒绝不让订阅跳过候选，通知按原因与范围去重。见
`tests/domain/subscription/test_existing_task_decision.py`、`tests/integration/download/test_episode_file_selection.py` 与 `tests/integration/download/test_downloader_submission.py`；
旧插件下载器不接收新增参数时的兼容见 `tests/integration/modules/test_module_invocation_dispatcher.py`。同一任务上“读取状态 → 改动”的
操作持有 `downloader_task_locks`，见 `tests/runtime/concurrency/test_runtime_keyed_locks.py` 与 `tests/integration/download/test_download_task_service.py`。

只选中部分文件的任务进入下载器整理轮询时逐文件确认，附上下载器报告未下完的文件（相对任务内容路径），整理时跳过，
蓝光原盘盘内有未完成文件时整盘跳过；音频同目录的 CUE 未下完时该目录的音频本轮延期，同时本轮不写“已整理”。读不到
文件状态或路径对应不上时本轮不整理。打“已整理”前确认选中部分已下完、选中大小与交给整理时一致；移动整理后删除任务前
确认任务目录里没有未整理的媒体文件。重启逐文件回放时，打标还必须确认内存同种子任务全部成功，且持久登记中没有
同种子的待处理、重试、人工复核或失败记录；成功结算注销登记后才允许打标。下载器轮询发现仍有持久任务时不创建或
覆盖扫描记录，但继续发现同批新文件；无法查询持久状态时不打标。见 `tests/chain/transfer/test_transfer_downloader_storage.py`、`tests/integration/music/test_music_cue.py`、
`tests/integration/transfer/test_transfer_mark_torrent_completed.py` 与 `tests/chain/transfer/test_transfer_torrent_cleanup.py`。rTorrent 按
`d.is_partially_done` 合成完成标记（进度仍按全部数据计算），添加前按 hash 预查，校验期间按运行处理，恢复时补
`d.resume`，见 `tests/modules/rtorrent/test_rtorrent_responses.py`；这些命令按文档实现，尚未在真实 rTorrent 实例上验证。

新任务的视频文件按目标集交集选择，允许多集文件连带下载相邻集；无集号的非视频附属文件保留，
无集号视频不随整包附件自动选中。只有视频可证明目标集完整覆盖，单集请求仍允许唯一视频兜底。
`tests/integration/download/test_episode_file_selection.py` 覆盖三种下载器的一致规则，历史明细也按交集保留多集视频。
`tests/modules/transmission/test_transmission_add_status.py` 在 SDK HTTP 边界回放新增、重复和 409 会话握手，验证
重复添加及响应丢失后的重试不会被宿主误当作可以暂停重选的新任务。

`tests/integration/download/test_download_category.py` 从真实下载链经过 qBittorrent 模块和客户端，在 SDK 边界检查
音乐缺分类时使用“音乐”、已有分类优先，以及自动管理开关和指定路径的传递。
覆盖豆瓣音乐、MusicBrainz、无显式身份、专辑、单曲与艺术家合集，且下载器分类兜底不回写媒体信息。

`tests/integration/music/test_music_bilingual_matching.py` 在 Python/Rust 解析、同步/异步/流式搜索和订阅复核中，
验证双语作品名及艺人署名只有在括号两侧均属于同一实体的可信名称时才匹配；
未知别名、副标题、不同录音版本及歌曲所属专辑继续保留各自的身份边界。

`tests/application/music/test_artist_names.py` 和 `tests/db/adapters/test_music_artist_alias_repository.py`
覆盖可选规范名解析、同名冲突、MusicBrainz ID 精确查询、别名持久化、每批查询预算及繁简处理顺序；未确认或服务不可用时保留原署名。

`tests/chain/subscription/test_subscribe_media_id_conflict.py` 与 `tests/integration/subscription/test_subscribe_type_conflict.py` 验证
订阅候选已识别出的媒体来源、ID 或类型冲突时直接拒绝，不以标题、别名或年份覆盖身份。
《剑来》同名真人与动漫的离线回归覆盖资源年份一致、共同首播年份及缺失年份，断言动漫
不会进入下载且共享候选不被回填；身份一致的资源和未识别出身份的标题兜底仍可下载。

普通电视剧首次下载的整包优先回归见 `tests/integration/subscription/test_subscribe_paged_search.py`：订阅没有下载记录，
且最新媒体库缺失全部目标集时，先收集所选搜索范围内的候选再尝试完整包；单页策略仍只查每个
来源的第一页。整包继续通过规则过滤、优先级门槛和种子文件完整覆盖校验，无可用整包时按集
回退。已有下载记录或媒体库已有目标集时沿用补集行为，提交前重新检查当前订阅；不会开启洗版
或写入洗版优先级。测试覆盖显式缺集列表、后页整包、不完整包和搜索期间进度变化，均隔离外部服务。
完整覆盖目标来自订阅起止集；整包含范围外剧集时只选目标集提交，例如只订阅第 5 集时整季包也只下载
第 5 集，种子集数与目标一致时仍整包提交。下载层用例见 `tests/integration/download/test_download_batch_phases.py`。
整包未通过优先级门槛而回退普通下载时，按订阅范围拆包。`tests/integration/subscription/test_subscribe_missing_scope.py`
覆盖媒体库无此剧和只有其他季两种情况，并验证单集、累计编号和断号资源只提交范围内可用的集。
断号缺失集继续等待补集。早于季首的历史集数设置保留原缺集语义，历史负数按未设置处理。
`tests/integration/download/test_download_batch_phases.py` 验证下载一季后，其他季的显式缺集仍可在本轮提交。

整包优先也约束候选分批：已收集的整包即使排序低于分集、检查点恢复后缺少临时下载地址，
也须先恢复地址并共同进入下载选择；多个整包不完整、下载失败或恢复后已不可用时才回退分集。
`tests/integration/search/test_search_scan.py` 与 `tests/integration/subscription/test_subscribe_paged_search.py` 在离线边界验证恢复、过滤和
实际下载提交的先后顺序，同时保留普通补集按可用前缀提交的行为。

同一轮分页搜索在站点冷却或时间片结束后恢复时，沿用已处理候选记录，避免无可用集数的
候选反复重取原页并占用翻页预算。`tests/integration/search/test_search_scan.py` 使用临时 SQLite、真实站点预算
和虚拟时钟覆盖秒级冷却下的连续恢复，验证剩余来源继续翻页、末页候选处理后正常收尾，
且未收录缺集仍保留。新一轮搜索或缺集范围扩大时重新评估候选；旧检查点缺少该记录时兼容恢复。

### 自动订阅刷新排程

`tests/application/subscription/test_subscription_refresh_schedule.py` 使用虚拟时间验证每天 32 个白天与 4 个夜间时间片、
跨日与夏令时、不同实例及站点偏移、启动错峰、漏触发合并、限流、失败退避和重启恢复。
`tests/integration/subscription/test_subscription_refresh_poll.py` 与 `tests/integration/torrent/test_torrents_refresh_concurrency.py` 使用合成站点、
真实线程屏障和隔离缓存，验证慢站不阻塞健康站点、同站互斥、并行缓存合并、人工识别修正保留、
成功空页与失败区分、匹配失败恢复、五分钟匹配合并及跨轮次事实恢复，以及保存失败后仍等待已接受工作结束。
`tests/integration/scheduling/test_scheduler_cache_expiry.py` 验证自动模式分钟扫描与 RSS 原周期，
`tests/integration/scheduling/test_scheduler_lifecycle.py` 验证刷新取消后仍保留 Scheduler 所有权直至同步线程退出。
这些用例不访问站点、下载器或真实数据库；不能替代真实站点的流控与响应验收。
排程行为与持久化边界见[自动订阅刷新排程](subscription-refresh.md)。
新增排程策略和轮询 owner 两个模块，因此三个启动入口的模块数快照各增加 2；
仅更新该结构事实，原冷导入耗时记录与 3000ms 上限保留，生命周期组件集合及释放要求不变。

### 站点 RSS 补全和续期

`tests/integration/site/test_rss_recovery.py` 离线回放 RSS 自动补全和续期：真实 HTTP 响应真假语义、HTML 包装的
明确过期提示、合法空订阅与登录页区分、相对地址、重复筛选参数和完整认证值替换，
以及 CookieCloud、手工更新事件和登录更新入口。虚拟时钟验证失败退避、每日通知去重与
配置变更后的即时重试；真实线程屏障验证同站合并且不阻塞其他站点，验证资源直接供同轮使用。
`tests/integration/site/test_site_repository.py` 在临时 SQLite 中验证新链接提交、NULL 条件比较、并发配置修改
及删除重建的保护，并验证 Oper 仍由调用方决定提交或回滚。测试不使用真实凭据、不连接站点，
专站页面变更及真实账号续期仍需对应站点验收。

### 站点流控

本地流控等待由实际拒绝原因决定：访问间隔不足只等待间隔，计数配额耗尽才等待计数窗口。
资源包说明包含上次访问时间时扣除已过去的时间，并保留一秒边界余量；原因未知时沿用保守窗口，
时间缺失或无效时等待该规则全长。`tests/integration/search/test_search_site_throttle.py`、`tests/integration/search/test_search_scan.py`
和 `tests/integration/subscription/test_subscription_site_budget.py` 覆盖两类限制同时配置、剩余时间、时间异常与共享预算，
验证短冷却不累计长冷却止损，也不会提前关闭优先站点。
自动分页未实际发出请求时，共享预算取消完整请求间隔的预约，只保留实际剩余冷却；
真实成功请求仍保留最小间隔。该收口使用临时 SQLite 验证跨订阅可见的预算时间和租约释放。

全集洗版（`best_version=1`、`best_version_full=1`）的主动搜索始终使用洗版规则组，
包括尚无下载记录或仍有缺集的订阅；未通过洗版规则的整包不会回落到普通订阅规则组。
订阅显式指定的规则组仍优先。分集洗版中从未下载的剧集继续使用普通订阅规则。
`tests/integration/subscription/test_subscribe_paged_search.py` 覆盖无记录、部分及全部已下载、整季标题与显式集数包，
验证只有符合洗版规则的完整包能够提交；没有合格候选时，不写下载事实或提升洗版优先级。

种子下载重试的离线边界见 `tests/integration/torrent/test_torrent_download_retry.py`：普通 GET 在网络失败、
403/5xx、空响应或无法解析的响应后最多重试两次，退避为 1、2 秒。签名链接刷新、换票地址、
首次下载确认按 HTML 表单语义读取控件，兼容单双引号、属性顺序、空 action 和提交按钮；
仅向同来源的下载端点提交一次 POST，使用确认页地址作为 Referer。HTTP 429、JSON `message` / `msg` 或 HTML 频控页明确提示限流时，
停止短退避重试并在通知中保留原因，不把限流响应交给种子解析器或写入无效地址缓存。

`tests/integration/site/test_site_request_throttle.py` 验证搜索、换票、取种子、重定向和确认 POST 共享站点的
`limit_seconds`、`limit_interval`、`limit_count`，不同 API 主机按原站点 ID 共用额度。
HTML `Request frequency limit, please try in N seconds` 按 N 秒冷却整个站点；冷却期间
不再请求或刷新签名，并保留原文到通知和下载失败记录。虚拟时钟、并发许可和异步取消用例
验证实际请求起点，缓存命中不消耗额度。无需要集数的拆包继续复用已验证的种子内容，
不会被记录为资源下载失败；缺集变化后仍可立即选用缓存中的集数。
测试替换 HTTP 端口与等待，不访问真实站点。
瞬时状态不会写入 24 小时无效链接缓存；订阅记录的泛化“下载种子内容为空”使用 1 小时冷却，
明确资源失效仍保留 24 小时冷却。每日下载配额耗尽冷却 24 小时，覆盖站点时区差异；
短期限流至少冷却 1 小时，提示等待更长时按提示延长。准备流程通过单次失败回调把限流原因
交给持久化冷却，避免统一的空内容错误覆盖它；签名链接遇到明确限流也不刷新重试。
此策略不追溯修改已经写入的失败记录。
种子内容耗尽重试仍无效或首次下载确认仍返回无效内容时，加入现有 24 小时下载失败黑名单；
下载链再次遇到该地址直接跳过请求和通知。黑名单保存原始资源地址，不使用重定向目标；
短期签名资源在下载链中屏蔽原始 enclosure，不将临时请求地址写入无效缓存。
订阅持久化保留具体失败原因，无效种子使用 24 小时资源冷却，避免重启后每小时重复通知。
网络异常、空响应、403/5xx 和限流仍沿用瞬时重试与流控规则，不因本次修改加入内容无效黑名单。
换票失败与换票所得临时地址的无效响应不证明原种子损坏，均不写入无效地址缓存。
`tests/integration/download/test_indirect_download_failure_reason.py` 覆盖旧配方无响应、HTTP 错误、结果缺失、
成功标志失败及临时地址的非种子内容：日志、通知与准备/完整包/拆包冷却保留
“换票失败”或“临时下载地址失效”分类，并使用现有 1 小时瞬时冷却。
换票诊断包含 HTTP 状态、有限错误字段摘要及是否携带 Cookie，不输出凭据或完整签名 URL。
再次调用可重新换票，但不增加自动换票重试次数；明确限流仍优先沿用站点窗口，
直接链接真实损坏种子的 24 小时黑名单与已经写入的旧冷却记录保持不变。
下载器确认原样复用已有任务（没有追加文件）、本次提交记不下任何集且整包全部媒体文件明细已记录时，按资源指纹登记
7 天提交退避，指纹包含订阅 ID 与下载器范围；追加了文件或带集数的提交都不登记，以免挡住扩大范围后的补集。退避只压制
该订阅往该下载器重投该资源，订阅不会被判定完成或失败，仅订阅来源写台账，冷却跳过日志转述台账中的原因。见
`tests/integration/torrent/test_torrent_download_retry.py` 与 `tests/integration/download/test_downloader_submission.py`。
整包退避指纹不包含解析种子后补齐的集数，下一轮搜索仍能命中；普通失败仍按原有集数指纹隔离。

换票资源的跨批次复用见 `tests/integration/download/test_download_resource_cache.py`：种子成功解析后，
本地 `torrents` 缓存以站点资源身份、原始换票请求和 Cookie 的摘要保存内容，命中后
不再换票。缓存沿用种子目录的清理周期；损坏或清理后重新获取，缺少稳定身份时不共享。
测试覆盖十二轮无需要集或无法识别集数、缺集变化后的即时选中、站点与凭据隔离，
以及完整包和拆包保留每日限流原因并采用 24 小时冷却。缓存不保存缺集判断，
当前识别词和允许集数仍在每批重新应用。

## CUE 内容签名回归

`tests/integration/music/test_album_cue_cache_signature.py` 在同步及异步目录识别中等长改写真实 CUE 文件，
恢复原 mtime，断言重新请求专辑匹配且使用新曲目。夹具使用不登记单例的专用真实 owner
和私有目录缓存，不替换已有 MediaChain 实例或类缓存。

## 自隔离：用了什么，就还原什么

`tests/integration/workflow/test_workflow_safety.py` 使用真实工作流 manager、执行器和节点线程模拟同 ID 重跑、
终态事务阻塞与失败，确保准入之前没有 reset/start，真实结束和最终落盘之前不释放 owner。
虚拟时钟验证普通同步动作超时、循环等待截止与协作取消；单节点无边图可执行，坏 DAG 保存和运行均拒绝。
`tests/integration/security/test_security_user_boundaries.py` 覆盖管理权限、已有/未落库会话隔离、用户名回收、
旧记录恢复、缓存授权以及管理员续聊保留原归属和实际执行人。
图片代理测试通过真实组合根 HTTP Adapter 和 MockTransport 验证跳转在请求前拒绝，
事件契约/SDK 测试同时验证诊断无原始输入和嵌套快照隔离，均无需外部网络。

`tests/integration/event/test_event_dispatch_snapshot.py` 使用真实线程池闸门和跨线程提交间隙验证事件关闭结算。
同步、异步处理器正常返回、抛错或取消时，均先移除自己的 owner 登记，再发布完成信号，
使关闭等待者不会被已完成但仍登记的句柄唤醒。同步完成观察者在通知调用栈中检查登记表；
异步用例暂停提交线程在释放生命周期锁与登记完成回调之间的位置，处理器仍在真实事件循环中执行。
尚未启动的异步提交取消也须清理登记、关闭原协程，并保留处理器内部停止时不等待或取消自身的语义。

用例若修改了**进程级状态**——`sys.modules` 桩、单例（`Singleton._instances`）、`lru_cache`、环境变量、`settings` 字段——必须在用例或模块结束时还原。pytest 一次性导入全部测试模块，未还原的污染会扩散到后续用例，产生“单独跑过、一起跑挂”的测不准现象。

正确姿势：

- 上下文管理器（`with patch(...)`）、`setUp` + `addCleanup`、或方法内 `patch`，退出即还原。
- 模块级需要的桩用上下文包住 import 段，import 完即还原。

反模式（**评审应拒绝**）：

- 模块顶层 `sys.modules["x"] = stub` 且不还原。
- 桩掉 `requirements` 里**真实可用**的第三方包（如把 `cn2an.an2cn` 换成 `str`），导致被测行为漂移；真包能用就用真包。
- 依赖测试执行顺序。

## 编写新测试：强制 pytest 原生

新增测试**一律** pytest 原生风格，评审不接受新写的 `unittest.TestCase`：

- 文件名 `test_*.py`，按下述责任域归属，不再新增根目录平铺文件。
- 函数式用例 `def test_xxx():` + 普通 `assert` + pytest fixture，不用 `self.assertXxx`。
- 涉及外部服务一律 mock（见上）。
- 异常断言用 `pytest.raises`，参数化用 `@pytest.mark.parametrize`。

```python
import pytest

from app.schemas.types import MediaSource

@pytest.fixture
def sample_meta():
    """
    构造一条可复用的识别元数据。

    :return: 包含示例标题和年份的媒体识别输入
    """
    return MetaInfo(title="示例 (2020)")

def test_recognize_prefers_explicit_identity(sample_meta, monkeypatch):
    """
    验证指定媒体来源与原生标识时优先精确识别。

    :param sample_meta: 待识别的示例媒体输入
    :param monkeypatch: 隔离外部查询并在用例结束后恢复的测试夹具
    """
    monkeypatch.setattr(SomeClient, "fetch", lambda *a, **k: FAKE_MOVIE)
    result = recognize(
        sample_meta,
        media_source=MediaSource.TMDB,
        media_id="123",
    )
    assert result.media_source == MediaSource.TMDB
    assert result.media_id == "123"
```

## `unittest → pytest` 演进路线：改到即转

当前套件采用 pytest 原生风格。若后续回迁历史代码时遇到 `unittest.TestCase`，
pytest 仍可运行，但应遵守改到即转的规则，不为转换单独扩大业务变更范围：

- **新测试**：直接 pytest 原生（见上）。
- **存量**：当你因别的原因改到某个 `TestCase` 文件时，**顺手**把它整文件转成 pytest 原生，并跑一遍该文件确认行为不变。
- 不为转换而转换：没有改动需求的文件可暂时保留 `TestCase`。

常见转换对照：

| unittest | pytest 原生 |
| --- | --- |
| `class T(unittest.TestCase):` + 方法 | 模块级 `def test_xxx():` |
| `self.assertEqual(a, b)` | `assert a == b` |
| `self.assertTrue(x)` / `assertFalse(x)` | `assert x` / `assert not x` |
| `self.assertIn(a, b)` / `assertNotIn` | `assert a in b` / `assert a not in b` |
| `self.assertIsNone(x)` / `assertIsNotNone` | `assert x is None` / `assert x is not None` |
| `self.assertRaises(E)` | `with pytest.raises(E):` |
| `setUp` / `tearDown` | fixture（`yield` 前为准备、后为清理）|
| `setUpClass` / `tearDownClass` | `@pytest.fixture(scope="class")` 或模块级 fixture |
| `@unittest.skipIf(c, r)` | `@pytest.mark.skipif(c, reason=r)` |

## 测试归属与生命周期

单一责任域的测试对应生产代码的 owner；跨模块协作按被验证的业务不变量归入
`integration/<业务域>/`，不要按审查批次或缺陷编号持续建立补充文件。

```text
tests/
├── domain/<能力>/test_*.py          # 纯业务规则
├── application/<能力>/test_*.py     # 用例与端口边界
├── adapters/<能力>/test_*.py        # 外部协议与具体 I/O
├── integration/<业务域>/test_*.py   # 跨模块事务、恢复和生命周期
├── contracts/                      # 架构与兼容契约
├── tooling/                        # 测试工具自身的行为
├── support/                        # 确有跨文件消费者的共享设施
└── fixtures/                       # 回放数据与已审核基线
```

其他单一 owner 沿用源码层名，如 `agent/`、`api/`、`runtime/`、`db/`、`chain/`、`modules/`、`startup/`。
目录导航见 [tests/README.md](../tests/README.md)。根目录只保留统一入口、包说明和隔离引导，
禁止新增或恢复平铺测试文件。移动测试时同步路径引用、耗时键和门禁扫描，
对比 pytest 收集清单及分片并集，不保留导入新测试的旧路径壳文件。
单文件辅助函数就地保留，同域 fixture 放局部 `conftest.py`，确有复用的工厂与替身才提取到
同域 `support` 或 `tests/support/`。禁止从 `test_*.py` 导入辅助函数，避免导入即注册另一套测试。

每次修改测试都检查以下生命周期决定，并在 PR 的测试维护栏说明依据：

- **扩充**：先查已有入口、输入和失败路径；优先扩充已有测试或参数表，说明新增用例能发现什么尚未覆盖的错误。
- **合并**：入口、输入、fixture、参数化及执行前状态一致，保留用例包含全部断言时可合并。同输入的断言子集并入更完整用例；不能只比较函数名或覆盖率。
- **退役**：重复测试注明保留的等价覆盖；行为随功能明确下线时注明撤销的契约，同时清理专属 fixture、辅助代码和文档引用。迁移、SDK 和旧插件兼容不能仅因年代久远退役。
- **保留**：同步与异步、冷启动与重置、清理前后、迁移前后、平台及可选依赖条件可能独立；相同函数体只是候选，不自动删除。没有直接 `assert` 也不等于空测试，`pytest.raises`、辅助断言、round-trip 和导入成功均可能是有效契约。
- **验证**：运行受影响文件，核对参数化收集项及生产代码行/分支覆盖；共享脚手架或跨域清理运行全量。不降低基线、不新增 skip，也不以减少文件数替代行为验证。

规范文档只维护长期约定，不再随每次缺陷修复追加回归流水账；场景和复现依据写入所属用例、
issue 或 PR。不为文档标题、自然语言措辞和内部变量名新增精确字符串断言；机器执行的配置、
公开协议和稳定安全约束仍应保留契约验证。

```bash
# 只读清点并检查完整测试树的目录和依赖，不自动删除候选
uv run --locked --no-sync python scripts/testing/maintenance.py > test-maintenance.json
# 同时输出相对实际 PR 基准的文件增删清单
uv run --locked --no-sync python scripts/testing/maintenance.py --base upstream/v3
```

PR 的 architecture job 运行同一全量维护检查并上传报告，Git base 只用于变更摘要，
不能因某个平铺路径或跨测试导入曾出现在基准中就恢复它，不维护例外基线。
函数定义数不等于参数化后的用例数；候选报告不证明语义重复。每月由相关模块维护者
结合报告及成功 CI 的逐文件/逐用例耗时审查热点、偶发失败和过期 fixture，把清理放入对应业务变更
或独立维护 PR。不规定增删比例、数量上限或删除配额，也不要求为每条文字规范再写一个测试。

## 插件发布快照与并发回归

`tests/integration/plugin/test_plugin_startup_sync.py` 保留启动同步线程、同步安装桥接、Gateway、安装命令和
插件生命周期，验证批量恢复沿用同一启动事务，并按顺序完成安装与加载。市场、下载和
数据库端口均隔离；安装期间的外部变更仍须在副作用前拒绝，单个恢复失败后其余插件
继续处理，全部完成后才释放事务执行权。用例同时验证镜像内置实例保持运行。

`tests/integration/plugin/test_plugin_publish_snapshot.py` 固定读取快照，并在 package 返回后确定性推进远端引用，
断言非强推冲突保留并发作者更新；自动初始化新仓后必须重新固定、读取和合并，不能把新主分支
当空仓库。测试只替换 GitHub I/O，保留真实文件读取、清单合并与 Git Data 请求构造。

## 排查测试问题

- **收集报错（collection error）**：多为 import 期副作用或顶层桩污染。优先改成真实 import（conftest 已隔离临时库，真实 `settings`/helper 可加载）+ 方法内 patch，而不是靠事后还原（收集期污染发生在 import 那一刻，事后还原太晚）。
- **检测真实网络泄漏**：进程级挂一个 `socket.getaddrinfo` 探针记录非本地出站主机，跑目标用例即可定位是谁在联网：

  ```python
  import socket
  _orig = socket.getaddrinfo
  hits = []
  def _spy(host, *a, **k):
      """
      记录非本地主机的地址解析请求。

      此探针只记录请求，仍调用真实解析函数；运行用例前须完成外部依赖隔离。

      :param host: 待解析的主机名或地址
      :param a: 原样传给地址解析函数的位置参数
      :param k: 原样传给地址解析函数的关键字参数
      :return: 原始地址解析函数的返回值
      """
      if host not in ("127.0.0.1", "localhost", "::1"):
          hits.append(str(host))
      return _orig(host, *a, **k)
  socket.getaddrinfo = _spy
  # 跑用例后断言 hits 为空
  ```

- **测试间污染（测不准）**：定位被改而未还原的进程级状态（单例 / `lru_cache` / `sys.modules` / 环境变量 / `settings`），按「自隔离」补还原。
- **怀疑用例空过**：用变异验证——临时打断对应生产逻辑（让它返回错误值），跑该用例应**失败**；若仍通过，说明断言没真正覆盖该逻辑。

## CI 与 PR

- **合并检查复用**：单测/架构与 Pylint 工作流各自保留 PR、push 和手动入口。PR 完整通过全部门禁后，末尾 `CI proof (<github.sha>)` job 记录实际验证的模拟合并提交。合并 push 只在同一工作流的最新 PR 运行完整成功、证明成功、代码树完全相同、模拟合并父提交分别等于 push 前的目标分支和 PR head 时跳过重复门禁。直接 push、强制 push、基线变化、旧工作流缺少证明、失败/未完成运行或 API 异常都执行全量；不依赖提交消息，也不把 PR 的 head SHA 当作测试的合并 SHA。标准 merge/squash/rebase 仅在上述证据一致时复用。GitHub 构建与发布工作流保持独立。
- **去重脚本验证**：`node --test .github/scripts/reuse.test.mjs` 离线覆盖成功复用及保守回退，两个检查工作流均在判定前执行。复用 job 仅持有 contents/actions/pull-requests 读取权限；没有修改分支保护设置。

- **门禁**：`.github/workflows/test.yml` 在指向 `v3` 的 `pull_request` / `push` 及手动触发时，从 `uv.lock` 同步环境。宿主架构门禁分为两个并行 job，`architecture` 运行宿主依赖、运行契约、事件政策测试和基线快照，`architecture-ratchets` 运行类型、复杂度、并发、Ruff/mypy ratchet 与启动性能检查；其余测试通过 `coverage run --parallel-mode tests/run.py --exclude-architecture-gate --shard N/6` 分到 6 个 job，一次执行同时验证单测并采集覆盖率；门禁已运行的架构测试不在分片中重复执行。每个分片都有独立进程和临时 `CONFIG_DIR`，不共用 SQLite 或进程级状态，由单一报告 job 合并后检查除 `app/plugins` 外全部 `app` Python 文件的逐文件低水位。
- **启动性能**：`scripts/startup/performance.py --check --repeat 3` 对 `app.startup.lifecycle`、`app.factory`、`app.main` 分别执行三次冷导入采样。主启动各入口的耗时上限固定为 3000ms，本次采样中位数不超过 3 秒即通过，超过则失败；历史基线的中位数与最大值仅用于诊断，不改变该上限。宿主模块数量、生命周期组件集合与顺序、线程/任务释放和隔离采样无数据库连接的契约仍按原规则检查。
- **跨仓观察**：`.github/workflows/architecture-observe.yml` 每周或手工检出官方插件仓最新 `main`，使用 `--check-plugins` 比较公开导入、Hook 和动态 API 契约。它只上传 `official-plugin-architecture-report.json`，不会自动刷新 fixture；语义变化必须人工审查后显式执行 `--write-plugins`。
- **静态检查**：`.github/workflows/pylint.yml` 对指向 `v3` 的 PR、推送和手工触发运行 Pylint。PR/推送改动到的 Python 文件是硬门禁；`app/` 全量扫描保留为建议性 JSON 构建工件，存量告警不会掩盖或阻塞本次增量治理。
- **PR 本地验证**：按上文「验证范围与维护者安排」选择 contributor 默认检查或已记录的维护者安排，统一处理证据复用与失败归属；需要断点、输出顺序或测试污染诊断时使用 `--serial`。确认受影响路径与零真实出站，准确标注验证范围；本地执行安排不改变 CI 的全量验证与复用合同。
- **覆盖率门禁**：`Unit Tests with Coverage` jobs 会在 `v3` 的 PR、push 和手工触发中通过 `tests/run.py --exclude-architecture-gate --shard N/6` 并行采集覆盖率数据，`Coverage Report` 再合并全部分片并只读检查除 `app/plugins` 外全部 `app` Python 文件的逐文件低水位；已有文件覆盖率只能保持或提升，若可执行语句数减少且未覆盖行数不增加，也允许由此产生的比例下降；未覆盖行数增加仍判为回退。单独一行的 `...` 与 `pass` 一样属于无操作占位，不计入覆盖率，其他包含 `...` 的真实语句仍需覆盖。新文件必须达到至少 80%，同时上传 JSON / XML 工件。macOS 本地报告只用于诊断，不直接作为可提交基线。
- 复现 CI 使用 `uv sync --locked`；主程序运行依赖位于 `[project].dependencies`，pytest 与覆盖率工具位于默认 `dev` 依赖组。

### 音乐全局开关

音乐开关默认开启并支持即时重载。关闭场景覆盖模块/插件调度前的拒绝、音乐订阅与整理、
媒体库搜索和独立同步任务，以及网络 SDK 在创建请求前按策略阻断纯音乐站点。
`MUSIC_SITE_ACCESS_ENABLE` 默认关闭，开启后保留站点访问与账号状态刷新，音乐业务仍受总开关约束。混合站点和影视分支
保持可用；CookieCloud 不自动探测/接入新发现的纯音乐站点，也不重新激活停用站点。
`tests/application/site/test_site_access.py` 专门覆盖域名匹配与 SDK 边界，复用模块、音乐、
媒体库及调度责任域的现有测试文件扩充关闭与重开场景，不替代真实站点账号验收。
启动新增 `app.runtime.features`、`app.runtime.network`、`app.application.site.access` 三个
策略模块；仅调整三个入口的模块数结构事实，各增加 3，保留原耗时记录与 3000ms 上限。
