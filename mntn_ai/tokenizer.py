"""Character tokenizer used for the first tiny-corpus experiments."""


class CharacterTokenizer:
    def __init__(self, text: str):
        if not text:
            raise ValueError("Tokenizer training text must not be empty")
        self.chars = sorted(set(text))
        self.stoi = {char: index for index, char in enumerate(self.chars)}
        self.itos = {index: char for char, index in self.stoi.items()}

    @property
    def vocab_size(self):
        return len(self.chars)

    def encode(self, text: str):
        unknown = sorted(set(text) - set(self.stoi))
        if unknown:
            raise ValueError(f"Text contains unseen characters: {unknown[:10]!r}")
        return [self.stoi[char] for char in text]

    def decode(self, token_ids):
        return "".join(self.itos[int(token_id)] for token_id in token_ids)

    def save(self, path):
        import json

        with open(path, "w", encoding="utf-8") as file:
            json.dump(self.chars, file, ensure_ascii=False)

    @classmethod
    def load(cls, path):
        import json

        with open(path, encoding="utf-8") as file:
            chars = json.load(file)
        instance = cls.__new__(cls)
        instance.chars = chars
        instance.stoi = {char: index for index, char in enumerate(chars)}
        instance.itos = {index: char for char, index in instance.stoi.items()}
        return instance
