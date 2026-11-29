"""Transcribes audiobooks with Whisper on the CPU and remembers when every word is spoken.

Runs only in the internal Docker network: no published port, no internet, audiobooks read-only.
  PUT /jobs        [{id, title, language, duration, tracks: [[starts at, duration, path], ...]}], worked off in this order
  GET /status      progress, temperature, time left
  GET /transcript  ?id=&start=&end=   [[word, start, end], ...], 404 while this stretch is not finished
  GET /sample      ?path=&start=&duration=&language=   transcribe an excerpt right now (goes first)
  GET /healthz     503 if the worker has died
One file per audiobook, /data/<id>.jsonl: a header, then one line per 90 seconds. After a restart it continues there.
"""
import gc
import json
import os
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

DATA = os.environ.get("DATA", "/data")
ROOT = os.path.realpath(os.environ.get("AUDIOBOOKS", "/audiobooks"))
MODEL_DIR = os.environ.get("MODEL_DIR", "/model")
MODEL = os.environ.get("WHISPER_MODEL", "base")
THREADS = int(os.environ.get("THREADS", "2"))
HOT, COOL = float(os.environ.get("PAUSE_AT_CELSIUS", "80")), float(os.environ.get("RESUME_AT_CELSIUS", "72"))
MAX_LOAD = float(os.environ.get("PAUSE_AT_LOAD", "6"))          # load average of the whole machine
MIN_FREE = int(os.environ.get("KEEP_FREE_MB", "900"))           # memory left for everything else
CHUNK, PIECE, RATE = 90, 30, 16000                              # seconds per line, seconds per model run, sample rate
IDLE = 600                                                      # unload the model after this many idle seconds
AUDIO = {".mp3", ".m4b", ".m4a", ".mp4", ".flac", ".ogg", ".opus", ".aac", ".wav", ".wma"}
ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
LANGUAGE = re.compile(r"[a-z]{2,3}")
HEAD = re.compile(r'^\{"s": ([\d.]+), "e": ([\d.]+),')

_model, _used = None, 0.0
_compute = threading.Lock()         # one model run at a time
_files = threading.Lock()           # transcript files and the job list
_counter = threading.Lock()
_waiting = 0                        # samples waiting for the model
_wake = threading.Event()
_jobs: list = []
_now: dict = {}
_errors: dict = {}                  # id -> (text, next try)
_done: dict = {}                    # (id, tracks) -> finished up to this second
_speed: list = []
_worker = None


def say(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- audio and model
class AudioError(Exception):
    def __init__(self, text: str, code: int = 500):
        super().__init__(text)
        self.code = code


def safe_path(path: str) -> str:
    """Real path below the audiobook folder. Symlinks must not lead out of it either."""
    real = os.path.realpath(path if path.startswith(ROOT + os.sep) else os.path.join(ROOT, path.lstrip("/")))
    if not real.startswith(ROOT + os.sep) or os.path.splitext(real)[1].lower() not in AUDIO:
        raise AudioError("audio file not found", 404)
    if not os.path.isfile(real):
        if not os.path.isdir(ROOT) or not os.access(ROOT, os.R_OK | os.X_OK):
            raise AudioError("the audiobook folder is not readable", 503)
        raise AudioError("audio file not found", 404)
    return real


def load(path: str, start: float, duration: float) -> np.ndarray:
    """Decode a stretch of an audio file to 16 kHz mono float32."""
    import av
    want = int(duration * RATE)
    parts, have = [], 0
    try:
        with av.open(safe_path(path)) as f:
            stream = f.streams.audio[0]
            if start > 0.5:
                f.seek(int((start - 0.5) * av.time_base), backward=True)
            resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
            skip = None
            for frame in f.decode(stream):
                at = float(frame.time or 0.0)
                for r in resampler.resample(frame):
                    if skip is None:
                        skip = int(round((start - at) * RATE))
                    a = r.to_ndarray().reshape(-1)
                    if skip > 0:
                        cut = min(skip, len(a))
                        a, skip = a[cut:], skip - cut
                    parts.append(a)
                    have += len(a)
                if have >= want:
                    break
    except AudioError:
        raise
    except PermissionError:
        raise AudioError("the audiobook folder is not readable", 503)
    except Exception as e:
        raise AudioError(f"audio not readable ({type(e).__name__})")
    audio = np.concatenate(parts)[:want] if parts else np.zeros(0, dtype=np.int16)
    return audio.astype(np.float32) / 32768


def model():
    global _model, _used
    if _model is None:
        from faster_whisper import WhisperModel
        t = time.time()
        _model = WhisperModel(MODEL_DIR, device="cpu", compute_type="int8", cpu_threads=THREADS, num_workers=1, local_files_only=True)
        say(f"model {MODEL} loaded in {time.time() - t:.1f} s")
    _used = time.monotonic()
    return _model


def words(audio, language: str, offset: float = 0.0) -> list:
    """[[word, start, end]]. One pass without retries: nonsense somewhere does not disturb the search, retries only cost time."""
    segments, _ = model().transcribe(audio, language=language, beam_size=1, temperature=0.0, word_timestamps=True,
                                     condition_on_previous_text=False)
    return [[w.word.strip(), round(offset + float(w.start), 2), round(offset + float(w.end), 2)]
            for s in segments for w in s.words or () if w.word.strip()]


# ---------------------------------------------------------------- transcript files
def file_of(job_id: str) -> str:
    return os.path.join(DATA, job_id + ".jsonl")


def header(job: dict) -> dict:
    return {"id": job["id"], "title": job["title"], "language": job["language"], "model": MODEL, "duration": job["duration"],
            "tracks": job["tracks"]}


def finished_until(job: dict) -> float:
    """Second up to which the transcript reaches. Creates the file, cuts off a broken last line, and starts over if the
    audio files, the model or the language have changed (the old transcript is kept as .old)."""
    path, want = file_of(job["id"]), header(job)
    with _files:
        if os.path.exists(path):
            with open(path, "rb+") as f:
                raw = f.read()
                good = raw.rfind(b"\n") + 1
                if good != len(raw):
                    f.truncate(good)
            lines = raw[:good].split(b"\n")[:-1]
            try:
                have = json.loads(lines[0]) if lines else {}
            except ValueError:
                have = {}
            if all(have.get(k) == want[k] for k in ("tracks", "model", "language")):
                m = HEAD.match(lines[-1].decode()) if len(lines) > 1 else None
                return float(m.group(2)) if m else 0.0
            os.replace(path, path + ".old")
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps(want, ensure_ascii=False) + "\n")
        return 0.0


def append(job: dict, start: float, end: float, w: list):
    with _files, open(file_of(job["id"]), "a", encoding="utf-8") as f:
        f.write(json.dumps({"s": round(start, 2), "e": round(end, 2), "w": w}, ensure_ascii=False) + "\n")


def last_second(job_id: str) -> float:
    """End of the last line, without reading the whole file."""
    try:
        with open(file_of(job_id), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 60000))
            lines = f.read().split(b"\n")[:-1]
        m = HEAD.match(lines[-1].decode("utf-8", "replace")) if lines else None
        return float(m.group(2)) if m else 0.0
    except OSError:
        return 0.0


def read(job_id: str, start: float, end: float):
    """Words of a stretch, None while it is not completely transcribed."""
    out, reached = [], 0.0
    try:
        with open(file_of(job_id), encoding="utf-8") as f:
            f.readline()
            for line in f:
                m = HEAD.match(line)
                if not m or not line.endswith("\n"):
                    break
                s, reached = float(m.group(1)), float(m.group(2))
                if reached > start and s < end:
                    out += [w for w in json.loads(line)["w"] if start <= w[1] < end]
                if reached >= end:
                    break
    except OSError:
        return None
    return out if reached >= end - 0.5 else None


# ---------------------------------------------------------------- work
def celsius():
    """CPU temperature, None if the machine does not tell."""
    best = None
    try:
        for z in sorted(os.listdir("/sys/class/thermal")):
            base = f"/sys/class/thermal/{z}/"
            if z.startswith("thermal_zone"):
                kind = open(base + "type").read().strip()
                if kind in ("x86_pkg_temp", "cpu-thermal", "cpu_thermal", "soc_thermal", "k10temp"):
                    t = int(open(base + "temp").read()) / 1000
                    best = t if best is None else max(best, t)
    except (OSError, ValueError):
        pass
    return best


def shortage(resume: bool = False):
    """Why to pause, or None. Load and memory are those of the whole machine: its other work comes first."""
    t = celsius()
    if t is not None and t >= (COOL if resume else HOT):
        return "temperature"
    try:
        with open("/proc/loadavg") as f:
            if float(f.read().split()[0]) >= (MAX_LOAD * 2 / 3 if resume else MAX_LOAD):
                return "load"
        with open("/proc/meminfo") as f:
            free = next(int(x.split()[1]) // 1024 for x in f if x.startswith("MemAvailable"))
        if free < (MIN_FREE + 200 if resume else MIN_FREE):
            return "memory"
    except (OSError, ValueError, StopIteration):
        pass
    return None


def breathe():
    """Let waiting samples pass and pause if the machine is hot, busy or short of memory (at most 30 minutes at a time)."""
    while _waiting:
        time.sleep(0.2)
    reason = shortage()
    if reason:
        t = time.time()
        _now["paused"] = reason
        while shortage(True) and time.time() - t < 1800 and not _waiting:
            time.sleep(3)
        _now["paused"] = None


def next_job():
    now = time.monotonic()
    for job in list(_jobs):
        if job["id"] in _errors and _errors[job["id"]][1] > now:
            continue
        key = (job["id"], json.dumps(job["tracks"]), job["language"])
        if key not in _done:
            _done[key] = finished_until(job)
        if _done[key] < job["duration"] - 1:
            return job, key
    return None, None


def chunk(job: dict, at: float) -> float:
    """Transcribe the next stretch. Returns the second up to which it reaches."""
    t0, length, path = next(t for t in reversed(job["tracks"]) if t[0] <= at + 0.01)
    inside = at - t0
    left = length - inside
    if left < 1:                                    # rest of this file, go on with the next one
        later = [t[0] for t in job["tracks"] if t[0] > at + 0.01]
        end = later[0] if later else job["duration"]
        append(job, at, end, [])
        return end
    size = min(CHUNK, left)
    if 0 < left - size < 5:
        size = CHUNK - 10                           # no tiny rest at the end of a file
    started = time.time()
    audio = load(path, inside, size)
    if len(audio) < RATE and left > 180:
        raise AudioError("no audio at this place")
    w = []                                          # near the end a file may be a little shorter than it claims
    for n in range(0, len(audio), PIECE * RATE):
        piece = audio[n:n + PIECE * RATE]
        if len(piece) < RATE // 2:
            break
        breathe()
        with _compute:
            w += words(piece, job["language"], at + n / RATE)
    append(job, at, at + size, w)
    _speed.append((size, time.time() - started))
    del _speed[:-40]
    return at + size


def work():
    global _model
    last = None
    while True:
        try:
            job, key = next_job()
        except Exception as e:
            say("job list not usable:", type(e).__name__, e)
            job = None
            time.sleep(5)
        if job is None:
            _now.clear()
            _wake.wait(60)
            _wake.clear()
            if _model is not None and time.monotonic() - _used > IDLE and _compute.acquire(timeout=1):
                _model = None
                gc.collect()
                _compute.release()
                say("nothing to do, model unloaded")
            continue
        if job["id"] != last:
            last = job["id"]
            say(f"starting: {job['title']}, {_done[key] / 3600:.2f} of {job['duration'] / 3600:.2f} hours done")
        _now.update(id=job["id"], title=job["title"])
        try:
            _done[key] = chunk(job, _done[key])
            _errors.pop(job["id"], None)
            if _done[key] >= job["duration"] - 1:
                say("finished:", job["title"])
        except AudioError as e:
            _errors[job["id"]] = (str(e), time.monotonic() + (6 * 3600 if e.code == 404 else 300))
            say(f"{job['title']}: {e}")
            time.sleep(2)
        except Exception as e:
            _errors[job["id"]] = (type(e).__name__, time.monotonic() + 3600)
            say(f"{job['title']}: {type(e).__name__}: {e}")
            time.sleep(2)


# ---------------------------------------------------------------- HTTP
def check_jobs(jobs) -> list:
    if not isinstance(jobs, list) or len(jobs) > 5000:
        raise ValueError("list expected")
    out = []
    for j in jobs:
        tracks = [[float(t[0]), float(t[1]), str(t[2])] for t in j["tracks"]]
        if not ID.fullmatch(str(j["id"])) or not tracks or not 0 < float(j["duration"]) < 2e6 or not LANGUAGE.fullmatch(str(j["language"])):
            raise ValueError("invalid job")
        out.append({"id": str(j["id"]), "title": str(j["title"])[:200], "language": str(j["language"]),
                    "duration": float(j["duration"]), "tracks": tracks})
    return out


def status() -> dict:
    jobs = []
    for j in list(_jobs):
        jobs.append({"id": j["id"], "title": j["title"], "hours": round(j["duration"] / 3600, 1),
                     "percent": round(min(100.0, last_second(j["id"]) / j["duration"] * 100), 1),
                     **({"error": _errors[j["id"]][0]} if j["id"] in _errors else {})})
    speed = sum(a for a, _ in _speed) / max(1e-6, sum(b for _, b in _speed)) if _speed else None
    left = sum(j["hours"] * (1 - j["percent"] / 100) for j in jobs)
    return {"jobs": jobs, "now": dict(_now), "cpu_celsius": celsius(), "speed": round(speed, 2) if speed else None,
            "audio_hours_left": round(left, 1), "hours_left": round(left / speed, 1) if speed else None}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def answer(self, code: int, d: dict):
        b = json.dumps(d, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass

    def do_PUT(self):
        global _jobs
        n = int(self.headers.get("Content-Length") or 0)
        if self.path != "/jobs" or not 0 < n < 8_000_000:
            self.close_connection = True
            return self.answer(400, {"error": "invalid"})
        try:
            jobs = check_jobs(json.loads(self.rfile.read(n)))
        except (ValueError, KeyError, TypeError, IndexError):
            return self.answer(400, {"error": "invalid jobs"})
        with _files:
            if jobs != _jobs:
                _jobs = jobs
                path = os.path.join(DATA, "jobs.json")
                with open(path + ".new", "w", encoding="utf-8") as f:
                    json.dump(jobs, f, ensure_ascii=False)
                os.replace(path + ".new", path)
                say(len(jobs), "jobs")
        _wake.set()
        self.answer(200, {"jobs": len(jobs)})

    def do_GET(self):
        global _waiting
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if u.path == "/healthz":
                alive = _worker is None or _worker.is_alive()
                return self.answer(200 if alive else 503, {"ok": alive})
            if u.path == "/status":
                return self.answer(200, status())
            if u.path == "/transcript":
                start, end = float(q["start"]), float(q["end"])
                if not ID.fullmatch(q["id"]) or not 0 <= start < end <= start + 900:
                    return self.answer(400, {"error": "invalid"})
                w = read(q["id"], start, end)
                return self.answer(404, {"error": "not transcribed yet"}) if w is None else self.answer(200, {"words": w})
            if u.path == "/sample":
                start, duration, language = float(q["start"]), float(q["duration"]), q["language"]
                if not (start >= 0 and 0 < duration <= 90) or not LANGUAGE.fullmatch(language):
                    return self.answer(400, {"error": "invalid"})
                audio, w = load(q["path"], start, duration), []
                with _counter:
                    _waiting += 1
                try:
                    with _compute:
                        for n in range(0, len(audio), PIECE * RATE):
                            if len(audio) - n >= RATE // 2:
                                w += words(audio[n:n + PIECE * RATE], language, n / RATE)
                finally:
                    with _counter:
                        _waiting -= 1
                return self.answer(200, {"words": w})
            return self.answer(404, {"error": "unknown"})
        except (KeyError, ValueError):
            return self.answer(400, {"error": "invalid"})
        except AudioError as e:
            return self.answer(e.code, {"error": str(e)})
        except Exception as e:
            say("error:", type(e).__name__, e)
            return self.answer(500, {"error": "internal error"})


def main():
    global _jobs, _worker
    try:
        with open(os.path.join(DATA, "jobs.json"), encoding="utf-8") as f:
            _jobs = check_jobs(json.load(f))
    except (OSError, ValueError, KeyError, TypeError):
        _jobs = []
    say(f"ready: model {MODEL}, {THREADS} threads, {len(_jobs)} jobs, pause at {HOT:.0f} degrees, load {MAX_LOAD:g}, {MIN_FREE} MB free")
    _worker = threading.Thread(target=work, daemon=True)
    _worker.start()
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8798"))), Handler).serve_forever()


if __name__ == "__main__":
    main()
