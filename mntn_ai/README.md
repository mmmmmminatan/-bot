# MNTN AI

MNTN AI is an experimental language model being trained from randomly initialized
weights inside the Mbot repository. It does not use pretrained model weights.

## Goal

Build a Japanese-capable conversational model that can follow multi-turn context.
The initial byte tokenizer can represent all Japanese text, symbols, and emoji.
It is a first training foundation, not yet a capable assistant.

## Conversation dataset

The first three dataset batches contain 163 conversations:
- `gpt_seed_conversations.jsonl`: 32 starter conversations.
- `conversations_batch_0002.jsonl`: 89 additional multi-turn conversations.
- `conversations_batch_0003_words_shiritori.jsonl`: 42 conversations about word meanings, context, and shiritori rules.

The long-term target is 10,000 conversations. Add varied, high-quality conversations
in numbered batches. Avoid near-duplicates and include natural follow-ups,
clarifications, corrections, explanations, uncertainty, and different topics.

Each JSONL line is one conversation:

```json
{"messages":[{"role":"user","content":"こんにちは"},{"role":"assistant","content":"こんにちは！今日は何を話そうか？"},{"role":"user","content":"最近ゲームを作ってる"},{"role":"assistant","content":"どんなゲーム？仕組みや見た目も聞きたいな。"}]}
```

Combine batches into a UTF-8 training corpus:

```bash
python -m mntn_ai.prepare_dataset --input mntn_ai/data/gpt_seed_conversations.jsonl mntn_ai/data/conversations_batch_0002.jsonl --output mntn_ai/data/train.txt
```

Train from scratch:

```bash
pip install torch
python -m mntn_ai.train --data mntn_ai/data/train.txt --steps 2000
```

The model writes a checkpoint under `mntn_ai/checkpoints/`. Training on a tiny
corpus or for a few thousand steps is only a smoke test; it will not produce a
general-purpose conversational model. Real conversational quality requires a
large and diverse dataset, sufficient compute, repeated training, and evaluation.

## Files

- `model.py`: decoder-only Transformer architecture.
- `tokenizer.py`: UTF-8 byte tokenizer; no unknown Japanese characters.
- `prepare_dataset.py`: combines multiple JSONL conversation batches into training text.
- `train.py`: trains the model from random initialization.
- `discord_cog.py`: Discord setup and current temporary reply handler.

## Current status

The training pipeline is being prepared. No trained checkpoint or conversational
inference backend is available yet, so the Discord reply handler is not powered
by the learned model at this stage.
