"""
音乐艺名应用端口的数据库事务适配器。
"""

from collections.abc import Sequence

from app.application.music.artistnames import (
    MusicArtistAliasInfo,
    MusicArtistAliasRecord,
    music_artist_alias_key,
)
from app.db.models.musicartistalias import MusicArtistAlias
from app.db.oper.musicartistalias import MusicArtistAliasOper


class TransactionalMusicArtistAliasRepository:
    """
    将音乐艺名查询与写入适配为独立的短数据库事务。
    """

    def __init__(self, oper: MusicArtistAliasOper | None = None) -> None:
        """
        初始化数据库访问器；未传入时使用进程共享的 MusicArtistAliasOper。

        :param oper: 可替换的艺名数据访问对象
        """
        self._oper = oper or MusicArtistAliasOper()

    @staticmethod
    def _records(rows: Sequence[MusicArtistAlias]) -> list[MusicArtistAliasRecord]:
        """
        将 ORM 行转换为应用层不可变记录。
        """
        return [
            MusicArtistAliasRecord(
                musicbrainz_artist_id=str(row.musicbrainz_artist_id),
                canonical_name=str(row.canonical_name),
                alias_name=str(row.alias_name),
                alias_key=str(row.alias_key),
                alias_locale=row.alias_locale,
                alias_type=row.alias_type,
                alias_primary=row.alias_primary,
                display_name=row.display_name,
            )
            for row in rows
        ]

    def find_by_artist_id(self, artist_id: str) -> list[MusicArtistAliasRecord]:
        """
        按 MusicBrainz ID 返回规范名及已保存别名映射。

        :param artist_id: MusicBrainz Artist UUID
        :return: 艺人对应的应用层名称记录
        """
        return self._records(self._oper.find_by_artist_id(artist_id))

    def find_by_alias_key(self, alias_key: str) -> list[MusicArtistAliasRecord]:
        """
        按规范化艺名返回全部候选身份，保留同名歧义。

        :param alias_key: 已标准化的艺名键
        :return: 可能对应一个或多个艺人的记录
        """
        return self._records(self._oper.find_by_alias_key(alias_key))

    def save_artist(
        self,
        artist_id: str,
        canonical_name: str,
        names: Sequence[str],
        aliases: Sequence[MusicArtistAliasInfo] = (),
    ) -> None:
        """
        标准化名称键后交给 Oper 原子保存艺人名称。

        :param artist_id: MusicBrainz Artist UUID
        :param canonical_name: MusicBrainz Artist 主名称
        :param names: 该艺人已确认的来源名称和别名
        :param aliases: MusicBrainz 别名及其语言、类型和首选属性
        """
        all_names = [canonical_name, *names]
        normalized_by_key: dict[str, tuple[str, str, str | None, str | None, bool | None]] = {}
        for alias in aliases:
            key = music_artist_alias_key(alias.name)
            if alias.name and key:
                normalized_by_key[key] = (
                    alias.name.strip(),
                    key,
                    alias.locale,
                    alias.alias_type,
                    alias.primary,
                )
        for name in all_names:
            key = music_artist_alias_key(name)
            if name and key:
                normalized_by_key.setdefault(key, (name.strip(), key, None, None, None))
        normalized = list(normalized_by_key.values())
        self._oper.save_artist(artist_id, canonical_name, normalized)
