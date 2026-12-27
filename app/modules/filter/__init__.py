"""
按媒体条件和优先级规则筛选种子，协调 Rust 加速与 Python 回退。
"""

import re
from copy import deepcopy
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple, Union, cast

from pyparsing import ParseBaseException

from app.adapters.system import rust as rust_accel
from app.application.rules import BUILTIN_RULE_SET, RuleHelper, RuleParser, describe_rule_string_error
from app.domain.context import MediaInfo, TorrentInfo
from app.domain.filtering import parse_seeders
from app.domain.metainfo import MetaInfo, _rust_parse_options, clear_rust_parse_options_cache
from app.foundation import size as size_tools
from app.modules import _ModuleBase
from app.runtime.localization import LocaleHelper
from app.runtime.log import logger
from app.schemas.rule import FilterRuleGroup
from app.schemas.system import RuleTestLevel
from app.schemas.types import ModuleType, OtherModulesType, SystemConfigKey

# 大小规则使用 MiB，匹配时换算为种子大小的字节单位。
_SIZE_UNIT = 1024 * 1024


@lru_cache(maxsize=1024)
def _compile_ignorecase(pattern: str) -> re.Pattern[str]:
    """
    缓存过滤规则的忽略大小写正则，减少重复匹配的编译开销。

    :param pattern: 规则中的正则表达式
    :return: 编译后的正则对象
    :raises re.error: 正则表达式不合法
    """
    return re.compile(r"%s" % pattern, re.IGNORECASE)


def _regex_search(pattern: Union[str, int, float], content: str) -> bool:
    """
    按原有字符串插值语义执行正则匹配，同时复用已编译表达式。
    """
    return bool(_compile_ignorecase(str(pattern)).search(content))


@lru_cache(maxsize=256)
def _parse_size_range(size_range: str) -> Tuple[str, float, Optional[float]]:
    """
    将以 MiB 表示的大小规则解析为字节边界。

    :param size_range: a 和 >a 为下限，<a 为上限，a-b 为区间，均含边界
    :return: 操作符、下限字节数和可选上限字节数；未知格式的操作符为 unknown
    :raises ValueError: 数值或区间格式不合法
    """
    size_range = size_range.strip()
    if size_range.find("-") != -1:
        size_min, size_max = size_range.split("-")
        return "between", float(size_min.strip()) * _SIZE_UNIT, float(size_max.strip()) * _SIZE_UNIT
    if size_range.startswith(">"):
        return "gte", float(size_range[1:].strip()) * _SIZE_UNIT, None
    if size_range.startswith("<"):
        return "lte", 0, float(size_range[1:].strip()) * _SIZE_UNIT
    if re.fullmatch(r"\d+(?:\.\d+)?", size_range):
        return "gte", float(size_range) * _SIZE_UNIT, None
    return "unknown", 0, None


@lru_cache(maxsize=256)
def _parse_publish_time(publish_time: str) -> Tuple[float, ...]:
    """
    缓存发布时间规则的分钟数边界。

    :param publish_time: 单个数值表示最短发布时长，a-b 表示发布时长闭区间
    :return: 解析后的分钟数元组
    :raises ValueError: 边界不是有效数值
    """
    return tuple(float(t) for t in publish_time.split("-"))


class FilterModule(_ModuleBase):
    """
    过滤器模块，负责按内置和自定义规则筛选种子资源。
    """

    CONFIG_WATCH = {
        SystemConfigKey.CustomFilterRules.value,
        SystemConfigKey.CustomIdentifiers.value,
        SystemConfigKey.CustomReleaseGroups.value,
        SystemConfigKey.Customization.value,
    }

    # 保留一份只读内置规则定义，方便查询工具准确区分“内置规则”和“自定义规则”。
    builtin_rule_set: Dict[str, dict[str, Any]] = deepcopy(BUILTIN_RULE_SET)
    # 运行期规则集 = 内置规则 + 自定义规则覆盖。
    rule_set: Dict[str, dict[str, Any]] = {}

    def __init__(self) -> None:
        """
        初始化过滤器模块依赖的规则仓库。
        """
        super().__init__()
        self.rulehelper = RuleHelper()

    def init_module(self) -> None:
        """
        初始化过滤规则集，合并内置规则和用户自定义规则。
        """
        # 每次重载都先恢复为纯内置规则，避免旧的自定义规则残留在内存里。
        self.rule_set = deepcopy(self.builtin_rule_set)
        self.__init_custom_rules()

    def __init_custom_rules(self) -> None:
        """
        加载用户自定义规则，如跟内置规则冲突，以用户自定义规则为准。
        """
        custom_rules = self.rulehelper.get_custom_rules()
        for rule in custom_rules:
            logger.info(f"加载自定义规则 {rule.id} - {rule.name}")
            if rule.id:
                self.rule_set[rule.id] = rule.model_dump()

    @staticmethod
    def get_name() -> str:
        """
        获取模块名称。
        """
        return "过滤器"

    @staticmethod
    def get_type() -> ModuleType:
        """
        获取模块类型。
        """
        return ModuleType.Other

    @staticmethod
    def get_subtype() -> OtherModulesType:
        """
        获取模块子类型。
        """
        return OtherModulesType.Filter

    @staticmethod
    def get_priority() -> int:
        """
        获取模块优先级，数字越小优先级越高，只有同一接口下优先级才生效。
        """
        return 4

    def stop(self) -> None:
        """
        清理 Rust 元信息解析选项缓存，供下次初始化重新读取。
        """
        clear_rust_parse_options_cache()

    def test(self) -> Tuple[bool, str]:
        """
        过滤器不依赖外部服务，无需执行探测；模块运行即表示可用。

        :return: 成功结果与无需探测的说明
        """
        return True, "模块无需探测"

    def init_setting(self) -> Optional[Tuple[str, Union[str, bool]]]:
        """
        保留模块配置入口；过滤器没有独立启用配置，返回 None。
        """
        pass

    def filter_torrents(self, rule_groups: List[str],
                        torrent_list: List[TorrentInfo],
                        mediainfo: Optional[MediaInfo] = None) -> List[TorrentInfo]:
        """
        按规则组依次筛选种子，并在原种子对象上写入优先级。

        优先调用 Rust 加速；加速不可用时回退到 Python。每组只接收上一组留下的种子，
        后续组可覆盖优先级。规则表达式或正则无效时，解析异常向调用方传播。

        :param rule_groups: 按执行顺序排列的规则组名称
        :param torrent_list: 待过滤种子；命中时原对象的 pri_order 会被更新
        :param mediainfo: 用于选择规则组和匹配 TMDB 条件的媒体信息，可为空
        :return: 保留的原种子对象列表；未指定或未找到规则组时返回原列表
        """
        if not rule_groups:
            return torrent_list
        groups = self.rulehelper.get_rule_group_by_media(media=mediainfo, group_names=rule_groups)
        if groups:
            group_defs: list[dict[str, Any]] = [
                group.model_dump() if hasattr(group, "model_dump") else vars(group)
                for group in groups
            ]
            active_rules = self.__active_rules(group_defs)
            matched_orders = rust_accel.filter_torrents(
                groups=group_defs,
                torrent_list=torrent_list,
                rule_set=active_rules,
                mediainfo=mediainfo,
                metainfo_options=(
                    _rust_parse_options() if any(rule.get("size_range") for rule in active_rules.values()) else None
                ),
            )
            if matched_orders is None:
                return self.__filter_torrents_with_python(
                    groups=group_defs,
                    torrent_list=torrent_list,
                    mediainfo=mediainfo
                )
            parsed_orders, traces = self.__parse_rust_filter_result(matched_orders)
            self.__log_rust_filter_traces(traces)
            ret_torrents: list[TorrentInfo] = []
            for index, pri_order in parsed_orders:
                torrent = torrent_list[index]
                torrent.pri_order = pri_order
                ret_torrents.append(torrent)
            return ret_torrents
        return torrent_list

    def trace_filter_rule(
        self, rule_group: FilterRuleGroup, torrent: TorrentInfo, mediainfo: MediaInfo,
    ) -> list[RuleTestLevel]:
        """
        使用 Python 过滤路径解释一条测试资源，复用已读取的规则组和当前规则定义。

        :param rule_group: 保存的规则组快照
        :param torrent: 独立的测试资源，命中时更新其优先级
        :param mediainfo: 决定规则组适用范围及 TMDB 条件的媒体
        :return: 每档的实际求值明细，未执行的档位标记跳过
        """
        if not rule_group.rule_string:
            return []
        expressions = [level.strip() for level in rule_group.rule_string.split(">")]
        if not self.rulehelper.applicable_groups(mediainfo, [rule_group]):
            reason = LocaleHelper.translate_text("媒体类型或分类不适用")
            return [
                RuleTestLevel(priority=index, expression=level, status="skipped", reason=reason)
                for index, level in enumerate(expressions, 1)
            ]
        levels: list[RuleTestLevel] = []
        self.__get_order(torrent, expressions, mediainfo, RuleParser(), {}, levels)
        return levels

    @staticmethod
    def __parse_rust_filter_result(
            result: object,
    ) -> Tuple[list[tuple[int, int]], list[Any]]:
        """
        兼容新旧 Rust 过滤返回值，统一拆出匹配结果和调试日志。
        """
        if (
                isinstance(result, tuple)
                and len(result) == 2
                and isinstance(result[1], list)
        ):
            orders, traces = result
            parsed_orders = [
                (int(item[0]), int(item[1]))
                for item in orders
                if isinstance(item, (tuple, list)) and len(item) == 2
            ]
            parsed_traces = list(traces)
            return parsed_orders, parsed_traces
        if isinstance(result, list):
            parsed_orders = [
                (int(item[0]), int(item[1]))
                for item in result
                if isinstance(item, (tuple, list)) and len(item) == 2
            ]
            return parsed_orders, []
        return [], []

    @staticmethod
    def __log_rust_filter_traces(traces: list[Any]) -> None:
        """
        输出 Rust 过滤路径返回的规则级调试日志。
        """
        for trace in traces:
            logger.debug(trace)

    def __filter_torrents_with_python(self, groups: List[dict[str, Any]],
                                      torrent_list: List[TorrentInfo],
                                      mediainfo: Optional[MediaInfo] = None) -> List[TorrentInfo]:
        """
        依次执行规则组，复用本次调用的表达式解析缓存。

        每组只筛选上一组结果；一旦结果为空便停止。命中规则会修改原种子的优先级。
        """
        ret_torrents = torrent_list
        parser = RuleParser()
        parsed_rule_cache: Dict[str, Union[list[object], str]] = {}
        for group in groups:
            rule_string = group.get("rule_string")
            if not rule_string:
                continue
            ret_torrents = self.__filter_torrents(
                rule_string=rule_string,
                rule_name=group.get("name") or rule_string,
                torrent_list=ret_torrents,
                mediainfo=mediainfo,
                parser=parser,
                parsed_rule_cache=parsed_rule_cache,
            )
            if not ret_torrents:
                break
        return ret_torrents

    def __active_rules(self, groups: List[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """
        只向 Rust 传递本次使用的规则，避免未引用的区间触发整批回退。

        :param groups: 按媒体范围筛选后的规则组
        :return: 兼容旧扩展的规则快照，单值大小改写为等价的含边界下限
        """
        rule_ids = set()
        for group in groups:
            rule_string = group.get("rule_string")
            if rule_string:
                rule_ids.update(re.findall(r"[A-Za-z][A-Za-z0-9]*|[0-9]+[A-Za-z][A-Za-z0-9]*", rule_string))
        active = {}
        for rule_id in rule_ids:
            rule = self.rule_set.get(rule_id)
            if rule is None:
                continue
            size = str(rule.get("size_range") or "").strip()
            if re.fullmatch(r"\d+(?:\.\d+)?", size):
                rule = {**rule, "size_range": f">{size}"}
            active[rule_id] = rule
        return active

    def __filter_torrents(self, rule_string: str, rule_name: str,
                          torrent_list: List[TorrentInfo],
                          mediainfo: Optional[MediaInfo],
                          parser: RuleParser,
                          parsed_rule_cache: Dict[str, Any]) -> List[TorrentInfo]:
        """
        筛选命中任一优先级层级的种子，并保留输入顺序。

        每个种子的优先级由第一个命中的层级决定；解析结果复用调用方提供的缓存。

        :raises ValueError: 实际执行的层级无法解析，说明中保留规则组及完整无效 ID
        """
        if not torrent_list:
            return []
        # 只拆分一次规则层级；具体层级仍延迟到真正需要匹配时解析。
        rule_groups = [rule_group.strip() for rule_group in rule_string.split('>')]
        ret_torrents = []
        try:
            for torrent in torrent_list:
                if not self.__get_order(torrent, rule_groups, mediainfo, parser, parsed_rule_cache):
                    logger.debug(f"种子 {torrent.site_name} - {torrent.title} {torrent.description or ''} "
                                 f"不匹配 {rule_name} 过滤规则")
                    continue
                ret_torrents.append(torrent)
        except ParseBaseException as error:
            # 只在实际解析失败后补充定位，不能预解析未执行的低优先级层级。
            issue = describe_rule_string_error(error.pstr, self.rule_set)
            detail = str(issue) if issue is not None else "规则表达式语法错误"
            raise ValueError(f"过滤规则组 {rule_name!r} 配置错误：{detail}") from error

        return ret_torrents

    def __get_order(self, torrent: TorrentInfo, rule_groups: List[str],
                    mediainfo: Optional[MediaInfo], parser: RuleParser,
                    parsed_rule_cache: Dict[str, Any],
                    levels: Optional[list[RuleTestLevel]] = None) -> Optional[TorrentInfo]:
        """
        按层级顺序匹配种子，在原对象上记录首个命中的优先级。

        首层优先级为 100，后续每层减 1；数值越大越优先。

        :param levels: 仅规则测试提供的明细列表，首档命中后只记录跳过，不再解析后续表达式
        :return: 命中的原种子对象；没有命中时返回 None
        """
        for priority, rule_group in enumerate(rule_groups, 1):
            parsed_group = self.__parse_rule_group(rule_group, parser, parsed_rule_cache)
            details: Optional[dict[str, str]] = {} if levels is not None else None
            matched = self.__match_group(torrent, parsed_group, mediainfo, details)
            if levels is not None and details is not None:
                separator = ", " if LocaleHelper.get_current_locale() == "en-US" else "，"
                levels.append(RuleTestLevel(
                    priority=priority,
                    expression=rule_group,
                    status="matched" if matched else "failed",
                    reason=separator.join(f"{name} {LocaleHelper.translate_text(reason)}" for name, reason in details.items()),
                    rule_ids=list(details),
                ))
            if not matched:
                continue
            logger.debug(f"种子 {torrent.site_name} - {torrent.title} 优先级为 {priority}")
            torrent.pri_order = 101 - priority
            if levels is not None:
                skipped_reason = f"P{priority} {LocaleHelper.translate_text('已命中')}"
                levels.extend(
                    RuleTestLevel(priority=index, expression=level, status="skipped", reason=skipped_reason)
                    for index, level in enumerate(rule_groups[priority:], priority + 1)
                )
            return torrent
        return None

    @staticmethod
    def __parse_rule_group(rule_group: str, parser: RuleParser,
                           parsed_rule_cache: Dict[str, Any]) -> Any:
        """
        解析单个优先级层级，并将结果写入调用方缓存。

        以层级表达式为缓存键，使同一次筛选中的不同规则组可复用解析结果。
        """
        if rule_group not in parsed_rule_cache:
            parsed_rule_cache[rule_group] = parser.parse(rule_group).as_list()[0]
        return parsed_rule_cache[rule_group]

    def __match_group(self, torrent: TorrentInfo, rule_group: Any,
                      mediainfo: Optional[MediaInfo], details: Optional[dict[str, str]] = None) -> Optional[bool]:
        """
        递归计算规则项以及 not、and、or 组成的布尔表达式。

        :param details: 按求值顺序记录实际执行的规则，短路分支没有记录
        :return: 合法表达式的匹配结果；未识别的表达式结构可能返回 None
        """
        if not isinstance(rule_group, list):
            matched, reason = self.__match_rule(torrent, rule_group, mediainfo)
            if details is not None:
                details[rule_group] = reason
            return matched
        if not rule_group:
            return False
        if len(rule_group) == 1:
            return self.__match_group(torrent, rule_group[0], mediainfo, details)
        elif rule_group[0] == "not":
            return not self.__match_group(torrent, rule_group[1:], mediainfo, details)
        elif rule_group[1] == "and":
            return self.__match_group(torrent, rule_group[0], mediainfo, details) \
                and self.__match_group(torrent, rule_group[2:], mediainfo, details)
        elif rule_group[1] == "or":
            return self.__match_group(torrent, rule_group[0], mediainfo, details) \
                or self.__match_group(torrent, rule_group[2:], mediainfo, details)
        return None

    def __match_rule(self, torrent: TorrentInfo, rule_name: str,
                     mediainfo: Optional[MediaInfo]) -> tuple[bool, str]:
        """
        匹配单条规则的媒体条件、文本、大小、做种人数和发布时间。

        TMDB 条件命中时直接通过，不再检查该规则的其他条件。否则逐项过滤：
        包含项至少命中一个，排除项不能命中；下载流量倍率要求完全相等。
        默认匹配标题、副标题和标签；指定字段没有可用值时仍回退到默认匹配内容。

        :return: 原子规则匹配结果和判定原因，取反及组合逻辑由上层处理
        """
        rule = self.rule_set.get(rule_name)
        if not rule:
            logger.debug(f"规则 {rule_name} 不存在")
            return False, "规则不存在"
        tmdb = rule.get("tmdb")
        if tmdb and self.__match_tmdb(tmdb, mediainfo):
            logger.debug(f"种子 {torrent.site_name} - {torrent.title} 符合 {rule_name} 的TMDB规则，匹配成功")
            return True, "命中 TMDB 条件"
        content = f"{torrent.title} {torrent.description} {' '.join(torrent.labels or [])}"
        match_content: list[str] = []
        matchs = rule.get("match") or []
        if matchs:
            for match in matchs:
                if not hasattr(torrent, match):
                    continue
                match_value = getattr(torrent, match)
                if not match_value:
                    continue
                if isinstance(match_value, list):
                    match_content.extend(str(value) for value in match_value)
                else:
                    match_content.append(str(match_value))
        if match_content:
            content = " ".join(match_content)
        includes = rule.get("include") or []
        if not isinstance(includes, list):
            includes = [includes]
        excludes = rule.get("exclude") or []
        if not isinstance(excludes, list):
            excludes = [excludes]
        size_range = rule.get("size_range")
        seeders = rule.get("seeders")
        downloadvolumefactor = rule.get("downloadvolumefactor")
        pubdate = cast(str, rule.get("publish_time") or "")
        if includes and not any(_regex_search(include, content) for include in includes):
            logger.debug(f"种子 {torrent.site_name} - {torrent.title} 不包含任何项 {includes}")
            return False, "未命中包含条件"
        for exclude in excludes:
            if _regex_search(exclude, content):
                logger.debug(f"种子 {torrent.site_name} - {torrent.title} 包含 {exclude}")
                return False, "命中排除条件"
        if size_range:
            if not self.__match_size(torrent, size_range):
                logger.debug(f"种子 {torrent.site_name} - {torrent.title} 大小 "
                             f"{size_tools.format_compact_size(torrent.size)} 不在范围 {size_range}MB")
                return False, "单集大小不在允许范围内"
        if seeders:
            matched, reason = self.__match_seeders(torrent, str(seeders))
            if not matched:
                return False, reason
        if downloadvolumefactor is not None:
            if torrent.downloadvolumefactor != downloadvolumefactor:
                logger.debug(
                    f"种子 {torrent.site_name} - {torrent.title} FREE值 {torrent.downloadvolumefactor} 不是 {downloadvolumefactor}")
                return False, "下载计费倍率不符"
        if pubdate:
            pub_minutes = torrent.pub_minutes()
            pub_times = _parse_publish_time(pubdate)
            if len(pub_times) == 1:
                if pub_minutes < pub_times[0]:
                    logger.debug(
                        f"种子 {torrent.site_name} - {torrent.title} 发布时间 {pub_minutes} 小于 {pub_times[0]}")
                    return False, "发布时长不足"
            else:
                if not (pub_times[0] <= pub_minutes <= pub_times[1]):
                    logger.debug(
                        f"种子 {torrent.site_name} - {torrent.title} 发布时间 {pub_minutes} 不在 {pub_times[0]}-{pub_times[1]} 时间区间")
                    return False, "发布时长不在允许范围内"

        return True, "命中"

    @staticmethod
    def __match_seeders(torrent: TorrentInfo, seeders: str) -> tuple[bool, str]:
        """
        按做种人数下限或含边界区间判断资源并返回失败原因。

        :param torrent: 当前候选种子
        :param seeders: 最小人数或闭区间配置
        :return: 是否命中及可供逐档解释的中文原因
        """
        minimum, maximum = parse_seeders(seeders)
        if torrent.seeders < minimum:
            logger.debug(f"种子 {torrent.site_name} - {torrent.title} 做种人数 {torrent.seeders} 低于规则 {seeders}")
            return False, "做种人数不足"
        if maximum is not None and torrent.seeders > maximum:
            logger.debug(f"种子 {torrent.site_name} - {torrent.title} 做种人数 {torrent.seeders} 高于规则 {seeders}")
            return False, "做种人数超过上限"
        return True, "命中"

    @staticmethod
    def __match_tmdb(tmdb: dict[str, Any], mediainfo: Optional[MediaInfo]) -> bool:
        """
        检查媒体属性是否满足规则中的全部非空 TMDB 条件。

        忽略大小写，逗号分隔条件的候选值；制作国家读取 iso_3166_1 字段。

        :return: 每个条件与对应媒体属性至少有一个值相交时返回 True；没有媒体信息时返回 False
        """

        def __get_media_value(key: str) -> Any:
            """
            读取过滤表达式需要的媒体属性，并沿用无效属性的回退行为。
            """
            try:
                return getattr(mediainfo, key)
            except ValueError:
                return ""

        if not mediainfo:
            return False

        for attr, value in tmdb.items():
            if not value:
                continue
            info_value = __get_media_value(attr)
            if not info_value:
                return False
            elif attr == "production_countries":
                info_values = [str(val.get("iso_3166_1")).upper() for val in info_value]
            else:
                if isinstance(info_value, list):
                    info_values = [str(val).upper() for val in info_value]
                else:
                    info_values = [str(info_value).upper()]
            if value.find(",") != -1:
                values = [str(val).upper() for val in value.split(",") if val]
            else:
                values = [str(value).upper()]
            if not set(values).intersection(set(info_values)):
                return False

        return True

    @staticmethod
    def __match_size(torrent: TorrentInfo, size_range: str) -> bool:
        """
        按单集平均字节数匹配以 MiB 配置的大小边界。

        :param torrent: 待判断种子；根据标题和副标题解析集数，无法识别时按 1 集计算
        :param size_range: a、a-b、>a 或 <a；全部包含边界，空规则不限制大小
        :return: 大小符合规则时返回 True，未知规则格式返回 False
        """
        if not size_range:
            return True
        meta = MetaInfo(title=torrent.title or "", subtitle=torrent.description)
        episode_count = meta.total_episode or 1
        torrent_size = torrent.size / episode_count
        size_rule, size_min, size_max = _parse_size_range(size_range)
        if size_rule == "between":
            if size_max is not None and size_min <= torrent_size <= size_max:
                return True
        elif size_rule == "gte":
            if torrent_size >= size_min:
                return True
        elif size_rule == "lte":
            if size_max is not None and torrent_size <= size_max:
                return True
        return False
