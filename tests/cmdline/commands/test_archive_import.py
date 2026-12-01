###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Tests for `verdi archive import`."""

import pytest

from aiida.cmdline.commands import cmd_archive
from aiida.orm import Group
from tests.utils.archives import get_archive_file

ARCHIVE_PATH = 'export/migrate'


def test_import_no_archives(run_cli_command):
    """Test that passing no valid archives will lead to command failure."""
    options = []
    result = run_cli_command(cmd_archive.import_archive, options, raises=True)
    assert 'Critical' in result.output


def test_import_non_existing_archives(run_cli_command):
    """Test that passing a non-existing archive will lead to command failure."""
    options = ['non-existing-archive.aiida']
    run_cli_command(cmd_archive.import_archive, options, raises=True)


def test_import_archive(run_cli_command, archive_head):
    """Test import for archive files from disk"""
    archives = [
        get_archive_file('arithmetic.add.aiida', filepath='calcjob'),
        archive_head,
    ]

    options = [] + archives
    run_cli_command(cmd_archive.import_archive, options)


@pytest.mark.parametrize(
    'archive',
    (
        get_archive_file('arithmetic.add.aiida', filepath='calcjob'),
        get_archive_file('export_0.9_simple.aiida', filepath=ARCHIVE_PATH),
    ),
)
def test_import_dry_run(run_cli_command, archive):
    """Test import dry-run"""
    result = run_cli_command(cmd_archive.import_archive, [archive, '--dry-run'])
    assert f'import dry-run of archive {archive} completed' in result.output


def test_import_migration_requires_development_consent(run_cli_command, unacknowledged_config, monkeypatch):
    """Declining prevents importing a legacy archive, and accepting records consent."""
    from aiida.manage.configuration import load_config

    monkeypatch.setattr('aiida.__version__', '3.0.0.dev0')
    archive = get_archive_file('export_0.9_simple.aiida', filepath=ARCHIVE_PATH)
    prompt = 'Continue with this development version? [y/N]'
    count = Group.collection.count()

    result = run_cli_command(cmd_archive.import_archive, [archive], user_input='n\n', raises=True)
    assert prompt in result.stderr
    assert Group.collection.count() == count
    assert load_config().get_option('warnings.development_version') is True

    result = run_cli_command(cmd_archive.import_archive, [archive], user_input='y\n')
    assert prompt in result.stderr
    assert f'Success: imported archive {archive}' in result.output
    assert load_config().get_option('warnings.development_version') is False


@pytest.mark.usefixtures('unacknowledged_config')
def test_import_without_migration_does_not_require_development_consent(run_cli_command, archive_head, monkeypatch):
    """A current archive does not trigger the migration prompt."""
    monkeypatch.setattr('aiida.__version__', '3.0.0.dev0')

    result = run_cli_command(cmd_archive.import_archive, [archive_head, '--dry-run'])

    assert 'Continue with this development version?' not in result.stderr
    assert f'import dry-run of archive {archive_head} completed' in result.output


def test_import_to_group(run_cli_command, archive_head):
    """Test import to existing Group and that Nodes are added correctly for multiple imports of the same,
    as well as separate, archives.
    """
    archives = [
        get_archive_file('arithmetic.add.aiida', filepath='calcjob'),
        archive_head,
    ]

    group_label = 'import_madness'
    group = Group(group_label).store()

    assert group.is_empty, 'The Group should be empty.'

    # Invoke `verdi import`, making sure there are no exceptions
    options = ['-G', group.label] + [archives[0]]
    run_cli_command(cmd_archive.import_archive, options)
    assert not group.is_empty, 'The Group should no longer be empty.'

    nodes_in_group = group.count()

    # Invoke `verdi import` again, making sure Group count doesn't change
    options = ['-G', group.label] + [archives[0]]
    run_cli_command(cmd_archive.import_archive, options)
    assert group.count() == nodes_in_group, (
        f'The Group count should not have changed from {nodes_in_group}. Instead it is now {group.count()}'
    )

    # Invoke `verdi import` again with new archive, making sure Group count is upped
    options = ['-G', group.label] + [archives[1]]
    run_cli_command(cmd_archive.import_archive, options)
    assert group.count() > nodes_in_group, (
        f'There should now be more than {nodes_in_group} nodes in group {group_label} , '
        f'instead there are {group.count()}'
    )


def test_import_make_new_group(run_cli_command, archive_head):
    """Make sure imported entities are saved in new Group"""
    # Initialization
    group_label = 'new_group_for_verdi_import'
    archives = [archive_head]

    # Check Group does not already exist
    group_search = Group.collection.find(filters={'label': group_label})
    assert len(group_search) == 0, f"A Group with label '{group_label}' already exists, this shouldn't be."

    # Invoke `verdi import`, making sure there are no exceptions
    options = ['-G', group_label] + archives
    run_cli_command(cmd_archive.import_archive, options, use_subprocess=True)

    # Make sure new Group was created
    (group, new_group) = Group.collection.get_or_create(group_label)
    assert not new_group, 'The Group should not have been created now, but instead when it was imported.'
    assert not group.is_empty, 'The Group should not be empty.'


@pytest.mark.usefixtures('aiida_profile_clean')
def test_no_import_group(run_cli_command, archive_head):
    """Test '--import-group/--no-import-group' options."""
    archives = [archive_head]

    assert Group.collection.count() == 0, 'There should be no Groups.'

    # Invoke `verdi import`
    options = archives
    run_cli_command(cmd_archive.import_archive, options)
    assert Group.collection.count() == 5

    # Invoke `verdi import` again, creating another import group
    options = ['--import-group'] + archives
    run_cli_command(cmd_archive.import_archive, options)
    assert Group.collection.count() == 6

    # Invoke `verdi import` again, but with no import group created
    options = ['--no-import-group'] + archives
    run_cli_command(cmd_archive.import_archive, options)
    assert Group.collection.count() == 6


def test_comment_mode(run_cli_command, archive_head):
    """Test toggling comment mode flag"""
    archives = [archive_head]
    for mode in ['leave', 'newest', 'overwrite']:
        options = ['--comment-mode', mode] + archives
        run_cli_command(cmd_archive.import_archive, options)


def test_import_old_url_archives(run_cli_command):
    """Test import of old URL archives

    Expected behavior: Automatically migrate to newest version and import correctly.
    """
    archive = 'export_v0.4_no_UPF.aiida'
    version = '0.4'
    url_path = (
        'https://raw.githubusercontent.com/aiidateam/aiida-core/'
        '0599dabf0887bee172a04f308307e99e3c3f3ff2/aiida/backends/tests/fixtures/export/migrate/'
    )
    options = [url_path + archive]
    result = run_cli_command(cmd_archive.import_archive, options)
    assert version in result.output, result.exception
    assert f'Success: imported archive {options[0]}' in result.output, result.exception


def test_import_url_and_local_archives(run_cli_command, archive_head):
    """Test import of both a remote and local archive"""
    url_archive = 'export_v0.4_no_UPF.aiida'
    url_path = (
        'https://raw.githubusercontent.com/aiidateam/aiida-core/'
        '0599dabf0887bee172a04f308307e99e3c3f3ff2/aiida/backends/tests/fixtures/export/migrate/'
    )

    options = [
        archive_head,
        url_path + url_archive,
        archive_head,
    ]
    run_cli_command(cmd_archive.import_archive, options)


def test_raise_malformed_url(run_cli_command):
    """Test the correct error is raised when supplying a malformed URL"""
    malformed_url = 'htp://www.aiida.net'

    result = run_cli_command(cmd_archive.import_archive, [malformed_url], raises=True)
    assert 'could not be reached.' in result.output, result.exception


def test_migration(run_cli_command):
    """Test options `--migration`/`--no-migration`

    `migration` = True (default), Expected: No query, migrate
    `migration` = False, Expected: No query, no migrate
    """
    archive = get_archive_file('export_0.4_simple.aiida', filepath=ARCHIVE_PATH)
    success_message = f'Success: imported archive {archive}'

    # Import "normally", but explicitly specifying `--migration`, make sure confirm message is present
    # `migration` = True (default), `non_interactive` = False (default), Expected: Query user, migrate
    options = ['--migration', archive]
    result = run_cli_command(cmd_archive.import_archive, options)
    assert 'trying migration' in result.output, result.exception
    assert success_message in result.output, result.exception

    # Import using `--no-migration`, make sure confirm message has gone
    # `migration` = False, `non_interactive` = False (default), Expected: No query, no migrate
    options = ['--no-migration', archive]
    result = run_cli_command(cmd_archive.import_archive, options, raises=True)
    assert 'trying migration' not in result.output, result.exception
    assert success_message not in result.output, result.exception


@pytest.mark.parametrize(
    'version',
    ('0.4', '0.5', '0.6', '0.7', '0.8', '0.9', '0.10', '0.11', '0.12', '0.13', 'main_0000'),
)
def test_import_old_local_archives(version, run_cli_command):
    """Test import of pinned legacy archives (migrated to head on import)."""
    archive = f'export_{version}_simple.aiida'
    options = [get_archive_file(archive, filepath=ARCHIVE_PATH)]
    result = run_cli_command(cmd_archive.import_archive, options)
    assert 'trying migration' in result.output, result.exception
    assert f'Success: imported archive {options[0]}' in result.output, result.exception


@pytest.mark.parametrize(
    'archive_fixture, version, migrates',
    [
        ('archive_main_0001', 'main_0001', True),
        ('archive_main_0002', 'main_0002', True),
    ],
)
def test_import_main_reference(archive_fixture, version, migrates, run_cli_command, request):
    """Explicitly requested ``main`` revisions import successfully.

    The fixture is proven to be at ``version`` by ``test_version_main``.
    """
    archive = request.getfixturevalue(archive_fixture)
    result = run_cli_command(cmd_archive.import_archive, [archive])
    if migrates:
        assert 'trying migration' in result.output, result.exception
    assert f'Success: imported archive {archive}' in result.output, result.exception
