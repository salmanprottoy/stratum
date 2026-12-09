from __future__ import annotations

import pytest

from stratum_worker.chunker import split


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
