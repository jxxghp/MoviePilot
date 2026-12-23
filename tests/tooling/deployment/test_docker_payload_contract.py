"""
Docker 构建输入和镜像载荷分层合同。
"""

import shlex
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE = ROOT / "docker" / "Dockerfile"
UPDATER = ROOT / "docker" / "update.sh"
RELEASE_WORKFLOW = ROOT / ".github" / "workflows" / "build-v3.yml"


def _read(path: Path) -> str:
    """
    读取构建合同文件。
    """
    return path.read_text(encoding="utf-8")


def test_build_context_excludes_runtime_state_and_keeps_release_inputs() -> None:
    """
    本地运行数据不得进入构建上下文，发布所需入口必须保留。
    """
    dockerignore = _read(ROOT / ".dockerignore")

    for pattern in (
        ".venv/",
        ".worktrees/",
        ".artifacts/",
        ".build/",
        ".agent-work/",
        ".runtime/",
        ".tmp/",
        ".cache/",
        "node_modules/",
        "public/",
        ".moviepilot.env",
        ".env",
        ".env.*",
        "**/*.pyc",
        "**/__pycache__/",
        "**/*.pyd",
        "**/*.so",
        "coverage.json",
        "coverage.xml",
        "config/*",
        "app/plugins/**",
        "app/application/site/*.bin",
    ):
        assert pattern in dockerignore

    assert "!config/category.yaml" in dockerignore
    assert "!app/plugins/__init__.py" in dockerignore
    assert "frontend-dist" not in dockerignore


def test_dockerfile_assigns_each_payload_to_an_independent_stage() -> None:
    """
    高频载荷必须由独立 stage 生成，并在 final 中分别写入目标目录。
    """
    dockerfile = _read(DOCKERFILE)

    for stage in (
        "prepare_backend",
        "prepare_frontend",
        "prepare_resources",
        "prepare_control",
    ):
        assert f" AS {stage}" in dockerfile

    final_start = dockerfile.index("FROM prepare_package AS final")
    final = dockerfile[final_start:]
    copies = (
        "COPY --link --from=prepare_frontend /public /public",
        "COPY --link --from=prepare_resources /resources /app/app/application/site",
        "COPY --link --from=prepare_backend /app /app",
    )
    positions = [final.index(copy) for copy in copies]

    assert positions == sorted(positions)
    for copy in copies:
        assert final.count(copy) == 1
    assert "COPY --link --from=prepare_control /bundle/rootfs/ /" in final
    assert final.count("--from=prepare_control ") == 1
    assert not any(name in dockerfile.lower() for name in ("ffmpeg", "ffprobe", "chromaprint", "fpcalc"))
    assert "prepare_plugins" not in dockerfile and "MoviePilot-Plugins" not in dockerfile
    assert "COPY . ." not in dockerfile
    assert "COPY app/ app/" in dockerfile
    assert "COPY --from=lite_resources /resources.v3/sites.cpython-314-*-linux-musl.so" in dockerfile
    assert 'sysconfig.get_config_var("EXT_SUFFIX")' in dockerfile


def test_plugin_runtime_updates_preserve_host_entrypoint() -> None:
    """
    更新载荷只迁移插件内容，不得覆盖新版宿主包根兼容入口。
    """
    update_script = _read(ROOT / "docker" / "update.sh")
    perf_script = _read(ROOT / "scripts" / "perf" / "moviepilot_docker_ab.py")

    assert 'find "${APP_DIR}/app/plugins" -mindepth 1 -maxdepth 1' in update_script
    assert '! -name "__init__.py"' in update_script
    assert 'cp -a "${APP_DIR}/app/plugins/."' not in update_script
    assert "find /app/app/plugins -mindepth 1 -maxdepth 1" in perf_script
    assert "! -name '__init__.py'" in perf_script
    assert "cp -a /app/app/plugins/." not in perf_script


def test_dev_update_marker_stays_with_container_payload() -> None:
    """
    Dev 更新标记必须与容器载荷同层，避免持久化卷残留半完成事务。
    """
    marker = "/var/lib/moviepilot/update/__update_pending__"
    update_script = _read(ROOT / "docker" / "update.sh")
    launcher_script = _read(ROOT / "docker" / "launcher.sh")

    assert f"MOVIEPILOT_UPDATE_PENDING_FILE:-{marker}" in update_script
    assert f"MOVIEPILOT_UPDATE_PENDING_FILE:-{marker}" in launcher_script
    assert "/config/temp/__update_pending__" not in update_script
    assert "/config/temp/__update_pending__" not in launcher_script


def test_update_script_keeps_new_host_entrypoint_during_runtime_migration(
    tmp_path: Path,
) -> None:
    """
    Docker 更新脚本迁移旧插件时不得覆盖新归档中的宿主入口。
    """
    app_dir = tmp_path / "current"
    temp_dir = tmp_path / "temp"
    stage_app = temp_dir / "App"
    venv_dir = tmp_path / "venv"
    current_plugins = app_dir / "app" / "plugins"
    stage_plugins = stage_app / "app" / "plugins"
    current_plugins.mkdir(parents=True)
    stage_plugins.mkdir(parents=True)
    (current_plugins / "__init__.py").write_text("old host\n", encoding="utf-8")
    (current_plugins / "demoplugin" / "dist").mkdir(parents=True)
    (current_plugins / "demoplugin" / "__init__.py").write_text(
        "plugin\n", encoding="utf-8"
    )
    (stage_plugins / "__init__.py").write_text("new host\n", encoding="utf-8")
    (stage_plugins / "stale").write_text("stale\n", encoding="utf-8")
    for name, content in (
        ("version.py", "APP_VERSION = 'v3.1.0'\n"),
        ("pyproject.toml", "[project]\n"),
        ("uv.lock", "version = 1\n"),
    ):
        (stage_app / name).parent.mkdir(parents=True, exist_ok=True)
        (stage_app / name).write_text(content, encoding="utf-8")
    (temp_dir / "dist").mkdir(parents=True)
    (temp_dir / "dist" / "index.html").write_text("ok\n", encoding="utf-8")
    python_bin = venv_dir / "bin" / "python3"
    python_bin.parent.mkdir(parents=True)
    python_bin.write_text("#!/bin/sh\nprintf '%s\\n' sites.cpython-314-aarch64-linux-musl.so\n", encoding="utf-8")
    python_bin.chmod(0o755)

    script = f"""
set -eu
CONFIG_DIR={shlex.quote(str(tmp_path / 'config'))}
VENV_PATH={shlex.quote(str(venv_dir))}
GITHUB_PROXY=""
source {shlex.quote(str(UPDATER))}
APP_DIR={shlex.quote(str(app_dir))}
TMP_PATH={shlex.quote(str(temp_dir))}
download_staged_resource() {{ echo "$1" >> "$TMP_PATH/requests"; }}
stage_runtime_payload
grep -q '/sites.cpython-314-aarch64-linux-musl.so$' "$TMP_PATH/requests"
test "$(cat {shlex.quote(str(stage_plugins / '__init__.py'))})" = "new host"
test -f {shlex.quote(str(stage_plugins / 'demoplugin' / '__init__.py'))}
test ! -e {shlex.quote(str(stage_plugins / 'stale'))}
"""

    subprocess.run(["bash", "-c", script], check=True)


def test_release_pins_and_records_external_payload_identities() -> None:
    """
    资源固定提交，前端同时检查标签、摘要和提交；用户插件不进入镜像。
    """
    workflow = _read(RELEASE_WORKFLOW)
    for marker in ("source-revision", "frontend-version", "frontend-digest", "frontend-revision",
                   "resources-revision", "plugin-market-wiki-revision", "lock-digest", "edition"):
        assert f"org.moviepilot.{marker}=" in workflow
    assert "MOVIEPILOT_FRONTEND_SHA256=${{ steps.payloads.outputs.frontend_sha256 }}" in workflow
    assert "MOVIEPILOT_FRONTEND_REVISION=${{ steps.payloads.outputs.frontend_revision }}" in workflow
    assert "ref: ${{ steps.payloads.outputs.resources_revision }}" in workflow
    assert "MoviePilot-Plugins" not in workflow and "models.dev" not in workflow
    assert "git ls-remote https://github.com/jxxghp/MoviePilot-Resources.git" in workflow
    assert 'frontend_tag="lite-${FRONTEND_VERSION}"' in workflow
    assert "^sha256:[0-9a-f]{64}$" in workflow
    assert "^[0-9a-f]{40}$" in workflow
    assert "SOURCE_COMMIT=$(git rev-parse HEAD)" in workflow
    assert "org.moviepilot.source-revision=${{ env.SOURCE_COMMIT }}" in workflow
    assert "org.moviepilot.release-snapshot-revision=${{ steps.release_snapshot.outputs.release_commit }}" in workflow


def test_frontend_input_is_independent_of_local_untracked_files() -> None:
    """
    只接受独立构建上下文的 Lite 包，源码目录的旧 dist 不能覆盖已校验的发布包。
    """
    dockerfile = _read(DOCKERFILE)
    assert "COPY --from=lite_frontend /dist-lite.zip" in dockerfile
    assert "COPY frontend-dist/" not in dockerfile
    assert dockerfile.index("sha256sum -c -") < dockerfile.index("python -m zipfile -e")
    for marker in ("edition.txt", "version.txt", "revision.txt"):
        assert f"dist/{marker}" in dockerfile
