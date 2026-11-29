"""The sync itself: audiobook position <-> reader position, always through the spoken words."""
import hashlib
import logging
import os
import re
import threading
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Optional

from . import align, chapters
from .chapters import name_key
from .clients import Audiobookshelf, CrossPointSync, SyncError, Transcriber
from .epub import EpubIndex, from_reader, to_reader
from .state import State

log = logging.getLogger("absync")

LANGUAGES = {"english": "en", "german": "de", "deutsch": "de", "french": "fr", "spanish": "es", "italian": "it", "dutch": "nl",
             "portuguese": "pt", "polish": "pl", "swedish": "sv", "danish": "da", "norwegian": "no", "finnish": "fi",
             "czech": "cs", "russian": "ru", "ukrainian": "uk", "turkish": "tr", "hungarian": "hu", "romanian": "ro"}
WINDOW, SAMPLE = 110.0, 45.0        # seconds of a finished transcript / of an excerpt transcribed on the spot
PAGE_CHARS = 540                    # used until the reader has reported how long its pages are


def clock(s: float) -> str:
    s = max(0, int(round(s)))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def when(ts) -> Optional[str]:
    return datetime.fromtimestamp(int(ts), timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M") if ts else None


def file_key(name: str) -> str:
    """File name without a trailing [id] in brackets: some shops add one, some downloads drop it."""
    stem = re.sub(r"\.epub$", "", name or "", flags=re.I)
    return unicodedata.normalize("NFC", re.sub(r"\s*\[[^\]]*\]\s*$", "", stem)).casefold()


def title_score(wanted: str, title: str) -> float:
    """1 equal, 0.95 equal apart from a series name, 0.9 one contains the other, else 0. Merely similar titles are
    usually other books ("The King's Gift", "The King's Legion"), so they do not count."""
    a, b = name_key(wanted), name_key(title)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    parts = lambda s: [k for k in map(name_key, re.split(r"\s*[:꞉]\s*|\s+[-–]\s+", s or "")) if k]
    pa, pb = parts(wanted), parts(title)
    # The last part of the wanted title counts. The first part only if the book has no other name, series have many volumes.
    if a in pb or b in pa or (len(pa) > 1 and len(pa[-1]) >= 4 and pa[-1] in pb):
        return 0.95
    return 0.9 if a in b or b in a else 0.0


class Config:
    def __init__(self, env=os.environ):
        self.ebooks = Path(env.get("EBOOKS_DIR", "/ebooks"))
        self.rewind_s = float(env.get("REWIND_SECONDS", "60"))
        self.rewind_pages = float(env.get("REWIND_PAGES", "1.5"))
        self.language = env.get("DEFAULT_LANGUAGE", "en")
        self.mode = env.get("TRANSCRIBE", "matched").lower()
        if self.mode not in ("matched", "all", "manual"):
            raise SystemExit("TRANSCRIBE must be matched, all or manual")


class Position:
    """Everything known about one book right now."""

    def __init__(self):
        self.book = self.pair = self.epub = self.item = self.reader = self.document = None
        self.second, self.duration, self.started, self.finished, self.changed = 0.0, 0.0, False, False, None
        self.page, self.anchors, self.line = PAGE_CHARS, [], []
        self.audio_moved = self.reader_moved = False


class SyncService:
    def __init__(self, abs_: Audiobookshelf, cps: CrossPointSync, transcriber: Transcriber, state: State, config: Config):
        self.abs, self.cps, self.transcriber, self.state, self.config = abs_, cps, transcriber, state, config
        self._cache: dict = {}
        self._epubs: dict = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------ books and files
    def _cached(self, key, seconds: int, make):
        hit = self._cache.get(key)
        if hit and hit[0] > monotonic():
            return hit[1]
        value = make()
        self._cache[key] = (monotonic() + seconds, value)
        if len(self._cache) > 400:
            self._cache = {k: v for k, v in self._cache.items() if v[0] > monotonic()}
        return value

    def books(self) -> list:
        books = self._cached("books", 120, self.abs.books)
        if not books:
            raise SyncError("Audiobookshelf has no audiobooks. Is the library scanned and the folder readable?")
        return books

    def item(self, item_id: str) -> dict:
        return self._cached(("item", item_id), 600, lambda: self.abs.item(item_id))

    def find_book(self, title: str) -> dict:
        scored = [(title_score(title, b["title"]), b) for b in self.books()]
        best = max(s for s, _ in scored)
        if best < 0.89:
            raise SyncError(f"There is no audiobook '{title}' in Audiobookshelf")
        hits = [b for s, b in scored if s == best]
        if len(hits) > 1:
            raise SyncError("Several audiobooks match, please be more precise: " + "; ".join(b["title"] for b in hits[:8]))
        return hits[0]

    def epub_files(self) -> list:
        try:
            return sorted(p.name for p in self.config.ebooks.iterdir() if p.is_file() and p.suffix.lower() == ".epub")
        except OSError:
            raise SyncError("The ebooks folder is not readable for the sync container")

    def epub(self, name: str) -> EpubIndex:
        path = self.config.ebooks / name
        try:
            st = path.stat()
            key = (name, st.st_size, st.st_mtime_ns)
            if key not in self._epubs:
                index = EpubIndex(path.read_bytes())
                while len(self._epubs) >= 3:
                    self._epubs.pop(next(iter(self._epubs)))
                self._epubs[key] = index
            return self._epubs[key]
        except FileNotFoundError:
            raise SyncError(f"The EPUB '{name}' is no longer in the ebooks folder")
        except SyncError:
            raise
        except Exception as e:
            raise SyncError(f"The EPUB '{name}' is not readable ({type(e).__name__})")

    def documents(self, epub_name: str) -> list:
        """Ids under which readers have reported this EPUB: CrossPoint uses the MD5 of the file name on the device."""
        ids = [b["document"] for b in self.cps.books() if b.get("filename") and file_key(b["filename"]) == file_key(epub_name)]
        for form in ("NFC", "NFD"):
            name = unicodedata.normalize(form, epub_name)
            ids += [hashlib.md5(n.encode()).hexdigest() for n in (name, re.sub(r"\.epub$", "", name, flags=re.I))]
        return list(dict.fromkeys(ids))

    def reader(self, epub: EpubIndex, epub_name: str):
        """Newest position of a real reader, the id it uses for the book, and its page length."""
        row = document = None
        for doc in self.documents(epub_name):
            for d in self.cps.devices(doc):
                if row is None or (d.get("timestamp") or 0) > (row.get("timestamp") or 0):
                    row, document = d, doc
        if row is None:
            return None, None, PAGE_CHARS
        percentage = float(row.get("percentage") or 0)
        position = row.get("position") or {}
        text = from_reader(epub, position, str(row.get("progress") or ""), percentage)
        page, pages, spine = PAGE_CHARS, int(position.get("pages") or 0), position.get("spine")
        if pages >= 8 and isinstance(spine, int) and 0 <= spine < len(epub.lengths):
            chars = epub.lengths[spine] / pages
            page = chars if 200 <= chars <= 2500 else PAGE_CHARS
        return ({"text": text, "percent": round(percentage * 100, 1), "chapter": epub.chapter_at(epub.spine_at(text)),
                 "device": row.get("device"), "changed": row.get("timestamp")}, document, page)

    def look(self, title: str) -> Position:
        l = Position()
        l.book = self.find_book(title)
        progress = self.abs.progress(l.book["id"])
        l.duration = float(progress.get("duration") or l.book["duration"] or 0)
        l.second = float(progress.get("currentTime") or 0)
        l.finished = bool(progress.get("isFinished"))
        l.started = bool(progress) and (l.second > 0 or l.finished)
        l.changed = (progress.get("lastUpdate") or 0) / 1000 or None
        l.pair = self.state.pair(l.book["id"])
        if l.pair:
            self._fill(l)
        return l

    def _fill(self, l: Position):
        l.epub = self.epub(l.pair["epub"])
        l.anchors = self.state.anchors(l.book["id"], l.epub.total)
        l.line = align.line(l.duration, l.epub.total, l.anchors)
        l.reader, l.document, l.page = self.reader(l.epub, l.pair["epub"])
        # A place the last sync has set is not news. The reader reports the top of a page, up to one page earlier.
        l.audio_moved = l.started and not (l.pair["set_second"] is not None and abs(l.second - l.pair["set_second"]) <= 5)
        if l.reader:
            set_text = l.pair["set_text"]
            d = None if set_text is None else l.reader["text"] - set_text
            l.reader_moved = d is None or not (-1.2 * l.page <= d <= 0.3 * l.page)

    # ------------------------------------------------------------ spoken words
    def language(self, item: dict) -> str:
        s = (item.get("language") or "").strip().casefold()
        return LANGUAGES.get(s) or (s[:2] if re.fullmatch(r"[a-z]{2}([-_][a-z]{2,4})?", s) else self.config.language)

    def words(self, item_id: str, second: float, lead: float = 40.0):
        """Words spoken around a second, and where that second is inside the excerpt."""
        item = self.item(item_id)
        start = max(0.0, second - max(lead, 45.0))
        end = min(start + WINDOW, item["duration"])
        if end - start >= 20:
            words = self.transcriber.transcript(item_id, start, end)
            if words is not None:
                return [(w, s - start, e - start) for w, s, e in words], second - start
        t0, length, path = next((t for t in reversed(item["tracks"]) if t[0] <= second + 0.01), item["tracks"][0])
        inside = min(max(second - t0, 0.0), length)
        at = max(0.0, min(inside - lead, length - SAMPLE))
        duration = min(SAMPLE, length - at)
        if duration < 8:
            raise SyncError("The audio file is too short at this place")
        words = self._cached(("sample", item_id, int(t0 + at)), 900,
                             lambda: self.transcriber.sample(path, at, duration, self.language(item)))
        return [tuple(w) for w in words], inside - at

    def text_of(self, l: Position) -> Optional[int]:
        """Text position of the audiobook position."""
        guess = align.estimate_text(l.line, l.second, l.epub.total)
        for second in (l.second, max(0.0, l.second - 60)):
            words, inside = self.words(l.book["id"], min(second, l.duration))
            p = align.text_at(l.epub, words, inside, guess)
            if p is not None:
                return int(min(p + (l.second - second) * align.CHARS_PER_SECOND, l.epub.total))
        return None

    def second_of(self, l: Position, text: float):
        """Second at which a text position is spoken, plus the places found on the way."""
        anchors, found = list(l.anchors), []
        t = align.estimate_second(l.line, text, l.duration)
        for _ in range(8):
            t = min(max(t, 0.0), l.duration)
            words, inside = self.words(l.book["id"], t, 15.0)
            pairs = align.align(l.epub, words, text)
            if not pairs:
                t += 40
                continue
            s = align.second_at(pairs, text)
            if s is not None:
                second = t - inside + s
                found.append((second, int(text)))
                return second, found
            s, p = min(pairs, key=lambda x: abs(x[1] - text))
            here = t - inside + s
            found.append((here, p))
            anchors = [a for a in anchors if abs(a[0] - here) > 20] + [(here, p)]
            gap = (text - p) / align.CHARS_PER_SECOND
            t = here + gap if abs(gap) <= 120 else align.estimate_second(align.line(l.duration, l.epub.total, anchors), text, l.duration)
        return None, found

    def track_mark(self, item_id: str, second: float) -> Optional[str]:
        """Chapter mark of the audio file, for jumping there by hand. Not the chapter of the book."""
        marks = self.item(item_id)["marks"]
        i = next((i for i in reversed(range(len(marks))) if marks[i][0] <= second + 0.5), None)
        if i is None:
            return None
        a, b, name = marks[i]
        return f"mark {i + 1} of {len(marks)}" + (f" ({name})" if name else "") + f", at {clock(second - a)} of {clock(b - a)}"

    # ------------------------------------------------------------ which EPUB belongs to which audiobook
    def suggest(self, book: dict) -> dict:
        """Find the EPUB by listening: a stretch in the middle of the audiobook has to occur in its text."""
        files = self.epub_files()
        if not files:
            raise SyncError("The ebooks folder is empty")
        duration = self.item(book["id"])["duration"]
        files.sort(key=lambda f: -title_score(book["title"], file_key(f)))
        for share in (0.4, 0.6):
            second = duration * share
            words, inside = self.words(book["id"], second)
            for f in files:
                p = align.text_at(self.epub(f), words, inside)
                if p is not None:
                    return {"epub": f, "anchor": (second, p)}
        raise SyncError(f"None of the {len(files)} EPUBs in the ebooks folder contains the text of '{book['title']}'. "
                        "Put the EPUB there, with the same file name as on the reader")

    def _paired(self, title: str, accept_match: bool, actor: str):
        """Position of a paired book, or the question whether the suggested EPUB is right."""
        l = self.look(title)
        if l.pair:
            return l, None
        s = self._cached(("suggest", l.book["id"]), 1800, lambda: self.suggest(l.book))
        if not accept_match:
            return l, {"audiobook": l.book["title"], "suggested_epub": s["epub"], "preview": True,
                       "next_step": "The spoken text was found in this EPUB. Ask the user, then repeat with accept_match=true"}
        self.state.add_pair(l.book["id"], l.book["title"], s["epub"])
        self.state.add_anchors(l.book["id"], [s["anchor"]], self.epub(s["epub"]).total)
        self.state.audit(actor, "pair", {"audiobook": l.book["title"], "epub": s["epub"]})
        return self.look(title), None

    # ------------------------------------------------------------ what the tools call
    def status(self, title: str) -> dict:
        with self._lock:
            l = self.look(title)
            out = {"audiobook": l.book["title"], "position": None}
            if l.started:
                out["position"] = {"time": clock(l.second), "duration": clock(l.duration), "finished": l.finished,
                                   "percent": round(l.second / l.duration * 100, 1) if l.duration else 0, "changed": when(l.changed)}
            if not l.pair:
                out["epub"] = None
                out["hint"] = "Not paired with an EPUB yet. A sync preview looks for the right one"
                return out
            out["epub"] = l.pair["epub"]
            out["reader"] = {k: l.reader[k] for k in ("percent", "chapter", "device")} | {"changed": when(l.reader["changed"])} if l.reader else None
            if l.started and not l.finished:
                out["position"]["audio_file_mark"] = self.track_mark(l.book["id"], l.second)
                p = self.text_of(l)
                if p is None:
                    out["hint"] = "The place in the audiobook could not be found in the EPUB with certainty"
                else:
                    out["position"]["chapter"] = l.epub.chapter_at(l.epub.spine_at(p))
                    out["position"]["text"] = l.epub.excerpt(p)
                    if l.reader:
                        out["audiobook_ahead_by_pages"] = round((p - l.reader["text"]) / l.page, 1)
            if l.reader:
                out["listened_since_last_sync"], out["read_since_last_sync"] = l.audio_moved, l.reader_moved
            return out

    def to_reader(self, title: str, confirm: bool = False, accept_match: bool = False, actor: str = "cli") -> dict:
        """Audiobook position -> reader."""
        with self._lock:
            l, question = self._paired(title, accept_match, actor)
            if question:
                return question
            if not l.started:
                raise SyncError("Audiobookshelf has no position for this audiobook yet")
            if l.finished:
                raise SyncError("The audiobook is marked as finished in Audiobookshelf")
            if not l.audio_moved:
                raise SyncError("Nothing to do: the audiobook is still where the last sync put it. Without listening on, the "
                                "rewind would add up. Just read on")
            p = self.text_of(l)
            if p is None:
                raise SyncError("The spoken words were not found in the EPUB with certainty, nothing written. Is it the same "
                                "edition and language? In the credits there is nothing to find, listen on for some minutes")
            target_text = max(0.0, p - self.config.rewind_pages * l.page)
            target = to_reader(l.epub, target_text)
            out = {"audiobook": l.book["title"], "epub": l.pair["epub"], "direction": "to_reader",
                   "listened_until": {"time": clock(l.second), "text": l.epub.excerpt(p)},
                   "new_on_reader": {"chapter": l.epub.chapter_at(target["position"]["spine"]),
                                     "percent": round(target["percentage"] * 100, 1), "text": l.epub.excerpt(target_text),
                                     "rewind": f"{self.config.rewind_pages:g} pages before the place in the audiobook"}}
            warnings = []
            if l.reader:
                if l.reader_moved and (l.reader["changed"] or 0) > (l.changed or 0):
                    warnings.append("the reader was used after the audiobook")
                self._reader_warnings(l, p, warnings)
            return self._write_reader(l, out, target, target_text, warnings, confirm, actor, anchors=[(l.second, p)])

    def to_chapter(self, title: str, chapter: str, confirm: bool = False, actor: str = "cli") -> dict:
        """Beginning of a chapter the narrator has announced -> reader. Without transcription and without rewind."""
        with self._lock:
            l = None
            try:
                l = self.look(title)
            except SyncError as e:
                log.info("no audiobook for '%s': %s", title, e)
            if not (l and l.pair):                      # an EPUB is enough here
                scored = [(title_score(title, file_key(f)), f) for f in self.epub_files()]
                best = max((s for s, _ in scored), default=0)
                hits = [f for s, f in scored if s == best]
                if best < 0.89:
                    raise SyncError(f"There is no EPUB with the title '{title}'. If it is inside an omnibus, sync it once normally first")
                if len(hits) > 1:
                    raise SyncError("Several EPUBs match, please be more precise: " + "; ".join(hits[:8]))
                l = Position()
                l.book, l.pair = {"id": None, "title": re.sub(r"\s*(\[[^\]]*\])?\.epub$", "", hits[0], flags=re.I)}, {"epub": hits[0]}
                l.epub = self.epub(hits[0])
                l.reader, l.document, l.page = self.reader(l.epub, hits[0])
            hits, where = chapters.candidates(l.epub, chapter, l.book["title"] if l.book["id"] else "")
            out = {"audiobook": l.book["title"], "epub": l.pair["epub"], "direction": "to_reader", "kind": "announced chapter"}
            if not hits:
                raise SyncError(f"Chapter '{chapter}' is not in the EPUB{where}, nothing written. It has to be the chapter the narrator "
                                "announces, not the number shown by the audiobook app. Chapters: "
                                + " / ".join(c.title for c in l.epub.chapters)[:800])
            if len(hits) > 1:
                return {**out, "preview": True, "choices": [chapters.describe(l.epub, i) for i in hits],
                        "next_step": "The chapter exists several times. Ask the user, then pass the value of choice, for example #12"}
            p = chapters.start(l.epub, hits[0])
            target = to_reader(l.epub, p)
            out["new_on_reader"] = {**{k: v for k, v in chapters.describe(l.epub, hits[0]).items() if k not in ("choice", "after")},
                                    "percent": round(target["percentage"] * 100, 1), "rewind": "none, exactly the beginning of the chapter"}
            warnings = []
            if l.book["id"] and l.started and not l.finished and l.anchors:
                s, q = min(l.anchors, key=lambda a: abs(a[0] - l.second))
                rough = q + (l.second - s) * align.CHARS_PER_SECOND
                tolerance = max(15 * l.page, abs(l.second - s) * align.CHARS_PER_SECOND * 0.1)
                if abs(p - rough) > tolerance:
                    warnings.append(f"the chapter begins about {abs(p - rough) / l.page:.0f} pages {'after' if p > rough else 'before'} the "
                                    "audiobook position. Is it the announced chapter or the number from the app? Ask before writing")
            if l.reader:
                self._reader_warnings(l, p, warnings)
            return self._write_reader(l, out, target, p, warnings, confirm, actor)

    def _reader_warnings(self, l: Position, text: float, warnings: list):
        pages = (text - l.reader["text"]) / l.page
        if pages < -1:
            warnings.append(f"this is {-pages:.0f} pages before the place on the reader")
        elif pages > 60:
            warnings.append(f"large jump on the reader: {pages:.0f} pages ahead")

    def _write_reader(self, l, out, target, text, warnings, confirm, actor, anchors=()):
        if l.reader:
            out["reader_before"] = {"chapter": l.reader["chapter"], "percent": l.reader["percent"], "changed": when(l.reader["changed"])}
            if text < l.reader["text"]:
                out["hint"] = "The target is before the place on the reader: choose Apply Remote there. With sync behavior Smart the reader would upload its own place instead"
        else:
            out["hint"] = "The reader has never reported this book. Open it there and run Sync Progress once, then sync again"
        if warnings:
            out["warnings"] = warnings
        if not confirm:
            return {**out, "preview": True}
        if not l.document:
            raise SyncError("Nothing written: the reader has never reported this book, so its id is unknown. Open it on the reader, "
                            "run Sync Progress once and try again")
        self.cps.write(l.document, target)
        if l.book["id"]:
            self.state.remember(l.book["id"], text=text)
            self.state.add_anchors(l.book["id"], list(anchors), l.epub.total)
        self.state.audit(actor, "to_reader", {"audiobook": l.book["title"], "target": out["new_on_reader"], "warnings": warnings})
        return {**out, "done": True, "next_step": "On the reader, inside the book: Sync Progress (if asked: Apply Remote)"}

    def to_audiobook(self, title: str, confirm: bool = False, accept_match: bool = False, actor: str = "cli") -> dict:
        """Reader position -> audiobook."""
        with self._lock:
            l, question = self._paired(title, accept_match, actor)
            if question:
                return question
            if not l.reader:
                raise SyncError("The reader has not reported a position for this book yet. Run Sync Progress there")
            if not l.reader_moved:
                raise SyncError("Nothing to do: the reader is still where the last sync put it. Without reading on, the rewind would "
                                "add up. Just listen on")
            second, found = self.second_of(l, l.reader["text"])
            if second is None:
                raise SyncError("The place on the reader was not found in the audiobook with certainty, nothing written. Is it in the "
                                "front or back matter? Otherwise turn one page, Sync Progress, and try again")
            start = max(0.0, second - self.config.rewind_s)
            if l.duration and start > l.duration - 15:
                raise SyncError("The place is at the very end, the audiobook would be marked as finished. Please set it in the app")
            out = {"audiobook": l.book["title"], "epub": l.pair["epub"], "direction": "to_audiobook",
                   "read_until": {"chapter": l.reader["chapter"], "percent": l.reader["percent"], "text": l.epub.excerpt(l.reader["text"]),
                                  "time": clock(second)},
                   "new_in_audiobook": {"time": clock(start), "percent": round(start / l.duration * 100, 1) if l.duration else 0,
                                        "audio_file_mark": self.track_mark(l.book["id"], start),
                                        "rewind": f"{self.config.rewind_s:g} seconds before the place on the reader"}}
            warnings = []
            if l.started:
                out["audiobook_before"] = {"time": clock(l.second), "finished": l.finished, "changed": when(l.changed)}
                if l.audio_moved and (l.changed or 0) > (l.reader["changed"] or 0):
                    warnings.append("the audiobook was used after the reader")
                if second - l.second < -60:
                    warnings.append(f"this is {clock(l.second - second)} before the place in the audiobook")
                elif second - l.second > 5400:
                    warnings.append(f"large jump in the audiobook: {clock(second - l.second)} ahead")
            if warnings:
                out["warnings"] = warnings
            if not confirm:
                return {**out, "preview": True}
            self.abs.set_progress(l.book["id"], start, l.duration)
            self.state.remember(l.book["id"], second=round(start, 1))
            self.state.add_anchors(l.book["id"], found, l.epub.total)
            self.state.audit(actor, "to_audiobook", {"audiobook": l.book["title"], "target": out["new_in_audiobook"], "warnings": warnings})
            return {**out, "done": True, "next_step": "Open the audiobook again in the app. If it was still loaded in the player while "
                    "the place was set, some apps play their old place and write it back (see the README)"}

    # ------------------------------------------------------------ transcription in advance
    def jobs(self) -> list:
        """Audiobooks to transcribe, in this order: by hand, paired, then everything the mode asks for."""
        books = {b["id"]: b for b in self.books() if not b["missing"]}
        ids = [w["item_id"] for w in self.state.wanted()] + [p["item_id"] for p in self.state.pairs()]
        if self.config.mode == "all":
            ids += sorted(books, key=lambda i: books[i]["title"].casefold())
        elif self.config.mode == "matched":
            names = [file_key(f) for f in self.epub_files()]
            ids += [i for i, b in sorted(books.items(), key=lambda x: x[1]["title"].casefold())
                    if any(title_score(n, b["title"]) >= 0.95 for n in names)]
        out = []
        for i in dict.fromkeys(ids):
            if i not in books:
                continue
            try:
                item = self.item(i)
            except SyncError:
                continue
            if item["duration"] > 60:
                out.append({"id": i, "title": books[i]["title"], "language": self.language(item), "duration": round(item["duration"], 2),
                            "tracks": [list(t) for t in item["tracks"]]})
        return out

    def push_jobs(self) -> int:
        jobs = self.jobs()
        self.transcriber.queue(jobs)
        return len(jobs)

    def transcription(self) -> dict:
        d = self.transcriber.status()
        jobs = d.get("jobs", [])
        open_ = [j for j in jobs if j["percent"] < 99.9]
        now = d.get("now") or {}
        hours = d.get("hours_left")
        return {"audiobooks": len(jobs), "finished": [j["title"] for j in jobs if j["percent"] >= 99.9],
                "running": next(({"title": j["title"], "percent": j["percent"]} for j in open_ if j["id"] == now.get("id")), None),
                "paused_because_of": now.get("paused"), "cpu_celsius": d.get("cpu_celsius"), "speed": d.get("speed"),
                "next": [j["title"] for j in open_ if j["id"] != now.get("id")][:5],
                "errors": [f"{j['title']}: {j['error']}" for j in open_ if j.get("error")][:5],
                "audio_hours_left": d.get("audio_hours_left"), "days_left": round(hours / 24, 1) if hours else None}

    def transcription_add(self, title: str, first: bool = False, actor: str = "cli") -> dict:
        with self._lock:
            b = self.find_book(title)
            self.state.want(b["id"], b["title"], first)
            self.state.audit(actor, "transcription_add", {"audiobook": b["title"], "first": first})
            return {"added": b["title"], "audiobooks": self.push_jobs()}

    def transcription_remove(self, title: str, actor: str = "cli") -> dict:
        with self._lock:
            b = self.find_book(title)
            there = self.state.unwant(b["id"])
            self.state.audit(actor, "transcription_remove", {"audiobook": b["title"]})
            return {"removed": b["title"] if there else None, "audiobooks": self.push_jobs(),
                    **({} if there else {"hint": "It was not on the manual list"})}

    def unpair(self, title: str, actor: str = "cli") -> dict:
        with self._lock:
            b = self.find_book(title)
            p = self.state.pair(b["id"])
            if not p:
                raise SyncError(f"'{b['title']}' is not paired with an EPUB")
            self.state.remove_pair(b["id"])
            self._cache.pop(("suggest", b["id"]), None)
            self.state.audit(actor, "unpair", {"audiobook": b["title"], "epub": p["epub"]})
            return {"audiobook": b["title"], "unpaired_from": p["epub"]}

    def list_books(self, query: str = "") -> dict:
        pairs = {p["item_id"]: p["epub"] for p in self.state.pairs()}
        key = name_key(query)
        hits = [b for b in self.books() if not key or key in name_key(b["title"]) or key in name_key(b["author"])]
        return {"audiobooks": len(hits), "epubs": len(self.epub_files()),
                "books": [{"title": b["title"], "author": b["author"], "hours": round(b["duration"] / 3600, 1), "epub": pairs.get(b["id"])}
                          for b in sorted(hits, key=lambda b: (b["id"] not in pairs, b["title"].casefold()))[:60]]}


def build(env=os.environ) -> SyncService:
    return SyncService(Audiobookshelf(env.get("ABS_URL", "http://audiobookshelf:80")),
                       CrossPointSync(env.get("CROSSPOINT_URL", "http://crosspoint-sync:8080"), env.get("CROSSPOINT_USER", "")),
                       Transcriber(env.get("TRANSCRIBER_URL", "http://transcriber:8798")),
                       State(env.get("DB_PATH", "/data/sync.db")), Config(env))
