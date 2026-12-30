# MoviePilot 现代本地媒体库架构评估与设计方案

> [!IMPORTANT]
> **核心定位**：将 MoviePilot 本地媒体库从当前「Python 主进程内嵌模块」升级为 **「Rust 独立常驻媒体引擎（`moviepilot-media`）+ Python 业务胶水与插件宿主（`moviepilot-backend`）」** 的双进程协同架构。把虚拟库（跨存储 VFS）、`.strm` 兼容、智能 302 直链分流与受控流代理网关、网盘防风控治理、多端实时播放租约控制（Issue [#8162](https://github.com/jxxghp/MoviePilot/issues/8162)）及 Emby 播放器协议生态兼容沉淀为 Rust 引擎的内建基础能力；同时通过稳定的 `app.sdk` 契约向 Python 插件生态开放完整扩展面。

---

## 一、背景、核心诉求与架构原则

### 1.1 背景与痛点触发
MoviePilot v3.4 引入内建本地媒体库（`MoviePilot Local`），打通了「订阅—下载—整理—刮削—浏览—播放」闭环，但在实际运行与社区演进中暴露出四类结构性瓶颈：
1. **Python 主进程内存水位与流转发压力**：连续多轮媒体库刷新后，后端进程 RSS 呈阶梯式抬升（实测 4 轮增量刷新后基线从 `507 MiB` 升至 `682 MiB`，刷新期峰值达 `~840 MiB`）且难以回落；同时单进程（`API_WORKERS=1`）承担了本地磁盘、SMB、网盘与 `.strm` 的全部视频字节流转发。
2. **主程序与观影会话故障域耦合**：插件热重载、重型订阅/工作流执行、主程序重启或异常会直接中断家庭成员正在进行的观影；媒体探测与转码子进程争用也直接影响主程序响应。
3. **插件生态无法接入媒体库与播放控制（Issue #8162）**：社区迫切需要基于插件定制自己的媒体库（如家庭家长控制：起播前按成员/时段准入拦截 + 播放中配额耗尽立即停播，且须阻止客户端把已缓冲数分钟至数十分钟的片段继续播完；以及自定义首页动态栏目、多重评分角标、弹幕字幕等），目前缺乏公开扩展点与跨端实时停播机制。
4. **现代媒体库基础能力与第三方播放器生态缺位**：传统媒体服务器时代依赖外挂 302 反代、满盘生成 `.strm` 文件、网关改写 JSON 拼凑虚拟库的历史补丁，在自建现代媒体库中应收敛为原生基础能力；同时需原生兼容 Emby 客户端协议生态，直接服务 Infuse、VidHub、SenPlayer、Forward、Hills、Kodi 等第三方播放器。

### 1.2 四条架构设计基线
1. **数据面下沉 Rust，策略面保留 Python**：高频、高并发、内存敏感的目录扫描、索引查询、流路由、转码子进程管理与播放器协议适配全部放入独立 Rust 进程 `moviepilot-media`；Python 仅做配置编排、存储凭据主控与插件生态胶水。
2. **诚实、可验证的双向故障隔离**：明确界定并兑现「`moviepilot-backend` 崩溃、业务重启或插件热重载期间，在播会话不断流、已授权客户端可独立打开媒体库浏览与播放；`moviepilot-media` 重启或异常期间，MP 站点、订阅、下载、整理、通知与其他插件零阻塞降级」。
3. **现代媒体库能力内建化（First-Class Built-ins）**：统一虚拟媒体目录（免落盘 `.strm` 直挂网盘 + 存量 `.strm` 兼容 + 跨存储多版本归并）、智能 302 直链/代理网关、网盘读取风控限流、播放租约治理与 Emby 协议门面均为底座原生能力。
4. **插件生态「能力深度开放、运行时松耦合」**：插件开发者继续 100% 使用纯 Python 与 `app.sdk` 开发，通过「低频控制点准入调用 + 声明式视图/元数据物化叠加 + 异步持久事件流」扩展媒体库，保证浏览与字节流热路径零 Python 回调。

---

## 二、现有本地媒体库（v3.4.1）源码级架构评估

以下结论均对照当前最新代码基线核验（后端 `MoviePilot` `v3.4.1`、前端 `MoviePilot-Frontend`、原生客户端 `MoviePilot-App`、原生加速库 `MoviePilot-Rust` 及官方插件仓 `MoviePilot-Plugins`）：

### 2.1 刷新期内存峰值与高水位驻留的结构性成因
- **单次变更的重建成本仍与分库总规模强相关**：
  - WebUI 手动「刷新」在 `MoviePilot/app/startup/composition/chain.py#L243` 固定传入 `recheck_metadata=True`（设计意图为手动强制校准元数据），跳过了 `MoviePilot/app/chain/mediaserver.py#L1660` 的未变更短路。
  - 即便在定时或文件事件触发的扫描中，只要存在文件变动（或多库/`merge_group` 不满足 `mediaserver.py#L1602-L1626` 的轻量增量投影条件），`MoviePilot/app/modules/localmedia/library.py#L954-L986` 与 `#L1362-L1445` 仍需执行全分库卡片分块恢复、归并构建、分块 JSON 编码及摘要计算；本地目录快照 `directories-v1` 与 `nfo-v1`（`MoviePilot/app/adapters/system/locallibrary.py#L611-L623`、`#L2042-L2073`）亦采用整库单块 JSON 读写。
- **跨线程长生命周期对象保留与分配器页驻留**：
  - `MoviePilot/app/adapters/cache/localmedia.py#L21-L58` 的 `LiveIndexCache` 长期保留最近使用的 `_LibraryIndex` 定位表、分块映射及按需物化的全库摘要行 `_CatalogRows`（`library.py#L752-L775`、`#L1046-L1074`）。
  - 容器环境同时启用了 `LD_PRELOAD=libjemalloc.so`（`MoviePilot/docker/Dockerfile#L383-L387`）与 `PYTHONMALLOC=mimalloc`、`MIMALLOC_PURGE_DELAY=0`（`MoviePilot/docker/backend.sh#L8-L15`），并在 `sync_local()` 结束时调用 `release_task_memory()`（`MoviePilot/app/runtime/gc.py#L191-L229`）。但在大线程池（`ThreadHelper`）及目录/NFO 并发工作线程（`locallibrary.py#L1589`、`#L2061-L2066`）交替执行下，刷新高峰期分配并存活下来的索引定位对象会钉住所属分配器内存页，叠加 SQLite 连接池内存页缓存（`PRAGMA temp_store=MEMORY`），导致主进程 RSS 在多轮刷新后抬升并停留在较高基线。

### 2.2 三重持久化存储与文档漂移
- 当前本地库状态同时分布在三处：① `CONFIG_PATH/cache/local-media/` 下的双缓冲 JSON/分片文件（注：`MoviePilot/docs/local-media-library.md#L38` 记载启用 Redis 后从 Redis 读取分片，但 `MoviePilot/app/adapters/cache/localmedia.py#L82-L86` 显式传入 `local_only=True`，实际未使用 Redis）；② 主数据库中的 `localindexstate`、`localdirectory`、`localmediaentry`、`localmediaversion`（由 `MoviePilot/app/db/oper/mediaserver.py#L176-L211` 在增量替换目录时反查关联作品）及 `mediaserveritem` 兼容投影；③ 进程内 `LiveIndexCache`。
- 收敛至单一媒体库数据库时，必须完整继承现有的**目录反向归属关系、分库/合并组代际原子发布与离线分库保护语义**（`library.py#L2821-L2830`）。

### 2.3 全量媒体字节流穿行 Python 与网盘高频 API 调用
- **缺乏直链分流与本地零拷贝下放**：`MoviePilot/app/api/dependencies/locallibrary.py#L176-L207` 仅向客户端返回单一 `mp_proxy` 路由（未复用外部媒体服务器在 `MoviePilot/app/application/playback.py#L584-L651` 已具备的多路由 `playback_routes` 契约）；Nginx 配置（`MoviePilot/docker/nginx.common.conf#L55-L73`）仅关闭了通用 `/api` 缓冲而无文件直出分流。本地磁盘、SMB、Rclone、115、阿里云盘与公网 `.strm` 的**全部音视频字节**均以 `256 KiB`/`64 KiB` 分块穿过 Python 同步生成器（`MoviePilot/app/adapters/mediastream.py#L788-L905`、`#L1159-L1259`）。
- **网盘每次 HTTP Range 请求重复查询与签链**：播放 115 或阿里云盘媒体时，每次 Range 请求都会依次触发 `library.py#L1997-L2005`（远端文件校验）、`dependencies/locallibrary.py#L118-L129`（再次查询远端文件）以及 `mediastream.py#L1110-L1126`（重新调用 `get_file_stream_url` 获取下载直链），无短时单飞缓存；播放器快速拖动进度条时极易触发网盘接口限流与风控。
- **私网 `.strm` 拦截与 SMB 单锁串行**：`dependencies/locallibrary.py#L252-L269` 解析 `.strm` 时传入空主机白名单 `configured_hosts=set()`，触发 `mediastream.py#L395-L410` 的 SSRF 防护对所有局域网私有地址返回 HTTP 501；SMB 读取则受实例级共享锁 `_stream_io_lock`（`MoviePilot/app/modules/filemanager/storages/smb.py#L235`、`#L1007-L1011`）串行限制。

### 2.4 `ffprobe` / `ffmpeg` 子进程池争用与取消边界
- `locallibrary.py#L64-L91` 全局仅设 1 个探测槽位（`_PROBE_SLOTS=1`）与 2 个渲染槽位（`_RENDER_SLOTS=2`，等待超时 3 秒），其中前台起播探测与最长 25 秒的全文件关键帧扫描 `boundaries`（`#L2490-L2509`）共用唯一探测槽位。
- 本地相同分片虽有 `_RenderedMedia`（`#L94-L159`）做并发合并与 32 MiB 短期缓存，但底层采用同步 `subprocess.run`（`#L2698-L2711`，最长 45 秒），当所有请求该分片的客户端均已断开（如连续拖动进度条）时，无法提前中止在途 `ffmpeg` 进程。

### 2.5 插件能力封闭与跨端实时停播断层（Issue #8162 核查）
- **本地库硬编码跳过插件扩展**：`MoviePilot/app/runtime/extensions/module/dispatcher.py#L33-L55` 将 `MoviePilot Local` 强制路由至宿主 `LocalMediaModule`；流地址、播放会话、进度上报与局部刷新等模块契约均设为 `public_to_plugins=False`。虽然 `MoviePilot/app/chain/mediaserver.py#L1364-L1381` 在进度落库后会广播 `EventType.WebhookMessage(channel="local")`，但出于隐私保护刻意剥离了成员身份、标题与会话上下文，且无起播前拦截链与主动终止会话 API。
- **内容流未绑定活跃会话治理**：`dependencies/locallibrary.py#L205-L235` 在获取播放清单时调用 `history.begin` 生成会话号，但实际取流端点 `LocalStream.content` 完全忽略 `_session` 参数，也未接入 `PlaybackSessionRegistry`。
- **Web 与三端原生 App 缺乏实时停播闭环**：
  - **Web 端（`MoviePilot-Frontend`）**：视频播放页 `/media-library/play` 使用 `layouts/blank.vue` 在独立标签页打开（`src/router/index.ts#L357-L386`），未挂载通知组件；且后端 `/api/v1/system/message` SSE 基于进程级单队列破坏性弹出（`MoviePilot/app/application/messaging/message.py#L2127-L2150`），多用户/多标签页竞争消费，不能承载定向控制指令。此外，播放页暂停期间无周期请求，暂停超过 30 分钟会导致 `resource_token` Cookie 过期；音频迷你播放器 `LocalAudioMiniPlayer.vue#L218-L222` 亦未透传 `403` 业务拒绝文案。
  - **三端原生 App 与 TV 端（`MoviePilot-App`）**：iOS/tvOS、Android/Android TV、HarmonyOS/鸿蒙 TV 播放期间均不保持后台 SSE；起播 `stream-info` 返回业务 `403` 时，三端均将错误转换为通用“无法获取播放流”硬编码提示（`MediaPlaybackController.swift#L561-L579`、`MoviePilotRepository.kt#L9641-L9648`、`MoviePilotRepository.ets#L8940-L8945`）；播放期进度上报队列收到 `403` 仅丢弃或留存队列，无反向停止播放器的控制通路；仅断开流连接时，客户端会继续播完本地已缓冲的数十至上百 MiB 数据（Android `MpvPlaybackEngine.kt#L269-L283` 异常结束时还可能先触发软解重试）。

---

## 三、总体目标架构：进程拓扑、路由隔离与双向免死边界

### 3.1 总体进程与流量拓扑

```mermaid
flowchart TB
    subgraph Clients["多端播放器生态"]
        MPWeb["MP Web 前端 (Vue 3 浏览与影院播放器)"]
        MPApp["MP 全原生客户端 (iOS / Android / HarmonyOS / TV)"]
        EmbyPlayers["第三方 Emby 生态播放器 (Infuse / VidHub / SenPlayer / Kodi)"]
    end

    subgraph HostEnv["MoviePilot 运行环境 (同运行 UID/GID，独立生命周期托管)"]
        Gateway["统一入口网关 (Docker: moviepilot-nginx | 裸机: 独立轻量网关/双端口)"]

        subgraph MediaDaemon["moviepilot-media (Rust 独立常驻进程 · 可选直监听 :8096)"]
            PublicSock["公共媒体 HTTP 监听器 (media-public.sock / :8096)"]
            NativeFacade["MP 原生媒体门面 (/api/v1/library/*)"]
            EmbyFacade["Emby 播放器兼容门面 (/emby/* + WebSocket)"]
            EngineCore["核心媒体引擎 (VFS 虚拟目录 · 播放租约执行器 · 302/受控流代理网关 · 网盘限流器)"]
            InternalSock["内部管理与控制监听器 (media-internal.sock, 0600)"]
            LibraryDB[("CONFIG_DIR/media/library.db (SQLite WAL 单写者 + FTS5)")]

            PublicSock --> NativeFacade
            PublicSock --> EmbyFacade
            NativeFacade --> EngineCore
            EmbyFacade --> EngineCore
            InternalSock <--> EngineCore
            EngineCore --> LibraryDB
        end

        subgraph MediaWorkers["按需短命媒体子进程组 (独立进程组 PGID · 引用计数取消)"]
            FFmpegPool["静态 ffprobe / ffmpeg (探测池 · 预览帧 · HLS 分片池)"]
            OfflineWorker["离线分析短命工人 (片头片尾检测等，用完即退)"]
        end

        subgraph PyHost["moviepilot-backend (Python 单进程 · 业务胶水与插件宿主)"]
            CoreBiz["站点 / 订阅 / 下载 / 整理 / 登录认证 / 外部媒体服务器"]
            MediaGlue["MediaEngineGlue (持久双向控制通道 · 存储签链 · 快照同步 · 熔断降级)"]
            Plugins["V3 插件生态 (app.sdk.media_library)"]
            MainDB[("主数据库 user.db / PostgreSQL")]

            CoreBiz --> MediaGlue
            MediaGlue <--> Plugins
            CoreBiz --> MainDB
        end

        Gateway -->|"/api/v1/library/* , /emby/* , 旧流直通分流"| PublicSock
        Gateway -->|"/api/v1/* (含保留的 /api/v1/media/* 识别刮削)"| PyHost
        EngineCore -->|"受控拉起 / 本机单次令牌环回流"| MediaWorkers
        InternalSock <-->|"私有 UDS / 命名管道双向控制与事件流"| MediaGlue
    end

    MPWeb --> Gateway
    MPApp --> Gateway
    EmbyPlayers -->|":3000/emby 或局域网直连 :8096"| Gateway
    EmbyPlayers -.->|"可选直连 :8096"| PublicSock
```

### 3.2 独占路由命名空间与双监听器物理隔离

> [!WARNING]
> 现有后端 `MoviePilot/app/api/routers.py#L86-L87` 已占用 `/api/v1/media/*` 承载媒体识别、刮削与分类接口（tvOS 客户端亦依赖 `/api/v1/media/source` 刷新资源 Cookie），**严禁将 `/api/v1/media/*` 重定向至 Rust**。

1. **清晰的路由归属切分**：
   - `/api/v1/library/*`（**新增，Rust 独占**）：承载本地媒体库独立启动引导（`bootstrap`）、浏览、检索、详情、播放清单、直链/Range/HLS 取流、字幕/弹幕/章节、进度续租与按需控制连接。
   - `/emby/*` 及可选独立端口 `MEDIA_EMBY_PORT=8096`（**新增，Rust 独占**）：承载第三方 Emby 播放器协议与 `/embywebsocket`（Nginx 显式配置 WebSocket `Upgrade`、SSE 禁缓冲及静态图片扩展名防抢占规则）。
   - `/api/v1/media/*`（**Python 保留不变**）：继续服务 TMDB/音乐识别、刮削与分类业务。
   - `/api/v1/mediaserver/*`（**平滑兼容层**）：Nginx 通过 `map $arg_server` 将携带 `server=MoviePilot Local` 的只读流资源请求（`stream`、`chapter-image`、`stream-subtitle`、`stream-lyrics`）直接分流至 Rust `media-public.sock`，使旧版客户端在播放期同样享受零 Python 字节转发；其余聚合与 `POST` JSON 兼容接口保留在 Python 经内部 IPC 转发至 Rust。
2. **双 Socket 物理隔离与双向 IPC**：
   - **公共媒体 Socket（`media-public.sock`）**：仅挂载面向客户端的 `/api/v1/library/*` 与 `/emby/*` 路由，供 Nginx 反代访问，物理上不含任何内部管理端点。
   - **内部管理与回调通道（`media-internal.sock`，权限 `0600`；Windows 采用本机环回 + 启动期 `0600` 随机密钥文件）**：承载 Python → Rust 的配置快照下发、目录增量入库、查重与备份指令；同时由 Python 启动后建立一条**持久双向控制复用流（或反向内部 UDS `backend-media-cb.sock`）**，供 Rust 在起播拦截、轨道解析与网盘签链时反向调用 Python，消除单向客户端无法反向寻址的问题。

### 3.3 进程生命周期脱钩与全平台托管（兑现真隔离）
当前源码中存在三处会破坏进程隔离的连带重启逻辑，须作为底座改造一并修正：
1. **容器内重启与更新拆分**：
   - 修正 `MoviePilot/app/runtime/state.py#L209-L223`：普通「系统重启」与插件重载**仅重启 `moviepilot-backend`**，不再连带重启 `moviepilot-nginx`（仅当 Nginx 配置变更时执行 `nginx -s reload` 优雅排空旧连接），确保直通 Rust 的在途播放流不断开。
   - 修正 `MoviePilot/docker/update-worker.sh#L47-L57`：应用内热更新后端代码时仅重启 `moviepilot-backend`；仅当 `moviepilot-media` 二进制校验和变更时才重启媒体引擎（整容器镜像重建属于正常维护窗口）。
   - 容器健康检查拆分为网关探活与各子服务独立状态呈现，并对 FFmpeg 子进程并发、内存缓存上限与文件描述符施加配额，避免单侧峰值引发整容器 OOM。
2. **无容器（裸机 / Windows / macOS / Linux）部署托管**：
   - 修正 `MoviePilot/scripts/local_setup.py#L250-L282` 中前端网关 `service.js` 在 Python 健康检查失败时执行 `process.exit(1)` 自杀的行为——网关保持常驻并将 `/api/v1/library/*`、`/emby/*` 直通本机 `moviepilot-media`。
   - Windows 安装包（结合 Job Object 管控转码子进程）、macOS `launchd`、Linux `systemd` 统一由宿主启动器并列托管两个同级进程；源码开发模式支持一条命令自动拉起或复用已运行的 `moviepilot-media`。
   - 修正 `MoviePilot/app/startup/lifecycle/__init__.py#L411-L418` mDNS 固定广播内部后端 `PORT`（3001）的问题，改为广播实际对外可达入口端口（支持管理员覆盖外部反代地址）。

### 3.4 客户端独立启动与「身份签发 / 媒体校验分离」
1. **解耦前端与 App 的启动阻断链**：
   - 当前 Web 路由守卫（`MoviePilot-Frontend/src/router/index.ts#L452-L465`、`src/utils/initialization.ts#L11-L39`）在新建播放标签页时强依赖 Python `/api/v1/login/initialization`，失败即跳转 `/service-status`。
   - **修正**：Rust 提供独立的 `GET /api/v1/library/bootstrap`（返回当前成员媒体身份、可见分库、能力版本并刷新媒体专用资源 Cookie）；Web 路由在访问 `/media-library/*` 时若 Python 暂时离线但 `library/bootstrap` 有效，直接进入本地媒体库与播放器；同步更新 `localLibrary.ts` 与三端 `LoopbackAuthProxy` 的新路由白名单。
2. **认证归属清晰切分（零密码哈希复制）**：
   - **Python 独占身份认证与签发**：账号密码校验、2FA/Passkey、Emby 首次 `AuthenticateByName` 登录校验及专用「媒体设备访问码/PIN」生成全部留在 Python。Python 登录或进入媒体库时签发**限定受众（`aud="mp-library"`）的独立媒体授权凭证**（采用持久化在配置密钥目录的 Ed25519 非对称密钥对签发，Rust 仅持公钥验签）。
   - **Rust 独立完成会话校验与续期**：Rust 验证媒体授权凭证后，自主管理媒体资源 Cookie 续期、播放租约 `lease_token` 以及持久化在 `library.db` `client_tokens` 表中的可吊销 Emby 设备令牌。
3. **诚实的 Python 离线能力矩阵**（30~120 秒后端重启/故障窗口）：
   - **100% 可用**：已授权 Web / App / Emby 设备打开媒体库、浏览、搜索、海报加载、进度记录、本地盘与原生 SMB 起播及拖动、已签发有效直链播放。
   - **明确受限（等待 Python 恢复）**：全新账号首次登录/改密/2FA、第三方 Python 存储插件的新签链请求、强管控儿童账号超出已预留额度后的新额度审批。

---

## 四、数据底座、跨升级稳定契约与流式索引

### 4.1 独立 `library.db`（SQLite WAL 单写者）与双库一致性
将本地媒体库索引与播放会话状态收敛至本机文件系统（注：SQLite WAL 严禁置于 SMB/NFS 网络挂载盘，须固定在本地配置盘 `CONFIG_DIR/media/library.db`），由 `moviepilot-media` 内部**单一写线程/Actor + 多只读连接池**独占管理：

1. **不可变成员身份与带版本 ACL 快照对账**：
   - 统一使用主库不可复用的成员身份标识（如 `notification_identity` / 不可变 `member_uid`）替代易变 `username` 作为 `watch_records`、`favorites`、`client_tokens` 与配额关联键：用户改名自动保留历史；用户删除后重建同名或同数字 ID 账号绝不继承旧数据。
   - Python 保有分库与成员权限（`media-libraries.json` 与用户表）的唯一编辑权，变更时生成单调递增 `acl_version` 快照推送给 Rust 确认落盘（权限收紧立即吊销该成员受影响分库的活跃租约）；每次 IPC 重连强制比对 `acl_version` 全量对账，彻底消除离线期孤儿数据。
2. **跨升级稳定条目 ID 与 Emby 正整数 ID 双映射（兼容 v3.4 与 Kodi）**：
   - v3.4 现有 32 位十六进制 `item_id` / `version_id` 依赖 Python `casefold()`、`MetaInfo` 规则与同名剧冲突重编号（`locallibrary.py#L581-L588`、`library.py#L281-L311`、`#L430-L446`），不可在 Rust 中靠重新哈希推导。
   - **迁移与分配契约**：升级迁移时将存量 `item_id`、`version_id` 及章节文件名关联**原样冻结导入** `library.db` 及其 `id_aliases` 表（同时只读导入 `localwatchrecord`、旧 `userconfig` `LibraryWatch.*` 及本地库专属 `mediaserverfavorite`，不混入外部媒体服务器收藏）；新入库条目分配持久化的稳定代理主键，并在改名、移动、版本增删时明确继承规则。
   - **Emby 协议数字 ID 映射**：针对 Kodi（`Emby for Kodi` 将 Item ID 存为 SQLite 整数主键）及部分第三方客户端限制，为所有作品、季、集、目录、演职员与合集持久化自增正整数 `emby_int_id`，在 `/emby/*` 接口统一按十进制数字字符串序列化输出。
3. **分库/合并组代际原子发布与查重序号对齐**：
   - 保留现有安全语义：后台扫描在候选代际（`generation`）上分批写入，完成挂载点身份校验与完整性确认后再原子切换可见代际；离线分库及所在 `merge_group` 自动保留上一有效代际，防止掉盘导致片库半空或误触发重复下载。
   - 每次整理直推入库携带单调递增 `ingest_seq`；Python 订阅查重调用 Rust 时校验 `applied_seq >= expected_seq` 且相关分库在线，若索引尚未追上刚完成的整理事件或 Rust 重启不可达，直接映射至宿主既有的 `MediaServerQueryDeferred`（`MoviePilot/app/chain/download/existence.py#L181-L240`）暂缓补缺；退役主库 `mediaserveritem` 本地投影前同步将年度报告（`MoviePilot/app/db/adapters/annualreport.py#L334-L366`）等统计消费者切换至媒体库统计接口。
4. **联合一致性备份**：
   - 宿主执行备份时，短暂挂起跨库用户/配置写操作，通过内部 IPC 调用 Rust 的 SQLite Online Backup API 导出含 `acl_version` 与事件游标的 `library.db` 快照，与主库快照（SQLite 或 PostgreSQL `pg_dump`）一并打包校验（同时在文档中向 PostgreSQL 用户说明媒体库索引与观看状态由本地 `library.db` 承载，或按需启用异步镜像）。

### 4.2 有界流式索引与中文全文检索
- **复用 `MoviePilot-Rust` 纯计算能力**：直接复用现有 `metainfo`、`metamusic`、`quick-xml`（流式零 DOM 解析 NFO），以及 `jieba-rs`、`inputx-pinyin`、`zhconv` 在写入 `library.db` 时生成**预分词检索列 + 拼音首字母/全拼列 + 简繁归一列**写入标准 SQLite `FTS5`（配合短词精确前缀索引，解决内置 `trigram` 无法匹配单字/双字中文片名的问题，无需依赖外部动态分词 `.so`）。
- **双通路入库与严格内存预算**：
  1. `TransferComplete` 事件直推目标文件与已知 TMDB 元数据，单目录事务秒级入库并追加 `item_changelog`，零全盘重扫；
  2. 周期校准采用**按单目录分页枚举 + 对象数与字节数双有界通道 + 固定大小批量事务**（防范单目录十万文件极端场景），杜绝全库对象同时驻留内存。

---

## 五、内建现代媒体库核心数据面能力

### 5.1 统一虚拟媒体目录（VFS Catalog）
所有媒体版本统一建模为带协议前缀的 `MediaSource`，彻底摆脱「必须先在硬盘生成成千上万个 `.strm` 文件才能入库」的历史包袱：
- `file://`：本地挂载目录，异步零拷贝 Range 直出；
- `smb://`：并发文件流读取（第一阶段可先经受控流桥接或成熟 `libsmbclient` 绑定并明确 GPLv3 许可证兼容，消除现有单实例全局读锁）；
- `mp-storage://<storage_id>/...`：直接挂载 MoviePilot 已接入的 115、阿里云盘、OpenList/AList、Rclone 或第三方存储插件目录，入库与详情默认通过文件名识别与旁挂 `.nfo` 合成技术规格标签（明确标注为推断规格而非已探测流能力），**零深读流探测**；
- `strm://`：完整兼容存量 `.strm` 生态；新增管理员可配置的**局域网私网目标白名单**（保留重定向逐跳 SSRF IP 校验，解决内网源报 501 问题）；
- **跨存储多版本归并（`merge_group`）**：支持「本地做种原盘 + 网盘归档版本」自动合并为同一作品下的可选版本（各版本严格隔离各自的权限、分级、字幕与章节索引，删减单一物理版本不丢失作品历史与续播进度）。

### 5.2 智能 302 直链分流与受控流代理网关（Stream Delivery Gateway）
全面复用并激活客户端已支持的 `playback_routes` 多路由契约（`strm_direct` / `mp_proxy`），按 **「存储签名约束 × 客户端能力 × 安全与管控策略」** 动态选择交付方式：
1. **原生 `302 Direct Redirect`（非受控成员播放公网网盘 / 公网 STRM 首选）**：
   - Rust 内置**单飞（Single-flight）直链缓存 `SignedUrlCache`**，缓存键严格对齐各网盘真实签名约束（账号身份 + 配置代际 + 文件标识 + 提供方实际绑定的完整 `User-Agent`/头部约束），同一文件并发拖动只触发 1 次签链，彻底终结每 Range 重复刷网盘 API 的问题。
   - **头部与隐私边界**：对需要特定 `Referer` 或固定 `User-Agent` 的直链（如阿里云盘或特定配置下的 115），若客户端（如 `MoviePilot-App`）支持 `RequiredHttpHeaders` 则下发直链与请求头，若客户端（如浏览器原生 `<video>`）无法附加头部则自动无缝切入 Rust 零缓冲代理；**凡包含内网地址、敏感令牌不可外露的 `.strm` 源，以及受控家长监管会话，一律禁止 302 直链，强制走受控代理**。
2. **Rust 异步零缓冲流代理与本地直出（`DirectStream` / `GovernedProxy`）**：
   - 本地文件采用异步 `pread`/`sendfile` 极小缓冲直出；网盘代注头部流采用 `reqwest`/`hyper` 连接池流式透传，完全脱离 Python 进程。
3. **引用计数式 `ffprobe` / `ffmpeg` 短命进程组治理**：
   - 物理隔离 `foreground_probe`（短超时 5s，服务起播）、`background_probe`（关键帧扫描与后台分析）与 `foreground_transcode`（HLS 分片渲染）三个独立信号量池，互不阻塞。
   - 保留相同分片并发请求合并（Coalescing）与有界短期缓存；每个 `ffmpeg` 运行在独立进程组（`process_group(0)`），采用**订阅者引用计数**——仅当等待该分片的**最后一个客户端连接断开**或会话被强制吊销时，立即 `killpg(SIGKILL)` 终止进程组；所有远端输入通过本机单次随机令牌环回流喂入，命令行参数与持久日志零敏感 URL 暴露。

---

## 六、播放租约与 Issue #8162 跨端实时停播完整闭环

### 6.1 核心状态解耦
严格区分五项不同生命周期的领域对象，避免混用导致离线绕过或进度覆盖：
- **清单探测（`stream-info` / `PlaybackInfo`）**：仅用于拉取线路、轨道与版本预览，不直接视同开始计费；
- **播放会话（`PlaybackSession`）**：支持同成员多设备独立并发会话（各有独立 `session_id`）；
- **播放租约（`PlaybackLease`）**：决定客户端当前时刻是否仍被授权解码与取流（携带服务端签发的 `lease_remaining_ms` 与可选 `hard_stop_remaining_ms`，离线不可用昨日进度补报续期今日租约）；
- **观看记录（`WatchRecord`）**：异步幂等保存断点与已看状态；
- **配额预留（`QuotaReservation`）**：在发放/续期租约前完成原子额度锁定，杜绝双设备同时起播超额消费。

### 6.2 四层协同实时停播机制（彻底解决缓冲续播、302 直链与断网绕过）

```mermaid
sequenceDiagram
    participant Player as "官方播放器 (Web / App / TV)"
    participant Rust as "moviepilot-media (Rust)"
    participant Py as "moviepilot-backend + 管控插件"

    Player->>Rust: "1. 请求起播授权 (stream-info + 设备/客户端画像)"
    Rust->>Py: "2. 触发 PlaybackIntercept (整链硬超时 1500ms)"
    Py-->>Rust: "3. 批准并原子预留额度 (返回 lease=60s, hard_stop_remaining, force_governed_proxy=true)"
    Rust-->>Player: "4. 签发受控代理流地址 + 租约剩余时长 (禁止不可撤销 302)"
    Note over Player: "启动本地单调时钟截止守卫 + 按需建立受控控制连接"

    loop "播放与暂停期间每 5~10s"
        Player->>Rust: "5. 心跳上报与续租 (progress + lease_token)"
        Rust-->>Player: "6. 返回续租时长或控制指令 (continue / notice / terminate)"
    end

    Py->>Rust: "7. 配额耗尽或管理员手动调用 terminate_session(reason)"
    par "四层协同立即生效"
        Rust-->>Player: "8a. 受控推送通道立即下发 session.terminate(reason)"
        Rust-->>Player: "8b. 下次心跳响应返回 terminate(reason)"
        Rust->>Rust: "8c. 数据面立即掐断在途代理 TCP 流与 FFmpeg，封禁后续 Range"
        Player->>Player: "8d. 本地租约/硬截止到期或收到指令：立即暂停、清空解码缓冲、弹出原因并禁自动下一集"
    end
```

1. **第一层（防断网与防大缓冲核心）：官方客户端本地截止守卫**：
   - Web（`play.vue`、`LocalAudioMiniPlayer.vue`）与 `MoviePilot-App`（iOS/tvOS、Android/Android TV、HarmonyOS/鸿蒙 TV 实际播放内核）在收到租约后，基于**单调时钟 + 系统休眠/后台/画中画恢复时的实际流逝时间复核**维护本地截止时刻。
   - 一旦收到终止指令、`hard_stop_remaining_ms` 到期、或断网导致租约超期未续成：**立即在播放下一帧前强制停止解码、主动销毁 `hls.js` / 清空 `<video>` 或原生解码器缓冲区、关闭本机 `LoopbackAuthProxy`、抑制软解重试与自动连播，并原样弹窗展示插件返回的拒绝/停播原因**。同时对受控成员自动禁用离线下载与外部播放器交接。
2. **第二层（管理员临时停播与温馨预警）：按需受控推送通道**：
   - **仅当当前会话受活跃管控策略约束时**才建立播放控制连接（普通无限制观影零长连接开销，且支持单连接复用或 WebSocket，彻底规避浏览器 HTTP/1.1 同源 6 连接饿死风险），实现毫秒级管理员临时停播与屏幕角落温馨提示（如*“距离今日观看结束还有 5 分钟”*）。
3. **第三层（普适续租与网络降级兜底）：5~10s 控制心跳捎带**：
   - 播放与暂停态均维持轻量心跳续租（顺带根治 Web 端暂停超 30 分钟资源 Cookie 过期断流问题），推送断开时自动降级由心跳响应送达停播指令。
4. **第四层（防篡改与第三方客户端兜底）：服务端数据面多维硬吊销**：
   - 受控成员一律强制走 `governed_proxy`（严禁下发 302 CDN 直链、原始共享路径或不可中止的整文件 `X-Accel-Redirect`）；吊销同时按 `lease_token` 与 `(member_uid, device_id, item_id)` 生效（防范第三方客户端自行拼接 `/Videos/{Id}/stream` 绕过 `PlaySessionId`），立即中断在途 HTTP 响应与关联 `ffmpeg` 任务。

### 6.3 带版本的完整策略快照（消除热重载竞态）
- 放弃易产生竞态的裸事件位图，改由 Python 在插件全部加载就绪后向 Rust 原子推送**带代际版本号的最小策略快照**（含当前是否存在播放拦截策略、受控成员集合、各受控成员离线 `fail_mode="closed"|"open"` 及快照版本）。
- **插件热重载期间**，Rust 保持上一代生效快照不清空，杜绝儿童在插件重载瞬间趁虚起播；无任何管控插件启用时，Rust 本地判定直接零 IPC 放行（`0 ms` 额外开销）；存在拦截策略时，由 **Rust 侧强制施加 1500 ms 整链硬超时**，超时或过时代际回调一律丢弃并按成员 `fail_mode` 兜底。

### 6.4 各端停播能力诚实承诺矩阵

| 客户端类型 | 起播前拒绝（展示原因） | 播放中即时清缓冲退播 | 离线/关 Wi-Fi 防续看 | 推荐受控成员默认策略 |
|---|---|---|---|---|
| **MP Web 影院与音频播放器** | 完整支持 | 完整支持（销毁缓冲并退出） | 完整支持（本地租约截止） | 默认允许 |
| **MP 原生 App（iOS/Android/鸿蒙 + 三大 TV 端）** | 完整支持（透传业务 `403` 文案） | 完整支持（终态优先于重试） | 完整支持（单调时钟 + 禁外部播放器/下载） | 默认允许 |
| **第三方 Emby 客户端（Infuse / VidHub / Kodi 等）** | 支持（`PlaybackInfo` 拒绝 + WS 消息） | 尽力下发 WS `Stop` + 立即掐断受控代理流，但**无法强制清空客户端本地已预读缓冲** | 离线下载不可控（对受控成员强制置 `EnableContentDownloading=false`） | **严格家长控制默认仅限官方客户端**（可由管理员显式开启第三方尽力模式） |

---

## 七、Emby 生态兼容门面设计（面向第三方播放器）

在 `moviepilot-media` 内建独立协议适配层 `EmbyProtocolFacade`，底层与原生 `/api/v1/library/*` 共享同一份 `library.db`、VFS、单飞直链网关、成员权限与插件策略：

1. **规范驱动与清晰许可证边界**：
   - 基于 **Emby 公开 OpenAPI v3 规范**（辅以 Jellyfin OpenAPI 交叉校验共有 DTO 结构）独立实现 Rust 序列化模型与自动化契约测试，**严禁拷贝任何 GPL-2.0-only 第三方服务端源码**，保持与 `MoviePilot-Rust`（GPL-3.0）许可证完全兼容。
2. **首批核心兼容能力与协议深坑防护**：
   - **多变体认证与路由兼容**：同时支持 `/emby/*` 前缀与可选 `:8096` 根路径（处理大小写与反代子路径）；完整解析 `Authorization: Emby ...`、`X-Emby-Authorization: MediaBrowser ...`、`X-Emby-Token` 及媒体资源 `api_key` 参数；开启 2FA/Passkey 的成员使用 MP 个人中心生成的独立「媒体客户端访问码」登录 `/Users/AuthenticateByName`；`/Users/Public` 默认返回空列表 `[]`（兼顾客户端启动探测与防账号枚举）。
   - **稳定数字 ID 与多版本/外挂字幕对齐**：对外统一输出持久化的正整数字符串 `emby_int_id`；`PlaybackInfo`（同时兼容 GET/POST）完整映射 `MediaSources`、版本专属外挂字幕索引、`RequiredHttpHeaders` 与 `DirectStreamUrl`（绝不向未授权或受控客户端暴露裸远程 `Path`）；由于 Emby 协议允许客户端自生成 `PlaySessionId`，`/Videos/{Id}/stream` 取流时必须核验服务端已登记的准入记录，未经过准入的请求在取流入口补做准入判定。
   - **增量同步双协议分层演进**：第一版聚焦 **直连模式（Direct Mode）** 实测打通 Infuse、VidHub、SenPlayer 的浏览、搜索、多版本、外挂字幕、302 直链/代理播放与进度回写；随后依托 `library.db` 统一的 `item_changelog` 变更流水表，分别按需扩展 Firecore 开源的 **`InfuseSync`（`/InfuseSync/...`，服务 Infuse 媒体库同步模式）** 与 **`Emby.Kodi.SyncQueue`（服务 Kodi 同步插件）**，对外按「客户端 × 模式 × 已验证能力」公布兼容矩阵。
3. **明确不做的历史包袱**：不实现 Emby 服务端管理后台 API（分库、用户、存储、插件统一在 MoviePilot 管理）、不实现 DLNA/UPnP、LiveTV/DVR 与 Emby `.dll` 插件加载。

---

## 八、插件生态五大标准扩展域预留（`app.sdk.media_library`）

为支撑社区「用 Python 插件打造自己的媒体库」，在 `app.sdk` 中一次性规划五类正交扩展契约，严格遵守**浏览与取流热路径零 Python 阻塞**原则：

| 扩展域 | SDK 公开契约与事件 | 典型社区插件场景 | 安全、权限与性能边界 |
|---|---|---|---|
| **1. 播放准入与实时会话控制** | `ChainEventType.PlaybackIntercept`；显式声明权限的 `EventType.LibraryPlaybackStarted / Progress / Paused / Stopped`（同时保留原脱敏 `WebhookMessage` 兼容）；SDK `list_active_sessions()`、`terminate_session()`、`notify_session()` | 家庭观看时长/时段限制（#8162）、观影自动给下载器限速（`TunnelYield`）、播放通知（`MediaServerMsg`）、外网码率限制 | 多插件串联遵循「拒绝优先、最早截止时间优先、最严传输约束优先」；**仅声明播放管控权限的插件可读取成员身份**，普通广播继续默认脱敏；调用期不持有媒体库写事务 |
| **2. 首页动态栏目、虚拟合集与卡片叠加层** | SDK `upsert_virtual_collection()`（物化首页动态栏目/虚拟媒体库至 `library.db`）；SDK `upsert_item_overlays()`（按 `plugin_id` 叠加角标 `badges`、豆瓣/IMDb 多重评分、汉化排序名、简介覆写、`visibility` 成员可见性隐藏、详情页自定义动作） | 「豆瓣 Top250 已收」「本周体育/追番专区」「订阅待播占位卡」、多重评分角标、演职员中文汉化与拼音排序（`PersonMeta`）、按成员精准隐藏特定条目 | **物化优先、查询期二次鉴权**：栏目仅存条目引用与展示元数据，Rust 查询时强制叠加当前成员目录 ACL 与分级过滤，**严禁虚拟合集扩大成员真实可见范围**；Python 离线期间所有栏目与角标照常秒开，卸载插件按 `plugin_id` 一键清理 |
| **3. 入库识别、刮削增强与旁挂协同** | 原生监测旁挂 `.nfo`/`.strm.nfo`/海报/字幕增量变更；SDK `refresh_paths()`、`ingest_items()`、作品合并/拆分纠正接口；广播 `EventType.LibraryIndexed` | `StrmNfo`、`EpisodeFill`、`SpecialEpisodeOrder` 特典排序、AI 简介翻译增强、已看联动清理（`WatchedCleanup`） | 旁挂文件零耦合生效；异步刮削增强经 `upsert_item_overlays` 回写，不阻塞 Rust 扫描流水线 |
| **4. 外挂播放轨道与时间轴标记** | 版本级 `item_tracks` 叠加表 + 按需受超时预算保护的 `ChainEventType.PlaybackTracksResolve`（统一描述 `subtitle`、`danmaku`、`lyrics`、`chapters/markers`，含时间偏移与失效时间） | 弹幕自动匹配挂载（对接 `MoviePilot-App` 已有弹幕层与 Web 播放器）、在线实时字幕流、片头片尾跳过标记 | 静态轨道命中 `library.db` 零回调；动态在线弹幕/字幕通过带签名短链独立拉取 |
| **5. 存储扩展分级桥接** | 复用 `StorageHelper` 与 `family="storage"` 模块契约，按能力分为 **URL 型存储**（返回限时直链与必需请求头，交由 Rust 缓存并 302/代理）与 **流句柄型存储**（如特殊加密归档卷，明确标注需经 Python 流桥接或挂载目录） | 第三方新型网盘插件、分卷归档挂载插件直接作为本地媒体库分库播放 | 明确区分两类存储插件在 Python 重启窗口内的降级语义，绝不隐式把 URL 型网盘字节拉回 Python |

*(附 UI 扩展位预留：Web `PluginFrontendSDK` 在 `local.vue` / `play.vue` 预留 `media-library:header`、`media-library:detail-actions`、`media-player:toolbar` 插槽；原生 App 复用声明式 JSON `NativePluginHostView` 渲染插件注册的详情页扩展动作抽屉；同时明确声明式自定义角标与按钮需 MP 官方客户端渲染，Emby 兼容门面仅映射标准 Views、演职员、简介与评分字段。)*

---

## 九、工程组织与「契约先行 + 1a/1b 渐进演进」路线图

### 9.1 `MoviePilot-Rust` 仓库组织与独立产物发布
- 在 `MoviePilot-Rust` 内采用 Cargo Workspace **按需最小提取**：仅将 `moviepilot_rust`（PyO3 扩展）与 `moviepilot-media`（独立守护进程）真正共用的纯 Rust 模块（`metainfo`、`metamusic`、分词/拼音/简繁、流式 NFO）抽为内部共享库 crate，**不动摇现有 14 平台 PyPI Wheel 构建矩阵**。
- `moviepilot-media` 二进制拥有独立的版本号与 CI 发布工作流（不因媒体服务迭代触发无关的 PyPI Wheel 重发）；`MoviePilot` Docker 镜像构建期像引入静态 `ffmpeg` / `rclone` 一样直接拉取对应架构预编译二进制，保持镜像构建零 Rust 编译耗时。

### 9.2 分阶段可回滚交付计划

| 阶段 | 核心交付范围 | 关键验收与回滚保障 |
|---|---|---|
| **阶段 0：四大核心契约先行冻结** | 一次性定死：① 稳定条目 ID（含 v3.4 冻结别名与 `emby_int_id`）；② 独立媒体授权凭证与 `/api/v1/library/bootstrap`；③ 播放会话与本地截止租约模型；④ 带版本 IPC 与策略快照协议 | 确保 Web、`MoviePilot-App`（含 `LoopbackAuthProxy`）与插件 SDK 只适配一次正式路径与模型，避免后续阶段返工 |
| **阶段 1a：Rust 流数据面先行落地** | 上线独立 `moviepilot-media` 进程、生命周期脱钩（`state.py` / `service.js` 修复）、Nginx `/api/v1/library/*` 与旧流直通分流、本地零拷贝 Range、网盘单飞 `SignedUrlCache` + 302/代理网关、引用计数 `ffprobe`/`ffmpeg` 进程组（此子阶段 Python 暂继续提供索引查询） | **全部音视频字节退出 Python 主进程**，消除网盘拖动 API 风暴；Python 单独重启期间，在途本地流、302 流与有效期内的代理流不断流 |
| **阶段 1b：`library.db` 索引迁移与离线独立浏览** | 落地 SQLite WAL + 预分词 FTS5 索引引擎、v3.4 存量 ID/观看/收藏无损冻结导入、代际原子发布、`TransferComplete` 秒级直推入库、`MediaServerQueryDeferred` 序号对齐及联合备份；完成 Web/App `bootstrap` 离线启动闭环 | 多轮刷新后 Python 与 Rust 内存曲线平稳收敛；**停止 Python 进程 120 秒，已授权客户端可重新打开媒体库、浏览、搜索与播放**。**回滚保障**：阶段 1 保留主库旧表只读不删，提供配置开关一键切回并支持按时间戳反向导出新观看进度 |
| **阶段 2：播放治理闭环（#8162）与核心插件 SDK** | 落地 `app.sdk.media_library`、`ChainEventType.PlaybackIntercept`、额度原子预留、受控成员强制 `governed_proxy`、按需控制推送 + 心跳续租指令，以及 Web + 三端 App（含 TV）本地单调时钟截止守卫与结构化 `403` 提示 | 完整通过 Issue #8162 验收矩阵（含起播拒绝原因展示、播放中配额耗尽立即清缓冲退播、已缓存 15 分钟后断网到期自停、多设备并发防超额、插件热重载无空窗） |
| **阶段 3：Emby 兼容门面与视图/轨道生态扩展** | 开放 `/emby/*`（及可选 `:8096`）+ `/embywebsocket`，首批打通 Infuse Direct / VidHub / SenPlayer，后续按需演进 `InfuseSync` / `Kodi SyncQueue`；开放动态栏目/虚拟合集、卡片叠加层、弹幕/在线字幕/章节跳过扩展契约 | 按客户端实测兼容矩阵验收第三方播放器；社区可基于公开 SDK 独立发布家长控制、动态榜单、多重评分与弹幕插件 |

---

## 十、待权衡拍板的 5 项关键架构决策清单

以下 5 个问题在技术上均有可行解，但直接关乎**产品承诺边界与长期跨仓维护成本**，建议在立项时拍板定调：

| 决策项 | 选项 A（轻量务实 / 推荐默认） | 选项 B（更高独立性 / 折中增强） | 选项 C（极致解耦 / 高成本） | 推荐建议与依据 |
|---|---|---|---|---|
| **1. Python 故障期间的网盘（115/阿里云盘）播放独立深度** | **Python 唯一刷新令牌并签链，Rust 单飞缓存直链**。Python 重启 30~120s 内：本地/SMB 与已签发未过期直链正常播放，仅网盘新起播或直链过期重签需等 Python 恢复 | **Python 唯一刷新并主动推送只读 `access_token`，Rust 仅实现 115/阿里云盘 2 个只读签链端点**。离线窗口内网盘亦可新起播与拖动重签（仅令牌恰好在离线期过期除外） | **拆出独立存储凭据服务**（注：不建议把凭据主权迁入 `moviepilot-media`，否则媒体库挂掉会导致 MP 整理/上传反向挂掉） | **首期选 A，二期视反馈升 B**。保持 Python 对 OAuth `refresh_token` 的唯一写权，避免双侧刷新导致轮换令牌失效 |
| **2. Python 离线期间受控儿童账号的配额续批归属（#8162）** | **Python 插件原子预留租约额度，Rust 仅执行租约到期停播**。Python 离线期间受控成员可播完已获批租约（如当前 1~5 分钟切片），耗尽后暂停续租等待 Python 恢复，恢复后按幂等事件结算归还未用额度 | **Rust 内置业务无关的「成员通用秒数池 + 准入串行锁」**。插件批出一段可用总秒数，Python 离线期间 Rust 仍可跨设备/换集原子扣减，池空即停 | Rust 完整复刻插件的时间窗与每日规则引擎 | **推荐 A（或 B）**，明确不选 C。A 最简且零规则漂移风险；若希望后端重启几分钟内儿童换集也不受感，则选 B |
| **3. 严格家长控制是否允许第三方 Emby 播放器** | **受控成员默认仅允许 MP Web 与原生 App 播放**（具备本地单调时钟截止与清缓冲能力）；管理员可显式勾选“允许第三方播放器（尽力模式：到点断流，已预读缓冲播完即止，且禁离线下载）” | 默认对所有客户端开放，接受第三方播放器在服务端掐断流后仍能继续播完本地预读缓存的现实限制 | — | **推荐 A**。对家庭家长控制给出 100% 诚实、不落空的默认产品承诺，同时保留高级开关 |
| **4. 观看进度与收藏的跨库备份体验（尤其 PostgreSQL 用户）** | **`library.db`（Rust）为唯一权威写者**，宿主联合备份同时打包主库与 `library.db` 一致性快照 | 在 A 基础上，**向主库保留低频异步只读镜像**，方便 PostgreSQL 用户沿用单库查询与 `pg_dump` 习惯 | 观看记录与收藏仍由 Python 主库单写，Rust 本地暂存异步回写 | **推荐 A（PostgreSQL 用户有强诉求时补 B）**。观看进度高频伴随播放会话产生，Rust 单写才能保证离线续播闭环 |
| **5. 阶段 1a（流服务）与 1b（索引库）的开发先后顺序** | **先 1a 后 1b**：契约先行冻结后，先把全部视频字节移出 Python、根治网盘拖动风控与重启断流，再切换 SQLite 索引解决刷新 RSS | **1a 与 1b 合并或优先攻克 1b 索引**：若当前最痛的是多轮刷新后的 Python RSS 水位而非取流负载，优先交付 `library.db` 流式索引 | 在 Rust 动工前先发一个仅含 Nginx `X-Accel-Redirect` 本地直出的过渡小版本 | **推荐先锁死阶段 0 四大契约，随后按当前最痛点在「先 1a」与「1a+1b 并行推进」间择一**（不建议单独插入 `X-Accel-Redirect` 过渡版以免重复迁移） |
