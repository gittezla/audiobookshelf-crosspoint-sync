"""EPUB positions, alignment of spoken words, announced chapters, titles."""
import random

import pytest

from absync import align, chapters
from absync.epub import EpubIndex, from_reader, to_reader
from absync.service import clock, file_key, title_score
from conftest import RATE, make_epub, narration


def test_toc_from_nav_and_ncx():
    for nav in (True, False):
        e = EpubIndex(make_epub(3, nav=nav))
        assert [c.title for c in e.chapters][:4] == ["Title Page", "Prologue", "One", "Two"]
        assert e.chapter_at(3) == "Two"
        assert e.total == sum(e.lengths) and len(e.texts) == 11


def test_reader_position_round_trip(book):
    rnd = random.Random(2)
    for _ in range(600):
        p = rnd.uniform(0, book.total - 1)
        t = to_reader(book, p)
        assert len(t["position"].get("xpath", "").encode()) <= 120
        back = from_reader(book, t["position"], "", t["percentage"])
        start = book.paragraph_at(book.spine_at(p), p - book.before(book.spine_at(p)))
        outside = start is None or p - book.before(book.spine_at(p)) < start[0]
        assert abs(back - p) <= (40 if outside else 3)


def test_position_without_xpath_and_percentage_only(book):
    t = to_reader(book, book.total * 0.5)
    pos = {k: v for k, v in t["position"].items() if k != "xpath"}
    assert abs(from_reader(book, pos, "", t["percentage"]) - book.total * 0.5) < 1500
    assert abs(from_reader(book, None, "", t["percentage"]) - book.total * 0.5) < 1500


def test_plain_kosync_xpointer(book):
    t = to_reader(book, book.total * 0.3)
    assert abs(from_reader(book, None, t["position"]["xpath"], 0.9) - book.total * 0.3) <= 40


def test_broken_xhtml_is_still_readable():
    import io
    import zipfile
    src, out = zipfile.ZipFile(io.BytesIO(make_epub(3))), io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for n in src.namelist():
            data = src.read(n)
            z.writestr(n, data.replace(b"</section>", b"") if n.endswith("c4.xhtml") else data)
    e = EpubIndex(out.getvalue())
    assert e.lengths[4] > 1000 and not e.paragraphs[4]
    assert "xpath" not in to_reader(e, e.before(4) + 500)["position"]


@pytest.mark.parametrize("errors,at_least", [(0.0, 60), (0.25, 60), (0.35, 58), (0.6, 0)])
def test_places_are_found_despite_recognition_errors_and_never_wrong(book, errors, at_least):
    words, duration = narration(book, 5, errors)
    rnd, hits = random.Random(1), 0
    for _ in range(60):
        t = rnd.uniform(80, duration - 120)
        part = [(w, s - t + 45, e - t + 45) for w, s, e in words if t - 45 <= s < t + 65]
        p = align.text_at(book, part, 45.0)
        if p is not None:
            hits += 1
            assert abs(p - (t - 20) * RATE) < 60
    assert hits >= at_least


def test_second_at_is_the_time_of_the_word(book):
    words, duration = narration(book, 5, 0.25)
    rnd = random.Random(3)
    for _ in range(40):
        t = rnd.uniform(80, duration - 120)
        part = [(w, s - t + 45, e - t + 45) for w, s, e in words if t - 45 <= s < t + 65]
        s = align.second_at(align.align(book, part), (t - 20) * RATE)
        assert s is not None and abs(s - 45) < 5


def test_another_book_is_never_found(book):
    words, duration = narration(EpubIndex(make_epub(99)), 5, 0.1)
    for t in range(100, int(duration) - 150, 200):
        assert align.text_at(book, [(w, s - t, e - t) for w, s, e in words if t <= s < t + 110], 50.0) is None


def test_repeated_text_is_not_guessed():
    e = EpubIndex(make_epub(4, ["A", "B", "C"], 600))
    e.texts[2], e.lengths[2] = e.texts[1], e.lengths[1]
    e.total = sum(e.lengths)
    words = [(m.group(0), i * 0.4, i * 0.4 + 0.2) for i, m in enumerate(list(align.WORD.finditer(e.texts[1]))[100:250])]
    assert align.align(e, words) is None


def test_too_few_words(book):
    assert align.align(book, [("hello", 0, 1)] * 5) is None
    assert align.align(book, []) is None


@pytest.mark.parametrize("text,n", [
    ("14", 14), ("Fourteen", 14), ("Chapter Fourteen", 14), ("chapter 14", 14), ("XIV", 14), ("Chapter Twenty-One", 21), ("Vierzehn", 14),
    ("Kapitel einundzwanzig", 21), ("dreissig", 30), ("fuenf", 5), ("3. The Storm", 3), ("III The Storm", 3), ("99", 99),
    ("Prologue", None), ("Part Two", None), ("MIX", None), ("0", None), ("", None), ("100", None), ("Interlude I", None)])
def test_chapter_numbers(text, n):
    assert chapters.number(text) == n


def test_chapter_start_is_the_heading(book):
    i = chapters.find(book, "chapter 4")[0]
    p = chapters.start(book, i)
    assert book.texts[book.chapters[i].spine].strip().startswith("Four")
    t = to_reader(book, p)
    assert t["position"]["spine"] == book.chapters[i].spine and t["position"]["page"] == 0
    assert "/text()[" in t["position"]["xpath"]
    assert chapters.find(book, "prologue") and not chapters.find(book, "Chapter 40") and chapters.find(book, f"#{i}") == [i]


def test_omnibus_only_searches_the_novel():
    e = EpubIndex(make_epub(5, ["Cover", "FIRST BOOK", "Dramatis Personae", "One", "Two", "Three",
                                "SECOND BOOK", "Dramatis Personae", "One", "Two"], 200))
    assert len(chapters.candidates(e, "2")[0]) == 2
    assert chapters.candidates(e, "2", "Second Book: A Novel")[0] == [9]
    assert chapters.candidates(e, "3", "Second Book: A Novel")[0] == []
    assert chapters.describe(e, 4)["book"] == "FIRST BOOK"


@pytest.mark.parametrize("wanted,title,score", [
    ("The Storm", "The Storm", 1), ("Series 3: The Storm", "The Storm", 0.95), ("The Storm", "The Storm: Series 3", 0.95),
    ("the storm!", "The Storm", 1), ("Storm", "The Storm", 0.9), ("The Storms Gift", "The Storms Legion", 0), ("", "x", 0)])
def test_titles(wanted, title, score):
    assert title_score(wanted, title) == score


def test_file_key_and_clock():
    assert file_key("Book [0a1b2c3d-4e5f].epub") == file_key("Book.EPUB") == "book"
    assert file_key("Book 2.epub") != file_key("Book.epub")
    assert clock(14663) == "4:04:23" and clock(-5) == "0:00:00"
