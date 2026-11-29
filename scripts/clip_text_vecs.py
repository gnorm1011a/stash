"""Encode CLIP_LABELS text prompts -> BulkTagger/clip_text.json (run once, rerun when labels change)."""
import sys, json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from serve_suite import CLIP_LABELS, CTEXT_PATH

import torch, open_clip
model, _, _ = open_clip.create_model_and_transforms('ViT-B-32', pretrained='laion2b_s34b_b79k')
model.eval()
try:
    import torch_directml
    if torch_directml.is_available():
        model = model.to(torch_directml.device())
        print('using DirectML GPU')
except Exception:
    pass
tok = open_clip.get_tokenizer('ViT-B-32')
dev = next(model.parameters()).device
prompts = [p for _, _, p in CLIP_LABELS]
with torch.no_grad():
    t = model.encode_text(tok(prompts).to(dev))
    t = t / t.norm(dim=-1, keepdim=True)
out = {}
for (cat, tag, prompt), v in zip(CLIP_LABELS, t.cpu().tolist()):
    out[tag] = {'cat': cat, 'prompt': prompt, 'vec': v}
json.dump(out, open(CTEXT_PATH, 'w', encoding='utf-8'))
print('wrote', CTEXT_PATH, len(out), 'labels')
