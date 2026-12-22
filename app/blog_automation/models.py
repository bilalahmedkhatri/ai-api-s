"""Central grants on separate metadata: lifespan create_all cannot migrate these."""

import sqlalchemy as sa

from app.models.dashboard import Membership
from app.models.db_models import AccessAPIKey

metadata = sa.MetaData()
grants = sa.Table(
    "blog_automation_grants", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("access_api_key_id", sa.Integer, sa.ForeignKey(AccessAPIKey.id, ondelete="CASCADE"), nullable=False),
    sa.Column("membership_id", sa.Integer, sa.ForeignKey(Membership.id, ondelete="CASCADE"), nullable=False),
    sa.Column("app_key", sa.String(40), nullable=False),
    *[sa.Column(f"can_{name}", sa.Boolean, nullable=False, server_default=sa.false())
      for name in ("read", "upload", "create", "update", "publish")],
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("revoked_at", sa.DateTime(timezone=True)),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.UniqueConstraint("access_api_key_id", "app_key", name="uq_blog_automation_key_app"),
)
