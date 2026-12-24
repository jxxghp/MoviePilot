"""
时间与调度表达式工具，校验触发条件并计算下一次执行时间。
"""

import datetime
import random
from typing import List, Optional, Set, Tuple, Union

import pytz
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

# 标准 crontab 星期序号：0/7=周日、1=周一 … 6=周六。
_CRON_WEEKDAY_NAMES = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_CRON_WEEKDAY_NAME_INDEX = {name: index for index, name in enumerate(_CRON_WEEKDAY_NAMES)}


def _parse_cron_weekday_endpoint(value: str) -> Optional[int]:
    """
    解析星期字段的单个端点，返回标准 crontab 序号（0-7，7 保留为周日别名）。

    :param value: 数字（0-7）或英文缩写（sun-sat，大小写不敏感）
    :return: 0-7 的序号；无法识别时返回 None
    """
    token = str(value or "").strip().lower()
    if token.isdigit():
        number = int(token)
        return number if 0 <= number <= 7 else None
    return _CRON_WEEKDAY_NAME_INDEX.get(token)


def _expand_cron_weekday_token(token: str) -> Optional[List[int]]:
    """
    展开星期字段中的单个逗号分隔项为标准 crontab 序号列表（保留 7=周日别名）。

    支持 ``*``、``a``、``a-b`` 及 ``/step`` 步长，兼容 ``mon-sun`` 回绕范围；
    无法解析时返回 None，由调用方保留原表达式交给 CronTrigger 校验。

    :param token: 单个星期项，如 ``1``、``1-5``、``*/2``、``mon-fri``
    :return: 0-7 的序号列表；非法写法返回 None
    """
    step = 1
    range_part = token
    if "/" in token:
        range_part, step_text = token.split("/", 1)
        if not step_text.isdigit() or int(step_text) <= 0:
            return None
        step = int(step_text)

    low: Optional[int]
    high: Optional[int]
    if range_part == "*":
        low, high = 0, 7
    elif "-" in range_part:
        left, right = range_part.split("-", 1)
        low = _parse_cron_weekday_endpoint(left)
        high = _parse_cron_weekday_endpoint(right)
        if low is None or high is None:
            return None
    else:
        endpoint = _parse_cron_weekday_endpoint(range_part)
        if endpoint is None:
            return None
        # 裸值加步长（如 1/2）按该端点到周日的范围处理。
        low, high = endpoint, 7 if "/" in token else endpoint

    if low is None or high is None:
        return None
    if low <= high:
        return list(range(low, high + 1, step))
    # 兼容 mon-sun 这类回绕范围。
    return [*range(low, 8, step), *range(0, high + 1, step)]


def _standard_cron_weekday_to_apscheduler(expression: str) -> str:
    """
    将标准五段 cron 的星期段转换为 APScheduler 可正确解析的英文缩写集合。

    标准 crontab 的数字星期以 0/7=周日、1=周一 开头，而 APScheduler 3.x 的
    ``day_of_week`` 数字编号为 0=周一 … 6=周日，直接透传会让数字星期整体
    错位一天，且标准的 ``7``（周日）会被判定越界。这里把列表、范围与步长
    展开为无歧义的英文缩写；非标准或无法解析的表达式原样返回，交由
    ``CronTrigger`` 抛出原有校验错误。

    :param expression: 已做空白归一化的五段 cron 表达式
    :return: 仅星期段被替换为英文缩写的 cron 表达式
    """
    fields = expression.split()
    if len(fields) != 5 or fields[4] == "*":
        return expression

    weekdays: Set[int] = set()
    try:
        for token in fields[4].split(","):
            token = token.strip()
            if not token:
                return expression
            days = _expand_cron_weekday_token(token)
            if days is None:
                return expression
            weekdays.update(day % 7 for day in days)
    except (ValueError, TypeError):
        return expression

    if not weekdays:
        return expression
    names = ",".join(_CRON_WEEKDAY_NAMES[day] for day in sorted(weekdays))
    fields[4] = names
    return " ".join(fields)


class TimerUtils:
    """
    定时与时间差计算工具。
    """

    SCHEDULE_TRIGGER_TYPES = ("date", "cron")

    @staticmethod
    def normalize_schedule_trigger(
            trigger_type: str,
            trigger_value: str,
            timezone_name: str,
            require_future: bool = False,
    ) -> Tuple[str, str]:
        """
        校验并规范化单次时间或五段 cron 表达式。

        :param trigger_type: 触发类型，支持 date 或 cron
        :param trigger_value: 带时区或本地时间字符串，或五段 cron 表达式
        :param timezone_name: 无显式时区时使用的系统时区
        :param require_future: 单次任务是否必须安排在未来
        :return: 规范化后的触发类型和触发值
        """
        normalized_type = str(trigger_type or "").strip().lower()
        normalized_value = str(trigger_value or "").strip()
        if normalized_type not in TimerUtils.SCHEDULE_TRIGGER_TYPES:
            raise ValueError("trigger_type 仅支持 date 或 cron")
        if not normalized_value:
            raise ValueError("trigger 不能为空")

        timezone = pytz.timezone(timezone_name)
        if normalized_type == "cron":
            normalized_value = " ".join(normalized_value.split())
            if len(normalized_value.split()) != 5:
                raise ValueError("cron 必须是标准五段表达式：分 时 日 月 周")
            # 校验按 APScheduler 星期编号转换后进行，使标准 crontab 的 0/7=周日均可通过。
            CronTrigger.from_crontab(
                _standard_cron_weekday_to_apscheduler(normalized_value), timezone=timezone
            )
            return normalized_type, normalized_value

        try:
            run_at = datetime.datetime.fromisoformat(normalized_value)
        except ValueError as err:
            raise ValueError(
                "date 时间必须使用 ISO 8601 格式，例如 2026-07-19 20:30:00"
            ) from err
        if run_at.tzinfo is None:
            run_at = timezone.localize(run_at)
        else:
            run_at = run_at.astimezone(timezone)
        if require_future and run_at <= datetime.datetime.now(timezone):
            raise ValueError("单次任务的触发时间必须晚于当前时间")
        return normalized_type, run_at.isoformat(timespec="seconds")

    @staticmethod
    def build_schedule_trigger(
            trigger_type: str,
            trigger_value: str,
            timezone_name: str,
    ) -> Union[CronTrigger, DateTrigger]:
        """
        构建 APScheduler 单次或 cron 触发器。

        :param trigger_type: 触发类型，支持 date 或 cron
        :param trigger_value: 已配置的触发时间或 cron 表达式
        :param timezone_name: 调度器使用的系统时区
        :return: APScheduler 触发器
        """
        normalized_type, normalized_value = TimerUtils.normalize_schedule_trigger(
            trigger_type=trigger_type,
            trigger_value=trigger_value,
            timezone_name=timezone_name,
        )
        timezone = pytz.timezone(timezone_name)
        if normalized_type == "cron":
            apscheduler_value = _standard_cron_weekday_to_apscheduler(normalized_value)
            return CronTrigger.from_crontab(apscheduler_value, timezone=timezone)
        return DateTrigger(
            run_date=datetime.datetime.fromisoformat(normalized_value),
            timezone=timezone,
        )

    @staticmethod
    def get_schedule_next_run_time(
            trigger_type: str,
            trigger_value: str,
            timezone_name: str,
            now: Optional[datetime.datetime] = None,
    ) -> Optional[datetime.datetime]:
        """
        计算指定触发配置的下一次执行时间。

        :param trigger_type: 触发类型，支持 date 或 cron
        :param trigger_value: 已配置的触发时间或 cron 表达式
        :param timezone_name: 调度器使用的系统时区
        :param now: 可选的计算基准时间
        :return: 下一次执行时间，不再触发时返回 None
        """
        timezone = pytz.timezone(timezone_name)
        current_time = now or datetime.datetime.now(timezone)
        if current_time.tzinfo is None:
            current_time = timezone.localize(current_time)
        trigger = TimerUtils.build_schedule_trigger(
            trigger_type=trigger_type,
            trigger_value=trigger_value,
            timezone_name=timezone_name,
        )
        next_run_time: Optional[datetime.datetime] = trigger.get_next_fire_time(
            None, current_time
        )
        return next_run_time

    @staticmethod
    def random_scheduler(num_executions: int = 1,
                         begin_hour: int = 7,
                         end_hour: int = 23,
                         min_interval: int = 20,
                         max_interval: int = 40) -> List[datetime.datetime]:
        """
        按执行次数生成随机定时器。

        :param num_executions: 执行次数
        :param begin_hour: 开始时间
        :param end_hour: 结束时间
        :param min_interval: 最小间隔分钟
        :param max_interval: 最大间隔分钟
        """
        trigger: list[datetime.datetime] = []
        now = datetime.datetime.now()
        random_trigger = now.replace(hour=begin_hour, minute=0, second=0, microsecond=0)
        for _ in range(num_executions):
            interval_minutes = random.randint(min_interval, max_interval)
            random_interval = datetime.timedelta(minutes=interval_minutes)
            last_random_trigger = random_trigger
            random_trigger += random_interval
            if random_trigger.hour > end_hour \
                    or random_trigger.hour < last_random_trigger.hour:
                break
            trigger.append(random_trigger)

        return trigger

    @staticmethod
    def random_even_scheduler(num_executions: int = 1,
                              begin_hour: int = 7,
                              end_hour: int = 23) -> List[datetime.datetime]:
        """
        按执行次数尽可能平均生成随机定时器。

        :param num_executions: 执行次数
        :param begin_hour: 计划范围开始的小时数
        :param end_hour: 计划范围结束的小时数
        """
        trigger_times = []
        start_time = datetime.datetime.now().replace(hour=begin_hour, minute=0, second=0, microsecond=0)
        end_time = datetime.datetime.now().replace(hour=end_hour, minute=0, second=0, microsecond=0)

        total_minutes = int((end_time - start_time).total_seconds() / 60)
        segment_length = total_minutes // num_executions

        for i in range(num_executions):
            start_segment = segment_length * i
            end_segment = start_segment + segment_length
            minute = random.randint(start_segment, end_segment - 1)
            trigger_time = start_time + datetime.timedelta(minutes=minute)
            trigger_times.append(trigger_time)

        return trigger_times

    @staticmethod
    def time_difference(input_datetime: Optional[datetime.datetime]) -> str:
        """
        判断输入时间与当前的时间差，如果输入时间大于当前时间则返回时间差，否则返回空字符串。

        :param input_datetime: 目标时间；未提供时返回空字符串
        :return: 正向时间差文本，时间已过或未提供时为空字符串
        """
        if not input_datetime:
            return ""
        current_datetime = datetime.datetime.now(datetime.timezone.utc).astimezone()
        time_difference = input_datetime - current_datetime

        if time_difference.total_seconds() < 0:
            return ""

        days = time_difference.days
        hours, remainder = divmod(time_difference.seconds, 3600)
        minutes, second = divmod(remainder, 60)

        time_difference_string = ""
        if days > 0:
            time_difference_string += f"{days}天"
        if hours > 0:
            time_difference_string += f"{hours}小时"
        if minutes > 0:
            time_difference_string += f"{minutes}分钟"
        if not time_difference_string and second:
            time_difference_string = f"{second}秒"

        return time_difference_string

    @staticmethod
    def diff_minutes(input_datetime: Optional[datetime.datetime]) -> int:
        """
        计算当前时间与输入时间的分钟差。

        :param input_datetime: 比较时间；未提供时返回零
        :return: 当前时间相对输入时间的整分钟差
        """
        if not input_datetime:
            return 0
        time_difference = datetime.datetime.now() - input_datetime
        return int(time_difference.total_seconds() / 60)
