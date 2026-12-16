"""posts.format, posts.carousel, posts.ig_children (CUT-87 text carousel)

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-16 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # nullable first, backfill, then NOT NULL: autogenerate's bare NOT NULL dies on old rows
    op.add_column("posts", sa.Column("format", sa.String(16), nullable=True))
    op.execute("UPDATE posts SET format = 'single' WHERE format IS NULL")
    op.alter_column("posts", "format", nullable=False, server_default="single")
    op.add_column("posts", sa.Column("carousel", sa.JSON(), nullable=True))
    op.add_column("posts", sa.Column("ig_children", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("posts", "ig_children")
    op.drop_column("posts", "carousel")
    op.drop_column("posts", "format")
