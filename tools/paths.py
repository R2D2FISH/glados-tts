"""Where the training data and checkpoints live: GLADOS_DATA (default ./work, the gitignored workspace; the corpus,
caches and every run directory go under it), and GLADOS_CACHE for the regenerable audio caches.

Checkpoints from the original runs (the released ones included) store absolute paths from the machine they were
trained on (~/hdd/machine-learning/tts/..., or ~/hdd-backup/... while that pool was degraded); fix() maps those onto
GLADOS_DATA so the configs resolve here."""
import os
from pathlib import Path

DATA = Path(os.environ.get('GLADOS_DATA', 'work')).expanduser()
CACHE = Path(os.environ.get('GLADOS_CACHE', '/dev/shm/glados-cache')).expanduser()
_LEGACY = ('/hdd/machine-learning/tts', '/hdd-backup/machine-learning/tts')


def fix(p):
    """A path as stored in a checkpoint config, moved under DATA if it was under an original data root."""
    if p is None:
        return None
    s = str(p).replace('\\', '/')
    for root in _LEGACY:
        k = s.find(root)
        if k >= 0 and (s.startswith('~') or s.startswith('/home/')):
            rest = s[k + len(root):].lstrip('/')
            return str(DATA / rest) if rest else str(DATA)
    return str(p)
