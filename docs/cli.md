# MoviePilot CLI

`moviepilot` 是 MoviePilot 本地源码模式的一体化入口，负责本地安装、初始化、更新，以及前后端服务管理。

## 一键安装

```shell
curl -fsSL https://raw.githubusercontent.com/jxxghp/MoviePilot/v3/scripts/bootstrap-local.sh | bash
```

脚本会自动：

- 检测操作系统
- 自动检查并尽量安装 `git`、`curl`、`uv 0.12.5+` 和 `Python 3.14+`
- 克隆 `MoviePilot`
- 安装后端依赖
- 编译并验证 Agent 中文全文索引扩展；缺少编译器或 SQLite 扩展能力时明确告警并保留检索回退
- 按当前仓库 `version.py` 中的 `FRONTEND_VERSION` 下载对应前端 release 的 `dist.zip`
- 下载 `MoviePilot-Resources` 主分支资源
- 将 `resources.v3/*` 同步到后端 `app/application/site/`
- 下载本地 Node 运行时并安装前端运行依赖
- 执行初始化向导
- 创建全局 `moviepilot` 命令
- 默认启动前后端服务

说明：

- 如果系统里已经有可用的 `Python 3.14+`，脚本会优先直接复用本地解释器
- 如果系统里没有可用解释器，脚本会通过最新稳定版 uv 安装 Python 3.14
- Linux 下安装系统依赖时通常需要 `sudo`
- 复用已有仓库时，如果检测到已跟踪源码改动，脚本会先询问是否清空本地改动；确认后才会继续更新，拒绝或非交互模式会取消更新，不会删除被 Git 忽略的配置和运行时文件

如果安装完成后当前终端仍提示找不到 `moviepilot`：

- 重新打开终端
- 如果脚本提示使用了 `~/.local/bin`，执行 `source ~/.zshrc` 或 `source ~/.bashrc`

## 配置目录

本地 CLI 默认将配置目录放在程序目录外，避免直接删除程序目录时把配置一并删掉。

- macOS：`~/Library/Application Support/MoviePilot`
- Linux：`${XDG_CONFIG_HOME:-~/.config}/moviepilot`

从程序目录内的旧 `config/` 迁移配置时，仅复制目标目录中缺失的文件或目录，不覆盖已有内容。只有实际复制了内容才显示“已将现有本地配置迁移到”提示；重复执行且无需复制时不再提示。

如果在交互式终端中执行一键安装脚本，或直接执行 `moviepilot setup` / `moviepilot init` 且未传入 `--config-dir`，程序会先询问配置目录，并把上面的默认路径作为默认值展示出来。

可以在安装或初始化时手动指定：

```shell
moviepilot setup --config-dir /path/to/moviepilot-config
moviepilot init --config-dir /path/to/moviepilot-config
```

查看当前实际配置目录：

```shell
moviepilot config path
```

## 目录说明

- 后端代码：仓库根目录
- 外置配置目录：`moviepilot config path` 输出的 `Config Dir`
- 前端静态文件：`public/`
- 前端本地 Node 运行时：`.runtime/node/`
- 后端日志：`<Config Dir>/logs/moviepilot.log`
- 后端启动日志：`<Config Dir>/logs/moviepilot.stdout.log`
  该文件同样受 `LOG_MAX_FILE_SIZE` 与 `LOG_BACKUP_COUNT` 控制
- 前端启动日志：`<Config Dir>/logs/moviepilot.frontend.stdout.log`

## 帮助与发现

根帮助：

```shell
moviepilot --help
moviepilot help
moviepilot commands
```

分级帮助：

```shell
moviepilot help install
moviepilot help init
moviepilot help setup
moviepilot help uninstall
moviepilot help update
moviepilot help agent
moviepilot help config
moviepilot help config set
moviepilot help database
moviepilot help tool
moviepilot help scheduler
```

配置项清单与说明：

```shell
moviepilot config keys
moviepilot config keys API
moviepilot config describe API_TOKEN
```

动态工具清单与参数说明：

```shell
moviepilot tool list
moviepilot tool show <tool_name>
```

工具目录使用最终统一模式：MoviePilot 业务能力通过 `moviepilot_api` 的固定
`operation_id` 调用，不再列出或接受 `query_schedulers`、`run_scheduler` 等旧业务
工具名。对象、数组和布尔参数使用 JSON：

```shell
moviepilot tool show moviepilot_api
moviepilot tool run moviepilot_api operation_id=scheduler.list
moviepilot tool run moviepilot_api operation_id=scheduler.run 'query={"job_id":"site-sync"}'
```

下载器和媒体服务器的 provider 原生高级能力不注册成永久工具；内置 Agent 按需
加载 `downloader-operation` 或 `mediaserver-operation` Skill，并调用各自固定脚本。

## 完整命令清单

```text
moviepilot install deps
moviepilot install cjk
moviepilot install frontend
moviepilot install resources
moviepilot init
moviepilot setup
moviepilot uninstall
moviepilot update backend
moviepilot update frontend
moviepilot update all
moviepilot startup enable
moviepilot startup disable
moviepilot startup status
moviepilot agent
moviepilot start
moviepilot stop
moviepilot restart
moviepilot status
moviepilot logs
moviepilot doctor
moviepilot version
moviepilot config path
moviepilot config list
moviepilot config get
moviepilot config set
moviepilot config keys
moviepilot config describe
moviepilot database backup
moviepilot database list
moviepilot database verify <filename>
moviepilot database restore <filename> --confirm
moviepilot tool list
moviepilot tool show
moviepilot tool run
moviepilot scheduler list
moviepilot scheduler run
moviepilot help
moviepilot commands
```

## 安装命令

Agent 中文全文索引扩展会随 `install deps`、`setup` 和后端更新安装到所选 venv 的
`lib/moviepilot/libfts5_cjk.so`。重复安装先校验源码、架构和实际加载能力，无变化时不重复编译。
一键安装会尝试准备 Linux C 编译器；手动安装需要预先准备 `build-essential`（Debian/Ubuntu）、
Xcode Command Line Tools（macOS）或 MSVC/MinGW（Windows），且 Python 的 SQLite 支持扩展加载。

已有环境可以单独补装或检查，不必重新安装所有依赖：

```shell
moviepilot install cjk
moviepilot install cjk --venv /path/to/venv
moviepilot install cjk --venv /path/to/venv --check
```

检查会在内存库中验证“订阅”两字搜索。失败返回非零退出码并显示原因；自动依赖安装中的
扩展失败只告警，保留 trigram/LIKE 回退。扩展就绪后历史消息在后台分批建索引，
实际 `session_search` 的 `search_path="cjk"` 表示该次查询已使用中文索引。

安装后端依赖：

```shell
moviepilot install deps
moviepilot install deps --python python3.14
moviepilot install deps --venv /path/to/venv
moviepilot install deps --recreate
moviepilot install deps --config-dir /path/to/moviepilot-config
```

说明：

- 默认会自动选择本地已安装的 `Python 3.14+` 解释器
- 安装器要求 `uv 0.12.5+`，并按仓库提交的 `uv.lock` 同步依赖；不会在本地重新解析一套未锁定结果
- `moviepilot_rust` 加速扩展通过 `moviepilot-rust` PyPI 依赖安装，主项目本地安装不需要 Rust toolchain
- 安装完成后可在前端“高级设置 - 实验室”中关闭或重新开启 Rust 加速；如果后端未加载扩展，该开关会保持关闭且不可操作

安装前端 release：

```shell
moviepilot install frontend
moviepilot install frontend --version latest
moviepilot install frontend --version v3.0.0
moviepilot install frontend --node-version 20.12.1
moviepilot install frontend --config-dir /path/to/moviepilot-config
```

说明：

- 默认按当前仓库 `version.py` 中的 `FRONTEND_VERSION` 下载对应前端 release 的 `dist.zip`
- 如需覆盖默认行为，仍可显式传入 `--version latest` 或指定具体 tag
- 会自动安装本地 Node 运行时
- 会自动安装 `service.js` 所需的运行依赖
- 新版前端及其依赖全部准备成功后才替换当前版本；依赖安装失败时保留已有页面和依赖

安装资源文件：

```shell
moviepilot install resources
moviepilot install resources --resources-repo /path/to/MoviePilot-Resources
moviepilot install resources --resource-dir /path/to/resources.v3
moviepilot install resources --config-dir /path/to/moviepilot-config
```

说明：

- 默认直接从 GitHub 下载 `MoviePilot-Resources` 主分支压缩包
- 会将 `resources.v3/*` 整体复制到 `app/application/site/`
- 这一步和 Docker 构建流程保持一致

## 初始化命令

初始化本地配置：

```shell
moviepilot init
moviepilot init --wizard
moviepilot init --skip-resources
moviepilot init --force-token
moviepilot init --superuser admin --superuser-password 'ChangeMe123!'
moviepilot init --config-dir /path/to/moviepilot-config
```

一体化安装：

```shell
moviepilot setup
moviepilot setup --wizard
moviepilot setup --frontend-version latest
moviepilot setup --node-version 20.12.1
moviepilot setup --skip-resources
moviepilot setup --recreate
moviepilot setup --superuser admin --superuser-password 'ChangeMe123!'
moviepilot setup --config-dir /path/to/moviepilot-config
```

`moviepilot setup` 会串行执行：

1. 安装后端依赖，包括 `moviepilot-rust` 加速扩展
2. 下载并安装前端 release
3. 下载并同步资源文件
4. 初始化本地配置

`--wizard` 会进入交互式初始化向导，支持配置：

- `API_TOKEN`
- 超级管理员用户名与密码
- 数据库类型
  默认 `SQLite`
  可切换为 `PostgreSQL`，并填写主机、端口、数据库名、用户名、密码
- 默认下载目录与媒体库目录
- AI Agent
  可按需启用，并配置 `LLM_PROVIDER`、`LLM_MODEL`、`LLM_API_KEY`、`LLM_BASE_URL`
  与 `LLM_WEB_SEARCH_MODE`。联网搜索支持 MoviePilot 本地搜索、模型服务端搜索、
  服务端优先自动回退与完全关闭；服务端模式仅在当前模型目录声明支持时生效。
  向导会尝试读取当前提供商的模型目录；目录服务不可用时仍可手动输入模型 ID。
  Google 新配置默认使用 `gemini-3.8-flash`，已有的 `LLM_MODEL` 配置继续保留。
  当前可识别 OpenAI、Anthropic Claude、Google Gemini、xAI Grok 与 DeepSeek
  官方端点已公布的服务端联网搜索能力，第三方兼容端点不会被自动误判。
- 下载目录按下载器内部路径原样保存，可用于远程下载器和路径映射；向导不会在本机解析或创建它。
  媒体库目录是 MoviePilot 本地路径，向导会确保其存在。
  V3 的保存路径需位于已配置的下载目录内。Windows 下载目录可填写 `F:\downloads\qb`
  或 `F:/downloads/qb`，提交时统一使用正斜杠；不能填写盘符相对路径或 `..`。
  两端路径不同时，可在下载器路径映射中把 MoviePilot 的目录（如 `/downloads/nuc`）映射到
  Windows 下载器目录 `F:\downloads\qb`，订阅选择 MoviePilot 一侧的目录。
  仅提交远程下载任务不需要 SMB；如需 MoviePilot 整理下载文件，存储路径还需能够实际访问文件，
  可使用已挂载目录或配置对应的 SMB 存储。
- 用户站点认证
  可按需选择认证站点，并按站点要求填写用户名、UID、Passkey 等参数
- 开机自启
  可按需启用，MoviePilot 会根据当前操作系统注册登录自启动
- 下载器
- 媒体服务器
- 消息通知渠道

内置目录保留官方模型服务、云平台，以及 OpenRouter、OpenCode 等知名聚合服务。
Fireworks AI、Hugging Face、Meta Llama、Amazon Nova、Poe 等平台均作为正式提供商，
可在设置页和安装向导中直接选择。
需要接入自建网关或其他兼容服务时，按协议选择「OpenAI 兼容」
（`LLM_PROVIDER=openai`）或「Anthropic 兼容」（`LLM_PROVIDER=anthropic-compatible`），
填写模型 ID、API Key 和 Base URL。models.dev 只提供模型元数据，
不会自动向提供商目录添加站点。

`LLM_TEMPERATURE` 为可选配置，默认留空。设置页留空或清空配置后，LLM 请求不发送
`temperature`，使用模型服务默认值；Google 原生运行时使用 SDK 的模型默认温度。
显式填写 `0`、`1` 等数值仍按填写值发送。
清空后保存、重新进入设置页及重启均保留这一语义。

Gemini 3.8 Flash 不支持完全关闭思考，也不接受 `minimal`。选择“关闭思考”或“最小”时，
使用该模型支持的最低级别 `low`；自动及其他思考级别按原设置处理。

Kimi for Coding 预设的 K3.2 Flash 必须启用思考。选择“关闭思考”或“最小”时使用 `low`，
选择“中等”时使用 `high`，“极高”及“最大”使用 `max`，“自动”沿用服务默认值。

如果希望在自动化安装时直接预设超级管理员，也可以在一键安装脚本中透传：

```shell
curl -fsSL https://raw.githubusercontent.com/jxxghp/MoviePilot/v3/scripts/bootstrap-local.sh | \
  bash -s -- --superuser admin --superuser-password 'ChangeMe123!'
```

说明：

- `--superuser-password` 更适合自动化场景，命令可能会出现在 shell 历史中
- 交互式 `--wizard` 会在初始化过程中提示输入超级管理员用户名和密码
- 重复初始化会更新已有账号的权限和显式指定的密码；向导留空保留原密码中的引号与反斜杠
- 引导脚本的 `--non-interactive` 即使连接终端也跳过向导，`--link-path` 保留显式指定的命令路径

## 开机自启命令

管理当前本地安装的开机自启：

```shell
moviepilot startup status
moviepilot startup enable
moviepilot startup disable
moviepilot startup enable --venv /path/to/venv
moviepilot startup enable --config-dir /path/to/moviepilot-config
```

说明：

- macOS 使用 `LaunchAgent`
- Linux 优先使用 `systemd --user`，当前环境不可用时自动回退到 `XDG autostart`
- Windows 使用当前用户的 Startup 启动目录
- 注册的启动项会调用本地 CLI 的统一启动入口，因此会同时拉起后端与前端

## 卸载命令

卸载本地安装产物：

```shell
moviepilot uninstall
moviepilot uninstall --venv /path/to/venv
moviepilot uninstall --config-dir /path/to/moviepilot-config
```

说明：

- 卸载时会先停止当前 CLI 管理的前后端服务
- 会删除本地虚拟环境、前端运行时、本地 Node 运行时、全局 `moviepilot` 软链接，以及同步到 `app/application/site` 的资源文件
- 如果之前注册过开机自启，卸载时也会一并取消
- 会询问是否同时删除配置目录，默认不删除
- 如果当前使用的是仓库内 legacy `config/` 目录，确认删除后其中的 `category.yaml` 等配置文件也会一起删除
- 整个卸载流程包含两次确认
- 源码目录会保留，如需彻底移除仓库请在确认后手动删除项目目录

## 更新命令

更新后端：

```shell
moviepilot update backend
moviepilot update backend --ref latest
moviepilot update backend --ref v3
moviepilot update backend --ref v3.0.0
```

更新前端：

```shell
moviepilot update frontend
moviepilot update frontend --frontend-version latest
moviepilot update frontend --frontend-version v3.0.0
```

整体更新：

```shell
moviepilot update
moviepilot update all --dev
moviepilot update all --no-dev
moviepilot update all --ref latest --frontend-version latest
moviepilot update all --skip-resources
```

说明：

- `update backend` 会更新 Git 仓库并重新安装后端依赖，包括 `moviepilot-rust` 加速扩展
- 在线更新后端时会强制同步 `origin` 的全部标签，覆盖同名本地标签，以支持 Release 重建；仅存在于本地的标签会保留。分支仍仅允许快进更新，离线更新不同步标签
- 后端更新前如果检测到已跟踪源码改动，CLI 会列出部分文件并询问是否清空；确认后执行清理并继续更新，拒绝或非交互模式会取消更新
- `MOVIEPILOT_UPDATE_DEV=true` 时，`moviepilot update` 默认使用 DEV 模式；`--dev` / `--no-dev` 可临时覆盖，省略目标时更新全部组件。进程环境变量优先于配置目录中的 `app.env`
- DEV 模式后端跟踪当前开发分支，处于 Release 的 detached HEAD 时回到 `v3`；前端下载最新 Release 的 `dist.zip`。显式 `--ref` / `--frontend-version` 优先于默认选择
- DEV 模式每次更新前端都会重新下载并替换发布包，即使版本号相同或显式指定了 `--frontend-version`，以获取同版本重新打包的内容
- 非 DEV 模式下，`update frontend` 会按当前仓库 `version.py` 中的 `FRONTEND_VERSION` 下载并替换前端 release
- `update all` 会先更新后端，再按所选模式更新前端，默认也会同步资源文件
- 更新前请先执行 `moviepilot stop`

## Agent 命令

直接给智能体发送一次请求：

```shell
moviepilot agent 帮我分析最近一次搜索失败的原因
moviepilot agent --user-id admin 帮我检查当前下载器配置
moviepilot agent --session cli-debug-1 帮我看看为什么没有自动整理
moviepilot agent --new-session 帮我总结当前系统配置有什么明显问题
```

说明：

- `moviepilot agent` 直接在本地环境里发起一次智能体请求
- 请在独立 CLI 进程中执行；入口会装配正式数据、配置及 Agent/Chain 能力，完成后按依赖顺序关闭资源
- 默认每次可自动创建新会话，也可以通过 `--session` 指定会话 ID
- 使用相同用户和 `--session` 可在下一次 CLI 调用恢复持久化历史；模型异常或取消也会执行资源关闭
- 使用前需要先正确配置 LLM 相关参数，并打开 `AI_AGENT_ENABLE`

## 服务管理命令

`moviepilot start/stop/restart/status` 统一管理前后端。本地状态文件必须是 JSON 对象；无法解析或包含数组、字符串等非对象值时，按无有效状态记录处理，再按既有流程探测服务。

启动、停止、重启与状态：

```shell
moviepilot start
moviepilot start --timeout 60
moviepilot start --safe
moviepilot stop
moviepilot stop --timeout 30 --force
moviepilot restart
moviepilot restart --start-timeout 60 --stop-timeout 30
moviepilot status
moviepilot version
```

说明：

- `start` 会先启动后端，再启动前端；普通 `start` / `restart` 不检查、不下载、不安装更新，DEV 模式也不例外
- 本地 CLI 会优先使用项目根目录 `venv/bin/moviepilot-python`；该入口不存在时回退到同一目录的 `venv/bin/python`，手工启动、更新和开机自启保持一致
- `start --safe` 会以安全模式启动后端，本次启动跳过插件、调度器、监控、命令和工作流等后台扩展能力，不修改用户配置
- `MOVIEPILOT_AUTO_UPDATE` 为布尔开关，默认 `false`；只有 `true` 启用后台 Release 检查和版本提醒，保存后定时服务热更新。`AUTO_UPDATE_RESOURCE` 独立控制站点资源检查和提醒；任一开关开启即启用检测服务，且只检查对应目标，两者均关闭才移除服务。`MOVIEPILOT_UPDATE_DEV` 为独立布尔开关，默认 `false`；设为 `true` 时手动 `moviepilot update` 默认使用 DEV 更新模式。旧 `dev/release` 值统一转换为 `MOVIEPILOT_AUTO_UPDATE=true`；旧 `dev` 在未显式配置新开关时迁移为 `MOVIEPILOT_UPDATE_DEV=true`
- Release 更新由后台每 6 小时检查 GitHub Release；管理员确认后先静默下载安装包并显示进度，下载完成后再次确认重启，通过专门的内部更新入口安装已下载且通过 SHA-256 校验的包后再启动服务
- Web 更新提示沿用“升级 / 立即重启”入口：同时发现主程序和站点资源更新时，依次准备主程序、后端声明的配套前端和最新站点资源，全部就绪后只重启一次；只有一类更新时保持对应卡片，底部只显示一个升级或重启按钮。重启前主动检查最新版本，可将旧待安装目标替换为更高版本并继续下载；API 仍支持指定单类更新。定时检查、检查失败及无更高版本时仍保留已下载包，下载和安装中不会更换目标。正式 V3 更新按版本号选择最高版本，支持跨多个 V3 小版本直接安装完整包；V2 到 V3 不属于此流程。站点原生扩展随重启加载，普通启动/重启不会检查或下载更新。
- `GITHUB_PROXY` 镜像前缀可省略尾斜杠，允许带路径；修改配置仍遵循设置项的重启提示。站点资源清单、目录和文件遇到连接失败、超时或暂时性 HTTP 错误时最多尝试三次，间隔一秒、两秒；文件重试从头下载，失败内容不会进入安装清单。下载动作刷新一次清单并在后台复用，避免重复请求或沿用旧检查结果。错误摘要包含检查或下载阶段及具体网络原因；`state=failed` 表示操作失败，`can_update=true` 表示允许重试，只有 `can_install=true` 才能安装。
- 页面中的“稍后”会在当前浏览器暂停提醒 24 小时，“忽略此版本”只屏蔽当前版本；出现更高版本时会重新提示
- 通过系统内置的重启入口触发重启时，本地 CLI 安装模式也会复用同一套前后端进程管理完成重启
- 前端默认监听 `NGINX_PORT`，默认值 `3000`
- 后端默认监听 `PORT`，默认值 `3001`
- `TRANSFER_TASK_TIMEOUT` 控制外部异步接管的运行中整理任务失活超时，单位为分钟，默认 `120`，设为 `0` 可禁用；主程序整理线程仍在直接执行的任务不受此项清理
- 前端通过 `service.js` 代理 `/api` 与 `/cookiecloud` 到后端
- 本地前端代理在启动时会先确认后端可用；如果后端长时间不可用，前端也会自动退出，避免只剩半套服务

离线诊断：

```shell
moviepilot doctor
moviepilot doctor --json
moviepilot doctor --fix
moviepilot doctor --deep
```

说明：

- `doctor` 不依赖后端服务已经启动，会直接读取配置目录、运行时文件、日志、进程、端口、依赖、数据库和前端资源
- `--json` 输出稳定 JSON，可供 Agent、脚本或 Issue 流程收集
- `--fix` 只执行白名单安全修复，例如清理过期 runtime 文件或补齐不合法的 `API_TOKEN`
- `--deep` 执行可能较慢的深度探测，例如 PostgreSQL TCP 连通性检查
- Doctor 只分析最近 24 小时日志，并跨主日志、控制台镜像和插件独立日志聚合相同错误
- 插件日志异常会保留为诊断告警并标记 `affects_report_status=false`，但不会单独降低系统整体状态；`summary.advisory` 单独统计这类建议项，核心错误仍正常参与状态聚合
- Docker 环境可使用 `docker exec <container> moviepilot doctor`；如果容器已退出，也可用镜像挂载同一配置目录运行 `python -m app.cli doctor`

日志：

```shell
moviepilot logs
moviepilot logs --lines 100
moviepilot logs --stdio
moviepilot logs --frontend
moviepilot logs --follow
moviepilot logs --frontend --follow
moviepilot logs --stdio --follow
```

说明：

- 默认 `logs` 查看后端应用日志
- `--stdio` 查看后端启动标准输出
- `--frontend` 查看前端启动标准输出

## 配置命令

查看配置路径：

```shell
moviepilot config path
```

查看当前配置：

```shell
moviepilot config list
moviepilot config list --show-secrets
```

读取和写入单个配置：

```shell
moviepilot config get PORT
moviepilot config set PORT 3001
moviepilot config set NGINX_PORT 3000
moviepilot config set API_TOKEN your-token-here
moviepilot config set ACOUSTID_API_KEY your-acoustid-client-key
moviepilot config set LRCLIB_BASE_URL https://lrclib.net
moviepilot config set AMLL_BASE_URL https://api.amll.dev
moviepilot config set LYRICS_BATCH_TIMEOUT 120
moviepilot config set LYRICS_PROVIDER_RETRY_MAX_WAIT 5
moviepilot config set RMT_LYRICSEXT .lrc,.lyrics
moviepilot config set MUSIC_METADATA_TO_SIMPLIFIED true
moviepilot config set MUSIC_ARTIST_CANONICAL_NAME true
moviepilot config set MUSIC_ARTIST_NAME_FALLBACK zh_then_latin
moviepilot config set MUSIC_LYRICS_TO_SIMPLIFIED true
moviepilot config set MUSIC_LOCAL_COVER_ENABLE true
moviepilot config set MUSIC_COVER_FILE_PATTERNS 'cover.jpg,folder.jpg,front.jpg,*.png'
moviepilot config set MUSIC_RELEASE_REGION_PRIORITY CN,TW,HK
moviepilot config set MUSIC_RELEASE_SCRIPT_PRIORITY Hans,Hant,Latn
moviepilot config set MUSIC_TRACK_MATCH fallback_ignore_duration
```

音乐总开关 `MUSIC_ENABLE` 默认开启，可在网页“设定 → 高级设置 → 媒体”维护，也可使用
`moviepilot config set MUSIC_ENABLE false` 关闭。保存后立即停止接纳音乐搜索、订阅、推荐、整理及音乐库同步，
网页和原生 App 隐藏音乐入口、来源及专属设置；已保存的订阅、历史和配置保留，重新开启后恢复使用。
默认关闭时纯音乐 PT 站点访问也被屏蔽，混合站点的影视功能保持可用。
如需继续签到和刷新账号状态，可在同一页面开启“关闭音乐后保留站点访问”，或设置
`moviepilot config set MUSIC_SITE_ACCESS_ENABLE true`。该选项默认关闭，保存后立即生效；
它允许已接入的纯音乐站点继续访问，不会开启音乐搜索、订阅、下载、整理及音乐库同步。
CookieCloud 不自动探测或添加纯音乐站点，也不会重新创建已停用站点；需要音乐站点时请手工添加。
插件通过宿主模块及网络 SDK 调用时遵循相同约束；自行使用第三方网络库的插件需单独停用相关任务。

`MUSIC_LOCAL_COVER_ENABLE` 开启时，下载器监控和文件系统监控的自动音乐整理会同步同目录中
符合 `MUSIC_COVER_FILE_PATTERNS` 的封面，再由刮削按在线优先、本地回退的顺序写入音轨。
封面须在该次规划时已存在，并能关联到唯一专辑；后来才落盘的封面需要重新提交专辑目录整理。
手动整理仍遵循附加文件同步选项，手选曲目不会自动扩大文件范围。

查看所有可配置项：

```shell
moviepilot config keys
moviepilot config keys DB_
moviepilot config keys --show-current
moviepilot config keys --show-current --show-secrets
moviepilot config describe PORT
moviepilot config describe API_TOKEN --show-secrets
```

说明：

- `config list` 显示当前配置值
- `config keys` 显示配置项名称、类型和默认值
- `ACOUSTID_API_KEY` 内置可用默认值，也可在前端“高级设置 - 媒体”或配置命令中覆盖；本地安装需要系统可执行路径中存在 Chromaprint `fpcalc`，官方 Docker 镜像已内置
- `LRCLIB_BASE_URL` 默认使用官方实例，也可指向兼容 LRCLIB API 的自建实例；`LYRICS_BATCH_TIMEOUT` 限制单次专辑刮削的在线歌词总预算，`LYRICS_PROVIDER_RETRY_MAX_WAIT` 决定长 `Retry-After` 进入来源冷却而非阻塞批次
- `AMLL_BASE_URL` 默认使用无需 API Key 的 AMLL TTML API，也可指向兼容原生接口的自建实例。来源优先按 ISRC 查询，再严格核对歌曲、艺术家及已有专辑信息；下载的 TTML 主唱时间轴转换为 Lyricsfile 和 LRC，兼容正文使用 `xmlns=""` 的歌词；限流时短暂冷却并让其他歌词来源继续处理
- `THEAUDIODB_API_KEY` 用于音乐元数据及纯文本歌词兜底，默认 `123` 为官方公开 V1 Key；额外歌词来源可通过插件提供，接入方式见[歌词插件开发说明](https://github.com/jxxghp/MoviePilot-Plugins/blob/main/docs/faq/21-register-lyrics-provider.md)
- `MUSIC_METADATA_TO_SIMPLIFIED` 默认开启；开启后会将在线识别及本地标签、CUE 整理中的曲名、艺术家、专辑和分类等标准音乐元数据转换为简体中文，命名与音频标签使用同一结果，不转换歌词、来源原始响应或音乐身份标识。关闭后保留原文；已有音频标签需要按刮削策略重新写入
- `MUSIC_ARTIST_CANONICAL_NAME` 默认关闭；开启后，音乐整理会先按 MusicBrainz Artist 规范名归一艺人，再应用繁转简。已知 MusicBrainz ID 优先用于精确查询；其他来源按规范名或别名精确匹配，存在歧义或服务不可用时保留原名。艺人映射会持久化复用；多艺人专辑的 `ALBUMARTIST` 取首位艺人，完整合作艺人仍保留在 `ARTIST`。该开关可能增加 MusicBrainz 请求与整理耗时。
- 支持「主名（括号别名或说明）」署名，含全角和嵌套圆括号。整名优先，主名须唯一命中；括号若命中另一身份则保留原名，只有 MusicBrainz 明确记录的所属团体可作为说明。括号不成对、主名过短或查询未完成时不做弱回退。确认后保存完整来源署名，继续沿用显示名策略和人工覆盖；已有目录不会自动合并，需重新整理。
- `MUSIC_ARTIST_NAME_FALLBACK` 控制规范名为非汉字、非拉丁文字时的显示别名选择：`zh_then_latin`（默认）优先中文再拉丁，`latin_then_zh` 优先拉丁再中文，`none` 保留规范名。汉字和拉丁规范名始终优先保留。MusicBrainz 别名按语言、别名类型、primary、长度和字典序稳定排序；`musicartistalias.display_name` 可存放单个艺人的人工覆盖显示名。
- `MUSIC_COVER_FILE_PATTERNS` 控制同目录音乐封面的文件名匹配与选择顺序，逗号分隔、大小写不敏感；附加文件整理和内嵌封面回退共用此配置
- `RMT_LYRICSEXT` 控制目录监控、工作流扫描和整理链识别的歌词文件后缀，逗号分隔，默认 `.lrc`；音乐仍兼容历史 `.txt` 和 `.lyricsfile.yaml` 旁挂文件
- `MUSIC_LYRICS_TO_SIMPLIFIED` 默认关闭，独立控制生成的 `.lrc` / `.txt` 歌词正文转简体；时间轴、LRC 标签及来源 Lyricsfile 保持原样。已有歌词仍遵循原刮削策略，需要转换时选择“总是刮削”重新刮削
- `MUSIC_RELEASE_REGION_PRIORITY` 与 `MUSIC_RELEASE_SCRIPT_PRIORITY` 分别使用逗号分隔的 ISO 3166-1 地区代码和 ISO 15924 文字代码；仅在 MusicBrainz 候选结构同样可信时作为发行版本排序依据，最多使用前三项
- `MUSIC_TRACK_MATCH` 控制自动整理音乐专辑（及配套专辑刮削）的曲目对齐方式，支持 `strict`（默认，严格校验时长与曲目唯一对位，失败挂起待手动）、`fallback_ignore_duration`（优先严格校验，仅在严格对位未命中时回落忽略时长重试，严格多版本歧义仍保持挂起）和 `ignore_duration`（直接跳过物理时长比较，按曲名、碟号与曲序做双向唯一对位）；不会启用按文件顺序盲套
- `config describe` 显示单个配置项的类型、默认值和当前值

音乐标签写入时，`DATE` 优先使用发行年份，其次使用展示年份或首发年份；首发年份仍单独保存在
`ORIGINALDATE`。只有 `YEAR` 的 FLAC 等文本标签文件会补齐 `DATE`，其他容器使用各自的原生日期字段；
同年的完整日期不会被截断成年份，标签仍遵循原有补缺或覆盖策略。

## 数据库备份命令

创建一次在线一致备份：

```shell
moviepilot database backup
```

列出本地备份，并按文件名重新校验：

```shell
moviepilot database list
moviepilot database verify <filename>
```

MoviePilot 停止运行后，可通过明确确认执行离线还原：

```shell
moviepilot database restore <filename> --confirm
```

Docker Compose 部署应复用原服务的环境变量和 `/config` 挂载，在服务停止后运行一次性 CLI：

```shell
docker compose stop <service>
docker compose run --rm --no-deps --entrypoint moviepilot <service> database restore <filename> --confirm
docker compose start <service>
```

`<service>` 是 Compose 文件中的 MoviePilot 服务名，不是容器名。

说明：

- SQLite 使用在线备份 API，PostgreSQL 使用镜像内置的 `pg_dump` custom format
- SQLite 插件自有数据库会在创建宿主备份时同步备份到 `database_backup/plugins/<插件ID>/`，文件名格式为 `<插件ID>_<插件版本>_sqlite_<时间>.db`
- PostgreSQL 插件自有数据库使用独立 schema；插件建库会校验当前账号的 schema 使用和建表权限，权限不足时插件不会进入运行态
- PostgreSQL 备份和还原优先使用同主版本客户端。镜像提供 PostgreSQL 16 和 18 客户端。当默认客户端为 17 或以上且找不到同主版本工具时，PostgreSQL 12 至 15 使用镜像内的 16 客户端。源码部署需安装相应的 `pg_dump` 和 `pg_restore`，并让 MoviePilot 能从 `PATH` 或系统安装目录找到工具。
- PostgreSQL 归档校验只检查归档目录。切换前应在隔离空库实际还原一次。升级后的库可能包含旧归档未记录的表，回退到旧结构应恢复到空库。
- 默认目录为配置目录下的 `database_backup/`，可通过 `DB_BACKUP_PATH` 调整
- 备份、列举和校验可独立通过 CLI 执行
- 还原会覆盖当前数据库，执行前必须停止 MoviePilot；运行中的 Web API 和插件 SDK 不提供还原入口

## SQLite 离线压缩

定时清理删除过期记录后，SQLite 会在主库内复用释放的页。需要缩小 `user.db` 时，先创建并校验
数据库备份，停止 MoviePilot 及使用同一文件的其他进程，在主库所在磁盘预留约两倍当前主库大小
的空闲空间，再执行压缩。

```shell
moviepilot database compact --confirm
```

命令独占当前配置目录中的 `user.db`，报告压缩前后的字节数。仍有活跃连接占用数据库时会退出，
可待相关进程关闭后重试。本地源码部署也可用项目虚拟环境执行 `python -m app.cli database compact --confirm`。

Docker Compose 部署应沿用原服务的环境变量和 `/config` 挂载。

```shell
docker compose stop <service>
docker compose run --rm --no-deps --entrypoint moviepilot <service> database compact --confirm
docker compose start <service>
```

## Tool 命令

列出所有 MCP 工具：

```shell
moviepilot tool list
```

查看单个工具的参数说明：

```shell
moviepilot tool show moviepilot_api
moviepilot tool show agent_task
```

运行工具：

```shell
moviepilot tool run moviepilot_api operation_id=scheduler.list
moviepilot tool run moviepilot_api operation_id=media.search 'query={"title":"流浪地球","type":"media"}'
```

说明：

- `tool list` 用于动态发现当前服务可调用的工具
- `tool show` 会输出参数名、类型和描述
- `tool run` 参数格式固定为 `key=value`；对象、数组、布尔值和 `null` 使用合法 JSON
- 工具命令自动解析本地 REST API 的 `success/message/data` 响应信封；`tool run` 输出
  `data.result` 中的 JSON 或普通文本，返回内容为空时显示成功提示。
- REST 请求失败时显示服务端错误原因并返回非零退出码，不输出整个工具目录响应。
- MoviePilot 业务能力统一通过 `moviepilot_api` 的固定 `operation_id` 调用；不接受任意 URL、method、认证头或 Token，也不兼容旧业务工具名
- 涉及精确媒体身份的 operation 统一使用 `media_source` + `media_id`，两个字段必须成对传递并复用搜索结果
- `read_skill`、`read_file`、`read_log`、`write_file`、`edit_file` 和 `execute_command`
  属于内置 Agent 的本地敏感能力，不通过 MCP/`moviepilot tool` 暴露；插件开发时
  由 Agent 按当前用户权限直接调用这些工具。
- `read_log` 只能读取日志目录内的 `.log` 文件，单次扫描最近 1MB 并按级别、关键字
  筛选后返回有限条数的记录；该工具不修改任何文件。
- `read_skill` 会一次性返回最多 512 KiB 的 `SKILL.md` 和技能目录内其它文件的完整相对路径列表，
  不应用普通工具结果的 64 KiB 全局大小裁剪；超出时会明确标记截断，Agent 不应再用
  `read_file` 读取或绕过 `SKILL.md` 限制。
- `read_file` 单次最多返回 50KB 文件内容；超出时会截断并提示 Agent 使用
  `start_line`、`end_line` 指定更小的行号范围继续读取。

## Scheduler 命令

列出调度任务：

```shell
moviepilot scheduler list
```

立即执行调度任务：

```shell
moviepilot scheduler run subscribe_refresh
```

`scheduler list/run` 通过工具网关解析 REST 信封和内部业务响应。列表显示任务 ID、状态、
下次运行时间和名称；执行命令显示业务返回值，无返回内容时显示调用成功提示，业务失败时
显示原因并返回非零退出码。
