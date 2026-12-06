# 存储多实例合同、迁移与回退

本文对应多实例改造后的源码合同；发布前须与配套前端、App 和插件版本一起核对。运行设置不是插件的账号数据库，`FileItem.storage` 也不是可强转成枚举的品牌名。

## 身份与顺序

| 字段 | 含义 | 约束 |
| --- | --- | --- |
| `StorageConf.id` | 不可变的账号实例身份 | 精确、区分大小写；不因改名或排序变化 |
| `StorageConf.type` | 提供方/驱动类型 | 内置类型或动态注册类型；不用于区分同类型账号 |
| `StorageConf.name` | 可编辑的展示名称 | 仅用于界面，不作权限、缓存、路径或任务键 |
| `StorageConf.config` | 该实例的连接/授权配置 | 仅对应实例的管理接口读写，不出现在公开选项中 |

本地存储固定为 `id=local`，只允许一个。非本地类型允许多个实例。实例 ID 为 1–48 位字母、数字、点、下划线或连字符，不能是单个英文字母，不能与提供方类型或 `local` 冲突。不要解析 ID 的前缀猜测类型，也不要把用户名称当 ID。

解析顺序是**精确 ID 优先，其次按配置顺序取该类型第一项**。类型别名在一次宿主调用、插件回调或新任务准入时固定，执行中改序不会换账号；下一次新调用才使用新首项。已删除的精确身份不得回落到兄弟账号。部分兼容查询会返回空结果而非 422，调用方必须检查业务结果；不能把 HTTP 200 当作操作成功。

## 旧数据与持久任务

- 无 ID 的旧配置读取时生成确定性的兼容身份，只投影返回值，不在读取时迁移数据库。首次显式保存后持久化身份；凭据、名称与目录路径不参与身份计算。
- 旧客户端省略 ID 保存时，事务内先按同类型唯一名称、再按同类型原顺序协调原记录，保留省略的连接配置和扩展字段。新客户端应始终回传 ID，避免重复名称产生歧义。
- 元数据保存与连接配置刷新分离。账号授权刷新采用精确 ID 的原子更新，不能用旧列表覆盖兄弟账号或并发刷新的凭据。
- 旧目录、FileItem、历史和已冻结检查点继续按原形状读取；不批量改写历史 JSON、版本、指纹、操作 ID 或执行回执。
- 新任务保存纯身份快照，工作流、计划执行、历史重试和删除继续使用其已固定身份；读取凭据时仍查该 ID 的最新配置。账号被删或换型时停止操作，不借重新排序选择另一账号。
- 原始旧 Rclone 记录保留其默认配置文件兼容；新实例不能隐式继承默认 CLI 配置，重新排序也不会转移该旧配置的所有权。

## REST 合同

正常 REST 结果沿用 `{success, message, data}`。公开选项不包含 config、密码、token 或授权会话。

| 入口 | 多实例语义 |
| --- | --- |
| `GET /api/v1/storage/options` | 所有实例的 `id/type/name`；旧 `type/name` 字段保留，旧服务端可能没有 id |
| `GET /api/v1/storage/catalog` | 可新增提供方类型与展示元数据；包含已注册自定义类型，每种类型一项 |
| `POST /api/v1/storage/instances` | 管理员保存完整有序 `[{id?,type,name}]` 元数据列表；省略的已有项表示删除；不接受 config |
| `POST /api/v1/storage/manage` | `target` 使用精确 ID；旧类型仍指向首项；动作及 params 维持原合同 |
| `GET /api/v1/storage/directories` | 目录的源 storage 与 library_storage 各自独立，可能是 ID 或旧类型 |
| `POST /api/v1/storage/list` 等文件接口 | 完整 FileItem 中的 storage 使用实例 ID，保留 fileid/parent_fileid/drive_id/pickcode 等原始字段 |
| 手动整理、下载路径、工作流、历史及播放票据 | 连同路径保存/传递账号身份，不能只用 path 或 fileid 去重 |

`/storage/instances` 是完整列表替换，不是增量 PATCH。新账号可使用合法的稳定 ID，旧账号不能改变 ID 或 type。元数据层拒绝重复 ID、第二个 local 或既有 ID 换型；具体新增和授权表单仍由对应提供方负责。

目录 URI 沿用 `<storage>:/path`，storage 可以是精确实例 ID 或兼容旧提供方引用。POSIX 本地路径和 Windows 盘符路径保留原意。构造与拆分应使用 FileURI/共享工具，不使用 `split(':')` 截断 Windows 路径。两个账号的相同 `/downloads/video.mkv` 或 fileid 不是同一文件。

## 插件兼容边界

稳定插件入口为 `app.sdk.services.StorageHelper`、`app.chain.storage.StorageChain`、`app.schemas.file.FileItem` 等公开合同。`get_storagies()` 的历史拼写保留；返回列表中的 id/type/name 具有上述含义。`get_storage/set_storage/reset_storage` 接受精确 ID，旧类型只定位首项。

未声明能力的存储模块、StorageOperSelection 适配器和整理提供方只处理首实例的类型兼容视图。第二实例的明确请求不会伪装成首实例。完成账号隔离后，在插件类上声明 **`supports_storage_instances = True`**；必须是布尔 True，字符串或数字不算。插件自己按类型创建的单个 SDK 客户端、私有数据库、monkeypatch 与缓存不会被宿主自动改造。

七类公开文件广播（TransferComplete/Failed、SubtitleTransferComplete/Failed、AudioTransferComplete/Failed、MetadataScrape）在每个插件处理器入口复制已知 FileItem/TransferInfo/事件 DTO：旧插件得到首实例类型；含第二或失效实例的组合载荷跳过该旧处理器；实例感知插件得到精确 ID。原事件、其他处理器、宿主、outbox 和历史载荷不被改写。链式可变回写事件不采用这套广播投影。

插件必须按实例隔离客户端、授权轮询、刷新锁、缓存、容量、快照、去重和文件清理。仅处理本机文件的插件应明确检查 `storage == 'local'`，不能因本机恰好存在同名远端路径就执行文件操作。`plan_transfer/execute_transfer_plan` 是宿主内部计划边界，不是新增插件模块端口。

前端插件 SDK 的 `catalogs.storages()` 与 `files.select()` **默认保留首类型视图**；新插件显式传 `{instances: true}` 才选择全部账号并得到精确 ID。这与原始 REST `/storage/options` 返回全部实例是两个不同层次的合同。

插件扩展步骤与完整扫描报告在 MoviePilot-Plugins 的 `docs/storage-instances.md` 和 `docs/storage-instance-audit-20261202.md`；Web SDK 在 MoviePilot-Frontend 的 `docs/plugin-frontend-sdk.md`。

## 升级、验收与降级

1. 升级前停止新整理准入，等待或记录在途任务，制作**同一时点的完整 CONFIG_DIR 与数据库备份**，包括原配置、历史和持久执行账本；不能只备份一段 Storages JSON。
2. 在隔离副本验证旧配置只读、首项选择、目录及已有任务；再同时更新配套客户端。旧客户端可继续传类型，但只选择首实例。
3. 逐个新增账号并命名，分别验证浏览、读写、授权刷新、容量和同路径文件；先用可恢复样本测试跨账号复制/移动。链接能力取决于实际实例与提供方，不能由“同类型”推导支持。
4. 重排前核对仍按类型索引的旧插件和客户端。它们的新调用将转向新的首实例；已经固定身份的任务不随重排转移。
5. 要降级到单实例旧版本，先停机并停止所有新实例任务。旧二进制不能解释新增 ID；**可靠回退是恢复一致的升级前配置与数据库备份及匹配版本**，再核对升级后对真实文件的改动。不要把 ID 批量扁平化成 type，不要只覆盖数据库或只恢复配置。

向前兼容旧数据不等于支持无损自动降级。新增账号和升级后的文件副作用不能靠恢复数据库撤销，必须单独保留备份并人工核对。

本次代码验收区分源码单测、隔离后端/前端 HTTP 与浏览器、原生构建/模拟器、真实账号四层证据；沙箱、静态插件扫描或无设备的 Harmony 构建不代替真实网盘和真机验收。
