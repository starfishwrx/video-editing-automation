"""Validate an existing narration split without changing the script."""
from __future__ import annotations

import re
from ..audio import subtitle_units


def validate(text: str, response: dict) -> list[dict]:
    parts = response.get('segments') if isinstance(response, dict) else None
    if not isinstance(parts, list) or not parts or len(parts) > 128 or any(not isinstance(p, str) or not p.strip() for p in parts):
        raise ValueError('SENTENCE_PLAN_INVALID_SEGMENTS')
    source = re.sub(r'\s+', '', text)
    clean = [re.sub(r'\s+', '', p) for p in parts]
    if ''.join(clean) != source:
        raise ValueError('SENTENCE_PLAN_TEXT_CHANGED')
    bounds = set()
    cursor = 0
    for p in clean[:-1]:
        cursor += len(p)
        bounds.add(cursor)
    protected = list(re.finditer(r'[A-Za-z0-9]+(?:[.,:+\-][A-Za-z0-9]+)*(?:[%°℃]|倍速|倍|元|片|包|层|毫升|毫克)?', source))
    for word in subtitle_units.KEEP_WORDS:
        protected.extend(re.finditer(re.escape(word), source, flags=re.IGNORECASE))
    if any(match.start() < b < match.end() for match in protected for b in bounds):
        raise ValueError('SENTENCE_PLAN_SPLIT_TOKEN')
    if any(not re.search(r'[\w\u3400-\u9fff]', p) or subtitle_units.text_units(p) > 30 for p in clean):
        raise ValueError('SENTENCE_PLAN_UNREADABLE')
    positions = [i for i, ch in enumerate(text) if not ch.isspace()]
    segments = []
    start = 0
    consumed = 0
    for piece in clean:
        consumed += len(piece)
        end = positions[consumed - 1] + 1
        segments.append({'text': text[start:end].strip()})
        start = end
    return segments
