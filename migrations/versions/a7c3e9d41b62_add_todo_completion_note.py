"""add todo suggestion completion note

Revision ID: a7c3e9d41b62
Revises: f3a9d2c7b1e4
Create Date: 2026-12-09 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'a7c3e9d41b62'
down_revision = 'f3a9d2c7b1e4'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('todo_suggestion', schema=None) as batch_op:
        batch_op.add_column(sa.Column('completion_note', sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table('todo_suggestion', schema=None) as batch_op:
        batch_op.drop_column('completion_note')
