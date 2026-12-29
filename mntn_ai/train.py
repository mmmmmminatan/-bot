"""Train the scratch-built MNTN decoder-only Transformer on a plain-text corpus."""

import argparse
from pathlib import Path

import torch

from .model import MNTNLanguageModel, ModelConfig
from .tokenizer import CharacterTokenizer


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True, help="UTF-8 training text file")
    parser.add_argument("--steps", type=int, default=2000)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--block-size", type=int, default=128)
    parser.add_argument("--learning-rate", type=float, default=3e-4)
    parser.add_argument("--output", default="mntn_ai/checkpoints/mntn-small.pt")
    args = parser.parse_args()

    text = Path(args.data).read_text(encoding="utf-8")
    if len(text) < args.block_size + 2:
        raise ValueError("Training corpus is too short for the selected block size")

    tokenizer = CharacterTokenizer(text)
    tokens = torch.tensor(tokenizer.encode(text), dtype=torch.long)
    device = "cuda" if torch.cuda.is_available() else "cpu"
    config = ModelConfig(
        vocab_size=tokenizer.vocab_size,
        block_size=args.block_size,
    )
    model = MNTNLanguageModel(config).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.learning_rate)

    def get_batch():
        starts = torch.randint(
            0, len(tokens) - args.block_size - 1, (args.batch_size,)
        )
        x = torch.stack([tokens[i : i + args.block_size] for i in starts])
        y = torch.stack([tokens[i + 1 : i + args.block_size + 1] for i in starts])
        return x.to(device), y.to(device)

    model.train()
    for step in range(1, args.steps + 1):
        x, y = get_batch()
        _, loss = model(x, y)
        optimizer.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optimizer.step()
        if step == 1 or step % 100 == 0:
            print(f"step={step}/{args.steps} loss={loss.item():.4f}")

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    torch.save(
        {"config": config.__dict__, "model": model.state_dict()},
        output,
    )
    tokenizer.save(str(output.with_suffix(".tokenizer.json")))
    print(f"Saved checkpoint to {output}")


if __name__ == "__main__":
    main()
