"""
验证容器启动控制脚本的可信选择、更新事务、恢复和代理边界。
"""

import os
import shlex
import signal
import subprocess
import sys
import textwrap
import time
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Optional

import pytest

ROOT = Path(__file__).resolve().parents[3]
LAUNCHER = ROOT / "docker" / "launcher.sh"
UPDATER = ROOT / "docker" / "update.sh"
UPDATE_WORKER = ROOT / "docker" / "update-worker.sh"
BASE_CONTROL_FILES = ("entrypoint.sh", "update.sh", "cert.sh")


def _write_bundle(path: Path, label: str, *, extra_files: tuple[str, ...] = ()) -> None:
    """
    创建只用于启动器路由测试的最小控制脚本包，以入口输出区分代际。
    """
    path.mkdir(parents=True)
    for name in BASE_CONTROL_FILES:
        body = "#!/bin/bash\n:\n"
        if name == "entrypoint.sh":
            body = f"#!/bin/bash\nprintf '%s\\n' '{label}'\n"
        (path / name).write_text(body, encoding="utf-8")
    for name in extra_files:
        (path / name).write_text("#!/bin/bash\n:\n", encoding="utf-8")


def test_dockerfile_control_bundle_build_checks_fail_closed() -> None:
    """
    镜像构建必须校验全部控制脚本，任一检查失败都应中止构建。
    """
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")

    assert "FROM ghcr.io/astral-sh/uv:0.14.0@sha256:" in dockerfile
    assert "COPY --from=prepare_venv --chmod=777 ${VENV_PATH} ${VENV_PATH}" in dockerfile
    assert "COPY --from=uv /uv /usr/local/bin/uv" in dockerfile
    assert "COPY pyproject.toml uv.lock ./" in dockerfile
    assert "python3 -m venv --without-pip ${VENV_PATH}" in dockerfile
    assert 'sysconfig.get_path("purelib")' in dockerfile
    assert "UV_PROJECT_ENVIRONMENT=${VENV_PATH} uv sync" in dockerfile
    assert "PYTHON_THREAD_INHERIT_CONTEXT=0" in dockerfile
    for option in ("--locked", "--no-default-groups", "--group", "--no-install-project"):
        assert option in dockerfile
    assert "uv-pip-compat" not in dockerfile
    assert "requirements.in" not in dockerfile
    assert "${VENV_PATH}/bin/pip" not in dockerfile
    assert "FROM prepare_payload AS prepare_control" in dockerfile
    assert (
        "-exec cp -f {} /bundle/rootfs/usr/local/lib/moviepilot/control/"
        in dockerfile
    )
    assert "bash -n /bundle/rootfs/entrypoint.sh" in dockerfile
    assert (
        "COPY --link --from=prepare_control /bundle/rootfs/ /" in dockerfile
    )
    assert 'ENTRYPOINT [ "/sbin/tini", "-g", "--", "/entrypoint.sh" ]' in dockerfile
    assert (
        "for control_script in "
        '/bundle/rootfs/usr/local/lib/moviepilot/control/*.sh; do '
        'bash -n "${control_script}" || exit 1; done'
        in dockerfile
    )


def test_docker_healthcheck_bounds_curl_before_docker_timeout() -> None:
    """
    探针应由 curl 直接执行，在 Docker 强制终止前自行超时，避免留下阻塞的子进程。
    """
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    healthcheck = next(
        line for line in dockerfile.splitlines() if line.startswith("HEALTHCHECK ")
    )
    options, command = healthcheck.split(" CMD ", 1)

    assert "--timeout=5s" in options.split()
    assert command == (
        "exec /usr/bin/curl -fsS --connect-timeout 2 --max-time 3 "
        '"http://127.0.0.1:${PORT:-3001}/health/ready" >/dev/null'
    )
    assert "system/global?token=moviepilot" not in dockerfile


def test_lite_startup_and_upgrade_only_self_repair_python_dependencies() -> None:
    """
    Lite 启动可修复锁定的 Python 环境，但运行时脚本不得安装浏览器内核或系统包。
    """
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    backend = (ROOT / "docker" / "backend.sh").read_text(encoding="utf-8")
    launcher = LAUNCHER.read_text(encoding="utf-8")
    updater = UPDATER.read_text(encoding="utf-8")
    update_worker = UPDATE_WORKER.read_text(encoding="utf-8")
    runtime_scripts = "\n".join((entrypoint, backend, launcher, updater, update_worker))

    repair = entrypoint.split("function ensure_backend_runtime_dependencies() {", 1)[1].split(
        "\n}", 1
    )[0]
    dependency_sync = updater.split("function sync_project_dependencies_for() {", 1)[1].split(
        "\n}", 1
    )[0]

    assert '"app.doctor.dependencies"' in repair
    assert 'sync_project_dependencies_for "/app"' in repair
    assert '"${UV_BIN}" sync' in dependency_sync
    assert "--locked" in dependency_sync
    assert "sync_project_dependencies_for" in runtime_scripts

    forbidden_runtime_installs = (
        "playwright install",
        "apt-get install",
        "apt install",
        "apk add",
        "dnf install",
        "yum install",
        "pip install cloakbrowser",
        "uv pip install cloakbrowser",
    )
    lowered_scripts = runtime_scripts.lower()
    assert not [command for command in forbidden_runtime_installs if command in lowered_scripts]


def test_update_sync_selects_target_interpreter_runtime_group(tmp_path: Path) -> None:
    """
    依赖同步根据目标解释器选择自由线程运行依赖组。
    """
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        """
[project]
name = "moviepilot"
version = "0"

[dependency-groups]
runtime-standard = ["standard"]
runtime-free-threaded = ["free-threaded"]
""",
        encoding="utf-8",
    )
    (project / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    runtime_selector = (
        project / "app" / "runtime" / "dependencies" / "profile.py"
    )
    runtime_selector.parent.mkdir(parents=True)
    runtime_selector.write_text("print('runtime-free-threaded')\n", encoding="utf-8")
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    python_bin = venv_bin / "python3"
    python_bin.write_text(
        "#!/bin/bash\ncat >/dev/null\nprintf '%s\\n' runtime-free-threaded\n",
        encoding="utf-8",
    )
    python_bin.chmod(0o755)
    uv_bin = tmp_path / "uv"
    uv_log = tmp_path / "uv.log"
    uv_bin.write_text(
        f"#!/bin/bash\nprintf '%s\\n' \"$*\" > {shlex.quote(str(uv_log))}\n",
        encoding="utf-8",
    )
    uv_bin.chmod(0o755)
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        VENV_PATH="$2"
        UV_BIN="$3"
        source {UPDATER!s}
        PACKAGE_ENV=()
        UV_OPTIONS=()
        sync_project_dependencies_for "$4"
        """
    )

    subprocess.run(
        [
            "bash",
            "-c",
            script,
            "runtime-profile-test",
            str(tmp_path / "config"),
            str(tmp_path / "venv"),
            str(uv_bin),
            str(project),
        ],
        check=True,
    )

    command = uv_log.read_text(encoding="utf-8")
    assert "--no-default-groups --group runtime-free-threaded" in command


def test_update_sync_supports_legacy_runtime_selector_during_rollback(
    tmp_path: Path,
) -> None:
    """
    更新回滚必须能读取改名前旧快照中的依赖 profile 选择器。
    """
    project = tmp_path / "legacy-project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        """
[project]
name = "moviepilot"
version = "0"

[dependency-groups]
runtime-standard = ["standard"]
runtime-free-threaded = ["free-threaded"]
""",
        encoding="utf-8",
    )
    (project / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    legacy_selector = project / "app" / "runtime" / "dependencies.py"
    legacy_selector.parent.mkdir(parents=True)
    legacy_selector.write_text("print('runtime-standard')\n", encoding="utf-8")

    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    python_log = tmp_path / "python.log"
    python_bin = venv_bin / "python3"
    python_bin.write_text(
        "#!/bin/bash\nprintf '%s\\n' \"$*\" > "
        f"{shlex.quote(str(python_log))}\nprintf '%s\\n' runtime-standard\n",
        encoding="utf-8",
    )
    python_bin.chmod(0o755)
    uv_bin = tmp_path / "uv"
    uv_log = tmp_path / "uv.log"
    uv_bin.write_text(
        f"#!/bin/bash\nprintf '%s\\n' \"$*\" > {shlex.quote(str(uv_log))}\n",
        encoding="utf-8",
    )
    uv_bin.chmod(0o755)
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        VENV_PATH="$2"
        UV_BIN="$3"
        source {UPDATER!s}
        PACKAGE_ENV=()
        UV_OPTIONS=()
        sync_project_dependencies_for "$4"
        """
    )

    subprocess.run(
        [
            "bash",
            "-c",
            script,
            "legacy-runtime-profile-test",
            str(tmp_path / "config"),
            str(tmp_path / "venv"),
            str(uv_bin),
            str(project),
        ],
        check=True,
    )

    assert python_log.read_text(encoding="utf-8").strip() == str(legacy_selector)
    assert "--no-default-groups --group runtime-standard" in uv_log.read_text(
        encoding="utf-8"
    )


def test_update_sync_normalizes_venv_permissions_after_install(
    tmp_path: Path,
) -> None:
    """
    root 同步写进 venv 的 0700/0600 文件必须归一为后端可读权限。

    复现 #7756：uv 保留 wheel 成员权限位，root 运行的同步留下
    root:0700 的 ``brotli.py``，降权后端 import 即 PermissionError。
    """
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "moviepilot"\nversion = "0"\n',
        encoding="utf-8",
    )
    (project / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    venv = tmp_path / "venv"
    site_packages = venv / "lib" / "python3.14" / "site-packages"
    site_packages.mkdir(parents=True)
    (venv / "bin" / "python3").parent.mkdir(exist_ok=True)
    (venv / "bin" / "python3").write_text("#!/bin/bash\n", encoding="utf-8")
    # 同步前已存在的文件保持原权限，不被归一改动。
    kept = site_packages / "kept.py"
    kept.write_text("kept\n", encoding="utf-8")
    kept.chmod(0o644)
    # venv 根目录本身也要归一，否则降权后端连目录都进不去。
    venv.chmod(0o700)
    # 归一范围只覆盖 venv，不触碰 venv 之外的文件。
    outside = tmp_path / "outside.py"
    outside.write_text("outside\n", encoding="utf-8")
    outside.chmod(0o600)
    uv_bin = tmp_path / "uv"
    uv_log = tmp_path / "uv-umask.log"
    uv_bin.write_text(
        "#!/bin/bash\n"
        "umask > \"${UV_UMASK_LOG}\"\n"
        "site=\"${UV_PROJECT_ENVIRONMENT}/lib/python3.14/site-packages\"\n"
        "mkdir -p \"${site}/brotli-pkg\"\n"
        "printf 'x = 1\\n' > \"${site}/brotli.py\"\n"
        "chmod 0700 \"${site}/brotli.py\"\n"
        "printf 'y = 2\\n' > \"${site}/brotli-pkg/__init__.py\"\n"
        "chmod 0600 \"${site}/brotli-pkg/__init__.py\"\n"
        "chmod 0700 \"${site}/brotli-pkg\"\n",
        encoding="utf-8",
    )
    uv_bin.chmod(0o755)
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        VENV_PATH="$2"
        UV_BIN="$3"
        UMASK=000
        source {UPDATER!s}
        PACKAGE_ENV=()
        UV_OPTIONS=()
        sync_project_dependencies_for "$4"
        """
    )

    subprocess.run(
        [
            "bash",
            "-c",
            script,
            "venv-permission-test",
            str(tmp_path / "config"),
            str(venv),
            str(uv_bin),
            str(project),
        ],
        check=True,
        env={**os.environ, "UV_UMASK_LOG": str(uv_log)},
    )

    assert uv_log.read_text(encoding="utf-8").strip() == "0000"
    assert venv.stat().st_mode & 0o777 == 0o755
    assert (site_packages / "brotli.py").stat().st_mode & 0o777 == 0o755
    assert (site_packages / "brotli-pkg").stat().st_mode & 0o777 == 0o755
    assert (site_packages / "brotli-pkg" / "__init__.py").stat().st_mode & 0o777 == 0o644
    assert kept.stat().st_mode & 0o777 == 0o644
    assert outside.stat().st_mode & 0o777 == 0o600
    for path in (
        site_packages / "brotli.py",
        site_packages / "brotli-pkg" / "__init__.py",
    ):
        assert path.stat().st_mode & 0o004


def test_update_sync_rejects_dotdot_venv_path(tmp_path: Path) -> None:
    """
    venv 路径含 .. 时不归一权限，避免解析后改动预期外的目录。
    """
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "moviepilot"\nversion = "0"\n',
        encoding="utf-8",
    )
    (project / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    venv = tmp_path / "venv"
    site_packages = venv / "lib" / "python3.14" / "site-packages"
    site_packages.mkdir(parents=True)
    (venv / "bin").mkdir()
    (venv / "bin" / "python3").write_text("#!/bin/bash\n", encoding="utf-8")
    uv_bin = tmp_path / "uv"
    uv_bin.write_text(
        "#!/bin/bash\n"
        "site=\"${UV_PROJECT_ENVIRONMENT}/lib/python3.14/site-packages\"\n"
        "printf 'x = 1\\n' > \"${site}/brotli.py\"\n"
        "chmod 0700 \"${site}/brotli.py\"\n",
        encoding="utf-8",
    )
    uv_bin.chmod(0o755)
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        VENV_PATH="$2"
        UV_BIN="$3"
        source {UPDATER!s}
        PACKAGE_ENV=()
        UV_OPTIONS=()
        sync_project_dependencies_for "$4"
        """
    )

    result = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "venv-permission-dotdot-test",
            str(tmp_path / "config"),
            str(tmp_path / "venv" / ".." / "venv"),
            str(uv_bin),
            str(project),
        ],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert (site_packages / "brotli.py").stat().st_mode & 0o777 == 0o700


def test_update_sync_failure_skips_venv_permission_normalization(
    tmp_path: Path,
) -> None:
    """
    同步失败时不归一权限，残缺的 venv 保持原状等待回滚恢复。
    """
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "moviepilot"\nversion = "0"\n',
        encoding="utf-8",
    )
    (project / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    venv = tmp_path / "venv"
    site_packages = venv / "lib" / "python3.14" / "site-packages"
    site_packages.mkdir(parents=True)
    uv_bin = tmp_path / "uv"
    uv_bin.write_text(
        "#!/bin/bash\n"
        "site=\"${UV_PROJECT_ENVIRONMENT}/lib/python3.14/site-packages\"\n"
        "printf 'x = 1\\n' > \"${site}/brotli.py\"\n"
        "chmod 0700 \"${site}/brotli.py\"\n"
        "exit 1\n",
        encoding="utf-8",
    )
    uv_bin.chmod(0o755)
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        VENV_PATH="$2"
        UV_BIN="$3"
        source {UPDATER!s}
        PACKAGE_ENV=()
        UV_OPTIONS=()
        sync_project_dependencies_for "$4"
        """
    )

    result = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "venv-permission-failure-test",
            str(tmp_path / "config"),
            str(venv),
            str(uv_bin),
            str(project),
        ],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert (site_packages / "brotli.py").stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("configured_umask", [None, "000", "002", "077"])
def test_update_worker_preserves_trusted_payload_permissions(
    tmp_path: Path, configured_umask: Optional[str]
) -> None:
    """
    root 更新器解压的源码必须可供后端读取，且保持控制脚本不可由运行用户改写。

    实际执行 worker 和后端解压方法；安装回调在解压后主动退出，避免操作 supervisor。
    启动器校验只替换 root 属主和夹具外祖先目录的元数据，载荷权限仍读取真实文件。
    """
    source = tmp_path / "source"
    _write_bundle(source, "source")
    archive_path = tmp_path / "backend.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for path in source.iterdir():
            archive.write(path, f"MoviePilot-probe/docker/{path.name}")

    config = tmp_path / "config"
    install_manifest = config / "temp" / "moviepilot-lite-update" / "install.json"
    install_manifest.parent.mkdir(parents=True)
    install_manifest.write_text("{}\n", encoding="utf-8")
    destination = tmp_path / "unpacked"
    python_bin = tmp_path / "venv" / "bin" / "python3"
    python_bin.parent.mkdir(parents=True)
    python_bin.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/bash
            exec {shlex.quote(sys.executable)} - <<'PY'
            import os
            from pathlib import Path
            from app.adapters.system.update import SystemUpdateManager

            destination = Path(os.environ["PAYLOAD_DESTINATION"])
            destination.mkdir()
            manager = object.__new__(SystemUpdateManager)
            manager._extract_backend_archive(
                Path(os.environ["PAYLOAD_ARCHIVE"]), destination
            )
            raise SystemExit(42)
            PY
            """
        ),
        encoding="utf-8",
    )
    python_bin.chmod(0o755)
    environment = {
        **os.environ,
        "CONFIG_DIR": str(config),
        "VENV_PATH": str(python_bin.parent.parent),
        "PAYLOAD_ARCHIVE": str(archive_path),
        "PAYLOAD_DESTINATION": str(destination),
        "PYTHONPATH": f"{ROOT}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
    }
    if configured_umask is None:
        environment.pop("UMASK", None)
    else:
        environment["UMASK"] = configured_umask
    script = textwrap.dedent(
        """\
        umask 000
        WORKER_CWD="$1"
        # 仅把容器工作目录映射到临时夹具，安装回调主动失败后不会触碰控制面。
        cd() { builtin cd "${WORKER_CWD}"; }
        source "$2"
        """
    )

    result = subprocess.run(
        ["bash", "-c", script, "worker-permission-test", str(tmp_path), str(UPDATE_WORKER)],
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 1
    assert not (config / "temp" / "moviepilot.pending_supervisor_restart").exists()
    payload = destination / "MoviePilot-probe"
    for path in (destination, payload, payload / "docker"):
        assert path.stat().st_mode & 0o777 == 0o755
    for name in BASE_CONTROL_FILES:
        assert (payload / "docker" / name).stat().st_mode & 0o777 == 0o644

    trust_script = textwrap.dedent(
        """\
        source "$1"
        FIXTURE_ROOT="$2"
        # 非 root 测试仅模拟属主和夹具外的系统目录，载荷自身权限继续调用真实 stat。
        stat() {
            if [[ "$1" = -c && "$2" = %u ]]; then
                printf '0\\n'
            elif [[ "$1" = -c && "$2" = %a && "$3" != "${FIXTURE_ROOT}"* ]]; then
                printf '755\\n'
            else
                command stat "$@"
            fi
        }
        source_bundle_is_trusted "${FIXTURE_ROOT}/MoviePilot-probe/docker"
        """
    )
    trusted = subprocess.run(
        ["bash", "-c", trust_script, "worker-trust-test", str(LAUNCHER), str(destination)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert trusted.returncode == 0, trusted.stderr


def test_build_profiles_use_full_runtime_capability_probe() -> None:
    """
    Lite 只构建标准解释器，裁剪后必须运行完整能力验证。
    """
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")

    assert "--group runtime-standard" in dockerfile
    assert "--group runtime-free-threaded" not in dockerfile
    assert dockerfile.index("strip --strip-unneeded") < dockerfile.index("/checks/dependencies.py --full")
    assert "moviepilot_rust.jieba_cut" not in dockerfile
    assert "moviepilot_rust.zhconv_fast" not in dockerfile


def _run_launcher(
    tmp_path: Path,
    source: Path,
    image: Path,
    *,
    trust_source: bool = True,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """
    在独立配置目录运行启动器，按需信任临时脚本包以测试代际选择。
    """
    case_env = {
        **os.environ,
        "MOVIEPILOT_SOURCE_CONTROL_DIR": str(source),
        "MOVIEPILOT_IMAGE_CONTROL_DIR": str(image),
        "MOVIEPILOT_RUNTIME_CONTROL_ROOT": str(tmp_path / "run"),
    }
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        case_env.pop(name, None)
    if extra_env:
        case_env.update(extra_env)

    command = ["/bin/bash", str(LAUNCHER)]
    if trust_source:
        command = [
            "/bin/bash",
            "-c",
            'source "$1"; source_bundle_is_trusted() { control_bundle_generation "$1" >/dev/null; }; launcher_main',
            "bootstrap-test",
            str(LAUNCHER),
        ]

    return subprocess.run(
        command,
        env=case_env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_launcher_prefers_complete_trusted_source_bundle(tmp_path: Path) -> None:
    """
    启动器优先使用完整且可信的源码控制脚本。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode == 0
    assert result.stdout == "source\n"


@pytest.mark.parametrize(
    ("previous_bundle_state", "expected_output"),
    [("trusted", "old\n"), ("incomplete", "image\n"), ("untrusted", "image\n")],
)
def test_launcher_isolates_control_generation_during_pending_recovery(
    tmp_path: Path, previous_bundle_state: str, expected_output: str
) -> None:
    """
    存在待恢复更新时，启动器按恢复阶段隔离控制脚本代次。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    previous = tmp_path / "previous-app"
    config = tmp_path / "config"
    _write_bundle(source, "new")
    _write_bundle(image, "image")
    _write_bundle(previous / "docker", "old")
    if previous_bundle_state == "incomplete":
        (previous / "docker" / "cert.sh").unlink()
    (config / "temp").mkdir(parents=True)
    (config / "temp" / "__update_pending__").write_text("prepared\n", encoding="utf-8")
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        SOURCE_CONTROL_DIR="$1"
        IMAGE_CONTROL_DIR="$2"
        RUNTIME_ROOT="$3"
        UPDATE_PENDING_FILE="$4"
        UPDATE_PREVIOUS_APP="$5"
        PREVIOUS_BUNDLE_STATE="$6"
        PREVIOUS_CONTROL_DIR="$5/docker"
        source_bundle_is_trusted() {{
            [ "${{PREVIOUS_BUNDLE_STATE}}" != "untrusted" ] \
                || [ "$1" != "${{PREVIOUS_CONTROL_DIR}}" ] \
                || return 1
            control_bundle_generation "$1" >/dev/null
        }}
        launcher_main
        """
    )

    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            script,
            "pending-launcher-test",
            str(source),
            str(image),
            str(tmp_path / "run"),
            str(config / "temp" / "__update_pending__"),
            str(previous),
            previous_bundle_state,
        ],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout == expected_output


@pytest.mark.parametrize("missing_file", BASE_CONTROL_FILES)
def test_launcher_falls_back_when_source_bundle_is_incomplete(
    tmp_path: Path, missing_file: str
) -> None:
    """
    源码控制脚本不完整时回退到镜像内置版本。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")
    (source / missing_file).unlink()

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode == 0
    assert result.stdout == "image\n"


def test_launcher_falls_back_when_source_bundle_has_invalid_shell(tmp_path: Path) -> None:
    """
    源码控制脚本语法无效时回退到镜像内置版本。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")
    (source / "future.sh").write_text("if then\n", encoding="utf-8")

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode == 0
    assert result.stdout == "image\n"


def test_launcher_falls_back_when_source_permissions_are_untrusted(tmp_path: Path) -> None:
    """
    源码控制脚本权限不可信时回退到镜像内置版本。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")

    result = _run_launcher(tmp_path, source, image, trust_source=False)

    assert result.returncode == 0
    assert result.stdout == "image\n"


def test_launcher_rejects_invalid_source_and_image_bundles(tmp_path: Path) -> None:
    """
    源码与镜像控制脚本均无效时，启动器拒绝启动。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")
    (source / "entrypoint.sh").write_text("if then\n", encoding="utf-8")
    (image / "entrypoint.sh").write_text("if then\n", encoding="utf-8")

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode != 0
    assert result.stdout == ""


def test_direct_fallback_never_bypasses_invalid_image_bundle(tmp_path: Path) -> None:
    """
    直接回退路径也必须拒绝无效的镜像控制脚本。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    marker = tmp_path / "image-entrypoint-started"
    _write_bundle(source, "source")
    _write_bundle(image, "unused")
    (source / "future.sh").write_text("if then\n", encoding="utf-8")
    (image / "cert.sh").write_text("if then\n", encoding="utf-8")
    (image / "entrypoint.sh").write_text(
        f"#!/bin/bash\ntouch {marker!s}\n",
        encoding="utf-8",
    )

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode != 0
    assert not marker.exists()


def test_launcher_path_cannot_be_hijacked_by_writable_venv(tmp_path: Path) -> None:
    """
    可写虚拟环境中的同名工具不能劫持启动器校验流程。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    fake_bin = tmp_path / "venv-bin"
    marker = tmp_path / "hijacked"
    _write_bundle(source, "source")
    _write_bundle(image, "image")
    fake_bin.mkdir()
    fake_stat = fake_bin / "stat"
    fake_stat.write_text(
        f"#!/bin/bash\ntouch {marker!s}\nprintf '0\\n'\n",
        encoding="utf-8",
    )
    fake_stat.chmod(0o755)

    result = _run_launcher(
        tmp_path,
        source,
        image,
        trust_source=False,
        extra_env={"PATH": f"{fake_bin}:{os.environ['PATH']}"},
    )

    assert result.returncode == 0
    assert result.stdout == "image\n"
    assert not marker.exists()


def test_launcher_preserves_inherited_path_and_system_tools_for_entrypoint(
    tmp_path: Path,
) -> None:
    """
    入口脚本继承原 PATH，并补齐标准系统工具目录。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    inherited_path = "/custom/bin:/usr/local/bin:/usr/bin:/bin"
    _write_bundle(source, "unused")
    _write_bundle(image, "image")
    (source / "entrypoint.sh").write_text(
        "#!/bin/bash\ndate +%s >/dev/null\nprintf '%s\\n' \"${PATH}\"\n",
        encoding="utf-8",
    )

    result = _run_launcher(
        tmp_path,
        source,
        image,
        extra_env={"PATH": inherited_path},
    )

    assert result.returncode == 0
    assert result.stdout == (
        f"{inherited_path}:/usr/local/sbin:/usr/local/bin:"
        "/usr/sbin:/usr/bin:/sbin:/bin\n"
    )


def test_launcher_invalid_inherited_path_does_not_block_entrypoint(tmp_path: Path) -> None:
    """
    继承的 PATH 无效时仍可通过系统工具启动入口脚本。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "unused")
    _write_bundle(image, "image")
    (source / "entrypoint.sh").write_text(
        "#!/bin/bash\ndate +%s >/dev/null\nprintf 'started\\n'\n",
        encoding="utf-8",
    )

    result = _run_launcher(
        tmp_path,
        source,
        image,
        extra_env={"PATH": "/definitely-invalid"},
    )

    assert result.returncode == 0
    assert result.stdout == "started\n"


def test_required_control_script_symlink_forces_bundle_fallback(tmp_path: Path) -> None:
    """
    必要控制脚本是符号链接时拒绝源码脚本集并回退。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source", extra_files=("future.sh",))
    _write_bundle(image, "image")
    (source / "update.sh").unlink()
    (source / "update.sh").symlink_to(source / "future.sh")

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode == 0
    assert result.stdout == "image\n"


def test_future_control_script_symlink_forces_bundle_fallback(tmp_path: Path) -> None:
    """
    新增控制脚本是符号链接时同样拒绝源码脚本集并回退。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")
    (source / "future.sh").symlink_to(source / "cert.sh")

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode == 0
    assert result.stdout == "image\n"


def test_materialized_bundle_must_match_selected_generation(tmp_path: Path) -> None:
    """
    物化后的脚本集必须匹配已选代次，否则停止执行。
    """
    source = tmp_path / "source"
    _write_bundle(source, "source")
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        RUNTIME_ROOT="$2"
        materialize_control_bundle "$1" mismatched-generation
        """
    )

    result = subprocess.run(
        ["bash", "-c", script, "bootstrap-test", str(source), str(tmp_path / "run")],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert not (tmp_path / "run" / "mismatched-generation").exists()


def test_launcher_operational_failure_runs_image_entrypoint_directly(tmp_path: Path) -> None:
    """
    启动器运行操作失败时，可直接使用已校验的镜像入口。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        SOURCE_CONTROL_DIR="$1"
        IMAGE_CONTROL_DIR="$2"
        RUNTIME_ROOT="$3"
        source_bundle_is_trusted() {{ control_bundle_generation "$1" >/dev/null; }}
        materialize_control_bundle() {{ return 1; }}
        launch_with_fallback
        """
    )

    result = subprocess.run(
        ["bash", "-c", script, "bootstrap-test", str(source), str(image), str(tmp_path / "run")],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout == "image\n"
    assert "直接使用镜像内置版本启动" in result.stderr


def test_source_generation_probe_failure_never_starts_image_entrypoint(tmp_path: Path) -> None:
    """
    源码代次探测失败时不得意外执行镜像入口脚本。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    marker = tmp_path / "image-entrypoint-started"
    _write_bundle(source, "source")
    _write_bundle(image, "unused")
    (source / "future.sh").write_text("if then\n", encoding="utf-8")
    (image / "entrypoint.sh").write_text(
        f"#!/bin/bash\ntouch {marker!s}\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "MOVIEPILOT_SOURCE_CONTROL_DIR": str(source),
        "MOVIEPILOT_IMAGE_CONTROL_DIR": str(image),
        "MOVIEPILOT_RUNTIME_CONTROL_ROOT": str(tmp_path / "run"),
    }

    result = subprocess.run(
        ["bash", str(LAUNCHER), "--source-generation"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert not marker.exists()


def test_source_generation_probe_propagates_generation_failure(tmp_path: Path) -> None:
    """
    源码代次探测向调用方传播代次生成失败。
    """
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        source_bundle_is_trusted() {{ return 0; }}
        control_bundle_generation() {{ return 1; }}
        launcher_main --source-generation
        """
    )

    result = subprocess.run(
        ["bash", "-c", script],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0


def test_control_generation_automatically_covers_future_shell_files(tmp_path: Path) -> None:
    """
    新增控制脚本自动计入代次摘要，避免遗漏未来文件。
    """
    source = tmp_path / "source"
    _write_bundle(source, "source")
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        control_bundle_generation "$1"
        """
    )
    before = subprocess.run(
        ["bash", "-c", script, "bootstrap-test", str(source)],
        text=True,
        capture_output=True,
        check=True,
    ).stdout
    (source / "future.sh").write_text("#!/bin/bash\n:\n", encoding="utf-8")
    after = subprocess.run(
        ["bash", "-c", script, "bootstrap-test", str(source)],
        text=True,
        capture_output=True,
        check=True,
    ).stdout

    assert before != after


def test_control_generation_does_not_depend_on_bundle_directory(tmp_path: Path) -> None:
    """
    内容相同的脚本集在不同目录下生成相同代次。
    """
    first = tmp_path / "first"
    second = tmp_path / "second"
    _write_bundle(first, "same")
    _write_bundle(second, "same")
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        control_bundle_generation "$1"
        """
    )

    generations = [
        subprocess.run(
            ["bash", "-c", script, "bootstrap-test", str(bundle)],
            text=True,
            capture_output=True,
            check=True,
        ).stdout
        for bundle in (first, second)
    ]

    assert generations[0] == generations[1]


@pytest.mark.parametrize(
    "fake_sha256sum",
    ("sha256sum() { return 1; }", "sha256sum() { printf '\\n'; return 0; }"),
)
def test_control_generation_rejects_hash_failures(
    tmp_path: Path, fake_sha256sum: str
) -> None:
    """
    哈希工具失败时拒绝输出有效代次。
    """
    source = tmp_path / "source"
    _write_bundle(source, "source")
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        {fake_sha256sum}
        control_bundle_generation "$1"
        """
    )

    result = subprocess.run(
        ["bash", "-c", script, "generation-hash-test", str(source)],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert result.stdout == ""


def test_launcher_does_not_promote_proxy_host_to_process_proxy_env(tmp_path: Path) -> None:
    """
    业务代理地址不得自动变成启动进程的全局代理环境。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "unused")
    _write_bundle(image, "image")
    (source / "entrypoint.sh").write_text(
        "#!/bin/bash\nprintf '%s|%s|%s|%s\\n' \"${HTTP_PROXY-unset}\" \"${HTTPS_PROXY-unset}\" \"${http_proxy-unset}\" \"${https_proxy-unset}\"\n",
        encoding="utf-8",
    )

    result = _run_launcher(
        tmp_path,
        source,
        image,
        extra_env={"PROXY_HOST": "http://package-proxy.example:7890"},
    )

    assert result.returncode == 0
    assert result.stdout == "unset|unset|unset|unset\n"


def test_launcher_preserves_explicit_standard_proxy_env(tmp_path: Path) -> None:
    """
    启动器保留用户显式设置的标准代理环境变量。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "unused")
    _write_bundle(image, "image")
    (source / "entrypoint.sh").write_text(
        "#!/bin/bash\nprintf '%s|%s\\n' \"${HTTP_PROXY-unset}\" \"${HTTPS_PROXY-unset}\"\n",
        encoding="utf-8",
    )

    result = _run_launcher(
        tmp_path,
        source,
        image,
        extra_env={
            "HTTP_PROXY": "http://explicit-http.example:8080",
            "HTTPS_PROXY": "http://explicit-https.example:8443",
        },
    )

    assert result.returncode == 0
    assert result.stdout == "http://explicit-http.example:8080|http://explicit-https.example:8443\n"


@pytest.mark.parametrize(
    ("launcher_args", "expected"),
    (((), "unset|unset|0\n"), (("--post-update-reexec",), "1|1|0\n")),
)
def test_launcher_owns_and_consumes_reexec_guard_state(
    tmp_path: Path, launcher_args: tuple[str, ...], expected: str
) -> None:
    """
    启动器按预期创建和消费重执行保护状态。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "unused")
    _write_bundle(image, "image")
    (source / "entrypoint.sh").write_text(
        "#!/bin/bash\nprintf '%s|%s|%s\\n' \"${MOVIEPILOT_BOOTSTRAP_UPDATE_DONE-unset}\" \"${MOVIEPILOT_BOOTSTRAP_REEXECUTED-unset}\" \"$#\"\n",
        encoding="utf-8",
    )
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        source_bundle_is_trusted() {{ control_bundle_generation "$1" >/dev/null; }}
        launch_with_fallback "$@"
        """
    )
    env = {
        **os.environ,
        "MOVIEPILOT_SOURCE_CONTROL_DIR": str(source),
        "MOVIEPILOT_IMAGE_CONTROL_DIR": str(image),
        "MOVIEPILOT_RUNTIME_CONTROL_ROOT": str(tmp_path / "run"),
        "MOVIEPILOT_BOOTSTRAP_UPDATE_DONE": "1",
        "MOVIEPILOT_BOOTSTRAP_REEXECUTED": "1",
    }

    result = subprocess.run(
        ["bash", "-c", script, "bootstrap-guard-test", *launcher_args],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout == expected


def test_updater_package_proxy_stays_command_scoped(tmp_path: Path) -> None:
    """
    包下载代理只注入包管理命令，不污染外围进程环境。
    """
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        PROXY_HOST=http://package-proxy.example:7890
        source {UPDATER!s}
        set_package_proxy_env
        printf '%s|%s|%s|%s\\n' "${{HTTP_PROXY-unset}}" "${{HTTPS_PROXY-unset}}" "${{http_proxy-unset}}" "${{https_proxy-unset}}"
        printf '%s\\n' "${{PACKAGE_ENV[*]}}"
        """
    )
    env = dict(os.environ)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        env.pop(name, None)

    result = subprocess.run(
        ["bash", "-c", script, "updater-proxy-test", str(tmp_path / "config")],
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout.splitlines() == [
        "unset|unset|unset|unset",
        "HTTP_PROXY=http://package-proxy.example:7890 HTTPS_PROXY=http://package-proxy.example:7890 http_proxy=http://package-proxy.example:7890 https_proxy=http://package-proxy.example:7890",
    ]


@pytest.mark.parametrize(
    ("mode", "dev_update", "install_result", "expected"),
    (
        ("false", "false", "unused", "noop"),
        ("true", "false", "unused", "noop"),
        ("false", "true", "success", "updated"),
        ("true", "True", "failure", "failed"),
        ("dev", "", "success", "updated"),
        ("dev", "false", "unused", "noop"),
        ("release", "", "unused", "noop"),
    ),
)
def test_updater_exposes_explicit_result(
    tmp_path: Path, mode: str, dev_update: str, install_result: str, expected: str
) -> None:
    """
    Docker 由独立 Dev 开关决定启动更新，并兼容首次迁移的旧模式。
    """
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        MOVIEPILOT_AUTO_UPDATE="$2"
        INSTALL_RESULT="$3"
        MOVIEPILOT_UPDATE_DEV="$4"
        PIP_PROXY= PROXY_HOST= GITHUB_PROXY= GITHUB_TOKEN=
        source {UPDATER!s}
        INFO() {{ :; }}
        WARN() {{ :; }}
        ERROR() {{ :; }}
        test_connectivity_package() {{ PACKAGE_LOG=test; return 0; }}
        test_connectivity_github() {{ GITHUB_LOG=test; return 0; }}
        install_backend_and_download_resources() {{
            [ "$1" = heads/lite.zip ] || return 1
            if [ "${{INSTALL_RESULT}}" = success ]; then
                MOVIEPILOT_UPDATE_RESULT=updated
                return 0
            fi
            return 1
        }}
        run_moviepilot_update
        printf '%s\\n' "${{MOVIEPILOT_UPDATE_RESULT}}"
        """
    )

    result = subprocess.run(
        ["bash", "-c", script, "updater-test", str(tmp_path / "config"), mode, install_result, dev_update],
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout == f"{expected}\n"


def test_release_mode_no_longer_checks_or_installs_during_restart(
    tmp_path: Path,
) -> None:
    """
    非 Dev 模式不再由 update.sh 查版本或替换已下载程序。
    """
    updater = UPDATER.read_text(encoding="utf-8")
    assert "install.json" not in updater
    assert "MOVIEPILOT_PREPARED_UPDATE" not in updater
    assert "apply_prepared" not in updater
    for retired_function in (
        "fetch_latest_v3_release",
        "compare_versions",
        "get_priority",
    ):
        assert f"function {retired_function}()" not in updater

    package_probe = tmp_path / "package-probe"
    curl_log = tmp_path / "curl.log"
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        MOVIEPILOT_AUTO_UPDATE=release
        PIP_PROXY= PROXY_HOST= GITHUB_PROXY= GITHUB_TOKEN=
        PACKAGE_PROBE="$2"
        CURL_LOG="$3"
        source {UPDATER!s}
        INFO() {{ :; }}
        WARN() {{ :; }}
        ERROR() {{ :; }}
        test_connectivity_package() {{ touch "${{PACKAGE_PROBE}}"; return 0; }}
        test_connectivity_github() {{ CURL_OPTIONS=-sL; GITHUB_LOG=test; return 0; }}
        curl() {{
            printf '%s\n' "$*" >> "${{CURL_LOG}}"
            printf '%s\n' '[{{"tag_name":"v2.15.6"}},{{"tag_name":"v3.1.0-beta"}},{{"tag_name":"v3.1.0-rc"}},{{"tag_name":"v3.0.0"}}]'
        }}
        run_moviepilot_update
        printf '%s\n' "${{MOVIEPILOT_UPDATE_RESULT}}"
        """
    )

    result = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "release-noop-test",
            str(tmp_path / "config"),
            str(package_probe),
            str(curl_log),
        ],
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout == "noop\n"
    assert not package_probe.exists()
    assert not curl_log.exists()


def test_entrypoint_does_not_keep_retired_package_command_wrapper() -> None:
    """
    依赖恢复统一走 updater 的受控路由后，不再保留旧代理包装器。
    """
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")

    assert "function run_package_command()" not in entrypoint


def test_entrypoint_delegates_restart_to_external_supervisor() -> None:
    """
    容器入口使用内部 supervisor 托管前后端且不包含 Docker 控制面。
    """
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    supervisor = (ROOT / "docker" / "supervisord.conf").read_text(encoding="utf-8")

    assert "docker_http_proxy" not in entrypoint
    assert "/var/run/docker.sock" not in entrypoint
    assert "docker_http_proxy" not in dockerfile
    assert "/usr/bin/supervisord -n -c /etc/supervisor/supervisord.conf" in entrypoint
    assert "run_pending_dev_update_after_supervisor_shutdown" in entrypoint
    assert "apply_pending_release_update_at_startup" in entrypoint
    assert "-m app.cli apply-prepared-update" in entrypoint
    assert "supervisor_exit_code=$?" in entrypoint
    assert "supervisor" in dockerfile
    assert "[program:moviepilot-nginx]" in supervisor
    assert "[program:moviepilot-backend]" in supervisor
    assert "[program:moviepilot-update-worker]" in supervisor
    assert "user=root" in supervisor
    assert "-name '*.sh' ! -name 'launcher.sh'" in dockerfile
    assert supervisor.count("autorestart=true") == 2


def _wait_for_supervisor_file(process: subprocess.Popen[str], path: Path) -> None:
    """
    等待子进程发布时序屏障，并及时报告入口提前退出。

    :param process: 必须保持存活直到收尾完成的入口进程
    :param path: 由 supervisor 子进程创建的屏障文件
    """
    deadline = time.monotonic() + 10
    while not path.exists():
        assert process.poll() is None, f"入口提前退出：{process.returncode}，尚未生成 {path.name}"
        assert time.monotonic() < deadline, f"等待 supervisor 屏障超时：{path.name}"
        time.sleep(0.01)


@contextmanager
def _running_supervisor_entrypoint(
    tmp_path: Path, exit_code: int
) -> Iterator[subprocess.Popen[str]]:
    """
    在独立进程组执行真实入口控制循环，用文件屏障控制 supervisor 的退出。

    只替换 supervisor 可执行文件、日志和更新副作用，不运行容器初始化。
    失败时回收整组测试进程，避免被入口遗弃的子进程污染后续用例。

    :param tmp_path: 本次用例独占的脚本、更新标记和屏障目录
    :param exit_code: supervisor 在屏障放行后返回的真实退出码
    :yields: 已启动且能接收停止信号的容器入口进程
    """
    supervisor = tmp_path / "supervisor.py"
    supervisor.write_text(
        textwrap.dedent(
            """\
            import itertools
            import os
            import signal
            import sys
            import time
            from pathlib import Path

            root = Path(sys.argv[1])
            signals = itertools.count(1)
            # 每次停止信号均发布独立屏障，退出仍由用例显式放行。
            signal.signal(
                signal.SIGTERM,
                lambda *_: (root / f"signal-{next(signals)}").touch(),
            )
            (root / "supervisor.pid").write_text(str(os.getpid()), encoding="utf-8")
            while not (root / "release").exists():
                time.sleep(0.01)
            (root / "shutdown-completed").touch()
            sys.exit(int(sys.argv[2]))
            """
        ),
        encoding="utf-8",
    )
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    marker = 'SUPERVISOR_SIGNAL_RECEIVED="false"'
    assert entrypoint.count(marker) == 1
    supervisor_loop = marker + entrypoint.split(marker, 1)[1]
    supervisor_loop = supervisor_loop.replace(
        "/usr/bin/supervisord",
        f"{shlex.quote(sys.executable)} {shlex.quote(str(supervisor))} "
        f"{shlex.quote(str(tmp_path))} {exit_code}",
        1,
    )
    script = textwrap.dedent(
        """\
        # 日志替身不调用任何容器服务。
        INFO() { :; }
        WARN() { :; }
        ERROR() { echo "$*" >&2; }
        # 入口重入只留下标记，不启动另一轮容器初始化。
        reexec_entrypoint() { touch "${SUPERVISOR_CASE_DIR}/reexec"; exit 0; }
        # 成功安装替身只消费本次用例的 Dev 更新标记。
        run_pending_dev_update_after_supervisor_shutdown() { rm -f "${ONE_SHOT_DEV_UPDATE_FLAG}"; }
        """
    ) + supervisor_loop
    process = subprocess.Popen(
        ["bash", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "SUPERVISOR_CASE_DIR": str(tmp_path),
            "SUPERVISOR_RESTART_REQUEST_FILE": str(tmp_path / "release-update"),
            "ONE_SHOT_DEV_UPDATE_FLAG": str(tmp_path / "dev-update"),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        _wait_for_supervisor_file(process, tmp_path / "supervisor.pid")
        yield process
    finally:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=10)


@pytest.mark.parametrize("exit_code", (0, 23))
@pytest.mark.parametrize("update", (None, "release-update", "dev-update"))
@pytest.mark.parametrize(
    "signals",
    ((signal.SIGTERM,), (signal.SIGINT,), (signal.SIGTERM, signal.SIGINT, signal.SIGTERM)),
    ids=("term", "int", "repeated"),
)
def test_entrypoint_waits_for_supervisor_shutdown(
    tmp_path: Path, signals: tuple[int, ...], update: Optional[str], exit_code: int
) -> None:
    """
    停止信号不能跳过 supervisor 收尾、篡改退出码或消费待更新标记。
    """
    if update:
        (tmp_path / update).touch()
    with _running_supervisor_entrypoint(tmp_path, exit_code) as process:
        for index, stop_signal in enumerate(signals, start=1):
            process.send_signal(stop_signal)
            _wait_for_supervisor_file(process, tmp_path / f"signal-{index}")
            with pytest.raises(subprocess.TimeoutExpired):
                process.wait(timeout=0.1)
            assert not (tmp_path / "shutdown-completed").exists()

        (tmp_path / "release").touch()
        _, stderr = process.communicate(timeout=10)

        assert process.returncode == exit_code, stderr
        assert (tmp_path / "shutdown-completed").exists()
        assert not (tmp_path / "reexec").exists()
        if update:
            assert (tmp_path / update).exists()


@pytest.mark.parametrize(
    ("exit_code", "update", "reexec"),
    (
        (0, None, False),
        (23, None, False),
        (143, None, False),
        (0, "release-update", True),
        (0, "dev-update", True),
        (23, "release-update", False),
        (23, "dev-update", False),
    ),
)
def test_entrypoint_preserves_supervisor_exit_and_update_restart(
    tmp_path: Path, exit_code: int, update: Optional[str], reexec: bool
) -> None:
    """
    supervisor 自行退出后保留真实状态，且只有成功更新才消费标记并重入。
    """
    if update:
        (tmp_path / update).touch()
    with _running_supervisor_entrypoint(tmp_path, exit_code) as process:
        (tmp_path / "release").touch()
        _, stderr = process.communicate(timeout=10)

        assert process.returncode == exit_code, stderr
        assert (tmp_path / "shutdown-completed").exists()
        assert (tmp_path / "reexec").exists() == reexec
        if update:
            assert (tmp_path / update).exists() != reexec


def test_entrypoint_exits_when_supervisor_is_killed(tmp_path: Path) -> None:
    """
    supervisor 被强制终止后，入口仍须退出而不能无限重试 wait。
    """
    with _running_supervisor_entrypoint(tmp_path, 0) as process:
        supervisor_pid = int((tmp_path / "supervisor.pid").read_text(encoding="utf-8"))
        os.kill(supervisor_pid, signal.SIGKILL)
        _, stderr = process.communicate(timeout=10)

        assert process.returncode == 128 + signal.SIGKILL, stderr
        assert not (tmp_path / "shutdown-completed").exists()
        assert not (tmp_path / "reexec").exists()


def test_release_update_worker_applies_before_supervisor_shutdown() -> None:
    """
    Release worker 必须先调用后端安装器，再关闭 supervisor 触发入口重载。
    """
    worker = (ROOT / "docker" / "update-worker.sh").read_text(encoding="utf-8")

    assert "-m app.cli apply-prepared-update" in worker
    assert "supervisorctl -c \"${SUPERVISOR_CONFIG}\" shutdown" in worker
    assert worker.index("apply-prepared-update") < worker.index("shutdown")


def test_release_update_worker_skips_without_install_manifest(tmp_path: Path) -> None:
    """
    普通 supervisor 重启误启动 worker 时，无安装清单应安全跳过。
    """
    python_bin = tmp_path / "venv" / "bin" / "python3"
    python_bin.parent.mkdir(parents=True)
    python_bin.write_text("#!/bin/bash\nexit 99\n", encoding="utf-8")
    python_bin.chmod(0o755)

    script = textwrap.dedent(
        f"""\
        CONFIG_DIR={shlex.quote(str(tmp_path / "config"))}
        VENV_PATH={shlex.quote(str(tmp_path / "venv"))}
        source {shlex.quote(str(UPDATE_WORKER))}
        """
    )

    result = subprocess.run(
        ["bash", "-c", script, "update-worker-noop"],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert "未检测到待安装的更新清单" in result.stdout


def test_update_reexec_uses_stable_working_directory() -> None:
    """
    更新替换 /app 后，入口重入和 worker 控制面调用必须离开旧工作目录。
    """
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    worker = (ROOT / "docker" / "update-worker.sh").read_text(encoding="utf-8")

    reexec = entrypoint.split("function reexec_entrypoint()", 1)[1].split("}", 1)[0]
    assert reexec.index("cd / || exit 1") < reexec.index("exec /entrypoint.sh")
    assert entrypoint.count("exec /entrypoint.sh --post-update-reexec") == 1
    assert entrypoint.count("reexec_entrypoint") == 5

    supervisor_start = entrypoint.index("/usr/bin/supervisord -n")
    assert entrypoint.rfind("cd / || exit 1", 0, supervisor_start) > entrypoint.rfind(
        "cd /app || exit", 0, supervisor_start
    )
    worker_stable_cwd = worker.index("cd /", worker.index("apply-prepared-update"))
    assert worker_stable_cwd < worker.index("supervisorctl")


@pytest.mark.parametrize(
    ("pyproject_changed", "lock_changed", "expected_route_calls", "expected_sync_calls"),
    (
        (False, False, 0, 0),
        (True, False, 1, 1),
        (False, True, 1, 1),
        (True, True, 1, 1),
    ),
)
def test_package_route_is_only_configured_for_changed_dependencies(
    tmp_path: Path,
    pyproject_changed: bool,
    lock_changed: bool,
    expected_route_calls: int,
    expected_sync_calls: int,
) -> None:
    """
    只有依赖变化时才配置包下载路由并同步锁定依赖。
    """
    uv_bin = tmp_path / "bin" / "uv"
    uv_bin.parent.mkdir(parents=True)
    uv_log = tmp_path / "uv.log"
    route_log = tmp_path / "route.log"
    uv_bin.write_text(
        "#!/bin/bash\n"
        "printf '%s|%s\\n' \"${UV_PROJECT_ENVIRONMENT:-}\" \"$*\" >> \"${UV_TEST_LOG}\"\n",
        encoding="utf-8",
    )
    uv_bin.chmod(0o755)
    update_tree = tmp_path / "update" / "App"
    update_tree.mkdir(parents=True)
    (update_tree / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (update_tree / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        VENV_PATH="$2"
        TMP_PATH="$3"
        ROUTE_LOG="$4"
        PYPROJECT_CHANGED="$5"
        LOCK_CHANGED="$6"
        UV_BIN="$7"
        PIP_PROXY= PROXY_HOST=
        source {UPDATER!s}
        INFO() {{ :; }}
        WARN() {{ :; }}
        ERROR() {{ :; }}
        cmp() {{
            case "$2" in
                */pyproject.toml) [ "${{PYPROJECT_CHANGED}}" = false ] ;;
                */uv.lock) [ "${{LOCK_CHANGED}}" = false ] ;;
            esac
        }}
        configure_package_route() {{
            printf 'route\n' >> "${{ROUTE_LOG}}"
            PACKAGE_LOG=test
            PACKAGE_ENV=()
            UV_OPTIONS=()
        }}
        if dependency_manifests_changed; then
            sync_project_dependencies
        fi
        """
    )

    env = {**os.environ, "UV_TEST_LOG": str(uv_log)}
    result = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "package-route-test",
            str(tmp_path / "config"),
            str(tmp_path / "venv"),
            str(tmp_path / "update"),
            str(route_log),
            str(pyproject_changed).lower(),
            str(lock_changed).lower(),
            str(uv_bin),
        ],
        text=True,
        capture_output=True,
        check=True,
        env=env,
    )

    assert result.stderr == ""
    route_calls = route_log.read_text(encoding="utf-8").splitlines() if route_log.exists() else []
    sync_calls = uv_log.read_text(encoding="utf-8").splitlines() if uv_log.exists() else []
    assert len(route_calls) == expected_route_calls
    assert len(sync_calls) == expected_sync_calls
    if expected_sync_calls:
        assert sync_calls == [
            f"{tmp_path / 'venv'}|sync --project {update_tree} "
            f"--locked --inexact --no-dev --no-install-project "
            f"--python {tmp_path / 'venv' / 'bin' / 'python3'}"
        ]


@pytest.mark.parametrize("missing_manifest", ("pyproject.toml", "uv.lock"))
def test_dependency_update_requires_complete_uv_manifests(
    tmp_path: Path,
    missing_manifest: str,
) -> None:
    """
    缺少完整 uv 项目与锁文件时，不配置包路由或替换程序文件。
    """
    update_tree = tmp_path / "update" / "App"
    update_tree.mkdir(parents=True)
    (update_tree / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (update_tree / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (update_tree / missing_manifest).unlink()
    route_marker = tmp_path / "route-called"
    copy_marker = tmp_path / "copy-called"
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        TMP_PATH="$2"
        ROUTE_MARKER="$3"
        COPY_MARKER="$4"
        PIP_PROXY= PROXY_HOST=
        source {UPDATER!s}
        INFO() {{ :; }}
        WARN() {{ :; }}
        ERROR() {{ :; }}
        download_and_unzip() {{ return 0; }}
        configure_package_route() {{ touch "${{ROUTE_MARKER}}"; }}
        cp() {{ touch "${{COPY_MARKER}}"; }}
        ! install_backend_and_download_resources heads/lite.zip
        """
    )

    subprocess.run(
        [
            "bash",
            "-c",
            script,
            "incomplete-manifest-test",
            str(tmp_path / "config"),
            str(tmp_path / "update"),
            str(route_marker),
            str(copy_marker),
        ],
        text=True,
        capture_output=True,
        check=True,
    )

    assert not route_marker.exists()
    assert not copy_marker.exists()


def test_failed_dependency_sync_does_not_replace_program_files(tmp_path: Path) -> None:
    """
    依赖同步失败时保留现有程序与前端，并恢复旧依赖环境。
    """
    uv_bin = tmp_path / "bin" / "uv"
    uv_bin.parent.mkdir(parents=True)
    uv_bin.write_text(
        "#!/bin/bash\n"
        "count_file=\"${UV_COUNT_FILE}\"\n"
        "count=$(cat \"${count_file}\" 2>/dev/null || printf '0')\n"
        "count=$((count + 1))\n"
        "printf '%s' \"${count}\" > \"${count_file}\"\n"
        "printf '%s\\n' \"$*\" >> \"${UV_LOG}\"\n"
        "[ \"${count}\" -gt 1 ]\n",
        encoding="utf-8",
    )
    uv_bin.chmod(0o755)
    python_bin = tmp_path / "venv" / "bin" / "python3"
    python_bin.parent.mkdir(parents=True)
    python_bin.symlink_to(Path(sys.executable))
    live_app = tmp_path / "app"
    live_public = tmp_path / "public"
    (live_app / "app" / "plugins").mkdir(parents=True)
    (live_app / "app" / "application" / "site").mkdir(parents=True)
    live_public.mkdir()
    (live_app / "app" / "old.py").write_text("old", encoding="utf-8")
    (live_app / "app" / "plugins" / "__init__.py").write_text(
        "# legacy plugin compatibility entrypoint\n", encoding="utf-8"
    )
    (live_app / "app" / "plugins" / "plugin.py").write_text("plugin", encoding="utf-8")
    (live_app / "app" / "application" / "site" / "user.sites.v3.bin").write_text(
        "sites", encoding="utf-8"
    )
    (live_app / "pyproject.toml").write_text("old-project", encoding="utf-8")
    (live_app / "uv.lock").write_text("old-lock", encoding="utf-8")
    (live_public / "index.html").write_text("old-front", encoding="utf-8")

    update_tree = tmp_path / "update" / "App"
    (update_tree / "app" / "plugins").mkdir(parents=True)
    (update_tree / "app" / "plugins" / "__init__.py").write_text(
        "# legacy plugin compatibility entrypoint\n", encoding="utf-8"
    )
    (update_tree / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (update_tree / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (update_tree / "version.py").write_text("EDITION = 'lite'\nFRONTEND_VERSION = 'v3.0.1'\n", encoding="utf-8")
    (tmp_path / "update" / "dist").mkdir()
    (tmp_path / "update" / "dist" / "version.txt").write_text("v3.0.1", encoding="utf-8")
    (tmp_path / "update" / "dist" / "edition.txt").write_text("lite", encoding="utf-8")
    (tmp_path / "update" / "dist" / "index.html").write_text("new-front", encoding="utf-8")
    uv_log = tmp_path / "uv.log"
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        VENV_PATH="$2"
        TMP_PATH="$3"
        UV_BIN="$4"
        PIP_PROXY= PROXY_HOST=
        GITHUB_PROXY= CURL_OPTIONS=
        MOVIEPILOT_UPDATE_PENDING_FILE="$1/temp/__update_pending__"
        source {UPDATER!s}
        APP_DIR="$5"
        PUBLIC_DIR="$6"
        UPDATE_PREVIOUS_APP="${{APP_DIR}}.__update_previous__"
        UPDATE_PREVIOUS_PUBLIC="${{PUBLIC_DIR}}.__update_previous__"
        INFO() {{ :; }}
        WARN() {{ :; }}
        ERROR() {{ :; }}
        download_and_unzip() {{ return 0; }}
        curl() {{
            local output=""
            while [ "$#" -gt 0 ]; do
                if [ "$1" = "-o" ]; then
                    output="$2"
                    shift 2
                else
                    shift
                fi
            done
            printf 'resource\n' > "${{output}}"
        }}
        cmp() {{ return 1; }}
        configure_package_route() {{ PACKAGE_LOG=test; PACKAGE_ENV=(); UV_OPTIONS=(); }}
        install_backend_and_download_resources heads/lite.zip
        """
    )

    result = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "dependency-failure-test",
            str(tmp_path / "config"),
            str(tmp_path / "venv"),
            str(tmp_path / "update"),
            str(uv_bin),
            str(live_app),
            str(live_public),
        ],
        text=True,
        capture_output=True,
        check=False,
        env={
            **os.environ,
            "UV_LOG": str(uv_log),
            "UV_COUNT_FILE": str(tmp_path / "uv-count"),
        },
    )

    assert result.returncode != 0
    assert (live_app / "app" / "old.py").exists()
    assert (live_public / "index.html").read_text(encoding="utf-8") == "old-front"
    assert not (tmp_path / "config" / "temp" / "__update_pending__").exists()
    assert uv_log.exists(), f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert uv_log.read_text(encoding="utf-8").splitlines() == [
        f"sync --project {update_tree} --locked --inexact --no-dev "
        f"--no-install-project --python {tmp_path / 'venv' / 'bin' / 'python3'}",
        f"sync --project {live_app} --locked --inexact --no-dev "
        f"--no-install-project --python {tmp_path / 'venv' / 'bin' / 'python3'}",
    ]


def test_pending_update_recovers_previous_payload_on_next_start(tmp_path: Path) -> None:
    """
    下次启动检测到未完成更新时恢复旧程序和前端，并清除待更新标记。
    """
    live_app = tmp_path / "app"
    live_public = tmp_path / "public"
    previous_app = tmp_path / "previous-app"
    previous_public = tmp_path / "previous-public"
    (live_app / "app").mkdir(parents=True)
    live_public.mkdir()
    (previous_app / "app").mkdir(parents=True)
    previous_public.mkdir()
    (live_app / "app" / "new.py").write_text("new", encoding="utf-8")
    (live_public / "index.html").write_text("new-front", encoding="utf-8")
    (previous_app / "app" / "old.py").write_text("old", encoding="utf-8")
    (previous_app / "pyproject.toml").write_text("old-project", encoding="utf-8")
    (previous_app / "uv.lock").write_text("old-lock", encoding="utf-8")
    (previous_public / "index.html").write_text("old-front", encoding="utf-8")
    config_dir = tmp_path / "config"
    (config_dir / "temp").mkdir(parents=True)
    (config_dir / "temp" / "__update_pending__").write_text("prepared\n", encoding="utf-8")
    uv_bin = tmp_path / "uv"
    uv_log = tmp_path / "uv.log"
    uv_bin.write_text(
        f"#!/bin/bash\nprintf '%s\\n' \"$*\" >> {shlex.quote(str(uv_log))}\n",
        encoding="utf-8",
    )
    uv_bin.chmod(0o755)
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        VENV_PATH="$2"
        UV_BIN="$7"
        MOVIEPILOT_UPDATE_PENDING_FILE="$1/temp/__update_pending__"
        PIP_PROXY= PROXY_HOST= GITHUB_PROXY= CURL_OPTIONS=
        source {UPDATER!s}
        APP_DIR="$3"
        PUBLIC_DIR="$4"
        UPDATE_PREVIOUS_APP="$5"
        UPDATE_PREVIOUS_PUBLIC="$6"
        INFO() {{ :; }}
        WARN() {{ :; }}
        ERROR() {{ :; }}
        configure_package_route() {{ PACKAGE_ENV=(); UV_OPTIONS=(); }}
        recover_pending_update
        printf '%s|%s|%s|%s\\n' \\
            "$([[ -f "${{APP_DIR}}/app/old.py" ]] && printf old || printf missing)" \\
            "$([[ -f "${{PUBLIC_DIR}}/index.html" ]] && head -n1 "${{PUBLIC_DIR}}/index.html" || printf missing)" \\
            "$([[ -f "${{CONFIG_DIR}}/temp/__update_pending__" ]] && printf present || printf cleared)" \\
            "${{UPDATE_RECOVERY_COMPLETED}}"
        """
    )
    result = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "pending-recovery-test",
            str(config_dir),
            str(tmp_path / "venv"),
            str(live_app),
            str(live_public),
            str(previous_app),
            str(previous_public),
            str(uv_bin),
        ],
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout == "old|old-front|cleared|true\n"
    assert not uv_log.exists()


def test_pending_dependency_update_keeps_current_payload_for_database_safety(
    tmp_path: Path,
) -> None:
    """
    依赖阶段中断时保留当前载荷，避免新数据库回退到旧迁移链。
    """
    live_app = tmp_path / "app"
    live_public = tmp_path / "public"
    previous_app = tmp_path / "previous-app"
    previous_public = tmp_path / "previous-public"
    (live_app / "app").mkdir(parents=True)
    live_public.mkdir()
    (previous_app / "app").mkdir(parents=True)
    previous_public.mkdir()
    (live_app / "app" / "new.py").write_text("new", encoding="utf-8")
    (live_public / "index.html").write_text("new-front", encoding="utf-8")
    (previous_app / "app" / "old.py").write_text("old", encoding="utf-8")
    (previous_public / "index.html").write_text("old-front", encoding="utf-8")
    config_dir = tmp_path / "config"
    pending_file = config_dir / "temp" / "__update_pending__"
    pending_file.parent.mkdir(parents=True)
    pending_file.write_text("dependencies\n", encoding="utf-8")
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        MOVIEPILOT_UPDATE_PENDING_FILE="$1/temp/__update_pending__"
        source {UPDATER!s}
        APP_DIR="$2"
        PUBLIC_DIR="$3"
        UPDATE_PREVIOUS_APP="$4"
        UPDATE_PREVIOUS_PUBLIC="$5"
        INFO() {{ :; }}
        WARN() {{ :; }}
        ERROR() {{ :; }}
        recover_pending_update
        printf '%s|%s|%s|%s|%s|%s\n' \
            "$([[ -f "${{APP_DIR}}/app/new.py" ]] && printf new || printf missing)" \
            "$([[ -f "${{PUBLIC_DIR}}/index.html" ]] && head -n1 "${{PUBLIC_DIR}}/index.html" || printf missing)" \
            "$(tr -d '\r\n' < "${{UPDATE_PENDING_FILE}}")" \
            "${{UPDATE_RECOVERY_COMPLETED}}" \
            "${{UPDATE_RECOVERY_BLOCKED}}" \
            "$([[ -f "${{UPDATE_PREVIOUS_APP}}/app/old.py" ]] && printf retained || printf absent)"
        """
    )
    result = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "pending-dependency-recovery-test",
            str(config_dir),
            str(live_app),
            str(live_public),
            str(previous_app),
            str(previous_public),
        ],
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout == "new|new-front|blocked|true|true|retained\n"


def test_launcher_uses_current_control_for_dependency_recovery(
    tmp_path: Path,
) -> None:
    """
    依赖阶段 pending 不得先选旧代控制脚本触发回退。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    previous = tmp_path / "previous-app"
    config = tmp_path / "config"
    _write_bundle(source, "new")
    _write_bundle(image, "image")
    _write_bundle(previous / "docker", "old")
    pending_file = config / "temp" / "__update_pending__"
    pending_file.parent.mkdir(parents=True)
    pending_file.write_text("dependencies\n", encoding="utf-8")
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        SOURCE_CONTROL_DIR="$1"
        IMAGE_CONTROL_DIR="$2"
        RUNTIME_ROOT="$3"
        UPDATE_PENDING_FILE="$4"
        UPDATE_PREVIOUS_APP="$5"
        source_bundle_is_trusted() {{ control_bundle_generation "$1" > /dev/null; }}
        launcher_main
        """
    )
    result = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "dependency-launcher-test",
            str(source),
            str(image),
            str(tmp_path / "run"),
            str(pending_file),
            str(previous),
        ],
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout == "new\n"


def test_update_transaction_keeps_marker_when_backup_cleanup_fails(tmp_path: Path) -> None:
    """
    旧版本备份清理失败时保留事务标记，供后续恢复使用。
    """
    config_dir = tmp_path / "config"
    log_file = tmp_path / "cleanup.log"
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        MOVIEPILOT_UPDATE_PENDING_FILE="$2"
        UPDATE_PENDING_FILE="$2"
        UPDATE_PREVIOUS_APP="$3"
        UPDATE_PREVIOUS_PUBLIC="$4"
        source {UPDATER!s}
        cleanup_previous_payload() {{
            if [[ -f "${{UPDATE_PENDING_FILE}}" ]]; then
                printf 'marker-present\n' > {shlex.quote(str(log_file))}
            fi
            return 1
        }}
        set_update_pending committed
        finalize_update_transaction || true
        printf '%s\n' "$([[ -f "${{UPDATE_PENDING_FILE}}" ]] && printf present || printf missing)"
        """
    )
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            script,
            "transaction-finalize-test",
            str(config_dir),
            str(tmp_path / "previous-app"),
            str(tmp_path / "previous-public"),
        ],
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout == "present\n"
    assert log_file.read_text(encoding="utf-8") == "marker-present\n"


def test_restore_does_not_nest_previous_app_when_current_removal_fails(tmp_path: Path) -> None:
    """
    当前程序无法移除时，恢复操作不得将旧程序嵌套复制进去。
    """
    live_app = tmp_path / "app"
    live_public = tmp_path / "public"
    previous_app = tmp_path / "previous-app"
    previous_public = tmp_path / "previous-public"
    (live_app / "app").mkdir(parents=True)
    live_public.mkdir()
    (previous_app / "app").mkdir(parents=True)
    previous_public.mkdir()
    (live_app / "app" / "new.py").write_text("new", encoding="utf-8")
    (live_public / "index.html").write_text("new-front", encoding="utf-8")
    (previous_app / "app" / "old.py").write_text("old", encoding="utf-8")
    (previous_public / "index.html").write_text("old-front", encoding="utf-8")
    script = textwrap.dedent(
        f"""\
        source {UPDATER!s}
        APP_DIR="$1"
        PUBLIC_DIR="$2"
        UPDATE_PREVIOUS_APP="$3"
        UPDATE_PREVIOUS_PUBLIC="$4"
        CONFIG_DIR="$5"
        INFO() {{ :; }}
        WARN() {{ :; }}
        ERROR() {{ :; }}
        rm() {{
            if [[ "$*" == *"${{APP_DIR}}"* ]]; then return 1; fi
            command rm "$@"
        }}
        restore_previous_payload || true
        printf '%s|%s|%s|%s\n' \\
            "$([[ -f "${{APP_DIR}}/app/new.py" ]] && printf current || printf missing)" \\
            "$([[ -f "${{APP_DIR}}/app/old.py" ]] && printf restored || printf absent)" \\
            "$([[ -d "${{UPDATE_PREVIOUS_APP}}" ]] && printf retained || printf moved)" \\
            "$([[ -f "${{APP_DIR}}/${{UPDATE_PREVIOUS_APP##*/}}/app/old.py" ]] && printf nested || printf clean)"
        """
    )
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            script,
            "rollback-removal-failure-test",
            str(live_app),
            str(live_public),
            str(previous_app),
            str(previous_public),
            str(tmp_path / "config"),
        ],
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout == "current|absent|retained|clean\n"


def test_staged_resource_download_rejects_empty_response_and_keeps_fallback(
    tmp_path: Path,
) -> None:
    """
    暂存资源下载为空时拒绝新内容，保留旧资源回退。
    """
    destination = tmp_path / "stage" / "sites.bin"
    fallback = tmp_path / "live" / "sites.bin"
    destination.parent.mkdir()
    fallback.parent.mkdir()
    fallback.write_text("old-resource\n", encoding="utf-8")
    script = textwrap.dedent(
        f"""\
        source {UPDATER!s}
        INFO() {{ :; }}
        WARN() {{ :; }}
        ERROR() {{ :; }}
        curl() {{ return 0; }}
        download_staged_resource https://resources.example/sites.bin \\
            "$1" "$2" sites.bin
        cat "$1"
        """
    )
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            script,
            "resource-download-test",
            str(destination),
            str(fallback),
        ],
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout == "old-resource\n"


def test_staged_payload_swap_failure_restores_previous_generation(tmp_path: Path) -> None:
    """
    暂存程序切换失败后恢复上一代程序和前端。
    """
    live_app = tmp_path / "app"
    live_public = tmp_path / "public"
    stage_app = tmp_path / "stage" / "App"
    stage_public = tmp_path / "stage" / "dist"
    (live_app / "app").mkdir(parents=True)
    live_public.mkdir()
    (stage_app / "app").mkdir(parents=True)
    stage_public.mkdir(parents=True)
    (live_app / "app" / "old.py").write_text("old", encoding="utf-8")
    (live_public / "index.html").write_text("old-front", encoding="utf-8")
    (stage_app / "app" / "new.py").write_text("new", encoding="utf-8")
    (stage_public / "index.html").write_text("new-front", encoding="utf-8")
    config_dir = tmp_path / "config"
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        TMP_PATH="$2"
        PIP_PROXY= PROXY_HOST= GITHUB_PROXY= CURL_OPTIONS=
        MOVIEPILOT_UPDATE_PENDING_FILE="$1/temp/__update_pending__"
        source {UPDATER!s}
        APP_DIR="$3"
        PUBLIC_DIR="$4"
        UPDATE_PREVIOUS_APP="${{APP_DIR}}.__update_previous__"
        UPDATE_PREVIOUS_PUBLIC="${{PUBLIC_DIR}}.__update_previous__"
        INFO() {{ :; }}
        WARN() {{ :; }}
        ERROR() {{ :; }}
        mv() {{
            if [[ "$*" == *"${{TMP_PATH}}/dist"* ]]; then return 1; fi
            command mv "$@"
        }}
        set_update_pending prepared
        swap_staged_payload || rollback_update_transaction
        printf '%s|%s|%s\\n' \\
            "$([[ -f "${{APP_DIR}}/app/old.py" ]] && printf old || printf missing)" \\
            "$([[ -f "${{PUBLIC_DIR}}/index.html" ]] && head -n1 "${{PUBLIC_DIR}}/index.html" || printf missing)" \\
            "$([[ -f "${{UPDATE_PENDING_FILE}}" ]] && printf present || printf cleared)"
        """
    )
    result = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "payload-swap-test",
            str(config_dir),
            str(tmp_path / "stage"),
            str(live_app),
            str(live_public),
        ],
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout == "old|old-front|cleared\n"


def test_package_index_probe_is_cacheless_and_bounded(tmp_path: Path) -> None:
    """
    包索引探测禁用缓存和重试，限制超时并清理临时目录。
    """
    timeout_log = tmp_path / "timeout.log"
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        VENV_PATH="$2"
        TIMEOUT_LOG="$3"
        UV_BIN="$4"
        PIP_PROXY=https://packages.example/simple
        PROXY_HOST=
        source {UPDATER!s}
        timeout() {{ printf '%s\n' "$*" > "${{TIMEOUT_LOG}}"; return 124; }}
        test_connectivity_package 0 || true
        """
    )

    subprocess.run(
        [
            "bash",
            "-c",
            script,
            "package-probe-test",
            str(tmp_path / "config"),
            str(tmp_path / "venv"),
            str(timeout_log),
            "/fake/uv",
        ],
        text=True,
        capture_output=True,
        check=True,
    )

    command = timeout_log.read_text(encoding="utf-8")
    assert command.startswith("--kill-after=2s 10s env ")
    assert "UV_NO_CACHE=1" in command
    assert "UV_HTTP_TIMEOUT=5" in command
    assert "UV_HTTP_RETRIES=0" in command
    assert "/fake/uv pip install --target " in command
    assert (
        " --no-deps --default-index https://packages.example/simple pip-hello-world" in command
    )
    assert "uninstall" not in command
    probe_dir = Path(command.split("--target ", 1)[1].split(" ", 1)[0])
    assert not probe_dir.exists()


@pytest.mark.parametrize(
    ("result", "current", "next_generation", "guard", "expected"),
    (
        ("noop", "old", "new", "0", 1),
        ("failed", "old", "new", "0", 1),
        ("updated", "same", "same", "0", 1),
        ("updated", "old", "new", "0", 0),
        ("updated", "old", "new", "1", 2),
    ),
)
def test_control_bundle_reexec_decision(
    result: str,
    current: str,
    next_generation: str,
    guard: str,
    expected: int,
) -> None:
    """
    控制脚本代次变化按预期决定是否需要重新执行入口。
    """
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    functions = entrypoint.split("# 使用env配置", 1)[0]
    script = f'{functions}\ncontrol_bundle_reexec_decision "$1" "$2" "$3" "$4"\n'

    completed = subprocess.run(
        ["bash", "-c", script, "reexec-test", result, current, next_generation, guard],
        check=False,
    )

    assert completed.returncode == expected


def test_failed_generation_probe_keeps_current_control_snapshot(tmp_path: Path) -> None:
    """
    代次探测失败时继续使用当前快照，不触发重执行。
    """
    marker = tmp_path / "reexec-decision-called"
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    functions = entrypoint.split("# 使用env配置", 1)[0]
    script = textwrap.dedent(
        f"""\
        {functions}
        source_control_generation() {{ return 1; }}
        control_bundle_reexec_decision() {{ touch {shlex.quote(str(marker))}; return 0; }}
        WARN() {{ printf '%s\\n' "$1"; }}
        MOVIEPILOT_UPDATE_RESULT=updated
        maybe_reexec_control_bundle
        """
    )

    completed = subprocess.run(
        ["bash", "-c", script, "generation-probe-test", str(marker)],
        text=True,
        capture_output=True,
        check=True,
    )

    assert not marker.exists()
    assert "继续使用当前控制脚本快照启动" in completed.stdout
