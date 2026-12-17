###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Tests shared by profile storage backends for ``main_0003``."""

import pytest
import sqlalchemy as sa

from aiida.common import timezone
from aiida.common.utils import get_new_uuid


@pytest.mark.parametrize('revision', ('main_0002', 'main_0003'))
def test_downgrade_rejected(migration_profile, revision):
    """Reject profile downgrades without changing the schema revision."""
    with migration_profile.storage_cls.migrator(migration_profile) as migrator:
        migrator.migrate_up(f'main@{revision}')

        with pytest.raises(NotImplementedError, match='Profile storage downgrades are not supported'):
            migrator.migrate_down('main@main_0001')

        assert migrator.get_schema_version_profile() == revision


def test_migrate_legacy_code(migration_profile):
    """Test that legacy ``Code`` nodes are rewritten to modern code plugins."""
    migrator_class = migration_profile.storage_cls.migrator

    with migrator_class(migration_profile) as migrator:
        migrator.migrate_up('main@main_0002')

        user_model = migrator.get_current_table('db_dbuser')
        node_model = migrator.get_current_table('db_dbnode')

        with migrator.session() as session:
            user = user_model(email='test', first_name='test', last_name='test', institution='test')
            session.add(user)
            session.commit()

            remote = node_model(
                uuid=get_new_uuid(),
                user_id=user.id,
                ctime=timezone.now(),
                mtime=timezone.now(),
                label='test',
                description='',
                node_type='data.core.code.Code.',
                repository_metadata={},
                attributes={
                    'is_local': False,
                    'remote_exec_path': '/usr/bin/add.sh',
                    'input_plugin': 'core.arithmetic.add',
                    'prepend_text': 'module load add',
                    'append_text': '',
                },
                extras={'_aiida_hash': 'hash', 'hidden': True},
            )
            local = node_model(
                uuid=get_new_uuid(),
                user_id=user.id,
                ctime=timezone.now(),
                mtime=timezone.now(),
                label='test',
                description='',
                node_type='data.core.code.Code.',
                repository_metadata={},
                attributes={'is_local': True, 'local_executable': 'add.sh', 'input_plugin': 'core.arithmetic.add'},
                extras={'_aiida_hash': 'hash'},
            )
            local_with_filepath = node_model(
                uuid=get_new_uuid(),
                user_id=user.id,
                ctime=timezone.now(),
                mtime=timezone.now(),
                label='test',
                description='',
                node_type='data.core.code.Code.',
                repository_metadata={},
                attributes={'is_local': True, 'filepath_executable': 'existing.sh'},
                extras={},
            )
            installed = node_model(
                uuid=get_new_uuid(),
                user_id=user.id,
                ctime=timezone.now(),
                mtime=timezone.now(),
                label='test',
                description='',
                node_type='data.core.code.installed.InstalledCode.',
                repository_metadata={},
                attributes={'filepath_executable': '/usr/bin/bash'},
                extras={'_aiida_hash': 'hash', 'hidden': False},
            )
            session.add_all((remote, local, local_with_filepath, installed))
            session.commit()

            remote_id = remote.id
            local_id = local.id
            local_with_filepath_id = local_with_filepath.id
            installed_id = installed.id

        migrator.migrate_up('main@main_0003')

        assert migrator.get_schema_version_profile() == 'main_0003'

        node_model = migrator.get_current_table('db_dbnode')

        with migrator.session() as session:
            remote = session.query(node_model).filter(node_model.id == remote_id).one()
            assert remote.node_type == 'data.core.code.installed.InstalledCode.'
            assert remote.attributes == {
                'filepath_executable': '/usr/bin/add.sh',
                'input_plugin': 'core.arithmetic.add',
                'prepend_text': 'module load add',
                'append_text': '',
            }
            assert remote.extras == {'is_hidden': True}
            assert remote.extras['is_hidden'] is True

            local = session.query(node_model).filter(node_model.id == local_id).one()
            assert local.node_type == 'data.core.code.portable.PortableCode.'
            assert local.attributes == {'filepath_executable': 'add.sh', 'input_plugin': 'core.arithmetic.add'}
            assert local.extras == {}

            local_with_filepath = session.query(node_model).filter(node_model.id == local_with_filepath_id).one()
            assert local_with_filepath.node_type == 'data.core.code.portable.PortableCode.'
            assert local_with_filepath.attributes == {'filepath_executable': 'existing.sh'}

            installed = session.query(node_model).filter(node_model.id == installed_id).one()
            assert installed.node_type == 'data.core.code.installed.InstalledCode.'
            assert installed.attributes == {'filepath_executable': '/usr/bin/bash'}
            assert installed.extras == {'_aiida_hash': 'hash', 'is_hidden': False}
            assert installed.extras['is_hidden'] is False


def test_ownership_migration_preserves_provenance(migration_profile):
    """Check that adding ownership storage leaves existing provenance intact.

    Unlike the empty-database schema checks, this upgrades a profile with a
    live provenance link. On SQLite, rebuilding ``db_dbnode`` with foreign keys
    enabled can fail or disturb links that still reference it.
    """
    with migration_profile.storage_cls.migrator(migration_profile) as migrator:
        migrator.migrate_up('main@main_0002')
        assert not sa.inspect(migrator.connection).has_table('db_dbmembership')
        migrator.connection.commit()
        user_model = migrator.get_current_table('db_dbuser')
        node_model = migrator.get_current_table('db_dbnode')
        link_model = migrator.get_current_table('db_dblink')
        with migrator.session() as session:
            user = user_model(email='test@localhost', first_name='', last_name='', institution='')
            session.add(user)
            session.flush()
            leaf, process = (
                node_model(
                    uuid=get_new_uuid(),
                    user_id=user.id,
                    node_type=node_type,
                    ctime=timezone.now(),
                    mtime=timezone.now(),
                    label='',
                    description='',
                    repository_metadata={},
                    attributes={},
                    extras={'_aiida_hash': 'unchanged'},
                )
                for node_type in ('data.core.int.Int.', 'process.calculation.calcjob.CalcJobNode.')
            )
            session.add_all((leaf, process))
            session.flush()
            leaf_id, process_id = leaf.id, process.id
            session.add(link_model(input_id=leaf_id, output_id=process_id, type='input_calc', label='input'))
            session.commit()

        migrator.migrate_up('main@main_0003')
        migrator.connection.commit()
        assert migrator.get_schema_version_profile() == 'main_0003'
        node_model = migrator.get_current_table('db_dbnode')
        link_model = migrator.get_current_table('db_dblink')
        member_model = migrator.get_current_table('db_dbmembership')
        with migrator.session() as session:
            leaf, process = (session.get(node_model, pk) for pk in (leaf_id, process_id))
            assert leaf.owner_id is process.owner_id is None
            assert leaf.extras == process.extras == {'_aiida_hash': 'unchanged'}
            assert session.query(member_model).count() == 0
            link = session.query(link_model).one()
            assert (link.input_id, link.output_id, link.label, link.type) == (
                leaf_id,
                process_id,
                'input',
                'input_calc',
            )
