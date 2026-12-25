"""Tests for the notes.jsonl index. Run: python3 -m pytest test_stick_notes_index.py
(or plain `python3 test_stick_notes_index.py`). No BLE/network: bleak is stubbed,
transcription is faked, everything happens in a temp dir."""
import asyncio
import datetime as dt
import json
import pathlib
import sys
import tempfile
import types

sys.modules.setdefault("bleak", types.SimpleNamespace(BleakClient=object, BleakScanner=object))
sys.path.insert(0, str(pathlib.Path(__file__).parent))
import stick_notes as sn  # noqa: E402


def _packets(tag):
    # TOC byte 0xF8 = 60 ms CELT frame; payload distinguishes notes.
    return [bytes([0xF8]) + tag * 20 for _ in range(10)]


def _setup(tmp):
    sn.NOTES = pathlib.Path(tmp) / "Stick Notes"
    sn.STATE = pathlib.Path(tmp) / "state"
    sn.NOTES.mkdir(parents=True)
    texts = iter(["first note", "second note", "first note", "second note"])

    async def fake_transcribe(audio):
        return next(texts)

    sn.transcribe = fake_transcribe


def _sync_two():
    stick = sn.Stick.__new__(sn.Stick)
    base = dt.datetime(2026, 12, 20, 9, 30)
    for i, tag in enumerate((b"a", b"b")):
        note = {"unix_ms": int((base + dt.timedelta(hours=i)).timestamp() * 1000),
                "packets": _packets(tag)}
        asyncio.run(stick.save_uploaded(note, 6000))
    return base


def test_sync_two_notes_and_duplicate_retry():
    with tempfile.TemporaryDirectory() as tmp:
        _setup(tmp)
        _sync_two()
        entries = sn.read_index()
        assert len(entries) == 2
        first, second = entries
        assert first["transcript"] == "first note" and second["transcript"] == "second note"
        assert first["source"] == "offline" and first["duration_ms"] == 6000
        assert first["id"] == first["sha1"] == sn._digest(_packets(b"a"))
        assert first["unix_ms"] and first["recorded_at"].startswith("2026-12-20T09:30")
        assert first["markdown_path"] == "2026-12-20.md"
        assert first["audio_path"] == "2026-12-20/audio/093000.ogg"
        assert (sn.NOTES / first["audio_path"]).exists()
        assert first["synced_at"]
        # Duplicate retry of the same upload: dedupe keeps one index line.
        stick = sn.Stick.__new__(sn.Stick)
        note = {"unix_ms": first["unix_ms"], "packets": _packets(b"a")}
        asyncio.run(stick.save_uploaded(note, 6000))
        assert sn.append_index(first) is False
        assert len(sn.read_index()) == 2


def test_torn_last_line_tolerated():
    with tempfile.TemporaryDirectory() as tmp:
        _setup(tmp)
        _sync_two()
        with sn.index_path().open("a") as f:
            f.write('{"id": "torn')  # crash mid-append, no newline
        assert len(sn.read_index()) == 2
        entry = dict(sn.read_index()[0], id="new-id", sha1="new-id")
        assert sn.append_index(entry) is True
        ids = [e["id"] for e in sn.read_index()]
        assert len(ids) == 3 and ids[-1] == "new-id"


def test_backfill_rebuilds_from_archive():
    with tempfile.TemporaryDirectory() as tmp:
        _setup(tmp)
        _sync_two()
        before = sn.read_index()
        sn.index_path().unlink()
        assert sn.rebuild_index() == 2
        after = sn.read_index()
        assert [e["id"] for e in after] == [e["id"] for e in before]
        assert [e["transcript"] for e in after] == ["first note", "second note"]
        assert all(e["sha1"] == e["id"] for e in after)
        assert after[0]["recorded_at"].startswith("2026-12-20T09:30")
        # Rebuild is idempotent.
        assert sn.rebuild_index() == 2
        lines = sn.index_path().read_text().splitlines()
        assert len(lines) == 2 and all(json.loads(line) for line in lines)


if __name__ == "__main__":
    test_sync_two_notes_and_duplicate_retry()
    test_torn_last_line_tolerated()
    test_backfill_rebuilds_from_archive()
    print("ok: 3 tests passed")
