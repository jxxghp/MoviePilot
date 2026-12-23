# MoviePilot Docker A/B Harness

该工具用同一个冻结 Docker substrate 对两个 Git commit 做源码级 A/B。派生镜像会先清空
`/app`，复制目标 commit 的完整 `git archive`，再从 substrate 注入镜像构建阶段生成的插件目录、
`sites.*.so` 和 `user.sites.v3.bin`。如果依赖或 Docker substrate 输入发生变化，工具会拒绝继续，
避免把外部构建输入漂移误算成性能收益。

工具不会读取工作区或容器内的 `app.env`，不挂载真实配置、媒体目录或 Docker socket。固定配置只使用
内置实验室占位凭据，样本不发布主机端口，并运行在无外网的 internal network。

构建时请将环境变量 LITE_IMAGE 设为与对照提交匹配的 Lite 镜像摘要。

## 分阶段执行

所有全局参数必须放在子命令前。结果默认写到系统临时目录下的
`moviepilot-perf-results/<campaign>/`。

```bash
PYTHON=../.venv/bin/python
CAMPAIGN=lite-perf-001

${PYTHON} scripts/perf/moviepilot_docker_ab.py \
  --campaign "${CAMPAIGN}" \
  --substrate "$LITE_IMAGE" build --before-ref origin/lite --after-ref HEAD

${PYTHON} scripts/perf/moviepilot_docker_ab.py \
  --campaign "${CAMPAIGN}" \
  seed

${PYTHON} scripts/perf/moviepilot_docker_ab.py \
  --campaign "${CAMPAIGN}" \
  sample --variant before --index 1 --points 1,5,10,30
```

开发 harness 时可以用小数分钟做短冒烟，例如 `--points 0,0.02`。正式数据必须保持
`1,5,10,30`。

## 完整三组 A/B

```bash
../.venv/bin/python scripts/perf/moviepilot_docker_ab.py \
  --campaign lite-perf-001 \
  --substrate "$LITE_IMAGE" run \
  --before-ref origin/lite \
  --after-ref HEAD \
  --points 1,5,10,30
```

执行顺序固定为：

```text
Before-1 → After-1 → After-2 → Before-2 → Before-3 → After-3
```

每个样本都从 SQLite seed 克隆新的命名 volume。样本结束后立即移除容器和样本卷；
完整 `run` 结束后还会移除 campaign seed 与 internal network。派生镜像和本地结果保留，便于复核。

## 输出

```text
<output>/<campaign>/
├── build.json
├── seed.json
├── results.json
├── report.md
└── samples/
    ├── before-1/
    │   ├── result.json
    │   ├── container.log
    │   └── modules/
    └── ...
```

- `results.json`：Engine stats、进程 PSS/USS/RSS/线程、网络累计值和模块前缀计数；
- `report.md`：三次原值与中位数 Before/After 汇总；
- `modules/`：由目标 MoviePilot Python 进程自身写出的完整 `sys.modules` 名称清单；
- `container.log`：已移除实验室凭据值和本地实例 UUID。

容器 working set 统一按 Docker Engine API 的
`memory_stats.usage - memory_stats.stats.inactive_file` 计算。进程 PSS 仅用于归因，不能替代容器指标。

## 清理

清理严格限定到 campaign 标签；不会执行 Docker prune：

```bash
../.venv/bin/python scripts/perf/moviepilot_docker_ab.py \
  --campaign lite-perf-001 cleanup --images
```

本地 JSON、Markdown 和日志不会被 `cleanup` 删除。

## Python 3.14 free-threaded 镜像 A/B

`free_threaded_ab.py` 用于正式发布前在同一 Docker daemon、相同 CPU/内存限制下比较
`moviepilot-v3` 与 `moviepilot-v3t`。它不构建镜像，只接受两份
`repository@sha256:<digest>` 不可变引用，并要求镜像标签证明两者来自相同源码 revision 和版本。
未使用 `--pull` 时，digest 也可以是本机 Docker image ID，供依赖尚未发布前验收本地候选。

preflight 会验证 Python 3.14、GIL 状态、`thread_inherit_context`、MoviePilot-Rust 0.3 的
`jieba_cut`/中文转换入口，以及标准与 free-threaded 镜像互斥的原生依赖 profile。正式样本使用
固定 seed 和 fixture hash，按 `v3-1 → v3t-1 → v3t-2 → v3-2 → v3-3 → v3t-3`
交替执行真实 readiness 启动，并把应用识别热点明确分成 `V3 + Python`、`V3 + Rust`、
`V3t + Rust` 三组。两种镜像的纯 Python 并发与直接 Rust 并发是解释器/ABI 探针，不代表产品 Rust
开关的第三组结果；PostgreSQL 驱动选择使用不连接数据库的命令单独验证。

```bash
../.venv/bin/python scripts/perf/free_threaded_ab.py \
  --campaign v3-ft-001 \
  --standard-image 'jxxghp/moviepilot-v3@sha256:<64-hex-digest>' \
  --free-threaded-image 'jxxghp/moviepilot-v3t@sha256:<64-hex-digest>' \
  --pull
```

结果默认写入系统临时目录的 `moviepilot-free-threaded-ab/<campaign>/`：

- `results.json` 使用 `schema_version` 保存镜像身份、preflight、阈值、原始样本与中位数；
- `report.md` 提供维护者可读摘要；
- `samples/` 保存六个交替样本，便于排查离群值。

退出码 `0` 表示合同与性能阈值通过，`1` 表示样本有效但出现性能回退，`2` 表示 digest、ABI、
依赖、语义、驱动、启动或样本完整性不成立。该工具只用于隔离的本地长 A/B，不接真实凭据、用户数据库、
媒体目录或外网，也不加入常规 CI。

## 模块关闭事件循环 A/B

`module_shutdown_ab.py` 使用隔离资源 owner，分别测量 `stop_modules()` 内部同步关闭和生命周期总入口的
同步关闭。默认制造 50ms 同步等待，并观察 10ms 心跳是否在关闭完成前执行：

```bash
../.venv-test/bin/python scripts/perf/module_shutdown_ab.py \
  --block-ms 50 \
  --heartbeat-ms 10 \
  --samples 7
```

分别在 Before/After revision 运行相同参数并保存 JSON。总关闭耗时应保持接近固定等待时间；心跳中位延迟
用于判断事件循环是否被同步 owner 占用，所有样本在关闭完成前执行心跳属于正确性门禁。探针不启动真实
模块、线程池、数据库、配置或网络。

## TaskRegistry 跨线程提交 A/B

`task_registry_ab.py` 验证目标事件循环尚未分发 callback 时执行 shutdown，pending completion 与原始
coroutine 是否取得明确终态，同时采集跨线程提交最小协程的提交和完成耗时。分别在 Before/After revision
运行相同参数并保留两份 JSON，即可比较正确性与固定负载开销：

```bash
../.venv-test/bin/python scripts/perf/task_registry_ab.py \
  --iterations 2000 \
  --samples 7
```

该探针不访问数据库、配置或网络。吞吐结果用于识别可重复回退，不作为跨机器性能阈值；pending completion
取消且 coroutine 关闭属于正确性门禁。

### PostgreSQL 同步驱动三方案

`postgresql_driver_ab.py` 在同一 PostgreSQL 容器中比较标准 V3/psycopg2、标准
V3/psycopg3 binary 和 V3t/psycopg3 C。三个输入镜像必须来自相同源码 revision 和产品版本；
标准 V3/psycopg3 镜像是只增加该驱动的本地验证衍生镜像，不是发布制品。

```bash
../.venv/bin/python scripts/perf/postgresql_driver_ab.py \
  --campaign v3-ft-pg-001 \
  --postgres-container moviepilot-pg-ab \
  --dsn 'postgresql://moviepilot:<benchmark-password>@127.0.0.1:5432/moviepilot' \
  --standard-image 'moviepilot-v3@sha256:<64-hex-digest>' \
  --standard-psycopg3-image 'moviepilot-v3-pg3@sha256:<64-hex-digest>' \
  --free-threaded-image 'moviepilot-v3t@sha256:<64-hex-digest>'
```

脚本按三方案的六个全排列执行固定 SQL，默认把每个采样容器限制为 2 CPU/1 GiB，保存单连接查询、
16 线程查询、批量事务、长事务行锁并行、驱动/libpq/SOABI 和 GIL 状态。每个 campaign 使用独立
测试表并在成功或失败后清理；DSN 只传入隔离容器，不写入结果。性能数据用于解释驱动选择，不作为
跨机器发布阈值；驱动实现、GIL、查询结果、长事务并行和样本完整性属于硬门禁。
