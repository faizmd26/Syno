from collections import Counter
from collections.abc import Iterable
from hashlib import sha256
from unicodedata import normalize as unicode_normalize


def normalize(text: str) -> str:
    return " ".join(unicode_normalize("NFKC", text).casefold().split())


def content_hash(text: str) -> str:
    return sha256(normalize(text).encode()).hexdigest()


def grams(text: str) -> Counter[str]:
    t = normalize(text)[:2048]
    return Counter(t[i : i + 3] for i in range(max(1, len(t) - 2)))


def is_duplicate(candidate: str, accepted: Iterable[str], threshold: float = 0.92) -> bool:
    a = grams(candidate)
    for text in accepted:
        b = grams(text)
        if (a & b).total() >= threshold * (a | b).total():
            return True
    return False
