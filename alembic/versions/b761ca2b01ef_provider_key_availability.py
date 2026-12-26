"""Persist provider-key cooldown and UTC quota day without altering key state."""

import datetime

import sqlalchemy as sa
from alembic import op

revision = "b761ca2b01ef"
down_revision = "ba20d619c2f1"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("provider_api_keys", sa.Column("quota_day", sa.Date(), nullable=True))
    op.add_column(
        "provider_api_keys", sa.Column("cooldown_until", sa.DateTime(timezone=True), nullable=True)
    )
    # Preserve usage already accrued on the deployment day, even for disabled keys.
    keys = sa.table("provider_api_keys", sa.column("quota_day", sa.Date()))
    op.execute(keys.update().values(quota_day=datetime.datetime.now(datetime.UTC).date()))


def downgrade():
    op.drop_column("provider_api_keys", "cooldown_until")
    op.drop_column("provider_api_keys", "quota_day")
