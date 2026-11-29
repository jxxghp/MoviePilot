# 后端 PR 提交顺序

当前依赖序列为 **14 个已提交官方的 PR**，已将相邻零碎单元整合。代码锚点为 `0b2551ab96c089c17ab88bcf27d836a7e1648f9b`，产品目录树仍为 `9f0e88e9cf9f03e71835f5cad7e95729bdb8d6a8`。准确父子关系、源码树及验收复用来源见 [源码索引](source-index.json)。

官方前置 #7638、#7640、#7642、#7643 已合入。#7639 为 `00/14`，已同步官方 `f7caf809c` 至 `b3a55fbc7ff89df0103cfa0d422ad4b9229a6585`，仅解决架构事实及统计文档冲突；完整测试 22,970 passed、22 skipped，适用静态检查与 pylint 通过。当前状态以官方 PR 为准，本次不合并或发布。

全部单元已直接提交官方 `v3`，无需等待前置合入才发起审阅。#7639 为 `00/14`，其后按 `01/14–14/14` 合入。无官方依赖分支写权限，官方视图在前置未合入时会包含累计差异；每个 PR 均附独立单元比较，不能把累计差异当作本单元的实际范围。fork PR 保留为细粒度审查依据。

| 顺序 | PR | 审查职责 | 实现锚点 |
| --- | --- | --- | --- |
| 1 | [#7656](https://github.com/jxxghp/MoviePilot/pull/7656) | 平台扩展契约与内置身份事实 | `7f0404887` |
| 2 | [#7657](https://github.com/jxxghp/MoviePilot/pull/7657) | 连接资源、规则配置与固定离线升级 | `a5f776ae0` |
| 3 | [#7658](https://github.com/jxxghp/MoviePilot/pull/7658) | 规范授权服务与仓储 | `4ca0fa041` |
| 4 | [#7659](https://github.com/jxxghp/MoviePilot/pull/7659) | 订阅及下载业务归属与提交前复核 | `28ac113f6` |
| 5 | [#7660](https://github.com/jxxghp/MoviePilot/pull/7660) | 浏览器设备归属持久化 | `725c8c8aa` |
| 6 | [#7661](https://github.com/jxxghp/MoviePilot/pull/7661) | 冻结投递计划与分段恢复 | `af4d9cda1` |
| 7 | [#7662](https://github.com/jxxghp/MoviePilot/pull/7662) | 可信 SDK 入站与交互作用域 | `4818e95c7` |
| 8 | [#7663](https://github.com/jxxghp/MoviePilot/pull/7663) | 浏览器投递及设备 API 装配 | `fbd14d84b` |
| 9 | [#7664](https://github.com/jxxghp/MoviePilot/pull/7664) | 运行装配、资源入口与业务 API | `163298ff6` |
| 10 | [#7665](https://github.com/jxxghp/MoviePilot/pull/7665) | Telegram 认证接入与分段恢复 | `807852d63` |
| 11 | [#7666](https://github.com/jxxghp/MoviePilot/pull/7666) | 企业微信应用、机器人及 ClawBot | `8f0373fd2` |
| 12 | [#7667](https://github.com/jxxghp/MoviePilot/pull/7667) | 其他内置平台的入站与投递实现 | `9f4d9d231` |
| 13 | [#7668](https://github.com/jxxghp/MoviePilot/pull/7668) | 审批回执、持久投递与安全回归 | `9ee0192b7` |
| 14 | [#7669](https://github.com/jxxghp/MoviePilot/pull/7669) | SDK 扩展验收、架构约束与最终文档 | `0b2551ab9` |

表中为实现锚点，第 14 个 PR 在该锚点后追加本次文档与索引校正；完整文档修订使用本文件所属提交或 PR 当前 HEAD。外部交付清单记录推送后实际 SHA，避免文件自引用自身提交号。

订阅和下载归属、资源与固定升级、交互上下文与可信入口、同类平台实现分别合并；授权服务、浏览器持久化、冻结投递恢复仍保留独立边界。未重排实现依赖，每组终点完整源码树等于原来已验收的阶段终点。

已由官方合入的独立测试修复保持在最终源码中。向官方移交时只提交实际剩余差异，不重复施加已存在的等价补丁。源码与测试分布不变，188 个迁移回归仍有唯一归属。

被吸收的旧 PR 与被替代的分支在新序列推送核验后退役；官方在审 PR 的分支和本序列仍在使用的前置分支继续保留。旧 PR 描述记录对应替代单元，恢复依据保存于工作区的私有引用与 Git bundle。

fork 的功能分支基线不会触发官方 v3 的完整产品 CI。PR-Agent 的占位模型凭据认证失败属于自动审查配置问题，不等于产品验证通过；移交官方时仍执行实际目标基线的门禁。

配套前端继续使用官方 PR #976；旧后端大 PR #7567 已关闭。源码审阅、正式升级、手测实例切换与发布分别执行。

十四个功能分支已按依赖顺序同步官方 `151a4547e10cc07051fdb7fd05b10479fecedb7d`，Agent、Telegram、订阅活动及事实快照冲突已逐处处理并重新验证。每个 PR 保留原 head 为祖先，使用普通快进推送；推送后可合并状态与 CI 按精确提交核对。之后官方新增变更仍需重新判断，不以本轮状态承诺未来基线。
