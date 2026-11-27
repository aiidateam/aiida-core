###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Utilities for reflecting storage schemas in tests."""

import re
from contextlib import nullcontext

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine, Inspector
from sqlalchemy.engine.interfaces import ReflectedForeignKeyConstraint


def reflect_foreign_keys(inspector: Inspector, table_name: str) -> list[ReflectedForeignKeyConstraint]:
    """Reflect foreign keys, recovering the inline SQLite ownership constraint when needed.

    SQLAlchemy's SQLite inspector finds the local column and reference target of
    an inline foreign key but can omit its name and deferral options. For example::

        CREATE TABLE child (
            parent_id INTEGER CONSTRAINT fk_parent REFERENCES parent (id)
                DEFERRABLE INITIALLY DEFERRED
        );

    The inspector reports ``parent_id -> parent(id)`` but can miss ``fk_parent``
    and ``DEFERRABLE INITIALLY DEFERRED``. For ``db_dbnode.owner_id``, read those
    details from the stored DDL so tests can compare the inline constraint with
    its table-level counterpart without assuming the expected values.
    """
    foreign_keys = inspector.get_foreign_keys(table_name)
    if inspector.dialect.name != 'sqlite' or table_name != 'db_dbnode':
        return foreign_keys

    owner_fk = next((fk for fk in foreign_keys if fk['constrained_columns'] == ['owner_id'] and not fk['name']), None)
    if owner_fk is None:
        return foreign_keys

    bind = inspector.bind
    with bind.connect() if isinstance(bind, Engine) else nullcontext(bind) as connection:
        ddl = connection.execute(text("SELECT sql FROM sqlite_master WHERE name = 'db_dbnode'")).scalar_one()
    match = re.search(r'owner_id INTEGER CONSTRAINT (\w+) REFERENCES db_dbnode \(id\) DEFERRABLE INITIALLY (\w+)', ddl)
    if match:
        recovered_fk: ReflectedForeignKeyConstraint = {
            **owner_fk,
            'name': match[1],
            'options': {**owner_fk.get('options', {}), 'deferrable': True, 'initially': match[2]},
        }
        return [recovered_fk if fk is owner_fk else fk for fk in foreign_keys]
    return foreign_keys


def reflect_schema(bind: Connection | Engine) -> dict:
    """Create a backend-independent representation of a database schema."""
    inspector = inspect(bind)
    table_names = sorted(inspector.get_table_names())

    columns = {}
    primary_keys = {}
    unique_constraints = {}
    check_constraints = {}
    foreign_keys = {}
    indexes = {}

    for table_name in table_names:
        columns[table_name] = [
            {
                'name': column['name'],
                'type': str(column['type']),
                'nullable': column['nullable'],
                'default': column['default'],
            }
            for column in inspector.get_columns(table_name)
        ]
        primary_keys[table_name] = inspector.get_pk_constraint(table_name)
        unique_constraints[table_name] = sorted(
            inspector.get_unique_constraints(table_name), key=lambda constraint: constraint['name'] or ''
        )
        check_constraints[table_name] = sorted(
            inspector.get_check_constraints(table_name), key=lambda constraint: constraint['name'] or ''
        )
        foreign_keys[table_name] = sorted(
            reflect_foreign_keys(inspector, table_name),
            key=lambda constraint: (constraint['name'] or '', constraint['constrained_columns']),
        )
        # PostgreSQL indexes carry a legacy `include_columns` key in SQLAlchemy 2.0 that 2.1 drops; the same columns
        # remain under `dialect_options['postgresql_include']`.
        indexes[table_name] = [
            {key: value for key, value in index.items() if key != 'include_columns'}
            for index in sorted(inspector.get_indexes(table_name), key=lambda index: index['name'] or '')
        ]

    return {
        'columns': columns,
        'constraints': {
            'primary_keys': primary_keys,
            'unique': unique_constraints,
            'check': check_constraints,
        },
        'foreign_keys': foreign_keys,
        'indexes': indexes,
    }
