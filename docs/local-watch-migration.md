# 把成员的 Emby 观看记录迁入 MoviePilot 自有库

这个离线命令支持使用 SQLite 或 PostgreSQL 的 V3 自有库。它读取一名成员授权导出的 JSON，把已看状态或续播位置写入该成员的 MoviePilot 用户配置。它不会登录 Emby、删除源记录或修改视频、NFO 及其他成员的历史。

## 准备

1. 确认接收人是已启用的 MoviePilot 本地账号。检查该成员有权浏览目标目录，电影和剧集已经入库，服务器能通过本地 `ffprobe` 读取时长。
2. 为一名 Emby 成员导出 `Users/{UserId}/Items` 的电影和单集数据。保留 `Items` 数组或直接保存数组，分页时把同一成员各页的条目合并。请勿包含令牌、请求头或完整播放 URL。输入和计划文件分别限 64 MiB，较大的库按作品分批。
3. 进入部署环境的 MoviePilot 后端源码根目录，激活项目虚拟环境，使用与服务端相同的视频挂载点。停止连接该实例的 MoviePilot 服务，备份配置目录和数据库。使用 PostgreSQL 时保持数据库服务运行。MoviePilot 会缓存用户配置，离线写入后需要重新启动服务。
4. 将 `CONFIG_DIR` 设为当前实例配置目录的绝对路径，确认目录内有 `media-libraries.json`。请在与部署时相同的环境中执行，核对 `DB_TYPE` 与实际数据库一致。工具只连接现有数据库，不创建库表。

- **SQLite** 使用 `DB_TYPE=sqlite`，配置目录内应有现存的 `user.db`。此前生成的 SQLite 计划仍可用于原实例。
- **PostgreSQL** 使用 `DB_TYPE=postgresql`，沿用实例的 `DB_POSTGRESQL_HOST`、`DB_POSTGRESQL_PORT`、`DB_POSTGRESQL_DATABASE`、`DB_POSTGRESQL_USERNAME`、`DB_POSTGRESQL_PASSWORD` 和 `DB_CONNECT_ARGS`。通过部署环境提供连接信息，请勿在命令参数、导出或计划中写入密码。预览、应用及撤回需使用相同的数据库地址、数据库名和模式。连接失败时工具会退出，即使配置目录中另有 `user.db` 也不会向它写入。

以下是简化的单成员导出示例。`RunTimeTicks` 和 `PlaybackPositionTicks` 每 10,000 个单位等于一毫秒。电影将在 65.432 秒处续播，第二集将标记为已看。

```json
{
  "Items": [
    {
      "Type": "Movie",
      "Name": "电影",
      "ProductionYear": 2025,
      "ProviderIds": {"Tmdb": "321"},
      "RunTimeTicks": 12000000000,
      "UserData": {
        "Played": false,
        "PlaybackPositionTicks": 654320000,
        "LastPlayedDate": "2025-01-01T00:00:00Z"
      }
    },
    {
      "Type": "Episode",
      "SeriesName": "剧名",
      "ParentIndexNumber": 1,
      "IndexNumber": 2,
      "RunTimeTicks": 12000000000,
      "UserData": {"Played": true}
    }
  ]
}
```

## 预览、确认和撤回

把以下路径、`alice` 及 `SOURCE_USER_ID` 替换为实际值。`--member` 是目标 MoviePilot 用户名，`--emby-user` 是导出所属的 Emby 用户编号。导出中出现不一致的 `UserId` 时整批拒绝。部分导出没有成员编号，这时需要操作者自行核实来源。

```bash
export CONFIG_DIR=/srv/moviepilot/config
python -m scripts.migrate_local_watch preview \
  --member alice --emby-user SOURCE_USER_ID \
  --export /srv/private/alice-items.json \
  --plan /srv/private/alice-plan.json
```

预览以只读方式打开数据库，独占创建权限为 `0600` 的新计划文件。核对 `member`、`emby_user`、拟写入的 `changes` 及按原数组序号列出的 `rejected`。序号从 1 开始。计划中的 `before` 是原有记录，`after` 是拟写入记录。计划含个人历史和回滚所需的数据，请保存在仅维护者可访问的目录中。已有计划不会被覆盖。

- 电影优先匹配同类型 TMDB 编号，缺失时使用片名和年份。剧集优先匹配单集 TMDB 编号并核对季集号，缺失时核对剧名和季集号。第 0 季保留为特别篇。冲突的 TMDB 编号不会通过片名兜底。
- 所有匹配都核对时长，允许误差为导出时长的 2%，最少 30 秒，最多 120 秒。时长未知、匹配不唯一、同一批重复目标、无有效断点且未看的记录均跳过。
- 默认保留已有记录。若要采用更新的 Emby 记录，请用新计划路径重新预览并添加 `--prefer-newer`。只有双方更新时间已知且 Emby 的时间更晚时才替换，活动会话始终保留。缺少 `LastPlayedDate` 的记录不会用当前时间伪造观看顺序。

确认内容后，使用本次预览输出的完整 `apply-` 确认码。文件内容或操作类型变更会使确认码失效。请只使用自己预览生成的计划和确认码。

```bash
python -m scripts.migrate_local_watch apply \
  --member alice --plan /srv/private/alice-plan.json \
  --confirm apply-REPLACE_WITH_DIGEST
```

应用会复核成员身份、目录授权、媒体版本和原有记录。账号或版本变动时重新预览。数据库写入在同一事务内完成，遇到错误整批撤销。PostgreSQL 还会在写入事务中锁定目标成员，逐项按原值检查后再写入。预览后已有新播放的条目会被跳过。命令成功后重启 MoviePilot，以该成员登录检查“继续观看”和已看标记。

需要撤回时再次停服，使用**同一份计划**及预览输出的完整 `rollback-` 确认码。

```bash
python -m scripts.migrate_local_watch rollback \
  --member alice --plan /srv/private/alice-plan.json \
  --confirm rollback-REPLACE_WITH_DIGEST
```

撤回仅处理仍与本次迁移写入值完全一致的条目。此前已有记录的恢复原值，此前无记录的移除本次新增值。迁移后的新播放、已看操作与其他变化都会保留。完成后重新启动服务。退出码 `0` 表示处理完成，包含正常跳过的条目，`2` 表示输入、授权或存储检查失败。
