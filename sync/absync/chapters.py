"""Find an announced chapter ("Chapter 14") in the table of contents of an EPUB.

The narrator announces the chapters of the book. That is something else than the tracks or chapter marks of the audio
file: those often cut a book into dozens of short pieces whose numbers have nothing to do with the book.
"""
import re
from typing import Optional

from .epub import EpubIndex, norm_ws


def name_key(s: str) -> str:
    return re.sub(r"[\W_]+", "", (s or "").casefold())


def _number_words() -> dict:
    """1 to 99 in English and German, spelled without spaces and hyphens. Add your language here."""
    out = {}
    en = "one two three four five six seven eight nine".split()
    en_teen = "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
    en_ty = "twenty thirty forty fifty sixty seventy eighty ninety".split()
    de = "ein zwei drei vier fünf sechs sieben acht neun".split()
    de_teen = "zehn elf zwölf dreizehn vierzehn fünfzehn sechzehn siebzehn achtzehn neunzehn".split()
    de_ty = "zwanzig dreißig vierzig fünfzig sechzig siebzig achtzig neunzig".split()
    for i in range(1, 100):
        ten, one = divmod(i, 10)
        if i < 10:
            words = [en[i - 1], "eins" if i == 1 else de[i - 1]]
        elif i < 20:
            words = [en_teen[i - 10], de_teen[i - 10]]
        else:
            words = [en_ty[ten - 2] + (en[one - 1] if one else ""), (de[one - 1] + "und" if one else "") + de_ty[ten - 2]]
        for w in words:
            for v in (w, w.replace("ß", "ss"), w.replace("ü", "ue").replace("ö", "oe").replace("ß", "ss")):
                out[v] = i
    return out


NUMBER_WORDS = _number_words()
PREFIX = re.compile(r"^\s*(chapter|kapitel)\b[\s:.]*", re.I)
PART = re.compile(r"(part|book|teil|buch)\b", re.I)


def _value(s: str) -> Optional[int]:
    s = s.strip()
    if re.fullmatch(r"\d{1,2}", s):
        return int(s) or None
    if re.fullmatch(r"(?=.)(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})", s):
        v = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
        return sum(-v[c] if i + 1 < len(s) and v[c] < v[s[i + 1]] else v[c] for i, c in enumerate(s))
    return NUMBER_WORDS.get(re.sub(r"[\s-]+", "", s.casefold()))


def number(title: str) -> Optional[int]:
    """Chapter number in '14', 'Fourteen', 'Chapter Twenty-One', 'XIV', '3. The Storm', 'III The Storm'; else None."""
    s = PREFIX.sub("", title or "").strip()
    n = _value(s)
    if n is None:
        m = re.match(r"^([^\s:.)]+)\s*[:.)]\s+\S", s) or re.match(r"^([XVILC]+)\s+[^\W\d_]", s)
        n = _value(m.group(1)) if m else None
    return n


def start(epub: EpubIndex, i: int) -> float:
    """Text position of the heading. Only white space can come before the first paragraph."""
    s = epub.chapters[i].spine
    return float(epub.before(s) + epub.paragraphs[s][0][0])


def find(epub: EpubIndex, chapter: str) -> list:
    """Indexes of the matching entries: '#n' from a choice, a number in any spelling, or an exact name."""
    m = re.fullmatch(r"\s*#(\d+)\s*", chapter)
    if m:
        i = int(m.group(1))
        return [i] if i < len(epub.chapters) and epub.paragraphs[epub.chapters[i].spine] else []
    n, key = number(chapter), name_key(chapter)
    return [i for i, c in enumerate(epub.chapters)
            if epub.paragraphs[c.spine] and (number(c.title) == n if n is not None else name_key(c.title) == key)]


def volume(epub: EpubIndex, i: int) -> Optional[str]:
    """Novel inside an omnibus: the entry right before the closest 'Dramatis Personae' page above."""
    for j in range(i - 1, 0, -1):
        if name_key(epub.chapters[j].title) == "dramatispersonae":
            return epub.chapters[j - 1].title
    return None


def describe(epub: EpubIndex, i: int) -> dict:
    """One entry for a choice: where it is and how it begins."""
    c = epub.chapters[i]
    before = next((epub.chapters[j].title for j in range(i - 1, -1, -1) if number(epub.chapters[j].title) is None), None)
    book = volume(epub, i)
    at = epub.paragraphs[c.spine][0][0]
    out = {"choice": f"#{i}", "chapter": c.title}
    if book:
        out["book"] = book
    if before and before != book:
        out["part" if PART.match(before) else "after"] = before
    out["begins"] = norm_ws(epub.texts[c.spine][at:at + 110]).strip()
    return out


def candidates(epub: EpubIndex, chapter: str, audiobook_title: str = "") -> tuple[list, str]:
    """Entries for an announced chapter. In an omnibus only the novels named in the audiobook title count, otherwise a
    number that this novel does not have would match the only chapter with that number in another one."""
    hits = find(epub, chapter)
    if not audiobook_title or chapter.strip().startswith("#"):
        return hits, ""
    novels = {volume(epub, i) for i, c in enumerate(epub.chapters) if epub.paragraphs[c.spine] and number(c.title)}
    novels = {v for v in novels if v and name_key(v) in name_key(audiobook_title)}
    if not novels:
        return hits, ""
    return [i for i in hits if volume(epub, i) in novels], " (searched in " + ", ".join(sorted(novels)) + ")"
