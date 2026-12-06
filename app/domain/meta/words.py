"""
解析和应用自定义识别词，处理替换、屏蔽与偏移规则。
"""

import ast
import importlib
import logging
import operator
import re as std_re
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from functools import lru_cache
from typing import Any, Callable, List, Optional, Tuple

import cn2an
import regex as re

from app.foundation.singleton import Singleton

_custom_words_provider: Callable[[], object] = lambda: ()
# 标准库正则解析器仅用于推导预检字面量；为私有模块且无类型存根，按需动态加载
std_re_parser: Any = importlib.import_module("re._parser")
std_re_constants: Any = importlib.import_module("re._constants")
logger = logging.getLogger(__name__)


def configure_custom_words_provider(provider: Callable[[], object]) -> None:
    """
    注入用户识别词来源，领域层只负责解析和应用规则。
    """
    global _custom_words_provider
    _custom_words_provider = provider


def get_custom_words() -> object:
    """
    返回当前自定义识别词原始配置。
    """
    return _custom_words_provider()


# 在临时或订阅自定义识别词中按行引用全局自定义识别词的占位符
GLOBAL_CUSTOM_WORDS_TOKEN = "@global"


def is_global_custom_words_token(word: object) -> bool:
    """
    判断识别词条目是否为引用全局自定义识别词的占位符。

    忽略首尾空白字符与大小写，兼容不同平台的换行切分结果。

    :param word: 待检查的单行识别词对象
    :return: 匹配 ``@global`` 占位符时返回 True
    """
    return (
        isinstance(word, str)
        and "@" in word
        and word.strip().lower() == GLOBAL_CUSTOM_WORDS_TOKEN
    )


def normalize_global_custom_words(configured_words: object) -> List[str]:
    """
    将原始全局自定义识别词配置收窄为有效字符串列表，并剔除误写入的全局占位符以防递归展开。

    :param configured_words: 系统配置提供的原始全局识别词对象
    :return: 过滤后的全局自定义识别词列表
    """
    if not isinstance(configured_words, list):
        return []
    return [
        word
        for word in configured_words
        if isinstance(word, str) and not is_global_custom_words_token(word)
    ]


def resolve_custom_words(
    custom_words: Optional[List[str]] = None,
    global_words: Optional[List[str]] = None,
) -> List[str]:
    """
    解析本次识别实际生效的自定义识别词有序列表。

    当 ``custom_words`` 为 ``None`` 或空列表时沿用全局自定义识别词；当 ``custom_words`` 非空时默认独立覆盖全局规则，
    若其中包含 ``@global`` 占位符行，则在该行位置原地展开全局自定义识别词，重复占位符仅首次展开以避免重复偏移。

    :param custom_words: 调用方传入的临时或订阅自定义识别词列表
    :param global_words: 已预取的全局识别词列表；未提供时实时读取当前全局配置
    :return: 按实际执行顺序展开后的自定义识别词列表
    """
    resolved_global = (
        normalize_global_custom_words(get_custom_words())
        if global_words is None
        else normalize_global_custom_words(global_words)
    )
    if not custom_words:
        return resolved_global
    if not any(is_global_custom_words_token(word) for word in custom_words):
        return list(custom_words)
    merged: List[str] = []
    expanded = False
    for word in custom_words:
        if is_global_custom_words_token(word):
            if not expanded:
                merged.extend(resolved_global)
                expanded = True
            continue
        merged.append(word)
    return merged


_COMBINED_WORD_RE = re.compile(r'^\s*(.*?)\s*=>\s*(.*?)\s*&&\s*(.*?)\s*<>\s*(.*?)\s*>>\s*(.*?)\s*$')
_LEADING_ZERO_RE = re.compile(r"^0+")
_EP_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])EP(?![A-Za-z0-9_])")
_IMPLICIT_EP_EXPRESSION_RE = re.compile(r"(?:\d|\))\s*EP|EP\s*(?:\d|\()")
_SUBTITLE_EPISODE_RANGE_RE = re.compile(
    r"(?<!\d)\[?\s*(?P<begin>\d{1,4})\s*-\s*(?P<end>\d{1,4})\s*"
    r"(?:(?:Fin|End)(?![a-z0-9])|完结(?![\u4e00-\u9fff]))"
    r"(?:\s*\](?!\d)|(?!\s*(?:\]\d|\d))\s*)",
    re.IGNORECASE,
)
_SUBTITLE_EPISODE_RE = re.compile(
    r"(?<![全共])(?P<episode>[0-9一二三四五六七八九十百零]+)\s*[集话話期幕](?!\s*[全共])",
    re.IGNORECASE,
)
_SUBTITLE_EPISODE_TITLE_RE = re.compile(
    r"(?<![A-Za-z0-9_])Episode\s+(?P<episode>\d{1,4})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_SUBTITLE_EPISODE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:EP|E)(?P<episode>\d{1,4})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_EPISODE_OFFSET_OPS: dict[
    type[ast.operator], Callable[[int | float, int | float], int | float]
] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_EPISODE_OFFSET_UNARY_OPS: dict[
    type[ast.unaryop], Callable[[int | float], int | float]
] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


_EPISODE_NUM_RE = re.compile(r'[0-9一二三四五六七八九十]+')


@lru_cache(maxsize=8192)
def _compile_custom_word_regex(pattern: str) -> re.Pattern[str]:
    """
    编译自定义识别词正则，缓存重复识别链路中反复使用的同一规则。
    """
    return re.compile(pattern)


@dataclass(frozen=True, slots=True)
class _CompiledWordRule:
    """
    预解析并预编译的单条自定义识别词规则，避免每次识别重复拆串和触发正则 LRU 颠簸。
    """

    raw: str
    kind: str
    pattern_text: str = ""
    replace_text: str = ""
    replace_re: Optional[re.Pattern[str]] = None
    front_text: str = ""
    back_text: str = ""
    offset_expr: str = ""
    front_re: Optional[re.Pattern[str]] = None
    back_re: Optional[re.Pattern[str]] = None
    span_re: Optional[re.Pattern[str]] = None
    offset_re: Optional[re.Pattern[str]] = None
    error_stage: Optional[str] = None
    error_message: Optional[str] = None
    # 替换正则命中所必需的字面量集合（任一出现即可能命中）；None 表示无法安全推导，始终执行正则
    required_literals: Optional[tuple[str, ...]] = None
    required_ignorecase: bool = False


# regex 独有、但标准库解析器会静默当作字面量的语法：模糊匹配 {e<=1}、POSIX 字符类 [[:alpha:]]
_UNSAFE_PREFILTER_SYNTAX_RE = std_re.compile(r"\{(?!\d*(?:,\d*)?\})|\[\[|\[:")
# 可能被 regex 忽略大小写折叠到 ASCII 字母的非 ASCII 字符，预检前统一折叠，宁可多放行也不误跳过
_PREFILTER_CASE_FOLD = str.maketrans({"\u017f": "s", "\u212a": "k", "\u0131": "i", "\u0130": "i"})
_MIN_PREFILTER_LITERAL = 2
_REPEAT_OPS = (std_re_constants.MAX_REPEAT, std_re_constants.MIN_REPEAT, std_re_constants.POSSESSIVE_REPEAT)


def _fold_for_prefilter(text: str) -> str:
    """
    按预检口径折叠大小写：先折叠特殊字符再转小写，覆盖 regex 忽略大小写时可匹配到 ASCII 字母的全部情形。
    """
    return text.translate(_PREFILTER_CASE_FOLD).lower()


def _prefilter_char_allowed(char: str, ignorecase: bool) -> bool:
    """
    忽略大小写时只接受 ASCII 或无大小写区分的字符（中日文、数字、标点），避免 Unicode 折叠差异导致误跳过。
    """
    return not ignorecase or char.isascii() or char.lower() == char.upper() == char


def _best_required_literals(items: list[tuple[Any, Any]], ignorecase: bool) -> Optional[tuple[str, ...]]:
    """
    在一段已解析的正则序列中选出最有区分度的必需字面量集合：连续字面量取单值，分支取各分支的并集。
    """
    candidates: list[tuple[str, ...]] = []
    run: list[str] = []

    def flush() -> None:
        if run:
            candidates.append(("".join(run),))
            run.clear()

    def walk(seq: list[tuple[Any, Any]]) -> None:
        for op, av in seq:
            if op is std_re_constants.LITERAL and _prefilter_char_allowed(chr(av), ignorecase):
                run.append(chr(av))
            elif op is std_re_constants.AT:
                continue  # 零宽锚点不消耗字符，两侧字面量在文本中仍相邻
            elif op is std_re_constants.SUBPATTERN and not av[1] and not av[2]:
                walk(av[3])  # 不改局部 flag 的分组内容同样必需且连续
            elif op is std_re_constants.BRANCH:
                flush()
                merged: list[str] = []
                for alternative in av[1]:
                    required = _best_required_literals(alternative, ignorecase)
                    if required is None:
                        merged = []
                        break
                    merged.extend(required)
                if merged:
                    candidates.append(tuple(dict.fromkeys(merged)))
            elif op in _REPEAT_OPS and av[0] >= 1:
                flush()
                required = _best_required_literals(av[2], ignorecase)
                if required is not None:
                    candidates.append(required)
            else:
                flush()

    walk(items)
    flush()
    usable = [item for item in candidates if min(len(text) for text in item) >= _MIN_PREFILTER_LITERAL]
    if not usable:
        return None
    return max(usable, key=lambda item: (min(len(text) for text in item), -len(item)))


@lru_cache(maxsize=8192)
def _required_literals_for_pattern(pattern: str) -> tuple[Optional[tuple[str, ...]], bool]:
    """
    推导替换正则命中所必需的字面量；仅在标准库与 regex 对该写法语义一致时返回，否则放弃预检。
    """
    if _UNSAFE_PREFILTER_SYNTAX_RE.search(pattern):
        return None, False
    try:
        parsed = std_re_parser.parse(pattern)
    except Exception:  # pylint: disable=broad-exception-caught
        return None, False
    flags = parsed.state.flags
    if flags & (std_re_constants.SRE_FLAG_VERBOSE | std_re_constants.SRE_FLAG_LOCALE):
        return None, False
    ignorecase = bool(flags & std_re_constants.SRE_FLAG_IGNORECASE)
    required = _best_required_literals(parsed.data, ignorecase)
    if required is None:
        return None, False
    if ignorecase:
        required = tuple(dict.fromkeys(_fold_for_prefilter(text) for text in required))
    return required, ignorecase


def _attach_prefilter(rule: _CompiledWordRule) -> _CompiledWordRule:
    """
    为可安全预检的替换类规则附加必需字面量；含替换/解析错误的规则保持逐次执行以保留告警。
    """
    if rule.replace_re is None or rule.error_stage in ("parse", "replace"):
        return rule
    required, ignorecase = _required_literals_for_pattern(rule.pattern_text)
    if required is None:
        return rule
    return dataclass_replace(rule, required_literals=required, required_ignorecase=ignorecase)


def _compile_offset_regexes(
    front: str,
    back: str,
) -> tuple[
    Optional[re.Pattern[str]],
    Optional[re.Pattern[str]],
    Optional[re.Pattern[str]],
    Optional[re.Pattern[str]],
    Optional[str],
]:
    """
    预编译集数偏移规则所需的前后定位与区间正则；非法正则返回错误说明供执行期告警。
    """
    try:
        front_re = _compile_custom_word_regex(r'%s' % front) if front else None
        back_re = _compile_custom_word_regex(r'%s' % back) if back else None
        if front and back:
            span_re = _compile_custom_word_regex(r'(?:%s)(?P<mid>.*?)(?:%s)' % (front, back))
            return front_re, back_re, span_re, None, None
        offset_re = _compile_custom_word_regex(
            r'(?<=%s.*?)[0-9一二三四五六七八九十]+(?=.*?%s)' % (front, back)
        )
        return front_re, back_re, None, offset_re, None
    except Exception as err:
        return None, None, None, None, str(err)


def _compile_single_word_rule(word: str) -> Optional[_CompiledWordRule]:
    """
    把单行自定义识别词解析并预编译为不可变规则对象，跳过空行与注释行。
    """
    if not word or word.startswith("#"):
        return None
    try:
        parsed = WordsMatcher._parse_word(word)  # pylint: disable=protected-access
    except Exception as err:
        return _CompiledWordRule(
            raw=word,
            kind="invalid",
            error_stage="parse",
            error_message=str(err),
        )
    if not parsed:
        return None
    word_type, params = parsed
    if word_type == "replace_and_offset":
        thc, bthc, pyq, pyh, offsets = params
        try:
            replace_re = _compile_custom_word_regex(r'%s' % thc)
        except Exception as err:
            return _CompiledWordRule(
                raw=word,
                kind=word_type,
                pattern_text=thc,
                replace_text=bthc,
                front_text=pyq,
                back_text=pyh,
                offset_expr=offsets,
                error_stage="replace",
                error_message=str(err),
            )
        front_re, back_re, span_re, offset_re, offset_err = _compile_offset_regexes(pyq, pyh)
        return _attach_prefilter(_CompiledWordRule(
            raw=word,
            kind=word_type,
            pattern_text=thc,
            replace_text=bthc,
            replace_re=replace_re,
            front_text=pyq,
            back_text=pyh,
            offset_expr=offsets,
            front_re=front_re,
            back_re=back_re,
            span_re=span_re,
            offset_re=offset_re,
            error_stage="offset" if offset_err else None,
            error_message=offset_err,
        ))
    if word_type in ("replace", "block"):
        pattern_text = params[0]
        replace_text = params[1] if word_type == "replace" else ""
        try:
            replace_re = _compile_custom_word_regex(r'%s' % pattern_text)
        except Exception as err:
            return _CompiledWordRule(
                raw=word,
                kind=word_type,
                pattern_text=pattern_text,
                replace_text=replace_text,
                error_stage="replace",
                error_message=str(err),
            )
        return _attach_prefilter(_CompiledWordRule(
            raw=word,
            kind=word_type,
            pattern_text=pattern_text,
            replace_text=replace_text,
            replace_re=replace_re,
        ))
    pyq, pyh, offsets = params
    front_re, back_re, span_re, offset_re, offset_err = _compile_offset_regexes(pyq, pyh)
    return _CompiledWordRule(
        raw=word,
        kind="offset",
        front_text=pyq,
        back_text=pyh,
        offset_expr=offsets,
        front_re=front_re,
        back_re=back_re,
        span_re=span_re,
        offset_re=offset_re,
        error_stage="offset" if offset_err else None,
        error_message=offset_err,
    )


class _CompiledWordsBundle:
    """
    对应一组已解析识别词列表的预编译规则束及有界结果缓存。

    结果缓存随规则束生命周期绑定：规则变更后会命中新规则束，不会读取旧规则结果；
    仅缓存无告警/无异常的纯净结果，保证非法规则仍按原语义记录警告日志。
    """

    __slots__ = ("has_errors", "rules", "_prepare_cached")

    def __init__(self, rules: tuple[_CompiledWordRule, ...]) -> None:
        """
        保存预编译规则并初始化绑定到该规则束的有界标题结果缓存。
        """
        self.rules = rules
        self.has_errors = any(rule.error_stage is not None for rule in rules)
        self._prepare_cached = lru_cache(maxsize=1024)(self._run_pure)

    def _run_pure(
        self,
        title: str,
        subtitle: Optional[str],
    ) -> tuple[str, Optional[str], tuple[str, ...]]:
        """
        对单条标题和副标题执行全部预编译规则并返回不可变结果，供有界缓存安全复用。
        """
        parsed_title, parsed_subtitle, applied, _ = WordsMatcher._apply_compiled_rules(  # pylint: disable=protected-access
            title,
            subtitle,
            self.rules,
        )
        return parsed_title, parsed_subtitle, tuple(applied)

    def prepare(
        self,
        title: str,
        subtitle: Optional[str],
    ) -> Tuple[str, Optional[str], List[str]]:
        """
        执行规则束预处理；纯净规则束复用有界标题缓存，含非法规则时逐次执行以保留告警。
        """
        if not self.rules:
            return title, subtitle, []
        if not self.has_errors:
            parsed_title, parsed_subtitle, applied_tuple = self._prepare_cached(title, subtitle)
            return parsed_title, parsed_subtitle, list(applied_tuple)
        parsed_title, parsed_subtitle, applied, _ = WordsMatcher._apply_compiled_rules(  # pylint: disable=protected-access
            title,
            subtitle,
            self.rules,
        )
        return parsed_title, parsed_subtitle, applied


@lru_cache(maxsize=32)
def _compile_words_bundle(words: tuple[str, ...]) -> _CompiledWordsBundle:
    """
    将展开后的识别词元组编译为可复用的规则束，避免大规则表（>1024 条）反复编译。
    """
    compiled = tuple(
        rule
        for word in words
        if (rule := _compile_single_word_rule(word)) is not None
    )
    return _CompiledWordsBundle(compiled)


def clear_custom_words_cache() -> None:
    """
    清空自定义识别词规则束、单条正则编译与字面量预检缓存。
    """
    _compile_words_bundle.cache_clear()
    _compile_custom_word_regex.cache_clear()
    _required_literals_for_pattern.cache_clear()


def calculate_episode_offset(offset: str, episode: int) -> int:
    """
    按白名单算术语法计算集数偏移，避免执行任意表达式。
    """
    if _IMPLICIT_EP_EXPRESSION_RE.search(offset):
        raise ValueError("EP 表达式不支持省略运算符")
    expression, replace_count = _EP_TOKEN_RE.subn(str(episode), offset)
    if "EP" in offset and replace_count == 0:
        raise ValueError("EP 占位符格式不正确")
    tree = ast.parse(expression, mode="eval")
    return int(_evaluate_episode_offset_node(tree.body))


def _evaluate_episode_offset_node(node: ast.AST) -> int | float:
    """
    递归计算集数偏移 AST 节点，仅允许数字和基础算术运算。
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _EPISODE_OFFSET_OPS:
        left = _evaluate_episode_offset_node(node.left)
        right = _evaluate_episode_offset_node(node.right)
        return _EPISODE_OFFSET_OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _EPISODE_OFFSET_UNARY_OPS:
        operand = _evaluate_episode_offset_node(node.operand)
        return _EPISODE_OFFSET_UNARY_OPS[type(node.op)](operand)
    raise ValueError("集数偏移表达式仅支持数字、EP、括号和基础算术运算符")


def _format_episode_offset(episode_num_str: str, episode_num_offset_int: int) -> str:
    """
    按原集数字符串格式返回偏移后的集数字符串。
    """
    if not episode_num_str.isdigit():
        return str(cn2an.an2cn(episode_num_offset_int, "low"))
    width = len(episode_num_str) if _LEADING_ZERO_RE.search(episode_num_str) else 0
    if episode_num_offset_int < 0:
        return f"-{str(abs(episode_num_offset_int)).zfill(width)}"
    return str(episode_num_offset_int).zfill(width)


class WordsMatcher(metaclass=Singleton):
    """
    自定义识别词匹配器。
    """

    def prepare(
        self, title: str, custom_words: Optional[List[str]] = None
    ) -> Tuple[str, List[str]]:
        """
        预处理标题，支持三种格式
        1：屏蔽词
        2：被替换词 => 替换词
        3：前定位词 <> 后定位词 >> 偏移量（EP）。

        :param title: 待处理的主标题
        :param custom_words: 临时识别词列表；未提供或为空时读取全局配置，非空时默认覆盖全局配置并支持 ``@global`` 引入全局规则
        :return: 处理后的标题及已应用的识别词
        """
        title, _, appley_words = self.__prepare(title, None, custom_words)
        return title, appley_words

    def prepare_with_subtitle(
        self,
        title: str,
        subtitle: Optional[str] = None,
        custom_words: Optional[List[str]] = None,
    ) -> Tuple[str, Optional[str], List[str]]:
        """
        预处理标题和副标题，支持跨字段应用集数偏移规则。

        :param title: 主标题、种子名或文件名
        :param subtitle: 副标题或站点描述
        :param custom_words: 临时自定义识别词列表；非空时默认覆盖全局配置并支持 ``@global`` 引入全局规则
        :return: 处理后的标题、副标题和已应用的识别词
        """
        return self.__prepare(title, subtitle, custom_words)

    def __prepare(
        self,
        title: str,
        subtitle: Optional[str],
        custom_words: Optional[List[str]] = None,
    ) -> Tuple[str, Optional[str], List[str]]:
        """
        按识别词顺序处理标题，并在需要时更新副标题中的集数。
        """
        words = resolve_custom_words(custom_words)
        if not words:
            return title, subtitle, []
        bundle = _compile_words_bundle(tuple(words))
        return bundle.prepare(title, subtitle)

    @classmethod
    def _apply_compiled_rules(
        cls,
        title: str,
        subtitle: Optional[str],
        rules: tuple[_CompiledWordRule, ...],
    ) -> Tuple[str, Optional[str], List[str], bool]:
        """
        顺序执行预编译识别词规则列表，返回处理后的标题、副标题、命中列表与是否发生告警。
        """
        applied_words: List[str] = []
        had_error = False
        folded_title: Optional[str] = None
        for rule in rules:
            required = rule.required_literals
            if required is not None:
                # 必需字面量都不在标题中时正则必然不命中，直接跳过，省去逐条正则扫描
                if rule.required_ignorecase:
                    if folded_title is None:
                        folded_title = _fold_for_prefilter(title)
                    haystack = folded_title
                else:
                    haystack = title
                if not any(text in haystack for text in required):
                    continue
            previous_title = title
            title, subtitle, state, errored = cls._apply_compiled_rule(title, subtitle, rule)
            if title != previous_title:
                folded_title = None
            if errored:
                had_error = True
            if state:
                applied_words.append(rule.raw)
        return title, subtitle, applied_words, had_error

    @classmethod
    def _apply_compiled_rule(
        cls,
        title: str,
        subtitle: Optional[str],
        rule: _CompiledWordRule,
    ) -> Tuple[str, Optional[str], bool, bool]:
        """
        执行单条预编译规则，保留原有告警日志与容错语义。
        """
        if rule.error_stage == "parse":
            logger.warning(f"自定义识别词 {rule.raw} 预处理标题失败：{rule.error_message} - 标题：{title}")
            return title, subtitle, False, True
        if rule.kind in ("replace", "block"):
            title, _, state, errored = cls._replace_compiled(title, rule)
            return title, subtitle, state, errored
        if rule.kind == "replace_and_offset":
            title, _, state, errored = cls._replace_compiled(title, rule)
            if not state:
                return title, subtitle, False, errored
            title, subtitle, _, state, offset_err = cls._episode_offset_with_subtitle_compiled(
                title, subtitle, rule
            )
            return title, subtitle, state, errored or offset_err
        title, subtitle, _, state, offset_err = cls._episode_offset_with_subtitle_compiled(
            title, subtitle, rule
        )
        return title, subtitle, state, offset_err

    @staticmethod
    def _parse_word(word: str) -> Optional[Tuple[str, Tuple[str, ...]]]:
        """
        解析识别词格式。复杂识别词保留原来的字段含义，只把多次正则提取合并为一次。
        """
        if word.count(" => ") and word.count(" && ") and word.count(" >> ") and word.count(" <> "):
            word_match = _COMBINED_WORD_RE.match(word)
            if not word_match:
                raise ValueError("复杂识别词格式不正确")
            return "replace_and_offset", tuple(item.strip() for item in word_match.groups())
        if word.count(" => "):
            strings = word.split(" => ")
            return "replace", (strings[0], strings[1])
        if word.count(" >> ") and word.count(" <> "):
            strings = word.split(" <> ")
            offsets = strings[1].split(" >> ")
            strings[1] = offsets[0]
            return "offset", (strings[0], strings[1], offsets[1])
        if not word.strip():
            return None
        return "block", (word,)

    @staticmethod
    def _replace_compiled(title: str, rule: _CompiledWordRule) -> Tuple[str, str, bool, bool]:
        """
        使用预编译正则执行替换或屏蔽。
        """
        if rule.error_stage == "replace" or rule.replace_re is None:
            logger.warning(
                f"自定义识别词正则替换失败：{rule.error_message} - 标题：{title}，"
                f"被替换词：{rule.pattern_text}，替换词：{rule.replace_text}"
            )
            return title, rule.error_message or "", False, True
        try:
            title, count = rule.replace_re.subn(rule.replace_text, title)
            return title, "", count > 0, False
        except Exception as err:
            logger.warning(
                f"自定义识别词正则替换失败：{str(err)} - 标题：{title}，"
                f"被替换词：{rule.pattern_text}，替换词：{rule.replace_text}"
            )
            return title, str(err), False, True

    @staticmethod
    def _episode_offset_compiled(
        title: str,
        rule: _CompiledWordRule,
    ) -> Tuple[str, str, bool, bool]:
        """
        使用预编译定位与区间正则对单个字段执行集数偏移。
        """
        if rule.error_stage == "offset":
            logger.warning(
                f"自定义识别词集数偏移失败：{rule.error_message} - 标题：{title}，"
                f"前定位词：{rule.front_text}，后定位词：{rule.back_text}，偏移量：{rule.offset_expr}"
            )
            return title, rule.error_message or "", False, True
        try:
            if rule.back_re is not None and not rule.back_re.search(title):
                return title, "", False, False
            if rule.front_re is not None and not rule.front_re.search(title):
                return title, "", False, False

            offset_expr = rule.offset_expr

            def replace_episode(match: re.Match[str]) -> str:
                """
                仅按原始匹配文本计算偏移，已生成数字不再参加后续匹配。
                """
                episode_num_str = match.group()
                episode_num_int = int(cn2an.cn2an(episode_num_str, "smart"))
                episode_num_offset_int = calculate_episode_offset(offset_expr, episode_num_int)
                return _format_episode_offset(episode_num_str, episode_num_offset_int)

            if rule.span_re is not None:
                matched_spans = list(rule.span_re.finditer(title))
                if not matched_spans:
                    return title, "", False, False
                # 仅在每个非贪婪 front...back 区间内替换数字，防止后锚点匹配后文时误伤 2160p / 2.0 等数值
                pieces: list[str] = []
                cursor = 0
                total_count = 0
                for span_match in matched_spans:
                    mid_start, mid_end = span_match.span("mid")
                    pieces.append(title[cursor:mid_start])
                    replaced_mid, sub_count = _EPISODE_NUM_RE.subn(
                        replace_episode, title[mid_start:mid_end]
                    )
                    pieces.append(replaced_mid)
                    total_count += sub_count
                    cursor = mid_end
                pieces.append(title[cursor:])
                if total_count == 0:
                    return title, "", False, False
                return "".join(pieces), "", True, False

            if rule.offset_re is None:
                return title, "", False, False
            result, count = rule.offset_re.subn(replace_episode, title)
            return result, "", count > 0, False
        except Exception as err:
            logger.warning(
                f"自定义识别词集数偏移失败：{str(err)} - 标题：{title}，"
                f"前定位词：{rule.front_text}，后定位词：{rule.back_text}，偏移量：{rule.offset_expr}"
            )
            return title, str(err), False, True

    @classmethod
    def _episode_offset_with_subtitle_compiled(
        cls,
        title: str,
        subtitle: Optional[str],
        rule: _CompiledWordRule,
    ) -> Tuple[str, Optional[str], str, bool, bool]:
        """
        在标题或副标题中应用预编译集数偏移，必要时跨字段定位副标题集数。
        """
        title, message, state, errored = cls._episode_offset_compiled(title, rule)
        if state or errored or not subtitle:
            return title, subtitle, message, state, errored

        parsed_subtitle, message, state, errored = cls._episode_offset_compiled(subtitle, rule)
        if state or errored:
            return title, parsed_subtitle if state else subtitle, message, state, errored
        if not cls._locators_match_compiled(f"{title} {subtitle}", rule):
            return title, subtitle, message, False, False

        parsed_subtitle, message, state = cls.__episode_offset_subtitle(subtitle, rule.offset_expr)
        return title, parsed_subtitle if state else subtitle, message, state, False

    @staticmethod
    def _locators_match_compiled(text: str, rule: _CompiledWordRule) -> bool:
        """
        判断预编译前后定位词是否在标题和副标题组成的上下文中同时出现。
        """
        try:
            if rule.front_re is not None and not rule.front_re.search(text):
                return False
            if rule.back_re is not None and not rule.back_re.search(text):
                return False
            return True
        except Exception:
            return False

    @staticmethod
    def __subtitle_episode_spans(subtitle: str) -> List[Tuple[int, int]]:
        """
        提取副标题中会被 MetaBase 识别为集数的数字范围。
        """
        spans: List[Tuple[int, int]] = []
        patterns = (
            (_SUBTITLE_EPISODE_RANGE_RE, ("begin", "end")),
            (_SUBTITLE_EPISODE_RE, ("episode",)),
            (_SUBTITLE_EPISODE_TITLE_RE, ("episode",)),
            (_SUBTITLE_EPISODE_TOKEN_RE, ("episode",)),
        )
        for pattern, group_names in patterns:
            for match in pattern.finditer(subtitle):
                for group_name in group_names:
                    start, end = match.span(group_name)
                    if start < 0 or end < 0:
                        continue
                    if not any(start < old_end and end > old_start for old_start, old_end in spans):
                        spans.append((start, end))
        return sorted(spans)

    @staticmethod
    def __episode_offset_subtitle(subtitle: str, offset: str) -> Tuple[str, str, bool]:
        """
        只偏移副标题中的集数表达式，避免修改副标题里的季数或年份。
        """
        spans = WordsMatcher.__subtitle_episode_spans(subtitle)
        if not spans:
            return subtitle, "", False
        try:
            replacements = []
            for start, end in spans:
                episode_num_str = subtitle[start:end]
                episode_num_int = int(cn2an.cn2an(episode_num_str, "smart"))
                episode_num_offset_int = calculate_episode_offset(offset, episode_num_int)
                replacements.append(
                    (start, end, _format_episode_offset(episode_num_str, episode_num_offset_int))
                )
            for start, end, replacement in reversed(replacements):
                subtitle = f"{subtitle[:start]}{replacement}{subtitle[end:]}"
            return subtitle, "", True
        except Exception as err:
            logger.warning(f"自定义识别词副标题集数偏移失败：{str(err)} - 副标题：{subtitle}，偏移量：{offset}")
            return subtitle, str(err), False
