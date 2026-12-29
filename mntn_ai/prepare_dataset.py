"""Convert one or more conversational JSONL files into a plain-text corpus.

Each input line is one JSON object with a messages array.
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
    parser.add_argument("--input", nargs="+", required=True, help="One or more conversation JSONL files")
    parser.add_argument("--output", required=True, help="UTF-8 text corpus")
    args = parser.parse_args()

    output = Path(args.output)
    conversations = 0
    turns = 0
    chunks = []

    for input_name in args.input:
        source = Path(input_name)
        with source.open(encoding="utf-8") as file:
            for line_number, line in enumerate(file, 1):
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Invalid JSON in {source}:{line_number}: {exc}") from exc

                messages = item.get("messages")
                if not isinstance(messages, list) or not messages:
                    raise ValueError(f"{source}:{line_number}: 'messages' must be a non-empty list")

                conversation = []
                for message in messages:
                    # Accept both {"role": "...", "content": "..."} and
                    # compact ["role", "content"] records used by older batches.
                    if isinstance(message, dict):
                        role = message.get("role")
                        message_content = message.get("content")
                    elif isinstance(message, (list, tuple)) and len(message) == 2:
                        role, message_content = message
                    else:
                        raise ValueError(
                            f"{source}:{line_number}: each message must be an object or [role, content]"
                        )
                    if role not in ROLE_TOKENS:
                        raise ValueError(f"{source}:{line_number}: unsupported role {role!r}")
                    if not isinstance(message_content, str) or not message_content.strip():
                        continue
                    conversation.append(f"{ROLE_TOKENS[role]}\n{message_content.strip()}\n")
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
