"""The comment on the ``step_requests`` table says what reads ``step_name``.

Revision ID: 0005
Revises: 0004

Changes only the table comment. The previous release does not read table comments, so its tables
stay usable by that release, as the package docstring requires.
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_BEFORE = (
    "The relational face of every step request the system has seen: the fields of the request"
    " entity a query needs (claim matches a worker's StepSpec on step_name), keyed by the"
    " fingerprint, the way nodes are stored as rows beside their identity. One row per distinct"
    " call, written when the call is first requested and never changed; attempts and cache"
    " entries reference it."
)
_AFTER = (
    "The relational face of every step request the system has seen: the fields of the request"
    " entity a query needs (step_name, which a job's status shows and cache selections filter"
    " by), keyed by the fingerprint, the way nodes are stored as rows beside their identity. One"
    " row per distinct call, written when the call is first requested and never changed; attempts"
    " and cache entries reference it."
)


def upgrade() -> None:
    op.create_table_comment("step_requests", _AFTER, existing_comment=_BEFORE)


def downgrade() -> None:
    op.create_table_comment("step_requests", _BEFORE, existing_comment=_AFTER)
