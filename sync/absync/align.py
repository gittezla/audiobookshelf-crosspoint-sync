"""Find spoken words in the text of a book.

Speech recognition is never perfect, so this does not compare sentences. Every run of three recognised words that also
occurs in the book votes for an offset between audio and text. The true place collects many votes for almost the same
offset, a wrong place collects a few scattered ones. Without a clear winner the answer is None, never a guess.
"""
import re
from typing import Optional

from .epub import EpubIndex

WORD = re.compile(r"[^\W_]+")
CHARS_PER_SECOND = 14.5         # narration speed, only used to extrapolate a few seconds around a match
DRIFT = 24                      # words by which the offset may wander inside one match
MIN_VOTES, MIN_SHARE, MAX_RIVAL = 8, 0.2, 0.6


def align(epub: EpubIndex, words: list, expected: Optional[float] = None) -> Optional[list]:
    """words: [(word, start, end)]. Returns [(second, text position)] of the matching words, or None if not certain."""
    heard = [(m.group(0).casefold(), start) for word, start, _ in words for m in WORD.finditer(word)]
    n = len(heard)
    if n < 12:
        return None
    triples: dict = {}
    for i in range(n - 2):
        triples.setdefault((heard[i][0], heard[i + 1][0], heard[i + 2][0]), []).append(i)

    def best_window(votes):
        best, first, j = 0, 0, 0
        for i in range(len(votes)):
            while votes[i][0] - votes[j][0] > DRIFT:
                j += 1
            if i - j + 1 > best:
                best, first = i - j + 1, j
        return best, first

    def search(lo: float, hi: float):
        votes, number, base = [], 0, 0
        a = b = None
        for text, length in zip(epub.texts, epub.lengths):
            if base + length >= lo and base <= hi:
                for m in WORD.finditer(text):
                    c = (m.group(0).casefold(), base + m.start(), number)
                    number += 1
                    if a is not None:
                        for i in triples.get((a[0], b[0], c[0]), ()):
                            votes.append((a[2] - i, i, a[1]))
                    a, b = b, c
            base += length
        if not votes:
            return None
        votes.sort()
        best, first = best_window(votes)
        group = votes[first:first + best]
        rest = [v for v in votes if v[0] < group[0][0] - 60 or v[0] > group[-1][0] + 60]
        rival, _ = best_window(rest)
        if best < max(MIN_VOTES, MIN_SHARE * n) or rival > MAX_RIVAL * best:
            return None
        return sorted((heard[i][1], pos) for _, i, pos in group)

    if expected is not None:
        margin = max(60_000, 0.06 * epub.total)
        hit = search(expected - margin, expected + margin)
        if hit is not None:
            return hit
    return search(0, epub.total)


def text_at(epub: EpubIndex, words: list, second: float, expected: Optional[float] = None) -> Optional[int]:
    """Text position spoken at "second" of the excerpt."""
    pairs = align(epub, words, expected)
    if not pairs:
        return None
    s, p = min(pairs, key=lambda x: abs(x[0] - second))
    return int(min(max(p + (second - s) * CHARS_PER_SECOND, 0), epub.total))


def second_at(pairs: Optional[list], text: float) -> Optional[float]:
    """Second of the excerpt at which a text position is spoken, None if no recognised word is close to it."""
    if not pairs:
        return None
    before = [x for x in pairs if x[1] <= text]
    after = [x for x in pairs if x[1] >= text]
    if after:
        s, p = min(after, key=lambda x: x[1])
        if p - text <= 60:
            return s
    if before:
        s, p = max(before, key=lambda x: x[1])
        if text - p <= 60:
            return s + (text - p) / CHARS_PER_SECOND
    return None


# ---------------------------------------------------------------- rough line through known places
# Only decides where the first look is taken. Nothing is ever written from it.
def line(duration: float, total: int, anchors: list) -> list:
    """Strictly rising [(second, text position)] covering the whole audiobook."""
    points = []
    for t, p in sorted(anchors):
        if not points or (t > points[-1][0] and p > points[-1][1]):
            points.append((float(t), float(p)))
    if not points:
        return [(0.0, 0.0), (max(duration, 1.0), float(max(total, 1)))]
    rate = CHARS_PER_SECOND
    if len(points) > 1 and points[-1][0] - points[0][0] > 600:
        r = (points[-1][1] - points[0][1]) / (points[-1][0] - points[0][0])
        rate = r if 8 <= r <= 25 else CHARS_PER_SECOND
    (t0, p0), (tn, pn) = points[0], points[-1]
    if t0 > 0:
        points.insert(0, (0.0, p0 - t0 * rate))
    if duration > tn:
        points.append((float(duration), pn + (duration - tn) * rate))
    return points


def _interpolate(points: list, x: float, a: int, b: int) -> float:
    for i in range(len(points) - 1):
        if x <= points[i + 1][a] or i == len(points) - 2:
            p, q = points[i], points[i + 1]
            return p[b] + (x - p[a]) * (q[b] - p[b]) / ((q[a] - p[a]) or 1)
    return points[-1][b]


def estimate_text(points: list, second: float, total: int) -> float:
    return min(max(_interpolate(points, second, 0, 1), 0.0), float(total))


def estimate_second(points: list, text: float, duration: float) -> float:
    return min(max(_interpolate(points, text, 1, 0), 0.0), float(duration))
