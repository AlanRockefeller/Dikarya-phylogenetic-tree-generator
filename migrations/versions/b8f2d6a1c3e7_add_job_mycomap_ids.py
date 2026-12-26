"""add indexed MycoMap BLAST and sequence ids to job

Revision ID: b8f2d6a1c3e7
Revises: e5b1c8d2f7a4
Create Date: 2026-12-24 00:00:00.000000

Both are copies of a number in the job's MycoMap result URL, for
GET /api/v1/mycomap/trees. `flask backfill-mycomap-ids` fills existing rows.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b8f2d6a1c3e7'
down_revision = 'e5b1c8d2f7a4'
branch_labels = None
depends_on = None


def upgrade():
    # ALTER TABLE queues behind any open transaction on job, and every query on
    # the live site would then queue behind it. Give up instead; retry later.
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("SET LOCAL lock_timeout = '5s'")
    with op.batch_alter_table('job', schema=None) as batch_op:
        batch_op.add_column(sa.Column('mycomap_blast_id', sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column('mycomap_sequence_id', sa.BigInteger(), nullable=True))
        batch_op.create_index('ix_job_mycomap_blast_id', ['mycomap_blast_id'], unique=False)
        batch_op.create_index('ix_job_mycomap_sequence_id', ['mycomap_sequence_id'], unique=False)


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("SET LOCAL lock_timeout = '5s'")
    with op.batch_alter_table('job', schema=None) as batch_op:
        batch_op.drop_index('ix_job_mycomap_sequence_id')
        batch_op.drop_index('ix_job_mycomap_blast_id')
        batch_op.drop_column('mycomap_sequence_id')
        batch_op.drop_column('mycomap_blast_id')
