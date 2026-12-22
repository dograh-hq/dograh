"""Pause-aware word-end estimates for synthesized and recorded speech."""

import math
import re
from functools import lru_cache
from itertools import accumulate

_PAUSE_MARKS = ("!", ".", ",", "?", "।")


def word_end_times(words: list[str], duration: float) -> list[float]:
    """Distribute a measured duration over words, allowing for interior pauses."""
    if not words or duration <= 0:
        return []
    weights = [
        math.sqrt(max(1, sum(char.isalnum() for char in word)))
        + (1.5 if i < len(words) - 1 and word.endswith(_PAUSE_MARKS) else 0)
        for i, word in enumerate(words)
    ]
    cumulative = list(accumulate(weights))
    return [duration * (end / cumulative[-1]) for end in cumulative]


@lru_cache(maxsize=512)
def estimate_word_ends(text: str, duration: float) -> tuple[tuple[int, float], ...]:
    """Cache original-text offsets and estimated audio ends for prepared recordings."""
    words = list(re.finditer(r"\S+", text))
    ends = word_end_times([word.group() for word in words], duration)
    return tuple((word.end(), end) for word, end in zip(words, ends))


def recording_prefix(text: str, duration: float, played: float) -> str:
    end = 0
    for offset, word_end in estimate_word_ends(text, duration):
        if word_end > played + 1e-9:
            break
        end = offset
    return text[:end].strip()
