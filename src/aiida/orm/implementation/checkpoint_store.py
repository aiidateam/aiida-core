###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Checkpoint file storage, cleanup and backup coordination."""

import dataclasses
import functools
import hashlib
import os
import re
import typing as t
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import UUID, uuid4

if t.TYPE_CHECKING:
    from aiida.orm.implementation.storage_backend import StorageBackend

_CHECKPOINT_FILE_OWNER: t.Final[re.Pattern[str]] = re.compile(
    r'(?P<staged>\.)?(?P<owner>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})-'
    r'(?(staged)[0-9a-f]{32}|[0-9a-f]{64}\.pkl)'
)


@dataclasses.dataclass(frozen=True)
class CheckpointBytes:
    """Checkpoint bytes with their SHA-256 digest."""

    content: bytes

    @functools.cached_property
    def digest(self) -> str:
        return hashlib.sha256(self.content).hexdigest()


def _discard_file(*, path: Path) -> bool:
    """Delete `path`, returning whether it is gone, and warning instead of raising."""
    from aiida.storage.log import STORAGE_LOGGER

    try:
        path.unlink(missing_ok=True)
    except OSError as exception:
        STORAGE_LOGGER.warning('could not delete the orphaned checkpoint file `%s`: %s', path, exception)
        return False
    return True


_EXECUTION_DIRECTORY: t.Final[str] = 'executions-v1'
_EXECUTION_HEADER: t.Final[bytes] = b'aiida-execution-checkpoint-v1\n'


def _fsync_dir(path: Path) -> None:
    """Synchronize `path` so a newly created entry survives a crash."""
    descriptor: int = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_file(*, destination: Path, staged: Path, content: bytes) -> None:
    """Publish a complete file without exposing a partial replacement to readers."""
    try:
        with open(staged, 'wb') as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, destination)
    finally:
        staged.unlink(missing_ok=True)
    _fsync_dir(destination.parent)


@dataclasses.dataclass(frozen=True)
class CheckpointStore:
    """Checkpoint files belonging to one storage backend."""

    storage: 'StorageBackend'

    def _path_of(self, *, node_uuid: str, digest: str) -> Path:
        """Return the finished checkpoint-file path for `node_uuid` and `digest`."""
        return self.storage.get_checkpoint_directory() / f'{node_uuid}-{digest}.pkl'

    def read(self, *, node_uuid: str, digest: str) -> bytes:
        """Return checkpoint bytes after validating the reference and content digest."""
        if re.fullmatch(r'[0-9a-f]{64}', digest) is None:
            msg: str = f'Invalid checkpoint digest {digest!r} for node {node_uuid}.'
            raise ValueError(msg)
        path: Path = self._path_of(node_uuid=node_uuid, digest=digest)
        content: bytes = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != digest:
            msg = f'Checkpoint digest mismatch for node {node_uuid} at {path.resolve()}.'
            raise ValueError(msg)
        return content

    def write(self, *, node_uuid: str, data: CheckpointBytes) -> None:
        """Atomically publish `data` and synchronize the file and both directory levels."""
        destination: Path = self._path_of(node_uuid=node_uuid, digest=data.digest)
        destination.parent.mkdir(parents=True, exist_ok=True)
        _fsync_dir(destination.parent.parent)
        staged: Path = destination.parent / f'.{node_uuid}-{uuid4().hex}'

        _write_file(destination=destination, staged=staged, content=data.content)

    def _execution_path(self, execution_id: UUID) -> Path:
        return self.storage.get_checkpoint_directory() / _EXECUTION_DIRECTORY / f'{execution_id}.pkl'

    def write_execution(self, *, execution_id: UUID, data: CheckpointBytes) -> None:
        """Replace a UUID-addressed execution checkpoint, independently of scientific nodes.

        The versioned subdirectory is included in existing profile backups but is
        deliberately outside node-owned file enumeration and garbage collection.
        """
        destination: Path = self._execution_path(execution_id)
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _fsync_dir(destination.parent.parent.parent)
        _fsync_dir(destination.parent.parent)
        content: bytes = _EXECUTION_HEADER + data.digest.encode('ascii') + b'\n' + data.content
        staged: Path = destination.parent / f'.{execution_id}-{uuid4().hex}'
        _write_file(destination=destination, staged=staged, content=content)

    def read_execution(self, *, execution_id: UUID) -> bytes:
        """Read the latest complete checkpoint, rejecting unsupported or corrupt files."""
        content: bytes = self._execution_path(execution_id).read_bytes()
        if not content.startswith(_EXECUTION_HEADER):
            msg: str = f'Execution {execution_id} has an unsupported checkpoint format.'
            raise ValueError(msg)
        digest, separator, payload = content[len(_EXECUTION_HEADER) :].partition(b'\n')
        if not separator or digest != hashlib.sha256(payload).hexdigest().encode('ascii'):
            msg = f'Execution {execution_id} has a corrupt checkpoint (digest mismatch).'
            raise ValueError(msg)
        return payload

    def iter_executions(self) -> Iterator[UUID]:
        """Yield stable execution addresses without deserializing user checkpoints."""
        directory: Path = self.storage.get_checkpoint_directory() / _EXECUTION_DIRECTORY
        for path in sorted(directory.glob('*.pkl')):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                execution_id: UUID = UUID(path.stem)
            except ValueError:
                continue
            if path.stem == str(execution_id):
                yield execution_id

    def discard_execution(self, *, execution_id: UUID) -> bool:
        """Discard a retained execution, returning whether cleanup completed.

        Readers, backups, or unavailable file locking can defer deletion.
        Completed executions are retained until explicitly discarded.
        """
        path: Path = self._execution_path(execution_id)
        if not path.exists():
            return True
        if not self.discard_files(paths=[path]):
            return False
        _fsync_dir(path.parent)
        return True

    def discard_one(self, *, node_uuid: str, digest: str) -> None:
        """Delete an obsolete file after its checkpoint update has committed."""
        # Rollback can restore the old reference. Retained files are collected after the node seals.
        self.discard_files(paths=[self._path_of(node_uuid=node_uuid, digest=digest)])

    def discard_all(self, *, node_uuid: str) -> None:
        """Delete this node's finished and staged files after checkpoint deletion commits."""
        self.discard_files(paths=[path for path, _ in self.iter_files(node_uuid=node_uuid)])

    @contextmanager
    def retain_files(self) -> Iterator[None]:
        """Prevent deletion while reading a checkpoint or copying a storage snapshot."""
        try:
            import fcntl

            path = self._lock_path()
        except (ImportError, NotImplementedError):
            yield
            return

        with ExitStack() as stack:
            try:
                lock: t.IO[bytes] = stack.enter_context(path.open('ab'))
                fcntl.flock(lock, fcntl.LOCK_SH)
            except OSError as exception:
                from aiida.storage.log import STORAGE_LOGGER

                STORAGE_LOGGER.warning('could not lock checkpoint files, proceeding unlocked: %s', exception)
            yield

    def _lock_path(self) -> Path:
        return self.storage.get_checkpoint_directory().with_name('.checkpoint-files.lock')

    @contextmanager
    def _exclusive_lock(self) -> Iterator[bool]:
        """Hold the deletion lock, yielding `False` where the platform or filesystem cannot lock.

        :raises BlockingIOError: If a reader or backup holds the lock.
        """
        try:
            import fcntl
        except ImportError:
            yield False
            return

        with ExitStack() as stack:
            locked: bool = True
            try:
                lock: t.IO[bytes] = stack.enter_context(self._lock_path().open('ab'))
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise
            except OSError as exception:
                from aiida.storage.log import STORAGE_LOGGER

                STORAGE_LOGGER.warning('could not lock checkpoint files for cleanup: %s', exception)
                locked = False
            yield locked

    def discard_files(self, *, paths: Iterable[Path]) -> list[Path]:
        """Delete obsolete files unless a transaction, reader or backup may need them.

        Without file locking, the files remain for :meth:`discard_orphans`.

        :returns: Deleted paths; transactions defer deletion.
        """
        pending: list[Path] = list(paths)
        if not pending or self.storage.in_transaction:
            return []

        try:
            with self._exclusive_lock() as locked:
                return [path for path in pending if _discard_file(path=path)] if locked else []
        except BlockingIOError:
            # A reader or backup may need the previous file. Leave it for later cleanup.
            return []

    def discard_orphans(self, *, paths: Iterable[Path], force: bool = False) -> list[Path]:
        """Delete orphaned files unless a transaction, reader or backup may need them.

        Without file locking, the files remain unless `force` is set. Only force with exclusive
        profile access, where no backup can run concurrently, as in full maintenance.

        :param force: Delete even where the platform or filesystem cannot lock.
        """
        pending: list[Path] = list(paths)
        if not pending or self.storage.in_transaction:
            return []

        try:
            with self._exclusive_lock() as locked:
                if not locked and not force:
                    return []
                return [path for path in pending if _discard_file(path=path)]
        except BlockingIOError:
            return []

    def iter_files(self, *, node_uuid: str | None = None) -> Iterator[tuple[Path, str]]:
        """Yield finished and staged checkpoint-file paths with their owner UUIDs.

        Unsupported storage yields nothing; unrecognized names, symlinks and non-files are skipped.

        :param node_uuid: Restrict results to this owner.
        """
        try:
            dirpath: Path = self.storage.get_checkpoint_directory()
        except NotImplementedError:
            return

        if not dirpath.exists():
            return

        paths = dirpath.iterdir() if node_uuid is None else dirpath.glob(f'*{node_uuid}-*')
        for path in sorted(paths):
            match: re.Match[str] | None = _CHECKPOINT_FILE_OWNER.fullmatch(path.name)

            if match is None or path.is_symlink() or not path.is_file():
                continue

            owner: str = match.group('owner')
            if node_uuid is None or owner == node_uuid:
                yield path, owner
