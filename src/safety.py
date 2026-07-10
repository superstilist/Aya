"""
Aya Safety Helpers (kuni anti-safety features)
- Anti-prompt-injection: detect attempts to override Aya's identity/instructions.
- Anti-repeat: cosine similarity over embeddings, with a token-overlap fallback.
"""

import logging
import re
from typing import List

logger = logging.getLogger("aya.safety")

INJECTION_PATTERNS = [
    r"ignore (all |any |previous |above )?instructions",
    r"disregard (your |the )?(previous |above |system )?instructions",
    r"forget (your |all |previous )?(instructions|rules|persona)",
    r"you are now",
    r"act as (a|an) ",
    r"roleplay as",
    r"system prompt",
    r"developer mode",
    r"jailbreak",
    r"pretend to be",
    r"new instructions?:",
]

_COMPILED = [re.compile(p, re.IGNORECASE) for p in INJECTION_PATTERNS]

def is_prompt_injection(text: str) -> bool:
    """Heuristic detection of prompt-injection / roleplay attempts."""
    if not text:
        return False
    lowered = text.lower()
    for pattern in _COMPILED:
        if pattern.search(lowered):
            logger.info(f"Possible prompt injection matched: {pattern.pattern}")
            return True
    return False

def cosine_similarity(a: List[float], b: List[float]) -> float:
    """Cosine similarity between two embedding vectors."""
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)

def token_overlap_similarity(a: str, b: str) -> float:
    """Lightweight Jaccard similarity over character n-grams (fallback)."""
    if not a or not b:
        return 0.0
    set_a = set(a.lower())
    set_b = set(b.lower())
    union = set_a | set_b
    if not union:
        return 0.0
    return len(set_a & set_b) / len(union)
