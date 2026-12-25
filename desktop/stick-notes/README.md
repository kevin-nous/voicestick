# Stick Notes

A local receiver for this branch's StickS3 firmware. Hold the front button, speak, let go: the note is
transcribed on the Mac by Hex (`hex transcribe`), typed where the cursor is, and appended to
`~/Documents/Stick Notes/<date>.md` with its audio. Notes recorded while the Mac is away are kept on the
stick (about 13 minutes) and synced, then cleared, on the next connection. Each note also appends one
JSON object to `~/Documents/Stick Notes/notes.jsonl` (id = SHA-1 of the Opus packets, recorded_at,
unix_ms, duration_ms, transcript, relative markdown/audio paths, sha1, source, synced_at) so agents
can read the archive without parsing Markdown; appends are idempotent by id.
`stick_notes.py rebuild-index [dir]` regenerates the index from the existing Markdown/Ogg files.

Install: copy `app/Info.plist` and `app/run` into `~/Applications/Stick Notes.app/Contents/` and
`.../Contents/MacOS/`, and `stick_notes.py` into `.../Contents/Resources/`. It runs as an app because
macOS kills command-line processes that use Bluetooth. Typing needs Accessibility permission for
Stick Notes. Log: `~/Library/Logs/stick-notes.log`.

Firmware changes (offline notes): `components/note_store`, the offline path in `audio_pipeline.c`,
and in `main.c` the offline capture, `notes.info`, `notes.upload`, `notes.clear` and `time.set` RPCs, and
side-button 3 s hold to pair another computer.
