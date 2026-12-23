"""
数据库备份所需 Docker 运行时工具合同。
"""

from pathlib import Path


def test_runtime_image_keeps_both_postgres_backup_clients() -> None:
    """
    新旧数据库备份分别使用兼容版本的工具；最终镜像无需整套客户端或数据库服务。
    """
    dockerfile = (Path(__file__).resolve().parents[3] / "docker" / "Dockerfile").read_text(encoding="utf-8")
    build, runtime = dockerfile.split("FROM base AS prepare_package")
    for major in (16, 18):
        assert f"postgresql{major}-client" in build
        assert f"postgresql{major}-client" not in runtime
    assert "for major in 16 18" in build
    assert "/usr/lib/postgresql/$major/bin" in build
    assert "postgresql$major/pg_dump" in build and "postgresql$major/pg_restore" in build
    assert "COPY --from=prepare_postgres /tools/ /" in runtime
    assert '/usr/lib/postgresql/*/bin/pg_*; do "$tool" --version' in runtime
