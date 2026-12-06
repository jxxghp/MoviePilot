# 后端 PR 提交顺序

当前依赖序列为 **14 个已提交官方的 PR**，已将相邻零碎单元整合。代码锚点为 `fb885bda8a47c2f9a01323b00fc3328ca3805cfc`，产品目录树为 `c5f89c12d37e0930986405c97d29f7ba7b9bdf58`。准确父子关系、源码树及验收复用来源见 [源码索引](source-index.json)。

官方前置 #7638、#7640、#7642、#7643 已合入。#7639 为 `00/14`，本轮同步官方 `e63b3d45a` 后的修订为 `c11912b115f0ed0b229ad5a41c0c6b7fc52d8c9a`。

全部单元已直接提交官方 `v3`，无需等待前置合入才发起审阅。#7639 为 `00/14`，其后按 `01/14–14/14` 合入。无官方依赖分支写权限，官方视图在前置未合入时会包含累计差异；每个 PR 均附独立单元比较，不能把累计差异当作本单元的实际范围。fork PR 保留为细粒度审查依据。

| 顺序 | PR | 审查职责 | 实现锚点 |
| --- | --- | --- | --- |
| 1 | [#7656](https://github.com/jxxghp/MoviePilot/pull/7656) | 平台扩展契约与内置身份事实 | `03f8fd77d` |
| 2 | [#7657](https://github.com/jxxghp/MoviePilot/pull/7657) | 连接资源、规则配置与固定离线升级 | `36347d727` |
| 3 | [#7658](https://github.com/jxxghp/MoviePilot/pull/7658) | 规范授权服务与仓储 | `6dd510f27` |
| 4 | [#7659](https://github.com/jxxghp/MoviePilot/pull/7659) | 订阅及下载业务归属与提交前复核 | `d9e659d6f` |
| 5 | [#7660](https://github.com/jxxghp/MoviePilot/pull/7660) | 浏览器设备归属持久化 | `5d69746ee` |
| 6 | [#7661](https://github.com/jxxghp/MoviePilot/pull/7661) | 冻结投递计划与分段恢复 | `03fb8b8e1` |
| 7 | [#7662](https://github.com/jxxghp/MoviePilot/pull/7662) | 可信 SDK 入站与交互作用域 | `070e0daaf` |
| 8 | [#7663](https://github.com/jxxghp/MoviePilot/pull/7663) | 浏览器投递及设备 API 装配 | `6fc662735` |
| 9 | [#7664](https://github.com/jxxghp/MoviePilot/pull/7664) | 运行装配、资源入口与业务 API | `3d4eae1d1` |
| 10 | [#7665](https://github.com/jxxghp/MoviePilot/pull/7665) | Telegram 认证接入与分段恢复 | `4881c9221` |
| 11 | [#7666](https://github.com/jxxghp/MoviePilot/pull/7666) | 企业微信应用、机器人及 ClawBot | `3e93f03b4` |
| 12 | [#7667](https://github.com/jxxghp/MoviePilot/pull/7667) | 其他内置平台的入站与投递实现 | `e6f4a29d4` |
| 13 | [#7668](https://github.com/jxxghp/MoviePilot/pull/7668) | 审批回执、持久投递与安全回归 | `f80c61e55` |
| 14 | [#7669](https://github.com/jxxghp/MoviePilot/pull/7669) | SDK 扩展验收、架构约束与最终文档 | `fb885bda8` |

表中为实现锚点，第 14 个 PR 在该锚点后追加本次文档与索引校正；完整文档修订使用本文件所属提交或 PR 当前 HEAD。外部交付清单记录推送后实际 SHA，避免文件自引用自身提交号。

订阅和下载归属、资源与固定升级、交互上下文与可信入口、同类平台实现分别合并；授权服务、浏览器持久化、冻结投递恢复仍保留独立边界。未重排实现依赖，每组终点完整源码树等于原来已验收的阶段终点。

已由官方合入的独立测试修复保持在最终源码中。向官方移交时只提交实际剩余差异，不重复施加已存在的等价补丁。源码与测试分布不变，188 个迁移回归仍有唯一归属。

被吸收的旧 PR 与被替代的分支在新序列推送核验后退役；官方在审 PR 的分支和本序列仍在使用的前置分支继续保留。旧 PR 描述记录对应替代单元，恢复依据保存于工作区的私有引用与 Git bundle。

fork 的功能分支基线不会触发官方 v3 的完整产品 CI。PR-Agent 的占位模型凭据认证失败属于自动审查配置问题，不等于产品验证通过；移交官方时仍执行实际目标基线的门禁。

配套前端继续使用官方 PR #976；旧后端大 PR #7567 已关闭。源码审阅、正式升级、手测实例切换与发布分别执行。

本轮所有单元同步到官方 `e63b3d45a3c50443fb71ad0c786c642b151a9b0b`。TrimeMedia 移除的两条依赖已反映到每个单元的架构快照和统计，并通过逐树扫描核对。
