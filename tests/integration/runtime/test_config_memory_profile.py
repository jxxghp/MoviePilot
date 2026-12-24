"""受限容器下的系统内存配置策略测试。"""

from __future__ import annotations

from app.runtime import config as runtime_config
from app.runtime.config import Settings


def _reset_memory_mode_cache() -> None:
    """清理内存上限探测缓存，避免测试之间共享宿主环境。"""
    runtime_config._cgroup_memory_limit_bytes.cache_clear()
    runtime_config._allow_big_memory_mode.cache_clear()


def test_big_memory_mode_falls_back_to_standard_profile_in_small_cgroup(monkeypatch):
    """小于四 GiB 的 cgroup 即使显式开启大内存模式也使用标准资源额度。"""
    _reset_memory_mode_cache()
    monkeypatch.setattr(runtime_config, "_cgroup_memory_limit_bytes", lambda: 2 * 1024**3)
    runtime_config._allow_big_memory_mode.cache_clear()

    config = Settings(_env_file=None, BIG_MEMORY_MODE=True)

    assert config.CONF.torrents == 100
    assert config.CONF.threadpool == 50


def test_big_memory_mode_is_preserved_without_a_small_limit(monkeypatch):
    """没有小内存上限时保留部署者显式开启的大内存配置。"""
    _reset_memory_mode_cache()
    monkeypatch.setattr(runtime_config, "_cgroup_memory_limit_bytes", lambda: 8 * 1024**3)
    runtime_config._allow_big_memory_mode.cache_clear()

    config = Settings(_env_file=None, BIG_MEMORY_MODE=True)

    assert config.CONF.torrents == 200
    assert config.CONF.threadpool == 100


def test_standard_memory_mode_remains_standard_without_cgroup_probe(monkeypatch):
    """未开启大内存模式时不依赖 cgroup 探测结果。"""
    _reset_memory_mode_cache()
    monkeypatch.setattr(runtime_config, "_cgroup_memory_limit_bytes", lambda: None)
    runtime_config._allow_big_memory_mode.cache_clear()

    config = Settings(_env_file=None, BIG_MEMORY_MODE=False)

    assert config.CONF.torrents == 100
    assert config.CONF.threadpool == 50


def test_memory_probe_falls_back_to_visible_physical_memory(monkeypatch):
    """运行时未提供 cgroup 上限时使用虚拟机可见物理内存。"""
    monkeypatch.setattr(runtime_config, "_CGROUP_MEMORY_LIMIT_PATHS", ())
    values = {"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": 512 * 1024}
    monkeypatch.setattr(runtime_config.os, "sysconf", lambda key: values[key], raising=False)
    _reset_memory_mode_cache()

    assert runtime_config._cgroup_memory_limit_bytes() == 2 * 1024**3


def test_memory_probe_returns_none_without_sysconf(monkeypatch):
    """Windows 等无 os.sysconf 的平台按没有 cgroup 上限处理。"""
    monkeypatch.setattr(runtime_config, "_CGROUP_MEMORY_LIMIT_PATHS", ())
    monkeypatch.delattr(runtime_config.os, "sysconf", raising=False)
    _reset_memory_mode_cache()

    assert runtime_config._cgroup_memory_limit_bytes() is None
