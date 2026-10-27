"""Hear a stage-1 student: its durations, F0 and energy voiced by the teacher's decoder.

    python -m tools.student.preview ~/hdd/machine-learning/tts/student/stage1_presets/best.pt \
        --manifest corpus_work/manifests/presets_eval.jsonl --per-preset 2

Writes <ckpt dir>/samples/<preset>_<utt>_{teacher,student}.wav: the teacher's own render
(the target) next to the same line with the student's prosody (free-running: the
student's durations drive its own F0Net). Uses the preset centre as the style input.
"""
import argparse
import json
from pathlib import Path

import numpy as np
import torch

from tools.student.data import TEACHER_F0_HOP, TEACHER_SR, student_frames, use_preset_centroids
from tools.student import data as sdata
from tools.student.model import POS_CH, STYLE_CH, position_channels, F0Net, PhonemeNet, StyleProj, smooth_f0, style_channels
from tools.student import packed

PRESETS = {0: 'sarcasm', 2: 'announcer', 1: 'deadpan', 4: 'taunt', 5: 'rant'}   # cluster -> name


def student_prosody(phon, f0net, sproj, tokens, style, stats, sr, hop, device):
    tok = torch.as_tensor(tokens, dtype=torch.long, device=device)[None]
    st = torch.as_tensor(style, device=device)[None]
    s_phon, s_frame = sproj(st)
    films = sproj.films(st)
    feats, log_dur = phon(tok, torch.tensor([len(tokens)], device=device), s_phon, films.get('dur'))
    dur = torch.round(torch.exp(log_dur[0])).clamp(min=1).long().cpu().numpy()
    frames = torch.as_tensor(student_frames(dur, sr, hop), device=device)
    aligned = torch.repeat_interleave(feats[0], frames, dim=-1)[None]
    aligned = torch.cat([aligned, style_channels(s_frame, aligned.shape[-1])], 1)
    if f0net.inp.in_channels == aligned.shape[1] + POS_CH:
        aligned = torch.cat([aligned, position_channels(tok, frames[None], aligned.shape[-1])], 1)
    out = smooth_f0(f0net(aligned, films.get('f0')))[0].cpu().numpy()
    # student frames -> teacher F0 frames (two per duration frame)
    T = 2 * int(dur.sum())
    src = (np.arange(out.shape[1]) + 0.5) * hop / sr
    dst = (np.arange(T) + 0.5) * TEACHER_F0_HOP / TEACHER_SR
    lf0, v, en = (np.interp(dst, src, out[c]) for c in range(3))
    f0 = np.where(v > 0, np.exp(lf0), 0.0)
    return {'dur': dur, 'f0': f0, 'energy': en * stats['e_std'] + stats['e_mean']}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('ckpt')
    ap.add_argument('--manifest', default='corpus_work/manifests/presets_eval.jsonl')
    ap.add_argument('--render', default='corpus_work/render')
    ap.add_argument('--per-preset', type=int, default=2)
    ap.add_argument('--out')
    ap.add_argument('--device', default='cuda')
    args = ap.parse_args()
    from scipy.io.wavfile import write as write_wav
    from tools.corpus.styletts2_teacher import StyleTTS2Teacher

    ck = torch.load(Path(args.ckpt).expanduser(), map_location='cpu', weights_only=False)
    cfg = ck['config']
    use_preset_centroids(cfg['preset_centroids'])
    cents = sdata.CENTROIDS
    device = torch.device(args.device)
    phon = PhonemeNet(noise_dim=cfg.get('noise', 0)).to(device)
    f0net = F0Net(block=cfg['block'], style_ch=STYLE_CH, pos_ch=POS_CH if cfg.get('pos') else 0).to(device)
    film = dict(film_f0=(len(f0net.blocks), f0net.inp.out_channels), film_dur=(len(phon.dur), phon.dur_in.out_channels)) if cfg.get('film') else {}
    sproj = StyleProj(**film).to(device)
    phon.load_state_dict(ck['phoneme']); f0net.load_state_dict(ck['f0']); sproj.load_state_dict(ck['style_proj'])
    for m in (phon, f0net, sproj):
        m.eval()
    teacher = StyleTTS2Teacher(repo='../StyleTTS2', config='Models/GLaDOS/config.yml',
                               checkpoint='Models/GLaDOS/epoch_2nd_00079.pth', ref=str(Path('corpus/refs_p2').resolve()),
                               alpha=0.0, beta=0.7, seed=0, device=args.device)
    out = Path(args.out).expanduser() if args.out else Path(args.ckpt).expanduser().parent / 'samples'
    out.mkdir(parents=True, exist_ok=True)
    render = Path(args.render)

    rows = [json.loads(l) for l in open(args.manifest, encoding='utf-8')]
    count, index = {}, []
    for r in rows:
        if count.get(r['style'], 0) >= args.per_preset or not packed.exists(render / 'feat' / f"{r['utt']}.npz"):
            continue
        count[r['style']] = count.get(r['style'], 0) + 1
        z = packed.load(render / 'feat' / f"{r['utt']}.npz")
        style = cents[r['style']]
        with torch.no_grad():
            pro = student_prosody(phon, f0net, sproj, z['tokens'].astype(np.int64), style, cfg['stats'],
                                  cfg['sr'], cfg['hop'], device)
        teacher.rng.manual_seed(int(r.get('noise_seed') or 0))
        ref_s = torch.as_tensor(style, dtype=torch.float32, device=teacher.device)[None]
        audio = teacher.synthesize(r['text'], r['phonemes'], ref_s=ref_s, override=pro)
        name = f"{PRESETS.get(r['style'], r['style'])}_{r['utt']}"
        write_wav(out / f'{name}_student.wav', teacher.sample_rate, (np.clip(audio, -1, 1) * 32767).astype(np.int16))
        (out / f'{name}_teacher.wav').write_bytes(packed.wav_bytes(render / 'wav' / f"{r['utt']}.wav"))
        index.append(f"{name}\t{r['spoken']}")
    (out / 'index.tsv').write_text('\n'.join(index) + '\n', encoding='utf-8')
    print(f'{len(index)} lines -> {out}')


if __name__ == '__main__':
    main()
