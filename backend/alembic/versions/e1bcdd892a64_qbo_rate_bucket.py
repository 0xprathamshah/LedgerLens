"""Add qbo_rate_bucket — the shared per-realm QuickBooks rate limiter.

Intuit enforces ~500 requests/minute per realm, on the company rather than on our
process, so the budget has to be shared across workers. Refill is computed from
`updated_at` inside one atomic UPDATE, which is why there is no separate
last-refill column.

Revision ID: e1bcdd892a64
Revises: 8c9669ce0dc3
Create Date: 2026-08-25 18:51:59.929846
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = 'e1bcdd892a64'
down_revision: str | None = '8c9669ce0dc3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('qbo_rate_bucket',
    sa.Column('realm_id', sa.String(length=64), nullable=False),
    sa.Column('tokens', sa.Float(), nullable=False),
    sa.Column('capacity', sa.Integer(), nullable=False),
    sa.Column('refill_per_second', sa.Float(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('realm_id', name=op.f('pk_qbo_rate_bucket'))
    )


def downgrade() -> None:
    op.drop_table('qbo_rate_bucket')
