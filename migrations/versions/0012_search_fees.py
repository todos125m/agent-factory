"""Record the search component of new calls without repricing historical usage."""
import sqlalchemy as sa
from alembic import op

revision = "0012_search_fees"
down_revision = "0011_agent_output_schema"


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("model_calls")
    if not any(c["name"] == "web_search_cost_usd" for c in columns):
        op.add_column("model_calls", sa.Column("web_search_cost_usd", sa.Float(), nullable=True))


def downgrade():
    op.drop_column("model_calls", "web_search_cost_usd")
