"""Session consumers use the same live tree, not an adjacent MiniOS install."""

import builtins
import io
import json
import os
import shlex
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import minios_boot_source as source
import minios_persistence_guard as guard
import minios_session as cli


@pytest.fixture
def layout(tmp_path, monkeypatch):
    runtime = tmp_path / 'run' / 'initramfs'
    memory = runtime / 'memory'
    legacy = memory / 'data' / 'minios'
    live = memory / 'data' / 'systems' / 'custom'
    live_changes = live / 'changes'
    changes = live_changes / '7'
    changes.mkdir(parents=True)
    (changes / 'volume000.db').touch()
    (live_changes / 'session.conf').write_text(
        'default=7\nrunning=7\nsession_mode[7]=dynblk\n')
    legacy_changes = legacy / 'changes'
    (legacy_changes / '2').mkdir(parents=True)
    (legacy_changes / 'session.conf').write_text(
        'default=2\nrunning=2\nsession_mode[2]=native\n')
    medium = tmp_path / 'lib' / 'live' / 'mount' / 'medium' / 'minios'
    (medium / 'changes').mkdir(parents=True)
    persistence = runtime / 'minios-persistence'
    persistence.mkdir()
    boot_state = persistence / 'boot-state'
    boot_id = tmp_path / 'boot-id'
    boot_id.write_text('current-boot\n')
    marker = runtime / 'minios-data-path'
    command = tmp_path / 'minios-data-path'

    def helper(status=0, output=None):
        if output is None:
            output = str(live)
        command.write_text("#!/bin/sh\nprintf '%s\\n' {}\nexit {}\n".format(
            shlex.quote(output), status))
        command.chmod(0o755)

    def store_state(store=live_changes, mode='dynblk', durable=1):
        identity = store.stat()
        boot_state.write_text(
            'boot_id=current-boot\nboot_level=ok\nmode={}\nsession=7\n'
            'durable={}\nwritable=1\nsessions_device={}\nsessions_inode={}\n'
            'active_generation=current\ndynblk_device={}\n'
            'encryption=none\ncrypt_mapper=none\nloop_device=none\n'.format(
                mode, durable, identity.st_dev, identity.st_ino,
                '/dev/dynblk0' if mode == 'dynblk' else 'none'))
        boot_state.chmod(0o600)

    monkeypatch.setattr(source, 'DATA_PATH_COMMAND', str(command))
    monkeypatch.setattr(source, 'DATA_PATH_FILE', str(marker))
    monkeypatch.setattr(source, 'INITRAMFS_MEMORY', str(memory))
    monkeypatch.setattr(source, 'LEGACY_DATA_PATHS', (str(legacy), str(medium)))
    monkeypatch.setattr(cli.SessionManager, 'BOOT_STATE_FILE', str(boot_state))
    monkeypatch.setattr(cli.SessionManager, 'BOOT_ID_FILE', str(boot_id))
    monkeypatch.setattr(cli.SessionManager, 'STORE_TYPE_FILE', str(persistence / 'store-type'))
    monkeypatch.setattr(cli.SessionManager, '_ensure_cache_dir', lambda self: None)
    monkeypatch.setattr(cli.SessionManager, '_check_dynblk_available', lambda self: True)
    monkeypatch.setattr(cli.SessionManager, '_check_dynfilefs_available', lambda self: False)
    monkeypatch.setattr(cli.SessionManager, '_check_vmdk_available', lambda self: False)
    monkeypatch.setattr(guard, 'BOOT_STATE_FILE', str(boot_state))
    monkeypatch.setattr(guard, 'BOOT_ID_FILE', str(boot_id))
    return SimpleNamespace(
        runtime=runtime, memory=memory, live=live, live_changes=live_changes,
        legacy=legacy, medium=medium, command=command, marker=marker,
        boot_state=boot_state, helper=helper, store_state=store_state)


def mock_mountinfo(monkeypatch, text):
    original = builtins.open

    def read(path, *args, **kwargs):
        if path == '/proc/self/mountinfo':
            return io.StringIO(text)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', read)


def test_cli_reports_nested_ntfs_dynblk_store_used_by_gui(layout, monkeypatch, capsys):
    layout.helper()
    layout.store_state()
    mountinfo = (
        '1 0 0:20 / / rw - overlay overlay rw\n'
        '2 1 8:1 / {}/data rw - ntfs3 /dev/sda1 rw\n'
        '3 2 0:21 / {}/minios rw - tmpfs tmpfs rw\n'
    ).format(layout.memory, layout.memory / 'data')
    mock_mountinfo(monkeypatch, mountinfo)
    monkeypatch.setattr(os, 'geteuid', lambda: 0)

    monkeypatch.setattr(sys, 'argv', ['minios-session', 'status', '--json'])
    cli.main()
    status = json.loads(capsys.readouterr().out)
    assert status['sessions_dir'] == str(layout.live_changes)
    assert status['filesystem_type'] == 'ntfs3'
    assert status['found'] and status['writable'] and not status['ram_backed']

    monkeypatch.setattr(sys, 'argv', ['minios-session', 'list', '--json'])
    cli.main()
    listing = json.loads(capsys.readouterr().out)
    assert [(item['id'], item['mode'], item['is_running'])
            for item in listing] == [('7', 'dynblk', True)]

    monkeypatch.setattr(sys, 'argv', ['minios-session', 'info', '--json'])
    with patch.object(cli, 'runtime_dynblk_max_size_mib', return_value=1), \
         patch.object(cli, 'runtime_dynblk_compression_codecs', return_value=('none',)):
        cli.main()
    info = json.loads(capsys.readouterr().out)
    assert info['filesystem']['device'] == '/dev/sda1'
    assert 'dynblk' in info['compatible_modes']
    assert 'native' not in info['compatible_modes']


def test_guard_samples_nested_backing_and_distinct_upper(layout, monkeypatch):
    layout.helper()
    layout.store_state()
    upper = '/run/initramfs/memory/changes'
    monkeypatch.setattr(os.path, 'ismount', lambda path: path == upper)
    seen = []

    def read_space(path):
        seen.append(path)
        return 8 * guard.GiB, 16 * guard.GiB, 10000

    monkeypatch.setattr(guard, 'read_space', read_space)
    monitor = guard.PersistenceGuard()
    sample = monitor.sample(boot_warnings=[])
    assert seen == [str(layout.live_changes), upper]
    assert (sample['mode'], sample['session'], sample['durable']) == ('dynblk', '7', '1')

    seen[:] = []
    layout.store_state(store=layout.legacy / 'changes')
    sample = monitor.sample(boot_warnings=[])
    assert seen == [upper]
    assert 'free_outer_bytes' not in sample


def test_gui_accepts_status_from_nested_store(layout, monkeypatch):
    gui = pytest.importorskip('minios_session_manager')
    layout.helper()
    mock_mountinfo(monkeypatch,
                   '1 0 8:1 / {} rw - ntfs3 /dev/sda1 rw\n'.format(layout.memory))
    status = cli.SessionManager().check_sessions_directory_status()

    manager = gui.SessionManagerGUI.__new__(gui.SessionManagerGUI)
    manager._run_cli_command = lambda args: (True, json.dumps(status), '')
    manager._status_pending = False
    manager.sessions_status = manager._check_sessions_directory_status()
    manager.sessions_writable = manager.sessions_status['writable']
    assert manager.sessions_status['sessions_dir'] == str(layout.live_changes)
    assert manager._sessions_status_presentation()[0] == 'success'


def test_effective_ram_tree_is_not_reported_as_durable_media(layout, monkeypatch):
    ram_tree = layout.memory / 'toram'
    ram_changes = ram_tree / 'changes'
    ram_changes.mkdir(parents=True)
    layout.helper(output=str(ram_tree))
    layout.store_state(store=ram_changes, durable=0)
    mock_mountinfo(monkeypatch,
                   '1 0 0:22 / {} rw - tmpfs tmpfs rw\n'.format(layout.memory))
    manager = cli.SessionManager()
    monkeypatch.setattr(manager, 'ram_save_status', lambda: {'save_available': False})

    status = manager.check_sessions_directory_status()
    assert status['sessions_dir'] == str(ram_changes)
    assert status['ram_backed'] and not status['ram_save']['save_available']
    assert guard.PersistenceGuard().sample(boot_warnings=[])['durable'] == '0'


def test_squashfs_save_keeps_active_store_identity_check(layout, monkeypatch):
    layout.helper()
    layout.store_state(mode='squashfs')
    mock_mountinfo(monkeypatch,
                   '1 0 8:1 / {} rw - ext4 /dev/sda1 rw\n'.format(layout.memory))
    manager = cli.SessionManager()
    assert manager._validate_squashfs_runtime('7') == (True, None)

    layout.store_state(store=layout.legacy / 'changes', mode='squashfs')
    valid, reason = manager._validate_squashfs_runtime('7')
    assert not valid
    assert 'storage changed' in reason


def test_codec_probe_uses_nested_boot_image_only(layout, monkeypatch):
    layout.helper()
    for tree in (layout.live, layout.legacy):
        (tree / 'boot').mkdir()
        (tree / 'boot' / 'initrfs.img').touch()
    image = layout.live / 'boot' / 'initrfs.img'
    monkeypatch.setattr(cli, '_dynblk_module_tree_present',
                        lambda root, _kernel: root != '/run/initramfs')
    monkeypatch.setattr(cli, '_dynblk_codecs_from_tree',
                        lambda _root, _kernel: ('none', 'zstd'))
    with patch.object(cli, '_unpack_dynblk_initrd', return_value=True) as unpack:
        assert cli.runtime_dynblk_compression_codecs(kernel='test') == ('none', 'zstd')
        assert unpack.call_args[0][0] == str(image)

    image.unlink()
    with patch.object(cli, '_unpack_dynblk_initrd') as unpack:
        assert cli.runtime_dynblk_compression_codecs(kernel='test') == ('none',)
        unpack.assert_not_called()


@pytest.mark.parametrize('helper', [False, True])
def test_legacy_default_used_only_without_authority(layout, helper):
    if helper:
        layout.helper(status=1, output='')
    assert cli.SessionManager().sessions_dir == str(layout.legacy / 'changes')
    assert guard.PersistenceGuard().sessions_dir == str(layout.legacy / 'changes')
    (layout.legacy / 'changes').rename(layout.legacy / 'moved')
    assert cli.SessionManager().sessions_dir == str(layout.medium / 'changes')


@pytest.mark.parametrize('relative_log', ['var/log/from.log', 'log/from.log'])
def test_old_initrd_without_tools_helper_does_not_use_sibling_store(layout, relative_log):
    log = layout.runtime / relative_log
    log.parent.mkdir(parents=True)
    log.write_text('systems/custom\n')

    assert not layout.marker.exists()
    assert not layout.command.exists()
    assert not cli.SessionManager().check_sessions_directory_status()['found']
    assert guard.PersistenceGuard().sessions_dir is None


@pytest.mark.parametrize('scenario', [
    'invalid', 'missing-child', 'linked-child', 'linked-parent', 'missing-helper',
    'outside-initrd', 'malformed-output',
])
def test_selected_tree_does_not_fall_back(layout, scenario):
    if scenario == 'invalid':
        layout.helper(status=2)
    elif scenario == 'missing-child':
        layout.helper()
        layout.live_changes.rename(layout.live / 'other')
    elif scenario == 'linked-child':
        layout.helper()
        layout.live_changes.rename(layout.live / 'other')
        layout.live_changes.symlink_to(layout.legacy / 'changes', target_is_directory=True)
    elif scenario == 'linked-parent':
        link = layout.memory / 'alias'
        link.symlink_to(layout.legacy, target_is_directory=True)
        layout.helper(output=str(link))
    elif scenario == 'missing-helper':
        layout.marker.write_text(str(layout.live) + '\n')
    elif scenario == 'outside-initrd':
        layout.helper(output=str(layout.medium))
    else:
        layout.helper(output='{}\n{}'.format(layout.live, layout.legacy))

    assert not cli.SessionManager().check_sessions_directory_status()['found']
    assert guard.PersistenceGuard().sessions_dir is None
    custom = cli.SessionManager(custom_sessions_dir=str(layout.legacy / 'changes'))
    assert custom.sessions_dir == str(layout.legacy / 'changes')
