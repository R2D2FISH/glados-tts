"""StyleTTS2 as a corpus teacher (https://github.com/yl4579/StyleTTS2, MIT code).

    python -m tools.corpus.generate --teacher tools.corpus.styletts2_teacher:StyleTTS2Teacher \\
        --teacher-arg repo=../StyleTTS2 --teacher-arg ref=../ForwardTacotron/datasets/GLaDOS/wavs

Run it in an environment with StyleTTS2's requirements (see its requirements.txt).
The pretrained checkpoints carry a usage condition: if a cloned voice is made
public without the speaker's permission, it must be announced as synthesized.

Phonemes: StyleTTS2 (and its PL-BERT) were trained on espeak-ng IPA with stress
marks. `phonemes` from tools.corpus.frontend (alphabet 'espeak', the default) are
used as given, since they already carry the Hawaiian G2P, the pronunciation
overrides and the nav-aware normalizer. Anything else (empty, or DeepPhonemizer
IPA, which never has stress marks) is ignored and the raw text goes to espeak.

Style: `ref` is a wav, or a folder of wavs whose style vectors are averaged
(the average of many real lines is a steadier GLaDOS than any single clip).
`alpha`/`beta` mix the diffusion-sampled style with that reference: 0 = all
reference, 1 = all sampled (the demo's defaults are 0.3/0.7).
"""
import glob
import os
import random
import sys

import numpy as np

SR = 24000


class StyleTTS2Teacher:
    sample_rate = SR

    def __init__(self, repo='../StyleTTS2', config='Models/LibriTTS/config.yml',
                 checkpoint='Models/LibriTTS/epochs_2nd_00020.pth', ref=None, max_refs=200,
                 alpha=0.3, beta=0.7, diffusion_steps=5, embedding_scale=1.0, seed=0,
                 device='cuda', **_):
        import torch
        import yaml
        self.torch = torch
        self.device = device
        self.length_scale = 1.0  # >1 speaks slower (scales the predicted durations)
        self.alpha, self.beta = float(alpha), float(beta)
        self.diffusion_steps, self.embedding_scale = int(diffusion_steps), float(embedding_scale)
        self.rng = torch.Generator(device='cpu').manual_seed(int(seed))

        repo = os.path.abspath(repo)
        sys.path.insert(0, repo)
        before = dict(sys.modules)
        # ...and ours, if already imported, would shadow its own while it loads
        for name in [n for n in sys.modules if n.split('.')[0] in ('utils', 'models', 'text_utils')]:
            del sys.modules[name]
        cwd = os.getcwd()
        os.chdir(repo)  # the config's ASR/F0/PLBERT paths are relative to the repo
        load = torch.load  # its own checkpoints are full pickles, which torch>=2.6 refuses by default
        torch.load = lambda *a, **k: load(*a, **{'weights_only': False, **k})
        try:
            from models import build_model, load_ASR_models, load_F0_models
            from utils import recursive_munch
            from text_utils import TextCleaner
            from Utils.PLBERT.util import load_plbert
            from Modules.diffusion.sampler import DiffusionSampler, ADPM2Sampler, KarrasSchedule
            cfg = yaml.safe_load(open(config))
            aligner = load_ASR_models(cfg['ASR_path'], cfg['ASR_config'])
            pitch = load_F0_models(cfg['F0_path'])
            plbert = load_plbert(cfg['PLBERT_dir'])
            self.params = recursive_munch(cfg['model_params'])
            self.model = build_model(self.params, aligner, pitch, plbert)
            state = torch.load(checkpoint, map_location='cpu')['net']
        finally:
            torch.load = load
            os.chdir(cwd)
            # its top-level `utils`/`models` would shadow ours (utils.text etc.) for the rest of the process
            sys.path.remove(repo)
            for name in [n for n in sys.modules if n.split('.')[0] in ('utils', 'models', 'text_utils')]:
                if name in before:
                    sys.modules[name] = before[name]
                else:
                    del sys.modules[name]
        for k, m in self.model.items():
            if k in state:
                sd = {(n[7:] if n.startswith('module.') else n): v for n, v in state[k].items()}
                m.load_state_dict(sd, strict=False)
            m.eval().to(device)
        self.sampler = DiffusionSampler(self.model.diffusion.diffusion, sampler=ADPM2Sampler(),
                                        sigma_schedule=KarrasSchedule(sigma_min=0.0001, sigma_max=3.0, rho=9.0),
                                        clamp=False)
        self.cleaner = TextCleaner()

        import phonemizer
        self.espeak = phonemizer.backend.EspeakBackend(language='en-us', preserve_punctuation=True,
                                                       with_stress=True)
        self.ref_s = self.style_from(ref, int(max_refs)) if ref else None

    # --- style
    def _mel(self, wave):
        import torchaudio
        torch = self.torch
        if not hasattr(self, '_to_mel'):
            self._to_mel = torchaudio.transforms.MelSpectrogram(n_mels=80, n_fft=2048, win_length=1200,
                                                                hop_length=300)
        mel = self._to_mel(torch.from_numpy(wave).float())
        return ((torch.log(1e-5 + mel.unsqueeze(0)) + 4) / 4).to(self.device)

    def style_from(self, ref, max_refs=200):
        """Style vector (1, 256) of a wav, or the mean over a folder of wavs."""
        import librosa
        paths = sorted(glob.glob(os.path.join(ref, '*.wav'))) if os.path.isdir(ref) else [ref]
        if len(paths) > max_refs:
            paths = random.Random(0).sample(paths, max_refs)
        styles = []
        with self.torch.no_grad():
            for p in paths:
                a, _ = librosa.load(p, sr=SR)
                a, _ = librosa.effects.trim(a, top_db=30)
                if len(a) < SR:  # the style encoder needs ~1 s, and short clips give noisy styles
                    continue
                mel = self._mel(a).unsqueeze(1)
                styles.append(self.torch.cat([self.model.style_encoder(mel), self.model.predictor_encoder(mel)], 1))
        if not styles:
            raise ValueError(f'no usable reference audio in {ref}')
        return self.torch.cat(styles).mean(0, keepdim=True)

    # --- text
    def _phonemize(self, text, phonemes):
        from nltk.tokenize import word_tokenize
        if phonemes and ('ˈ' in phonemes or 'ˌ' in phonemes):
            return phonemes                # espeak-style, already tokenized by the frontend
        ps = self.espeak.phonemize([text.strip()])[0]
        return ' '.join(word_tokenize(ps))

    # --- synthesis
    def synthesize(self, text, phonemes='', ref_s=None, features=False, token_scale=None, override=None, prosody_only=False):
        """Audio at 24 kHz. features=True also returns a dict with the token ids, the
        predicted frames per token (`dur`, frames of 600 samples = 25 ms), and the
        predicted F0 and energy curves (`f0`, `energy`, one value per 300 samples, two
        per duration frame), free targets for
        students with explicit duration/pitch. token_scale: optional per-character
        duration multipliers over the phoneme string (len(phonemes) floats), e.g. to
        slow just the Hawaiian names. prosody_only: skip the acoustic text encoder and the decoder (audio is None);
        the features are unchanged (distilling the teacher's prosody onto more text, tools/corpus/distill_manifest.py)."""
        torch = self.torch
        ref_s = self.ref_s if ref_s is None else ref_s
        if ref_s is None:
            raise ValueError('no reference style: pass ref=... or ref_s')
        tokens = [0] + self.cleaner(self._phonemize(text, phonemes))
        tokens = torch.LongTensor(tokens).to(self.device).unsqueeze(0)
        m = self.model
        with torch.no_grad():
            lengths = torch.LongTensor([tokens.shape[-1]]).to(self.device)
            mask = torch.arange(lengths.max(), device=self.device).unsqueeze(0) + 1 > lengths.unsqueeze(1)
            t_en = None if prosody_only else m.text_encoder(tokens, lengths, mask)
            bert = m.bert(tokens, attention_mask=(~mask).int())
            d_en = m.bert_encoder(bert).transpose(-1, -2)
            noise = torch.randn((1, 1, 256), generator=self.rng).to(self.device)
            s_pred = self.sampler(noise=noise, embedding=bert, embedding_scale=self.embedding_scale,
                                  features=ref_s, num_steps=self.diffusion_steps).squeeze(1)
            ref = self.alpha * s_pred[:, :128] + (1 - self.alpha) * ref_s[:, :128]
            s = self.beta * s_pred[:, 128:] + (1 - self.beta) * ref_s[:, 128:]

            d = m.predictor.text_encoder(d_en, s, lengths, mask)
            x, _ = m.predictor.lstm(d)
            dur = torch.sigmoid(m.predictor.duration_proj(x)).sum(-1).squeeze() * self.length_scale
            if token_scale is not None:
                # token 0 is the start pad; tokens 1.. are the phoneme characters
                scale = torch.ones_like(dur)
                ts = torch.as_tensor(np.asarray(token_scale, np.float32), device=dur.device)
                scale[1:1 + len(ts)] = ts[:len(scale) - 1]
                dur = dur * scale
            dur = torch.round(dur).clamp(min=1).long()
            if override is not None and override.get('dur') is not None:
                # a student's durations (teacher frames per token), to hear its prosody in this voice
                dur = torch.as_tensor(np.asarray(override['dur']), device=self.device).long().clamp(min=1)
            aln = torch.repeat_interleave(torch.eye(len(dur), device=self.device), dur, dim=1).unsqueeze(0)

            en = d.transpose(-1, -2) @ aln
            asr = None if prosody_only else t_en @ aln
            if self.params.decoder.type == 'hifigan':
                en = torch.cat([en[:, :, :1], en[:, :, :-1]], 2)
                if asr is not None:
                    asr = torch.cat([asr[:, :, :1], asr[:, :, :-1]], 2)
            f0, n = m.predictor.F0Ntrain(en, s)
            if override is not None and override.get('f0') is not None:
                L = f0.shape[-1]
                f0 = torch.as_tensor(np.asarray(override['f0'], np.float32)[:L], device=self.device)[None]
                n = torch.as_tensor(np.asarray(override['energy'], np.float32)[:L], device=self.device)[None]
            out = None if prosody_only else m.decoder(asr, f0, n, ref.squeeze().unsqueeze(0))
        audio = None if prosody_only else out.squeeze().float().cpu().numpy()[:-50]  # the model leaves a click in the last samples
        if not features:
            return audio
        return audio, {'tokens': tokens.squeeze(0).cpu().numpy().astype(np.int16),
                       'dur': dur.reshape(-1).cpu().numpy().astype(np.int16),
                       'f0': f0.squeeze(0).float().cpu().numpy(), 'energy': n.squeeze(0).float().cpu().numpy(),
                       # the style actually used: acoustic (decoder) and prosodic (predictor) halves
                       'style_ref': ref.squeeze(0).float().cpu().numpy(), 'style_s': s.squeeze(0).float().cpu().numpy()}
