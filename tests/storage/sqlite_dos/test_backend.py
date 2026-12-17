"""Tests for :mod:`aiida.storage.sqlite_dos.backend`."""

import pathlib
import uuid
from unittest.mock import MagicMock

import pytest

from aiida.storage.sqlite_dos.backend import FILENAME_CONTAINER, FILENAME_DATABASE, SqliteDosStorage


@pytest.mark.usefixtures('chdir_tmp_path')
def test_model():
    """Test :class:`aiida.storage.sqlite_dos.backend.SqliteDosStorage.CliModel`."""
    filepath = pathlib.Path.cwd() / 'archive.aiida'
    model = SqliteDosStorage.CliModel(filepath=filepath.name)
    assert pathlib.Path(model.filepath).is_absolute()


def test_archive_import(aiida_config, aiida_profile_factory, archive_head):
    """Test that archives can be imported."""
    from aiida.orm import Node, QueryBuilder
    from aiida.tools.archive.imports import import_archive

    with aiida_profile_factory(aiida_config, storage_backend='core.sqlite_dos'):
        assert QueryBuilder().append(Node).count() == 0
        import_archive(archive_head)
        assert QueryBuilder().append(Node).count() > 0


def test_backup(aiida_config, aiida_profile_factory, tmp_path, manager):
    """Test the backup implementation."""
    with aiida_profile_factory(aiida_config, storage_backend='core.sqlite_dos'):
        storage = manager.get_profile_storage()
        storage.backup(str(tmp_path))
        filepath_last = tmp_path / 'last-backup'
        assert (tmp_path / 'config.json').exists()
        assert filepath_last.is_symlink()
        dirpath_backup = filepath_last.resolve()
        assert (dirpath_backup / FILENAME_DATABASE).exists()
        assert (dirpath_backup / FILENAME_CONTAINER).exists()


def test_backup_includes_checkpoint_files(aiida_config, aiida_profile_factory, tmp_path, manager):
    """The checkpoint-file directory is copied with the rest of the backup."""
    with aiida_profile_factory(aiida_config, storage_backend='core.sqlite_dos'):
        storage = manager.get_profile_storage()
        directory = storage.get_checkpoint_directory()
        directory.mkdir(parents=True, exist_ok=True)
        source = directory / 'class.pkl'
        source.write_bytes(b'class bytes')
        copied = []

        class CopyManager:
            def call_rsync(self, src, dest, **kwargs):
                assert source.read_bytes() == b'class bytes'
                copied.append(pathlib.Path(src))

        storage._backup_storage(CopyManager(), tmp_path)
        assert copied == [storage.filepath_container, storage.filepath_database, directory]


def test_backup_retains_checkpoint_from_database_snapshot(
    aiida_config, aiida_profile_factory, tmp_path, manager, monkeypatch
):
    """A checkpoint replaced after the database copy is still available in the backup."""
    from aiida import orm
    from aiida.orm.implementation.checkpoint_store import CheckpointBytes

    with aiida_profile_factory(aiida_config, storage_backend='core.sqlite_dos'):
        storage = manager.get_profile_storage()
        store = storage.checkpoint_store
        node = orm.WorkChainNode().store()
        previous = CheckpointBytes(content=b'previous checkpoint')
        current = CheckpointBytes(content=b'current checkpoint')
        directory = storage.get_checkpoint_directory()
        assert directory.name == 'checkpoints'
        store.write(node_uuid=node.uuid, data=previous)
        node.set_checkpoint(f'checkpoint-pickle-v1:{previous.digest}')
        copy = storage._backup_checkpoints

        def replace_before_copy(**kwargs):
            store.write(node_uuid=node.uuid, data=current)
            node.set_checkpoint(f'checkpoint-pickle-v1:{current.digest}')
            store.discard_one(node_uuid=node.uuid, digest=previous.digest)
            copy(**kwargs)

        monkeypatch.setattr(storage, '_backup_checkpoints', replace_before_copy)
        storage.backup(str(tmp_path))

        backed_up = tmp_path / 'last-backup' / directory.name
        assert (backed_up / f'{node.uuid}-{previous.digest}.pkl').read_bytes() == previous.content
        store.discard_one(node_uuid=node.uuid, digest=previous.digest)
        assert not (directory / f'{node.uuid}-{previous.digest}.pkl').exists()


def test_backup_skips_staged_checkpoint_files(aiida_config, aiida_profile_factory, tmp_path, manager):
    """Staged files of unfinished checkpoint writes stay out of the backup."""
    with aiida_profile_factory(aiida_config, storage_backend='core.sqlite_dos'):
        storage = manager.get_profile_storage()
        directory = storage.get_checkpoint_directory()
        directory.mkdir(parents=True, exist_ok=True)
        owner = uuid.uuid4()
        digest = '0' * 64
        published = directory / f'{owner}-{digest}.pkl'
        published.write_bytes(b'published')
        (directory / f'.{owner}-{uuid.uuid4().hex}').write_bytes(b'incomplete')

        storage.backup(str(tmp_path))

        backed_up = tmp_path / 'last-backup' / directory.name
        assert sorted(path.name for path in backed_up.iterdir()) == [published.name]


def test_initialise_version_check(tmp_path, monkeypatch):
    """Test :meth:`aiida.storage.sqlite_zip.backend.SqliteZipBackend.create_profile`
    only if calls on validate_sqlite_version."""

    mock_ = MagicMock()
    monkeypatch.setattr('aiida.storage.sqlite_dos.backend.validate_sqlite_version', mock_)

    # Here, we don't care about functionality of initialise itself, but only that it calls validate_sqlite_version.
    with pytest.raises(AttributeError):
        SqliteDosStorage.initialise('')
    mock_.assert_called_once()


def test_version_profile(aiida_config, aiida_profile_factory):
    """Test that ``version_profile`` works correctly using ``SqliteDosMigrator`` as context manager.

    Regression test to ensure ``migrator_context`` removal does not break ``version_profile``.
    """
    with aiida_profile_factory(aiida_config, storage_backend='core.sqlite_dos') as profile:
        version = SqliteDosStorage.version_profile(profile)
        assert version == SqliteDosStorage.version_head()
