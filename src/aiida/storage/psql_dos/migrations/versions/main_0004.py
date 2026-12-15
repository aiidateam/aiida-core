###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Add storage for v3 ``Data`` nodes: their data type, schema version, schema and content hash.

Existing nodes are left unchanged; the new columns stay empty on them, which marks them as schema version 0.

Revision ID: main_0004
Revises: main_0003
Create Date: 2026-12-13
"""

from aiida.storage.migrations.main_0004_data_schemas import create_data_schema_storage

revision = 'main_0004'
down_revision = 'main_0003'
branch_labels = None
depends_on = None


def upgrade():
    """Migrations for the upgrade."""
    create_data_schema_storage()


def downgrade():
    """Reject downgrading, as for ``main_0003``, which cannot be reversed either."""
    msg = 'Downgrading from main_0004 is not supported.'
    raise NotImplementedError(msg)
