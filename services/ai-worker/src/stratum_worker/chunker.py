from __future__ import annotations

import re
from dataclasses import dataclass

_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class Chunk:
    index: int
    text: str


def split(text: str, max_chars: int = 1000, overlap_chars: int = 150) -> list[Chunk]:
    """Split text into overlapping, sentence-aligned chunks.

    The function is deterministic: the same input always gives the same
    chunks. Every returned chunk is at most ``max_chars`` long.
    """
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    if overlap_chars < 0:
        raise ValueError("overlap_chars must not be negative")
    if overlap_chars >= max_chars:
        raise ValueError("overlap_chars must be smaller than max_chars")

    normalized = " ".join(text.split())
    if not normalized:
        return []
    if len(normalized) <= max_chars:
        return [Chunk(index=0, text=normalized)]

    pieces: list[str] = []
    for sentence in _SENTENCE_BOUNDARY.split(normalized):
        sentence = sentence.strip()
        while len(sentence) > max_chars:
            cut = sentence[:max_chars]
            # Prefer a word boundary when one is reasonably close to the end.
            space = cut.rfind(" ")
            if space > max_chars // 2:
                cut = cut[:space]
            pieces.append(cut.strip())
            sentence = sentence[len(cut):].lstrip()
        if sentence:
            pieces.append(sentence)

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        candidate = piece if not current else f"{current} {piece}"
        if len(candidate) <= max_chars:
            current = candidate
            continue
        if current:
            chunks.append(current)
        tail = _tail(current, overlap_chars)
        current = f"{tail} {piece}".strip() if tail else piece
        while len(current) > max_chars:
            chunks.append(current[:max_chars].strip())
            current = current[max_chars:].lstrip()
    if current:
        chunks.append(current)

    return [Chunk(index=i, text=chunk) for i, chunk in enumerate(chunks)]


def _tail(text: str, size: int) -> str:
    if size <= 0 or not text:
        return ""
    tail = text[-size:]
    space = tail.find(" ")
    if space >= 0:
        tail = tail[space + 1 :]
    return tail.strip()
