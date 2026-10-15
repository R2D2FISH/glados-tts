"""Run StyleTTS2's train_finetune.py with gradient checkpointing in the decoder.

    python -m tools.teacher.train_styletts2 --repo ../StyleTTS2 --config corpus/styletts2_ft/config.yml

Upstream fine-tuning (batch 2, max_len 300-400) needs more than a 3090's 24 GB:
the HiFi-GAN decoder runs at the audio rate and keeps every resblock activation
for the backward pass. Checkpointing those blocks trades ~25% more compute for
most of that memory. The upstream code is not modified; the patch is applied
here at runtime.
"""
import argparse
import os
import sys


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--repo', default='../StyleTTS2')
    ap.add_argument('--config', required=True)
    ap.add_argument('--no-checkpointing', action='store_true')
    args = ap.parse_args()

    config = os.path.abspath(args.config)
    # its own checkpoints are full pickles, which torch>=2.6 refuses by default
    os.environ.setdefault('TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD', '1')
    os.environ.setdefault('PYTORCH_CUDA_ALLOC_CONF', 'expandable_segments:True')
    os.chdir(args.repo)  # the config's Utils/ and Models/ paths are relative to the repo
    sys.path.insert(0, os.getcwd())

    import torch
    from torch.utils.checkpoint import checkpoint
    from Modules import hifigan

    if not args.no_checkpointing:
        forward = hifigan.AdaINResBlock1.forward

        def checkpointed(self, x, s):
            if torch.is_grad_enabled():
                return checkpoint(forward, self, x, s, use_reentrant=False)
            return forward(self, x, s)
        hifigan.AdaINResBlock1.forward = checkpointed

    import train_finetune

    # Resuming (load_only_params: false): the checkpoint stores the index of the epoch it
    # finished, and upstream restarts the loop at that index, redoing that epoch and
    # overwriting its checkpoint. Start at the next one instead.
    load = train_finetune.load_checkpoint

    def load_resume(model, optimizer, path, load_only_params=True, **kw):
        model, optimizer, epoch, iters = load(model, optimizer, path, load_only_params=load_only_params, **kw)
        if not load_only_params:
            epoch += 1
            print(f'Resuming at epoch {epoch + 1}')
        return model, optimizer, epoch, iters
    train_finetune.load_checkpoint = load_resume

    train_finetune.main(['--config_path', config])


if __name__ == '__main__':
    main()
