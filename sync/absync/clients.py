"""HTTP clients for Audiobookshelf, crosspoint-sync and the transcriber. Standard library only."""
import hashlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class SyncError(ValueError):
    """A problem the user should read. The message is shown as it is."""


def secret(name: str) -> str:
    path = Path(os.environ.get("SECRETS_DIR", "/run/secrets")) / name
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        value = ""
    if not value:
        raise SyncError(f"secrets/{name} is missing or empty (restart the project after creating it)")
    return value


def request(service: str, url: str, method: str = "GET", body=None, headers: dict | None = None, timeout: int = 30,
            missing_ok: bool = False):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 404 and missing_ok:
            return None
        detail = ""
        try:
            detail = json.loads(e.read()).get("error") or ""
        except Exception:
            pass
        if e.code in (401, 403):
            detail = "login refused, check the secrets"
        raise SyncError(f"{service} answered {e.code}" + (f": {detail}" if detail else ""))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise SyncError(f"{service} is not reachable ({getattr(e, 'reason', type(e).__name__)})")
    try:
        return json.loads(raw) if raw else {}
    except ValueError:                  # Audiobookshelf answers PATCH with the plain text "OK"
        return {}


class Audiobookshelf:
    def __init__(self, url: str, token=None):
        self.url, self._token = url.rstrip("/") + "/api/", token or (lambda: secret("abs_token"))

    def call(self, method: str, path: str, body=None, missing_ok: bool = False):
        return request("Audiobookshelf", self.url + path, method, body, {"Authorization": "Bearer " + self._token()},
                       missing_ok=missing_ok)

    def books(self) -> list:
        out = []
        for lib in self.call("GET", "libraries").get("libraries", []):
            if lib.get("mediaType") != "book":
                continue
            for x in self.call("GET", f"libraries/{lib['id']}/items?limit=0&minified=1").get("results", []):
                media = x.get("media") or {}
                meta = media.get("metadata") or {}
                out.append({"id": x["id"], "title": meta.get("title") or "", "author": meta.get("authorName") or "",
                            "duration": float(media.get("duration") or 0), "missing": bool(x.get("isMissing"))})
        return out

    def item(self, item_id: str) -> dict:
        """Audio files [(starts at second, duration, path)], chapter marks and language of one audiobook."""
        d = self.call("GET", f"items/{urllib.parse.quote(item_id, safe='')}?expanded=1")
        media = d.get("media") or {}
        tracks = [(float(t.get("startOffset") or 0), float(t.get("duration") or 0), (t.get("metadata") or {}).get("path") or "")
                  for t in media.get("tracks") or []]
        if d.get("isMissing") or not tracks:
            raise SyncError("Audiobookshelf does not find the audio files of this audiobook")
        return {"tracks": tracks, "duration": tracks[-1][0] + tracks[-1][1],
                "language": ((media.get("metadata") or {}).get("language") or ""),
                "marks": [(float(c.get("start") or 0), float(c.get("end") or 0), c.get("title") or "")
                          for c in media.get("chapters") or []]}

    def progress(self, item_id: str) -> dict:
        return self.call("GET", f"me/progress/{urllib.parse.quote(item_id, safe='')}", missing_ok=True) or {}

    def set_progress(self, item_id: str, second: float, duration: float):
        # Never send isFinished: false resets a finished book to the beginning.
        self.call("PATCH", f"me/progress/{urllib.parse.quote(item_id, safe='')}",
                  {"currentTime": round(second, 1), "duration": duration,
                   "progress": round(second / duration, 6) if duration else 0})


class CrossPointSync:
    DEVICE_ID = "audiobookshelf-crosspoint-sync"

    def __init__(self, url: str, user: str, password=None):
        self.url, self.user = url.rstrip("/") + "/api/v1/", user
        self._password = password or (lambda: secret("crosspoint_password"))

    def call(self, method: str, path: str, body=None, missing_ok: bool = False):
        key = hashlib.md5(self._password().encode()).hexdigest()        # the KOSync login works this way
        return request("crosspoint-sync", self.url + path, method, body, {"x-auth-user": self.user, "x-auth-key": key},
                       missing_ok=missing_ok)

    def books(self) -> list:
        items, cursor = [], None
        for _ in range(10):
            d = self.call("GET", "progress?limit=500" + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else ""))
            items += d.get("items", [])
            cursor = d.get("next")
            if not cursor:
                break
        return items

    def devices(self, document: str) -> list:
        """Positions of one book reported by real readers, not the ones written by this project."""
        d = self.call("GET", "progress/" + urllib.parse.quote(document, safe=""), missing_ok=True) or {}
        return [x for x in d.get("devices", []) if x.get("device_id") != self.DEVICE_ID]

    def write(self, document: str, target: dict):
        self.call("PUT", "progress", {"document": document, "progress": target["position"].get("xpath", ""),
                                      "percentage": target["percentage"], "device": "Audiobook",
                                      "device_id": self.DEVICE_ID, "position": target["position"]})


class Transcriber:
    def __init__(self, url: str):
        self.url = url.rstrip("/") + "/"

    def _get(self, path: str, args: dict, timeout: int = 30):
        return request("The transcriber", self.url + path + "?" + urllib.parse.urlencode(args), timeout=timeout, missing_ok=True)

    def transcript(self, item_id: str, start: float, end: float) -> list | None:
        """Words [[word, start, end]] of a finished stretch, None while it is not transcribed yet."""
        d = self._get("transcript", {"id": item_id, "start": f"{start:.2f}", "end": f"{end:.2f}"})
        return None if d is None else d["words"]

    def sample(self, path: str, start: float, duration: float, language: str) -> list:
        """Transcribe a short excerpt right now (takes some seconds)."""
        d = self._get("sample", {"path": path, "start": f"{start:.2f}", "duration": f"{duration:.2f}", "language": language}, 120)
        if d is None:
            raise SyncError("The transcriber does not find the audio file. Is the audiobook folder mounted at the same path in both containers?")
        return d["words"]

    def queue(self, jobs: list):
        return request("The transcriber", self.url + "jobs", "PUT", jobs)

    def status(self) -> dict:
        return request("The transcriber", self.url + "status")
