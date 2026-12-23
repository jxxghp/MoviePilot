"""
验证容器启动时的浏览器缓存选择、安装及目录权限修复范围。
"""

import os
import subprocess
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _write_entrypoint_functions(tmp_path: Path) -> Path:
    """提取入口脚本中的函数，避免测试触发真实服务启动。"""
    content = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    marker = "# 使用env配置"
    assert marker in content
    functions = tmp_path / "entrypoint-functions.sh"
    entrypoint_functions = content.split(marker, 1)[0]
    functions.write_text(entrypoint_functions, encoding="utf-8")
    return functions


def _write_fake_chown(tmp_path: Path) -> Path:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    chown = fake_bin / "chown"
    chown.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$*" >> "${MP_CHOWN_LOG}"
            """
        ),
        encoding="utf-8",
    )
    chown.chmod(0o755)
    gosu = fake_bin / "gosu"
    gosu.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            shift
            exec "$@"
            """
        ),
        encoding="utf-8",
    )
    gosu.chmod(0o755)
    return fake_bin


def _run_permission_case(tmp_path: Path, body: str, env: dict[str, str] | None = None) -> str:
    functions = _write_entrypoint_functions(tmp_path)
    fake_bin = _write_fake_chown(tmp_path)
    chown_log = tmp_path / "chown.log"
    app_dir = tmp_path / "app"
    resource_dir = app_dir / "app" / "application" / "site"
    public_dir = tmp_path / "public"
    home_dir = tmp_path / "home"
    config_dir = tmp_path / "config"
    (app_dir / "app" / "plugins").mkdir(parents=True)
    resource_dir.mkdir(parents=True)
    public_dir.mkdir()
    (home_dir / ".cloakbrowser").mkdir(parents=True)
    (home_dir / "runtime").mkdir()
    (config_dir / ".browser" / "cloakbrowser").mkdir(parents=True)
    (config_dir / "runtime").mkdir(exist_ok=True)
    (app_dir / "app" / "plugins" / "plugin.py").write_text("# plugin\n", encoding="utf-8")
    (resource_dir / "user.sites.v3.bin").write_text("resources\n", encoding="utf-8")
    (resource_dir / "sites.cpython-312-x86_64-linux-gnu.so").write_text("plugin\n", encoding="utf-8")
    (public_dir / "index.html").write_text("<!doctype html>\n", encoding="utf-8")
    (home_dir / ".cloakbrowser" / "chrome").write_text("browser cache\n", encoding="utf-8")
    (home_dir / "runtime" / "state").write_text("state\n", encoding="utf-8")
    (config_dir / ".browser" / "cloakbrowser" / "chrome").write_text(
        "browser cache\n", encoding="utf-8"
    )
    (config_dir / "runtime" / "state").write_text("state\n", encoding="utf-8")
    external_target = tmp_path / "external-target"
    external_target.write_text("external\n", encoding="utf-8")
    (app_dir / "external-link").symlink_to(external_target)

    case_env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "MP_CHOWN_LOG": str(chown_log),
        "ENTRYPOINT_FUNCTIONS": str(functions),
        "APP_DIR": str(app_dir),
        "PUBLIC_DIR": str(public_dir),
        "HOME_DIR": str(home_dir),
        "IMAGE_RESOURCE_DIR": str(resource_dir),
        "CONFIG_DIR": str(config_dir),
        "PUID": str(os.getuid()),
        "PGID": str(os.getgid()),
    }
    case_env.pop("UV_CACHE_DIR", None)
    if env:
        case_env.update(env)

    script = textwrap.dedent(
        f"""\
        set -euo pipefail
        source "${{ENTRYPOINT_FUNCTIONS}}"
        {body}
        """
    )
    subprocess.run(["bash", "-c", script], check=True, env=case_env)
    return chown_log.read_text(encoding="utf-8") if chown_log.exists() else ""


def _run_entrypoint_case(tmp_path: Path, body: str, env: dict[str, str] | None = None) -> str:
    functions = _write_entrypoint_functions(tmp_path)
    case_env = {
        **os.environ,
        "ENTRYPOINT_FUNCTIONS": str(functions),
    }
    if env:
        case_env.update(env)

    script = textwrap.dedent(
        f"""\
        set -euo pipefail
        source "${{ENTRYPOINT_FUNCTIONS}}"
        {body}
        """
    )
    result = subprocess.run(["bash", "-c", script], check=True, env=case_env, text=True, capture_output=True)
    return result.stdout


def test_image_paths_are_not_chowned_by_default_regardless_of_owner(tmp_path: Path) -> None:
    """
    默认不递归修改镜像程序与前端目录的所有者。
    """
    log = _run_permission_case(
        tmp_path,
        'force_chown_image_paths_if_requested "${APP_DIR}" "${PUBLIC_DIR}"',
        env={"PUID": "999999", "PGID": "999999"},
    )

    assert log == ""


def test_image_paths_force_chown_uses_recursive_repair(tmp_path: Path) -> None:
    """
    显式强制修复时递归调整程序与前端目录所有者。
    """
    log = _run_permission_case(
        tmp_path,
        'MOVIEPILOT_FORCE_CHOWN=true force_chown_image_paths_if_requested "${APP_DIR}" "${PUBLIC_DIR}"',
    )

    assert log.startswith("-R moviepilot:moviepilot ")
    assert "/app" in log
    assert "/public" in log


def test_force_chown_keeps_source_control_directory_root_owned(tmp_path: Path) -> None:
    """
    强制修复仍保留源码控制目录的 root 所有权。
    """
    app_dir = tmp_path / "app"

    log = _run_permission_case(
        tmp_path,
        """
        mkdir -p "${APP_DIR}/docker"
        printf '#!/bin/bash\\n' > "${APP_DIR}/docker/launcher.sh"
        MOVIEPILOT_FORCE_CHOWN=true force_chown_image_paths_if_requested "${APP_DIR}" "${PUBLIC_DIR}"
        """,
    )

    lines = log.splitlines()
    assert f"root:root {app_dir} {app_dir}/docker" in lines
    assert not any(line.startswith("-R ") and f"{app_dir}/docker" in line for line in lines)
    assert f"-R moviepilot:moviepilot {app_dir}/app" in lines
    assert f"-R moviepilot:moviepilot {tmp_path}/public" in lines


def test_image_paths_force_chown_accepts_numeric_and_yes_values(tmp_path: Path) -> None:
    """
    强制权限修复开关接受数字和 yes 形式的真值。
    """
    for force_value in ("1", "YES"):
        case_path = tmp_path / force_value.lower()
        case_path.mkdir()
        log = _run_permission_case(
            case_path,
            f'MOVIEPILOT_FORCE_CHOWN={force_value} force_chown_image_paths_if_requested "${{APP_DIR}}" "${{PUBLIC_DIR}}"',
        )

        assert log.startswith("-R moviepilot:moviepilot ")
        assert "/app" in log
        assert "/public" in log


def test_plugin_directory_skips_chown_when_owner_matches(tmp_path: Path) -> None:
    """
    插件目录所有者已匹配时跳过所有权修改。
    """
    log = _run_permission_case(
        tmp_path,
        'chown_plugin_runtime_path "${APP_DIR}/app/plugins"',
    )

    assert log == ""


def test_plugin_directory_chowns_only_root_directory_when_owner_mismatches(tmp_path: Path) -> None:
    """
    插件目录所有者不匹配时只调整目录自身，不递归处理内容。
    """
    log = _run_permission_case(
        tmp_path,
        'chown_plugin_runtime_path "${APP_DIR}/app/plugins"',
        env={"PUID": "999999", "PGID": "999999"},
    )

    assert log == f"-h moviepilot:moviepilot {tmp_path}/app/app/plugins\n"


def test_runtime_writable_paths_are_still_corrected(tmp_path: Path) -> None:
    """
    运行时必须可写的目录仍修复权限，同时保留浏览器缓存排除规则。
    """
    log = _run_permission_case(
        tmp_path,
        'HOME="${HOME_DIR}" correct_file_permissions',
        env={"PUID": "999999", "PGID": "999999"},
    )

    lines = log.splitlines()
    assert f"moviepilot:moviepilot {tmp_path}/home" in lines
    assert f"-R moviepilot:moviepilot {tmp_path}/home/runtime" in lines
    assert f"moviepilot:moviepilot {tmp_path}/config" in lines
    assert f"-R moviepilot:moviepilot {tmp_path}/config/runtime" in lines
    assert "-R moviepilot:moviepilot /var/lib/nginx /var/log/nginx" in lines
    assert "moviepilot:moviepilot /etc/hosts /tmp" in lines
    assert f"-R moviepilot:moviepilot {tmp_path}/app/app/application/site" in lines
    assert not any(line.startswith("-R ") and ".cloakbrowser" in line for line in lines)
    assert not any(line.startswith("-R ") and "/.browser" in line for line in lines)
    assert not any(f"{tmp_path}/app " in line for line in lines)
    assert not any(f"{tmp_path}/public" in line for line in lines)


def test_external_package_cache_is_repaired_without_chowning_parent(
    tmp_path: Path,
) -> None:
    """
    外部包缓存只修复自身目录，不修改父目录所有权。
    """
    external_cache = tmp_path / "package-cache" / "uv"
    log = _run_permission_case(
        tmp_path,
        """
        gosu() { shift; "$@"; }
        UV_CACHE_DIR="${EXTERNAL_CACHE}" HOME="${HOME_DIR}" correct_file_permissions
        """,
        env={"EXTERNAL_CACHE": str(external_cache)},
    )

    assert f"-R moviepilot:moviepilot {external_cache}" in log.splitlines()
    assert not any(
        line.endswith(str(external_cache.parent)) for line in log.splitlines()
    )


def test_external_package_cache_write_probe_failure_is_fatal(tmp_path: Path) -> None:
    """
    外部包缓存写入探测失败时中止启动准备。
    """
    output = _run_entrypoint_case(
        tmp_path,
        """
        ERROR() { printf '%s\n' "$1"; }
        chown() { :; }
        gosu() { return 1; }
        CONFIG_DIR="${CASE_CONFIG_DIR}"
        VENV_PATH="${CASE_VENV_PATH}"
        UV_CACHE_DIR="${CASE_CACHE_DIR}"
        if correct_package_cache_permissions; then
          printf 'unexpected-success\n'
        else
          printf 'rejected\n'
        fi
        """,
        env={
            "CASE_CONFIG_DIR": str(tmp_path / "config"),
            "CASE_VENV_PATH": str(tmp_path / "venv"),
            "CASE_CACHE_DIR": str(tmp_path / "external-cache"),
        },
    )

    assert "uv 缓存目录不可写" in output
    assert output.endswith("rejected\n")


def test_site_resource_permissions_are_repaired_even_when_owner_matches(tmp_path: Path) -> None:
    """
    站点资源目录即使所有者匹配也需修复内部权限，不扩大到整个程序目录。
    """
    log = _run_permission_case(
        tmp_path,
        'correct_site_resource_permissions',
    )

    lines = log.splitlines()
    assert f"-R moviepilot:moviepilot {tmp_path}/app/app/application/site" in lines
    assert not any(line.startswith("-R ") and f"{tmp_path}/app " in line for line in lines)
    assert not any(line.startswith("-R ") and f"{tmp_path}/public" in line for line in lines)


def test_backend_dependency_recovery_uses_runtime_profile_sync(tmp_path: Path) -> None:
    """
    启动自愈必须复用按当前解释器选择依赖组的同步入口。
    """
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    python_bin = venv_bin / "python3"
    python_bin.write_text(
        "#!/bin/bash\n[ -f \"${RECOVERY_MARKER}\" ]\n",
        encoding="utf-8",
    )
    python_bin.chmod(0o755)
    marker = tmp_path / "recovered"

    output = _run_entrypoint_case(
        tmp_path,
        """
        INFO() { printf '[INFO] %s\\n' "$1"; }
        WARN() { printf '[WARN] %s\\n' "$1"; }
        configure_package_route() {
          PACKAGE_LOG="test-route"
          printf 'configured\\n'
        }
        sync_project_dependencies_for() {
          printf 'sync:%s\\n' "$1"
          touch "${RECOVERY_MARKER}"
        }
        ensure_backend_runtime_dependencies
        printf 'route-ready:%s\\n' "${PACKAGE_ROUTE_READY}"
        """,
        env={
            "VENV_PATH": str(tmp_path / "venv"),
            "RECOVERY_MARKER": str(marker),
        },
    )

    assert "configured" in output
    assert "sync:/app" in output
    assert "route-ready:true" in output
    assert marker.exists()


def test_supervisor_manages_backend_and_nginx() -> None:
    """
    后端异常恢复和应用重启都由容器内 supervisor 托管。
    """
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    supervisor = (ROOT / "docker" / "supervisord.conf").read_text(encoding="utf-8")

    assert "supervisord -n" in entrypoint
    assert "[program:moviepilot-nginx]" in supervisor
    assert "[program:moviepilot-backend]" in supervisor
    assert "[program:moviepilot-update-worker]" in supervisor
    assert "command=/bin/bash /usr/local/lib/moviepilot/control/update-worker.sh" in supervisor
    assert "user=root" in supervisor
    assert "file=/run/moviepilot/supervisor.sock" in supervisor
    assert "chmod=0770" in supervisor
    assert "chown=root:moviepilot" in supervisor
    assert "username=moviepilot" in supervisor
    assert supervisor.count("password=%(ENV_MOVIEPILOT_SUPERVISOR_PASSWORD)s") == 2
    assert "openssl rand -hex 32" in entrypoint
    assert supervisor.count("autorestart=true") == 2
