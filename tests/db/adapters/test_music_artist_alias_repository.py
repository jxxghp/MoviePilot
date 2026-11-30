"""
验证 MusicBrainz 艺人别名仓储的精确查询、冲突保留及重复写入。
"""

from app.application.music.artistnames import MusicArtistAliasInfo, music_artist_alias_key
from app.db.adapters.musicartistalias import TransactionalMusicArtistAliasRepository
from app.db.models.musicartistalias import MusicArtistAlias
from app.db.oper.musicartistalias import MusicArtistAliasOper


def test_music_artist_alias_repository_keeps_ambiguous_names_separate(db):
    """
    相同别名可对应多个 MusicBrainz ID，仓储不得把冲突名称合并。
    """
    repository = TransactionalMusicArtistAliasRepository(MusicArtistAliasOper(db=db.session))
    repository.save_artist("artist-1", "IU", ["아이유"])
    repository.save_artist("artist-2", "IU Band", ["아이유"])

    records = repository.find_by_alias_key(music_artist_alias_key("아이유"))

    assert {(item.musicbrainz_artist_id, item.canonical_name) for item in records} == {
        ("artist-1", "IU"),
        ("artist-2", "IU Band"),
    }
    assert repository.find_by_artist_id("artist-1")[0].canonical_name == "IU"


def test_music_artist_alias_repository_upsert_refreshes_canonical_name(db):
    """
    同一 ID 重新读取到规范名变更时更新所有旧别名并保留映射。
    """
    repository = TransactionalMusicArtistAliasRepository(MusicArtistAliasOper(db=db.session))
    repository.save_artist("artist-1", "Artist", ["Source Name"])
    repository.save_artist("artist-1", "Artist Updated", ["New Alias"])

    old_alias = repository.find_by_alias_key(music_artist_alias_key("Source Name"))

    assert old_alias[0].canonical_name == "Artist Updated"
    assert repository.find_by_alias_key(music_artist_alias_key("New Alias"))[0].canonical_name == "Artist Updated"


def test_music_artist_alias_repository_retains_alias_metadata_and_manual_display_name(db):
    """
    别名语言和首选标记会跨事务保存，人工显示名也能从持久映射读回。
    """
    repository = TransactionalMusicArtistAliasRepository(MusicArtistAliasOper(db=db.session))
    repository.save_artist(
        "artist-1",
        "가인",
        ["来源署名"],
        aliases=[MusicArtistAliasInfo("Ga In", "en", "Artist name", True)],
    )
    rows = MusicArtistAlias.get_by_artist_id(db.session, "artist-1")
    for row in rows:
        row.display_name = "手工艺人名"
    db.session.commit()

    records = repository.find_by_artist_id("artist-1")

    latin_alias = next(item for item in records if item.alias_name == "Ga In")
    assert (latin_alias.alias_locale, latin_alias.alias_type, latin_alias.alias_primary) == ("en", "Artist name", True)
    assert {item.display_name for item in records} == {"手工艺人名"}
