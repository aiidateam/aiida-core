###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Schema regression tests shared by storage migration backends."""

from pathlib import Path
from zipfile import ZipFile

import pytest
from alembic.command import stamp, upgrade

from aiida.manage.configuration import Profile
from aiida.storage.sqlite_zip.backend import SqliteZipBackend
from aiida.storage.sqlite_zip.migrator import _alembic_connect, list_versions
from aiida.storage.sqlite_zip.utils import DB_FILENAME, create_sqla_engine
from tests.storage.migrations.utils import reflect_schema

PROFILE_MAIN_VERSIONS = ('main_0001', 'main_0002', 'main_0003', 'main_0004')
REFERENCE_SCHEMAS = Path(__file__).parent / 'reference_schemas'


def _check_main_schema(version: str, backend: str, profile, data_regression) -> None:
    """Check the schema produced by a profile storage main revision."""
    migrator_class = profile.storage_cls.migrator
    with migrator_class(profile) as migrator:
        migrator.migrate_up(f'main@{version}')

    with migrator_class(profile) as migrator:
        assert migrator.get_schema_version_profile() == version
        data_regression.check(
            reflect_schema(migrator.connection),
            fullpath=REFERENCE_SCHEMAS / f'{backend}_{version}.yml',
        )


def _reflect_initialised_profile_schema(profile: Profile) -> tuple[str, dict]:
    """Return the head revision and schema of a freshly initialised profile."""
    with profile.storage_cls.migrator(profile) as migrator:
        migrator.initialise()
        return migrator.get_schema_version_head(), reflect_schema(migrator.connection)


def _reflect_initialised_archive_schema(tmp_path: Path) -> tuple[str, dict]:
    """Return the head revision and schema of a freshly initialised archive."""
    head_version = SqliteZipBackend.version_head()
    archive_path = tmp_path / 'archive.aiida'
    SqliteZipBackend.initialise(SqliteZipBackend.create_profile(archive_path))
    with ZipFile(archive_path) as archive:
        database_path = Path(archive.extract(DB_FILENAME, tmp_path))

    with _alembic_connect(database_path) as config:
        # Fresh archives record the revision in metadata.json. Stamp the extracted
        # copy so it has the same bookkeeping table as the migration snapshot.
        stamp(config, head_version)
        connection = config.attributes['connection']
        # Fresh archives can inherit this unused profile table from the shared models.
        connection.exec_driver_sql('DROP TABLE IF EXISTS db_dbsetting')
        schema = reflect_schema(connection)

    # Migrations use CHAR(32) for UUIDs; the models use VARCHAR(32). Both
    # declarations have TEXT affinity in SQLite.
    for columns in schema['columns'].values():
        for column in columns:
            if column['name'] == 'uuid' and column['type'] == 'VARCHAR(32)':
                column['type'] = 'CHAR(32)'

    return head_version, schema


@pytest.mark.parametrize('version', PROFILE_MAIN_VERSIONS)
def test_profile_main(version, migration_backend, migration_profile, data_regression):
    """Test that every main revision produces its reference schema."""
    _check_main_schema(version, migration_backend, migration_profile, data_regression)


@pytest.mark.parametrize(
    'backend', (pytest.param('psql_dos', marks=pytest.mark.requires_psql), 'sqlite_dos', 'sqlite_zip')
)
def test_initialised_schema_matches_head(backend, request, tmp_path, data_regression):
    """Check that fresh storage matches the reference schema produced by its head migration."""
    if backend == 'sqlite_zip':
        version, schema = _reflect_initialised_archive_schema(tmp_path)
    else:
        profile = request.getfixturevalue(f'{backend}_migration_profile')
        version, schema = _reflect_initialised_profile_schema(profile)

    data_regression.check(schema, fullpath=REFERENCE_SCHEMAS / f'{backend}_{version}.yml')


@pytest.mark.parametrize('version', [version for version in list_versions() if version.startswith('main')])
def test_sqlite_zip_main(version, tmp_path, data_regression):
    """Test that each SQLite archive migration produces its reference schema."""
    database_path = tmp_path / 'database.sqlite'

    with _alembic_connect(database_path) as config:
        upgrade(config, version)

    data_regression.check(
        reflect_schema(create_sqla_engine(database_path)),
        fullpath=REFERENCE_SCHEMAS / f'sqlite_zip_{version}.yml',
    )
