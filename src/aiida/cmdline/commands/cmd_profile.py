###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""`verdi profile` command."""

from __future__ import annotations

import click

from aiida.brokers.cli import configure_broker_options
from aiida.cmdline.commands.cmd_verdi import verdi
from aiida.cmdline.groups import DynamicEntryPointCommandGroup
from aiida.cmdline.params import arguments, options
from aiida.cmdline.params.options.commands import setup
from aiida.cmdline.utils import defaults, echo
from aiida.cmdline.utils.decorators import with_dbenv
from aiida.common import exceptions
from aiida.manage.configuration import Profile, create_profile, get_config


@verdi.group('profile')
def verdi_profile():
    """Inspect and manage the configured profiles."""


def command_create_profile(
    ctx: click.Context,
    storage_cls,
    profile: Profile,
    set_as_default: bool = True,
    email: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    institution: str | None = None,
    broker: str = 'core.rabbitmq',
    use_rabbitmq: bool | None = None,
    **kwargs,
):
    """Create a new profile, initialise its storage and create a default user.

    :param ctx: The context of the CLI command.
    :param storage_cls: The storage class obtained through loading the entry point from ``aiida.storage`` group.
    :param non_interactive: Whether the command was invoked interactively or not.
    :param profile: The profile instance. This is an empty ``Profile`` instance created by the command line argument
        which currently only contains the selected profile name for the profile that is to be created.
    :param set_as_default: Whether to set the created profile as the new default.
    :param email: Email for the default user.
    :param first_name: First name for the default user.
    :param last_name: Last name for the default user.
    :param institution: Institution for the default user.
    :param broker: Message broker backend ('core.rabbitmq', 'core.zeromq', or 'none').
    :param use_rabbitmq: Deprecated. Use ``broker`` instead. If False, equivalent to ``broker='none'``.
    :param kwargs: Arguments to initialise instance of the selected storage implementation.
    """
    # Handle deprecated --use-rabbitmq/--no-use-rabbitmq option
    if use_rabbitmq is not None:
        from aiida.common.warnings import warn_deprecation

        warn_deprecation('The `--use-rabbitmq` option is deprecated. Use `--broker` instead.', version=3)
        if not use_rabbitmq:
            broker = 'none'
    from aiida.cmdline.utils.common import confirm_development_version
    from aiida.common import docs
    from aiida.plugins.entry_point import get_entry_point_from_class

    if not storage_cls.read_only and email is None:
        raise click.BadParameter(
            'The option is required for storages that are not read-only.',
            param_hint='--email',
        )

    _, storage_entry_point = get_entry_point_from_class(storage_cls.__module__, storage_cls.__name__)
    assert storage_entry_point is not None

    confirm_development_version()

    broker_backend = None
    broker_config = None

    if broker == 'core.rabbitmq':
        import aiida.brokers.rabbitmq.defaults as rabbitmq_defaults

        try:
            broker_config = rabbitmq_defaults.detect_rabbitmq_config()
        except ConnectionError as exception:
            echo.echo_warning(f'RabbitMQ server not reachable: {exception}.')
        else:
            echo.echo_success(f'RabbitMQ server detected with connection parameters: {broker_config}')
            broker_backend = broker

        echo.echo_report('RabbitMQ can be reconfigured with `verdi profile configure-broker core.rabbitmq`.')

    elif broker == 'core.zeromq':
        from aiida.plugins import BrokerFactory

        broker_backend = broker
        broker_config = BrokerFactory(broker).get_default_config()
        echo.echo_success('ZeroMQ broker configured (no external service required).')
        echo.echo_report('The ZeroMQ broker service will be started automatically with the daemon.')

    else:  # broker == 'none'
        echo.echo_report('Creating profile without a message broker.')
        echo.echo_report(
            'It can be configured at a later point in time with `verdi profile configure-broker core.rabbitmq`.'
        )
        echo.echo_report(f'See {docs.URL_NO_BROKER} for details on the limitations of running without a broker.')

    try:
        profile = create_profile(
            ctx.obj.config,
            name=profile.name,
            email=email,  # type: ignore[arg-type]
            first_name=first_name,
            last_name=last_name,
            institution=institution,
            storage_backend=storage_entry_point.name,
            storage_config=kwargs,
            broker_backend=broker_backend,
            broker_config=broker_config,
        )
    except (
        ValueError,
        TypeError,
        exceptions.EntryPointError,
        exceptions.StorageMigrationError,
    ) as exception:
        echo.echo_critical(str(exception))

    echo.echo_success(f'Created new profile `{profile.name}`.')

    if set_as_default:
        ctx.invoke(profile_set_default, profile=profile)


@verdi_profile.group(
    'setup',
    cls=DynamicEntryPointCommandGroup,
    command=command_create_profile,
    entry_point_group='aiida.storage',
    shared_options=[
        setup.SETUP_PROFILE_NAME(),
        setup.SETUP_PROFILE_SET_AS_DEFAULT(),
        setup.SETUP_USER_EMAIL(required=False),
        setup.SETUP_USER_FIRST_NAME(),
        setup.SETUP_USER_LAST_NAME(),
        setup.SETUP_USER_INSTITUTION(),
        setup.SETUP_BROKER_BACKEND(),
        setup.SETUP_USE_RABBITMQ(),  # Deprecated, for backward compatibility
    ],
)
def profile_setup():
    """Set up a new profile."""


def _update_profile_broker_configuration(
    ctx: click.Context,
    profile: Profile,
    *,
    backend: str | None,
    config: dict | None,
) -> None:
    """Update the broker configuration for a profile."""
    profile.set_process_controller(name=backend, config=config)
    ctx.obj.config.update_profile(profile)
    ctx.obj.config.store()


def _configure_profile_broker(
    ctx: click.Context, profile: Profile | None, backend: str, non_interactive: bool, force: bool, **kwargs
) -> None:
    """Configure a broker for a profile."""
    from aiida.cmdline.utils.common import confirm_development_version

    if profile is None:
        profile = ctx.obj.profile

    if profile is None:
        echo.echo_critical('no profile to configure')

    from aiida.engine.daemon.client import DaemonClient

    def get_daemon_client() -> DaemonClient | None:
        """Return the daemon client and whether the daemon is running for the profile."""
        try:
            daemon_client = DaemonClient(profile)
        except exceptions.ConfigurationError as exception:
            msg = f'Daemon might need to be restarted or stopped but unable to determine daemon status: {exception}'
            echo.echo_warning(msg)
            return None
        return daemon_client

    if backend == 'core.rabbitmq':
        import aiida.brokers.rabbitmq.defaults as rabbitmq_defaults

        broker_config = {key: value for key, value in kwargs.items() if key.startswith('broker_')}
        connection_params = {key.removeprefix('broker_'): value for key, value in broker_config.items()}

        try:
            broker_config = rabbitmq_defaults.detect_rabbitmq_config(**connection_params)
        except ConnectionError as exception:
            msg = (
                f'Unable to connect to RabbitMQ server: {exception}'
                'Check that the connection parameters are correct and that the RabbitMQ server is running.'
            )
            echo.echo_warning(msg)
            if not force:
                if non_interactive:
                    msg = (
                        f'Aborting RabbitMQ configuration for `{profile.name}`. '
                        'Rerun with `--force` to store them anyway.'
                    )
                    echo.echo_critical(msg)
                else:
                    click.confirm('Do you want to continue with the provided configuration?', abort=True)

        else:
            echo.echo_success('Connected to RabbitMQ with the provided connection parameters')

        _update_profile_broker_configuration(ctx, profile, backend=backend, config=broker_config)
        echo.echo_success(f'RabbitMQ configuration for `{profile.name}` updated to: {broker_config}')

        daemon_client = get_daemon_client()
        if daemon_client and daemon_client.is_daemon_running:
            echo.echo_warning(
                'The daemon is currently running. It will need to be restarted for changes to take effect.'
            )
            if not non_interactive:
                click.confirm('Do you want to restart the daemon to load the new configuration?', abort=True)
                confirm_development_version()
                echo.echo_report('Restarting the daemon...')
                daemon_client.restart_daemon()
                echo.echo_success('Daemon restarted successfully.')

        return

    if backend == 'core.zeromq':
        from aiida.plugins import BrokerFactory

        _update_profile_broker_configuration(
            ctx, profile, backend=backend, config=BrokerFactory(backend).get_default_config()
        )
        echo.echo_success(f'ZeroMQ configuration for `{profile.name}` updated.')
        echo.echo_report('The ZeroMQ broker service will be started automatically with the daemon.')

        daemon_client = get_daemon_client()
        if daemon_client and daemon_client.is_daemon_running:
            echo.echo_warning(
                'The daemon is currently running. It will need to be restarted for changes to take effect.'
            )
            if not non_interactive:
                click.confirm('Do you want to restart the daemon to load the new configuration?', abort=True)
                confirm_development_version()
                echo.echo_report('Restarting the daemon...')
                daemon_client.restart_daemon()
                echo.echo_success('Daemon restarted successfully.')

        return

    if backend == 'none':
        from aiida.common import docs

        _update_profile_broker_configuration(ctx, profile, backend=None, config=None)
        echo.echo_report(f'Broker disabled for `{profile.name}`.')

        daemon_client = get_daemon_client()
        if daemon_client and daemon_client.is_daemon_running:
            echo.echo_warning('The daemon is currently running. It is no longer needed and can be stopped.')
            if not non_interactive:
                click.confirm('Do you want to stop the daemon?', abort=True)
                echo.echo_report('Stopping the daemon...')
                daemon_client.stop_daemon(wait=True)
                echo.echo_success('Daemon stopped successfully.')

        echo.echo_report(f'See {docs.URL_NO_BROKER} for details on the limitations of running without a broker.')
        return

    msg = f'unsupported broker backend: {backend}'
    raise click.BadParameter(msg, param_hint='backend')


@verdi_profile.group('configure-broker')
def profile_configure_broker():
    """Configure the process control broker for a profile."""


@profile_configure_broker.command('core.rabbitmq')
@arguments.PROFILE(default=defaults.get_default_profile)
@options.FORCE()
@configure_broker_options('core.rabbitmq')
@options.NON_INTERACTIVE()
@click.pass_context
def profile_configure_broker_rabbitmq(ctx, /, profile, force, non_interactive, **kwargs):
    """Configure RabbitMQ for a profile."""
    _configure_profile_broker(ctx, profile, 'core.rabbitmq', non_interactive, force, **kwargs)


@profile_configure_broker.command('core.zeromq')
@arguments.PROFILE(default=defaults.get_default_profile)
@options.FORCE()
@options.NON_INTERACTIVE()
@click.pass_context
def profile_configure_broker_zeromq(ctx, /, profile, force, non_interactive):
    """Configure ZeroMQ for a profile."""
    _configure_profile_broker(ctx, profile, 'core.zeromq', non_interactive, force)


@profile_configure_broker.command('none')
@arguments.PROFILE(default=defaults.get_default_profile)
@options.FORCE()
@options.NON_INTERACTIVE()
@click.pass_context
def profile_configure_broker_none(ctx, /, profile, force, non_interactive):
    """Disable the broker for a profile."""
    _configure_profile_broker(ctx, profile, 'none', non_interactive, force)


@verdi_profile.command(
    'configure-rabbitmq', deprecated='Please use `verdi profile configure-broker core.rabbitmq` instead.'
)
@arguments.PROFILE(default=defaults.get_default_profile)
@options.FORCE()
@setup.SETUP_BROKER_PROTOCOL()
@setup.SETUP_BROKER_USERNAME()
@setup.SETUP_BROKER_PASSWORD()
@setup.SETUP_BROKER_HOST()
@setup.SETUP_BROKER_PORT()
@setup.SETUP_BROKER_VIRTUAL_HOST()
@options.NON_INTERACTIVE(default=True, show_default='--non-interactive')
@click.pass_context
def profile_configure_rabbitmq(ctx, /, profile, non_interactive, force, **kwargs):
    """Configure RabbitMQ for a profile.

    .. deprecated:: 2.9
       Use ``verdi profile configure-broker core.rabbitmq`` instead.

    Enable RabbitMQ for a profile that was created without a broker, or reconfigure existing connection details.
    """
    _configure_profile_broker(ctx, profile, 'core.rabbitmq', non_interactive, force, **kwargs)


@verdi_profile.command('list')
def profile_list():
    """Display a list of all available profiles."""
    try:
        config = get_config()
    except (
        exceptions.MissingConfigurationError,
        exceptions.ConfigurationError,
    ) as exception:
        # This can happen for a fresh install and the `verdi setup` has not yet been run. In this case it is still nice
        # to be able to see the configuration directory, for instance for those who have set `AIIDA_PATH`. This way
        # they can at least verify that it is correctly set.
        from aiida.manage.configuration.settings import AiiDAConfigDir

        echo.echo_report(f'configuration folder: {AiiDAConfigDir.get()}')
        echo.echo_critical(str(exception))
    else:
        echo.echo_report(f'configuration folder: {config.dirpath}')

    if not config.profiles:
        echo.echo_warning(
            'no profiles configured: Run `verdi presto` to automatically setup a profile using all defaults or use '
            '`verdi profile setup` for more control.'
        )
    else:
        sort = lambda profile: profile.name  # noqa: E731
        highlight = lambda profile: profile.name == config.default_profile_name  # noqa: E731
        echo.echo_formatted_list(config.profiles, ['name'], sort=sort, highlight=highlight)


def _strip_private_keys(dct: dict):
    """Remove private keys (starting `_`) from the dictionary."""
    return {
        key: _strip_private_keys(value) if isinstance(value, dict) else value
        for key, value in dct.items()
        if not key.startswith('_')
    }


@verdi_profile.command('show')
@arguments.PROFILE(default=defaults.get_default_profile)
def profile_show(profile):
    """Show details for a profile."""
    if profile is None:
        echo.echo_critical('no profile to show')

    echo.echo_report(f'Profile: {profile.name}')
    config = _strip_private_keys(profile.dictionary)
    echo.echo_dictionary(config, fmt='yaml')


@verdi_profile.command('setdefault', deprecated='Please use `verdi profile set-default` instead.')
@arguments.PROFILE(required=True, default=None)
def profile_setdefault(profile):
    """Set a profile as the default profile."""
    _profile_set_default(profile)


@verdi_profile.command('set-default')
@arguments.PROFILE(required=True, default=None)
def profile_set_default(profile):
    """Set a profile as the default profile."""
    _profile_set_default(profile)


def _profile_set_default(profile):
    try:
        config = get_config()
    except (
        exceptions.MissingConfigurationError,
        exceptions.ConfigurationError,
    ) as exception:
        echo.echo_critical(str(exception))

    config.set_default_profile(profile.name, overwrite=True).store()
    echo.echo_success(f'{profile.name} set as default profile')


@verdi_profile.command('delete')
@options.FORCE(help='Skip any prompts for confirmation.')
@click.option(
    '--delete-data/--keep-data',
    default=None,
    help='Whether to delete the storage with all its data or not. This flag has to be explicitly specified',
)
@arguments.PROFILES(required=True)
def profile_delete(force, delete_data, profiles):
    """Delete one or more profiles.

    The PROFILES argument takes one or multiple profile names that will be deleted. Deletion here means that the profile
    will be removed from the config file. If ``--delete-storage`` is specified, the storage containing all data is also
    deleted.
    """
    if force and delete_data is None:
        raise click.BadParameter(
            'When the `-f/--force` flag is used either `--delete-data` or `--keep-data` has to be explicitly specified.'
        )

    if not force and delete_data is None:
        echo.echo_warning('Do you also want to permanently delete all data?', nl=False)
        delete_data = click.confirm('', default=False)

    for profile in profiles:
        suffix = click.style('including' if delete_data else 'without', fg='red', bold=True)
        echo.echo_warning(f'Deleting profile `{profile.name}`, {suffix} all data.')

        if not force:
            echo.echo_warning(
                'This operation cannot be undone, are you sure you want to continue?',
                nl=False,
            )

        if not force and not click.confirm(''):
            echo.echo_report(f'Deleting of `{profile.name}` cancelled.')
            continue

        get_config().delete_profile(profile.name, delete_storage=delete_data)
        echo.echo_success(f'Profile `{profile.name}` was deleted.')


@verdi_profile.command('rename')
@arguments.PROFILE(required=True)
@click.argument('new_name', type=click.STRING)
@options.FORCE(help='Skip confirmation prompt.')
def profile_rename(profile, new_name, force):
    """Rename a profile.

    Renames the profile by updating the configuration file and moving associated directories such as the access control
    directory and daemon log files. The daemon must not be running for the profile being renamed.
    """
    import shutil
    from pathlib import Path

    from aiida.engine.daemon.client import get_daemon_client
    from aiida.manage.configuration.settings import AiiDAConfigPathResolver
    from aiida.manage.profile_access import ProfileAccessManager

    old_name = profile.name
    config = get_config()

    # Validation: check that the new name is not already in use
    if new_name in config.profile_names:
        echo.echo_critical(f'Profile `{new_name}` already exists.')

    # Check if the daemon is running for this profile (only if profile has a broker configured)
    if profile.process_control_backend is not None:
        daemon_client = get_daemon_client(old_name)
        if daemon_client.is_daemon_running:
            echo.echo_critical(
                f'The daemon is currently running for profile `{old_name}`. Please stop it first with '
                f'`verdi -p {old_name} daemon stop`.'
            )

    # Request exclusive access to the profile to prevent concurrent operations
    try:
        with ProfileAccessManager(profile).lock():
            # Confirm the rename operation
            if not force:
                echo.echo_warning(f'Renaming profile `{old_name}` to `{new_name}`.')
                if not click.confirm('Are you sure you want to continue?'):
                    echo.echo_report('Renaming cancelled.')
                    return

            # Prepare paths for moving directories and files
            path_resolver = AiiDAConfigPathResolver()
            old_access_dir = path_resolver.access_control_dir / old_name
            new_access_dir = path_resolver.access_control_dir / new_name
            daemon_log_dir = Path(path_resolver.daemon_dir) / 'log'

            # Check for conflicts with existing directories/files for the new name
            if new_access_dir.exists():
                echo.echo_critical(
                    f'Access control directory for profile `{new_name}` already exists at `{new_access_dir}`. '
                    'Please remove it first or choose a different name.'
                )

            old_circus_log = daemon_log_dir / f'circus-{old_name}.log' if daemon_log_dir.exists() else None
            new_circus_log = daemon_log_dir / f'circus-{new_name}.log' if daemon_log_dir.exists() else None
            old_aiida_log = daemon_log_dir / f'aiida-{old_name}.log' if daemon_log_dir.exists() else None
            new_aiida_log = daemon_log_dir / f'aiida-{new_name}.log' if daemon_log_dir.exists() else None

            if new_circus_log and new_circus_log.exists():
                echo.echo_critical(
                    f'Log file for profile `{new_name}` already exists at `{new_circus_log}`. '
                    'Please remove it first or choose a different name.'
                )

            if new_aiida_log and new_aiida_log.exists():
                echo.echo_critical(
                    f'Log file for profile `{new_name}` already exists at `{new_aiida_log}`. '
                    'Please remove it first or choose a different name.'
                )

            # Move daemon log files before changing configuration
            # so if any file operation fails, the config remains unchanged
            if old_circus_log and old_circus_log.exists():
                shutil.move(str(old_circus_log), str(new_circus_log))

            if old_aiida_log and old_aiida_log.exists():
                shutil.move(str(old_aiida_log), str(new_aiida_log))

            # Now update the configuration
            # Check if this is the default profile
            was_default = config.default_profile_name == old_name

            # Create a new profile with the same configuration but new name
            new_profile = Profile(new_name, profile.dictionary)

            # Add new profile first, then remove old one
            # This ensures that if add_profile fails, we still have the old profile
            config.add_profile(new_profile)
            config.remove_profile(old_name)

            # Update default profile if necessary
            if was_default:
                config.set_default_profile(new_name, overwrite=True)

            # Save the configuration
            config.store()

        # Move the access directory after releasing the lock to avoid issues with
        # deleting the lock file on Windows and to not encode lock file naming internals
        if old_access_dir.exists():
            shutil.move(str(old_access_dir), str(new_access_dir))

        echo.echo_success(f'Profile `{old_name}` successfully renamed to `{new_name}`.')

    except (exceptions.LockedProfileError, exceptions.LockingProfileError) as exc:
        echo.echo_critical(str(exc))


@verdi_profile.command('dump')
@options.PATH()
@options.DRY_RUN()
@options.OVERWRITE()
@options.ALL()
@options.CODES()
@options.COMPUTERS()
@options.GROUPS()
@options.USER()
@options.PAST_DAYS()
@options.START_DATE()
@options.END_DATE()
@options.FILTER_BY_LAST_DUMP_TIME()
@options.ONLY_TOP_LEVEL_CALCS()
@options.ONLY_TOP_LEVEL_WORKFLOWS()
@options.DELETE_MISSING()
@options.SYMLINK_CALCS()
@options.ORGANIZE_BY_GROUPS()
@options.ALSO_UNGROUPED()
@options.RELABEL_GROUPS()
@options.INCLUDE_INPUTS()
@options.INCLUDE_OUTPUTS()
@options.INCLUDE_ATTRIBUTES()
@options.INCLUDE_EXTRAS()
@options.FLAT()
@options.DUMP_UNSEALED()
@click.pass_context
@with_dbenv()
def profile_dump(
    ctx,
    path,
    dry_run,
    overwrite,
    all_entries,
    codes,
    computers,
    groups,
    user,
    past_days,
    start_date,
    end_date,
    filter_by_last_dump_time,
    only_top_level_calcs,
    only_top_level_workflows,
    delete_missing,
    symlink_calcs,
    organize_by_groups,
    also_ungrouped,
    relabel_groups,
    include_inputs,
    include_outputs,
    include_attributes,
    include_extras,
    flat,
    dump_unsealed,
):
    """Dump all data in an AiiDA profile's storage to disk."""

    import traceback
    from pathlib import Path

    from aiida.cmdline.utils import echo
    from aiida.tools._dumping.utils import DumpPaths

    warning_msg = (
        'This is a new feature which is still in its testing phase.\n'
        'If you encounter unexpected behavior or bugs, please report them via:\n'
        '   Discourse: https://aiida.discourse.group\n'
        '   GitHub: https://github.com/aiidateam/aiida-core/issues'
    )
    echo.echo_warning(warning_msg)

    # --- Initial Setup ---
    profile = ctx.obj['profile']
    try:
        if path is None:
            profile_path = DumpPaths.get_default_dump_path(entity=profile)
            dump_base_output_path = Path.cwd() / profile_path
            echo.echo_report(f"No output path specified. Using default: '{dump_base_output_path}'")
        else:
            dump_base_output_path = Path(path).resolve()
            echo.echo_report(f'Using specified output path: `{dump_base_output_path}`')

        # Logical checks
        if not organize_by_groups and relabel_groups:
            echo.echo_warning('`relabel_groups` is True, but `organize_by_groups` is False.')
            return
        if dry_run and overwrite:
            msg = (
                '`--dry-run` and `--overwrite` selected (or set in config). Overwrite operation will NOT be performed.'
            )
            echo.echo_warning(msg)
            return

        # Run the dumping
        _ = profile.dump(
            output_path=dump_base_output_path,
            dry_run=dry_run,
            overwrite=overwrite,
            all_entries=all_entries,
            groups=list(groups) if groups else None,
            user=user,
            computers=computers,
            codes=codes,
            past_days=past_days,
            start_date=start_date,
            end_date=end_date,
            filter_by_last_dump_time=filter_by_last_dump_time,
            only_top_level_calcs=only_top_level_calcs,
            only_top_level_workflows=only_top_level_workflows,
            delete_missing=delete_missing,
            symlink_calcs=symlink_calcs,
            organize_by_groups=organize_by_groups,
            also_ungrouped=also_ungrouped,
            relabel_groups=relabel_groups,
            include_inputs=include_inputs,
            include_outputs=include_outputs,
            include_attributes=include_attributes,
            include_extras=include_extras,
            flat=flat,
            dump_unsealed=dump_unsealed,
        )

        if not dry_run and (
            all_entries or bool(codes or computers or groups or past_days or start_date or end_date or user)
        ):
            msg = f'Raw files for profile `{profile.name}` dumped into folder `{dump_base_output_path.name}`.'
            echo.echo_success(msg)
        elif dry_run:
            echo.echo_success('Dry run completed.')

    except Exception as e:
        msg = f'Unexpected error during dump of {profile.name}:\n ({e!s}).\n'
        echo.echo_critical(msg + traceback.format_exc())
