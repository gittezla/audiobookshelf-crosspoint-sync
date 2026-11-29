"""The whole sync against fake services: what is found, what is written, and what is refused."""
import random

import pytest

from absync.clients import Audiobookshelf, CrossPointSync, SyncError
from absync.epub import from_reader, to_reader
from conftest import RATE, make_epub

INTRO = 20.0


def reading(world, epub, text, name="Book.epub", ts=2000):
    return world.read(name, {**to_reader(epub, text), "timestamp": ts})


@pytest.fixture
def paired(world):
    epub = world.add("li_1", "The Book", file="Book.epub", seed=7)
    world.add("li_2", "Another Book", seed=8)
    world.state.add_pair("li_1", "The Book", "Book.epub")
    return epub


def test_audiobook_to_reader(world, paired):
    doc = reading(world, paired, 2000)
    for second in (700, 1500, 2600):
        world.listen("li_1", second, changed=3000 + second)
        p = world.service.to_reader("The Book")
        assert p["preview"] and not world.cps.written()
        r = world.service.to_reader("the book", confirm=True)
        assert r["done"]
        body = world.cps.written()[-1][3]
        assert body["document"] == doc and body["device_id"] == CrossPointSync.DEVICE_ID
        text = from_reader(paired, body["position"], "", body["percentage"])
        page = world.service.look("The Book").page                                 # as long as the reader has reported it
        assert 500 < page < 800 and abs(text - ((second - INTRO) * RATE - 1.5 * page)) < 60
        world.cps.calls.clear()


def test_reader_to_audiobook(world, paired):
    rnd = random.Random(4)
    for i in range(12):
        text = rnd.uniform(3000, paired.total - 4000)
        reading(world, paired, text, ts=5000 + i)
        r = world.service.to_audiobook("The Book", confirm=True)
        second = world.abs.written()[-1][3]["currentTime"]
        assert abs(second - (INTRO + text / RATE - 60)) < 4                        # one minute earlier
        assert "isFinished" not in world.abs.written()[-1][3]
        assert "mark" in r["new_in_audiobook"]["audio_file_mark"]


def test_preview_never_writes(world, paired):
    reading(world, paired, 20000)
    world.listen("li_1", 900)
    world.service.status("The Book")
    world.service.to_reader("The Book")
    world.service.to_audiobook("The Book")
    world.service.to_chapter("The Book", "Three")
    assert not world.abs.written() and not world.cps.written()


def test_rewind_does_not_add_up(world, paired):
    reading(world, paired, 2000)
    world.listen("li_1", 1500, changed=3000)
    world.service.to_reader("The Book", confirm=True)
    target = world.cps.written()[-1][3]
    world.read("Book.epub", {"position": target["position"], "percentage": target["percentage"], "timestamp": 9100})
    with pytest.raises(SyncError, match="Nothing to do"):
        world.service.to_audiobook("The Book", confirm=True)
    reading(world, paired, 30000, ts=9200)
    world.service.to_audiobook("The Book", confirm=True)
    with pytest.raises(SyncError, match="Nothing to do"):
        world.service.to_reader("The Book", confirm=True)
    world.listen("li_1", world.progress["li_1"]["currentTime"] + 300, changed=9300)
    assert world.service.to_reader("The Book", confirm=True)["done"]


def test_not_transcribed_yet_is_transcribed_on_the_spot(world):
    epub = world.add("li_1", "The Book", file="Book.epub", seed=7, done=500)
    world.state.add_pair("li_1", "The Book", "Book.epub")
    reading(world, epub, 2000)
    world.listen("li_1", 300)
    world.service.to_reader("The Book")
    assert not world.sampled
    for share in (0.4, 0.7):                                                       # the second one is in the second audio file
        world.listen("li_1", world.audio["li_1"]["duration"] * share, changed=4000)
        r = world.service.to_reader("The Book")
        assert r["preview"] and world.sampled[-1]["language"] == "en"
    assert world.sampled[-1]["path"].endswith("2.mp3")


def test_pairing_is_found_by_listening_and_has_to_be_accepted(world):
    epub = world.add("li_1", "A Completely Different Title", file="Book.epub", seed=7)
    (world.ebooks / "Zzz.epub").write_bytes(make_epub(55))
    reading(world, epub, 2000)
    world.listen("li_1", 900)
    q = world.service.to_reader("A Completely Different Title", confirm=True)
    assert q["suggested_epub"] == "Book.epub" and not world.cps.written() and world.state.pair("li_1") is None
    assert world.service.to_reader("A Completely Different Title", confirm=True, accept_match=True)["done"]
    assert world.state.pair("li_1")["epub"] == "Book.epub"
    assert world.service.unpair("A Completely Different Title")["unpaired_from"] == "Book.epub"
    assert world.state.pair("li_1") is None


def test_no_ebook(world):
    world.add("li_1", "The Book", seed=7)
    (world.ebooks / "Zzz.epub").write_bytes(make_epub(55))
    world.listen("li_1", 900)
    with pytest.raises(SyncError, match="contains the text"):
        world.service.to_reader("The Book", accept_match=True, confirm=True)
    assert world.state.pair("li_1") is None


def test_wrong_ebook_is_refused(world):
    world.add("li_1", "The Book", seed=7)
    (world.ebooks / "Wrong.epub").write_bytes(make_epub(55))
    world.state.add_pair("li_1", "The Book", "Wrong.epub")
    world.read("Wrong.epub", {"percentage": 0.4, "position": {"spine": 4, "page": 3, "pages": 20}})
    world.listen("li_1", 900)
    for call in (world.service.to_reader, world.service.to_audiobook):
        with pytest.raises(SyncError, match="certainty"):
            call("The Book", confirm=True)
    assert "certainty" in world.service.status("The Book")["hint"]
    assert not world.abs.written() and not world.cps.written()


def test_reader_unknown(world, paired):
    world.listen("li_1", 900)
    assert "never reported" in world.service.to_reader("The Book")["hint"]
    with pytest.raises(SyncError, match="never reported"):
        world.service.to_reader("The Book", confirm=True)
    with pytest.raises(SyncError, match="Sync Progress"):
        world.service.to_audiobook("The Book")


def test_file_name_with_and_without_id(world):
    epub = world.add("li_1", "The Book", file="Book [0a1b2c3d-4e5f-6a7b].epub", seed=7)
    world.state.add_pair("li_1", "The Book", "Book [0a1b2c3d-4e5f-6a7b].epub")
    doc = reading(world, epub, 2000, "Book.epub")
    world.listen("li_1", 900)
    world.service.to_reader("The Book", confirm=True)
    assert world.cps.written()[-1][3]["document"] == doc


def test_own_entries_are_not_a_reader(world, paired):
    doc = reading(world, paired, 20000)
    world.devices[doc].insert(0, {"device_id": CrossPointSync.DEVICE_ID, "timestamp": 99999, "percentage": 0.99, "position": {}})
    assert abs(world.service.look("The Book").reader["text"] - 20000) < 5


def test_plain_kosync_reader(world, paired):
    world.read("Book.epub", {"progress": to_reader(paired, 20000)["position"]["xpath"], "percentage": 0.5, "device": "KOReader"})
    world.service.to_audiobook("The Book", confirm=True)
    assert abs(world.abs.written()[-1][3]["currentTime"] - (INTRO + 20000 / RATE - 60)) < 6


def test_announced_chapter(world, paired):
    reading(world, paired, 2000)
    world.listen("li_1", 900)
    world.tr.calls.clear()
    r = world.service.to_chapter("The Book", "Chapter 6", confirm=True)
    assert r["done"] and r["new_on_reader"]["chapter"] == "Six"
    assert not world.tr.calls                                                      # no transcription involved
    target = world.cps.written()[-1][3]["position"]
    assert target["spine"] == 7 and target["page"] == 0
    with pytest.raises(SyncError, match="not in the EPUB"):
        world.service.to_chapter("The Book", "56", confirm=True)


def test_announced_chapter_needs_no_audiobook(world):
    data = make_epub(9, ["Cover", "Part One", "One", "Two", "Part Two", "One", "Two"], 300)
    (world.ebooks / "Other.epub").write_bytes(data)
    world.add("li_1", "The Book", seed=7)
    q = world.service.to_chapter("Other", "Two", confirm=True)
    assert [c["part"] for c in q["choices"]] == ["Part One", "Part Two"] and not world.cps.written()
    world.read("Other.epub", {"percentage": 0.1, "position": {}})
    assert world.service.to_chapter("Other", q["choices"][1]["choice"], confirm=True)["done"]
    assert world.cps.written()[-1][3]["position"]["spine"] == 6


def test_warnings(world, paired):
    reading(world, paired, 70000, ts=2_000_000)
    world.listen("li_1", 900, changed=1000)
    w = world.service.to_reader("The Book")
    assert any("before the place on the reader" in x for x in w["warnings"]) and any("after the audiobook" in x for x in w["warnings"])
    assert "Apply Remote" in w["hint"]
    world.state.add_anchors("li_1", [(900, int((900 - INTRO) * RATE))], paired.total)
    assert any("announced chapter" in x for x in world.service.to_chapter("The Book", "Eight")["warnings"])


def test_refusals(world, paired):
    reading(world, paired, 2000)
    with pytest.raises(SyncError, match="no position"):
        world.service.to_reader("The Book")
    world.progress["li_1"] = {"currentTime": 900, "isFinished": True, "duration": 1}
    with pytest.raises(SyncError, match="finished"):
        world.service.to_reader("The Book")
    with pytest.raises(SyncError, match="no audiobook"):
        world.service.status("The Bok")
    world.add("li_3", "The Book of Storms", seed=9)
    world.add("li_4", "The Book of Winds", seed=10)
    world.restart()
    assert world.service.find_book("The Book")["id"] == "li_1"
    with pytest.raises(SyncError, match="Several"):
        world.service.find_book("Book of")
    world.abs.close()
    world.restart()
    with pytest.raises(SyncError, match="not reachable"):
        world.service.status("The Book")


def test_wrong_credentials(world, paired):
    world.service.abs = Audiobookshelf(world.abs.url, lambda: "wrong")
    with pytest.raises(SyncError, match="login refused"):
        world.service.status("The Book")


def test_status(world, paired):
    reading(world, paired, 10000)
    world.listen("li_1", 900)
    s = world.service.status("The Book")
    assert s["position"]["chapter"] and s["position"]["text"] and s["reader"]["chapter"]
    assert abs(s["audiobook_ahead_by_pages"] - ((900 - INTRO) * RATE - 10000) / world.service.look("The Book").page) < 0.2
    assert s["listened_since_last_sync"] and s["read_since_last_sync"]
    assert world.service.status("Another Book")["epub"] is None


def test_what_is_transcribed(world):
    world.add("li_1", "Saga 3: The Storm", file="The Storm.epub", seed=7, language="German")
    world.add("li_2", "Another Book", seed=8, language="")
    world.add("li_3", "A Third Book", seed=9, language="French")
    ids = lambda: [j["id"] for j in world.service.jobs()]
    world.restart(TRANSCRIBE="manual")
    assert ids() == []
    world.restart(TRANSCRIBE="matched")
    assert ids() == ["li_1"]
    world.restart(TRANSCRIBE="all", DEFAULT_LANGUAGE="es")
    assert ids() == ["li_3", "li_2", "li_1"]
    assert {j["id"]: j["language"] for j in world.service.jobs()} == {"li_1": "de", "li_2": "es", "li_3": "fr"}
    world.restart(TRANSCRIBE="matched")
    world.service.transcription_add("Another Book")
    world.service.transcription_add("A Third Book", first=True)
    assert [j["id"] for j in world.jobs] == ["li_3", "li_2", "li_1"]
    t = world.service.transcription()
    assert t["finished"] == ["A Third Book"] and t["running"]["title"] == "Another Book" and t["days_left"] == 1.0
    assert world.service.transcription_remove("Another Book")["removed"] == "Another Book"
    assert "hint" in world.service.transcription_remove("Another Book")


def test_list_and_audit(world, paired):
    l = world.service.list_books("book")
    assert l["books"][0] == {"title": "The Book", "author": "A. Author", "hours": l["books"][0]["hours"], "epub": "Book.epub"}
    reading(world, paired, 2000)
    world.listen("li_1", 900)
    world.service.to_reader("The Book", confirm=True, actor="me")
    assert [tuple(r) for r in world.state._run("SELECT actor, action FROM audit_log")] == [("me", "to_reader")]
