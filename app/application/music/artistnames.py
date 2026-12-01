"""
音乐艺人规范名解析使用的持久化端口与批次缓存规则。
"""

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from time import monotonic
from typing import Optional, Protocol

from app.application.music.observation import capture_music_recognition, music_recognition_failed
from app.domain.context import MusicArtistInfo, MusicInfo
from app.domain.music import music_text_key, unique_music_texts
from app.schemas.types import MediaSource


@dataclass(frozen=True, slots=True)
class MusicArtistAliasRecord:
    """
    MusicBrainz 艺人规范名与一个已确认别名的持久化映射。

    :param musicbrainz_artist_id: MusicBrainz 艺人 UUID
    :param canonical_name: MusicBrainz Artist 主名称
    :param alias_name: 已确认的规范名、别名或来源署名
    :param alias_key: 用于精确匹配的标准化名称键
    :param alias_locale: MusicBrainz 别名语言或区域
    :param alias_type: MusicBrainz 别名类型
    :param alias_primary: MusicBrainz 是否标记该别名为首选
    :param display_name: 可选人工覆盖显示名
    """

    musicbrainz_artist_id: str
    canonical_name: str
    alias_name: str
    alias_key: str
    alias_locale: str | None = None
    alias_type: str | None = None
    alias_primary: bool | None = None
    display_name: str | None = None


@dataclass(frozen=True, slots=True)
class MusicArtistAliasInfo:
    """
    MusicBrainz 别名及其用于确定性显示名选择的原始属性。

    :param name: MusicBrainz 别名
    :param locale: MusicBrainz 别名语言或区域
    :param alias_type: MusicBrainz 别名类型
    :param primary: MusicBrainz 首选标记
    """

    name: str
    locale: str | None = None
    alias_type: str | None = None
    primary: bool | None = None


class MusicArtistAliasRepository(Protocol):
    """
    艺人别名持久化端口；实现由数据库适配器提供。
    """

    def find_by_artist_id(self, artist_id: str) -> list[MusicArtistAliasRecord]:
        """
        按 MusicBrainz 艺人 UUID 查询已有名称映射。

        :param artist_id: MusicBrainz 艺人 UUID
        :return: 该艺人的全部已保存名称映射
        """

    def find_by_alias_key(self, alias_key: str) -> list[MusicArtistAliasRecord]:
        """
        按规范化别名精确查询可能对应的艺人。

        :param alias_key: 已标准化的艺名键
        :return: 匹配到的映射；同名艺人可能返回多项
        """

    def save_artist(
        self,
        artist_id: str,
        canonical_name: str,
        names: Sequence[str],
        aliases: Sequence[MusicArtistAliasInfo] = (),
    ) -> None:
        """
        持久化规范名、MusicBrainz 别名和本次见到的来源署名。

        :param artist_id: MusicBrainz 艺人 UUID
        :param canonical_name: MusicBrainz Artist 主名称
        :param names: 已确认属于该艺人的其他名称
        :param aliases: MusicBrainz 别名及语言、类型和首选标记
        """


def music_artist_alias_key(value: str) -> str:
    """
    为别名查表生成忽略繁简、大小写和排版差异的精确比较键。
    """
    return music_text_key(value)


def _music_name_script(value: str) -> str:
    """
    将显示名归为汉字、拉丁字母或其他文字脚本。
    """
    letters = [char for char in value if char.isalpha()]
    if any("CJK UNIFIED IDEOGRAPH" in unicodedata.name(char, "") for char in letters):
        return "han"
    if letters and all(unicodedata.name(char, "").startswith("LATIN ") for char in letters):
        return "latin"
    return "other"


def _musicbrainz_aliases(artist: MusicArtistInfo | None) -> list[MusicArtistAliasInfo]:
    """
    保留 MusicBrainz 别名的语言、类型和 primary 属性供确定性排序。
    """
    if not artist:
        return []
    raw_aliases = artist.raw_data.get("aliases") or []
    if not isinstance(raw_aliases, list):
        raw_aliases = []
    aliases: list[MusicArtistAliasInfo] = []
    seen: set[tuple[str, str | None, str | None, bool | None]] = set()
    for item in raw_aliases:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        alias = MusicArtistAliasInfo(
            name=str(item["name"]),
            locale=str(item["locale"]) if item.get("locale") else None,
            alias_type=str(item["type"]) if item.get("type") else None,
            primary=bool(item["primary"]) if item.get("primary") is not None else None,
        )
        key = (alias.name, alias.locale, alias.alias_type, alias.primary)
        if key not in seen:
            aliases.append(alias)
            seen.add(key)
    for name in artist.aliases:
        key = (name, None, None, None)
        if name and key not in seen:
            aliases.append(MusicArtistAliasInfo(name=name))
            seen.add(key)
    return aliases


def _has_musicbrainz_alias_metadata(artist: MusicArtistInfo) -> bool:
    """
    判断艺人响应是否包含可持久化的 MusicBrainz 别名属性。
    """
    aliases = artist.raw_data.get("aliases")
    return isinstance(aliases, list) and bool(aliases)


def _music_artist_display_name(
    canonical_name: str,
    aliases: Sequence[MusicArtistAliasInfo],
    strategy: str,
) -> str:
    """
    对非汉字、非拉丁规范名按配置提升唯一、稳定的中文或拉丁别名。
    """
    canonical_script = _music_name_script(canonical_name)
    if strategy == "none" or canonical_script != "other":
        return canonical_name
    preferred_scripts = ("han", "latin") if strategy == "zh_then_latin" else ("latin", "han")
    candidates: list[tuple[tuple[int, int, int, int, int, str, str], str]] = []
    for alias in aliases:
        script = _music_name_script(alias.name)
        if script not in preferred_scripts:
            continue
        locale = (alias.locale or "").replace("-", "_").casefold()
        if script == "han":
            locale_rank = {"zh_hans": 0, "zh": 1, "zh_hant": 2}.get(locale, 3)
        else:
            locale_rank = 0 if locale == "en" else 1 if locale.startswith("en_") else 2
        script_rank = preferred_scripts.index(script)
        type_rank = 0 if (alias.alias_type or "").casefold() == "artist name" else 1
        primary_rank = 0 if alias.primary is True else 1
        candidates.append(
            (
                (script_rank, locale_rank, type_rank, primary_rank, len(alias.name), alias.name.casefold(), alias.name),
                alias.name,
            )
        )
    if not candidates:
        return canonical_name
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def split_music_artist_credit(value: str) -> list[str]:
    """
    按支持的艺人连接符拆分署名，同时保留连接词内部空格。
    """
    segments = re.split(r"(?i)\s+(?:feat(?:uring)?\.?|ft\.?)\s+|\s*[,&/、，／]\s*", value)
    return [segment.strip() for segment in segments if segment.strip()]


def _music_artist_parenthetical_parts(value: str) -> list[str]:
    """
    提取成对圆括号外的主名和各最外层括号内容，保留嵌套括号中的完整艺名。

    :param value: 可能含半角或全角圆括号的完整署名
    :return: 主名及括号内容；括号不成对、主名不足两个字母数字或以括号起名时返回空列表
    """
    text = unicodedata.normalize("NFKC", value).strip()
    if text.startswith("("):
        return []
    main: list[str] = []
    annotations: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(text):
        if char == "(":
            if depth == 0:
                main.append(text[start:index])
                start = index + 1
            depth += 1
        elif char == ")":
            if depth == 0:
                return []
            depth -= 1
            if depth == 0:
                annotations.append(text[start:index].strip())
                start = index + 1
    if depth or not annotations or not all(annotations):
        return []
    main.append(text[start:])
    primary = " ".join(" ".join(main).split())
    if len(music_artist_alias_key(primary)) < 2:
        return []
    return [primary, *unique_music_texts(annotations)]


def _music_artist_compound_tokens(name: str) -> list[str]:
    """
    仅提取不含括号且混合 ASCII 与其他文字的空格别名串，避免绕过括号身份核验。
    """
    if re.search(r"[()（）]", name):
        return []
    tokens = unique_music_texts(name.split())
    if (
        len(tokens) < 2
        or not any(token.isascii() for token in tokens)
        or not any(not token.isascii() for token in tokens)
    ):
        return []
    return tokens


def is_collective_music_artist(value: str) -> bool:
    """
    判断是否为不应解析的通用合辑署名。
    """
    return music_artist_alias_key(value) in {
        "variousartists",
        "variousartist",
        "va",
        "群星",
        "眾多藝人",
    }


class MusicArtistNameNormalizer:
    """
    在一次整理批次中复用已保存别名，并保守查询 MusicBrainz 规范名。

    :param repository: 艺名映射仓储
    :param lookup_artist: 按精确 MusicBrainz ID 获取艺人详情的回调
    :param search_artists: 按原始艺名搜索 MusicBrainz 艺人的回调
    :param debug: 未能确认艺人身份时使用的调试日志回调
    :param max_lookups: 当前整理批次允许的 MusicBrainz 查询次数
    :param max_duration: 当前整理批次允许消耗的 MusicBrainz 总时间，单位为秒
    :param name_fallback: 非汉字、非拉丁规范名使用的显示别名策略
    """

    def __init__(
        self,
        repository: MusicArtistAliasRepository | None,
        lookup_artist: Callable[[str], MusicArtistInfo | None],
        search_artists: Callable[[str], list[MusicArtistInfo]],
        debug: Callable[[str], None],
        max_lookups: int = 5,
        max_duration: float = 20,
        name_fallback: str = "zh_then_latin",
    ) -> None:
        """
        初始化批次内名称解析依赖。
        """
        self._repository = repository
        self._lookup_artist = lookup_artist
        self._search_artists = search_artists
        self._debug = debug
        self._name_fallback = (
            name_fallback if name_fallback in {"none", "zh_then_latin", "latin_then_zh"} else "zh_then_latin"
        )
        self._max_lookups = max(0, max_lookups)
        self._lookup_count = 0
        self._lookup_deadline = monotonic() + max(0, max_duration)
        self._resolved: dict[str, str | None] = {}
        self._resolved_ids: dict[str, str | None] = {}
        self._candidate_matches: dict[str, list[MusicArtistInfo]] = {}

    def normalize(self, info: MusicInfo) -> MusicInfo:
        """
        把艺人列表和专辑艺人改为 MusicBrainz 规范名，保留未确认的原文。
        """
        if not self._repository:
            return info
        changed = False
        normalized = info
        artist_ids = info.artist_ids or []
        artists: list[str] = []
        for index, name in enumerate(info.artists or []):
            artist_id = artist_ids[index] if index < len(artist_ids) else None
            resolved_id = artist_id if info.media_source == MediaSource.MusicBrainz else None
            segments = split_music_artist_credit(name)
            tokens = unique_music_texts(name.split())
            may_be_compound_alias = (
                len(tokens) > 1
                and any(token.isascii() for token in tokens)
                and any(not token.isascii() for token in tokens)
            )
            canonical = self._resolve_name(
                name,
                resolved_id,
                report_unresolved=len(segments) <= 1 and not may_be_compound_alias,
            )
            if canonical:
                artists.append(canonical)
                changed = changed or canonical != name
                continue
            if len(segments) > 1:
                resolved_segments = [self._resolve_name(segment, None) for segment in segments]
                artists.extend(
                    canonical_segment or segment for segment, canonical_segment in zip(segments, resolved_segments)
                )
                changed = True
                continue
            elif canonical := self._resolve_compound_alias(name):
                artists.append(canonical)
                changed = True
                continue
            artists.append(name)
        if info.album_artist and not is_collective_music_artist(info.album_artist):
            primary_id = artist_ids[0] if artist_ids and info.media_source == MediaSource.MusicBrainz else None
            canonical_credit = self._resolve_name(
                info.album_artist,
                primary_id,
                report_unresolved=False,
            )
            segments = split_music_artist_credit(info.album_artist)
            if segments:
                primary = canonical_credit or self._resolve_name(segments[0], primary_id)
                if not primary and len(segments) == 1:
                    primary = self._resolve_compound_alias(info.album_artist)
                album_artist = primary or segments[0]
                if album_artist != info.album_artist:
                    if normalized is info:
                        from copy import deepcopy

                        normalized = deepcopy(info)
                    normalized.album_artist = album_artist
                    changed = True
        elif artists and not info.album_artist:
            if normalized is info:
                from copy import deepcopy

                normalized = deepcopy(info)
            normalized.album_artist = artists[0]
            changed = True
        if changed:
            if normalized is info:
                from copy import deepcopy

                normalized = deepcopy(info)
            normalized.artists = artists
        return normalized

    def _resolve_name(
        self,
        name: str,
        artist_id: str | None,
        *,
        report_unresolved: bool = True,
    ) -> str | None:
        """
        先查精确身份缓存，再按 ID 或唯一精确别名查询 MusicBrainz。
        """
        key = f"id:{artist_id}" if artist_id else f"name:{music_artist_alias_key(name)}"
        if key in self._resolved:
            return self._resolved[key]
        if is_collective_music_artist(name):
            self._resolved[key] = None
            return None
        records, record, ambiguous = self._cached_artist_records(name, artist_id)
        if ambiguous:
            self._debug(f"艺名存在多个 MusicBrainz 身份，保留原名：{name}")
            self._resolved[key] = None
            return None
        if record and not artist_id:
            records = self._artist_records_for_cached_match(record, records)

        resolved_artist_id: str | None
        if record:
            canonical = record.canonical_name
            resolved_artist_id = record.musicbrainz_artist_id
            alias_details = self._alias_details_from_records(records)
        else:
            artist = self._lookup_musicbrainz_artist(name, artist_id, report_unresolved, key)
            if not artist:
                return None
            canonical = artist.name or ""
            resolved_artist_id = artist.media_id
            alias_details = _musicbrainz_aliases(artist)
            self._persist_artist(artist, canonical, name, alias_details)
            if artist.media_id:
                records, _, _ = self._cached_artist_records(name, artist.media_id)

        if not canonical:
            if report_unresolved:
                self._debug(f"未找到唯一 MusicBrainz 艺人，保留原名：{name}")
            self._resolved[key] = None
            self._resolved_ids[key] = None
            return None
        display_name = self._select_display_name(canonical, alias_details, records)
        self._resolved[key] = display_name
        self._resolved_ids[key] = resolved_artist_id or artist_id
        if artist_id:
            name_key = f"name:{music_artist_alias_key(name)}"
            self._resolved[name_key] = display_name
            self._resolved_ids[name_key] = resolved_artist_id or artist_id
        return display_name

    def _cached_artist_records(
        self,
        name: str,
        artist_id: str | None,
    ) -> tuple[list[MusicArtistAliasRecord], MusicArtistAliasRecord | None, bool]:
        """
        读取缓存中的艺人记录，并识别来源署名的同名身份歧义。
        """
        if not self._repository:
            return [], None, False
        try:
            records = (
                self._repository.find_by_artist_id(artist_id)
                if artist_id
                else self._repository.find_by_alias_key(music_artist_alias_key(name))
            )
        except Exception as error:
            self._debug(f"读取艺人规范名缓存失败，继续查询 MusicBrainz：{error}")
            return [], None, False
        if artist_id:
            record = next((item for item in records if item.display_name), records[0]) if records else None
            return records, record, False
        artist_ids = {item.musicbrainz_artist_id for item in records}
        if len(artist_ids) > 1:
            return records, None, True
        record = next((item for item in records if item.display_name), records[0]) if records else None
        return records, record, False

    def _artist_records_for_cached_match(
        self,
        record: MusicArtistAliasRecord,
        records: list[MusicArtistAliasRecord],
    ) -> list[MusicArtistAliasRecord]:
        """
        为别名命中补读该艺人的别名属性，仓储读取失败时沿用原命中。
        """
        if not self._repository:
            return records
        try:
            return self._repository.find_by_artist_id(record.musicbrainz_artist_id) or records
        except Exception as error:
            self._debug(f"读取艺人别名详情失败，继续使用已命中映射：{error}")
            return records

    @staticmethod
    def _alias_details_from_records(records: Sequence[MusicArtistAliasRecord]) -> list[MusicArtistAliasInfo]:
        """
        把仓储记录转换为显示名排序使用的 MusicBrainz 别名属性。
        """
        return [
            MusicArtistAliasInfo(
                name=item.alias_name,
                locale=item.alias_locale,
                alias_type=item.alias_type,
                primary=item.alias_primary,
            )
            for item in records
        ]

    def _lookup_musicbrainz_artist(
        self,
        name: str,
        artist_id: str | None,
        report_unresolved: bool,
        cache_key: str,
    ) -> MusicArtistInfo | None:
        """
        按批次预算查询精确艺人，并在需要时补取别名元数据。
        """
        remaining = self._lookup_deadline - monotonic()
        if self._lookup_count >= self._max_lookups or remaining <= 0:
            self._debug(f"MusicBrainz 艺人查询预算已用完，保留原名：{name}")
            self._resolved[cache_key] = None
            return None
        self._lookup_count += 1
        try:
            with capture_music_recognition(seconds=remaining, request_limit=5):
                artist = self._find_musicbrainz_artist(name, artist_id)
        except Exception as error:
            self._debug(f"MusicBrainz 艺人查询失败，保留原名：{name}，{error}")
            self._resolved[cache_key] = None
            return None
        if not artist and report_unresolved:
            self._debug(f"未找到唯一 MusicBrainz 艺人，保留原名：{name}")
        if not artist:
            self._resolved[cache_key] = None
        return artist

    def _find_musicbrainz_artist(self, name: str, artist_id: str | None) -> MusicArtistInfo | None:
        """
        优先使用 ID 和整名；整名未命中时核验括号候选，再补取别名属性。
        """
        if artist_id:
            artist = self._lookup_artist(artist_id)
            return artist if artist and artist.media_id == artist_id else None
        exact = self._find_exact_musicbrainz_artists(name)
        if exact:
            artist = exact[0] if len({candidate.media_id for candidate in exact}) == 1 else None
        else:
            artist = self._find_parenthesized_artist(name) if not music_recognition_failed() else None
        if not artist:
            return None
        if not _has_musicbrainz_alias_metadata(artist):
            try:
                detail = self._lookup_artist(artist.media_id or "")
            except Exception as error:
                self._debug(f"读取艺人别名失败，沿用已确认的 MusicBrainz 规范名：{error}")
                detail = None
            if detail and detail.media_id == artist.media_id:
                artist = detail
        return artist

    def _find_exact_musicbrainz_artists(self, name: str) -> list[MusicArtistInfo]:
        """
        按批次复用已查候选，只保留与完整规范名或别名精确相等的 MusicBrainz 身份。
        """
        key = music_artist_alias_key(name)
        if key not in self._candidate_matches:
            self._candidate_matches[key] = [
                candidate
                for candidate in self._search_artists(name)
                if key in {music_artist_alias_key(item) for item in [candidate.name or "", *candidate.aliases]}
                and candidate.media_id
            ]
        return self._candidate_matches[key]

    def _find_parenthetical_primary(self, name: str) -> Optional[MusicArtistInfo]:
        """
        核验括号外的完整主名；混合文字别名串仅在每个名称都属于同一身份时接受。
        """
        if is_collective_music_artist(name):
            return None
        exact = self._find_exact_musicbrainz_artists(name)
        if music_recognition_failed():
            return None
        if exact:
            return exact[0] if len({item.media_id for item in exact}) == 1 else None
        tokens = _music_artist_compound_tokens(name)
        if not tokens:
            return None
        artists: list[MusicArtistInfo] = []
        for token in tokens:
            matches = self._find_exact_musicbrainz_artists(token)
            if music_recognition_failed() or len({item.media_id for item in matches}) != 1:
                return None
            artists.append(matches[0])
        return artists[0] if len({item.media_id for item in artists}) == 1 else None

    def _find_parenthesized_artist(self, name: str) -> Optional[MusicArtistInfo]:
        """
        主名必须唯一；括号只允许同一身份、无匹配的说明或有明确成员关系的团体。

        查询仍共享外层请求与时间预算；核验未完成、身份歧义或冲突时不保存整串映射。
        """
        parts = _music_artist_parenthetical_parts(name)
        if not parts:
            return None
        artist = self._find_parenthetical_primary(parts[0])
        if not artist:
            return None
        for annotation in parts[1:]:
            matches = self._find_exact_musicbrainz_artists(annotation)
            identities = {item.media_id for item in matches}
            if music_recognition_failed() or len(identities) > 1:
                return None
            if identities and artist.media_id not in identities:
                artist = self._confirm_artist_group(artist, matches[0].media_id or "")
                if not artist:
                    return None
        return artist

    def _confirm_artist_group(self, artist: MusicArtistInfo, group_id: str) -> Optional[MusicArtistInfo]:
        """
        只有 MusicBrainz 明确记录主艺人是括号团体的成员时，才把该括号视为团体说明。

        :param artist: 已唯一确认的主艺人
        :param group_id: 括号内唯一匹配的团体身份
        :return: 含正向成员关系的主艺人详情；关系缺失、相反或查询失败时返回 None
        """
        detail = artist if "relations" in artist.raw_data else self._lookup_artist(artist.media_id or "")
        if not detail or detail.media_id != artist.media_id or music_recognition_failed():
            return None
        for relation in detail.raw_data.get("relations") or []:
            if (
                relation.get("type") == "member of band"
                and relation.get("direction") == "forward"
                and relation.get("target-type") == "artist"
                and (relation.get("artist") or {}).get("id") == group_id
            ):
                return detail
        return None

    def _persist_artist(
        self,
        artist: MusicArtistInfo,
        canonical: str,
        source_name: str,
        aliases: Sequence[MusicArtistAliasInfo],
    ) -> None:
        """
        将本次确认的 MusicBrainz 身份和可排序别名写入仓储。
        """
        if not self._repository or not canonical or not artist.media_id:
            return
        try:
            self._repository.save_artist(
                artist.media_id,
                canonical,
                unique_music_texts([*artist.aliases, source_name]),
                aliases=aliases,
            )
        except Exception as error:
            self._debug(f"持久化艺人规范名失败，仍使用本次查询结果：{error}")

    def _select_display_name(
        self,
        canonical: str,
        aliases: Sequence[MusicArtistAliasInfo],
        records: Sequence[MusicArtistAliasRecord],
    ) -> str:
        """
        优先采用一致的人工显示名，否则按配置选择规范名或可读别名。
        """
        manual_names = {item.display_name for item in records if item.display_name}
        if len(manual_names) > 1:
            self._debug(f"艺人存在多个人工显示名，保留 MusicBrainz 规范名：{canonical}")
        manual_name = next(iter(manual_names)) if len(manual_names) == 1 else None
        return manual_name or _music_artist_display_name(canonical, aliases, self._name_fallback)

    def _resolve_compound_alias(self, name: str) -> str | None:
        """
        仅当空格分隔的每个名称都唯一映射到同一 MusicBrainz ID 时折叠别名串。

        :param name: 来源写入单字段的多个艺名别名
        :return: 同一艺人的规范名；无法证明同一身份时返回 None
        """
        tokens = _music_artist_compound_tokens(name)
        if not tokens:
            return None
        resolved_names: list[str] = []
        artist_ids: set[str] = set()
        for token in tokens:
            canonical = self._resolve_name(token, None)
            token_key = f"name:{music_artist_alias_key(token)}"
            artist_id = self._resolved_ids.get(token_key)
            if not canonical or not artist_id:
                return None
            resolved_names.append(canonical)
            artist_ids.add(artist_id)
        if len(artist_ids) != 1 or len(set(resolved_names)) != 1:
            return None
        canonical = resolved_names[0]
        artist_id = next(iter(artist_ids))
        key = f"name:{music_artist_alias_key(name)}"
        self._resolved[key] = canonical
        self._resolved_ids[key] = artist_id
        if self._repository:
            try:
                self._repository.save_artist(artist_id, canonical, [name])
            except Exception as error:
                self._debug(f"持久化复合来源艺名失败，仍使用本次查询结果：{error}")
        return canonical
