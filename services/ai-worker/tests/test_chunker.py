from __future__ import annotations

import random

import pytest

from stratum_worker.chunker import split

_WORDS = ("invoice", "ledger", "worker", "retry", "queue", "tenant", "outbox", "chunk")


def generated_text(rng: random.Random) -> str:
    """Sentence-based text whose sentences fit inside the smallest tested limit."""
    sentences = []
    for _ in range(rng.randint(8, 40)):
        sentence = " ".join(rng.choice(_WORDS) for _ in range(rng.randint(3, 7)))
        sentences.append(sentence.capitalize() + ".")
    return " ".join(sentences)


def test_short_text_is_one_chunk() -> None:
    chunks = split("A short document.", max_chars=100, overlap_chars=10)
    assert len(chunks) == 1
    assert chunks[0].index == 0
    assert chunks[0].text == "A short document."


def test_empty_text_gives_no_chunks() -> None:
    assert split("   \n\t ") == []


def test_every_chunk_respects_the_limit() -> None:
    text = " ".join(f"Sentence number {i} talks about invoices." for i in range(80))
    chunks = split(text, max_chars=200, overlap_chars=40)
    assert len(chunks) > 1
    assert all(len(chunk.text) <= 200 for chunk in chunks)


def test_chunks_overlap_and_stay_ordered() -> None:
    text = " ".join(f"Clause {i} is important." for i in range(60))
    chunks = split(text, max_chars=180, overlap_chars=50)
    assert len(chunks) > 2
    assert [c.index for c in chunks] == list(range(len(chunks)))
    # The overlap means some words appear in two adjacent chunks.
    first_words = set(chunks[0].text.split())
    second_words = set(chunks[1].text.split())
    assert first_words & second_words


def test_is_deterministic() -> None:
    text = "One. Two. Three. " * 100
    assert split(text, 120, 20) == split(text, 120, 20)


def test_very_long_sentence_is_hard_split() -> None:
    text = "x" * 1000
    chunks = split(text, max_chars=100, overlap_chars=10)
    assert all(len(chunk.text) <= 100 for chunk in chunks)
    assert len(chunks) >= 10


def test_rejects_invalid_parameters() -> None:
    with pytest.raises(ValueError):
        split("text", max_chars=0)
    with pytest.raises(ValueError):
        split("text", max_chars=100, overlap_chars=100)
    with pytest.raises(ValueError):
        split("text", max_chars=100, overlap_chars=-1)


def test_generated_text_never_exceeds_the_size_bound() -> None:
    rng = random.Random(20261213)
    for _ in range(100):
        max_chars = rng.randint(80, 200)
        chunks = split(
            generated_text(rng), max_chars=max_chars, overlap_chars=max_chars // 4
        )
        assert all(len(chunk.text) <= max_chars for chunk in chunks)


def test_generated_chunks_overlap_and_stay_ordered() -> None:
    rng = random.Random(20261213)
    for _ in range(100):
        max_chars = rng.randint(80, 200)
        chunks = split(
            generated_text(rng), max_chars=max_chars, overlap_chars=max_chars // 4
        )
        assert [chunk.index for chunk in chunks] == list(range(len(chunks)))
        if len(chunks) > 1:
            for left, right in zip(chunks, chunks[1:]):
                assert set(left.text.split()) & set(right.text.split())


def test_generated_chunks_are_deterministic() -> None:
    rng = random.Random(20261213)
    for _ in range(50):
        max_chars = rng.randint(80, 200)
        text = generated_text(rng)
        assert split(text, max_chars, max_chars // 4) == split(
            text, max_chars, max_chars // 4
        )
