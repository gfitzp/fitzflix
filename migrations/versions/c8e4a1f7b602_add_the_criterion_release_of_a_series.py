"""Add the Criterion release of a TV series

Some Criterion releases are TV series. A series gets the Criterion
columns that a film has, without the title of the set: the series is the
set. All the columns start empty. The Criterion refresh fills the spine
number and the page id of a series that has a release.

The downgrade drops the columns and their values.

Revision ID: c8e4a1f7b602
Revises: b5d2f8a1c937
Create Date: 2026-12-15 14:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "c8e4a1f7b602"
down_revision = "b5d2f8a1c937"
branch_labels = None
depends_on = None

QUALITY_KEY = "fk_tv_series_criterion_quality_id"


def upgrade():
    op.add_column("tv_series", sa.Column("criterion_spine_number", sa.Integer()))
    op.add_column("tv_series", sa.Column("criterion_film_id", sa.String(length=255)))
    op.add_column("tv_series", sa.Column("criterion_in_print", sa.Boolean()))
    op.add_column("tv_series", sa.Column("criterion_disc_owned", sa.Boolean()))
    op.add_column("tv_series", sa.Column("criterion_quality_id", sa.Integer()))
    op.create_foreign_key(
        QUALITY_KEY, "tv_series", "ref_quality", ["criterion_quality_id"], ["id"]
    )


def downgrade():
    op.drop_constraint(QUALITY_KEY, "tv_series", type_="foreignkey")
    op.drop_column("tv_series", "criterion_quality_id")
    op.drop_column("tv_series", "criterion_disc_owned")
    op.drop_column("tv_series", "criterion_in_print")
    op.drop_column("tv_series", "criterion_film_id")
    op.drop_column("tv_series", "criterion_spine_number")
