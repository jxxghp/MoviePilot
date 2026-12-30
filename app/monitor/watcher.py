"""
监听本地目录变化并等待文件写入稳定。
"""

import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, TypedDict

from watchfiles import Change, DefaultFilter, watch

from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting


@dataclass(frozen=True)
class DirectoryChangeEvent:
    """
    目录文件变化事件，隔离底层 watchfiles 事件结构。

    :param change_type: 底层观察到的新增、修改或删除类型
    :param src_path: 发生变化的文件或目录路径
    :param is_directory: 变化对象是否为目录
    """
    change_type: Change
    src_path: str
    is_directory: bool


class _PendingStability(TypedDict):
    """
    记录同一文件版本的稳定采样、检查期限和告警状态。

    :ivar change_type: 需要延后分发的变化类型
    :ivar path: 正在观察的文件路径
    :ivar file_size: 上一次采样时的字节数
    :ivar mtime_ns: 上一次采样时的纳秒修改时间
    :ivar stable_checks: 连续两次内容未变化的采样次数
    :ivar due: 下一次检查的单调时钟时间
    :ivar first_seen: 首次观察到该文件版本的单调时钟时间
    :ivar warning_sent: 是否已发送长时间不稳定告警
    """

    change_type: Change
    path: Path
    file_size: int
    mtime_ns: int
    stable_checks: int
    due: float
    first_seen: float
    warning_sent: bool


class _PendingRescan(TypedDict):
    """
    保留延迟重扫目录、已见文件、轮次、到期时间与连续失败次数。

    :ivar path: 等待重扫的目录路径
    :ivar seen: 前次扫描已观察到的文件路径集合
    :ivar round: 当前延迟重扫轮次
    :ivar due: 下一轮扫描的单调时钟时间
    :ivar failures: 连续完整扫描失败的次数
    """

    path: Path
    seen: set[str]
    round: int
    due: float
    failures: int


class LocalDirectoryWatcher:
    """
    基于 watchfiles 的本地目录监控线程。
    """
    _HANDLE_CHANGES = {Change.added, Change.modified}
    WATCH_FILTER = DefaultFilter()
    # 监控循环异常退出后的重启退避秒数，网络存储/FUSE 挂载抖动通常是暂时的
    RESTART_BACKOFF = (5, 15, 30, 60, 120, 300)
    # 单次监控循环存活超过该秒数视为已恢复，重置退避
    HEALTHY_UPTIME = 60
    # 超过该秒数监控循环没有任何活动，判定为静默失效
    STALL_TIMEOUT = 600
    # 轮询模式目录扫描间隔（毫秒）：本地磁盘用 watchfiles 默认值
    POLL_DELAY_LOCAL_MS = 300
    # 网络/FUSE 挂载轮询降频，减少监控自身对挂载后端的持续 stat 压力
    POLL_DELAY_NETWORK_MS = 5000
    # 新增目录延迟重扫的间隔秒数默认值：FUSE 上目录内容的可见性有延迟，首次展开时
    # 看不到的文件不会再产生任何事件，只能靠延迟重扫补回。默认在常见的 30/120 秒
    # 窗口后追加两轮成本极低的长延迟轮次（600s/1800s），应对超大目录树的极端延迟；
    # 实际生效值可通过 MONITOR_RESCAN_DELAYS 配置覆盖，见 DIRECTORY_RESCAN_DELAYS
    DEFAULT_RESCAN_DELAYS = (30, 120, 600, 1800)
    # 待重扫目录队列上限，避免大批量移入时无限增长
    MAX_PENDING_RESCANS = 100
    # 单个重扫条目允许的连续「整体扫描失败」次数上限：扫描失败（如 FUSE 瞬时抖动）
    # 时条目会原地重试而不消耗重扫轮次，必须设置上限，避免目录被删除或长期不可
    # 访问时无限重试、占满队列
    MAX_RESCAN_FAILURES = 5
    # 实际监控线程中的文件事件需要连续观察到相同大小和 mtime 后才能交给整理链，
    # 避免下载器尚未写完时提前识别、移动一个仍在增长的文件。直接调用测试/兼容入口
    # 不经过线程稳定性队列，保持既有同步调用契约。
    FILE_STABILITY_DELAY = 1.0
    FILE_STABILITY_CHECKS = 2
    FILE_STABILITY_WARNING_SECONDS = 30 * 60

    def __init__(self, mon_path: Path, callback: Any, force_polling: Optional[bool] = None,
                 poll_delay_ms: Optional[int] = None) -> None:
        """
        初始化本地目录监控。
        :param mon_path: 监控目录
        :param callback: 目录变化回调对象
        :param force_polling: 是否强制使用轮询模式，None 表示由 watchfiles 自动选择
        :param poll_delay_ms: 轮询模式目录扫描间隔（毫秒），仅轮询时生效
        """
        self._watch_path = mon_path
        self._callback = callback
        self._force_polling = force_polling
        self._poll_delay_ms = poll_delay_ms or self.POLL_DELAY_LOCAL_MS
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # 最近一次监控循环活动时间（monotonic），用于检测静默失效
        self._last_activity: float = 0.0
        # 最近一次活动的墙钟时间，供监控重建后的补偿扫描定位停摆起点
        self._last_activity_wall: float = 0.0
        # 累计自动重启次数
        self._restart_count: int = 0
        # 待延迟重扫的新增目录
        self._pending_rescans: list[_PendingRescan] = []
        # 仍在写入中的文件事件；键为规范化路径，值保存上次采样和连续稳定次数
        self._pending_stability: dict[str, _PendingStability] = {}

    @property
    def watch_path(self) -> Path:
        """
        获取监控目录。
        :return: 监控目录
        """
        return self._watch_path

    @property
    def force_polling(self) -> Optional[bool]:
        """
        获取监控模式配置，重建监控线程时沿用。
        :return: 是否强制轮询
        """
        return self._force_polling

    @property
    def restart_count(self) -> int:
        """
        获取累计自动重启次数。
        :return: 自动重启次数
        """
        return self._restart_count

    @property
    def poll_delay_ms(self) -> int:
        """
        获取轮询模式目录扫描间隔（毫秒），重建监控线程时沿用。
        :return: 扫描间隔
        """
        return self._poll_delay_ms

    def start(self) -> None:
        """
        启动本地目录监控线程。
        """
        # 走可强杀的子进程：这两行是事故中最先冻住的地方——挂载挂死时
        # exists()/is_dir() 永不返回，重建监控的恢复动作就此永久悬挂。
        # 经代理后超时会抛 OSError，由上层判定为挂载级故障并转入隔离
        # 延迟导入：filemanager 包的 __init__ 会拖入整条 chain 依赖，
        # 模块级导入会破坏 monitor 包的轻量加载
        from app.adapters.system.fsproxy import fsproxy
        info = fsproxy.stat(self._watch_path)
        if not info["is_dir"]:
            raise NotADirectoryError(f"监控路径不是目录: {self._watch_path}")
        if self.is_alive():
            logger.info(f"本地目录监控已在运行中: {self._watch_path}")
            return
        # 上一轮线程已经退出，此时再清空尚未达到稳定阈值的旧事件，避免 stop()
        # 与监控线程同时修改字典造成竞态；新一轮由 watchfiles 或补偿重扫重新发现。
        self._pending_stability.clear()
        self._stop_event.clear()
        self._mark_activity()
        self._thread = threading.Thread(
            target=self._run,
            name=f"MoviePilot-DirectoryWatcher-{self._watch_path.name}",
            daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """
        请求停止本地目录监控线程。
        """
        self._stop_event.set()

    def join(self, timeout: Optional[float] = None) -> None:
        """
        等待本地目录监控线程退出。
        :param timeout: 最长等待秒数
        """
        if self._thread:
            self._thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        """
        判断监控线程是否仍在运行。
        :return: 线程存活状态
        """
        return bool(self._thread and self._thread.is_alive())

    def is_stalled(self) -> bool:
        """
        判断监控线程是否已静默失效（线程存活但监控循环长时间无任何活动）。
        :return: 是否静默失效
        """
        if self._stop_event.is_set() or not self.is_alive():
            return False
        if not self._last_activity:
            return False
        return (time.monotonic() - self._last_activity) > self.STALL_TIMEOUT

    @property
    def last_activity_time(self) -> float:
        """
        获取最近一次监控循环活动的墙钟时间。
        :return: Unix 时间戳，从未活动过时为 0
        """
        return self._last_activity_wall

    def _mark_activity(self) -> None:
        """
        记录一次监控循环活动时间，作为静默失效检测的心跳。
        """
        self._last_activity = time.monotonic()
        self._last_activity_wall = time.time()

    def _run(self) -> None:
        """
        运行 watchfiles 主循环，异常时退避重启，避免一次故障导致监控永久停摆。
        """
        # 快速模式失败后降级为轮询，降级后的失败一律走退避重启
        force_polling = self._force_polling
        attempt = 0
        while not self._stop_event.is_set():
            started_at = time.monotonic()
            try:
                self._mark_activity()
                self._run_watch(force_polling=force_polling)
                # 正常返回表示收到停止信号
                return
            except Exception as err:
                if self._stop_event.is_set():
                    return
                # 崩溃堆栈按 ERROR 级输出，生产环境 LOG_LEVEL=ERROR 时也能落盘
                logger.error(f"本地目录监控异常堆栈: {self._watch_path}\n{traceback.format_exc()}")
                if force_polling is not True:
                    logger.warn(f"快速模式监控 {self._watch_path} 失败，将自动切换到兼容模式: {err}")
                    force_polling = True
                    continue
                if time.monotonic() - started_at >= self.HEALTHY_UPTIME:
                    # 上一轮监控已稳定运行过，重新从最短间隔开始退避
                    attempt = 0
                delay = self.RESTART_BACKOFF[min(attempt, len(self.RESTART_BACKOFF) - 1)]
                attempt += 1
                self._restart_count += 1
                logger.error(f"本地目录监控发生错误，{delay} 秒后自动重启"
                             f"（累计第 {self._restart_count} 次）: {self._watch_path} - {err}")
                if self._stop_event.wait(timeout=delay):
                    return

    def _run_watch(self, force_polling: Optional[bool]) -> None:
        """
        执行一次 watchfiles 监控循环。
        :param force_polling: 是否强制轮询
        """
        for changes in watch(
                str(self._watch_path),
                # watchfiles 不会产出被全部过滤的批次，须在刷新心跳后自行过滤。
                watch_filter=None,
                stop_event=self._stop_event,
                rust_timeout=1000,
                yield_on_timeout=True,
                force_polling=force_polling,
                poll_delay_ms=self._poll_delay_ms,
                recursive=True,
                ignore_permission_denied=True):
            self._mark_activity()
            if self._stop_event.is_set():
                break
            # 空转周期也要推进延迟重扫，否则移入目录后没有新事件就永远不会补扫
            self._process_pending_rescans()
            # 空转周期同时推进文件稳定性检查，避免文件只产生一次 added 事件时
            # 因为没有后续变化而永远留在待整理队列中。
            self._process_pending_stability()
            filtered = {change for change in changes if self.WATCH_FILTER(*change)}
            if filtered:
                self._handle_changes(filtered)
                self._mark_activity()

    def _handle_changes(self, changes: set[tuple[Change, str]]) -> None:
        """
        将 watchfiles 原始变更转换为目录监控事件。
        :param changes: watchfiles 返回的变更集合
        """
        self._dispatch_changes(self._expand_added_directories(changes))

    def _dispatch_changes(self, changes: set[tuple[Change, str]],
                          defer_unstable: Optional[bool] = None) -> None:
        """
        将变更集合逐个派发给回调。
        :param changes: 已展开的变更集合
        :param defer_unstable: 是否将文件先放入稳定性队列；None 表示仅实际监控线程延迟
        """
        if defer_unstable is None:
            defer_unstable = self.is_alive()
        for change_type, path_str in sorted(changes, key=lambda item: item[1]):
            # 批量整理可能持续较久，逐个文件刷新心跳，避免被误判为静默失效
            self._mark_activity()
            if change_type not in self._HANDLE_CHANGES:
                continue
            event_path = Path(path_str)
            # 下载临时文件会持续写入，须在稳定性排队前排除，避免正常下载触发超时告警。
            if self._is_download_temporary_file(event_path):
                continue
            event = self._build_event(change_type=change_type, event_path=event_path)
            if not event:
                # 「文件已消失」与「挂载抖动瞬时不可见」在此刻无法区分，静默丢弃就是
                # 永久漏件，一律登记重试：真删除的文件由重试队列在下个周期确认后自动放弃
                self._notify_unreadable(event_path)
                continue
            if event.is_directory:
                continue
            file_size = self._get_file_size(event_path)
            if file_size is None:
                # 读取失败通常是挂载抖动，直接丢弃就是永久漏件，交给回调登记重试
                self._notify_unreadable(event_path)
                continue
            if defer_unstable:
                self._queue_stability_event(
                    change_type=change_type,
                    event_path=event_path,
                    file_size=file_size,
                )
                continue
            text = self._change_text(change_type)
            try:
                self._callback.event_handler(
                    event=event,
                    text=text,
                    event_path=path_str,
                    file_size=file_size
                )
            except Exception as err:
                logger.error(f"处理本地目录监控事件失败: {path_str} - {err}")

    @staticmethod
    def _is_download_temporary_file(event_path: Path) -> bool:
        """
        按当前下载临时后缀配置过滤文件，沿用整理分发器的大小写不敏感匹配。

        :param event_path: 待检查的监控路径
        :return: 文件后缀是否属于配置的下载临时后缀
        """
        return bool(event_path.suffix) and event_path.suffix.casefold() in {
            extension.casefold()
            for extension in get_runtime_setting('DOWNLOAD_TMPEXT')
        }

    def _queue_stability_event(self, change_type: Change, event_path: Path,
                               file_size: int) -> None:
        """
        登记一个待确认稳定的文件事件。
        :param change_type: watchfiles 事件类型
        :param event_path: 文件路径
        :param file_size: 当前文件大小
        """
        path_str = event_path.as_posix()
        now = time.monotonic()
        try:
            stat_result = event_path.stat()
            mtime_ns = stat_result.st_mtime_ns
        except OSError as err:
            logger.debug(f"登记文件稳定性时读取文件失败: {event_path} - {err}")
            self._notify_unreadable(event_path)
            return
        existing = self._pending_stability.get(path_str)
        if existing:
            # 同一个文件先收到 added、后收到 modified 时保留 added 文案，避免用户看到
            # 文件第一次进入监控目录却只显示为修改事件。
            if existing["change_type"] != Change.added:
                existing["change_type"] = change_type
            if existing["file_size"] != file_size or existing["mtime_ns"] != mtime_ns:
                existing["stable_checks"] = 0
            existing["file_size"] = file_size
            existing["mtime_ns"] = mtime_ns
            existing["due"] = now + self.FILE_STABILITY_DELAY
            return
        self._pending_stability[path_str] = {
            "change_type": change_type,
            "path": event_path,
            "file_size": file_size,
            "mtime_ns": mtime_ns,
            "stable_checks": 0,
            "due": now + self.FILE_STABILITY_DELAY,
            "first_seen": now,
            "warning_sent": False,
        }

    def _process_pending_stability(self) -> None:
        """
        处理到期的文件稳定性检查，连续稳定后才派发整理事件。
        """
        if not self._pending_stability:
            return
        now = time.monotonic()
        due_paths = [
            path_str for path_str, item in self._pending_stability.items()
            if item["due"] <= now
        ]
        for path_str in due_paths:
            item = self._pending_stability.pop(path_str, None)
            if not item:
                continue
            event_path = item["path"]
            # 配置可能在文件入队后变化，告警前再次核对，避免旧条目继续误报。
            if self._is_download_temporary_file(event_path):
                continue
            if (
                    not item.get("warning_sent")
                    and now - item.get("first_seen", now) >= self.FILE_STABILITY_WARNING_SECONDS
            ):
                self._notify_stability_state(event_path, stable=False)
                item["warning_sent"] = True
            try:
                if not event_path.exists() or event_path.is_dir():
                    # 文件在稳定前消失时仍登记一次不可读事件，让分发器按既有有界重试
                    # 策略决定是稍后恢复还是最终放弃，避免静默漏件。
                    self._notify_unreadable(event_path)
                    continue
                stat_result = event_path.stat()
                file_size = stat_result.st_size
                mtime_ns = stat_result.st_mtime_ns
            except OSError as err:
                logger.debug(f"文件稳定性检查读取失败: {event_path} - {err}")
                self._notify_unreadable(event_path)
                continue
            if file_size != item["file_size"] or mtime_ns != item["mtime_ns"]:
                item["file_size"] = file_size
                item["mtime_ns"] = mtime_ns
                item["stable_checks"] = 0
            else:
                item["stable_checks"] += 1
            if item["stable_checks"] < self.FILE_STABILITY_CHECKS:
                item["due"] = now + self.FILE_STABILITY_DELAY
                self._pending_stability[path_str] = item
                continue
            # 已达到稳定阈值，强制绕过延迟队列派发一次，避免再次进入自身队列。
            if item.get("warning_sent"):
                self._notify_stability_state(event_path, stable=True)
            self._dispatch_changes({(item["change_type"], path_str)}, defer_unstable=False)

    def _notify_stability_state(self, event_path: Path, *, stable: bool) -> None:
        """
        把长期不稳定和后续恢复事件交给监控门面；兼容旧回调时静默跳过。
        """
        callback_name = "event_stable" if stable else "event_unstable"
        callback = getattr(self._callback, callback_name, None)
        if not callable(callback):
            return
        try:
            callback(event_path)
        except Exception as err:
            logger.error(f"发送目录监控文件稳定性状态失败: {event_path} - {err}")

    @property
    def DIRECTORY_RESCAN_DELAYS(self) -> tuple[int, ...]:  # noqa: N802 保持与原类常量同名，兼容既有引用/测试
        """
        获取当前生效的重扫轮次延迟秒数：每次访问都会重新解析 MONITOR_RESCAN_DELAYS
        配置，配置热更新后无需重建监控线程即可生效；解析失败或未配置时回退默认值。
        :return: 重扫轮次延迟秒数元组
        """
        return self._parse_rescan_delays(
            get_runtime_setting('MONITOR_RESCAN_DELAYS')
        )

    @classmethod
    def _parse_rescan_delays(cls, raw: Optional[str]) -> tuple[int, ...]:
        """
        解析 MONITOR_RESCAN_DELAYS 配置为重扫轮次延迟秒数元组。
        :param raw: 配置原始字符串，形如 "30,120,600,1800"
        :return: 重扫轮次延迟秒数元组，解析失败或为空时回退 DEFAULT_RESCAN_DELAYS
        """
        if not raw or not raw.strip():
            return cls.DEFAULT_RESCAN_DELAYS
        try:
            delays = tuple(int(part.strip()) for part in raw.split(",") if part.strip())
            if not delays or any(delay <= 0 for delay in delays):
                raise ValueError(f"重扫延迟必须是正整数: {raw}")
            return delays
        except (TypeError, ValueError) as err:
            logger.warn(f"MONITOR_RESCAN_DELAYS 配置无效（{raw!r}），"
                        f"回退默认值 {cls.DEFAULT_RESCAN_DELAYS}: {err}")
            return cls.DEFAULT_RESCAN_DELAYS

    @staticmethod
    def _is_descendant_of_any(path: Path, candidates: set[Path]) -> bool:
        """
        判断 path 是否是 candidates 中某个目录的子孙路径（不含自身）。
        :param path: 待判断路径
        :param candidates: 候选祖先目录集合
        :return: 是否存在祖先命中
        """
        return any(candidate in path.parents for candidate in candidates)

    def _expand_added_directories(self, changes: set[tuple[Change, str]]) -> set[tuple[Change, str]]:
        """
        将整体移入监控范围的新增目录展开为内部文件事件。
        :param changes: watchfiles 返回的变更集合
        :return: 包含目录内新增文件的变更集合
        """
        expanded_changes = set(changes)
        # 大目录树整体移入监控范围时，changes 里每一层子目录都会各自产生一次
        # added 事件；先收集本批全部新增目录路径，用于判断某个新增目录是否还有
        # 祖先目录也在本批新增中——只有「顶层」新增目录需要登记重扫，顶层目录的
        # rglob 已经递归覆盖了全部子孙目录的内容，子目录重扫条目纯属冗余，还会在
        # 大目录树场景下迅速打满重扫队列
        added_dirs = {Path(path_str) for change_type, path_str in changes if change_type == Change.added}
        for change_type, path_str in changes:
            if change_type != Change.added:
                continue
            event_path = Path(path_str)
            try:
                if not event_path.is_dir():
                    continue
            except OSError as err:
                logger.debug(f"读取新增路径类型失败: {event_path} - {err}")
                continue
            nested_paths, _, _ = self._collect_directory_files(event_path, exclude=set())
            for nested_path_str in nested_paths:
                expanded_changes.add((Change.added, nested_path_str))
            if self._is_descendant_of_any(event_path, added_dirs):
                continue
            # 目录内容在 FUSE 上可能延迟可见，安排延迟重扫补齐本次看不到的文件
            self._schedule_rescan(event_path, seen=nested_paths)
        return expanded_changes

    def _collect_directory_files(self, directory: Path, exclude: set[str]) -> tuple[set[str], bool, bool]:
        """
        收集目录内需要处理的文件路径。
        :param directory: 目录
        :param exclude: 需要排除的路径（已处理过的）
        :return: 三元组 (文件路径集合, 目录是否已不存在（终态，不算失败）,
                 目录整体扫描是否失败（如顶层 rglob 抛出 OSError，通常是 FUSE
                 瞬时抖动，属于可重试的暂时性失败；与单个条目读取失败区分开，
                 后者不影响整体遍历，不计入失败）
        """
        collected: set[str] = set()
        try:
            if not directory.is_dir():
                # 目录已被删除或从未存在，是终态而非抖动，调用方应据此让条目
                # 直接出队，不再计入失败重试
                return collected, True, False
        except OSError as err:
            logger.debug(f"读取目录状态失败，暂视为可重试的扫描失败: {directory} - {err}")
            return collected, False, True
        try:
            for nested_path in directory.rglob("*"):
                try:
                    if not nested_path.is_file():
                        continue
                except OSError as err:
                    # 单个条目读取失败不应中断整个目录的遍历，不算整体扫描失败
                    logger.debug(f"读取目录内条目失败: {nested_path} - {err}")
                    continue
                nested_path_str = nested_path.as_posix()
                if nested_path_str in exclude:
                    continue
                if self.WATCH_FILTER(Change.added, str(nested_path)):
                    collected.add(nested_path_str)
        except OSError as err:
            # 顶层 rglob 中断代表整个目录遍历失败（如 FUSE 瞬时抖动），与「目录
            # 已删除」区分开：这里应视为可重试的暂时性失败，而不是静默返回空结果
            logger.debug(f"扫描新增目录失败: {directory} - {err}")
            return collected, False, True
        return collected, False, False

    def _schedule_rescan(self, directory: Path, seen: set[str]) -> None:
        """
        安排一个新增目录的延迟重扫。
        :param directory: 新增目录
        :param seen: 首次展开时已处理的文件路径
        """
        if not self.DIRECTORY_RESCAN_DELAYS:
            return
        if any(item["path"] == directory for item in self._pending_rescans):
            # readdir 闪断等原因可能让同一目录产生两次 added 事件，从而被重复
            # 展开、重复调用到这里；重复登记只会造成队列膨胀和重复扫描——新事件
            # 覆盖到的文件已经在本次展开时派发过，保留已有条目、由它继续推进
            # 重扫轮次即可
            logger.debug(f"目录已在待重扫队列中，跳过重复登记: {directory}")
            return
        if self._is_descendant_of_any(directory, {item["path"] for item in self._pending_rescans}):
            # 祖先目录的重扫会用 rglob 递归覆盖到这里，无需为子孙目录单独登记
            logger.debug(f"目录的祖先已在待重扫队列中，跳过重复登记: {directory}")
            return
        if len(self._pending_rescans) >= self.MAX_PENDING_RESCANS:
            # 队列打满意味着可能有目录的重扫机会被挤掉，之后可能永久漏文件，
            # 需要 warn 级别可见，而不是默默丢弃
            logger.warn(f"新增目录重扫队列已满（上限 {self.MAX_PENDING_RESCANS}），跳过登记: {directory}")
            return
        self._pending_rescans.append({
            "path": directory,
            "seen": set(seen),
            "round": 0,
            "due": time.monotonic() + self.DIRECTORY_RESCAN_DELAYS[0],
            "failures": 0,
        })

    def _process_pending_rescans(self) -> None:
        """
        对到期的新增目录做延迟重扫，补回首次展开时尚不可见的文件。
        """
        if not self._pending_rescans:
            return
        now = time.monotonic()
        due_items = [item for item in self._pending_rescans if item["due"] <= now]
        if not due_items:
            return
        self._pending_rescans = [item for item in self._pending_rescans if item["due"] > now]
        for item in due_items:
            directory = item["path"]
            new_paths, is_missing, scan_failed = self._collect_directory_files(directory, exclude=item["seen"])
            if is_missing:
                # 目录已不存在，是终态：直接出队，不再重新入队，也不计入失败重试
                logger.debug(f"待重扫目录已不存在，结束重扫: {directory}")
                continue
            if scan_failed:
                # 整体扫描失败（通常是 FUSE 瞬时抖动）：本轮不消耗重扫轮次，
                # 让条目原样重新入队，下一个监控周期立即再试；但要有失败上限，
                # 避免目录长期不可访问时无限重试、占满队列
                item["failures"] = item.get("failures", 0) + 1
                if item["failures"] >= self.MAX_RESCAN_FAILURES:
                    logger.warn(
                        f"目录延迟重扫连续失败 {item['failures']} 次，放弃重扫: {directory}")
                    continue
                logger.debug(
                    f"目录延迟重扫本轮扫描失败（第 {item['failures']} 次），不消耗轮次，稍后重试: {directory}")
                self._pending_rescans.append(item)
                continue
            # 本轮扫描成功，重置失败计数
            item["failures"] = 0
            if new_paths:
                logger.info(f"新增目录延迟重扫发现 {len(new_paths)} 个此前不可见的文件: {directory}")
                self._dispatch_changes({(Change.added, path_str) for path_str in new_paths})
                item["seen"].update(new_paths)
            next_round = item["round"] + 1
            if next_round < len(self.DIRECTORY_RESCAN_DELAYS):
                item["round"] = next_round
                item["due"] = now + self.DIRECTORY_RESCAN_DELAYS[next_round]
                self._pending_rescans.append(item)

    def _notify_unreadable(self, event_path: Path) -> None:
        """
        通知回调登记读取失败的事件，等待重试。
        :param event_path: 事件文件路径
        """
        handler = getattr(self._callback, "event_unreadable", None)
        if not callable(handler):
            return
        try:
            handler(event_path=event_path)
        except Exception as err:
            logger.error(f"登记待重试监控事件失败: {event_path} - {err}")

    @staticmethod
    def _build_event(change_type: Change, event_path: Path) -> Optional[DirectoryChangeEvent]:
        """
        构建目录变化事件，路径已不存在时忽略。
        :param change_type: watchfiles 变化类型
        :param event_path: 变化路径
        :return: 目录变化事件
        """
        try:
            is_directory = event_path.is_dir()
        except OSError as err:
            logger.debug(f"读取目录监控事件路径失败: {event_path} - {err}")
            return None
        if not event_path.exists():
            return None
        return DirectoryChangeEvent(
            change_type=change_type,
            src_path=event_path.as_posix(),
            is_directory=is_directory
        )

    @staticmethod
    def _get_file_size(event_path: Path) -> Optional[int]:
        """
        读取事件文件大小，文件已消失时返回 None。
        :param event_path: 事件文件路径
        :return: 文件大小
        """
        try:
            return event_path.stat().st_size
        except OSError as err:
            logger.debug(f"读取目录监控文件大小失败: {event_path} - {err}")
            return None

    @staticmethod
    def _change_text(change_type: Change) -> str:
        """
        转换 watchfiles 事件类型为日志文案。
        :param change_type: watchfiles 变化类型
        :return: 事件描述
        """
        if change_type == Change.modified:
            return "修改"
        return "新增"
