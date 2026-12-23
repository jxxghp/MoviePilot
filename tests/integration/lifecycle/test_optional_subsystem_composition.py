"""
可选子系统按配置装配的合同测试。

Redis 缓存只在启动时选用 Redis 后由缓存组合根接入；
Lite 在源码、配置和 HTTP 路由层面完整移除智能体及其依赖入口。
"""

from __future__ import annotations

import json
import subprocess
import sys
from unittest.mock import patch

from app.runtime import cache as runtime_cache
from app.runtime.config import settings
from app.startup.composition import cache as cache_composition


def _run_isolated(script: str) -> dict:
    """
    在全新解释器中执行导入探针，先装测试站点垫片并隔离配置目录。
    """
    prelude = (
        "from app.testing.bootstrap import ensure_sites_stub, isolate_config_dir\n"
        "isolate_config_dir()\n"
        "ensure_sites_stub()\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", prelude + script],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_file_cache_startup_does_not_load_redis_or_langchain() -> None:
    """
    文件缓存实例导入宿主应用并完成缓存装配后，不加载 redis 与 langchain_core。
    """
    result = _run_isolated(
        """
import json
import sys

import app.factory
from app.startup.composition.cache import get_cache_composition

forbidden = ("redis", "app.adapters.cache.redis", "langchain_core", "app.agent.memory")
loaded = sorted(
    name
    for name in sys.modules
    if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden)
)
print(json.dumps({"loaded": loaded, "redis_enabled": get_cache_composition().redis_enabled}))
"""
    )

    assert result == {"loaded": [], "redis_enabled": False}


def test_redis_cache_composition_registers_owners_and_backends(
    compose_cache_backend,
) -> None:
    """
    启动时选用 Redis 才接入 Redis 后端与连接 owner，探测不访问真实服务。
    """
    from app.adapters.cache.redis import AsyncRedisHelper, RedisBackend, RedisHelper

    # 已有单例可能保留实例级方法，直接隔离实际 owner，并由上下文恢复其原始属性。
    with patch.object(RedisHelper(), "_connect", return_value=None) as connect:
        compose_cache_backend("redis")
        composition = cache_composition.get_cache_composition()

        assert composition.redis_enabled is True
        assert composition.redis_owners == (RedisHelper, AsyncRedisHelper)
        assert isinstance(runtime_cache.FileCache(), RedisBackend)
        assert runtime_cache.probe_redis_cache() is True
        connect.assert_called_once_with()


def test_redis_setting_after_local_startup_waits_for_restart(
    compose_cache_backend,
) -> None:
    """
    启动时未接入 Redis，运行中改成 redis 继续使用本地缓存且不探测连接。
    """
    compose_cache_backend("cachetools")

    settings.CACHE_BACKEND_TYPE = "redis"

    assert cache_composition.get_cache_composition().redis_owners == ()
    assert not runtime_cache.FileCache().is_redis()
    assert runtime_cache.probe_redis_cache() is None


def test_redis_module_reports_restart_when_redis_not_composed(
    compose_cache_backend,
) -> None:
    """
    Redis 模块健康检查不代为建连，未接入时提示重启生效。
    """
    from app.modules.redis import RedisModule

    compose_cache_backend("cachetools")
    settings.CACHE_BACKEND_TYPE = "redis"

    assert RedisModule().test() == (False, "缓存类型已改为Redis，重启后生效")


def test_legacy_redis_backend_paths_stay_compatible() -> None:
    """
    Redis 后端的旧导入路径惰性解析到同一个对象。
    """
    result = _run_isolated(
        """
import json

import app.schemas
import app.sdk.cache
from app.adapters.cache.backends import RedisBackend as backends_redis
from app.adapters.cache.redis import RedisBackend

print(json.dumps({
    "sdk": app.sdk.cache.RedisBackend is RedisBackend,
    "backends": backends_redis is RedisBackend,
}))
"""
    )

    assert result == {
        "sdk": True,
        "backends": True,
    }


def test_lite_does_not_register_retired_apis_or_configuration() -> None:
    """
    Lite 宿主不能通过 REST、协议兼容接口或配置重新开启已经退役的智能体。
    """
    result = _run_isolated(
        """
import json
from app.factory import app
from app.startup.initializers.routers import init_routers
from app.runtime.config import Settings
from app.schemas.types import SystemConfigKey, NotificationChannel, MessageType

init_routers(app)
retired = ("/api/v1/llm", "/api/v1/agent", "/api/v1/message/agent", "/api/v1/mcp", "/api/v1/openai", "/api/v1/anthropic", "/mcp")
from app.api.routers import API_V1_ROUTER_SPECS
registered = {f"/api/v1{spec.prefix}{route.path}" for spec in API_V1_ROUTER_SPECS
              for route in spec.router.routes if hasattr(route, "path")}
registered.update(route.path for route in app.routes if hasattr(route, "path"))
assert {"/api/v1/dashboard/schedule2", "/api/v1/github/community"} <= registered
assert "COMMUNITY_MEDALS_ENABLE" in Settings.model_fields
assert "/api/v1/plugin/runtime/{plugin_id}/data" in registered
paths = sorted(path for path in registered if any(
    path == prefix or path.startswith(prefix + "/") for prefix in retired
))
fields = sorted(name for name in Settings.model_fields if name.startswith(("AI_AGENT_", "APP_AGENT_", "AI_RECOMMEND", "LLM_", "MCP_")))
keys = sorted(item.name for item in SystemConfigKey if item.name.lower().startswith(("aiagent", "agent", "llm", "mcp")))
print(json.dumps({"paths": paths, "fields": fields, "keys": keys,
                  "web_agent": hasattr(NotificationChannel, "WebAgent"), "agent_message": hasattr(MessageType, "Agent")}))
"""
    )
    assert result == {"paths": [], "fields": [], "keys": [], "web_agent": False, "agent_message": False}
