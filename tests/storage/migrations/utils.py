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
    """Reflect foreign keys, recovering inline SQLite constraints on ``db_dbnode`` when needed.

    SQLAlchemy's SQLite inspector finds the local column and reference target of
    an inline foreign key but can omit its name and deferral options. For example::

        CREATE TABLE child (
            parent_id INTEGER CONSTRAINT fk_parent REFERENCES parent (id)
                DEFERRABLE INITIALLY DEFERRED
        );

    The inspector reports ``parent_id -> parent(id)`` but can miss ``fk_parent``
    and ``DEFERRABLE INITIALLY DEFERRED``. Migrations add ``db_dbnode.owner_id``
    and ``db_dbnode.data_schema_id`` this way, so read those details from the
    stored DDL, letting tests compare the inline constraints with their
    table-level counterparts without assuming the expected values.
    """
    foreign_keys = inspector.get_foreign_keys(table_name)
    if inspector.dialect.name != 'sqlite' or table_name != 'db_dbnode':
        return foreign_keys

    unnamed = [fk for fk in foreign_keys if not fk['name'] and len(fk['constrained_columns']) == 1]
    if not unnamed:
        return foreign_keys

    bind = inspector.bind
    with bind.connect() if isinstance(bind, Engine) else nullcontext(bind) as connection:
        ddl = connection.execute(text("SELECT sql FROM sqlite_master WHERE name = 'db_dbnode'")).scalar_one()
    recovered: dict[int, ReflectedForeignKeyConstraint] = {}
    for fk in unnamed:
        column, referred = fk['constrained_columns'][0], fk['referred_table']
        pattern = rf'{column} INTEGER CONSTRAINT (\w+) REFERENCES {referred} \(id\) DEFERRABLE INITIALLY (\w+)'
        match = re.search(pattern, ddl)
        if match:
            recovered[id(fk)] = {
                **fk,
                'name': match[1],
                'options': {**fk.get('options', {}), 'deferrable': True, 'initially': match[2]},
            }
    return [recovered.get(id(fk), fk) for fk in foreign_keys]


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
