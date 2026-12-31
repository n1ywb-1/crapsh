#!/usr/bin/env python3
"""Tests for the System One extractive-QA span logic.

These tests exercise the pure span-selection math only. Heavy model
dependencies (onnxruntime, transformers) are loaded lazily by the model
runner and are not required here.
"""

from __future__ import annotations

from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from system1.extractive import (  # noqa: E402
    ExtractedSpan,
    extract_span,
    truncate_context,
)


def _word_spans(context: str) -> list[tuple[int, int]]:
    """Build one (start, end) character span per whitespace token."""
    spans: list[tuple[int, int]] = []
    start = 0
    for index, char in enumerate(context):
        if char.isspace():
            if index > start:
                spans.append((start, index))
            start = index + 1
    if start < len(context):
        spans.append((start, len(context)))
    return spans


class TestExtractSpan(unittest.TestCase):
    """Verify deterministic SQuAD-style span selection."""

    def test_selects_highest_start_end_pair(self) -> None:
        context = "the cat sat on the mat"
        spans = _word_spans(context)
        self.assertEqual(len(spans), 6)
        # Make "mat" (token 5) the best start and end.
        start_logits = [-5.0, -5.0, -5.0, -5.0, -5.0, 9.0]
        end_logits = [-5.0, -5.0, -5.0, -5.0, -5.0, 9.0]
        result = extract_span(
            start_logits,
            end_logits,
            spans,
            context,
            max_answer_tokens=30,
        )
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.answer, "mat")
        self.assertEqual(result.start, 19)
        self.assertEqual(result.end, 22)
        self.assertAlmostEqual(result.score, 18.0)

    def test_selects_multi_token_span(self) -> None:
        context = "the quick brown fox"
        spans = _word_spans(context)
        self.assertEqual(len(spans), 4)
        # Best (i, j) with i <= j: i=0 (start=8.0), j=2 (end=8.0) -> score=16.0
        # Spans: 0='the'[0:3], 1='quick'[4:9], 2='brown'[10:15], 3='fox'[16:19]
        # i=0,j=2 gives context[0:15] = "the quick brown"
        start_logits = [8.0, -5.0, 7.0, -5.0]
        end_logits = [-5.0, 6.0, 8.0, -5.0]
        result = extract_span(
            start_logits,
            end_logits,
            spans,
            context,
            max_answer_tokens=30,
        )
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.answer, "the quick brown")
        self.assertEqual(result.start, 0)
        self.assertEqual(result.end, 15)

    def test_respects_max_answer_tokens(self) -> None:
        context = "alpha beta gamma delta"
        spans = _word_spans(context)
        # Best span is i=0, j=3 (all four tokens) with score 18.0,
        # but max_answer_tokens=2 caps to first 2 tokens.
        start_logits = [9.0, -9.0, -9.0, -9.0]
        end_logits = [-9.0, -9.0, -9.0, 9.0]
        result = extract_span(
            start_logits,
            end_logits,
            spans,
            context,
            max_answer_tokens=2,
        )
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.answer, "alpha beta")

    def test_empty_inputs_return_none(self) -> None:
        self.assertIsNone(extract_span([], [], [], "", max_answer_tokens=30))
        self.assertIsNone(
            extract_span([-1.0], [-1.0], [], "", max_answer_tokens=30)
        )

    def test_returns_extracted_span_dataclass(self) -> None:
        context = "only answer"
        spans = _word_spans(context)
        result = extract_span([9.0], [-9.0], spans, context, 30)
        result = extract_span(
            [9.0, -9.0],
            [-9.0, 9.0],
            spans,
            context,
            max_answer_tokens=30,
        )
        self.assertIsInstance(result, ExtractedSpan)


class TestTruncateContext(unittest.TestCase):
    """Verify contiguous prefix truncation keeps span offsets valid."""

    def test_short_text_is_unchanged(self) -> None:
        self.assertEqual(truncate_context("hello", 100), "hello")

    def test_long_text_is_contiguous_prefix(self) -> None:
        text = "a" * 500
        bounded = truncate_context(text, 100)
        self.assertEqual(len(bounded), 100)
        self.assertEqual(bounded, text[:100])

    def test_zero_max_is_empty(self) -> None:
        self.assertEqual(truncate_context("abc", 0), "")


if __name__ == "__main__":
    unittest.main()