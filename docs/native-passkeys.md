# App 原生通行密钥

原生协议使用固定 RP `movie-pilot.org`。iOS、Android 和 HarmonyOS 直接向当前自部署实例获取一次性挑战，再调用系统认证器并把响应交还该实例。账号、凭据公钥和登录令牌仍由各实例管理，不新增中央账号库。正式启用取决于 App 最终签名、域名关联和系统能力；接口存在不表示这些外部条件已经完成。

## 实例配置

新安装无需手工填写域名环境变量：管理员先用密码/OTP 登录 App，打开“设置 → 通行密钥 → 启用当前地址”，核对弹窗中的完整入口后确认，再添加第一把 App 密钥。确认记录保存在当前实例系统配置中，三端共用。普通用户不能声明入口；匿名请求、Host 头和登录探测都不会自动添加信任地址。已有原生凭据后才显示登录页通行密钥按钮。

- `APP_DOMAIN`：完整实例入口，例如 `https://nas.example/moviepilot`（未写协议时按 `https://` 规范化）。自动加入原生认证允许列表。
- `PASSKEY_NATIVE_INSTANCE_URLS`：逗号分隔的额外入口，例如内网地址、备用域名或反代子路径。只有管理员可以声明；不能使用通配符。也可通过 App 的“启用当前地址”添加允许入口，最多 32 个；未声明的入口无法注册或登录。
- `PASSKEY_NATIVE_IOS_ORIGIN`：默认 `https://movie-pilot.org`，仍必须在最终安装包和官方域名完成 Associated Domains 关联。
- `PASSKEY_NATIVE_ANDROID_ORIGIN`：默认内置官方正式 APK 签名证书来源 `android:apk-key-hash:EMhXiAVptikj1He-2TWXkQOJ0ODMwVzfYSDteTSTSgw`（对应 `https://movie-pilot.org/.well-known/assetlinks.json` 中的证书 SHA-256 无填充 Base64URL）。不能填写调试证书或仅凭包名信任安装包。轮换期间可逗号分隔受信任证书来源。
- `PASSKEY_NATIVE_HARMONY_ORIGIN`：默认 `https://movie-pilot.org`（对应 `https://movie-pilot.org/.well-known/applinking.json`）。仍需在华为控制台完成 App Linking 域名验证并在 HarmonyOS 6.0+ 正式签名包真机核验实际 `clientDataJSON` 来源；若平台返回不同的原生来源，须先更新校验契约与对应测试，不能临时跳过来源验证。

推荐使用有效 TLS 的 HTTPS 实例。内网 HTTP 的链路不提供保密性，固定 RP 不能保护被窃取的会话令牌；自签名 TLS 也须由用户独立确认信任。配置入口会规范化协议、主机、默认端口和尾斜线，保留非默认端口及反代路径。别名之间的账号归属仍由同一个实例数据库决定。

## REST 协议

路径前缀为 `/api/v1/mfa/passkey`，平台取值 `ios`、`android`、`harmony`。

| 接口 | 认证 | 请求与响应 |
|---|---|---|
| `GET /native/status?platform=...&instance_url=...` | 匿名 | 标准包装 `data={available,enabled,reason}`；`instance_url` 可选，传入时会核验该地址是否已声明；`available` 表示配置具备签发条件，`enabled` 还要求本实例已有原生凭据，`reason` 在不可用时返回 `platform_not_configured`、`instance_url_not_configured` 或 `instance_url_mismatch` |
| `POST /native/instance` | 活跃管理员 | `{platform,instance_url}`；明确确认后幂等、原子追加允许入口，返回与 status 相同的数据；普通用户 403，非法入口/禁用平台 400 |
| `POST /native/register/start` | 当前活跃用户 | `{platform,instance_url,name?,password}`；`password` 为当前登录密码，用于确认新增敏感凭据；标准包装 `data={options,transaction_token}` |
| `POST /native/register/finish` | 同一用户 | `{credential,transaction_token}`；标准成功/失败包装 |
| `POST /native/authenticate/start` | 匿名 | `{platform,instance_url,username?}`；标准包装 `data={options,transaction_token}` |
| `POST /native/authenticate/finish` | 匿名 | `{credential,transaction_token}`；成功返回既有 Token 原始合同，失败为 HTTP 401 |
| `GET /list` | 当前活跃用户 | 既有列表合同新增 `client=web|native` 与可空 `platform`，不返回凭据公钥或 user handle |
| `POST /delete` | 当前活跃用户 | 沿用 `{passkey_id,password}`；服务端校验密码和用户归属 |

`instance_url` 仅用于在管理员声明的允许列表中选择当前入口，不能决定 RP、Origin 或目标用户。注册不依赖 enabled：已登录用户可以添加第一把原生密钥。客户端只在用户点击后调用系统能力，不能因网络错误、取消或超时自动重试一次性认证。

## 挑战与安全边界

原生 challenge 解码后固定为 69 字节：`MPN1\0`（5 字节）+ `SHA-256(规范化完整实例入口)`（32 字节）+ 安全随机数（32 字节）。三端必须在调起系统认证器前验证标记和当前实例摘要，防止恶意实例转发另一实例的挑战；仅校验固定 RP 不足以提供这项隔离。

服务端保存一次性事务令牌、挑战、注册/登录用途、native 类别、固定 RP、平台、签发时精确来源列表、预绑定用户及当前实例允许的凭据列表。完成接口先原子消费事务，再校验全部边界；来源与当前配置取交集以支持撤销。实例入口按非过渡 UTS46、压缩 IPv6、UTF-8 路径及大写百分号转义规范化，保留编码斜杠；后台与 App 的同源黄金向量共同约束 MPN1 摘要。任何完成尝试都会使事务失效。原生流程始终要求用户验证，不随网页 `PASSKEY_REQUIRE_UV` 降级。

注册 user handle 为当前实例当前用户的 32 字节随机标识，从本实例该用户已有原生记录复用；不能由用户名、数据库 ID 或 APP_DOMAIN 确定性派生。相同用户名或 localhost 配置的不同实例仍互相隔离。系统凭据 ID 必须属于签发时允许列表和当前数据库用户，客户端不能自报用户范围。

## 迁移与回退

数据库迁移 `bd47f1c9e2a6` 为 passkey 增加可空 `rp_id`、`platform`、`user_handle`，不重写旧凭据。旧记录的 RP 保持空标记，只走原有网页协议；原生记录只能通过 native 协议验证。原生注册平台是管理元数据，不阻止经系统同步的同一凭据跨支持平台登录。

旧网页密钥受实例原 RP 绑定，不能修改元数据后冒充固定 RP 的原生密钥。用户先用现有密码/OTP 登录升级后的 App，在“设置 → 通行密钥”添加新的 App 密钥；网页旧密钥仍可使用并独立删除。旧后端或未配置平台隐藏原生登录入口，保留密码和 Cloudflare Access 入口，不自动打开浏览器补偿。

回退 App 不删除数据库凭据。若要回退数据库结构，须先通过当前账号设置删除原生密钥；迁移会在仍有原生记录时拒绝 downgrade，避免将其误分类为网页凭据。删除服务器记录不自动移除系统密码管理器的私钥，需要时由用户自行移除。

## 发布验收

iOS 需要最终 Team ID + Bundle ID、带 `webcredentials:movie-pilot.org` 的有效签名 entitlement，以及同域 AASA 的对应 App ID。未签名 IPA 或任意个人重签不能假设继承正式关联。Android 需要最终安装包证书对应的 `assetlinks.json`，后台来源必须与相同证书一致。HarmonyOS 从 6.0.0 / API 20 提供 FIDO2，仍需核对精确 RP 的 App Linking、正式 appIdentifier、系统能力和实际 clientDataJSON origin；不支持的设备保留原登录方式。

上线前在各支持系统真机验证：首次注册、正常登录无浏览器、取消/超时、切换实例/账号、不同账号同名、不同实例相同本地 ID、反代子路径、旧网页密钥并存、删除和重放拒绝。构建、模拟器和合成密码学测试分别记录，不能替代正式签名与真机验收。
