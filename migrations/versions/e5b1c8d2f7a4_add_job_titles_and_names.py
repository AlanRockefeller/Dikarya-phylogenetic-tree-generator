"""add job titles and custom URL names

Revision ID: e5b1c8d2f7a4
Revises: a7c3e9d41b62
Create Date: 2026-12-15 00:00:00.000000

`job.title` is what a person typed and is never written automatically;
`job.auto_title` is the most-common-genus / observation title the worker
computes. `job_name` holds every custom URL a tree has ever had: the row with
`retired_at IS NULL` is current, every other row is a permanent redirect.
`name_key` (the name lower-cased) is unique across all rows, current and
retired, so a name is never handed to a second tree. There is deliberately no
foreign key to job: a purged job's names must stay reserved after its row is
gone.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'e5b1c8d2f7a4'
down_revision = 'a7c3e9d41b62'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('job', schema=None) as batch_op:
        batch_op.add_column(sa.Column('title', sa.String(length=200), nullable=True))
        batch_op.add_column(sa.Column('auto_title', sa.String(length=200), nullable=True))

    op.create_table(
        'job_name',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('job_id', sa.String(length=64), nullable=False),
        sa.Column('name', sa.String(length=80), nullable=False),
        sa.Column('name_key', sa.String(length=80), nullable=False),
        sa.Column('claimed_by', sa.Integer(), nullable=True),
        sa.Column('claimed_at', sa.DateTime(), nullable=False),
        sa.Column('retired_at', sa.DateTime(), nullable=True),
        sa.Column('retired_by', sa.Integer(), nullable=True),
        sa.Column('retired_reason', sa.String(length=16), nullable=True),
    )
    op.create_index('ix_job_name_name_key', 'job_name', ['name_key'], unique=True)
    op.create_index('ix_job_name_job_id', 'job_name', ['job_id'], unique=False)
    op.create_index('ix_job_name_claimed_by', 'job_name', ['claimed_by'], unique=False)
    op.create_index('ix_job_name_retired_by', 'job_name', ['retired_by'], unique=False)


def downgrade():
    # Published links depend on job_name, and typed titles live only in
    # job.title: dropping them would free every name for another tree. Refuse
    # once anything has been written; export and clear the data by hand first
    # if a rollback is really meant.
    bind = op.get_bind()
    names = bind.execute(sa.text("SELECT COUNT(*) FROM job_name")).scalar() or 0
    titles = bind.execute(sa.text("SELECT COUNT(*) FROM job WHERE title IS NOT NULL")).scalar() or 0
    if names or titles:
        raise RuntimeError(
            f"Refusing to downgrade e5b1c8d2f7a4: {names} custom URL name row(s) and "
            f"{titles} typed title(s) exist. Back up job_name and job.title, then "
            "delete them deliberately before downgrading."
        )
    op.drop_index('ix_job_name_retired_by', table_name='job_name')
    op.drop_index('ix_job_name_claimed_by', table_name='job_name')
    op.drop_index('ix_job_name_job_id', table_name='job_name')
    op.drop_index('ix_job_name_name_key', table_name='job_name')
    op.drop_table('job_name')
    with op.batch_alter_table('job', schema=None) as batch_op:
        batch_op.drop_column('auto_title')
        batch_op.drop_column('title')
