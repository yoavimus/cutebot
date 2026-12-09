"""anchors table, posts.anchor_id, stock_images description (M12.1)

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-09 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "anchors",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("brand_id", sa.Integer(), sa.ForeignKey("brands.id"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("event_date", sa.Date(), nullable=True),
        sa.Column("image_ref", sa.Text(), nullable=True),
        sa.Column("uses_left", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_anchors_brand_id", "anchors", ["brand_id"])
    op.add_column(
        "posts",
        sa.Column(
            "anchor_id",
            sa.Integer(),
            sa.ForeignKey("anchors.id", name="fk_posts_anchor_id"),
            nullable=True,
        ),
    )
    op.add_column("stock_images", sa.Column("description", sa.Text(), nullable=True))
    op.add_column(
        "stock_images", sa.Column("described_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("stock_images", "described_at")
    op.drop_column("stock_images", "description")
    op.drop_constraint("fk_posts_anchor_id", "posts", type_="foreignkey")
    op.drop_column("posts", "anchor_id")
    op.drop_index("ix_anchors_brand_id", table_name="anchors")
    op.drop_table("anchors")
