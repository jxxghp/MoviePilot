# 后端 PR 提交顺序

当前依赖序列为 **14 个已提交官方的 PR**，已将相邻零碎单元整合。代码锚点为 `6544f02a40a8135710649fbfff7ce73a7af5f0a3`，产品目录树仍为 `6f239ace264c5e555501ef2912987b2a813d0f3b`。准确父子关系、源码树及验收复用来源见 [源码索引](source-index.json)。

官方前置 #7638、#7640、#7642、#7643 已合入。#7639 为 `00/14`，已同步官方 `f7caf809c` 至 `b3a55fbc7ff89df0103cfa0d422ad4b9229a6585`，仅解决架构事实及统计文档冲突；完整测试 22,970 passed、22 skipped，适用静态检查与 pylint 通过。当前状态以官方 PR 为准，本次不合并或发布。

全部单元已直接提交官方 `v3`，无需等待前置合入才发起审阅。#7639 为 `00/14`，其后按 `01/14–14/14` 合入。无官方依赖分支写权限，官方视图在前置未合入时会包含累计差异；每个 PR 均附独立单元比较，不能把累计差异当作本单元的实际范围。fork PR 保留为细粒度审查依据。

| 顺序 | PR | 审查职责 | 实现锚点 |
| --- | --- | --- | --- |
| 1 | [#7656](https://github.com/jxxghp/MoviePilot/pull/7656) | 平台扩展契约与内置身份事实 | `76339baad` |
| 2 | [#7657](https://github.com/jxxghp/MoviePilot/pull/7657) | 连接资源、规则配置与固定离线升级 | `63ce0b7ef` |
| 3 | [#7658](https://github.com/jxxghp/MoviePilot/pull/7658) | 规范授权服务与仓储 | `fc25e1d74` |
| 4 | [#7659](https://github.com/jxxghp/MoviePilot/pull/7659) | 订阅及下载业务归属与提交前复核 | `eadd0a21e` |
| 5 | [#7660](https://github.com/jxxghp/MoviePilot/pull/7660) | 浏览器设备归属持久化 | `5c8265319` |
| 6 | [#7661](https://github.com/jxxghp/MoviePilot/pull/7661) | 冻结投递计划与分段恢复 | `2279b8256` |
| 7 | [#7662](https://github.com/jxxghp/MoviePilot/pull/7662) | 可信 SDK 入站与交互作用域 | `42d40a328` |
| 8 | [#7663](https://github.com/jxxghp/MoviePilot/pull/7663) | 浏览器投递及设备 API 装配 | `f9dddb800` |
| 9 | [#7664](https://github.com/jxxghp/MoviePilot/pull/7664) | 运行装配、资源入口与业务 API | `3c03d1909` |
| 10 | [#7665](https://github.com/jxxghp/MoviePilot/pull/7665) | Telegram 认证接入与分段恢复 | `0e58e9e43` |
| 11 | [#7666](https://github.com/jxxghp/MoviePilot/pull/7666) | 企业微信应用、机器人及 ClawBot | `5345e92b9` |
| 12 | [#7667](https://github.com/jxxghp/MoviePilot/pull/7667) | 其他内置平台的入站与投递实现 | `4fe7d0318` |
| 13 | [#7668](https://github.com/jxxghp/MoviePilot/pull/7668) | 审批回执、持久投递与安全回归 | `8c87368a8` |
| 14 | [#7669](https://github.com/jxxghp/MoviePilot/pull/7669) | SDK 扩展验收、架构约束与最终文档 | `6544f02a4` |

表中为实现锚点，第 14 个 PR 在该锚点后追加本次文档与索引校正；完整文档修订使用本文件所属提交或 PR 当前 HEAD。外部交付清单记录推送后实际 SHA，避免文件自引用自身提交号。

订阅和下载归属、资源与固定升级、交互上下文与可信入口、同类平台实现分别合并；授权服务、浏览器持久化、冻结投递恢复仍保留独立边界。未重排实现依赖，每组终点完整源码树等于原来已验收的阶段终点。

已由官方合入的独立测试修复保持在最终源码中。向官方移交时只提交实际剩余差异，不重复施加已存在的等价补丁。源码与测试分布不变，188 个迁移回归仍有唯一归属。

被吸收的旧 PR 与被替代的分支在新序列推送核验后退役；官方在审 PR 的分支和本序列仍在使用的前置分支继续保留。旧 PR 描述记录对应替代单元，恢复依据保存于工作区的私有引用与 Git bundle。

fork 的功能分支基线不会触发官方 v3 的完整产品 CI。PR-Agent 的占位模型凭据认证失败属于自动审查配置问题，不等于产品验证通过；移交官方时仍执行实际目标基线的门禁。

配套前端继续使用官方 PR #976；旧后端大 PR #7567 已关闭。源码审阅、正式升级、手测实例切换与发布分别执行。

后续功能分支尚未同步当前上游 Agent、Telegram 等新增实现，官方合并检查可能显示冲突，需按序处理。来源树的既有测试不能代替新官方合并树的 CI；本次没有宣称这些后续冲突已经解决。
