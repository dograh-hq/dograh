"""Match Pipecat word ends to the original text of prepared recordings."""

import re
from functools import lru_cache

from pipecat.utils.text.word_timestamp_utils import estimate_word_end_times


@lru_cache(maxsize=512)
def estimate_word_ends(text: str, duration: float) -> tuple[tuple[int, float], ...]:
    """Cache original-text offsets and estimated audio ends for prepared recordings."""
    words = list(re.finditer(r"\S+", text))
    ends = estimate_word_end_times([word.group() for word in words], duration)
    return tuple((word.end(), end) for word, end in zip(words, ends))


def recording_prefix(text: str, duration: float, played: float) -> str:
    end = 0
    for offset, word_end in estimate_word_ends(text, duration):
        if word_end > played + 1e-9:
            break
        end = offset
    return text[:end].strip()
