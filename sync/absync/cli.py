"""The same functions without Claude: docker compose exec sync python -m absync.cli --help"""
import argparse
import json
import sys

from .clients import SyncError
from .service import build


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="absync", description="Sync audiobook and e-reader positions")
    sub = p.add_subparsers(dest="command", required=True)

    def command(name, text, title=True):
        c = sub.add_parser(name, help=text)
        if title:
            c.add_argument("title")
        return c

    command("status", "compare both positions")
    c = command("to-reader", "audiobook position to the reader (preview, write with --confirm)")
    c.add_argument("--chapter", default="", help="the chapter the narrator has just announced")
    for x in (c, command("to-audiobook", "reader position to the audiobook (preview, write with --confirm)")):
        x.add_argument("--confirm", action="store_true")
        x.add_argument("--accept-match", action="store_true", help="accept the suggested EPUB")
    c = command("list", "list the audiobooks", title=False)
    c.add_argument("query", nargs="?", default="")
    command("unpair", "forget the EPUB of an audiobook")
    command("transcription", "progress of the transcription", title=False)
    c = command("transcribe", "transcribe an audiobook in advance")
    c.add_argument("--first", action="store_true")
    command("untranscribe", "take an audiobook off the manual list")
    a = p.parse_args(argv)

    s = build()
    run = {"status": lambda: s.status(a.title),
           "to-reader": lambda: s.to_chapter(a.title, a.chapter, a.confirm) if a.chapter else s.to_reader(a.title, a.confirm, a.accept_match),
           "to-audiobook": lambda: s.to_audiobook(a.title, a.confirm, a.accept_match),
           "list": lambda: s.list_books(a.query), "unpair": lambda: s.unpair(a.title), "transcription": s.transcription,
           "transcribe": lambda: s.transcription_add(a.title, a.first), "untranscribe": lambda: s.transcription_remove(a.title)}
    try:
        print(json.dumps(run[a.command](), indent=2, ensure_ascii=False))
        return 0
    except SyncError as e:
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
