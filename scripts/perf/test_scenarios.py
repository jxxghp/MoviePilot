"""
PERF Docker 测量工具场景协议的无需 Docker 的替身测试。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

PERF_DIR = Path(__file__).resolve().parent


def load_module(name: str, path: Path):
    """
    从脚本路径加载模块，避免要求 scripts 变成运行时 Python 包。
    """
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_default_cli_and_paths_keep_idle_contract(tmp_path: Path) -> None:
    """
    未指定场景时保持既有空载命令和资源路径。
    """
    harness = load_module("moviepilot_perf_cli", PERF_DIR / "moviepilot_docker_ab.py")
    args = harness.build_parser().parse_args(
        [
            "--campaign",
            "fake",
            "--output-dir",
            str(tmp_path),
            "sample",
            "--variant",
            "after",
            "--index",
            "1",
        ]
    )

    assert harness.sample_volume_name(args, "after", 1) == "mpperf-fake-after-1-config"
    assert harness.sample_result_directory(args, "after", 1) == (
        tmp_path / "fake" / "samples" / "after-1"
    )
