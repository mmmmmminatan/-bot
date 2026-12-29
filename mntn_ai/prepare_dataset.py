"""Convert conversational JSONL into the plain-text corpus used by MNTN AI.

Input: one JSON object per line:
{"messages":[{"role":"user","content":"こんにちは"},{"role":"assistant","content":"こんにちは！"}]}
"""
import argparse
import json
from pathlib import Path

ROLE_TOKENS = {
    "system": "<|system|>",
    "user": "<|user|>",
    "assistant": "<|assistant|>",
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True, help="Conversation JSONL")
    parser.add_argument("--output", required=True, help="UTF-8 text corpus")
    args = parser.parse_args()

    source = Path(args.input)
    output = Path(args.output)
    conversations = 0
    turns = 0
    chunks = []

    with source.open(encoding="utf-8") as file:
        for line_number, line in enumerate(file, 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON on line {line_number}: {exc}") from exc

            messages = item.get("messages")
            if not isinstance(messages, list) or not messages:
                raise ValueError(f"Line {line_number}: 'messages' must be a non-empty list")

            conversation = []
            for message in messages:
                if not isinstance(message, dict):
                    raise ValueError(f"Line {line_number}: each message must be an object")
                role = message.get("role")
                content = message.get("content")
                if role not in ROLE_TOKENS:
                    raise ValueError(f"Line {line_number}: unsupported role {role!r}")
                if not isinstance(content, str) or not content.strip():
                    continue
                conversation.append(f"{ROLE_TOKENS[role]}\n{content.strip()}\n")
                turns += 1

            if conversation:
                chunks.append("\n".join(conversation) + "<|end_conversation|>\n")
                conversations += 1

    if not chunks:
        raise ValueError("No usable conversation messages were found")

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(chunks), encoding="utf-8")
    print(f"Prepared {conversations} conversations / {turns} turns -> {output}")


if __name__ == "__main__":
    main()
