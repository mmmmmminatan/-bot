# MNTN AI

MNTN AI is an experimental language model being trained from randomly initialized
weights inside the Mbot repository. It does not use pretrained model weights.

## Goal

Build a Japanese-capable conversational model that can follow multi-turn context.
The initial byte tokenizer can represent all Japanese text, symbols, and emoji.
It is a first training foundation, not yet a capable assistant.

## Conversation dataset

The first four dataset batches contain 211 conversations:
- `gpt_seed_conversations.jsonl`: 32 starter conversations.
- `conversations_batch_0002.jsonl`: 89 additional multi-turn conversations.
- `conversations_batch_0003_words_shiritori.jsonl`: 42 conversations about word meanings, context, and shiritori rules.
- `conversations_batch_0004_context.jsonl`: 48 examples covering ambiguous expressions, context tracking, natural dialogue, and emergency-language interpretation.

The long-term target is 10,000 conversations. Add varied, high-quality conversations
in numbered batches. Avoid near-duplicates and include natural follow-ups,
clarifications, corrections, explanations, uncertainty, and different topics.

Each JSONL line is one conversation:

```json
{"messages":[{"role":"user","content":"こんにちは"},{"role":"assistant","content":"こんにちは！今日は何を話そうか？"},{"role":"user","content":"最近ゲームを作ってる"},{"role":"assistant","content":"どんなゲーム？仕組みや見た目も聞きたいな。"}]}
```

Combine batches into a UTF-8 training corpus:

```bash
python -m mntn_ai.prepare_dataset --input mntn_ai/data/gpt_seed_conversations.jsonl mntn_ai/data/conversations_batch_0002.jsonl mntn_ai/data/conversations_batch_0003_words_shiritori.jsonl mntn_ai/data/conversations_batch_0004_context.jsonl --output mntn_ai/data/train.txt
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
- `discord_cog.py`: Discord setup, knowledge lookup, and temporary dialogue handler.
- `dialogue.py`: persistent dialogue history and a temporary context-aware response layer.

## Current status

The training pipeline is being prepared. No trained checkpoint or conversational
inference backend is available yet, so the Discord reply handler is not powered
by the learned model at this stage.


## Persistent knowledge lookup

The Discord integration now recognizes explicit Japanese definition requests such as
`グリーンカレーって何？`, `BOSとは？`, and `〇〇の意味を教えて`.
It first checks `mntn_ai_knowledge` through the shared `database.connect()`
connection. If the term is not saved, it searches the Japanese Wikipedia public
endpoints, returns a short summary with its source link, and stores the result for
later conversations. No paid LLM API key is required.

This is retrieval-based memory, not a weight update: it increases the facts MNTN AI
can retrieve, but does not by itself improve the Transformer weights or teach it
general reasoning. The first version only researches explicit definition-style
questions and uses Japanese Wikipedia; it does not claim to understand every
unknown word automatically. The database backend must be configured correctly in
the deployment environment for persistent storage to work.

## Consent-based conversation collection

A user can opt in or out with `/ai training enabled:true` or
`/ai training enabled:false`. When enabled, recent conversation history is
stored in the `mntn_ai_training_candidates` database table with status
`pending`. These records are review candidates only; they are not
automatically added to the training corpus. Review and export tooling must be
used before a candidate is curated into a JSONL batch and trained. Users who
do not opt in are not added to this candidate queue.
