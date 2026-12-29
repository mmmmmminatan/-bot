"""UTF-8 byte tokenizer.

A byte vocabulary handles every Japanese character and symbol without requiring
an unknown-character table. It is intentionally simple for the first scratch
training experiments; a learned subword tokenizer can replace it later.
"""


class ByteTokenizer:
    vocab_size = 256

    def encode(self, text: str):
        return list(text.encode("utf-8"))

    def decode(self, token_ids):
        return bytes(int(token_id) for token_id in token_ids).decode(
            "utf-8", errors="replace"
        )

    def save(self, path):
        import json

        with open(path, "w", encoding="utf-8") as file:
            json.dump({"type": "utf8-byte", "vocab_size": self.vocab_size}, file)

    @classmethod
    def load(cls, path):
        import json

        with open(path, encoding="utf-8") as file:
            metadata = json.load(file)
        if metadata.get("type") != "utf8-byte":
            raise ValueError("Unsupported tokenizer format")
        return cls()
