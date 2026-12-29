"""Load and sample the locally trained MNTN scratch Transformer."""
from pathlib import Path
import re

import torch

from .model import MNTNLanguageModel, ModelConfig
from .tokenizer import ByteTokenizer

DEFAULT_CHECKPOINT = Path(__file__).parent / "checkpoints" / "mntn-small.pt"
_MODEL = None
_TOKENIZER = None
_DEVICE = None


def load_model(checkpoint_path=None):
    global _MODEL, _TOKENIZER, _DEVICE
    path = Path(checkpoint_path) if checkpoint_path else DEFAULT_CHECKPOINT
    if not path.is_file():
        return None
    if _MODEL is not None:
        return _MODEL, _TOKENIZER, _DEVICE
    _DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
    payload = torch.load(path, map_location=_DEVICE, weights_only=False)
    config = ModelConfig(**payload["config"])
    model = MNTNLanguageModel(config).to(_DEVICE)
    model.load_state_dict(payload["model"])
    model.eval()
    tokenizer_path = path.with_suffix(".tokenizer.json")
    _TOKENIZER = ByteTokenizer.load(str(tokenizer_path))
    _MODEL = model
    return _MODEL, _TOKENIZER, _DEVICE


def generate_model_reply(history, max_new_tokens=180, temperature=0.8):
    loaded = load_model()
    if loaded is None:
        return None
    model, tokenizer, device = loaded
    prompt = "".join(
        f"<|{turn['role']}|>\n{turn['content']}\n"
        for turn in history[-8:]
        if turn.get("role") in ("user", "assistant") and turn.get("content")
    )
    prompt += "<|assistant|>\n"
    token_ids = torch.tensor([tokenizer.encode(prompt)], dtype=torch.long, device=device)
    with torch.inference_mode():
        generated = model.generate(
            token_ids, max_new_tokens=max_new_tokens, temperature=temperature
        )[0].tolist()
    output = tokenizer.decode(generated[len(token_ids[0]):])
    output = re.split(r"<\\|(?:user|assistant|system|end_conversation)\\|>", output, maxsplit=1)[0]
    output = output.strip()
    return output[:1800] if output else None
