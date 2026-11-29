"""The transcriber without Whisper: decoding, files, resuming, safety. The recognition itself is replaced by a stub."""
import json
import os
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import numpy as np
import pytest

av = pytest.importorskip("av")
import transcriber as t     # noqa: E402

TONE = {0: 400, 1: 900, 2: 1600}        # every ten seconds another tone


def make_audio(path, seconds=200, codec="mp3"):
    with av.open(str(path), "w") as f:
        s = f.add_stream(codec, rate=44100)
        s.layout = "stereo"
        fmt = s.format.name
        n = 0
        while n < seconds * 44100:
            k = 1152
            x = (n + np.arange(k)) / 44100
            tone = np.array([TONE[int(v // 10) % 3] for v in x])
            y = (0.3 * np.sin(2 * np.pi * tone * x)).astype(np.float32)
            frame = av.AudioFrame.from_ndarray(np.stack([y, y]), format="fltp", layout="stereo")
            frame.sample_rate, frame.pts = 44100, n
            for r in av.AudioResampler(format=fmt, layout="stereo", rate=44100).resample(frame):
                for p in s.encode(r):
                    f.mux(p)
            n += k
        for p in s.encode(None):
            f.mux(p)


def pitch(a):
    return np.fft.rfftfreq(len(a), 1 / t.RATE)[np.argmax(np.abs(np.fft.rfft(a)))]


@pytest.fixture
def setup(tmp_path, monkeypatch):
    audio, data = tmp_path / "audiobooks", tmp_path / "data"
    (audio / "Book").mkdir(parents=True)
    data.mkdir()
    monkeypatch.setattr(t, "ROOT", os.path.realpath(audio))
    monkeypatch.setattr(t, "DATA", str(data))
    monkeypatch.setattr(t, "shortage", lambda resume=False: None)
    monkeypatch.setattr(t, "words", lambda a, language, offset=0.0: [["w", round(offset + i, 2), round(offset + i + .5, 2)]
                                                                    for i in range(int(len(a) / t.RATE))])
    for v in (t._done, t._errors, t._now):
        v.clear()
    t._jobs, t._speed[:] = [], []
    return audio, data


@pytest.mark.parametrize("codec,ext", [("mp3", "mp3"), ("aac", "m4b"), ("flac", "flac")])
def test_decoding_starts_at_the_right_place(setup, codec, ext):
    path = setup[0] / "Book" / f"a.{ext}"
    make_audio(path, 100, codec)
    for start in (0, 14, 47.5, 83):
        a = t.load(str(path), start, 5)
        assert abs(len(a) - 5 * t.RATE) < 400 and a.dtype == np.float32
        at = int(start // 10) % 3
        assert abs(pitch(a[:t.RATE]) - TONE[at]) < 5
    a = t.load(str(path), 28, 4)                                # the change from the third to the first tone at 30 s
    for off, tone in ((1.6, 2), (2.2, 0)):
        assert abs(pitch(a[int(off * t.RATE):int((off + 0.25) * t.RATE)]) - TONE[tone]) < 8
    assert len(t.load(str(path), 97, 30)) < 5 * t.RATE          # behind the end


def test_paths_stay_inside_the_folder(setup, tmp_path):
    (tmp_path / "secret.mp3").write_bytes(b"x")
    (setup[0] / "Book" / "note.txt").write_text("x")
    for p in ("../secret.mp3", "/etc/passwd", str(tmp_path / "secret.mp3"), "Book/note.txt", "Book/missing.mp3", "Book", ""):
        with pytest.raises(t.AudioError) as e:
            t.safe_path(p)
        assert e.value.code == 404
    (setup[0] / "Book" / "a.mp3").write_bytes(b"not audio")
    assert t.safe_path("Book/a.mp3")
    with pytest.raises(t.AudioError, match="not readable"):
        t.load("Book/a.mp3", 0, 5)


def job(setup, durations=(200.0, 130.0)):
    tracks, at = [], 0.0
    for i, d in enumerate(durations):
        p = setup[0] / "Book" / f"{i}.mp3"
        if not p.exists():
            make_audio(p, d)
        tracks.append([at, d, str(p)])
        at += d
    return {"id": "li_1", "title": "Book", "language": "en", "duration": at, "tracks": tracks}


def run(j):
    while True:
        nxt, key = t.next_job()
        if nxt is None:
            return
        t._done[key] = t.chunk(nxt, t._done[key])


def test_transcribes_a_book_with_two_files(setup):
    j = job(setup)
    t._jobs = [j]
    run(j)
    assert t.last_second("li_1") >= j["duration"] - 1
    w = t.read("li_1", 0, j["duration"] - 1)
    assert w == sorted(w, key=lambda x: x[1]) and len(w) > 300
    assert [x[1] for x in t.read("li_1", 190, 215)][:3] == [190, 191, 192]
    assert t.read("li_1", 300, 400) is None and t.read("missing", 0, 10) is None
    assert t.status()["jobs"][0]["percent"] >= 99.5


def test_continues_after_a_crash_and_starts_over_if_the_audio_changes(setup):
    j = job(setup)
    t._jobs = [j]
    _, key = t.next_job()
    t._done[key] = t.chunk(j, 0.0)
    with open(t.file_of("li_1"), "a") as f:
        f.write('{"s": 90.0, "e": 180.0, "w": [["bro')
    t._done.clear()
    assert t.finished_until(j) == 90.0
    run(j)
    lines = open(t.file_of("li_1"), encoding="utf-8").read().splitlines()
    assert json.loads(lines[0])["title"] == "Book" and [json.loads(x)["s"] for x in lines[1:3]] == [0.0, 90.0]
    changed = {**j, "tracks": [[0.0, 150.0, j["tracks"][0][2]]], "duration": 150.0}
    assert t.finished_until(changed) == 0.0 and os.path.exists(t.file_of("li_1") + ".old")


def test_broken_audio_does_not_stop_the_others(setup):
    (setup[0] / "Book" / "bad.mp3").write_bytes(b"x" * 1000)
    bad = {"id": "li_0", "title": "Bad", "language": "en", "duration": 5000.0, "tracks": [[0.0, 5000.0, str(setup[0] / "Book" / "bad.mp3")]]}
    t._jobs = [bad, job(setup)]
    assert t.next_job()[0]["id"] == "li_0"
    with pytest.raises(t.AudioError):
        t.chunk(bad, 0.0)
    t._errors["li_0"] = ("audio not readable", t.time.monotonic() + 300)
    assert t.next_job()[0]["id"] == "li_1"
    assert t.status()["jobs"][0]["error"]


def test_file_shorter_than_it_claims(setup):
    j = job(setup)
    j["tracks"][1][1], j["duration"] = 150.0, 350.0             # claims 20 seconds more than there are
    t._jobs = [j]
    run(j)
    assert t.last_second("li_1") >= 349


def test_http(setup):
    j = job(setup)
    server = ThreadingHTTPServer(("127.0.0.1", 0), t.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"

    def call(path, body=None):
        req = urllib.request.Request(base + path, method="PUT" if body is not None else "GET",
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    try:
        assert call("/healthz")[0] == 200
        assert call("/jobs", [j]) == (200, {"jobs": 1}) and t._jobs[0]["id"] == "li_1"
        for bad in ([{**j, "id": "../x"}], [{**j, "language": "english; rm"}], [{**j, "tracks": []}], {"a": 1}, [{}]):
            assert call("/jobs", bad)[0] == 400
        assert t._jobs[0]["id"] == "li_1"
        assert call("/transcript?id=li_1&start=0&end=50")[0] == 404
        assert call("/transcript?id=../x&start=0&end=50")[0] == 400
        assert call("/transcript?id=li_1&start=0&end=5000")[0] == 400
        p = urllib.parse.quote(j["tracks"][0][2])
        code, d = call(f"/sample?path={p}&start=10&duration=20&language=en")
        assert code == 200 and 18 <= len(d["words"]) <= 20
        assert call(f"/sample?path={p}&start=10&duration=500&language=en")[0] == 400
        assert call("/sample?path=..%2F..%2Fetc%2Fpasswd&start=0&duration=5&language=en")[0] == 404
        assert call("/nothing")[0] == 404 and call("/sample?x=1")[0] == 400
    finally:
        server.shutdown()
        server.server_close()
