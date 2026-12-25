"""Stick Notes: hold the StickS3's front button, speak, release; the note is transcribed by Hex and saved.

Talks VoiceStick protocol v2 (github.com/78/voicestick, docs/protocol.md) over Bluetooth, wraps the
stick's Opus packets in an Ogg file, runs `hex transcribe` on it, and appends the text to a dated
markdown file. Audio never leaves the Mac.
"""
import asyncio
import datetime as dt
import hashlib
import json
import logging
import os
import pathlib
import re
import struct
import sys

from bleak import BleakClient, BleakScanner

BASE = "8f2f0b84-6e6f-4b23-88f7-3a3ceafc51"
STREAM_TX, CONTROL_TX, CONTROL_RX, AUTHORIZED = (BASE + s for s in ("01", "02", "03", "08"))
HEX = "/Applications/Hex.app/Contents/MacOS/hex"
NOTES = pathlib.Path(os.environ.get("STICK_NOTES_DIR", pathlib.Path.home() / "Documents" / "Stick Notes"))
STATE = pathlib.Path.home() / ".config" / "stick-notes"
MIN_NOTE_MS = 600

log = logging.getLogger("stick-notes")


# ---------- Ogg Opus ----------
def _crc_table():
    t = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ 0x04C11DB7) if r & 0x80000000 else (r << 1)
        t.append(r & 0xFFFFFFFF)
    return t


_CRC = _crc_table()


def _ogg_crc(data):
    c = 0
    for b in data:
        c = ((c << 8) & 0xFFFFFFFF) ^ _CRC[((c >> 24) & 0xFF) ^ b]
    return c


def _page(packet, granule, serial, seq, flags):
    lacing = [255] * (len(packet) // 255) + [len(packet) % 255]
    hdr = struct.pack("<4sBBqIIIB", b"OggS", 0, flags, granule, serial, seq, 0, len(lacing)) + bytes(lacing)
    page = bytearray(hdr + packet)
    struct.pack_into("<I", page, 22, _ogg_crc(page))
    return bytes(page)


def opus_samples_48k(pkt):
    """Duration of one Opus packet in 48 kHz samples, from its TOC byte (RFC 6716 §3.1)."""
    if not pkt:
        return 0
    cfg, code = pkt[0] >> 3, pkt[0] & 3
    if cfg < 12:
        size = (480, 960, 1920, 2880)[cfg % 4]
    elif cfg < 16:
        size = (480, 960)[cfg % 2]
    else:
        size = (120, 240, 480, 960)[cfg % 4]
    frames = 1 if code == 0 else 2 if code in (1, 2) else (pkt[1] & 0x3F if len(pkt) > 1 else 0)
    return size * frames


def ogg_opus(packets, serial=0x5717C3):
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, 1, 312, 16000, 0, 0)
    vendor = b"stick-notes"
    tags = b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", 0)
    out = [_page(head, 0, serial, 0, 0x02), _page(tags, 0, serial, 1, 0)]
    granule = 0
    for i, p in enumerate(packets):
        granule += opus_samples_48k(p)
        out.append(_page(p, granule, serial, i + 2, 0x04 if i == len(packets) - 1 else 0))
    return b"".join(out)


# ---------- typing into the focused field ----------
TYPE_INTO_FOCUS = os.environ.get("STICK_NOTES_TYPE", "1") != "0"


def accessibility_ok(prompt=False):
    from ApplicationServices import AXIsProcessTrustedWithOptions, kAXTrustedCheckOptionPrompt
    return bool(AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: prompt}))


def paste_at_focus(text):
    """Paste text where the cursor is (clipboard + Cmd-V, as Hex does), then put the clipboard back."""
    import time
    import Quartz
    from AppKit import NSPasteboard, NSPasteboardItem, NSPasteboardTypeString

    pb = NSPasteboard.generalPasteboard()
    saved = [{t: item.dataForType_(t) for t in item.types()} for item in (pb.pasteboardItems() or [])]
    pb.clearContents()
    pb.setString_forType_(text, NSPasteboardTypeString)
    src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
    for down in (True, False):
        ev = Quartz.CGEventCreateKeyboardEvent(src, 9, down)  # 9 = 'v'
        Quartz.CGEventSetFlags(ev, Quartz.kCGEventFlagMaskCommand)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
    time.sleep(0.5)  # let the frontmost app read the clipboard before restoring it
    pb.clearContents()
    items = []
    for d in saved:
        item = NSPasteboardItem.alloc().init()
        for t, data in d.items():
            if data is not None:
                item.setData_forType_(data, t)
        items.append(item)
    if items:
        pb.writeObjects_(items)


# ---------- notes ----------
_hex_lock = None


async def transcribe(audio):
    """Run `hex transcribe`. Hex does one transcription at a time, so queue ours and wait out its own."""
    global _hex_lock
    _hex_lock = _hex_lock or asyncio.Lock()
    async with _hex_lock:
        for attempt in range(60):
            proc = await asyncio.create_subprocess_exec(
                HEX, "transcribe", str(audio), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, err = await proc.communicate()
            if proc.returncode == 0:
                return out.decode().strip()
            msg = err.decode().strip()
            if "busy" not in msg:
                raise RuntimeError(f"hex transcribe failed ({proc.returncode}): {msg[:300]}")
            await asyncio.sleep(1)
        raise RuntimeError("hex stayed busy for a minute")

UPLOAD_STREAM = 0xFFFF


def _digest(packets):
    return hashlib.sha1(b"".join(packets)).hexdigest()


def seen_before(packets):
    """True if this exact recording was already saved (an upload can repeat after a dropped link)."""
    seen = STATE / "uploaded"
    return seen.exists() and _digest(packets) in set(seen.read_text().split())


def mark_seen(packets):
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "uploaded").open("a") as f:
        f.write(_digest(packets) + "\n")


# ---------- JSONL index (notes.jsonl, one object per note, for agents) ----------
def index_path(notes=None):
    return (notes or NOTES) / "notes.jsonl"


def _iso(when):
    return when.astimezone().isoformat(timespec="seconds")


def read_index(notes=None):
    """All parseable index entries; a torn final line (crash mid-append) is skipped."""
    path = index_path(notes)
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("id"):
            entries.append(entry)
    return entries


def append_index(entry, notes=None):
    """Append one entry unless its id is already indexed. Returns True if written.

    Single O_APPEND write + fsync, so a crash can at worst tear the last line,
    which read_index skips and the next append terminates with a newline first.
    """
    path = index_path(notes)
    if entry["id"] in {e["id"] for e in read_index(notes)}:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
    if path.exists() and path.stat().st_size and not path.read_bytes().endswith(b"\n"):
        line = "\n" + line
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
    try:
        os.write(fd, line.encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    return True


def _ogg_packets(data):
    """Opus packets from an Ogg file (inverse of ogg_opus, for backfill digests)."""
    packets, pos, cur = [], 0, b""
    while pos + 27 <= len(data):
        nseg = data[pos + 26]
        lacing = data[pos + 27:pos + 27 + nseg]
        body = pos + 27 + nseg
        for length in lacing:
            cur += data[body:body + length]
            body += length
            if length < 255:
                packets.append(cur)
                cur = b""
        pos = body
    return [p for p in packets if not p.startswith((b"OpusHead", b"OpusTags"))]


_MD_HEAD = re.compile(r"^## (?:(\d{2}):(\d{2})|time unknown, synced \d{2}:\d{2}) "
                      r"\((\d+)s(, recorded offline)?\)$")
_MD_AUDIO = re.compile(r"^\[audio\]\(([^)]+)\)$")


def backfill_entries(notes=None):
    """Index entries rebuilt from the existing dated Markdown + Ogg archive."""
    notes = notes or NOTES
    entries = []
    for md in sorted(notes.glob("????-??-??.md")):
        day = dt.date.fromisoformat(md.stem)
        synced = _iso(dt.datetime.fromtimestamp(md.stat().st_mtime))
        section = None
        for line in md.read_text(errors="replace").splitlines() + ["## end"]:
            head = _MD_HEAD.match(line)
            if head or line == "## end":
                if section:
                    entries.append(section)
                section = None
                if head:
                    hh, mm, secs, offline = head.groups()
                    known = hh is not None
                    started = dt.datetime.combine(
                        day, dt.time(int(hh), int(mm)) if known else dt.time())
                    section = {
                        "id": None, "recorded_at": _iso(started) if known else day.isoformat(),
                        "unix_ms": int(started.timestamp() * 1000) if known else None,
                        "duration_ms": int(secs) * 1000, "transcript": "",
                        "markdown_path": md.name, "audio_path": None, "sha1": None,
                        "source": "offline" if offline else "dictation", "synced_at": synced,
                        "_lines": [],
                    }
                continue
            if section is None:
                continue
            audio = _MD_AUDIO.match(line.strip())
            if audio:
                section["audio_path"] = audio.group(1)
            elif line.strip():
                section["_lines"].append(line.strip())
        # (loop appends the final section via the "## end" sentinel)
    for entry in entries:
        entry["transcript"] = " ".join(entry.pop("_lines"))
        if entry["transcript"] == "_(no speech recognised)_":
            entry["transcript"] = ""
        audio = notes / entry["audio_path"] if entry["audio_path"] else None
        if audio and audio.exists():
            entry["sha1"] = _digest(_ogg_packets(audio.read_bytes()))
        entry["id"] = entry["sha1"] or hashlib.sha1(
            f"{entry['recorded_at']}|{entry['transcript']}".encode()).hexdigest()
    entries.sort(key=lambda e: (e["unix_ms"] or 0, e["recorded_at"]))
    seen, unique = set(), []
    for entry in entries:
        if entry["id"] not in seen:
            seen.add(entry["id"])
            unique.append(entry)
    return unique


def rebuild_index(notes=None):
    """Regenerate notes.jsonl from the archive, atomically. Returns entry count."""
    notes = notes or NOTES
    entries = backfill_entries(notes)
    path = index_path(notes)
    tmp = path.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n"
                           for e in entries))
    os.replace(tmp, path)
    return len(entries)


async def save_note(packets, started: dt.datetime, duration_ms, offline=False, clock_known=True,
                    unix_ms=None):
    day = NOTES / started.strftime("%Y-%m-%d")
    (day / "audio").mkdir(parents=True, exist_ok=True)
    audio = day / "audio" / f"{started.strftime('%H%M%S')}.ogg"
    audio.write_bytes(ogg_opus(packets))
    text = await transcribe(audio)
    md = NOTES / f"{started.strftime('%Y-%m-%d')}.md"
    new = not md.exists()
    with md.open("a") as f:
        if new:
            f.write(f"# Stick notes, {started.strftime('%A %-d %B %Y')}\n")
        when = started.strftime('%H:%M') if clock_known else f"time unknown, synced {started.strftime('%H:%M')}"
        tag = ", recorded offline" if offline else ""
        f.write(f"\n## {when} ({duration_ms / 1000:.0f}s{tag})\n\n"
                f"{text or '_(no speech recognised)_'}\n\n"
                f"[audio]({started.strftime('%Y-%m-%d')}/audio/{audio.name})\n")
    sha1 = _digest(packets)
    append_index({
        "id": sha1,
        "recorded_at": _iso(started),
        "unix_ms": unix_ms if unix_ms is not None
                   else int(started.timestamp() * 1000) if clock_known else None,
        "duration_ms": int(duration_ms),
        "transcript": text,
        "markdown_path": md.name,
        "audio_path": f"{started.strftime('%Y-%m-%d')}/audio/{audio.name}",
        "sha1": sha1,
        "source": "offline" if offline else "dictation",
        "synced_at": _iso(dt.datetime.now()),
    })
    log.info("saved %s: %s", md.name, text[:120])
    return text


# ---------- protocol ----------
class Stick:
    def __init__(self, client: BleakClient):
        self.c = client
        self.next_id = 1
        self.pending = {}
        self.chunks = {}
        self.packets = None
        self.t0 = None
        self.started = None
        self.jobs = set()
        self.upload_jobs = []
        self.up = None

    async def rpc(self, method, params=None, timeout=4.0):
        rid = self.next_id
        self.next_id += 1
        msg = {"id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        await self._send(msg)
        try:
            reply = await asyncio.wait_for(fut, timeout)
        finally:
            self.pending.pop(rid, None)
        if "error" in reply:
            raise RuntimeError(f"{method}: {reply['error']}")
        return reply.get("result")

    async def notify(self, method, params):
        await self._send({"method": method, "params": params})

    async def _send(self, msg):
        body = json.dumps(msg, separators=(",", ":")).encode()
        await self.c.write_gatt_char(CONTROL_RX, struct.pack("<BBH", 2, 0x10, len(body)) + body, response=True)

    def on_control(self, _char, data: bytearray):
        if len(data) < 4 or data[0] != 2:
            return
        ftype, plen = data[1], struct.unpack_from("<H", data, 2)[0]
        if ftype == 0x10:
            self._dispatch(bytes(data[4:4 + plen]))
        elif ftype == 0x1F:
            mid, idx, count = data[4], data[5], data[6]
            parts = self.chunks.setdefault(mid, {})
            parts[idx] = bytes(data[7:4 + plen])
            if len(parts) == count:
                self._dispatch(b"".join(parts[i] for i in range(count)))
                del self.chunks[mid]

    def _dispatch(self, raw):
        try:
            msg = json.loads(raw)
        except ValueError:
            log.warning("bad control json: %r", raw[:80])
            return
        if "id" in msg and msg["id"] in self.pending:
            self.pending[msg["id"]].set_result(msg)
        elif "event" in msg:
            log.info("event %s %s", msg["event"], msg.get("data"))
            fut = getattr(self, "uploaded", None)
            if msg["event"] == "notes.uploaded" and fut is not None and not fut.done():
                fut.set_result(msg.get("data") or {})

    def on_stream(self, _char, data: bytearray):
        if len(data) < 18 or data[0] != 2 or data[1] != 0x01:
            return
        header_len, sid, flags = struct.unpack_from("<HHB", data, 2)
        ts, plen = struct.unpack_from("<IH", data, 12)
        payload = bytes(data[header_len:header_len + plen])
        if sid == UPLOAD_STREAM:
            self.on_upload(flags, payload)
            return
        if flags & 0x01:
            self.packets, self.t0, self.started = [], ts, dt.datetime.now()
            log.info("recording")
        if payload and self.packets is not None:
            self.packets.append(payload)
        if flags & 0x02 and self.packets is not None:
            packets, duration = self.packets, (ts - self.t0) & 0xFFFFFFFF
            self.packets = None
            job = asyncio.get_running_loop().create_task(self.finish(packets, duration, self.started))
            self.jobs.add(job)
            job.add_done_callback(self.jobs.discard)

    def on_upload(self, flags, payload):
        if flags & 0x01:
            unix_ms = struct.unpack_from("<Q", payload, 0)[0] if len(payload) >= 8 else 0
            self.up = {"unix_ms": unix_ms, "packets": []}
        elif flags & 0x02:
            if getattr(self, "up", None) is None:
                return
            note, self.up = self.up, None
            duration = struct.unpack_from("<I", payload, 0)[0] if len(payload) >= 4 else 0
            if not duration:
                duration = 60 * len(note["packets"])
            job = asyncio.get_running_loop().create_task(self.save_uploaded(note, duration))
            self.jobs.add(job)
            self.upload_jobs.append(job)
            job.add_done_callback(self.jobs.discard)
        elif getattr(self, "up", None) is not None and payload:
            self.up["packets"].append(payload)

    async def save_uploaded(self, note, duration_ms):
        if duration_ms < MIN_NOTE_MS or not note["packets"] or seen_before(note["packets"]):
            return
        known = note["unix_ms"] > 0
        started = dt.datetime.fromtimestamp(note["unix_ms"] / 1000) if known else dt.datetime.now()
        await save_note(note["packets"], started, duration_ms, offline=True, clock_known=known,
                        unix_ms=note["unix_ms"] if known else None)
        mark_seen(note["packets"])

    async def sync_offline_notes(self):
        """Upload notes the stick recorded while away, save them, then clear the stick."""
        try:
            await self.rpc("time.set", {"unix_ms": int(dt.datetime.now().timestamp() * 1000)})
            info = await self.rpc("notes.info")
        except RuntimeError as e:
            log.info("stick firmware has no offline notes (%s)", e)
            return
        log.info("offline notes on stick: %s", info)
        if not info.get("count"):
            return
        await self.show("busy", f"Syncing {info['count']} notes")
        self.upload_jobs = []
        self.uploaded = asyncio.get_running_loop().create_future()
        await self.rpc("notes.upload")
        done = await asyncio.wait_for(self.uploaded, timeout=600)
        results = await asyncio.gather(*self.upload_jobs, return_exceptions=True)
        failed = [r for r in results if isinstance(r, Exception)]
        for r in failed:
            log.error("offline note failed: %r", r)
        if done.get("ok") and done.get("count") == len(self.upload_jobs) and not failed:
            await self.rpc("notes.clear", timeout=30)
            log.info("synced and cleared %d offline notes", len(results))
            await self.show("idle", f"Synced {len(results)} notes")
        else:
            log.warning("upload incomplete (%s, %d saved, %d failed); keeping notes on stick",
                        done, len(results) - len(failed), len(failed))
            await self.show("error", "Sync incomplete")

    async def finish(self, packets, duration_ms, started):
        if duration_ms < MIN_NOTE_MS or not packets:
            log.info("ignored %d ms press", duration_ms)
            await self.show("idle", "Hold to note")
            return
        await self.show("busy", "Saving")
        try:
            text = await save_note(packets, started, duration_ms)
            typed = False
            if text and TYPE_INTO_FOCUS:
                if accessibility_ok():
                    await asyncio.to_thread(paste_at_focus, text)
                    typed = True
                else:
                    log.warning("not typed: Stick Notes needs Accessibility permission")
            words = len(text.split())
            await self.show("idle", (f"Typed {words} words" if typed else f"Saved {words} words")
                            if text else "No speech heard")
        except Exception as e:  # report on the stick and keep running
            log.exception("note failed")
            await self.show("error", str(e)[:40])

    async def show(self, scene, text):
        try:
            await self.notify("display.set", {"scene": scene, "text": text})
        except Exception:
            log.warning("display.set failed", exc_info=True)


async def find_stick(timeout=20.0):
    saved = STATE / "device"
    want = saved.read_text().strip() if saved.exists() else None
    log.info("looking for %s", want or "an unpaired VS- stick (press its front button)")
    dev = await BleakScanner.find_device_by_filter(
        lambda d, adv: (d.address == want) if want else (d.name or adv.local_name or "").startswith("VS-"),
        timeout=timeout)
    return dev


async def session(dev):
    gone = asyncio.Event()
    async with BleakClient(dev, disconnected_callback=lambda _c: gone.set(), timeout=20) as client:
        log.info("connected to %s (%s)", dev.name, dev.address)
        await asyncio.sleep(0.4)  # the firmware wants pairing to start after the link is up
        auth = await client.read_gatt_char(AUTHORIZED)  # encrypted read: macOS pairs here
        if bytes(auth) != b"\x01":
            raise RuntimeError(f"stick did not authorize this Mac: {bytes(auth)!r}")
        STATE.mkdir(parents=True, exist_ok=True)
        (STATE / "device").write_text(dev.address)
        stick = Stick(client)
        await client.start_notify(CONTROL_TX, stick.on_control)
        await client.start_notify(STREAM_TX, stick.on_stream)
        info = await stick.rpc("device.get_info")
        log.info("device %s firmware %s battery %s", info.get("hardware"), info.get("firmware_version"),
                 info.get("battery"))
        await stick.rpc("device.reset")
        await stick.rpc("stream.start", {
            "kind": "audio_in",
            "format": {"codec": "opus", "sample_rate": 16000, "channels": 1, "frame_ms": 60},
            "trigger": {"mode": "button_hold", "button": "primary"},
            "local_display_feedback": True,
        })
        await stick.show("idle", "Hold to note")
        log.info("ready: hold the front button to record")
        try:
            await stick.sync_offline_notes()
        except Exception:
            log.exception("offline sync failed")
            await stick.show("error", "Sync failed")
        else:
            await asyncio.sleep(2)
            await stick.show("idle", "Hold to note")
        await gone.wait()
        log.info("disconnected")
        if stick.jobs:
            await asyncio.gather(*stick.jobs, return_exceptions=True)


async def main():
    NOTES.mkdir(parents=True, exist_ok=True)
    if TYPE_INTO_FOCUS:
        log.info("typing into focused field: %s",
                 "allowed" if accessibility_ok(prompt=True) else "needs Accessibility permission (prompted)")
    while True:
        try:
            dev = await find_stick()
            if dev:
                await session(dev)
        except Exception:
            log.exception("session error")
        await asyncio.sleep(3)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stdout)
    if len(sys.argv) > 1 and sys.argv[1] == "rebuild-index":
        # Regenerate notes.jsonl from the existing Markdown/Ogg archive.
        target = pathlib.Path(sys.argv[2]) if len(sys.argv) > 2 else NOTES
        print(f"indexed {rebuild_index(target)} notes into {index_path(target)}")
        sys.exit(0)
    if len(sys.argv) > 2 and sys.argv[1] == "selftest":
        # Re-mux the packets of an existing Ogg Opus file through our writer and save a note from them.
        packets = _ogg_packets(pathlib.Path(sys.argv[2]).read_bytes())
        NOTES = pathlib.Path(sys.argv[3])
        print(asyncio.run(save_note(packets, dt.datetime.now(), sum(map(opus_samples_48k, packets)) // 48)))
        sys.exit(0)
    asyncio.run(main())
