# MNTN AI

MNTN AI is an experimental, independently trained language-model project inside the Mbot repository.

## Scope
- Train a Transformer language model from randomly initialized weights (no pretrained LLM).
- Keep the model code isolated from existing Mbot features.
- Later expose the same inference core to the web app and Discord bot.

## Initial structure
- `model.py`: decoder-only Transformer architecture.
- `tokenizer.py`: minimal character tokenizer for the first experiments.
- `train.py`: training entry point.

## Requirements
Install PyTorch in the development environment:

```bash
pip install torch
```

## First experiment
Prepare a UTF-8 text corpus at `mntn_ai/data/train.txt`, then run:

```bash
python -m mntn_ai.train --data mntn_ai/data/train.txt
```

This is a research scaffold, not a production-ready assistant. A useful general-purpose model requires a large, legally usable dataset, substantial compute, evaluation, safety work, and iterative training.
