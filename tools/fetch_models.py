"""Download the PyTorch checkpoints the training and corpus tools use into models/, from this repository's GitHub
Releases (they are not in git: the runtime voice, voice/glados.bin, is all that running the TTS needs).

    python -m tools.fetch_models            # everything listed below that is missing or wrong
    python -m tools.fetch_models --list

The legacy set is the 2023 model (tag v1): the phonemizer that the corpus frontend uses, the ForwardTacotron and
vocoders that the corpus's legacy teacher uses, and the speaker embeddings. Each file is checked against its SHA-256.
"""
import argparse
import hashlib
import sys
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
URL = 'https://github.com/R2D2FISH/glados-tts/releases/download/{tag}/{asset}'

# path under the repo: (release tag, asset name, sha256, size)
MODELS = {
    'models/en_us_cmudict_ipa_forward.pt': ('models-v1', 'en_us_cmudict_ipa_forward.pt',
                                            'cadce3d77597b55e772799cb46994ab29a460f1a62a87207b52f3cdb29894e02', 65637046),
    'models/glados-new.pt': ('models-v1', 'glados-new.pt',
                             'e75a18e03517bd204130dfa7bd37e200be342219af1e1b537aa818401c041ed4', 116160936),
    'models/glados.pt': ('models-v1', 'glados.pt',
                         'e857f8eec966d76219c9bb49bd271b91ab9f115c7a033cb32082743ec9e0b97c', 75644711),
    'models/vocoder-cpu-hq.pt': ('models-v1', 'vocoder-cpu-hq.pt',
                                 '68145c03288fe13f634d24d2f47238c39462cb10acb0b2ceaaa64317d74e392e', 55758413),
    'models/vocoder-cpu-lq.pt': ('models-v1', 'vocoder-cpu-lq.pt',
                                 '97b0c527cfd3485359afda80b6ca1b3cf22343b4e289deccbe98bcb8e438bd71', 5867188),
    'models/vocoder-gpu.pt': ('models-v1', 'vocoder-gpu.pt',
                              '16aedb72be562822126bf155b43612ceb2836dd5e8ed5b241617aa322f30c4ce', 55753209),
    'models/emb/glados_p1.pt': ('models-v1', 'emb-glados_p1.pt',
                                'de04091401bd98a69c45dadcaddda515232edf341ef39b9892e12bbad0e5be00', 1777),
    'models/emb/glados_p2.pt': ('models-v1', 'emb-glados_p2.pt',
                                'ec519ed9ae6612dd6606d59f856d0c471b034752df770365fa0c0e50e1f05fb1', 1777),
}


def sha256(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--list', action='store_true', help='show the files and whether they are present')
    a = ap.parse_args()
    bad = 0
    for rel, (tag, asset, digest, size) in MODELS.items():
        p = REPO / rel
        ok = p.exists() and p.stat().st_size == size and sha256(p) == digest
        if a.list:
            print(f'{"ok     " if ok else "missing"} {size / 1e6:8.1f} MB  {rel}')
            continue
        if ok:
            continue
        url = URL.format(tag=tag, asset=asset)
        print(f'{rel} <- {url}')
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + '.part')
        urllib.request.urlretrieve(url, tmp)
        if sha256(tmp) != digest:
            tmp.unlink()
            print(f'  checksum mismatch: {rel} not saved', file=sys.stderr)
            bad += 1
            continue
        tmp.replace(p)
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
