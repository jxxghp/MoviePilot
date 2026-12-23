"""
插件和工作流动态任务对账。
"""

import traceback
from typing import Optional

from apscheduler.jobstores.base import JobLookupError
from apscheduler.triggers.cron import CronTrigger

from app.application.configuration import (
    get_configured_system_config,
    get_scheduler_runtime_config,
)
from app.application.plugin.routes import register_plugin_api
from app.application.plugin.runtime import get_plugin_manager
from app.application.scheduling import (  # noqa: E402
    JobSpec,
)
from app.application.site.auth import normalize_site_auth_config
from app.application.site.sites import SitesHelper  # pylint: disable=import-error,no-name-in-module
from app.application.workflow import WorkflowSnapshot
from app.runtime.log import logger, wrap_for_plugin_instance
from app.runtime.settings import get_runtime_setting
from app.scheduler.contract import _SchedulerOwnerBase
from app.schemas.message import Message
from app.schemas.types import MessageType, SystemConfigKey


class SchedulerReconcileOwner(_SchedulerOwnerBase):
    """
    插件和工作流动态任务对账。
    """


    def init_plugin_jobs(self) -> None:
        """
        初始化插件定时服务
        """
        for pid in get_plugin_manager().get_running_plugin_ids():
            self.update_plugin_job(pid)

    def init_workflow_jobs(self) -> None:
        """
        初始化工作流定时服务
        """
        for workflow in self._scheduler_services().list_workflows() or []:
            self.update_workflow_job(workflow)

    def remove_workflow_job(self, workflow: WorkflowSnapshot) -> None:
        """
        移除工作流服务
        """
        if not self._scheduler:
            return
        with self._lock:
            job_id = f"workflow-{workflow.id}"
            service = self._jobs.pop(job_id, {})
            if not service:
                return
            try:
                # 在调度器中查找并移除对应的 job
                job_removed = False
                for job in list(self._scheduler.get_jobs()):
                    if job_id == job.id:
                        try:
                            self._scheduler.remove_job(job.id)
                            job_removed = True
                        except JobLookupError:
                            pass
                        break
                if job_removed:
                    logger.info(f"移除工作流服务：{service.get('name')}")
            except Exception as e:
                logger.error(f"移除工作流服务失败：{str(e)} - {job_id}: {service}")
                self._scheduler_services().put_message(
                    title=f"工作流 {workflow.name} 服务移除失败",
                    message=str(e),
                    role="system",
                )

    def remove_plugin_job(self, pid: str, job_id: Optional[str] = None) -> None:
        """
        移除定时服务，可以是单个服务（包括默认服务）或整个插件的所有服务
        :param pid: 插件 ID
        :param job_id: 可选，指定要移除的单个服务的 job_id。如果不提供，则移除该插件的所有服务，当移除单个服务时，默认服务也包含在内
        """
        if not self._scheduler:
            return
        with self._lock:
            if job_id:
                # 移除单个服务
                service = self._jobs.pop(job_id, None)
                if not service:
                    return
                jobs_to_remove = [(job_id, service)]
            else:
                # 移除插件的所有服务
                jobs_to_remove = [
                    (job_id, service) for job_id, service in self._jobs.items() if service.get("pid") == pid
                ]
                for job_id, _ in jobs_to_remove:
                    self._jobs.pop(job_id, None)
            if not jobs_to_remove:
                return
            plugin_name = get_plugin_manager().get_plugin_attr(pid, "plugin_name")
            # 遍历移除任务
            for job_id, service in jobs_to_remove:
                try:
                    # 在调度器中查找并移除对应的 job
                    job_removed = False
                    for job in list(self._scheduler.get_jobs()):
                        job_id_from_service = job.id.split("|")[0]
                        if job_id == job_id_from_service:
                            try:
                                self._scheduler.remove_job(job.id)
                                job_removed = True
                            except JobLookupError:
                                pass
                    if job_removed:
                        logger.info(f"移除插件服务({plugin_name})：{service.get('name')}")  # noqa
                except Exception as e:
                    logger.error(f"移除插件服务失败：{str(e)} - {job_id}: {service}")
                    self._scheduler_services().put_message(
                        title=f"插件 {plugin_name} 服务移除失败",
                        message=str(e),
                        role="system",
                    )

    def update_workflow_job(self, workflow: WorkflowSnapshot) -> None:
        """
        更新工作流定时服务
        """
        if not self._scheduler:
            return
        # 移除该工作流的全部服务
        self.remove_workflow_job(workflow)
        if getattr(workflow, "state", None) == "P":
            return
        # 添加工作流服务
        with self._lock:
            try:
                job_id = f"workflow-{workflow.id}"
                job = JobSpec(
                    job_id,
                    workflow.name,
                    self._scheduler_services().process_workflow,
                    "workflow",
                ).to_runtime_state()
                self._assign_job_generation(job_id, job)
                job["provider_name"] = "工作流"
                self._jobs[job_id] = job
                self._scheduler.add_job(
                    self.start,
                    trigger=CronTrigger.from_crontab(workflow.timer, timezone=self._scheduler.timezone),
                    id=job_id,
                    name=workflow.name,
                    kwargs={"job_id": job_id, "workflow_id": workflow.id},
                    replace_existing=True,
                )
                logger.info(f"注册工作流服务：{workflow.name} - {workflow.timer}")
            except Exception as e:
                logger.error(f"注册工作流服务失败：{workflow.name} - {str(e)}")
                self._scheduler_services().put_message(
                    title=f"工作流 {workflow.name} 服务注册失败",
                    message=str(e),
                    role="system",
                )

    def update_plugin_job(self, pid: str) -> None:
        """
        更新插件定时服务
        """
        if not self._scheduler or not pid:
            return
        # 移除该插件的全部服务，仍有效的一次性任务不受周期服务重建影响
        with self._lock:
            live_once_jobs = self._detach_live_plugin_once_jobs(pid)
            self.remove_plugin_job(pid)
            self._jobs.update(live_once_jobs)
        # 获取插件服务列表
        with self._lock:
            plugin_manager = get_plugin_manager()
            try:
                plugin_services = plugin_manager.get_plugin_services(pid=pid)
            except Exception as e:
                logger.error(f"运行插件 {pid} 服务失败：{str(e)} - {traceback.format_exc()}")
                return
            # 获取插件名称
            plugin_name = plugin_manager.get_plugin_attr(pid, "plugin_name")
            # 开始注册插件服务
            for service in plugin_services:
                try:
                    sid = f"{pid}_{service['id']}"
                    job_id = sid.split("|")[0]
                    self.remove_plugin_job(pid, job_id)
                    job = JobSpec(
                        job_id,
                        service["name"],
                        wrap_for_plugin_instance(service["func"], pid),
                        f"plugin:{pid}",
                        kwargs=service.get("func_kwargs") or {},
                    ).to_runtime_state()
                    self._assign_job_generation(job_id, job)
                    job.update(
                        pid=pid,
                        provider_name=plugin_name,
                    )
                    self._jobs[job_id] = job
                    self._scheduler.add_job(
                        self.start,
                        service["trigger"],
                        id=sid,
                        name=service["name"],
                        **(service.get("kwargs") or {}),
                        kwargs={"job_id": job_id},
                        replace_existing=True,
                    )
                    logger.info(f"注册插件{plugin_name}服务：{service['name']} - {service['trigger']}")
                except Exception as e:
                    logger.error(f"注册插件{plugin_name}服务失败：{str(e)} - {service}")
                    self._scheduler_services().put_message(
                        title=f"插件 {plugin_name} 服务注册失败",
                        message=str(e),
                        role="system",
                    )

    def user_auth(self) -> None:
        """
        用户认证检查
        """
        config = get_scheduler_runtime_config()
        if SitesHelper().auth_level >= 2:
            if self._auth_plugin_routes_pending:
                register_plugin_api()
                self._auth_plugin_routes_pending = False
            return
        # 最大重试次数
        __max_try__ = 30
        if self._auth_count > __max_try__:
            if not self._auth_message:
                self._scheduler_services().put_message(
                    title="用户认证失败",
                    message="用户认证失败次数过多，将不再尝试认证！",
                    role="system",
                )
                self._auth_message = True
            return
        logger.info("用户未认证，正在尝试认证...")
        auth_conf = get_configured_system_config().get(SystemConfigKey.UserSiteAuthParams)
        sites_helper = SitesHelper()
        if get_runtime_setting("AUTH_SITE"):
            status, msg = sites_helper.check_user()
        else:
            normalized_auth_conf = normalize_site_auth_config(
                auth_conf,
                sites_helper.get_authsites(),
            )
            if normalized_auth_conf:
                status, msg = sites_helper.check_user(**normalized_auth_conf)
            else:
                status, msg = sites_helper.check_user()
        if status:
            self._auth_count = 0
            logger.info(f"{msg} 用户认证成功")
            self._scheduler_services().post_message(
                Message(
                    mtype=MessageType.Manual,
                    title="MoviePilot用户认证成功",
                    text=f"使用站点：{msg}，如有插件使用异常，请重启MoviePilot。",
                    link=config.site_link,
                )
            )
            # 认证通过后重新初始化插件
            get_plugin_manager().init_config()
            self.init_plugin_jobs()
            self._auth_plugin_routes_pending = True
            register_plugin_api()
            self._auth_plugin_routes_pending = False

        else:
            self._auth_count += 1
            logger.error(f"用户认证失败，{msg}，共失败 {self._auth_count} 次")
            if self._auth_count >= __max_try__:
                logger.error("用户认证失败次数过多，将不再尝试认证！")
