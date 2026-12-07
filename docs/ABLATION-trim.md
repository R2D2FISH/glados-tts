# Trimming ablation (tech report section)

Guided by sanoTTS (arXiv 2608.21378: decoder capacity sets the quality tier; duration 36K). Base: K210 student, QAT
RepDW 384x16 decoder (`stage2_384x16_hn_relabel_h128_qat/step_010000`, frozen for every row), gru32 TuneGRU.
Harmonic/valley = `student/arm_env/harm_valley.py`, harmonics 1-4, 40 val lines, teacher-input renders (full head 25.0 dB).
Blind A/Bs: 8 fresh full-student lines; keys next to each run.
**Listening conditions matter:** rounds 1-3 (2026-10-29/30) were heard on a phone speaker while short of sleep, so
"imperceptible / same" there is provisional. Re-run rounds 2-3 on IEMs, rested, before the report quotes them.

| Cut | Params | int8 bytes | Metric | Blind A/B | Board |
|---|---|---|---|---|---|
| Spectral head 384->1028 (base) | 397,316 | ~409 KB | H/V 25.0 dB; val mel 1.531 | - | head 40% RT @390 MHz |
| Head rank 128, fit only (activation-aware SVD) | 183,300 | ~185 KB | val mel 1.539 | - | - |
| Head rank 128, +2.5k head-only GAN steps | 183,300 | ~185 KB | H/V 24.9 (10k steps: 24.4, drift) | imperceptible (user 2026-10-29) | not ported |
| Head rank 96, +2.5k | 138,116 | ~139 KB | H/V 24.8 (k5 -1 dB) | imperceptible (user 2026-10-29) -> adopted | - |
| Head rank 64, +2.5k | 92,932 | ~94 KB | H/V 24.5; val mel 1.578 (others ~1.55) | 8/8 same (user 2026-10-30) | - |
| Duration branch 128 wide (base) | 173,057 | ~173 KB | - | - | - |
| Duration branch 48 wide, distilled (20k) | 30,337 + FiLM (per preset) | ~31 KB | 83% exact frames, 0.18 frame mean abs, line length 0.25% | imperceptible (user 2026-10-29) -> adopted | - |
| PhonemeNet encoder 6 ConvBlocks + BiLSTM (base) | 922,752 | ~923 KB | - | - | - |
| PhonemeNet encoder 3 ConvBlocks, distilled (30k, warm start) | 589,824 | ~590 KB | feature nRMSE 0.138 val (train ~0.11); dur via w48: 77% exact, 0.26 frames | 8/8 same (user 2026-10-30) | - |
| PhonemeNet encoder 3 blocks + F0Net-output (pitch) loss, 15k from the 3-block | 589,824 | ~590 KB | pitch through F0Net 3.31 c (feature-only 6.46 c); feature nRMSE 0.177; dur 73% exact | not yet heard | - |

Runs: `student/stage2_384x16_hn_relabel_h128_qat_r128` (step_002500.pt), `..._r96` (step_002500.pt), `student/dur_distill_w48`, `student/phon_distill_b3`, `student/phon_distill_b3_f0` (--f0-w 1). Round 3 A/B key: `phon_distill_b3/ab3_key.json`.
Code: `SpectralHead(rank=)` + `init_lowrank`, `train_decoder --head-rank --freeze-dec`, `tools/student/dur_distill.py`.
