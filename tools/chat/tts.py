"""The student voice as a sentence sink: text -> phonemes (corpus front end, espeak) -> StyleTTS2 token ids -> the
full student (delivery-code melody, F0Net, decoder) -> 24 kHz audio, synthesized on a worker thread and played in
order, one whole sentence at a time (the delivery code commits per sentence).

Playback: raw s16le to `pw-play` / `paplay` if one is installed; `wav_dir` also writes each sentence. `flush()`
drops queued sentences and stops playback (barge-in).
"""
import queue
import shutil
import subprocess
import threading
from pathlib import Path

import numpy as np
import torch

S = Path('~/hdd/machine-learning/tts/student').expanduser()
SR = 24000
# StyleTTS2 text_utils.symbols (index = token id; the pad '$' is 0; a repeated symbol keeps its last index, as there)
_SYMBOLS = (['$'] + list(';:,.!?¡¿—…"«»“” ') + list('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz')
            + list("ɑɐɒæɓʙβɔɕçɗɖðʤəɘɚɛɜɝɞɟʄɡɠɢʛɦɧħɥʜɨɪʝɭɬɫɮʟɱɯɰŋɳɲɴøɵɸθœɶʘɹɺɾɻʀʁɽʂʃʈʧʉʊʋⱱʌɣɤʍχʎʏʑʐʒʔʡʕʢǀǁǂǃ"
                   "ˈˌːˑʼʴʰʱʲʷˠˤ˞↓↑→↗↘'̩'ᵻ"))
TOKEN = {c: i for i, c in enumerate(_SYMBOLS)}
PRESETS = {'sarcasm': 0, 'announcer': 1, 'deadpan': 2, 'taunt': 3, 'rant': 4}


class StudentVoice:
    def __init__(self, preset='announcer', decoder=S / 'stage2_384x16_ft_energy/merged_g20k_d30k.pt',
                 f0net=S / 'stage3_snap_oracle/epoch_04.pt', lm=S / 'prosody_lm_snap_dcode_h8x4/best.pt',
                 cents=45.0, device='cpu', threads=4):
        import tools.student.data as sdata
        from tools.corpus.frontend import Frontend
        from tools.corpus.preset_manifest import CLUSTER, PRESETS as PRESET_NAMES
        from tools.student import full_student as fs
        from tools.student.eval_f0_words import load as load_coded
        from tools.student.model import DecoderNet, SpectralHead
        torch.set_num_threads(threads)
        self.dev = torch.device(device)
        ck = torch.load(Path(decoder).expanduser(), map_location='cpu', weights_only=False)
        cfg = ck['config']
        self.dec = DecoderNet(ch=cfg['ch'], blocks=cfg['blocks'], film=cfg.get('dec_film', 0)).to(self.dev).eval()
        self.head = SpectralHead(ch=cfg['ch'], hn_sr=cfg['sr'] if cfg.get('hn') else 0, micro=bool(cfg.get('micro')) or bool(cfg.get('micro_gan')), micro_noise=cfg.get('micro_gan') or 0).to(self.dev).eval()
        self.dec.load_state_dict(ck['dec']); self.head.load_state_dict(ck['head'])
        self.phon, self.f0net, self.sproj, cb, cd = load_coded(Path(f0net).expanduser(), self.dev)
        self.f0net.code_dim = cd
        self.melody = fs.Melody(Path(lm).expanduser(), cb, self.dev, fine_temp=1.0)
        self.fs, self.fe = fs, Frontend(alphabet='espeak')
        self.style = sdata.CENTROIDS[CLUSTER[PRESET_NAMES[PRESETS[preset]]]]
        self.cents = 0.0 if cfg.get('f0e_from_feat') else cents      # runtime-input decoders need no offset

    def tokens(self, text):
        ph = self.fe(text)
        return np.array([0] + [TOKEN[c] for c in ph if c in TOKEN], np.int64)

    @torch.no_grad()
    def __call__(self, text):
        tok = self.tokens(text)
        if len(tok) < 3:
            return np.zeros(0, np.float32)
        y, _ = self.fs.full_student(self.phon, self.f0net, self.sproj, self.dec, self.head, tok, self.style, SR, 256,
                                    self.dev, cents=self.cents, melody=self.melody)
        return y.astype(np.float32)


class Speaker:
    """sentence queue -> synthesis thread -> playback, in order"""

    def __init__(self, voice, wav_dir=None, play=True):
        self.voice, self.wav_dir = voice, Path(wav_dir).expanduser() if wav_dir else None
        if self.wav_dir:
            self.wav_dir.mkdir(parents=True, exist_ok=True)
        self.player = next((p for p in ('pw-play', 'paplay') if shutil.which(p)), None) if play else None
        self.q, self.n, self.proc = queue.Queue(), 0, None
        self.gen = 0                                   # bumped by flush(): stale sentences are skipped
        self.pending_words = 0                         # queued text not yet synthesized
        self.play_until = 0.0                          # wall-clock time the audio already handed out ends
        threading.Thread(target=self._run, daemon=True).start()

    def say(self, sentence):
        self.pending_words += len(sentence.split())
        self.q.put((self.gen, sentence))

    def backlog(self):
        """seconds of speech still ahead of the listener: audio playing or queued, plus text not yet synthesized
        (at ~2.6 words/s, GLaDOS's measured-by-ear pace; a rough figure is enough for a budget)"""
        import time
        return max(0.0, self.play_until - time.time()) + self.pending_words / 2.6

    def flush(self):
        self.gen += 1
        self.pending_words, self.play_until = 0, 0.0
        if self.proc and self.proc.poll() is None:
            self.proc.kill()

    def wait(self):
        self.q.join()

    def _run(self):
        from scipy.io import wavfile
        while True:
            g, s = self.q.get()
            try:
                if g != self.gen:
                    continue
                y = self.voice(s)
                import time
                self.pending_words = max(0, self.pending_words - len(s.split()))
                self.play_until = max(self.play_until, time.time()) + len(y) / SR
                if g != self.gen or not len(y):
                    continue
                pcm = (np.clip(y, -1, 1) * 32767).astype(np.int16)
                if self.wav_dir:
                    self.n += 1
                    wavfile.write(self.wav_dir / f'{self.n:03d}.wav', SR, pcm)
                if self.player:
                    args = ([self.player, '--rate', str(SR), '--channels', '1', '--format', 's16', '-']
                            if self.player == 'pw-play' else [self.player, '--raw', f'--rate={SR}', '--channels=1', '--format=s16le'])
                    self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
                    self.proc.communicate(pcm.tobytes())
            finally:
                self.q.task_done()
