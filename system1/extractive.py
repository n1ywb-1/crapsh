"""Deterministic SQuAD-style span selection for extractive QA."""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass(frozen=True)
class ExtractedSpan:
    """One contiguous span of the context that best answers a question."""

    answer: str
    start: int
    end: int
    score: float


def word_spans(context: str) -> list[tuple[int, int]]:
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


def extract_span(
    start_logits: list[float],
    end_logits: list[float],
    spans: list[tuple[int, int]],
    context: str,
    max_answer_tokens: int = 30,
) -> ExtractedSpan | None:
    """Select the highest-scoring contiguous span from logit lists.
    Finds the best (i, j) with i <= j maximizing start_logits[i] + end_logits[j].
    """
    if not spans or not start_logits or not end_logits:
        return None
    n = min(len(start_logits), len(end_logits), len(spans))
    if n == 0:
        return None
    best_score = float('-inf')
    best_i = 0
    best_j = 0
    for i in range(n):
        for j in range(i, n):
            score = start_logits[i] + end_logits[j]
            if score > best_score:
                best_score = score
                best_i = i
                best_j = j
    start_idx, end_idx = spans[best_i][0], spans[best_j][1]
    span = context[start_idx:end_idx]
    # Respect max_answer_tokens cap by trimming to token count
    if max_answer_tokens > 0 and span:
        tokens = span.split()
        if len(tokens) > max_answer_tokens:
            span = ' '.join(tokens[:max_answer_tokens])
            # Recalculate end_idx based on trimmed span
            end_idx = start_idx + len(span)
    return ExtractedSpan(
        answer=span,
        start=start_idx,
        end=end_idx,
        score=best_score,
    )


def truncate_context(text: str, max_chars: int) -> str:
    """Truncate text to a bounded contiguous prefix."""
    if max_chars <= 0:
        return ""
    return text[:max_chars]


def word_spans(context: str) -> list[tuple[int, int]]:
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