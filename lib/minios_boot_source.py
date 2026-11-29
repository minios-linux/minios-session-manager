"""Resolve live-media paths from the source tree selected by the initrd."""

import os
import subprocess


DATA_PATH_COMMAND = '/usr/bin/minios-data-path'
DATA_PATH_FILE = '/run/initramfs/minios-data-path'
INITRAMFS_MEMORY = '/run/initramfs/memory'
LEGACY_DATA_PATHS = (
    '/run/initramfs/memory/data/minios',
    '/lib/live/mount/medium/minios',
)


def _legacy_paths(subdirectory):
    return tuple(os.path.join(path, subdirectory) for path in LEGACY_DATA_PATHS)


def boot_source_paths(subdirectory):
    """Return candidates for a child of the boot tree, not of another install.

    MiniOS Tools owns the initrd record and legacy log validation. A malformed
    record or a detached source must not make us select a different tree.
    """
    try:
        query = subprocess.run([DATA_PATH_COMMAND], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=5,
                               env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin'})
    except FileNotFoundError:
        # The minimum supported Tools package predates this executable.
        # Both the current marker and the older log can identify a different
        # tree. Never guess when Tools is missing and any such record exists.
        runtime = os.path.dirname(DATA_PATH_FILE)
        for record in (DATA_PATH_FILE, os.path.join(runtime, 'var/log/from.log'),
                       os.path.join(runtime, 'log/from.log')):
            try:
                os.lstat(record)
            except FileNotFoundError:
                continue
            except OSError:
                return ()
            return ()
        return _legacy_paths(subdirectory)
    except (OSError, subprocess.SubprocessError):
        return ()
    if query.returncode == 1:
        return _legacy_paths(subdirectory)  # No authoritative runtime record.
    if query.returncode != 0:
        return ()

    prefix, newline, rest = query.stdout.partition(b'\n')
    if not newline or rest or any(character in prefix for character in (b'\r', b'\0')):
        return ()
    root = os.fsdecode(prefix)
    if (not root.startswith(INITRAMFS_MEMORY + '/') or
            root != os.path.normpath(root)):
        return ()

    path = os.path.join(root, subdirectory)
    # A bind mount at changes is legitimate (separate perch or RAM staging).
    # Symlinks, including symlinked parents, can redirect us to another tree.
    try:
        if os.path.isdir(path) and os.path.realpath(path) == path:
            return (path,)
    except OSError:
        pass
    return ()
