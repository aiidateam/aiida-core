###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Unit tests for the ORM Backend class."""

from __future__ import annotations

import gc
import json
import logging
import pathlib
import subprocess
import sys
import textwrap
import uuid
import weakref
from unittest.mock import MagicMock

import pytest

from aiida import orm
from aiida.common import exceptions
from aiida.common.links import LinkType
from aiida.orm.entities import EntityTypes
from aiida.orm.implementation import storage_backend as storage_backend_module


class TestBackend:
    """Test backend."""

    @pytest.fixture(autouse=True)
    def init_test(self, backend):
        """Set up the backend."""
        self.backend = backend

    def test_transaction_nesting(self):
        """Test that transaction nesting works."""
        user = orm.User('initial@email.com').store()
        with self.backend.transaction():
            user.email = 'pre-failure@email.com'
            try:
                with self.backend.transaction():
                    user.email = 'failure@email.com'
                    assert user.email == 'failure@email.com'
                    raise RuntimeError
            except RuntimeError:
                pass
            assert user.email == 'pre-failure@email.com'
        assert user.email == 'pre-failure@email.com'

    def test_nested_transaction_outer_failure_rolls_back_inner(self):
        """A successful nested transaction must still roll back if the outer transaction fails."""
        outer = orm.Data()
        inner = orm.Data()

        with pytest.raises(RuntimeError, match='outer'):
            with self.backend.transaction():
                outer.store()
                with self.backend.transaction():
                    inner.store()
                raise RuntimeError('outer')

        for node_uuid in (outer.uuid, inner.uuid):
            with pytest.raises(exceptions.NotExistent):
                orm.load_node(uuid=node_uuid)

    def test_integrity_error_in_nested_transaction_preserves_outer_work(self):
        """A unique-constraint failure in a nested transaction must not take outer work down with it."""
        email = f'{uuid.uuid4().hex}@example.com'

        with self.backend.transaction():
            user = orm.User(email).store()
            with pytest.raises(exceptions.IntegrityError, match=r'(?i)unique'):
                with self.backend.transaction():
                    orm.User(email).store()

            # The session remains usable: further writes succeed and the outer transaction commits.
            later = orm.Data().store()

        assert orm.User.collection.get(email=email).pk == user.pk
        assert orm.load_node(uuid=later.uuid).pk == later.pk

    @pytest.mark.parametrize('operation', ('insert', 'update'))
    def test_integrity_error_caught_inside_transaction(self, operation):
        """Catching a failed write inside a transaction does not roll back other writes."""
        email = f'{uuid.uuid4().hex}@example.com'
        other_email = f'{uuid.uuid4().hex}@example.com'

        with self.backend.transaction():
            user = orm.User(email).store()
            other = orm.User(other_email).store()

            with pytest.raises(exceptions.IntegrityError, match=r'(?i)unique'):
                if operation == 'insert':
                    orm.User(email).store()
                else:
                    other.email = email

            assert other.email == other_email
            later = orm.Data().store()

        assert orm.User.collection.get(email=email).pk == user.pk
        assert orm.User.collection.get(email=other_email).pk == other.pk
        assert orm.load_node(uuid=later.uuid).pk == later.pk

    def test_integrity_error_without_transaction_keeps_session_usable(self):
        """A constraint failure outside any explicit transaction does not poison the session."""
        email = f'{uuid.uuid4().hex}@example.com'
        user = orm.User(email).store()

        with pytest.raises(exceptions.IntegrityError, match=r'(?i)unique'):
            orm.User(email).store()

        node = orm.Data().store()
        assert orm.load_node(uuid=node.uuid).pk == node.pk
        assert orm.User.collection.get(email=email).pk == user.pk

    def test_transaction(self):
        """Test that transaction nesting works."""
        user1 = orm.User('user1@email.com').store()
        user2 = orm.User('user2@email.com').store()

        try:
            with self.backend.transaction():
                assert self.backend.in_transaction
                user1.email = 'broken1@email.com'
                user2.email = 'broken2@email.com'
                raise RuntimeError
        except RuntimeError:
            pass
        assert user1.email == 'user1@email.com'
        assert user2.email == 'user2@email.com'

    def test_store_in_transaction(self):
        """Test that storing inside a transaction is correctly dealt with."""
        user1 = orm.User('user_store@email.com')
        with self.backend.transaction():
            user1.store()
        # the following shouldn't raise
        orm.User.collection.get(email='user_store@email.com')

        user2 = orm.User('user_store_fail@email.com')
        try:
            with self.backend.transaction():
                user2.store()
                raise RuntimeError
        except RuntimeError:
            pass

        with pytest.raises(exceptions.NotExistent):
            orm.User.collection.get(email='user_store_fail@email.com')

    def test_bulk_insert(self):
        """Test that bulk insert works."""
        rows = [{'email': uuid.uuid4().hex}, {'email': uuid.uuid4().hex}]
        # should fail if all fields are not given and allow_defaults=False
        with pytest.raises(exceptions.IntegrityError, match='Incorrect fields'):
            self.backend.bulk_insert(EntityTypes.USER, rows)
        pks = self.backend.bulk_insert(EntityTypes.USER, rows, allow_defaults=True)
        assert len(pks) == len(rows)
        for pk, row in zip(pks, rows):
            assert isinstance(pk, int)
            user = orm.User.collection.get(id=pk)
            assert user.email == row['email']

    def test_bulk_insert_in_transaction(self):
        """Test that bulk insert in a cancelled transaction is not committed."""
        rows = [{'email': uuid.uuid4().hex}, {'email': uuid.uuid4().hex}]
        try:
            with self.backend.transaction():
                self.backend.bulk_insert(EntityTypes.USER, rows, allow_defaults=True)
                raise RuntimeError
        except RuntimeError:
            pass
        for row in rows:
            with pytest.raises(exceptions.NotExistent):
                orm.User.collection.get(email=row['email'])

    def test_bulk_update(self):
        """Test that bulk update works."""
        prefix = uuid.uuid4().hex
        users = [orm.User(f'{prefix}-{i}').store() for i in range(3)]
        # should raise if the 'id' field is not present
        with pytest.raises(exceptions.IntegrityError, match="'id' field not given"):
            self.backend.bulk_update(EntityTypes.USER, [{'email': 'other'}])
        # should raise if a non-existent field is present
        with pytest.raises(exceptions.IntegrityError, match='Incorrect fields'):
            self.backend.bulk_update(EntityTypes.USER, [{'id': users[0].pk, 'x': 'other'}])
        self.backend.bulk_update(
            EntityTypes.USER, [{'id': users[0].pk, 'email': 'other0'}, {'id': users[1].pk, 'email': 'other1'}]
        )
        assert users[0].email == 'other0'
        assert users[1].email == 'other1'
        assert users[2].email == f'{prefix}-2'

    def test_bulk_update_in_transaction(self):
        """Test that bulk update in a cancelled transaction is not committed."""
        prefix = uuid.uuid4().hex
        users = [orm.User(f'{prefix}-{i}').store() for i in range(3)]
        try:
            with self.backend.transaction():
                self.backend.bulk_update(
                    EntityTypes.USER, [{'id': users[0].pk, 'email': 'random0'}, {'id': users[1].pk, 'email': 'random1'}]
                )
                raise RuntimeError
        except RuntimeError:
            pass
        for i, user in enumerate(users):
            assert user.email == f'{prefix}-{i}'

    def test_delete_nodes_and_connections(self):
        """Delete all nodes and connections."""
        # create node, link and add to group
        node = orm.Data()
        calc_node = orm.CalcFunctionNode().store()
        node.base.links.add_incoming(calc_node, link_type=LinkType.CREATE, link_label='link')
        node.store()
        node_pk = node.pk
        group = orm.Group('name').store()
        group.add_nodes([node])

        # checks before deletion
        orm.Node.collection.get(id=node_pk)
        assert len(calc_node.base.links.get_outgoing().all()) == 1
        assert len(group.nodes) == 1

        # cannot call outside a transaction
        with pytest.raises(AssertionError):
            self.backend.delete_nodes_and_connections([node_pk])

        with self.backend.transaction():
            self.backend.delete_nodes_and_connections([node_pk])

        # checks after deletion
        with pytest.raises(exceptions.NotExistent):
            orm.Node.collection.get(id=node_pk)
        assert len(calc_node.base.links.get_outgoing().all()) == 0
        assert len(group.nodes) == 0


def test_finalize_ignores_closed_backend(aiida_profile, caplog):
    """Test the finalizer does nothing when the backend was closed explicitly."""
    backend = aiida_profile.storage_cls(aiida_profile)
    release = MagicMock(wraps=backend._resources.release)
    backend._resources.release = release
    backend.close()
    release.assert_called_once_with()
    backend_repr = repr(backend)
    backend_reference = weakref.ref(backend)

    with caplog.at_level(logging.INFO, logger=storage_backend_module.LOGGER.name):
        del backend
        gc.collect()

    assert backend_reference() is None
    release.assert_called_once_with()
    assert f'StorageBackend {backend_repr} was not closed explicitly.' not in caplog.messages


def test_finalize_runs_at_interpreter_shutdown(tmp_path):
    """Test the backend finalizer runs when the interpreter exits."""
    marker = tmp_path / 'backend-finalized'
    storage_path = tmp_path / 'storage'
    config_dir = tmp_path / 'config'
    code = textwrap.dedent(
        f"""
        import os
        from pathlib import Path

        os.environ['AIIDA_PATH'] = {str(config_dir)!r}

        from aiida.storage.sqlite_temp.backend import SqliteTempBackend

        backend = SqliteTempBackend(SqliteTempBackend.create_profile(filepath={str(storage_path)!r}))

        class DummyRepo:
            def erase(self):
                Path({str(marker)!r}).write_text('closed')

        backend._resources.repo = DummyRepo()
        """
    )

    result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr
    assert marker.read_text() == 'closed'


def test_backup_not_implemented(aiida_config, backend, monkeypatch, tmp_path):
    """Test the backup functionality if the plugin does not implement it."""

    def _backup(*args, **kwargs):
        raise NotImplementedError

    monkeypatch.setattr(backend, '_backup', _backup)

    filepath_backup = tmp_path / 'backup_dir'

    with pytest.raises(NotImplementedError):
        backend.backup(str(filepath_backup))

    # The backup directory should have been initialized but then cleaned up when the plugin raised the exception
    assert not filepath_backup.is_dir()

    # Now create the backup directory with the config file and some other content to it.
    filepath_backup.mkdir()
    (filepath_backup / 'config.json').write_text(json.dumps(aiida_config.dictionary))
    (filepath_backup / 'backup-deadbeef').mkdir()

    with pytest.raises(NotImplementedError):
        backend.backup(str(filepath_backup))

    # The backup directory should not have been delete
    assert filepath_backup.is_dir()
    assert (filepath_backup / 'config.json').is_file()


def test_backup_implemented(backend, monkeypatch, tmp_path):
    """Test the backup functionality if the plugin does implement it."""

    def _backup(dest: str, keep: int | None = None):
        (pathlib.Path(dest) / 'backup.file').touch()

    monkeypatch.setattr(backend, '_backup', _backup)

    filepath_backup = tmp_path / 'backup_dir'
    backend.backup(str(filepath_backup))
    assert (filepath_backup / 'config.json').is_file()
    assert (filepath_backup / 'backup.file').is_file()


@pytest.mark.parametrize(
    'storage_backend',
    [
        pytest.param('core.sqlite_dos', id='sqlite'),
        pytest.param('core.psql_dos', id='postgresql', marks=pytest.mark.requires_psql),
    ],
)
def test_backup_collects_checkpoints_of_processes_sealed_during_backup(
    storage_backend,
    aiida_config,
    aiida_profile_factory,
    config_sqlite_dos,
    config_psql_dos,
    manager,
    tmp_path,
    monkeypatch,
):
    """Backup retains a finishing process's checkpoint in the snapshot and collects its source file afterward."""
    from aiida.orm.implementation.checkpoint_store import CheckpointBytes

    config = config_sqlite_dos() if storage_backend == 'core.sqlite_dos' else config_psql_dos()
    with aiida_profile_factory(aiida_config, storage_backend=storage_backend, storage_config=config):
        storage = manager.get_profile_storage()
        store = storage.checkpoint_store
        finished = orm.WorkChainNode().store()
        live = orm.WorkChainNode().store()
        data = CheckpointBytes(content=b'checkpoint')
        for node in (finished, live):
            store.write(node_uuid=node.uuid, data=data)
            node.set_checkpoint(f'checkpoint-pickle-v1:{data.digest}')
        orphan_uuid: str = str(uuid.uuid4())
        store.write(node_uuid=orphan_uuid, data=data)
        directory: pathlib.Path = storage.get_checkpoint_directory()
        finished_path: pathlib.Path = directory / f'{finished.uuid}-{data.digest}.pkl'
        live_path: pathlib.Path = directory / f'{live.uuid}-{data.digest}.pkl'
        orphan_path: pathlib.Path = directory / f'{orphan_uuid}-{data.digest}.pkl'
        copy = storage._backup_checkpoints

        def finish_before_copy(**kwargs):
            finished.delete_checkpoint()
            store.discard_all(node_uuid=finished.uuid)
            finished.seal()
            assert finished_path.is_file(), 'Backup must retain the checkpoint referenced by its database snapshot.'
            copy(**kwargs)

        monkeypatch.setattr(storage, '_backup_checkpoints', finish_before_copy)
        storage.backup(str(tmp_path))

        assert (tmp_path / 'last-backup' / directory.name / finished_path.name).read_bytes() == data.content
        assert not finished_path.exists()
        assert live_path.read_bytes() == data.content
        assert orphan_path.read_bytes() == data.content


@pytest.mark.parametrize(
    'storage_backend',
    [
        pytest.param('core.sqlite_dos', id='sqlite'),
        pytest.param('core.psql_dos', id='postgresql', marks=pytest.mark.requires_psql),
        pytest.param('core.sqlite_temp', id='sqlite_temp'),
    ],
)
def test_transaction_rolls_back_root_commit_failure(
    storage_backend, aiida_config, aiida_profile_factory, config_sqlite_dos, config_psql_dos, manager
):
    """A failed root commit leaves no pending changes for a later successful transaction to commit."""
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session

    configs = {'core.sqlite_dos': config_sqlite_dos, 'core.psql_dos': config_psql_dos, 'core.sqlite_temp': dict}
    with aiida_profile_factory(
        aiida_config, storage_backend=storage_backend, storage_config=configs[storage_backend]()
    ):
        storage = manager.get_profile_storage()
        node = orm.Int(1).store()
        node.base.extras.set('marker', 'old')
        assert node.base.extras.get('marker') == 'old'
        session = storage.get_session()
        assert session.in_transaction()
        failed = []

        def fail_root_commit(session: Session) -> None:
            if not session.in_nested_transaction() and not failed:
                failed.append(True)
                raise OperationalError('COMMIT', {}, RuntimeError('root commit failed'))

        event.listen(session, 'before_commit', fail_root_commit)
        try:
            with pytest.raises(OperationalError, match='root commit failed'):
                with storage.transaction():
                    node.base.extras.set('marker', 'new')
        finally:
            event.remove(session, 'before_commit', fail_root_commit)
        assert failed == [True]
        assert node.base.extras.get('marker') == 'old'
        with storage.transaction():
            node.base.extras.set('recovered', True)
        assert node.base.extras.get('marker') == 'old'
        assert node.base.extras.get('recovered') is True


@pytest.mark.parametrize('storage_backend', ['core.sqlite_dos', 'core.sqlite_temp'])
def test_transaction_body_failure_releases_new_sqlite_root(
    storage_backend, aiida_config, aiida_profile_factory, config_sqlite_dos, manager, monkeypatch, tmp_path
):
    """A physical root begun after an ordinary read must not strand the SQLite writer lock."""
    import sqlite3

    from aiida.storage.sqlite_temp import backend as temp_backend

    filepath = tmp_path / 'temporary.sqlite'
    create_engine = temp_backend.create_sqla_engine

    def file_engine(path, **kwargs):
        # Each SQLiteTemp initialization needs its own database, but also an independent lock observer.
        nonlocal filepath
        assert path == ':memory:'
        filepath = tmp_path / f'{uuid.uuid4().hex}.sqlite'
        return create_engine(path=filepath, **kwargs)

    monkeypatch.setattr(temp_backend, 'create_sqla_engine', file_engine)
    config = config_sqlite_dos() if storage_backend == 'core.sqlite_dos' else {}
    with aiida_profile_factory(aiida_config, storage_backend=storage_backend, storage_config=config):
        storage = manager.get_profile_storage()
        if storage_backend == 'core.sqlite_dos':
            filepath = storage.filepath_database
        node = orm.Int(1).store()
        assert node.label == ''
        session = storage.get_session()
        assert session.in_transaction()
        assert not session.connection().connection.driver_connection.in_transaction
        try:
            with pytest.raises(RuntimeError, match='body failed'):
                with storage.transaction():
                    node.label = 'failed'
                    raise RuntimeError('body failed')
            with sqlite3.connect(filepath, timeout=0) as writer:
                writer.execute('UPDATE db_dbnode SET label = ? WHERE id = ?', ('independent', node.pk))
            assert node.label == 'independent'
        finally:
            session.rollback()
