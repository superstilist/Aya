"""
Aya Typo Simulation
Adds human-like typos to messages for authenticity.
"""

import random
from typing import Dict, List

# QWERTY keyboard layout neighbors
QWERTY_NEIGHBORS: Dict[str, str] = {
    'q': 'wa', 'w': 'qeas', 'e': 'wrds', 'r': 'etdf', 't': 'ryfg',
    'y': 'tugh', 'u': 'yijh', 'i': 'uojk', 'o': 'ipkl', 'p': 'ol',
    'a': 'qwsz', 's': 'awedxz', 'd': 'srfcx', 'f': 'dtgvc',
    'g': 'fthyb', 'h': 'gjyun', 'j': 'hkuim', 'k': 'jol', 'l': 'kp',
    'z': 'asx', 'x': 'zsdc', 'c': 'xdfv', 'v': 'cfgb', 'b': 'vghn',
    'n': 'bhjm', 'm': 'njk',
}

# Russian ЙЦУКЕН layout neighbors
RUSSIAN_NEIGHBORS: Dict[str, str] = {
    'й': 'цук', 'у': 'йкен', 'к': 'уле', 'е': 'кнг', 'н': 'ег',
    'г': 'ншщ', 'ш': 'гщз', 'щ': 'шзх', 'з': 'щхъ', 'х': 'зъ',
    'ъ': 'х', 'ф': 'яч', 'ы': 'аов', 'в': 'ыапрс', 'а': 'фыв',
    'п': 'вро', 'р': 'апр', 'о': 'рлд', 'л': 'оид', 'д': 'лщь',
    'ж': 'э', 'э': 'ж', 'я': 'фч', 'ч': 'яь', 'ь': 'чтб',
    'т': 'ьб', 'б': 'тью', 'ю': 'б', 'ё': '',
}


def swap_adjacent_chars(text: str) -> str:
    """Swap two random adjacent characters (UTF-8 safe)."""
    if len(text) < 2:
        return text

    chars = list(text)
    idx = random.randint(0, len(chars) - 2)
    chars[idx], chars[idx + 1] = chars[idx + 1], chars[idx]
    return "".join(chars)


def replace_with_keyboard_neighbor(text: str) -> str:
    """Replace a random character with an adjacent keyboard key."""
    if not text:
        return text

    idx = random.randint(0, len(text) - 1)
    char = text[idx].lower()

    neighbors = QWERTY_NEIGHBORS.get(char, "")
    if not neighbors:
        neighbors = RUSSIAN_NEIGHBORS.get(char, "")

    if neighbors:
        replacement = random.choice(neighbors)
        if text[idx].isupper():
            replacement = replacement.upper()
        return text[:idx] + replacement + text[idx + 1:]

    return text


def simulate_typo(text: str, probability: float = 0.02) -> str:
    """Apply random typos to text with given probability per character."""
    if not text or probability <= 0:
        return text

    result = []
    for char in text:
        if char.isalpha() and random.random() < probability:
            if random.random() < 0.5:
                # Swap with neighbor
                neighbors = QWERTY_NEIGHBORS.get(char.lower(), "")
                if neighbors:
                    replacement = random.choice(neighbors)
                    if char.isupper():
                        replacement = replacement.upper()
                    result.append(replacement)
                    continue
            # Just skip a character (omit)
            continue
        result.append(char)

    return "".join(result)


def add_random_typos(text: str, count: int = 1) -> str:
    """Add a specific number of random typos to text."""
    result = text
    for _ in range(count):
        method = random.choice([swap_adjacent_chars, replace_with_keyboard_neighbor])
        result = method(result)
    return result
