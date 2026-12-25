"""Tests for ``verdi presto``."""

import textwrap
from unittest.mock import MagicMock

import pytest

from aiida.cmdline.commands.cmd_presto import detect_postgres_config, get_default_presto_profile_name, verdi_presto
from aiida.manage.configuration import profile_context
from aiida.manage.configuration.config import Config
from aiida.orm import Computer

pytestmark = pytest.mark.usefixtures('stable_aiida_version')


@pytest.fixture()
def mock_daemon_client(monkeypatch):
    """Mock the daemon client so the daemon is not actually started during tests."""
    from aiida.engine.daemon import client as daemon_client_mod

    monkeypatch.delenv('AIIDA_PRESTO_DAEMON_AUTOSTART', raising=False)

    mock_client = MagicMock()
    monkeypatch.setattr(daemon_client_mod, 'get_daemon_client', lambda *args, **kwargs: mock_client)
    return mock_client


@pytest.mark.parametrize(
    'profile_names, expected',
    (
        ([], 'presto'),
        (['main', 'sqlite'], 'presto'),
        (['presto'], 'presto-1'),
        (['presto', 'presto-5', 'presto-2'], 'presto-6'),
        (['presto', 'main', 'presto-2', 'sqlite'], 'presto-3'),
    ),
)
def test_get_default_presto_profile_name(monkeypatch, profile_names, expected):
    """Test the dynamic default profile function."""

    def get_profile_names(self):
        return profile_names

    monkeypatch.setattr(Config, 'profile_names', property(get_profile_names))
    assert get_default_presto_profile_name() == expected


@pytest.mark.usefixtures('empty_config', 'mock_daemon_client')
def test_presto_without_rmq(run_cli_command, monkeypatch):
    """Test the ``verdi presto`` without RabbitMQ falls back to ZeroMQ."""
    from aiida.brokers.rabbitmq import defaults

    def detect_rabbitmq_config(**kwargs):
        raise ConnectionError()

    # Patch the RabbitMQ detection function to pretend it could not find the service
    monkeypatch.setattr(defaults, 'detect_rabbitmq_config', detect_rabbitmq_config)

    result = run_cli_command(verdi_presto, ['--non-interactive'])
    assert 'Created new profile `presto`.' in result.output

    with profile_context('presto', allow_switch=True) as profile:
        assert profile.name == 'presto'
        localhost = Computer.collection.get(label='localhost')
        assert localhost.is_configured
        # When RabbitMQ is not available, presto falls back to ZeroMQ broker
        assert profile.process_control_backend == 'core.zeromq'


@pytest.mark.usefixtures('empty_config', 'mock_daemon_client')
def test_presto(run_cli_command):
    """Test that ``verdi presto`` configures a broker (RabbitMQ if available, otherwise ZeroMQ)."""
    result = run_cli_command(verdi_presto, ['--non-interactive'])
    assert 'Created new profile `presto`.' in result.output

    with profile_context('presto', allow_switch=True) as profile:
        assert profile.name == 'presto'
        localhost = Computer.collection.get(label='localhost')
        assert localhost.is_configured
        # Presto auto-detects RabbitMQ, falls back to ZeroMQ if not available
        assert profile.process_control_backend in ('core.rabbitmq', 'core.zeromq')


@pytest.mark.requires_psql
@pytest.mark.usefixtures('empty_config', 'mock_daemon_client')
def test_presto_use_postgres(run_cli_command, manager):
    """Test the ``verdi presto`` with the ``--use-postgres`` flag."""
    result = run_cli_command(verdi_presto, ['--non-interactive', '--use-postgres'])
    assert 'Created new profile `presto`.' in result.output

    with profile_context('presto', allow_switch=True) as profile:
        assert profile.name == 'presto'
        localhost = Computer.collection.get(label='localhost')
        assert localhost.is_configured
        assert profile.storage_backend == 'core.psql_dos'
        assert manager.get_profile_storage()


@pytest.mark.usefixtures('empty_config')
def test_presto_use_postgres_fail(run_cli_command):
    """Test the ``verdi presto`` with the ``-use-postgres`` flag specifying an incorrect option."""
    options = ['--non-interactive', '--use-postgres', '--postgres-port', str(5000)]
    result = run_cli_command(verdi_presto, options, raises=True)
    assert 'Failed to connect to the PostgreSQL server' in result.output


@pytest.mark.usefixtures('empty_config', 'mock_daemon_client')
def test_presto_overdose(run_cli_command, config_with_profile_factory):
    """Test that ``verdi presto`` still works for users that have over 10 presto profiles."""
    config_with_profile_factory(name='presto-10')
    result = run_cli_command(verdi_presto)
    assert 'Created new profile `presto-11`.' in result.output


@pytest.mark.usefixtures('empty_config')
def test_presto_skips_daemon_by_default(run_cli_command, mock_daemon_client):
    """Test that ``verdi presto`` does not auto-start the daemon by default."""
    result = run_cli_command(verdi_presto, ['--non-interactive'])
    assert 'Created new profile' in result.output
    assert 'Starting the daemon' not in result.output
    mock_daemon_client.start_daemon.assert_not_called()


@pytest.mark.usefixtures('empty_config')
def test_presto_daemon_autostart_env_non_empty(run_cli_command, mock_daemon_client, monkeypatch):
    """Test that any non-empty ``AIIDA_PRESTO_DAEMON_AUTOSTART`` value starts the daemon."""
    monkeypatch.setenv('AIIDA_PRESTO_DAEMON_AUTOSTART', 'SET')
    result = run_cli_command(verdi_presto, ['--non-interactive'])
    assert 'Starting the daemon' in result.output
    mock_daemon_client.start_daemon.assert_called_once_with()


@pytest.mark.usefixtures('empty_config')
def test_presto_daemon_autostart_env_empty(run_cli_command, mock_daemon_client, monkeypatch):
    """Test that an empty ``AIIDA_PRESTO_DAEMON_AUTOSTART`` value does not start the daemon."""
    monkeypatch.setenv('AIIDA_PRESTO_DAEMON_AUTOSTART', '')
    result = run_cli_command(verdi_presto, ['--non-interactive'])
    assert 'Created new profile' in result.output
    assert 'Starting the daemon' not in result.output
    mock_daemon_client.start_daemon.assert_not_called()


@pytest.mark.usefixtures('empty_config')
def test_presto_no_broker_skips_daemon(run_cli_command, mock_daemon_client):
    """Test that ``verdi presto --no-broker`` skips the daemon auto-start (no broker means no daemon)."""
    result = run_cli_command(verdi_presto, ['--non-interactive', '--no-broker'])
    assert 'Created new profile' in result.output
    assert 'Starting the daemon' not in result.output
    mock_daemon_client.start_daemon.assert_not_called()


@pytest.mark.usefixtures('empty_config')
def test_presto_daemon_start_failure(run_cli_command, mock_daemon_client, monkeypatch):
    """Test that ``verdi presto`` handles daemon start failure gracefully."""
    from aiida.engine.daemon.client import DaemonException

    monkeypatch.setenv('AIIDA_PRESTO_DAEMON_AUTOSTART', 'True')
    mock_daemon_client.start_daemon.side_effect = DaemonException('Could not start daemon')

    result = run_cli_command(verdi_presto, ['--non-interactive'])
    assert 'Created new profile' in result.output
    assert 'FAILED' in result.output
    assert 'Could not start daemon' in result.output
    assert 'verdi daemon start' in result.output


@pytest.mark.requires_psql
@pytest.mark.usefixtures('empty_config')
def test_presto_profile_name_exists(run_cli_command, config_with_profile_factory):
    """Test ``verdi presto`` fails early if the specified profile name already exists."""
    profile_name = 'custom-presto'
    config_with_profile_factory(name=profile_name)
    options = ['--non-interactive', '--use-postgres', '--profile-name', profile_name]
    result = run_cli_command(verdi_presto, options, raises=True)
    # Matching for the complete literal output as a way to test that nothing else of the command was run, such as
    # configuring the broker or creating a database for PostgreSQL
    assert result.output == textwrap.dedent("""\
        Usage: presto [OPTIONS]
        Try 'presto --help' for help.

        Error: Invalid value for --profile-name: The profile `custom-presto` already exists.
        """)


@pytest.mark.parametrize(
    'dsn_host, expected_host',
    (
        ('db.example', 'db.example'),
        (None, 'localhost'),
    ),
)
def test_detect_postgres_config_uses_updated_dsn(monkeypatch, dsn_host, expected_host):
    """Test ``detect_postgres_config`` uses connection details updated by interactive ``Postgres`` setup."""
    from aiida.manage.external import postgres as postgres_mod

    class FakePostgres:
        def __init__(self, interactive, quiet, dbinfo):
            self.is_connected = True
            self.dsn = {
                'host': dsn_host,
                'port': 5433,
                'user': dbinfo['user'],
                'password': dbinfo['password'],
                'dbname': 'template1',
            }

        def create_dbuser_db_safe(self, dbname, dbuser, dbpass):
            return dbuser, dbname

    monkeypatch.setattr(postgres_mod, 'Postgres', FakePostgres)

    config = detect_postgres_config(
        profile_name='presto-custom',
        postgres_hostname='localhost',
        postgres_port=5432,
        postgres_username='postgres',
        postgres_password='',
        non_interactive=False,
    )

    assert config['database_hostname'] == expected_host
    assert config['database_port'] == 5433


def test_detect_postgres_config_error_reports_updated_dsn(monkeypatch):
    """Test ``detect_postgres_config`` error message includes updated ``postgres.dsn`` without password."""
    from aiida.manage.external import postgres as postgres_mod

    class FakePostgres:
        def __init__(self, interactive, quiet, dbinfo):
            self.is_connected = False
            self.dsn = {
                'host': 'localhost',
                'port': 5433,
                'user': 'postgres',
                'password': 'secret-password',
                'dbname': 'template1',
            }

    monkeypatch.setattr(postgres_mod, 'Postgres', FakePostgres)

    with pytest.raises(ConnectionError, match=r"'port': 5433") as exc_info:
        detect_postgres_config(
            profile_name='presto-custom',
            postgres_hostname='localhost',
            postgres_port=5432,
            postgres_username='postgres',
            postgres_password='',
            non_interactive=False,
        )

    assert 'secret-password' not in str(exc_info.value)
    assert 'password' not in str(exc_info.value)


@pytest.mark.parametrize(
    ('hostname', 'port', 'expected_host', 'expected_port'),
    [
        ('localhost', 5432, 'localhost', 5432),
        ('::1', 5433, '::1', 5433),
        ('/tmp/pg-custom', 5433, '/tmp/pg-custom', 5433),
        (None, 5432, None, 5432),
        ('', 0, None, None),
    ],
)
def test_create_sqlalchemy_engine_host_forms(monkeypatch, hostname, port, expected_host, expected_port):
    """Test ``create_sqlalchemy_engine`` passes structured URLs for all host forms."""
    import sqlalchemy

    from aiida.storage.psql_dos import utils as psql_utils

    captured = {}

    def fake_create_engine(url, **kwargs):
        captured['url'] = url
        return object()

    monkeypatch.setattr(sqlalchemy, 'create_engine', fake_create_engine)

    psql_utils.create_sqlalchemy_engine(
        {
            'database_hostname': hostname,
            'database_port': port,
            'database_username': 'aiida',
            'database_password': 'p@ss:word/1',
            'database_name': 'aiidadb',
        }
    )

    url = captured['url']
    assert isinstance(url, sqlalchemy.URL)
    assert url.host == expected_host
    assert url.port == expected_port
    assert url.username == 'aiida'
    assert url.password == 'p@ss:word/1'
    assert url.database == 'aiidadb'
