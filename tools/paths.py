"""Where the data lives: normally the ZFS pool (~/hdd); the SSD copy (~/hdd-backup) while the pool is degraded
(2026-10, one dead mirror disk). GLADOS_DATA overrides the root and GLADOS_CACHE the regenerable audio caches.
Old ~/hdd paths baked into checkpoint configs go through fix()."""
import os
from pathlib import Path

DATA = Path(os.environ.get('GLADOS_DATA', '~/hdd-backup/machine-learning/tts')).expanduser()
CACHE = Path(os.environ.get('GLADOS_CACHE', '/dev/shm/glados-cache')).expanduser()
_HDD = str(Path('~/hdd/machine-learning/tts').expanduser())


def fix(p):
    """An ~/hdd/machine-learning/tts path (as stored in configs) moved under DATA; anything else unchanged."""
    if p is None:
        return None
    s = str(Path(p).expanduser())
    return str(DATA) + s[len(_HDD):] if s == _HDD or s.startswith(_HDD + '/') else str(p)
