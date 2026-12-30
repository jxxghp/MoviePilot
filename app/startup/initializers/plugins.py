"""
加载插件并协调安装、启停与兼容入口。
"""

import asyncio
import hashlib
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, TypeVar, cast

import sqlalchemy as sa
from pydantic import ValidationError

from app.adapters.external.market import (
    LOCAL_REPO_PREFIX,
    configure_installed_plugins_provider,
    configure_plugin_install_gateway,
    configure_plugin_runtime_owners,
    reset_plugin_runtime_owners,
)
from app.adapters.external.plugin.client import (
    VERSION_BACKWARD_COMPATIBLE_FLAGS,
    PluginMarketClient,
    split_plugin_market_repo_urls,
)
from app.adapters.external.server import MoviePilotServerHelper
from app.adapters.system.host import SystemUtils
from app.adapters.system.plugin.manifest import dependency_manifest_status
from app.application.commands import init_commands
from app.application.configuration import (
    get_api_runtime_config_snapshot,
    get_configured_system_config,
)
from app.application.plugin.catalog import (
    PluginCatalogQuery,
    PluginCatalogService,
    configure_plugin_catalog_query,
    reset_plugin_catalog_query,
)
from app.application.plugin.data import DeletePluginDataCommand
from app.application.plugin.gateway import (
    PluginInstallGateway,
    configure_plugin_install_service,
)
from app.application.plugin.identity import (
    PluginPayloadSourceType,
    TrustedPluginSourceType,
    normalize_physical_plugin_id,
)
from app.application.plugin.install import (
    PluginInstallCommand,
    PluginPackageTransactionPort,
)
from app.application.plugin.inventory import PluginCandidateInventoryReader
from app.application.plugin.lifecycle import PluginStartupLease
from app.application.plugin.market import PluginMarketPager
from app.application.plugin.migration import (
    PluginIdentityMigrationService,
    configure_plugin_identity_migration,
    get_plugin_identity_migration,
)
from app.application.plugin.rating import (
    PluginRatingService,
    configure_plugin_rating_service,
    reset_plugin_rating_service,
)
from app.application.plugin.recovery import (
    PluginInstallationRecoveryService,
    PluginRecoveryPackagePort,
    configure_plugin_installation_recovery,
)
from app.application.plugin.release import (
    PluginReleaseService,
    configure_plugin_release_service,
    reset_plugin_release_service,
)
from app.application.plugin.routes import register_plugin_api
from app.application.plugin.runtime import (
    PluginRuntime as PluginRuntimePort,
)
from app.application.plugin.runtime import (
    configure_plugin_runtime,
    get_plugin_manager,
)
from app.application.plugin.source import CandidateInventory
from app.application.plugin.storage import storage_event_scope
from app.application.plugin.transaction import (
    PluginPersistenceService,
    get_plugin_persistence,
)
from app.application.scheduling import update_plugin_job
from app.application.site.sites import SitesHelper  # pylint: disable=import-error,no-name-in-module
from app.db.adapters.pluginidentity import TransactionalPluginIdentityStore
from app.db.adapters.pluginmarket import PluginMarketStore
from app.db.models.plugininstance import PluginInstance as PluginInstanceRecord
from app.db.oper.plugindata import PluginDataOper
from app.db.oper.plugininstance import PluginInstanceOper
from app.db.oper.pluginmarket import PluginMarketOper
from app.db.plugin.registry import (
    destroy_database,
    ensure_database,
    release_database,
)
from app.db.session import SessionFactory
from app.db.uow import SqlAlchemyUnitOfWork
from app.foundation.environment import is_free_threaded_runtime
from app.foundation.version import compare_version
from app.runtime.cache import async_fresh
from app.runtime.compat.diagnostics import (
    configure_legacy_import_diagnostics,
    scan_plugin_legacy_imports,
)
from app.runtime.compat.imports import (
    detect_plugins_package_root_shadowing,
    restore_plugins_package_root,
)
from app.runtime.compat.resources import scan_plugin_resource_imports
from app.runtime.execution import run_in_threadpool_to_completion
from app.runtime.extensions.plugin.database import (
    PluginDatabase,
    configure_plugin_database,
    get_plugin_database,
)
from app.runtime.extensions.plugin.dependency import PluginDependencyInstallResult
from app.runtime.extensions.plugin.manager import (
    PluginManager,
    configure_plugin_catalog_factory,
    configure_plugin_legacy_import_services,
    configure_plugin_resource_import_preparer,
    configure_plugin_route_refresher,
    configure_plugin_runtime_factory,
    configure_site_auth_level_provider,
)
from app.runtime.extensions.plugin.runtime import (
    PluginRuntime,
    PluginRuntimeEnvironment,
    PluginRuntimeHost,
    build_plugin_runtime,
)
from app.runtime.extensions.plugin.storage import (
    LogLevelOverride,
    PluginInstanceDirectory,
    PluginStorage,
    configure_plugin_instance_directory,
    configure_plugin_storage,
    get_plugin_instance_directory,
    get_plugin_storage,
)
from app.runtime.extensions.plugin.system import (
    PluginSystemServices,
    configure_plugin_system,
    get_plugin_system,
)
from app.runtime.log import logger, normalize_log_expiry, set_plugin_instance_log_level
from app.runtime.loop import main_loop_registry
from app.runtime.resources import acquire_managed_resource
from app.runtime.settings import get_runtime_setting
from app.runtime.version import get_app_version
from app.schemas.exception import PluginMutationRejectedError
from app.schemas.plugin import PluginInstance, PluginRuntimeStatus
from app.schemas.types import SystemConfigKey
from app.startup.composition.plugin import (
    compose_plugin_market,
    get_composed_plugin_market_client,
    reset_plugin_market_composition,
)


def _read_plugin_config(instance_id: str) -> Any:
    """
    从实例行读取该实例的业务参数。
    """
    return PluginInstanceOper().get_config_data(instance_id)


def _write_plugin_config(instance_id: str, config: Any) -> Any:
    """
    把业务参数写进该实例行；没有实例行时按本体建出。

    分身的实例行由分身服务先行建出，这里建不出分身；能落到建行分支的只有本体
    自身，源插件因而就是它自己。
    """
    return PluginInstanceOper().save_config_data(
        instance_id=instance_id,
        source_plugin_id=instance_id,
        config_data=config,
    )


async def _async_write_plugin_config(instance_id: str, config: Any) -> Any:
    """
    异步把业务参数写进该实例行，建行规则与同步写入一致。
    """
    return await PluginInstanceOper().async_save_config_data(
        instance_id=instance_id,
        source_plugin_id=instance_id,
        config_data=config,
    )


def _delete_plugin_config(instance_id: str) -> bool:
    """
    清空该实例的业务参数，保留其身份与展示信息。

    只清业务参数：这一行还承载着实例身份与展示信息，整行删掉会把「删一份配置」
    变成「删掉这个实例」。该行本就不存在时同样报告已删除，删除只承诺事后没有
    这份配置。
    """
    PluginInstanceOper().clear_config_data(instance_id)
    return True


def _delete_plugin_data(plugin_id: str) -> None:
    """
    用独占同步会话执行插件重置的数据删除事务。
    """
    session = SessionFactory()
    try:
        DeletePluginDataCommand(
            repository=PluginDataOper(session),
            unit_of_work=SqlAlchemyUnitOfWork(session),
        ).execute(plugin_id)
    finally:
        session.close()


def _read_plugin_runtime_declaration(plugin_id: str) -> Mapping[str, bool]:
    """
    读取插件安装时随载荷提交的 package 运行时声明，供加载门禁判定代际与变体。

    声明快照是运行目录唯一可离线信任的来源：插件目录里不存在主程序写入的 package
    文件，市场索引又要联网才能取。存量安装可能还没有身份行或声明快照，这里一律回落
    成空映射，保持"未声明即兼容"的历史语义。
    """
    identity = TransactionalPluginIdentityStore(SessionFactory).get(plugin_id)
    declared = identity.declared_metadata if identity else None
    if declared is None:
        return {}
    runtime = declared.to_json().get("runtime")
    return runtime if isinstance(runtime, dict) else {}


def _read_plugin_log_level(instance_id: str) -> LogLevelOverride:
    """
    从实例行读取日志等级覆盖与失效时间。
    """
    session = SessionFactory()
    try:
        record = PluginInstanceRecord.get_by_instance_id(session, instance_id)
        if record is None or not record.log_level:
            return (None, None)
        expires_at = (
            datetime.fromisoformat(record.log_expires_at) if record.log_expires_at else None
        )
        return (record.log_level, expires_at)
    finally:
        session.close()


def _write_plugin_log_level(
    instance_id: str,
    level: str | None,
    expires_at: datetime | None,
) -> None:
    """
    把日志等级覆盖写进该实例行；没有实例行时按本体建出。

    失效时间按 UTC 归一后再转字符串：库里存的是裸 ISO 文本，不带时区的写入会在
    读回时被当成本地时间，同一个覆盖在不同进程时区下表示不同时刻。
    """
    normalized = normalize_log_expiry(expires_at)
    PluginInstanceOper().set_log_level(
        instance_id=instance_id,
        log_level=level,
        log_expires_at=normalized.isoformat() if normalized else None,
    )


def _prime_plugin_instance_log_levels() -> None:
    """
    进程启动时把数据库中已设置的实例日志等级覆盖预热进运行期缓存。

    过期覆盖也照常预热：过期判定统一在读取时惰性执行（见 `app.runtime.log`），
    这里不重复实现一份过期过滤逻辑。单条记录预热失败不得阻断其余记录。
    """
    session = SessionFactory()
    try:
        records = session.execute(
            sa.select(PluginInstanceRecord).where(
                PluginInstanceRecord.log_level.is_not(None)
            )
        ).scalars().all()
        for record in records:
            try:
                expires_at = (
                    datetime.fromisoformat(record.log_expires_at)
                    if record.log_expires_at
                    else None
                )
                set_plugin_instance_log_level(record.instance_id, record.log_level, expires_at)
            except ValueError as error:
                logger.warning(
                    f"预热插件实例 {record.instance_id} 的日志等级覆盖失败：{error}"
                )
    finally:
        session.close()


_invalid_instance_warnings: set[tuple[str, str]] = set()
_invalid_instance_warning_lock = threading.Lock()


def _plugin_instance_from_record(record: PluginInstanceRecord) -> PluginInstance | None:
    """
    把插件实例表的 ORM 行投影为运行时端口使用的 Pydantic 描述。

    只投影描述符各列：业务参数走插件配置读取端口，运行时端口拿到的应当是一份实例
    身份、展示信息与调用目标置位的视图。

    历史版本写入的脏实例行不能阻断整个插件目录的读取；严格模型校验仍保留，只把
    当前行视为不可装载并交给上层跳过。数据库异常不在这里捕获，避免把真正的存储故障
    伪装成单个插件问题。同一对身份在进程内只告警一次，避免插件页的多次目录读取刷屏；
    去重只影响日志，每次仍重新校验，修复后的记录可立即恢复可见。
    """
    try:
        return PluginInstance(
            instance_id=record.instance_id,
            source_plugin_id=record.source_plugin_id,
            plugin_name=record.plugin_name,
            plugin_desc=record.plugin_desc,
            plugin_icon=record.plugin_icon,
            is_default_target=record.is_default_target,
            is_enabled=record.is_enabled,
        )
    except ValidationError as error:
        warning_key = (record.instance_id, record.source_plugin_id)
        with _invalid_instance_warning_lock:
            if warning_key in _invalid_instance_warnings:
                return None
            _invalid_instance_warnings.add(warning_key)
        logger.warning(
            "跳过无效插件实例记录：instance_id=%r, source_plugin_id=%r, error=%s",
            record.instance_id,
            record.source_plugin_id,
            error,
        )
        return None


def _plugin_instances_from_records(
    records: list[PluginInstanceRecord],
) -> list[PluginInstance]:
    """
    逐行投影实例记录，跳过不能通过运行时模型校验的历史行。
    """
    instances: list[PluginInstance] = []
    for record in records:
        instance = _plugin_instance_from_record(record)
        if instance is not None:
            instances.append(instance)
    return instances


def _save_plugin_instance_record(instance: PluginInstance) -> None:
    """
    把运行时实例描述写入插件实例表，以实例 ID 为稳定键做新增或更新。

    默认调用目标置位与启用位随描述一起写：读取口 ``_plugin_instance_from_record`` 会
    把它们投影出来，读改写一轮下来原值原样回去，不存在被顺手抹掉的风险；漏写反而会让
    「改个展示名」这种无关写入把用户选定的调用目标悄悄清掉，或是把新建的实例落成停用
    ——装载判据正是启用位，实例会建出来却永不加载。真正的置位与启停仍走各自的专用
    端口，这里只负责不丢值。

    业务参数与日志等级不在此列：它们由插件自身和日志等级控制面各自写入端口落盘、不进
    运行时描述，原样写回会把用户刚存的配置覆盖成空。
    """
    PluginInstanceOper().save(
        instance_id=instance.instance_id,
        source_plugin_id=instance.source_plugin_id,
        plugin_name=instance.plugin_name,
        plugin_desc=instance.plugin_desc,
        plugin_icon=instance.plugin_icon,
        is_default_target=instance.is_default_target,
        is_enabled=instance.is_enabled,
    )


def _set_plugin_default_target(source_plugin_id: str, instance_id: str) -> bool:
    """
    把某源插件的默认调用目标置为指定实例，清旧与置新在库层同一事务内完成。

    不经实例表的逐行写入端口：那条路径按实例 ID 各写各的行，清旧与置新会落进两个
    事务，中间窗口里两行同时为真，正好撞上「同一源插件至多一个默认目标」的条件
    唯一索引。

    :param source_plugin_id: 源插件 ID
    :param instance_id: 要设为默认调用目标的实例 ID
    :return: 目标行存在并已置位
    """
    return PluginInstanceOper().set_default_target(source_plugin_id, instance_id)


def _clear_plugin_default_target(source_plugin_id: str) -> None:
    """
    清除某源插件的默认调用目标置位。
    """
    PluginInstanceOper().clear_default_target(source_plugin_id)


def _build_plugin_instance_directory() -> PluginInstanceDirectory:
    """
    把插件实例表端口装配到 db 层实现。
    """
    oper = PluginInstanceOper()

    def _get(instance_id: str) -> PluginInstance | None:
        """
        按实例 ID 查询实例并投影为运行时描述。
        """
        record = oper.get(instance_id)
        return _plugin_instance_from_record(record) if record is not None else None

    def _list_all() -> list[PluginInstance]:
        """
        列出全部可用实例描述，历史无效行只影响自身。
        """
        return _plugin_instances_from_records(oper.list_all())

    def _list_by_source(source_plugin_id: str) -> list[PluginInstance]:
        """
        列出指定源插件的可用实例描述，跳过历史无效行。
        """
        return _plugin_instances_from_records(oper.list_by_source(source_plugin_id))

    def _list_enabled() -> list[PluginInstance]:
        """
        列出启用且可投影的实例描述，供启动依赖分类使用。
        """
        return _plugin_instances_from_records(oper.list_enabled())

    return PluginInstanceDirectory(
        get=_get,
        list_all=_list_all,
        list_by_source=_list_by_source,
        save=_save_plugin_instance_record,
        delete=oper.delete,
        purge_invalid_empty_host=PluginInstanceOper().purge_invalid_empty_host,
        list_enabled=_list_enabled,
        set_enabled=lambda instance_id, is_enabled: oper.set_enabled(
            instance_id=instance_id,
            is_enabled=is_enabled,
        ),
    )


def _build_plugin_database() -> PluginDatabase:
    """
    把插件自有数据库端口装配到 db 层的建库、释放与销毁实现。
    """
    return PluginDatabase(
        ensure=ensure_database,
        release=release_database,
        destroy=destroy_database,
    )


def _prepare_legacy_plugin_import(*, plugin_id: str, plugin_dir: Path) -> None:
    """
    在执行旧插件顶层代码前准备其静态导入所需的宿主资源。
    """
    capabilities = scan_plugin_resource_imports(plugin_id, plugin_dir)
    if "host.display" in capabilities:
        from app.adapters.network.browser import configure_browser_queue

        configure_browser_queue()
    for capability_id in capabilities:
        acquire_managed_resource(
            capability_id,
            reason="legacy_plugin_import",
        )


def build_plugin_runtime_graph(host: PluginRuntimeHost) -> PluginRuntime:
    """
    在启动组合根构造插件 Runtime 的完整依赖图。
    """
    return build_plugin_runtime(
        host,
        PluginRuntimeEnvironment(
            plugins_root=Path(get_runtime_setting('ROOT_PATH')) / "app" / "plugins",
            storage=lambda: get_plugin_storage(),
            instance_directory=lambda: get_plugin_instance_directory(),
            system=lambda: get_plugin_system(),
            database=lambda: get_plugin_database(),
            catalog_factory=lambda mapper: _build_plugin_catalog(mapper),
            import_preparer=_prepare_legacy_plugin_import,
            import_scanner=scan_plugin_legacy_imports,
            auth_level=lambda: SitesHelper().auth_level,
            remote_entry=host.get_plugin_remote_entry,
            development=lambda: bool(get_runtime_setting('DEV')),
            logger=logger,
            set_default_target=_set_plugin_default_target,
            clear_default_target=_clear_plugin_default_target,
            runtime_declaration=_read_plugin_runtime_declaration,
            event_scope=storage_event_scope,
        ),
        tool_build_max_attempts=PluginManager.AGENT_TOOLS_BUILD_MAX_ATTEMPTS,
    )


def repair_plugin_package_root() -> list[str]:
    """
    在导入任何插件前修复被旧版本实现遮蔽的插件安装包根。

    UI 内更新由替换前的旧版本执行插件目录迁移，旧版 ``app/plugins/__init__.py``
    会随插件目录进入新版运行目录并遮蔽 SDK 兼容符号，使全部插件导入失败。运行
    目录只读时保留既有硬报错和诊断，不静默跳过。

    :return: 被遮蔽的兼容符号名，包根正常时为空列表
    """
    init_file = (
        Path(get_runtime_setting('ROOT_PATH')) / "app" / "plugins" / "__init__.py"
    )
    shadowed = detect_plugins_package_root_shadowing(init_file)
    if not shadowed:
        return []
    symbols = "、".join(shadowed)
    try:
        backup_file = restore_plugins_package_root(init_file)
    except OSError as error:
        logger.error(
            f"插件包根 {init_file} 自带旧版实现（{symbols}）且无法自动修复：{error}"
        )
        return shadowed
    logger.warning(
        f"插件包根 {init_file} 自带旧版实现（{symbols}），"
        f"已备份为 {backup_file.name} 并恢复为命名空间入口"
    )
    return shadowed


def configure_plugin_runtime_services() -> None:
    """
    在模块对象图构造前修复插件包根，并发布插件 Runtime 工厂和应用层提供器。
    """
    repair_plugin_package_root()
    configure_plugin_catalog_factory(_build_plugin_catalog)
    configure_plugin_runtime_factory(build_plugin_runtime_graph)
    configure_plugin_runtime(
        lambda: cast(PluginRuntimePort, PluginManager()),
        existing_provider=lambda: cast(
            PluginRuntimePort | None,
            PluginManager.get_existing_instance(),
        ),
    )


def configure_plugin_services() -> None:
    """
    在模块持久化端口就绪后装配完整插件应用服务。
    """
    market_composition = compose_plugin_market(
        installed_plugins_provider=lambda: get_configured_system_config().get(
            SystemConfigKey.UserInstalledPlugins
        )
        or [],
        enabled_plugins_provider=lambda: {
            instance.source_plugin_id
            for instance in get_plugin_instance_directory().list_enabled()
        },
    )
    market_transport = market_composition.transport
    market_client = market_composition.client
    package_manager = market_composition.package
    configure_plugin_runtime_owners(
        health=market_composition.health,
        dependency=market_composition.dependency,
    )
    plugin_manager = get_plugin_manager()
    inventory_reader = PluginCandidateInventoryReader(
        market_loader=market_client.get_plugin_index_result,
        async_market_loader=market_client.async_get_plugin_index_result,
        local_candidate_loader=market_client.get_local_candidates,
    )
    persistence = get_plugin_persistence()

    async def refresh_plugin_releases(plugin_id: str, repo_url: str) -> None:
        """
        绕过已有 Release 缓存执行后台刷新。
        """
        async with async_fresh(True):
            await market_transport.async_get_plugin_release_versions(
                plugin_id, repo_url
            )

    configure_plugin_release_service(
        PluginReleaseService(
            # 分身的安装清单与 Release 都登记在源插件名下，查询前必须先归一
            source_plugin_id=plugin_manager.get_plugin_source_id,
            installed_plugins=plugin_manager.get_installed_plugins,
            local_repo_plugins=plugin_manager.get_local_repo_plugins,
            market_plugins=plugin_manager.async_get_plugins_from_market,
            local_version=plugin_manager.get_local_plugin_version,
            identity=persistence.get_identity,
            version_flag=lambda: get_api_runtime_config_snapshot().version_flag,
            compatible_flags=lambda flag: (
                VERSION_BACKWARD_COMPATIBLE_FLAGS.get(flag, []) if flag else []
            ),
            has_release_cache=market_transport.async_has_plugin_release_cache,
            releases=market_transport.async_get_plugin_release_versions,
            refresh_releases=refresh_plugin_releases,
            free_threaded=is_free_threaded_runtime,
        )
    )

    async def market_scope() -> str:
        """
        仓库、权限、兼容环境或已安装来源变化后，禁止从旧范围恢复目录。
        """
        installed = get_configured_system_config().get(SystemConfigKey.UserInstalledPlugins) or []
        identities = await persistence.list_identities(installed)
        # 只读一次已安装清单，避免逐项查版本时重复读取配置和分身目录。
        classes = plugin_manager.plugins
        scope = (
            get_runtime_setting("PLUGIN_MARKET"), get_runtime_setting("PLUGIN_LOCAL_REPO_PATHS"),
            get_runtime_setting("VERSION_FLAG"), get_app_version(), is_free_threaded_runtime(),
            SitesHelper().auth_level, get_runtime_setting("MP_SERVER_HOST"),
            bool(get_runtime_setting("PLUGIN_STATISTIC_SHARE")),
            [(pid, getattr(classes.get(pid), "plugin_version", None)) for pid in installed],
            sorted((item.normalized_plugin_id, item.revision, item.trusted_source_key) for item in identities),
        )
        return hashlib.sha256(repr(scope).encode()).hexdigest()

    configure_plugin_catalog_query(
        PluginCatalogQuery(
            pager=PluginMarketPager(PluginMarketStore(PluginMarketOper()), market_scope),
            installed_plugins=plugin_manager.get_installed_plugins,
            local_plugins=plugin_manager.get_local_plugins,
            local_repo_plugins=plugin_manager.get_local_repo_plugins,
            online_candidates=plugin_manager.async_get_online_plugin_candidates,
            source_candidates=lambda repo_url: plugin_manager.async_get_online_plugin_candidates(repo_url=repo_url),
            process_plugins=plugin_manager.process_plugins_list,
            identities=persistence.list_identities,
            free_threaded=is_free_threaded_runtime,
            readme_url=market_transport.async_get_plugin_readme_url,
        )
    )
    configure_plugin_rating_service(
        PluginRatingService(
            installed_plugins=lambda: get_configured_system_config().get(
                SystemConfigKey.UserInstalledPlugins
            )
            or [],
            statistic=MoviePilotServerHelper.async_get_plugin_statistic,
            ratings=MoviePilotServerHelper.async_get_plugin_ratings,
            rating=MoviePilotServerHelper.async_get_plugin_rating,
            submit=MoviePilotServerHelper.async_submit_plugin_rating,
            cache_scope=lambda: (
                get_runtime_setting("MP_SERVER_HOST"),
                MoviePilotServerHelper.get_user_uid(),
                bool(get_runtime_setting("PLUGIN_STATISTIC_SHARE")),
            ),
        )
    )

    async def load_inventory(force: bool) -> CandidateInventory:
        """
        读取本轮配置市场和本地仓库的完整候选事实。
        """
        return await inventory_reader.async_load(
            split_plugin_market_repo_urls(get_runtime_setting('PLUGIN_MARKET')),
            force=force,
        )

    async def refresh_markets(markets: Sequence[str]) -> None:
        """
        只重读指定市场的索引并替换进程内缓存，供强制更新取到当前版本。

        强制更新单个插件时不能连带将全部配置市场改为强刷，这里按调用方给出的
        限定仓库集合重读，其余市场在随后的完整库存读取里仍是缓存命中。
        """
        await inventory_reader.async_load(tuple(markets), force=True)

    async def reload_plugin_tree(
        plugin_id: str, *, restore_enabled: bool | None = None,
    ) -> PluginRuntimeStatus:
        """
        通过同一受管生命周期线程入口重建实例树或恢复安装前启用状态。

        :param plugin_id: 物理插件标识
        :param restore_enabled: 不为None时恢复冻结启用位；否则重载实例树
        :return: 实例树重载状态；启用位恢复成功时为ACTIVE
        """
        def apply_lifecycle() -> PluginRuntimeStatus:
            """
            在生命周期owner中运行完整同步操作，恢复失败继续向应用端口传播。
            """
            if restore_enabled is not None:
                plugin_manager.restore_plugin_host_enabled(plugin_id, restore_enabled)
                return PluginRuntimeStatus.ACTIVE
            return cast(PluginRuntimeStatus, plugin_manager.reload_plugin_tree(plugin_id))

        return await run_in_threadpool_to_completion(
            apply_lifecycle,
        )

    async def refresh_plugin_registrations(plugin_id: str) -> None:
        """
        刷新源插件及其虚拟实例的调度、命令和路由注册。
        """
        for target_id in plugin_manager.get_plugin_reload_targets(plugin_id):
            await run_in_threadpool_to_completion(
                _register_plugin_runtime,
                target_id,
            )

    async def restore_host_enabled(plugin_id: str, enabled: bool) -> None:
        """
        在线程化owner中恢复本体启用位，并确认原本停用的候选资源已收敛。

        :param plugin_id: 物理插件标识
        :param enabled: journal冻结的安装前启用位
        """
        await reload_plugin_tree(plugin_id, restore_enabled=enabled)

    command = PluginInstallCommand(
        persistence=persistence,
        installed_plugins_reader=lambda: get_configured_system_config().get(
            SystemConfigKey.UserInstalledPlugins
        ) or [],
        loadable_marker=plugin_manager.mark_plugin_loadable,
        host_enabled_reader=plugin_manager.is_plugin_host_enabled,
        host_enabled_restorer=restore_host_enabled,
        plugin_ids_provider=plugin_manager.get_plugin_ids,
        packages=cast(PluginPackageTransactionPort, package_manager),
        install_reporter=lambda plugin_id, repo_url: (
            MoviePilotServerHelper.async_install_plugin_reg(
                plugin_id=plugin_id,
                repo_url=repo_url,
            )
        ),
        target_reloader=reload_plugin_tree,
        rollback_reloader=reload_plugin_tree,
        registration_refresher=refresh_plugin_registrations,
        mutation=plugin_manager.mutation,
        package_write_guard=plugin_manager.suppress_plugin_monitor,
        restart_required_recorder=plugin_manager.mark_plugin_restart_required,
        clock=lambda: datetime.now(timezone.utc),
        transaction_id_factory=lambda: uuid.uuid4().hex,
    )
    gateway = PluginInstallGateway(
        inventory=load_inventory,
        identity=persistence.get_identity,
        candidate_compatibility=lambda candidate: (
            market_transport.check_plugin_install_compatibility(candidate.dto)
        ),
        executor=command,
        clock=lambda: datetime.now(timezone.utc),
        # 分身的安装包只登记在源插件名下，勘察来源候选前必须先归一
        source_plugin_id=plugin_manager.get_plugin_source_id,
        # 强制更新要按市场当前版本安装，只重读该插件出现过的仓库
        market_refresh=refresh_markets,
    )
    configure_plugin_install_service(gateway)
    configure_plugin_installation_recovery(
        PluginInstallationRecoveryService(
            persistence=persistence,
            packages=cast(PluginRecoveryPackagePort, package_manager),
            restore_host_enabled=restore_host_enabled,
        )
    )
    configure_plugin_identity_migration(
        PluginIdentityMigrationService(
            persistence=persistence,
            inventory=load_inventory,
            installed_plugins=lambda: get_configured_system_config().get(
                SystemConfigKey.UserInstalledPlugins
            ) or [],
            is_virtual_instance=lambda plugin_id: (
                plugin_manager.get_plugin_instance(plugin_id) is not None
            ),
            clock=lambda: datetime.now(timezone.utc),
        )
    )

    def install_from_compat_helper(
        plugin_id: str,
        repo_url: str,
        package_version: str | None,
        release_version: str | None,
        force: bool,
    ) -> tuple[bool, str]:
        """
        保留本地来源定位；在线兼容参数不得升级为选源授权。
        """
        local_sync = bool(repo_url and repo_url.startswith(LOCAL_REPO_PREFIX))
        return _run_plugin_install_sync(
            gateway,
            plugin_id=plugin_id,
            repo_url=repo_url if local_sync else "",
            package_version=package_version,
            release_version=release_version,
            force=force,
            local_sync=local_sync,
            explicit_source=local_sync,
        )

    async def async_install_from_compat_helper(
        plugin_id: str,
        repo_url: str,
        package_version: str | None,
        release_version: str | None,
        force: bool,
    ) -> tuple[bool, str]:
        """
        异步保留本地来源定位；在线兼容参数不得升级为选源授权。
        """
        local_sync = bool(repo_url and repo_url.startswith(LOCAL_REPO_PREFIX))
        return await _run_plugin_install_async(
            gateway,
            plugin_id=plugin_id,
            repo_url=repo_url if local_sync else "",
            package_version=package_version,
            release_version=release_version,
            force=force,
            local_sync=local_sync,
            explicit_source=local_sync,
        )

    configure_plugin_install_gateway(
        install=install_from_compat_helper,
        async_install=async_install_from_compat_helper,
    )
    configure_plugin_legacy_import_services(
        diagnostics_configurator=configure_legacy_import_diagnostics,
        import_scanner=scan_plugin_legacy_imports,
    )
    configure_plugin_resource_import_preparer(_prepare_legacy_plugin_import)
    configure_site_auth_level_provider(lambda: SitesHelper().auth_level)
    configure_installed_plugins_provider(
        lambda: get_configured_system_config().get(SystemConfigKey.UserInstalledPlugins) or []
    )
    configure_plugin_route_refresher(register_plugin_api)
    configure_plugin_system(PluginSystemServices(
        market=market_client,
        package=package_manager,
        dependency=market_composition.dependency,
        dependency_manifest_status=dependency_manifest_status,
        compatible_flags=lambda flag: (
            [flag] + VERSION_BACKWARD_COMPATIBLE_FLAGS.get(flag, [])
            if flag else []
        ),
        frozen=SystemUtils.is_frozen,
        install=lambda **kwargs: _run_plugin_install_sync(gateway, **kwargs),
    ))
    configure_plugin_storage(PluginStorage(
        read=lambda key: get_configured_system_config().get(key),
        write=lambda key, value: get_configured_system_config().set(key, value),
        async_write=lambda key, value: get_configured_system_config().async_set(key, value),
        delete=lambda key: get_configured_system_config().delete(key),
        read_config=_read_plugin_config,
        write_config=_write_plugin_config,
        async_write_config=_async_write_plugin_config,
        delete_config=_delete_plugin_config,
        delete_data=_delete_plugin_data,
        read_log_level=_read_plugin_log_level,
        write_log_level=_write_plugin_log_level,
    ))
    configure_plugin_database(_build_plugin_database())
    configure_plugin_instance_directory(_build_plugin_instance_directory())
    _prime_plugin_instance_log_levels()


def _register_plugin_runtime(plugin_id: str) -> None:
    """
    重建一个插件的定时任务、命令和动态路由注册。
    """
    update_plugin_job(plugin_id)
    init_commands(plugin_id)
    register_plugin_api(plugin_id)


async def _collect_online_restore_plugins(
    persistence: PluginPersistenceService,
    installed_plugins: list[str],
) -> set[str]:
    """
    找出当前载荷为本地且仍保留可信在线来源的物理插件。
    """
    restore_plugins: set[str] = set()
    seen: set[str] = set()
    for plugin_id in installed_plugins:
        try:
            normalized_id = normalize_physical_plugin_id(plugin_id)
        except ValueError:
            continue
        if normalized_id in seen:
            continue
        seen.add(normalized_id)
        identity = await persistence.get_identity(normalized_id)
        if (
            identity is not None
            and identity.trusted_source_type is not TrustedPluginSourceType.UNKNOWN
            and identity.payload_source_type is PluginPayloadSourceType.LOCAL
        ):
            restore_plugins.add(normalized_id)
    return restore_plugins


async def _run_plugin_install_async(
    gateway: PluginInstallGateway,
    *,
    plugin_id: str,
    repo_url: str,
    package_version: str | None,
    release_version: str | None,
    force: bool,
    local_sync: bool,
    explicit_source: bool,
    startup_token: PluginStartupLease | None = None,
) -> tuple[bool, str]:
    """
    把公开异步兼容入口转为统一 Gateway 结果。
    """
    try:
        result = await gateway.install(
            plugin_id=plugin_id,
            repo_url=repo_url or None,
            package_version=package_version,
            release_version=release_version,
            force=force,
            explicit_source=explicit_source,
            startup_token=startup_token,
            local_sync=local_sync,
        )
        return result.success, result.message
    except Exception as error:  # noqa: BLE001 - 公开兼容入口以结果表达失败
        logger.error("插件 %s 异步安装失败：%s", plugin_id, error)
        return False, str(error)


def _run_plugin_install_sync(
    gateway: PluginInstallGateway,
    *,
    plugin_id: str,
    repo_url: str,
    package_version: str | None,
    release_version: str | None,
    force: bool,
    local_sync: bool,
    explicit_source: bool,
    startup_token: PluginStartupLease | None = None,
) -> tuple[bool, str]:
    """
    从插件工作线程把同步兼容调用提交到宿主事件循环。
    """
    try:
        loop = main_loop_registry.require()
    except RuntimeError:
        return False, "插件安装服务当前不可用"
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if current_loop is loop:
        return False, "事件循环内请使用 PluginHelper.async_install()"
    future = asyncio.run_coroutine_threadsafe(
        _run_plugin_install_async(
            gateway,
            plugin_id=plugin_id,
            repo_url=repo_url,
            package_version=package_version,
            release_version=release_version,
            force=force,
            local_sync=local_sync,
            explicit_source=explicit_source,
            startup_token=startup_token,
        ),
        loop,
    )
    try:
        return future.result()
    except Exception as error:  # noqa: BLE001 - 兼容入口以结果表达失败
        logger.error("插件 %s 同步安装失败：%s", plugin_id, error)
        return False, str(error)


def _build_plugin_catalog(plugin_mapper: Callable[..., Any]) -> PluginCatalogService:
    """
    在组合根连接目录用例、市场客户端、持久化读取和插件 DTO 映射。
    """
    def version_matches(source: str, comparison: str, target: str) -> bool:
        """
        目录筛选仅在版本比较明确成功时接受候选，解析失败沿用假值语义。
        """
        return compare_version(source, comparison, target) is True

    client = get_composed_plugin_market_client()
    return PluginCatalogService(
        market_loader=client.get_plugin_index_result,
        async_market_loader=client.async_get_plugin_index_result,
        single_market_loader=client.get_single_plugin_index_result,
        async_single_market_loader=client.async_get_single_plugin_index_result,
        installed_plugins_provider=lambda: get_configured_system_config().get(
            SystemConfigKey.UserInstalledPlugins
        ) or [],
        plugin_mapper=plugin_mapper,
        is_local_repo=PluginMarketClient.is_local_repo_url,
        version_compare=version_matches,
        warning=logger.warning,
        error=logger.error,
        info=logger.info,
    )


async def sync_plugins(
    startup_token: PluginStartupLease | None = None,
) -> bool:
    """
    初始化安装插件，并动态注册后台任务及API
    """
    plugin_manager = None
    try:
        loop = main_loop_registry.require()
        plugin_manager = PluginManager()
        with plugin_manager.mutation("启动后同步插件"):
            await get_plugin_identity_migration().migrate()
            installed_plugins = get_configured_system_config().get(
                SystemConfigKey.UserInstalledPlugins
            ) or []
            online_restore_plugins = await _collect_online_restore_plugins(
                get_plugin_persistence(),
                installed_plugins,
            )
            plugin_manager.set_plugin_settling(True)
            return await _sync_plugins_admitted(
                plugin_manager,
                loop,
                startup_token,
                online_restore_plugins,
            )
    except PluginMutationRejectedError as error:
        logger.warning(str(error))
        return False
    except Exception as e:
        logger.error(f"插件初始化过程中出现异常: {e}")
        return False


async def _sync_plugins_admitted(
    plugin_manager: PluginManager,
    loop: asyncio.AbstractEventLoop,
    startup_token: PluginStartupLease | None,
    online_restore_plugins: set[str],
) -> bool:
    """
    在一个 admission lease 内完成包、依赖、实例和动态路由同步。
    """
    sync_result = await execute_task(
        loop,
        lambda: plugin_manager.sync(
            startup_token,
            online_restore_plugins=online_restore_plugins,
        ),
        "插件同步到本地",
    )
    if sync_result is None:
        return False
    dependency_result = await (
        plugin_manager.async_install_plugin_missing_dependencies_with_status()
    )
    if dependency_result is None:
        return False
    if not isinstance(dependency_result, PluginDependencyInstallResult):
        logger.error("缺失依赖项安装返回了无效结果，跳过插件重新初始化")
        return False
    previous_statuses = plugin_manager.get_plugin_runtime_statuses()
    classification = plugin_manager.classify_plugins()
    plugin_manager.apply_plugin_dependency_classification(classification)
    if not dependency_result.success:
        logger.error("缺失依赖项安装未完成，将继续激活当前已就绪插件")
    changed_ids = await execute_task(
        loop,
        lambda: _activate_ready_plugins(
            plugin_manager,
            classification.ready,
            sync_result,
            previous_statuses,
        ),
        "插件运行态激活",
    )
    if changed_ids is None:
        return False

    if not changed_ids:
        if any(
            status is PluginRuntimeStatus.SYNC_FAILED
            for status in previous_statuses.values()
        ):
            logger.warning("插件同步存在失败项，已继续初始化其余服务")
            return True
        logger.debug("没有新的插件进入可运行状态")
        return False

    for plugin_id in changed_ids:
        register_plugin_api(plugin_id)
    if dependency_result.success:
        logger.info(f"后台插件加载完成，共处理 {len(changed_ids)} 个插件")
    else:
        logger.warning(
            f"缺失依赖项仍未全部恢复，已激活 {len(changed_ids)} 个就绪插件"
        )
    return True


def _activate_ready_plugins(
    plugin_manager: PluginManager,
    ready_ids: tuple[str, ...],
    synced_ids: list[str],
    previous_statuses: dict[str, PluginRuntimeStatus],
) -> list[str]:
    """
    在线程池中完成插件导入和初始化，避免阻塞 Web 事件循环。
    """
    running_ids = set(plugin_manager.running_plugins)
    synced = {
        _plugin_source_id(plugin_manager, plugin_id)
        for plugin_id in synced_ids
    }
    changed_ids: list[str] = []
    for plugin_id in ready_ids:
        source_id = _plugin_source_id(plugin_manager, plugin_id)
        dependency_recovered = (
            previous_statuses.get(plugin_id)
            is PluginRuntimeStatus.DEPENDENCY_PENDING
        )
        sync_failed = (
            previous_statuses.get(plugin_id) is PluginRuntimeStatus.SYNC_FAILED
        )
        if plugin_id in running_ids and (
            source_id in synced or dependency_recovered or sync_failed
        ):
            plugin_manager.reload_plugin(plugin_id)
            changed_ids.append(plugin_id)
            continue
        if plugin_id not in running_ids:
            plugin_manager.start(plugin_id)
            changed_ids.append(plugin_id)
    return changed_ids


def _plugin_source_id(plugin_manager: PluginManager, plugin_id: str) -> str:
    """
    把物理插件和虚拟实例归一到同一个源码身份。
    """
    source_id = plugin_manager.get_plugin_source_id(plugin_id)
    try:
        return normalize_physical_plugin_id(source_id)
    except ValueError:
        return source_id.lower()


def _local_plugin_sources(plugin_manager: PluginManager) -> set[str]:
    """
    返回安装清单中存在本地仓候选的物理插件身份。
    """
    installed: set[str] = set()
    for plugin_id in (
        get_configured_system_config().get(SystemConfigKey.UserInstalledPlugins)
        or []
    ):
        try:
            installed.add(normalize_physical_plugin_id(plugin_id))
        except ValueError as error:
            logger.warning("跳过无效的已安装插件 ID %s：%s", plugin_id, error)
    candidates: set[str] = set()
    for plugin in plugin_manager.get_local_repo_plugins():
        if not isinstance(plugin.id, str):
            continue
        try:
            source_id = normalize_physical_plugin_id(plugin.id)
        except ValueError:
            continue
        if source_id in installed:
            candidates.add(source_id)
    return candidates


async def quiesce_plugins(timeout: float = 240.0) -> bool:
    """
    封口插件变更并停用 handler，保留超时 Future 的运行所有权。
    """
    plugin_manager: Optional[PluginManager] = PluginManager.get_existing_instance()
    if plugin_manager is None:
        return True
    return await plugin_manager.quiesce_plugins(timeout=timeout)


async def quiesce_plugin_services(timeout: float = 240.0) -> bool:
    """
    在事件结算后有界执行旧插件 close、stop_service hook。
    """
    plugin_manager: Optional[PluginManager] = PluginManager.get_existing_instance()
    if plugin_manager is None:
        return True
    return await plugin_manager.quiesce_plugin_services(timeout=timeout)


def finalize_plugins() -> bool:
    """
    在事件屏障封口后卸载已停用 handler 的插件实例。
    """
    plugin_manager = PluginManager.get_existing_instance()
    if plugin_manager is None:
        return True
    return bool(plugin_manager.finalize_plugins())


_TaskResult = TypeVar("_TaskResult")


async def execute_task(
    loop: asyncio.AbstractEventLoop,
    task_func: Callable[[], _TaskResult],
    task_name: str,
) -> _TaskResult | None:
    """
    执行后台任务；取消调用方时仍持有同步线程直到真实完成。
    """
    try:
        # loop 参数属于既有调用 ABI；同步执行改由 completion-aware 适配器持有，
        # 避免外层 Task 被取消后把仍在修改插件源码/依赖的线程伪装成已结束。
        del loop
        result = await run_in_threadpool_to_completion(task_func)
        if isinstance(result, PluginDependencyInstallResult):
            processed_count = len(result.missing)
        elif isinstance(result, list):
            processed_count = len(result)
        else:
            processed_count = 0
        if processed_count:
            logger.debug(f"{task_name} 已完成，共处理 {processed_count} 个项目")
        else:
            logger.debug(f"没有新的 {task_name} 需要处理")
        return result
    except Exception as e:
        logger.error(f"{task_name} 时发生错误：{e}", exc_info=True)
        return None


def init_plugins() -> None:
    """
    初始化插件
    """
    plugin_manager = PluginManager()
    if not plugin_manager.reopen_plugins():
        raise RuntimeError("上一应用生命周期的插件后台服务仍未收敛")
    classification = plugin_manager.classify_plugins()
    plugin_manager.apply_plugin_dependency_classification(classification)
    plugin_manager.set_plugin_settling(True)
    deferred_sources = _local_plugin_sources(plugin_manager)
    immediate_ready = [
        plugin_id
        for plugin_id in classification.ready
        if _plugin_source_id(plugin_manager, plugin_id) not in deferred_sources
    ]
    for plugin_id in immediate_ready:
        plugin_manager.start(plugin_id)
    register_plugin_api()
    plugin_manager.start_monitor(reopen=True)
    logger.info(
        "插件启动分类：立即加载=%s，等待本地同步=%s，等待依赖=%s，等待源码=%s",
        len(immediate_ready),
        len(classification.ready) - len(immediate_ready),
        len(classification.missing_dependencies),
        len(classification.missing_source),
    )


def stop_plugin_monitor(timeout: float = 5.0) -> bool:
    """
    封口已创建管理器的文件监控线程，并返回是否完成收口。
    """
    plugin_manager = PluginManager.get_existing_instance()
    if plugin_manager is None:
        return True
    try:
        return bool(plugin_manager.close_monitor(timeout=timeout))
    except Exception as e:
        logger.error(f"停止插件文件监控时发生错误：{e}", exc_info=True)
        return False


def stop_plugins() -> bool:
    """
    停止已创建的插件监控和运行实例，不在停机阶段反向物化管理器。
    """
    try:
        plugin_manager = PluginManager.get_existing_instance()
        if plugin_manager is None:
            return True
        monitor_stopped = True
        try:
            monitor_stopped = plugin_manager.stop_monitor()
        finally:
            plugin_manager.stop()
        return bool(monitor_stopped)
    except Exception as e:
        logger.error(f"停止插件时发生错误：{e}", exc_info=True)
        return False
    finally:
        reset_plugin_catalog_query()
        reset_plugin_release_service()
        reset_plugin_rating_service()
        reset_plugin_runtime_owners()
        reset_plugin_market_composition()
