###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Data schema storage shared by the ``main_0004`` revisions.

Keep this schema fixed for historical migrations; later revisions should define
schema changes separately.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

SCHEMA_FK = 'fk_db_dbnode_data_schema_id_db_dbdataschema'
SCHEMA_INDEX = 'ix_db_dbnode_db_dbnode_data_schema_id'


def create_data_schema_storage() -> None:
    """Create the data schema table and the node columns of v3 ``Data`` nodes.

    Every new column is nullable and left empty on existing nodes: they were not written from a v3 ``Data`` class,
    which is how they are recognised as schema version 0.
    """
    sqlite = op.get_bind().dialect.name == 'sqlite'
    op.create_table(
        'db_dbdataschema',
        sa.Column('id', sa.Integer(), nullable=False, primary_key=True),
        sa.Column('hash', sa.String(length=64), nullable=False),
        sa.Column('content', sa.JSON() if sqlite else JSONB(), nullable=False),
        sa.UniqueConstraint('hash', name='uq_db_dbdataschema_hash'),
    )
    op.add_column('db_dbnode', sa.Column('data_type', sa.String(length=255), nullable=True))
    op.add_column('db_dbnode', sa.Column('data_version', sa.Integer(), nullable=True))
    if sqlite:
        # Adding an inline foreign key to a nullable column avoids rebuilding db_dbnode. The default NO ACTION is
        # used rather than RESTRICT, as for ``owner_id``: deferred, it gives the same protection.
        op.execute(
            sa.text(
                f'ALTER TABLE db_dbnode ADD COLUMN data_schema_id INTEGER CONSTRAINT {SCHEMA_FK} '
                'REFERENCES db_dbdataschema (id) DEFERRABLE INITIALLY DEFERRED'
            )
        )
    else:
        op.add_column('db_dbnode', sa.Column('data_schema_id', sa.Integer(), nullable=True))
        op.create_foreign_key(
            SCHEMA_FK,
            'db_dbnode',
            'db_dbdataschema',
            ['data_schema_id'],
            ['id'],
            deferrable=True,
            initially='DEFERRED',
        )
    op.add_column('db_dbnode', sa.Column('content_hash', sa.String(length=64), nullable=True))
    op.add_column('db_dbnode', sa.Column('hash_scheme', sa.String(length=32), nullable=True))
    op.create_index(SCHEMA_INDEX, 'db_dbnode', ['data_schema_id'])
    op.create_index('ix_db_dbnode_db_dbnode_data_type', 'db_dbnode', ['data_type'])
    op.create_index('ix_db_dbnode_db_dbnode_content_hash', 'db_dbnode', ['content_hash'])
    if not sqlite:
        op.create_index(
            'ix_pat_db_dbnode_data_type',
            'db_dbnode',
            ['data_type'],
            postgresql_using='btree',
            postgresql_ops={'data_type': 'varchar_pattern_ops'},
        )
