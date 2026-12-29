"""Load and sample the locally trained MNTN scratch Transformer."""
from pathlib import Path
import re
import logging

import torch

from .model import MNTNLanguageModel, ModelConfig
from .tokenizer import ByteTokenizer

log = logging.getLogger("mntn_ai.inference")
DEFAULT_CHECKPOINT = Path(__file__).parent / "checkpoints" / "mntn-small.pt"
_MODEL = None
_TOKENIZER = None
_DEVICE = None
_LOAD_ERROR = None


def model_status():
    """Return a safe diagnostic status for startup logs."""
    if _MODEL is not None:
        return f"loaded on {_DEVICE}"
    if _LOAD_ERROR:
        return f"unavailable: {_LOAD_ERROR}"
    if not DEFAULT_CHECKPOINT.is_file():
        return f"checkpoint missing: {DEFAULT_CHECKPOINT}"
    return "not loaded yet"


def load_model(checkpoint_path=None):
    global _MODEL, _TOKENIZER, _DEVICE, _LOAD_ERROR
    path = Path(checkpoint_path) if checkpoint_path else DEFAULT_CHECKPOINT
    if _MODEL is not None:
        return _MODEL, _TOKENIZER, _DEVICE
    if not path.is_file():
        _LOAD_ERROR = f"checkpoint file not found: {path}"
        log.error("MNTN checkpoint unavailable: %s", path)
        return None
    try:
        device = "cuda" if torch.cuda.is_available() else "cpu"
        payload = torch.load(path, map_location=device, weights_only=False)
        config = ModelConfig(**payload["config"])
        model = MNTNLanguageModel(config).to(device)
        model.load_state_dict(payload["model"])
        model.eval()
        tokenizer_path = path.with_suffix(".tokenizer.json")
        tokenizer = ByteTokenizer.load(str(tokenizer_path))
        _MODEL, _TOKENIZER, _DEVICE = model, tokenizer, device
        _LOAD_ERROR = None
        log.info("MNTN scratch model loaded: checkpoint=%s device=%s", path, device)
        return _MODEL, _TOKENIZER, _DEVICE
    except Exception as exc:
        _LOAD_ERROR = f"{type(exc).__name__}: {exc}"
        log.exception("Failed to load MNTN scratch checkpoint: %s", path)
        return None


def generate_model_reply(history, max_new_tokens=96, temperature=0.85):
    loaded = load_model()
    if loaded is None:
        return None
    model, tokenizer, device = loaded

    # Keep the newest turns and ensure the assistant marker remains inside the
    # model context. Byte-level Japanese text can consume the whole context fast.
    config = model.config
    turns = []
    for turn in history[-8:]:
        role = turn.get("role")
        content = str(turn.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            turns.append(f"<|{role}|>\\n{content}\\n")
    prompt = ""
    for turn in reversed(turns):
        candidate = turn + prompt
        if len(tokenizer.encode(candidate + "<|assistant|>\\n")) > config.block_size - 8:
            break
        prompt = candidate
    prompt += "<|assistant|>\\n"
    encoded = tokenizer.encode(prompt)
    token_ids = torch.tensor([encoded], dtype=torch.long, device=device)
    with torch.inference_mode():
        generated = model.generate(
            token_ids, max_new_tokens=min(max_new_tokens, config.block_size),
            temperature=temperature
        )[0].tolist()
    output = tokenizer.decode(generated[len(encoded):])
    # Stop at the next speaker marker or end-of-conversation marker.
    output = re.split(r"<\\|(?:user|assistant|system|end_conversation)\\|>", output, maxsplit=1)[0]
    output = re.sub(r"\\s+", " ", output).strip()
    if not output:
        return None
    # Reject broken UTF-8 fragments, control bytes, and obvious training-token leaks.
    if any(ord(ch) < 32 and ch not in "\\n\\t" for ch in output):
        return None
    if "<|" in output or len(output) < 2:
        return None
    return output[:1500]
