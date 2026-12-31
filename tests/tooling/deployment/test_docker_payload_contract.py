"""
Docker 构建输入和镜像载荷分层合同。
"""

import base64
import csv
import ctypes
import hashlib
import runpy
import shlex
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE = ROOT / "docker" / "Dockerfile"
UPDATER = ROOT / "docker" / "update.sh"
RELEASE_WORKFLOW = ROOT / ".github" / "workflows" / "build-v3.yml"
BETA_WORKFLOW = ROOT / ".github" / "workflows" / "beta.yml"


def _read(path: Path) -> str:
    """
    读取构建合同文件。

    :param path: 构建输入的路径
    :return: 文件的 UTF-8 文本
    """
    return path.read_text(encoding="utf-8")


def test_build_context_excludes_runtime_state_and_keeps_release_inputs() -> None:
    """
    本地运行数据不得进入构建上下文，发布所需入口必须保留。
    """
    dockerignore = _read(ROOT / ".dockerignore")

    for pattern in (
        ".venv/",
        ".venv-*/",
        ".worktrees/",
        ".codex-worktrees/",
        ".verify_tmp/",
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
        "app/config/",
        "app/plugins/**",
        "app/application/site/*.bin",
    ):
        assert pattern in dockerignore

    assert "!config/category.yaml" in dockerignore
    assert "!app/plugins/__init__.py" in dockerignore
    assert "frontend-dist" not in dockerignore


def test_runtime_keeps_cron_vips_and_both_git_paths() -> None:
    """
    保留证书续期和缩略图命令，Git 命令仅在内容和属性匹配时才允许合并。
    """
    packages = _read(DOCKERFILE).split("FROM base AS prepare_package", 1)[1].split("\nFROM ", 1)[0]
    assert "systemd-standalone-sysusers" in packages
    assert "cron" in shlex.split(packages.replace("\\\n", " "))
    assert "libvips-tools" in shlex.split(packages.replace("\\\n", " "))
    assert "&& vips --version" in packages
    assert 'dst="/usr/lib/git-core/$tool"' in packages
    link = packages.index('ln -f "$src" "$dst"')
    assert packages.index('cmp -s "$src" "$dst"') < link
    assert packages.index("stat -c") < link


def test_docker_separates_symbols_before_verifying_each_runtime() -> None:
    """
    两种 ABI 都要校验处理后的二进制，符号和原始安装清单只通过独立目标导出。
    """
    dockerfile = _read(DOCKERFILE)
    common = dockerfile.split("FROM base AS prepare_venv_common", 1)[1].split("\nFROM ", 1)[0]
    assert "PYTHONDONTWRITEBYTECODE=1" in common
    assert "PYTHONDONTWRITEBYTECODE" not in dockerfile.split("FROM prepare_browser_deps AS final", 1)[1]
    for variant in ("standard", "free-threaded"):
        stage = dockerfile.split(f" AS verify_venv_{variant}\n", 1)[1].split("\nFROM ", 1)[0]
        assert stage.index("-B /tmp/split_debug.py") < stage.index("moviepilot-runtime-dependencies.py --full")
    assert "FROM scratch AS python_debug" in dockerfile
    assert "COPY --from=prepare_venv /python-debug/ /" in dockerfile
    assert "/python-debug" not in dockerfile.split("FROM prepare_browser_deps AS final", 1)[1]


def test_split_debug_preserves_native_exports_cache_and_record(tmp_path: Path) -> None:
    """
    真实编译小型 ELF，验证函数可调用、原始硬链接未变且只更新白名单内当前 ABI 的记录。

    :param tmp_path: 测试独占的临时目录
    """
    if sys.platform != "linux" or not all(shutil.which(tool) for tool in ("cc", "objcopy", "readelf")):
        pytest.skip("需要 Linux 原生编译器和 binutils")
    site = tmp_path / "site"
    symbols = tmp_path / "symbols"
    record = site / "asyncpg-1.dist-info" / "RECORD"
    record.parent.mkdir(parents=True)
    extension = site / ("probe" + sysconfig.get_config_var("EXT_SUFFIX"))
    subprocess.run(
        ["cc", "-shared", "-fPIC", "-g", "-x", "c", "-", "-o", extension],
        input=b"int probe(void) { return 42; }",
        check=True,
    )
    original = extension.read_bytes()
    cache = tmp_path / extension.name
    cache.hardlink_to(extension)
    library = site / "other.so"
    library.hardlink_to(extension)
    previous = f"{extension.name},,\nother.so,,\n../{cache.name},,\n"
    record.write_text(previous, encoding="utf-8")
    split_debug = runpy.run_path(str(ROOT / "docker/split_debug.py"))["split_debug"]
    split_debug(site, symbols)

    assert ctypes.CDLL(str(extension)).probe() == 42
    assert cache.read_bytes() == library.read_bytes() == original
    assert extension.stat().st_size < len(original)
    assert (symbols / f"{extension.name}.debug").is_file()
    assert (symbols / "asyncpg-1.dist-info.RECORD").read_text(encoding="utf-8") == previous
    digest = base64.urlsafe_b64encode(hashlib.sha256(extension.read_bytes()).digest()).decode().rstrip("=")
    rows = list(csv.reader(record.read_text(encoding="utf-8").splitlines()))
    assert rows == [
        [extension.name, f"sha256={digest}", str(extension.stat().st_size)],
        [library.name, "", ""],
        [f"../{cache.name}", "", ""],
    ]


def test_dockerfile_assigns_each_payload_to_an_independent_stage() -> None:
    """
    高频载荷必须由独立 stage 生成，并在 final 中分别写入目标目录。
    """
    dockerfile = _read(DOCKERFILE)

    for stage in (
        "prepare_backend",
        "prepare_frontend",
        "prepare_plugins",
        "prepare_resources",
        "prepare_control",
    ):
        assert f" AS {stage}" in dockerfile

    final_start = dockerfile.index("FROM prepare_browser_deps AS final")
    final = dockerfile[final_start:]
    copies = (
        "COPY --link --from=prepare_frontend /public /public",
        "COPY --link --from=prepare_plugins /plugins /app/app/plugins",
        "COPY --link --from=prepare_resources /resources /app/app/application/site",
        "COPY --link --from=prepare_backend /app /app",
    )
    positions = [final.index(copy) for copy in copies]

    assert positions == sorted(positions)
    for copy in copies:
        assert final.count(copy) == 1
    assert "COPY --link --from=prepare_control /bundle/rootfs/ /" in final
    assert final.count("--from=prepare_control ") == 1
    assert "COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/" in final
    assert final.count("COPY --from=ffmpeg ") == 1
    assert "RUN rm -rf /app/frontend-dist" in dockerfile

    plugin_stage_start = dockerfile.index("FROM prepare_payload AS prepare_plugins")
    plugin_stage_end = dockerfile.index("# 准备站点资源", plugin_stage_start)
    plugin_stage = dockerfile[plugin_stage_start:plugin_stage_end]
    assert 'cp -a "${plugin_root}/plugins.v3/." /plugins/' in plugin_stage
    assert "plugins.v2" not in plugin_stage
    assert '"${plugin_root}/package.json"' not in plugin_stage


@pytest.mark.parametrize("target,kept", [("arm64", "arm64"), ("amd64", "x64"), ("unknown", None)])
def test_lunatv_archive_selection_preserves_offline_installation(tmp_path: Path, target: str, kept: str | None) -> None:
    """
    运行真实筛选命令，架构未知或缺少同版本本机包时应保留原文件。

    :param tmp_path: 模拟内置插件目录
    :param target: BuildKit 目标架构
    :param kept: 应留下的架构，未知架构保留全部
    """
    stage = _read(DOCKERFILE).split("FROM prepare_payload AS prepare_plugins", 1)[1].split("\nFROM ", 1)[0]
    assert "ARG TARGETARCH" in stage
    command = stage.rsplit("\nRUN ", 1)[1].split("\n\n", 1)[0]
    directory = tmp_path / "lunatvsource/vendor/n_m3u8dl_re"
    directory.mkdir(parents=True)
    archives = {arch: f"N_m3u8DL-RE_v1_linux-{arch}_date.tar.gz" for arch in ("x64", "arm64")}
    other = {"LICENSE", "README.md", "N_m3u8DL-RE_v2_linux-arm64_date.tar.gz", "unrelated_linux-x64_date.tar.gz"}
    for name in other.union(archives.values()):
        (directory / name).write_text(name, encoding="utf-8")

    subprocess.run(["sh", "-c", f"TARGETARCH={target}\n" + command.replace("/plugins/", "./")], cwd=tmp_path, check=True)

    expected = other.union(archives.values()) if kept is None else other.union({archives[kept]})
    assert {path.name: _read(path) for path in directory.iterdir()} == {name: name for name in expected}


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
    python_bin.write_text("#!/bin/sh\nprintf '%s\\n' cpython-314\n", encoding="utf-8")
    python_bin.chmod(0o755)

    script = f"""
set -eu
CONFIG_DIR={shlex.quote(str(tmp_path / 'config'))}
VENV_PATH={shlex.quote(str(venv_dir))}
GITHUB_PROXY=""
source {shlex.quote(str(UPDATER))}
APP_DIR={shlex.quote(str(app_dir))}
TMP_PATH={shlex.quote(str(temp_dir))}
download_staged_resource() {{ return 0; }}
stage_runtime_payload
test "$(cat {shlex.quote(str(stage_plugins / '__init__.py'))})" = "new host"
test -f {shlex.quote(str(stage_plugins / 'demoplugin' / '__init__.py'))}
test ! -e {shlex.quote(str(stage_plugins / 'stale'))}
"""

    subprocess.run(["bash", "-c", script], check=True)


def test_release_workflows_pin_and_record_external_payload_identities() -> None:
    """
    正式与 Beta 构建都必须以真实制品身份驱动缓存并写入镜像标签。
    """
    for workflow_path in (RELEASE_WORKFLOW, BETA_WORKFLOW):
        workflow = _read(workflow_path)

        for build_arg in (
            "MOVIEPILOT_FRONTEND_VERSION=",
            "MOVIEPILOT_FRONTEND_SHA256=",
            "MOVIEPILOT_PLUGINS_REF=",
            "MOVIEPILOT_RESOURCES_REF=",
        ):
            assert build_arg in workflow

        for label in (
            "org.moviepilot.source-revision=",
            "org.moviepilot.frontend-version=",
            "org.moviepilot.frontend-digest=",
            "org.moviepilot.plugins-revision=",
            "org.moviepilot.resources-revision=",
            "org.moviepilot.plugin-market-wiki-revision=",
            "org.moviepilot.models-catalog-digest=",
        ):
            assert label in workflow

        assert "git ls-remote https://github.com/jxxghp/MoviePilot-Plugins.git" in workflow
        assert "git ls-remote https://github.com/jxxghp/MoviePilot-Resources.git" in workflow
        assert "sha256:*) frontend_sha256=" in workflow
        assert "^[0-9a-f]{40}$" in workflow
        assert "^[0-9a-f]{64}$" in workflow


def test_same_version_rebuild_identity_is_not_derived_from_image_tag() -> None:
    """
    重复发布同一版本时，缓存身份必须来自源码和制品而不是镜像 Tag。
    """
    release_workflow = _read(RELEASE_WORKFLOW)

    assert "SOURCE_COMMIT=$(git rev-parse HEAD)" in release_workflow
    assert "org.moviepilot.source-revision=${{ env.SOURCE_COMMIT }}" in release_workflow
    assert (
        "org.moviepilot.release-snapshot-revision="
        "${{ steps.release_snapshot.outputs.release_commit }}" in release_workflow
    )
    assert "type=raw,value=${{ env.app_version }}" in release_workflow
    assert "MOVIEPILOT_PLUGINS_REF=${{ steps.payloads.outputs.plugins_revision }}" in release_workflow
    assert "MOVIEPILOT_RESOURCES_REF=${{ steps.payloads.outputs.resources_revision }}" in release_workflow


def test_custom_frontend_directory_is_stable_but_artifacts_remain_untracked() -> None:
    """
    干净 checkout 可直接构建，自定义前端产物仍保持本地状态。
    """
    gitignore = _read(ROOT / ".gitignore")
    dockerfile = _read(DOCKERFILE)

    assert (ROOT / "frontend-dist" / ".gitkeep").is_file()
    assert "frontend-dist/*" in gitignore
    assert "!frontend-dist/.gitkeep" in gitignore
    assert ".artifacts/" in gitignore
    assert "COPY frontend-dist/ /tmp/frontend-dist/" in dockerfile
    assert "! -name '.gitkeep'" in dockerfile
