"""
MusicBrainz 艺人名称映射的数据访问入口。
"""

from collections.abc import Sequence

from sqlalchemy import func, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.db.base import DbOper
from app.db.models.musicartistalias import MusicArtistAlias


class MusicArtistAliasOper(DbOper):
    """
    按艺人 UUID 和精确名称键读写 MusicBrainz 规范名映射。
    """

    def find_by_artist_id(self, artist_id: str) -> list[MusicArtistAlias]:
        """
        查询同一 MusicBrainz 艺人的全部名称记录。

        :param artist_id: MusicBrainz Artist UUID
        :return: 匹配的规范名和别名记录
        """
        return self._execute_sync_query(lambda session: MusicArtistAlias.get_by_artist_id(session, artist_id))

    def find_by_alias_key(self, alias_key: str) -> list[MusicArtistAlias]:
        """
        查询一个精确名称键可能对应的全部艺人，供调用方安全处理同名情况。

        :param alias_key: 已标准化的艺名键
        :return: 匹配的名称映射；多个艺人不会在此处被合并
        """
        return self._execute_sync_query(lambda session: MusicArtistAlias.get_by_alias_key(session, alias_key))

    def save_artist(
        self,
        artist_id: str,
        canonical_name: str,
        names: Sequence[tuple[str, str, str | None, str | None, bool | None]],
    ) -> None:
        """
        原子写入规范名和其已确认名称，不删除历史来源署名。

        :param artist_id: MusicBrainz Artist UUID
        :param canonical_name: MusicBrainz Artist 主名称
        :param names: (原始别名, 匹配键, 语言, 类型, 首选标记) 序列
        """
        if not artist_id or not canonical_name:
            return
        entries = list(
            dict.fromkeys(
                (name, key, locale, alias_type, primary)
                for name, key, locale, alias_type, primary in names
                if name and key
            )
        )

        def write(session: Session) -> None:
            """
            使用数据库唯一约束避免并发整理插入重复艺名行。
            """
            session.execute(
                update(MusicArtistAlias)
                .where(MusicArtistAlias.musicbrainz_artist_id == artist_id)
                .values(canonical_name=canonical_name)
            )
            insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
            for alias_name, alias_key, alias_locale, alias_type, alias_primary in entries:
                statement = insert(MusicArtistAlias).values(
                    musicbrainz_artist_id=artist_id,
                    canonical_name=canonical_name,
                    alias_name=alias_name,
                    alias_key=alias_key,
                    alias_locale=alias_locale,
                    alias_type=alias_type,
                    alias_primary=alias_primary,
                )
                session.execute(
                    statement.on_conflict_do_update(
                        index_elements=[
                            MusicArtistAlias.musicbrainz_artist_id,
                            MusicArtistAlias.alias_key,
                        ],
                        set_={
                            "canonical_name": statement.excluded.canonical_name,
                            "alias_name": statement.excluded.alias_name,
                            "alias_locale": func.coalesce(
                                statement.excluded.alias_locale, MusicArtistAlias.alias_locale
                            ),
                            "alias_type": func.coalesce(statement.excluded.alias_type, MusicArtistAlias.alias_type),
                            "alias_primary": func.coalesce(
                                statement.excluded.alias_primary, MusicArtistAlias.alias_primary
                            ),
                            "display_name": func.coalesce(
                                MusicArtistAlias.display_name, statement.excluded.display_name
                            ),
                        },
                    )
                )

        self._execute_sync_write(write)
