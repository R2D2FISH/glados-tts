"""Hear the whole student: stage-1 PhonemeNet durations and F0Net prosody voiced by a stage-2 decoder,
with nothing from the teacher (what the device runs; stage 2's own samples use teacher durations/F0).

    python -m tools.student.full_student work/student/stage2_384x16/latest.pt \
        --utts 163971ba8785_a100_p2,060f0ebf64a2_a100_p1

The stage-1 checkpoint is the one the decoder was trained with (its config's --stage1). F0Net's output
goes through decoder_f0e (hard voicing, interpolated pitch, +45 cents; 0 for a relabel decoder, which learned
F0Net's pitch) into the decoder, as at runtime. TuneNet (tune_net.py) then snaps the contour onto the A440 grid the
way the teacher does (blind, 2026-10-26: 8-0 over the hand corrector, 4-3-1 against the teacher's measured pitch);
it is on by default, --tune none turns it off. Writes <decoder dir>/samples/full_student/<utt>.wav
(24 kHz) and index.tsv (utt, preset, text).
"""
import argparse
import json
from pathlib import Path

import numpy as np
import torch
from scipy.io import wavfile

from tools.student import data as sdata
from tools.student.data import student_frames
from tools.student.k210_f0net import load as load_stage1
from tools.student.model import POS_CH, SpectralHead, make_decoder, decoder_f0e, position_channels, smooth_f0, style_channels
from tools.student.notes import TapHead, apply_taps, fuzzy_kf, interp_np, note_smooth
from tools.student.prosody_codes import segments
from tools.student.train_decoder import synth
from tools.student.tune_net import TuneNet
from tools.student import packed
from tools.paths import DATA, fix


def word_stretch(f0e, raw, tokens, frames, k):
    """Move each word's log-F0 so its level (median over its voiced frames) sits k times further from the sentence's
    mean word level; shapes inside words are kept. The L1-trained F0Net hedges the sentence pattern (word-level moves
    0.77 of the teacher's, correlation 0.86); x1.3 restores full-size moves at the same correlation
    (eval_f0_words --stretch). A deterministic CPU post-process."""
    f0e = f0e.clone()
    lf = f0e[0, 0]
    v = (raw[0, 1] > 0).cpu().numpy()
    e = np.r_[0, np.cumsum(frames)]
    words = []
    for a, b, word in segments(np.asarray(tokens)):
        s, t = e[a], e[b]
        if word and v[s:t].sum() >= 3:
            words.append((s, t, float(lf[s:t][torch.from_numpy(v[s:t]).to(lf.device)].median())))
    if len(words) < 2:
        return f0e
    m = np.mean([w[2] for w in words])
    for s, t, lv in words:
        lf[s:t] += (k - 1) * (lv - m)
    return f0e


class Melody:
    """prosody_lm picks a 50-cent level per word from the text (and the student's own durations); the result goes to a
    level-conditioned F0Net (train_swapd --codes) as its code channels, the way it trained on the teacher's levels."""

    def __init__(self, lm_ckpt, codebook, device, temperature=0.0, dcode_temp=0.0, dcode=None, fine_temp=1.0,
                 joint_crf=None, calib=None):
        from tools.student.prosody_lm import ProsodyLM
        ck = torch.load(Path(lm_ckpt).expanduser(), map_location=device, weights_only=False)
        c = ck['config']
        self.lm = ProsodyLM(c['in_dim'], c['n_codes'], c['d'], c['layers'], c['hidden'], ar=not c['no_ar'],
                            prefill=not c.get('no_prefill', False), arch=c.get('arch', 'rwkv'),
                            delivery_dim=c.get('delivery_dim', 0), n_peak=c.get('n_peak', 0),
                            n_dcodes=c.get('n_dcodes', 0), dcode_hier=c.get('dcode_hier')).to(device).eval()
        self.lm.load_state_dict(ck['model'])
        self.crf = None
        if ck.get('crf'):
            from tools.student.prosody_lm import WordCRF
            self.crf = WordCRF(c['n_codes']).to(device); self.crf.load_state_dict(ck['crf'])
        self.cb, self.device, self.temperature = codebook, device, temperature
        # delivery codes: commit to one reading per line, the top mode (dcode_temp 0) or one sampled with a seed from
        # the text (deterministic); `dcode` forces a mode (listening tests)
        self.dcode_temp, self.dcode_force, self.last_dcode, self.fine_temp = dcode_temp, dcode, None, fine_temp
        # sampled lines (crf_sample.py): a CRF over the frozen model's log-probs, drawn jointly; calib = knobs on the
        # log-probs fit toward her lines ({'T_first', 'T_mid', 'T_last', 'tilt' per 100 c on the last word})
        self.joint, self.calib = None, calib
        if joint_crf:
            from tools.student.prosody_lm import WordCRF
            cc = torch.load(Path(joint_crf).expanduser(), map_location=device, weights_only=False)
            self.joint = WordCRF(c['n_codes'], emit_scale=True).to(device).eval(); self.joint.load_state_dict(cc['crf'])

    def _sampled(self, x, segs, tokens):
        """word codes drawn from the model's log-probs: calibrated if asked, jointly through the CRF if loaded"""
        from tools.student.prosody_codes import FIRST
        import torch.nn.functional as F_
        K = self.lm.n_codes
        lp = F_.log_softmax(self.lm(x, torch.full((1, len(segs)), K, dtype=torch.long, device=x.device), [len(segs)]), -1)[0]
        wi = [k for k, (_, _, w) in enumerate(segs) if w]
        out = np.zeros(len(segs), np.int64)
        if not wi:
            return out
        a = lp[wi]
        if self.calib:
            p = self.calib; t = torch.full((len(wi), 1), p['T_mid'], device=x.device); t[0] = p['T_first']; t[-1] = p['T_last']
            lev = torch.tensor([(k - FIRST) * self.cb['bin'] - self.cb['range'] if k >= FIRST else 0.0 for k in range(K)], device=x.device) / 100
            a = a / t; a[-1] = a[-1] + p['tilt'] * lev
        elif self.temperature > 0:
            a = a / self.temperature
        g = torch.Generator(device=x.device).manual_seed(int(np.asarray(tokens).sum() * 104729 + len(tokens) * 31 + 1))
        if self.joint is not None:
            c = self.joint.sample(self.joint.emit(a)[None], torch.ones(1, len(wi), dtype=torch.bool, device=x.device), g)[0]
        else:
            c = torch.multinomial(torch.softmax(a, -1), 1, generator=g)[:, 0]
        out[wi] = c.cpu().numpy()
        return out

    def __call__(self, tokens, frames, feats, s_frame):
        from tools.student.prosody_codes import FIRST
        from tools.student.train_swapd import CODE_GAIN
        segs = segments(np.asarray(tokens))
        e = np.r_[0, np.cumsum(frames)]
        rows = [torch.cat([feats[:, a:b].mean(1), s_frame, torch.tensor([np.log(max(e[b] - e[a], 1)) / 3, float(w)], device=feats.device)])
                for a, b, w in segs]
        x = torch.stack(rows)[None].float()
        dc = None
        if (self.joint is not None or self.calib) and not self.lm.n_dcodes:
            seg_codes = self._sampled(x, segs, tokens)
        elif self.crf is not None:       # joint Viterbi over the words
            y = torch.tensor([[0 if w else -100 for _, _, w in segs]], device=x.device)
            lo = self.lm(x, torch.full((1, len(segs)), self.lm.n_codes, dtype=torch.long, device=x.device), [len(segs)])
            E, _, wm, idx = self.crf.words(lo, y)
            pv = self.crf.viterbi(E, wm)[0, :len(idx[0])]
            seg_codes = np.zeros(len(segs), np.int64)
            seg_codes[idx[0].cpu().numpy()] = pv.cpu().numpy()
        else:
            if self.lm.n_dcodes:
                if self.dcode_force is not None:
                    dc = torch.tensor([self.dcode_force], device=x.device)
                    self.dcode_logits = None
                else:
                    g = torch.Generator(device=x.device).manual_seed(int(np.asarray(tokens).sum() * 7919 + len(tokens)))
                    dc = self.lm.pick_dcode(x, [len(segs)], self.dcode_temp, g, self.fine_temp)
                    self.dcode_logits = self.lm.last_dcode_logits.clone()     # from text alone, before any coded pass
                self.last_dcode = int(dc[0])
            gs = None
            if self.temperature > 0:   # sampled words, seeded from the text: each line always reads the same way
                gs = torch.Generator(device=x.device).manual_seed(int(np.asarray(tokens).sum() * 104729 + len(tokens) * 31 + 1))
            seg_codes = self.lm.decode(x, self.temperature, gs, [len(segs)], dcode=dc)[0].cpu().numpy()
        tc = np.zeros(len(tokens), np.int64)
        for (a, b, w), c in zip(segs, seg_codes):
            tc[a:b] = c if w else 0
        tp = None
        if self.lm.peak is not None:   # settle_peak codebook: the word's upper-note bin, one-hot after the level channels
            _, _, pk = self.lm(x, torch.full((1, len(segs)), self.lm.n_codes, dtype=torch.long, device=x.device), [len(segs)], return_peak=True,
                               dcode=dc if self.lm.n_dcodes else None)
            pk = pk[0].argmax(-1).cpu().numpy()
            tp = np.full(len(tokens), -1, np.int64)
            for (a, b, w), q in zip(segs, pk):
                if w and tc[a] >= FIRST:
                    tp[a:b] = q
        c = torch.from_numpy(np.repeat(tc, frames)).to(self.device)[None]
        word = (c >= FIRST).float()
        lvl = ((c - FIRST).float() * self.cb['bin'] - self.cb['range']) / 600 * word
        self.last = tc
        ch = torch.stack([lvl, word, (c == 0).float()], 1)
        if tp is not None:
            s_ = torch.from_numpy(np.repeat(tp, frames)).to(self.device)[None]
            oh = torch.nn.functional.one_hot(s_.clamp(min=0), self.cb['n_shapes']).float() * (s_ >= 0).float()[..., None]
            ch = torch.cat([ch, oh.transpose(1, 2)], 1)
        return CODE_GAIN * ch


@torch.no_grad()
def full_student(phon, f0net, sproj, dec, head, tokens, style, sr, hop, device, prep=True, cents=45.0, taps=None, pitch='hann',
                 stretch=1.0, melody=None, vthr=0.0, tune=None):
    """tokens (int ids), style (preset centre) -> waveform float [-1, 1], and the predicted durations"""
    tok = torch.as_tensor(tokens, dtype=torch.long, device=device)[None]
    st = torch.as_tensor(style, device=device)[None]
    s_phon, s_frame = sproj(st)
    films = sproj.films(st)
    feats, log_dur = phon(tok, torch.tensor([len(tokens)], device=device), s_phon, films.get('dur'))
    dur = torch.round(torch.exp(log_dur[0])).clamp(min=1).long().cpu().numpy()
    frames = torch.as_tensor(student_frames(dur, sr, hop), device=device)
    aligned = torch.repeat_interleave(feats[0], frames, dim=-1)[None]          # the decoder's input
    f0_in = torch.cat([aligned, style_channels(s_frame, aligned.shape[-1])], 1)
    if f0net.inp.in_channels == f0_in.shape[1] + POS_CH + getattr(f0net, 'code_dim', 0):
        f0_in = torch.cat([f0_in, position_channels(tok, frames[None], f0_in.shape[-1])], 1)
    if melody is not None:
        f0_in = torch.cat([f0_in, melody(tokens, frames.cpu().numpy(), feats[0], s_frame[0])], 1)
    raw, h = f0net(f0_in, films.get('f0'), hidden=True)
    off = cents if tune is None else 0.0       # TuneNet trained on cents-0 contours; an offset goes on after it
    f0e = decoder_f0e(raw, off, vthr) if prep else smooth_f0(raw)
    if taps is not None or pitch in ('adaptive', 'fkf'):      # replace the Hann on log-F0 (notes.py)
        r = raw[0].float().cpu().numpy()
        lf = torch.from_numpy(interp_np(r[0], r[1]) + off * np.log(2) / 1200).float().to(device)[None]
        f0e = f0e.clone()
        if taps is not None:
            f0e[0, 0] = apply_taps(lf, taps(h))[0]
        else:
            f0e[0, 0] = torch.from_numpy((note_smooth if pitch == 'adaptive' else fuzzy_kf)(lf[0].cpu().numpy())).to(device)
    if stretch != 1.0:
        f0e = word_stretch(f0e, raw, tokens, frames.cpu().numpy(), stretch)
    if tune is not None:                       # last, like the corrector in her real chain
        f0e = tune.tune(torch.repeat_interleave(tok[0], frames)[None], f0e.float())
        f0e[0, 0] += cents * np.log(2) / 1200
    T = aligned.shape[-1]
    y = synth(dec, head, aligned, f0e, hop, (T - 1) * hop, st)[0]
    return y.clamp(-1, 1).cpu().numpy(), dur


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('decoder', help='stage-2 latest.pt')
    ap.add_argument('--manifest', default='corpus_work/manifests/presets_eval.jsonl')
    ap.add_argument('--render', default='corpus_work/render')
    ap.add_argument('--utts', help='comma-separated utt ids (default: the first --n of the manifest)')
    ap.add_argument('--n', type=int, default=6)
    ap.add_argument('--out')
    ap.add_argument('--device', default='cuda')
    ap.add_argument('--stage1', help="stage-1-format checkpoint (default: the decoder config's)")
    ap.add_argument('--pitch', choices=['hann', 'adaptive', 'fkf'], default='hann', help='log-F0 smoothing without learned taps')
    ap.add_argument('--lm', help='prosody_lm checkpoint: word melody for a level-conditioned F0Net given as --stage1')
    ap.add_argument('--temperature', type=float, default=0.0, help='--lm decoding temperature (0 = greedy)')
    ap.add_argument('--stretch', type=float, default=1.0, help='word-level stretch around the sentence mean (word_stretch)')
    ap.add_argument('--vthr', type=float, default=0.0, help='voicing logit threshold (decoder_f0e)')
    ap.add_argument('--raw', action='store_true', help='F0Net straight into smooth_f0 (before decoder_f0e)')
    ap.add_argument('--cents', type=float, help='pitch offset (decoder_f0e); default 45 (the 384x16 decoder renders ~30-45 cents flat), 0 for a relabel (--f0e-from-feat) decoder')
    ap.add_argument('--tune', default=str(DATA / 'student/tune_net/best.pt'),
                    help="TuneNet checkpoint (A440 pitch corrector, applied last); 'none' to skip")
    args = ap.parse_args()
    device = torch.device(args.device)
    ck = torch.load(Path(args.decoder).expanduser(), map_location='cpu', weights_only=False)
    cfg = ck['config']
    melody = None
    if args.lm:                    # level-conditioned F0Net (--stage1) driven by a melody model
        from tools.student.eval_f0_words import load as load_coded
        phon, f0net, sproj, codebook, code_dim = load_coded(args.stage1, device)
        f0net.code_dim = code_dim
        melody = Melody(args.lm, codebook, device, args.temperature)
    else:
        _, phon, f0net, sproj = load_stage1(args.stage1 or cfg['stage1'])                       # sets the preset centroids
        phon, f0net, sproj = phon.to(device), f0net.to(device), sproj.to(device)
    s1 = torch.load(Path(fix(args.stage1 or cfg['stage1'])).expanduser(), map_location='cpu', weights_only=False)
    taps = None
    if s1.get('taps'):
        taps = TapHead(f0net.inp.out_channels, s1['taps']['proj.bias'].shape[0]).to(device).eval()
        taps.load_state_dict(s1['taps'])
        print('learned taps:', taps.k)
    dec = make_decoder(cfg).to(device)
    head = SpectralHead(ch=cfg['ch'], hn_sr=cfg['sr'] if cfg.get('hn') else 0, micro=bool(cfg.get('micro')) or bool(cfg.get('micro_gan')), micro_noise=cfg.get('micro_gan') or 0, up=cfg.get('head_up', 1)).to(device)
    dec.load_state_dict(ck['dec']); head.load_state_dict(ck['head'])
    dec.eval(); head.eval()
    if args.cents is None:
        args.cents = 0.0 if cfg.get('f0e_from_feat') else 45.0
    tune = None
    if args.tune != 'none':
        tune = TuneNet().to(device).eval()
        tune.load_state_dict(torch.load(Path(args.tune).expanduser(), map_location='cpu')['model'])
    out = Path(args.out).expanduser() if args.out else Path(args.decoder).expanduser().parent / 'samples' / 'full_student'
    out.mkdir(parents=True, exist_ok=True)
    rows = {json.loads(l)['utt']: json.loads(l) for l in open(args.manifest, encoding='utf-8')}
    utts = args.utts.split(',') if args.utts else list(rows)[:args.n]
    index = []
    for u in utts:
        r = rows[u]
        z = packed.load(Path(args.render) / 'feat' / f'{u}.npz')
        y, dur = full_student(phon, f0net, sproj, dec, head, z['tokens'].astype(np.int64), sdata.CENTROIDS[r['style']],
                              cfg['sr'], cfg['hop'], device, not args.raw, args.cents, taps, args.pitch,
                              args.stretch, melody, args.vthr, tune)
        wavfile.write(out / f'{u}.wav', cfg['sr'], (y * 32767).astype(np.int16))
        index.append(f"{u}\t{r['preset']}\t{r['text']}")
        print(f'{u}: {len(y) / cfg["sr"]:.2f} s ({int(dur.sum())} teacher duration frames)', flush=True)
    (out / 'index.tsv').write_text('\n'.join(index) + '\n', encoding='utf-8')
    print(f'{len(utts)} lines -> {out}')


if __name__ == '__main__':
    main()
