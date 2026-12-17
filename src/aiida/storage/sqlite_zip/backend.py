###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""The table models are dynamically generated from the sqlalchemy backend models."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import tarfile
import tempfile
import typing as t
import weakref
import zipfile
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from functools import cached_property
from pathlib import Path
from zipfile import ZipFile, is_zipfile

from pydantic import field_validator
from sqlalchemy.orm import Session

from aiida import __version__
from aiida.common.exceptions import (
    ClosedStorage,
    CorruptStorage,
    IncompatibleExternalDependencies,
    StorageMigrationError,
)
from aiida.common.log import AIIDA_LOGGER
from aiida.common.pydantic import AiiDABaseModel, MetadataField
from aiida.manage import Profile
from aiida.orm.entities import EntityTypes
from aiida.orm.implementation import StorageBackend
from aiida.orm.implementation.storage_backend import MembershipDeletion
from aiida.repository.backend.abstract import AbstractRepositoryBackend, InfoDictType
from aiida.storage.sqlite_zip import orm
from aiida.storage.sqlite_zip.utils import (
    DB_FILENAME,
    META_FILENAME,
    REPO_FOLDER,
    ReadOnlyError,
    create_sqla_engine,
    extract_metadata,
    read_version,
)

__all__ = ('SqliteZipBackend',)

LOGGER = AIIDA_LOGGER.getChild(__file__)
SUPPORTED_VERSION = '3.35.0'  # minimum supported version of sqlite

# Hardcoded zip compression level
COMPRESSION_LEVEL = 6


def validate_sqlite_version() -> None:
    import sqlite3

    from packaging.version import parse

    sqlite_installed_version = parse(sqlite3.sqlite_version)
    if sqlite_installed_version < parse(SUPPORTED_VERSION):
        message = (
            f'Storage backend requires sqlite {parse(SUPPORTED_VERSION)} or higher.'
            f' But you have {sqlite_installed_version} installed.'
        )
        raise IncompatibleExternalDependencies(message)


class _ZipBackendResources:
    """Resources owned by a :class:`SqliteZipBackend`."""

    def __init__(self) -> None:
        self.db_file: Path | None = None
        self.session: Session | None = None
        self.repo: _RoBackendRepository | None = None

    def release(self) -> None:
        """Release the resources."""
        if self.session is not None:
            self.session.close()
            self.session = None
        if self.db_file is not None and self.db_file.exists():
            self.db_file.unlink(missing_ok=True)
            self.db_file = None
        if self.repo is not None:
            self.repo.close()
            self.repo = None

    @property
    def has_pending_release(self) -> bool:
        return self.session is not None or self.db_file is not None or self.repo is not None


def _finalize_backend(resources: _ZipBackendResources, backend_repr: str) -> None:
    """Release resources held by a backend that was not closed explicitly."""
    if resources.has_pending_release:
        LOGGER.info(f'SqliteZipBackend {backend_repr} was not closed explicitly.')
        resources.release()


DATABASE_CACHE_DIR = Path(tempfile.gettempdir()) / 'aiida-sqlite-zip'
"""Directory holding the databases extracted from zipped archives, shared by all processes."""

# Archives are read-only, so the extracted copy can carry extra indexes and planner statistics without any write cost.
# The archive file itself is never modified.
DATABASE_CACHE_OPTIMIZATIONS = (
    # "Most recent nodes of a type" filters: without these, SQLite picks the type index and scans the whole type.
    'CREATE INDEX IF NOT EXISTS ix_cache_db_dbnode_node_type_ctime ON db_dbnode (node_type, ctime)',
    'CREATE INDEX IF NOT EXISTS ix_cache_db_dbnode_process_type_ctime ON db_dbnode (process_type, ctime)',
    # Planner statistics for the links only: graph traversal (``with_ancestors``/``with_descendants``) then follows the
    # link indexes. Statistics on ``db_dbnode`` would make joins starting from a type filter build bloom filters that
    # slow them down.
    'ANALYZE db_dblink',
)


def _get_cached_database(filepath: Path) -> Path:
    """Return the database of the zipped archive at ``filepath``, extracted once and reused while the file is unchanged.

    :param filepath: path to the zipped archive.
    :returns: path to the extracted, optimized database.
    """
    from archive_path import extract_file_in_zip

    stat = filepath.stat()
    key = hashlib.sha256(f'{filepath.resolve()}:{stat.st_size}:{stat.st_mtime_ns}'.encode()).hexdigest()
    cached = DATABASE_CACHE_DIR / f'{key}.sqlite3'
    if cached.exists():
        return cached

    DATABASE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    handle, partial = tempfile.mkstemp(dir=DATABASE_CACHE_DIR, suffix='.partial')
    partial_path = Path(partial)
    try:
        with open(handle, 'wb') as stream:
            extract_file_in_zip(filepath, DB_FILENAME, stream, search_limit=4)
        with closing(sqlite3.connect(partial_path)) as connection:
            for statement in DATABASE_CACHE_OPTIMIZATIONS:
                connection.execute(statement)
            connection.commit()
        # Atomic, so concurrent processes never see a partial database; the last writer wins with identical content.
        partial_path.replace(cached)
    finally:
        partial_path.unlink(missing_ok=True)
    return cached


class SqliteZipBackend(StorageBackend):
    """A read-only backend for a sqlite/zip format.

    The storage format uses an SQLite database and repository files, within a folder or zipfile.

    The content of the folder/zipfile should be::

        |- metadata.json
        |- db.sqlite3
        |- repo/
            |- hashkey1
            |- hashkey2
            ...

    """

    read_only = True
    """This plugin is read only and data cannot be created or mutated."""

    class CliModel(AiiDABaseModel):
        """Model describing required information to configure an instance of the storage."""

        filepath: str = MetadataField(title='Filepath of the archive', description='Filepath of the archive.')

        @field_validator('filepath')
        @classmethod
        def filepath_exists_and_is_absolute(cls, value: str) -> str:
            """Validate the filepath exists and return the resolved and absolute filepath."""
            filepath = Path(value)
            assert filepath.is_file(), f'The archive `{value}` does not exist.'
            return str(filepath.resolve().absolute())

    @classmethod
    def version_head(cls) -> str:
        from aiida.storage.sqlite_zip.migrator import get_schema_version_head

        return get_schema_version_head()

    @staticmethod
    def create_profile(filepath: str | Path, options: dict | None = None) -> Profile:
        """Create a new profile instance for this backend, from the path to the zip file."""
        profile_name = Path(filepath).name
        return Profile(
            profile_name,
            {
                'storage': {'backend': 'core.sqlite_zip', 'config': {'filepath': str(filepath)}},
                'process_control': {'backend': None, 'config': {}},
                'options': options or {},
            },
        )

    @classmethod
    def version_profile(cls, profile: Profile) -> str | None:
        return read_version(profile.storage_config['filepath'], search_limit=None)

    @classmethod
    def initialise(cls, profile: Profile, reset: bool = False) -> bool:
        """Initialise an instance of the ``SqliteZipBackend`` storage backend.

        :param reset: If ``true``, destroy the backend if it already exists including all of its data before recreating
            and initialising it. This is useful for example for test profiles that need to be reset before or after
            tests having run.
        :returns: ``True`` if the storage was initialised by the function call, ``False`` if it was already initialised.
        """
        validate_sqlite_version()
        from archive_path import ZipPath

        filepath_archive = Path(profile.storage_config['filepath'])

        if filepath_archive.exists() and not reset:
            from aiida.storage.sqlite_zip.migrator import migrate

            # Check if migration is needed. If we are already at the desired version, then no migration is required
            target_version = cls.version_head()
            current_version = cls.get_current_archive_version(inpath=filepath_archive)
            cls.validate_archive_versions(current_version=current_version, target_version=target_version)
            if current_version == target_version:
                LOGGER.report(
                    f'Existing {cls.__name__} is already at target version {target_version}. No migration needed.'
                )
                return False

            # The archive exists but ``reset == False``, so we try to migrate to the latest schema version. If the
            # migration works, we replace the original archive with the migrated one.
            with tempfile.TemporaryDirectory() as dirpath:
                filepath_migrated = Path(dirpath) / 'migrated.zip'
                LOGGER.report(
                    f'Migrating existing {cls.__name__} from version {current_version} to version {target_version}'
                )
                migrate(filepath_archive, filepath_migrated, target_version)
                shutil.move(filepath_migrated, filepath_archive)
                return False

        # Here the original archive either doesn't exist or ``reset == True`` so we simply create an empty base archive
        # and move it to the path pointed to by the storage configuration of the profile.
        with tempfile.TemporaryDirectory() as dirpath:
            from aiida.storage.sqlite_zip.models import SqliteBase

            if reset:
                LOGGER.report(f'Resetting existing {cls.__name__} at {filepath_archive}')
            else:
                LOGGER.report(f'Initialising a new {cls.__name__} at {filepath_archive}')

            filepath_database = Path(dirpath) / DB_FILENAME
            filepath_zip = Path(dirpath) / 'profile.zip'

            metadata = {
                'export_version': cls.version_head(),
                'aiida_version': __version__,
                'key_format': 'sha256',
                'compression': COMPRESSION_LEVEL,
                'ctime': datetime.now().isoformat(),
            }

            # Create the database schema
            SqliteBase.metadata.create_all(create_sqla_engine(filepath_database))

            with ZipPath(
                filepath_zip, mode='w', compresslevel=COMPRESSION_LEVEL, info_order=(META_FILENAME, DB_FILENAME)
            ) as zip_handle:
                (zip_handle / META_FILENAME).write_text(json.dumps(metadata))
                (zip_handle / DB_FILENAME).putfile(filepath_database)

            shutil.move(filepath_zip, filepath_archive)

        return True

    @classmethod
    def migrate(cls, profile: Profile) -> t.NoReturn:
        msg = 'Use aiida.tools.archive.abstract.get_format().migrate() to migrate an archive.'
        raise NotImplementedError(msg)

    def __init__(self, profile: Profile):
        from aiida.storage.sqlite_zip.migrator import validate_storage

        validate_sqlite_version()
        super().__init__(profile)
        self._path = Path(profile.storage_config['filepath'])
        validate_storage(self._path)
        self._resources = _ZipBackendResources()
        self._finalizer = weakref.finalize(self, _finalize_backend, self._resources, repr(self))
        self._closed = False

    def __str__(self) -> str:
        state = 'closed' if self.is_closed else 'open'
        return f'SqliteZip storage (read-only) [{state}] @ {self._path}'

    @property
    def is_closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Close the backend"""
        self._resources.release()
        self._closed = True

    def get_session(self) -> Session:
        """Return an SQLAlchemy session."""
        if self._closed:
            raise ClosedStorage(str(self))
        if self._resources.session is None:
            if is_zipfile(self._path):
                # Not registered in ``self._resources.db_file``: the cached database outlives this backend.
                try:
                    db_file = _get_cached_database(self._path)
                except Exception as exc:
                    msg = f'database could not be read: {exc}'
                    raise CorruptStorage(msg) from exc
            else:
                db_file = self._path / DB_FILENAME
                if not db_file.exists():
                    msg = f'database could not be read: non-existent {db_file}'
                    raise CorruptStorage(msg)
            self._resources.session = Session(create_sqla_engine(db_file), future=True)
        return self._resources.session

    def get_repository(self) -> _RoBackendRepository:
        if self._closed:
            raise ClosedStorage(str(self))
        if self._resources.repo is None:
            if is_zipfile(self._path):
                self._resources.repo = ZipfileBackendRepository(self._path)
            elif (self._path / REPO_FOLDER).exists():
                self._resources.repo = FolderBackendRepository(self._path / REPO_FOLDER)
            else:
                msg = f'repository could not be read: non-existent {self._path / REPO_FOLDER}'
                raise CorruptStorage(msg)
        return self._resources.repo

    def query(self) -> orm.SqliteQueryBuilder:
        return orm.SqliteQueryBuilder(self)

    def _ownership_models(self):
        """Return the archive node and membership models."""
        from aiida.storage.sqlite_zip.models import DbMembership, DbNode

        return DbNode, DbMembership

    def get_backend_entity(self, model):
        """Return the backend entity that corresponds to the given Model instance."""
        return orm.get_backend_entity(model, self)

    @cached_property
    def authinfos(self) -> orm.SqliteAuthInfoCollection:
        return orm.SqliteAuthInfoCollection(self)

    @cached_property
    def comments(self) -> orm.SqliteCommentCollection:
        return orm.SqliteCommentCollection(self)

    @cached_property
    def computers(self) -> orm.SqliteComputerCollection:
        return orm.SqliteComputerCollection(self)

    @cached_property
    def groups(self) -> orm.SqliteGroupCollection:
        return orm.SqliteGroupCollection(self)

    @cached_property
    def logs(self) -> orm.SqliteLogCollection:
        return orm.SqliteLogCollection(self)

    @cached_property
    def nodes(self) -> orm.SqliteNodeCollection:
        return orm.SqliteNodeCollection(self)

    @cached_property
    def users(self) -> orm.SqliteUserCollection:
        return orm.SqliteUserCollection(self)

    def _clear(self) -> None:
        raise ReadOnlyError()

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        session = self.get_session()
        if session.in_transaction():
            with session.begin_nested() as savepoint:
                yield session
                savepoint.commit()
            session.commit()
        else:
            with session.begin():
                with session.begin_nested() as savepoint:
                    yield session
                    savepoint.commit()

    @property
    def in_transaction(self) -> bool:
        return False

    def bulk_insert(self, entity_type: EntityTypes, rows: list[dict], allow_defaults: bool = False) -> list[int]:
        raise ReadOnlyError()

    def bulk_update(self, entity_type: EntityTypes, rows: list[dict]) -> None:
        raise ReadOnlyError()

    def delete(self) -> None:
        """Delete the storage and all the data."""
        filepath = Path(self.profile.storage_config['filepath'])
        if filepath.exists():
            filepath.unlink()
            LOGGER.report(f'Deleted archive at `{filepath}`.')

    def delete_nodes_and_connections(
        self, pks_to_delete: Iterable[int], *, membership: MembershipDeletion | None = None
    ) -> None:
        raise ReadOnlyError()

    def get_global_variable(self, key: str) -> t.NoReturn:
        raise NotImplementedError

    def set_global_variable(
        self, key: str, value: t.Any, description: str | None = None, overwrite: bool = True
    ) -> t.NoReturn:
        raise ReadOnlyError()

    def maintain(self, full: bool = False, dry_run: bool = False, **kwargs: t.Any) -> t.NoReturn:
        raise NotImplementedError

    def get_info(self, detailed: bool = False) -> dict[str, t.Any]:
        # since extracting the database file is expensive, we only do it if detailed is True
        results = {'metadata': extract_metadata(self._path)}

        # Truncate entities_starting_set in metadata if not detailed
        if not detailed:
            creation_params = results['metadata'].get('creation_parameters')
            if creation_params and creation_params.get('entities_starting_set') is not None:
                entities_starting_set = creation_params['entities_starting_set']
                truncated_entities = {}
                max_display = 5

                for entity_type, uuid_list in entities_starting_set.items():
                    if isinstance(uuid_list, list) and len(uuid_list) > max_display:
                        truncated_entities[entity_type] = uuid_list[:max_display] + [
                            f'... and {len(uuid_list) - max_display} more (use --detailed to show all)'
                        ]
                    else:
                        truncated_entities[entity_type] = uuid_list

                results['metadata']['creation_parameters']['entities_starting_set'] = truncated_entities

        if detailed:
            results.update(super().get_info(detailed=detailed))
            results['repository'] = self.get_repository().get_info(detailed)
        return results

    @staticmethod
    def get_current_archive_version(inpath: str | Path) -> str:
        """Return the current version from metadata, raising if invalid/corrupt."""

        inpath = Path(inpath)
        if not (tarfile.is_tarfile(str(inpath)) or zipfile.is_zipfile(str(inpath))):
            msg = f'The input file is neither a tar nor a zip file: {inpath}'
            raise CorruptStorage(msg)

        metadata = extract_metadata(inpath, search_limit=None)

        if 'export_version' not in metadata:
            raise CorruptStorage('No export_version found in metadata')

        return metadata['export_version']

    @staticmethod
    def validate_archive_versions(current_version: str, target_version: str) -> None:
        """Check if migration is needed, raising if legacy/unsupported/invalid."""
        from aiida.storage.sqlite_zip.migrator import list_versions

        if current_version in ('0.1', '0.2', '0.3') or target_version in ('0.1', '0.2', '0.3'):
            msg = (
                f"Legacy migration from '{current_version}' -> '{target_version}' "
                'is not supported in aiida-core v2. First migrate them to the latest '
                'version in aiida-core v1.'
            )
            raise StorageMigrationError(msg)

        all_versions = list_versions()
        if target_version not in all_versions:
            msg = f"Unknown target version '{target_version}'"
            raise StorageMigrationError(msg)
        if current_version not in all_versions:
            msg = f"Unknown current version '{current_version}'"
            raise StorageMigrationError(msg)


class _RoBackendRepository(AbstractRepositoryBackend):
    """A backend abstract for a read-only folder or zip file."""

    def __init__(self, path: str | Path):
        """Initialise the repository backend.

        :param path: the path to the zip file
        """
        self._path = Path(path)
        self._closed = False

    def close(self) -> None:
        """Close the repository."""
        self._closed = True

    @property
    def uuid(self) -> str | None:
        return None

    @property
    def key_format(self) -> str | None:
        return 'sha256'

    def initialise(self, **kwargs: t.Any) -> None:
        pass

    @property
    def is_initialised(self) -> bool:
        return True

    def erase(self) -> None:
        raise ReadOnlyError()

    def _put_object_from_filelike(self, handle: t.BinaryIO) -> str:
        raise ReadOnlyError()

    def has_objects(self, keys: list[str]) -> list[bool]:
        return [self.has_object(key) for key in keys]

    def iter_object_streams(self, keys: Iterable[str]) -> Iterator[tuple[str, t.BinaryIO]]:
        for key in keys:
            with self.open(key) as handle:
                yield key, handle

    def delete_objects(self, keys: list[str]) -> None:
        raise ReadOnlyError()

    def get_object_hash(self, key: str) -> str:
        return key

    def maintain(self, dry_run: bool = False, live: bool = True, **kwargs: t.Any) -> None:
        pass

    def get_info(self, detailed: bool = False, **kwargs: t.Any) -> InfoDictType:
        return {'objects': {'count': len(list(self.list_objects()))}}


class ZipfileBackendRepository(_RoBackendRepository):
    """A read-only backend for a zip file.

    The zip file should contain repository files with the key format: ``repo/<sha256 hash>``,
    i.e. files named by the sha256 hash of the file contents, inside a ``repo`` directory.
    """

    def __init__(self, path: str | Path):
        super().__init__(path)
        self._folder = REPO_FOLDER
        self.__zipfile: ZipFile | None = None

    def close(self) -> None:
        if self.__zipfile:
            self.__zipfile.close()
        super().close()

    @property
    def _zipfile(self) -> ZipFile:
        """Return the open zip file."""
        if self._closed:
            msg = f'repository is closed: {self._path}'
            raise ClosedStorage(msg)
        if self.__zipfile is None:
            try:
                self.__zipfile = ZipFile(self._path, mode='r')
            except Exception as exc:
                msg = f'repository could not be read {self._path}: {exc}'
                raise CorruptStorage(msg) from exc
        return self.__zipfile

    def has_object(self, key: str) -> bool:
        try:
            self._zipfile.getinfo(f'{self._folder}/{key}')
        except KeyError:
            return False
        return True

    def list_objects(self) -> Iterable[str]:
        prefix = f'{self._folder}/'
        prefix_len = len(prefix)
        for name in self._zipfile.namelist():
            if name.startswith(prefix) and name[prefix_len:]:
                yield name[prefix_len:]

    @contextmanager
    def open(self, key: str) -> Iterator[t.BinaryIO]:
        handle = None
        try:
            handle = self._zipfile.open(f'{self._folder}/{key}')
            yield t.cast(t.BinaryIO, handle)
        except KeyError:
            msg = f'object with key `{key}` does not exist.'
            raise FileNotFoundError(msg)
        finally:
            if handle is not None:
                handle.close()


class FolderBackendRepository(_RoBackendRepository):
    """A read-only backend for a folder.

    The folder should contain repository files, named by the sha256 hash of the file contents.
    """

    def has_object(self, key: str) -> bool:
        return self._path.joinpath(key).is_file()

    def list_objects(self) -> Iterable[str]:
        for subpath in self._path.iterdir():
            if subpath.is_file():
                yield subpath.name

    @contextmanager
    def open(self, key: str) -> Iterator[t.BinaryIO]:
        if not self._path.joinpath(key).is_file():
            msg = f'object with key `{key}` does not exist.'
            raise FileNotFoundError(msg)
        with self._path.joinpath(key).open('rb', encoding='utf-8') as handle:
            yield t.cast(t.BinaryIO, handle)
