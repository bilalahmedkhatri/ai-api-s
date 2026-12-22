"""Add explicit per-key blog targets and capabilities to the central database."""

import sqlalchemy as sa
from alembic import op

revision = "ba20d619c2f1"
down_revision = "9c42d170b6e1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "blog_automation_grants",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("access_api_key_id", sa.Integer, sa.ForeignKey("access_apikey.id", ondelete="CASCADE"), nullable=False),
        sa.Column("membership_id", sa.Integer, sa.ForeignKey("memberships.id", ondelete="CASCADE"), nullable=False),
        sa.Column("app_key", sa.String(40), nullable=False),
        *[sa.Column(f"can_{name}", sa.Boolean, nullable=False, server_default=sa.false())
          for name in ("read", "upload", "create", "update", "publish")],
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("access_api_key_id", "app_key", name="uq_blog_automation_key_app"),
    )


def downgrade():
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT count(*) FROM blog_automation_grants")).scalar_one():
        raise RuntimeError("Refusing to discard existing automation grants.")
    op.drop_table("blog_automation_grants")
