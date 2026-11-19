import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

from object_platform_common.queue import RabbitQueueClient
from object_platform_common.runtime import build_job

spec = importlib.util.spec_from_file_location('deploy_platform', Path(__file__).resolve().parents[1] / 'scripts/deploy_object_platform.py')
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


def test_plan_is_read_only(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'raw').write_bytes(b'raw')
    data = tmp_path / 'new-data'
    env = tmp_path / 'new.env'
    assert deploy.main(['--source', str(source), '--data-dir', str(data), '--env-file', str(env), '--plan']) == 0
    assert not data.exists() and not env.exists()


@pytest.mark.parametrize('scan_args', [[], ['--skip-scan']])
def test_deploy_refuses_unmounted_ssd_before_writing(tmp_path, scan_args):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'raw').write_bytes(b'raw')
    data = tmp_path / 'new-data'
    with pytest.raises(SystemExit):
        deploy.main(['--source', str(source), '--data-dir', str(data), *scan_args])
    assert not data.exists()


def test_skip_scan_bypasses_capacity_estimate_and_starts_deployment(tmp_path, monkeypatch, capsys):
    source = tmp_path / 'source'
    source.mkdir()
    data, env = tmp_path / 'platform', tmp_path / 'deployment.env'
    monkeypatch.setattr(Path, 'is_mount', lambda _: True)
    monkeypatch.setattr(deploy.shutil, 'which', lambda name: name)
    monkeypatch.setattr(deploy.shutil, 'disk_usage', lambda _: SimpleNamespace(free=1))
    monkeypatch.setattr(deploy, 'tree_size', lambda _: pytest.fail('preflight walked the source'))
    monkeypatch.setattr(deploy, 'check_compose_provider', lambda _: None)

    def stop_at_podman(command, **kwargs):
        if command[-1] == 'config':
            raise RuntimeError('reached deployment')
        return ''

    monkeypatch.setattr(deploy, 'run', stop_at_podman)
    args = ['--source', str(source), '--data-dir', str(data), '--env-file', str(env), '--skip-scan']
    assert deploy.main([*args, '--plan']) == 0
    assert not data.exists() and not env.exists()
    assert 'Conservative initial free-space requirement' not in capsys.readouterr().out
    with pytest.raises(RuntimeError, match='reached deployment'):
        deploy.main(args)
    assert 'preflight scan skipped' in capsys.readouterr().out


def test_deploy_refuses_nested_data_and_source(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    with pytest.raises(SystemExit):
        deploy.main(['--source', str(source), '--data-dir', str(source / 'platform'), '--plan'])


def test_env_roundtrip_preserves_credentials_and_permissions(tmp_path):
    path = tmp_path / 'deployment.env'
    values = {'PASSWORD': '0123456789', 'PATH': '/ssd/data with spaces/$literal'}
    deploy.save_env(path, values)
    assert deploy.load_env(path) == values
    assert path.stat().st_mode & 0o777 == 0o600


def test_wildcard_dashboard_urls_use_active_ipv4_addresses(monkeypatch):
    interfaces = [
        {"flags": ["UP", "LOWER_UP"], "addr_info": [{"family": "inet", "local": "10.0.0.101"}]},
        {"flags": ["UP"], "addr_info": [{"family": "inet", "local": "192.0.2.5"}]},
    ]
    monkeypatch.setattr(deploy.subprocess, "run",
                        lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps(interfaces)))
    assert deploy.dashboard_urls("0.0.0.0", 18090) == ["http://10.0.0.101:18090/"]
    assert deploy.dashboard_urls("127.0.0.1", 18094) == ["http://127.0.0.1:18094/"]
    assert deploy.dashboard_urls("0.0.0.0", 18095, "/metrics") == ["http://10.0.0.101:18095/metrics"]


def test_systemd_unit_uses_podman_and_quotes_paths():
    text = deploy.systemd_unit([], '/ssd/a b/deployment.env', '/ssd/source', '/ssd/platform')
    assert 'podman-compose' in text
    assert '"/ssd/a b/deployment.env"' in text
    assert '"up" "-d"' in text
    assert 'docker' not in text


def test_health_wait_accepts_podman_43_inspect_shape(monkeypatch):
    def run(command, **kwargs):
        if command[:2] == ['podman', 'ps']:
            return 'container-id'
        return json.dumps([{'State': {'Healthcheck': {'Status': 'healthy'}}}])
    monkeypatch.setattr(deploy, 'run', run)
    deploy.wait_healthy(['podman-compose'], ['rustfs'], {}, 1)


@pytest.fixture
def fake_queue(monkeypatch):
    events = []
    class Channel:
        is_open = True
        reject_publish = False
        callback = None
        body = b'{}'
        def queue_declare(self, **kwargs): pass
        def basic_qos(self, **kwargs): pass
        def confirm_delivery(self): events.append('confirm')
        def basic_publish(self, **kwargs):
            events.append(('publish', kwargs))
            if self.reject_publish:
                raise RuntimeError('broker rejected publish')
        def basic_ack(self, **kwargs): events.append('ack')
        def basic_reject(self, **kwargs): events.append(('reject', kwargs))
        def basic_consume(self, queue, on_message_callback): self.callback = on_message_callback
        def start_consuming(self): self.callback(self, SimpleNamespace(delivery_tag=1), None, self.body)
    channel = Channel()
    class Connection:
        is_open = True
        def channel(self): return channel
        def close(self): events.append('close')
    monkeypatch.setitem(sys.modules, 'pika', SimpleNamespace(BasicProperties=lambda **kw: kw))
    client = RabbitQueueClient('amqp://localhost')
    monkeypatch.setattr(client, '_connect', lambda: Connection())
    return client, channel, events


def test_publish_uses_confirms_and_mandatory_routing(fake_queue):
    client, channel, events = fake_queue
    client.publish('ingest-jobs', build_job('ingest', {'path': 'x'}))
    assert events[0] == 'confirm'
    assert events[1][1]['mandatory'] is True


def test_malformed_message_is_dead_lettered(fake_queue):
    client, channel, events = fake_queue
    channel.body = b'not-json'
    client.consume_forever('ingest-jobs', lambda payload: pytest.fail('should not run'))
    assert ('reject', {'delivery_tag': 1, 'requeue': False}) in events
    assert 'ack' not in events


def test_retry_is_confirmed_before_ack(fake_queue):
    client, channel, events = fake_queue
    def fail(payload): raise RuntimeError('worker failure')
    client.consume_forever('ingest-jobs', fail)
    publish_index = next(i for i, event in enumerate(events) if isinstance(event, tuple) and event[0] == 'publish')
    assert publish_index < events.index('ack')
    assert events[publish_index][1]['exchange'] == 'retry'


def test_rejected_retry_keeps_original_unacked(fake_queue):
    client, channel, events = fake_queue
    channel.reject_publish = True
    def fail(payload): raise RuntimeError('worker failure')
    with pytest.raises(RuntimeError):
        client.consume_forever('ingest-jobs', fail)
    assert 'ack' not in events


@pytest.mark.parametrize("mode", ["foreground", "serve", "detach"])
def test_deployment_orders_import_before_workers_and_preserves_secrets(
    tmp_path, monkeypatch, mode,
):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'raw').write_bytes(b'raw')
    data, env_file = tmp_path / 'platform', tmp_path / 'deployment.env'
    monkeypatch.setattr(Path, 'is_mount', lambda path: True)
    monkeypatch.setattr(deploy.shutil, 'which', lambda name: '/usr/bin/' + name)
    health_checks = []
    monkeypatch.setattr(deploy, 'wait_healthy', lambda compose, names, *_: health_checks.append(names))
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        if command[-1] == '--help':
            return '--in-pod --profile --env-file config'
        if command[:3] == ['podman', 'image', 'inspect']:
            return json.dumps([{'RepoDigests': ['docker.io/example/image@sha256:' + 'a'*64]}])
        return ''
    monkeypatch.setattr(deploy, 'run', run)
    arguments = ['--source', str(source), '--data-dir', str(data), '--env-file', str(env_file)]
    if mode == "serve":
        arguments.append('--serve-during-migration')
    elif mode == "detach":
        arguments.append('--detach-migration')
    assert deploy.main(arguments) == 0
    import_index = next(i for i, command in enumerate(calls) if 'migration' in command)
    starts = [(i, command[command.index('--force-recreate') + 1:])
              for i, command in enumerate(calls) if '--force-recreate' in command]
    if mode == "serve":
        assert len(starts) == 2
        (web_index, web), (worker_index, remaining) = starts
        assert web_index < import_index < worker_index
        assert web == deploy.WEB_SERVICES
        assert set(remaining) == set(deploy.WORKERS) - set(web)
    elif mode == "detach":
        [(worker_index, services), (migration_index, migration)] = starts
        assert worker_index < migration_index == import_index
        assert services == deploy.WORKERS
        assert migration == ["migration"]
        assert health_checks == [deploy.CORE, deploy.WEB_SERVICES]
    else:
        [(worker_index, services)] = starts
        assert import_index < worker_index
        assert services == deploy.WORKERS
    assert all('false' in command for command in calls if Path(command[0]).name == 'podman-compose' and '--help' not in command)
    saved = deploy.load_env(env_file)
    assert saved['OBJECT_PLATFORM_DASHBOARD_BIND'] == '0.0.0.0'
    assert bool(saved['OBJECT_PLATFORM_ARCHIVE_IMPORT_ID']) == (mode == "detach")
    assert saved['OBJECT_PLATFORM_RETENTION_ENABLED'] == 'false'
    assert len(saved['COUCHDB_PASSWORD']) == 48
    assert (data / 'goes-object-platform.service').is_file()
    deploy.save_env(env_file, {**saved, 'OBJECT_PLATFORM_DASHBOARD_BIND': '10.0.0.101'})
    calls.clear()
    assert deploy.main(arguments) == 0
    assert sum(command[:3] == ['podman', 'image', 'exists'] for command in calls) == len(deploy.IMAGES)
    assert not any(command[:2] == ['podman', 'pull'] for command in calls)
    assert deploy.load_env(env_file)['COUCHDB_PASSWORD'] == saved['COUCHDB_PASSWORD']
    assert deploy.load_env(env_file)['OBJECT_PLATFORM_DASHBOARD_BIND'] == '10.0.0.101'


def test_missing_pinned_image_pulls_exact_digest(monkeypatch):
    import subprocess

    digest = 'docker.io/library/couchdb@sha256:' + 'a' * 64
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[2] == 'exists':
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(deploy, 'run', run)
    assert deploy.ensure_pinned_image('COUCHDB_IMAGE', digest, {}) == digest
    assert calls == [['podman', 'image', 'exists', digest], ['podman', 'pull', digest]]


def test_failed_import_leaves_retention_disabled_and_workers_stopped(tmp_path, monkeypatch):
    import subprocess
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'raw').write_bytes(b'raw')
    data, env_file = tmp_path / 'platform', tmp_path / 'deployment.env'
    monkeypatch.setattr(Path, 'is_mount', lambda path: True)
    monkeypatch.setattr(deploy.shutil, 'which', lambda name: '/usr/bin/' + name)
    monkeypatch.setattr(deploy, 'wait_healthy', lambda *args: None)
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        if command[-1] == '--help':
            return '--in-pod --profile --env-file config'
        if command[:3] == ['podman', 'image', 'inspect']:
            return json.dumps([{'RepoDigests': ['docker.io/example/image@sha256:' + 'a'*64]}])
        if 'migration' in command:
            raise subprocess.CalledProcessError(1, command)
        return ''
    monkeypatch.setattr(deploy, 'run', run)
    with pytest.raises(subprocess.CalledProcessError):
        deploy.main(['--source', str(source), '--data-dir', str(data), '--env-file', str(env_file), '--enable-retention'])
    assert deploy.load_env(env_file)['OBJECT_PLATFORM_RETENTION_ENABLED'] == 'false'
    assert not any('--force-recreate' in command for command in calls)
    assert (source / 'raw').read_bytes() == b'raw'


def test_container_processes_install_termination_handler(monkeypatch):
    import signal
    from object_platform_common import logging_utils
    registered = {}
    monkeypatch.setattr(logging_utils.signal, "signal", lambda sig, handler: registered.update({sig: handler}))
    logging_utils.configure_logging("test")
    with pytest.raises(SystemExit) as stopped:
        registered[signal.SIGTERM](signal.SIGTERM, None)
    assert stopped.value.code == 143


def test_source_scan_reports_progress_and_ignores_symlinks(tmp_path, capsys):
    source = tmp_path / "source"
    nested = source / "nested"
    nested.mkdir(parents=True)
    (source / "one.bin").write_bytes(b"123")
    (nested / "two.bin").write_bytes(b"4567")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.bin").write_bytes(b"not part of the source")
    (source / "linked-directory").symlink_to(outside, target_is_directory=True)
    (source / "linked-file").symlink_to(outside / "secret.bin")
    (source / "loop").symlink_to(source, target_is_directory=True)
    assert deploy.tree_size(source, progress_interval=0) == (2, 7)
    output = capsys.readouterr().out
    assert "Scanning source tree:" in output
    assert "Scanning:" in output
    assert "Scan complete: 2 files in 2 directories" in output


def test_source_scan_does_not_hide_permission_errors(tmp_path, monkeypatch):
    def denied(path):
        raise PermissionError("source is unreadable")
    monkeypatch.setattr(deploy.os, "scandir", denied)
    with pytest.raises(PermissionError, match="source is unreadable"):
        deploy.tree_size(tmp_path)


def test_source_scan_tolerates_disappearing_archive_directory(tmp_path, monkeypatch, capsys):
    def vanished(path):
        raise FileNotFoundError("source directory moved")
    monkeypatch.setattr(deploy.os, "scandir", vanished)
    assert deploy.tree_size(tmp_path) == (0, 0)
    assert "1 entries disappeared" in capsys.readouterr().out


def test_legacy_provider_is_rejected_before_source_scan(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setattr(Path, "is_mount", lambda path: True)
    monkeypatch.setattr(deploy.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(deploy, "run", lambda *args, **kwargs: "up down ps run exec -f -p")
    def unexpected_scan(path):
        pytest.fail("must detect the incompatible provider before scanning millions of files")
    monkeypatch.setattr(deploy, "tree_size", unexpected_scan)
    env_file = tmp_path / "deployment.env"
    with pytest.raises(SystemExit) as result:
        deploy.main(["--source", str(source), "--data-dir", str(tmp_path / "platform"), "--env-file", str(env_file)])
    assert result.value.code == 2
    assert not env_file.exists()


def test_user_selected_compose_provider_is_preserved_in_boot_unit():
    path = '/home/goes/.local/bin/podman-compose'
    unit = deploy.systemd_unit([path], '/opt/goes-manager/.env.object-platform', '/var/satellite/satellite_raw', '/var/satellite/goes-platform')
    assert f'ExecStart="{path}"' in unit
    assert f'ExecStop="{path}"' in unit


def test_service_health_uses_podman_label_filters(monkeypatch):
    commands = []
    def run(command, **kwargs):
        commands.append(command)
        if command[:2] == ['podman', 'ps']:
            return 'test-container-id'
        return json.dumps([{'State': {'Health': {'Status': 'healthy'}}}])
    monkeypatch.setattr(deploy, 'run', run)
    deploy.wait_healthy(['podman-compose', '-p', 'test-project'], ['rustfs'], {}, 1)
    assert commands[0][:4] == ['podman', 'ps', '--all', '--quiet']
    assert 'label=io.podman.compose.project=test-project' in commands[0]
    assert 'label=io.podman.compose.service=rustfs' in commands[0]
    assert commands[1] == ['podman', 'inspect', 'test-container-id']


def test_initial_deployment_does_not_stop_nonexistent_containers(monkeypatch):
    commands = []
    def run(command, **kwargs):
        commands.append(command)
        return ''
    monkeypatch.setattr(deploy, 'run', run)
    deploy.stop_existing_workers(['ingest-watcher', 'retention-controller'], {})
    assert len(commands) == 2
    assert all(command[:2] == ['podman', 'ps'] for command in commands)


def test_only_existing_worker_ids_are_stopped(monkeypatch):
    commands = []
    def run(command, **kwargs):
        commands.append(command)
        return 'worker-id' if 'label=io.podman.compose.service=ingest-watcher' in command else ''
    monkeypatch.setattr(deploy, 'run', run)
    deploy.stop_existing_workers(['ingest-watcher', 'retention-controller'], {})
    assert commands[-1] == ['podman', 'stop', 'worker-id']
