"""Synthetic books and fake services, so the tests need neither audiobooks nor a running installation."""
import hashlib
import io
import json
import random
import sys
import threading
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "sync"), str(ROOT / "transcriber"), str(ROOT / "tests")]

from absync.align import WORD                                                       # noqa: E402
from absync.clients import Audiobookshelf, CrossPointSync, Transcriber              # noqa: E402
from absync.epub import EpubIndex                                                   # noqa: E402
from absync.service import Config, SyncService                                      # noqa: E402
from absync.state import State                                                      # noqa: E402

RATE = 14.5         # characters per second of the fake narrator


def vocabulary(rnd, n=1800):
    syllables = "ka lo mi ren tas vu dor el fin gra ho ist jun ko lan mor nes or pel qua rin sol tur und vel wen xa yor zet äl öm üß".split()
    return sorted({"".join(rnd.choice(syllables) for _ in range(rnd.randint(1, 4))) for _ in range(n)})


def paragraph(rnd, words, n):
    """Valid XHTML with everything that makes positions hard: nested tags, entities, line breaks and runs of blanks."""
    out = []
    for i in range(n):
        w = rnd.choice(words)
        r = rnd.random()
        if r < 0.04:
            w = f"<em>{w} {rnd.choice(words)}</em>"
        elif r < 0.06:
            w = f'<span class="x">{w}<b>{rnd.choice(words)}</b></span>'
        elif r < 0.08:
            w += "&nbsp;&amp;"
        out.append(w + rnd.choice([" "] * 12 + ["\n   ", "  ", ", ", ". "]))
    return f"<p>{''.join(out)}</p>"


def make_epub(seed, titles=None, words_per_chapter=1500, nav=True):
    rnd = random.Random(seed)
    words = vocabulary(rnd)
    titles = titles or ["Title Page", "Prologue"] + ["One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight"] + ["Epilogue"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("META-INF/container.xml", '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                   '<rootfile full-path="OEBPS/content.opf"/></rootfiles></container>')
        items, spine = [], []
        for i, t in enumerate(titles):
            body = f'<section><div>\n<h1><a id="a{i}"/>{t}</h1>\n'
            left = 12 if i == 0 else words_per_chapter
            while left > 0:
                n = min(left, rnd.randint(20, 120))
                body += paragraph(rnd, words, n) + "\n"
                left -= n
            z.writestr(f"OEBPS/text/c{i}.xhtml", f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>x</title></head>'
                       f'<body>{body}</div></section></body></html>')
            items.append(f'<item id="c{i}" href="text/c{i}.xhtml" media-type="application/xhtml+xml"/>')
            spine.append(f'<itemref idref="c{i}"/>')
        if nav:
            z.writestr("OEBPS/nav.xhtml", '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>'
                       '<nav epub:type="toc"><ol>' + "".join(f'<li><a href="text/c{i}.xhtml#a{i}">{t}</a></li>' for i, t in enumerate(titles))
                       + "</ol></nav></body></html>")
            items.append('<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>')
        else:
            z.writestr("OEBPS/toc.ncx", '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>' + "".join(
                f'<navPoint><navLabel><text>{t}</text></navLabel><content src="text/c{i}.xhtml"/></navPoint>' for i, t in enumerate(titles))
                + "</navMap></ncx>")
            items.append('<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>')
        z.writestr("OEBPS/content.opf", '<package xmlns="http://www.idpf.org/2007/opf"><manifest>' + "".join(items)
                   + f'</manifest><spine{"" if nav else " toc=" + chr(34) + "ncx" + chr(34)}>' + "".join(spine) + "</spine></package>")
    return buf.getvalue()


def narration(epub: EpubIndex, seed=1, errors=0.25, intro=20.0):
    """What a speech recognition hears: every word with its time, a share of them wrong, some lost, some made up."""
    rnd, out, base, words = random.Random(seed), [], 0, []
    for text, n in zip(epub.texts, epub.lengths):
        words += [(m.group(0), base + m.start()) for m in WORD.finditer(text)]
        base += n
    for w, p in words:
        t = intro + p / RATE
        r = rnd.random()
        if r < errors * 0.6:
            out.append([rnd.choice(words)[0], round(t, 2), round(t + 0.2, 2)])
        elif r < errors * 0.8:
            pass
        elif r < errors:
            out += [[w, round(t, 2), round(t + 0.1, 2)], ["hm", round(t + 0.1, 2), round(t + 0.2, 2)]]
        else:
            out.append([w + rnd.choice(["", "", ",", "."]), round(t, 2), round(t + 0.3, 2)])
    return out, intro + base / RATE + 10


class Server:
    """HTTP server with a routing function: (method, path, query, body, headers) -> (status, json or text)."""

    def __init__(self, route):
        self.calls = []

        class H(BaseHTTPRequestHandler):
            def handle_any(inner):
                u = urllib.parse.urlparse(inner.path)
                n = int(inner.headers.get("Content-Length") or 0)
                body = json.loads(inner.rfile.read(n)) if n else None
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                self.calls.append((inner.command, urllib.parse.unquote(u.path), q, body))
                code, data = route(inner.command, urllib.parse.unquote(u.path), q, body, inner.headers)
                raw = data.encode() if isinstance(data, str) else json.dumps(data).encode()
                inner.send_response(code)
                inner.send_header("Content-Length", str(len(raw)))
                inner.end_headers()
                inner.wfile.write(raw)
            do_GET = do_PUT = do_PATCH = handle_any

            def log_message(inner, *a):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def written(self):
        return [c for c in self.calls if c[0] != "GET"]

    def close(self):
        self.http.shutdown()
        self.http.server_close()


class World:
    """One installation: audiobooks, EPUBs, a reader, and the real service talking to fake servers."""

    def __init__(self, path: Path):
        self.ebooks = path / "ebooks"
        self.ebooks.mkdir()
        self.audio, self.progress, self.devices, self.names = {}, {}, {}, {}
        self.transcribed, self.sampled, self.jobs = {}, [], None
        self.abs = Server(self._abs)
        self.cps = Server(self._cps)
        self.tr = Server(self._tr)
        self.state = State(str(path / "sync.db"))
        self.restart()

    def restart(self, **env):
        self.service = SyncService(Audiobookshelf(self.abs.url, lambda: "abs-token"), CrossPointSync(self.cps.url, "me", lambda: "pw"),
                                   Transcriber(self.tr.url), self.state, Config({"EBOOKS_DIR": str(self.ebooks), **env}))

    def add(self, item_id, title, epub_bytes=None, file=None, seed=1, errors=0.25, language="English", done=True):
        epub = EpubIndex(epub_bytes or make_epub(seed))
        words, duration = narration(epub, seed, errors)
        half = duration * 0.55
        self.audio[item_id] = {"title": title, "words": words, "duration": duration, "language": language, "epub": epub,
                               "tracks": [(0.0, half, f"/audiobooks/{item_id}/1.mp3"), (half, duration - half, f"/audiobooks/{item_id}/2.mp3")]}
        self.transcribed[item_id] = duration if done is True else float(done)
        if file:
            (self.ebooks / file).write_bytes(epub_bytes or make_epub(seed))
        return epub

    def listen(self, item_id, second, changed=1000):
        self.progress[item_id] = {"currentTime": second, "duration": self.audio[item_id]["duration"], "lastUpdate": changed * 1000}

    def read(self, name, row):
        """A reader uploads its position."""
        doc = hashlib.md5(name.encode()).hexdigest()
        self.names[doc] = name
        self.devices.setdefault(doc, [])
        self.devices[doc] = [d for d in self.devices[doc] if d["device_id"] != row.get("device_id", "reader")]
        self.devices[doc].insert(0, {"device": "CrossPoint", "device_id": "reader", "timestamp": 2000, **row})
        return doc

    def _abs(self, method, path, q, body, headers):
        if headers.get("Authorization") != "Bearer abs-token":
            return 401, {}
        p = path.removeprefix("/api/").split("/")
        if p[0] == "libraries" and len(p) == 1:
            return 200, {"libraries": [{"id": "lib", "mediaType": "book"}, {"id": "pod", "mediaType": "podcast"}]}
        if p[0] == "libraries":
            return 200, {"results": [{"id": i, "media": {"duration": a["duration"], "metadata": {"title": a["title"], "authorName": "A. Author"}}}
                                     for i, a in self.audio.items()]}
        if p[0] == "items" and p[1] in self.audio:
            a = self.audio[p[1]]
            return 200, {"media": {"metadata": {"language": a["language"]},
                                   "tracks": [{"startOffset": s, "duration": d, "metadata": {"path": f}} for s, d, f in a["tracks"]],
                                   "chapters": [{"start": s, "end": s + 300, "title": f"Chapter {i}"}
                                                for i, s in enumerate(range(0, int(a["duration"]), 300), 1)]}}
        if p[:2] == ["me", "progress"]:
            if method == "PATCH":
                self.progress.setdefault(p[2], {}).update(body)
                self.progress[p[2]]["lastUpdate"] = 9_000_000
                return 200, "OK"
            return (200, self.progress[p[2]]) if p[2] in self.progress else (404, "Not Found")
        return 404, {}

    def _cps(self, method, path, q, body, headers):
        if headers.get("x-auth-user") != "me" or headers.get("x-auth-key") != hashlib.md5(b"pw").hexdigest():
            return 401, {"error": "unauthorized"}
        p = path.removeprefix("/api/v1/").split("/")
        if method == "PUT":
            self.devices.setdefault(body["document"], []).insert(0, {**body, "timestamp": 9000})
            return 200, {}
        if len(p) == 1:
            return 200, {"items": [{"document": d, "filename": n} for d, n in self.names.items()], "next": None}
        return (200, {"devices": self.devices[p[1]]}) if p[1] in self.devices else (404, {})

    def _tr(self, method, path, q, body, headers):
        if path == "/jobs":
            self.jobs = body
            return 200, {"jobs": len(body)}
        if path == "/status":
            return 200, {"jobs": [{"id": j["id"], "title": j["title"], "hours": 1, "percent": 100 if i == 0 else 10}
                                  for i, j in enumerate(self.jobs or [])],
                         "now": {"id": self.jobs[1]["id"], "paused": None} if self.jobs and len(self.jobs) > 1 else {}, "speed": 5, "hours_left": 24}
        if path == "/transcript":
            s, e = float(q["start"]), float(q["end"])
            if e > self.transcribed.get(q["id"], 0) + 0.5:
                return 404, {"error": "not transcribed yet"}
            return 200, {"words": [w for w in self.audio[q["id"]]["words"] if s <= w[1] < e]}
        if path == "/sample":
            self.sampled.append(q)
            for a in self.audio.values():
                for t0, _, f in a["tracks"]:
                    if f == q["path"]:
                        s = t0 + float(q["start"])
                        return 200, {"words": [[w, round(b - s, 2), round(c - s, 2)] for w, b, c in a["words"] if s <= b < s + float(q["duration"])]}
        return 404, {"error": "unknown"}

    def close(self):
        for s in (self.abs, self.cps, self.tr):
            s.close()


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.close()


@pytest.fixture(scope="session")
def book():
    return EpubIndex(make_epub(7))
