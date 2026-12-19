"""新增站点公告表

保存站点数据统计任务从站点首页解析到的最近一个月公告。

Revision ID: f1a2b3c4d5e6
Revises: e3c4a5b6d7f8
Create Date: 2026-12-19 00:00:00.000000

"""
from alembic import op

# revision identifiers, used by Alembic.
revision = 'f1a2b3c4d5e6'
down_revision = 'e3c4a5b6d7f8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    table_exists = bool(conn.exec_driver_sql('PRAGMA table_info("SITE_NOTICE")').fetchall())
    if not table_exists:
        conn.exec_driver_sql(
            'CREATE TABLE "SITE_NOTICE" ('
            '"ID" INTEGER NOT NULL, "URL" TEXT, "SITE" TEXT, "NOTICE_KEY" TEXT, '
            '"TITLE" TEXT, "CONTENT" TEXT, "PUB_DATE" TEXT, "LINK" TEXT, '
            '"UPDATE_AT" TEXT, PRIMARY KEY ("ID"))'
        )
    conn.exec_driver_sql(
        'CREATE UNIQUE INDEX IF NOT EXISTS "UN_INDX_SITE_NOTICE_KEY" '
        'ON "SITE_NOTICE" ("URL", "NOTICE_KEY")'
    )
    conn.exec_driver_sql(
        'CREATE INDEX IF NOT EXISTS "INDX_SITE_NOTICE_DATE" '
        'ON "SITE_NOTICE" ("PUB_DATE")'
    )


def downgrade() -> None:
    pass
