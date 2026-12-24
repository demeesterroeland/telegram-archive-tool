# Daily sync of selected chats into a private folder: design

Status: draft, 2026-12-24

## Intent

The owner wants a private, verbatim archive of selected chats to read with Claude. Today every update is manual: export, transcribe, work out what was already done, wait, and upload again. Because that is tedious, it stops getting done. The owner also wants an exact record to check memory against.

The goal is that a small, fixed set of chats ends up **automatically, at least once a day** in a **private local folder**, as plain files that Claude Code or T3 can read directly. Each file holds every message verbatim, with date and time, voice notes transcribed in place, and a link to the original audio.

## Goals

- **One command, `sync`**, brings every configured chat up to date. It fetches only new messages, transcribes only new voice and video notes, and writes one Markdown file per person.
- **Runs unattended**, hourly while the owner is logged in, and at least once a day. No prompts, and a failure on one chat or platform must not stop the others.
- **Keeps everything that ever arrived (append-only).** Edited messages keep their earlier versions. Messages deleted or expired at the source stay in the archive, marked `deleted by sender` (or `expired`) with the time it was noticed. One contact regularly deletes messages after sending them, which is why the sync runs hourly: to capture as many messages as possible before they are deleted.
- **Verbatim and traceable output.** Each message line has date, time, sender and text. A transcribed voice note shows that it is a transcript, and links to the original audio file. The output contains no summaries.
- **Short run report** of what changed and what failed, so a silent failure is noticed.
- **Personal data stays out of this public repo.** The tool reads a config file that lives in the private folder.

## Non-goals

- WhatsApp: the owner does not use it for these chats.
- Search, an index or an MCP server: the whole text fits in Claude's context. This may come later if the archive grows.
- Cloud transcription (#1) and the whisper.cpp backend (#2). On this laptop the pip build of whisper.cpp was slower than PyTorch (31 s vs 15.5 s for the same model), so #2 brings no gain for now.
- Real-time updates. Hourly is enough.
- Archiving every chat. Only the configured ones are synced.

## Anti-goals

These make the result a failure even if it technically works:

- Any chat content, names or config reaching GitHub, either this public repo or any other.
- Output that paraphrases, summarizes or "cleans up" what people said. Filler-word removal is not allowed in this output.
- Audio leaving the machine by default.
- Re-transcribing or re-downloading everything on each run, which makes runs slow and the laptop busy.

## Constraints

- **Machine:** Linux laptop with 8 CPU cores and no GPU. Signal Desktop is installed as a Flatpak (`org.signal.Signal`).
- **Signal:** export goes through `sigexport` (package `signal-export`). It supports `--chats` (comma-separated contact names), `--start`, and `--old` (merge with a previous export). Opening the Signal Desktop database needs the DB key, which on Linux comes from the desktop keyring. The keyring is only unlocked in a logged-in session.
- **Telegram:** uses the existing Telethon user session in `sessions/`, so it reads the owner's own account and full history.
- **Volume:** 4 chats (3 Signal, 1 Telegram), about 200 KB of text so far, plus media. All four are one-to-one chats, one per person, so "one file per person" equals "one file per chat". Groups and people on more than one platform are out of scope.
- **Environment:** the venv was created under an older repo path. Its console-script shebangs (e.g. `venv/bin/sigexport`) point to a path that no longer exists. Recreate the venv, or call the module through the venv's Python (`python -m sigexport`).
- **Uncommitted changes:** the main checkout has uncommitted edits in `run.sh` and `social-archive.py` that work around the venv path. Commit or carry them over first.

## Approaches considered

- **A. Daily Markdown files per person in the private folder.** No server. Claude reads the files. **Chosen**, because it is the simplest way to remove the manual work and keeps the source easy to inspect.
- **B. A plus a SQLite/FTS index and a local MCP server.** Rejected for now: no search is needed while everything fits in context. It stays possible later because the per-chat state and messages are kept.
- **C. An always-on agent (OpenClaw / Hermes) with access to the chats.** Rejected: broad access to private conversations, prompt-injection risk from message content, and no guarantee of verbatim recall.

## Design

### Config: lives in the private folder, not in this repo

The tool gets the path through `--config <path>` or an environment variable. The proposed file name is `sync.toml`:

```toml
output_dir = "~/projects/prive/<private-folder>/chats"
transcription = "turbo"        # local Whisper large-v3-turbo (new option, see below)
describe_images = true

[[chat]]
platform = "signal"
name = "<Signal contact name as sigexport lists it>"
slug = "<file-name>"           # -> chats/<file-name>.md

[[chat]]
platform = "telegram"
name = "<Telegram username, id or exact name>"
slug = "<file-name>"
```

### `sync` subcommand

`./run.sh sync --config <path>` runs fully non-interactively. For each chat in the config:

1. **Fetch new messages.**
   - Telegram: download messages newer than the last stored message id for that chat (`min_id`), with their media.
   - Signal: run `sigexport` once for all configured Signal chats (`--chats a,b,c`). Use `--start` with the last sync time minus a safety margin, or `--old` to merge, whichever proves reliable. Keep only messages that are not already stored.
2. **Merge (append-only)** into the existing per-chat store (`messages.json`, media) under `archive/<platform>/output/<chat>/`, de-duplicated on a stable message key (platform id, or timestamp+sender+text hash for Signal). Never remove a stored message. To detect edits and deletions, re-read a recent window on each run (proposal: the last 7 days):
   - A message whose text changed gets the new version added, and the old one kept (`edited`).
   - A stored message that is missing from the source window is marked `deleted` with the time it was noticed.
   - Signal disappearing messages that expired are treated the same way (`expired`).
3. **Transcribe and describe new media only**, using the existing caches (`transcriptions.json`, `descriptions.json`).
   - **Default model: Whisper `large-v3-turbo`**, local through the existing `openai-whisper`. It is not in `TRANSCRIPTION_METHODS` yet, so add it ("5=large" is the much slower large-v3).
   - Benchmark on a 25.9 s Flemish voice note, i3-1315U, no GPU:
     - `medium`: 44 s, and it smoothed out self-corrections and small words.
     - `large-v3-turbo`: 15.5 s plus 5 s model load. It kept the self-corrections and small words, and matched the Gemini transcript almost word for word.
   - Optionally re-transcribe the existing cached `medium` transcripts with turbo. Keep the old text, and store the model with each transcript.
4. **Write `<output_dir>/<slug>.md`** fully from the store. Rewriting the whole file each time is cheap at this size and avoids partial-update bugs. Write to a temp file, then rename.
5. **Record state** per chat: last message id or timestamp, and last successful sync time.

Telegram currently writes to the relative path `Path("archive")`, which depends on the working directory. Anchor it to the project root like the Signal and WhatsApp paths, so the timer can run from anywhere.

### Markdown format per person

```markdown
# <Name> (<platform>)

_Last synced: 2026-12-24 08:12. Messages: 1,234. Source: archive/<platform>/output/<chat>/_

## 2026-12-23

**[09:14] <Name>:** text as sent
**[09:20] Me:** text as sent
**[21:03] <Name>:** 🎤 voice note 0:26 ([audio](file:///…/media/…oga))
> Transcript (automatic, Whisper large-v3-turbo; the audio is the source): "…"
**[21:04] <Name>:** ~~text as sent~~ _(deleted by sender, noticed 2026-12-23 22:00)_
**[21:04] <Name>:** new text _(edited; earlier: "old text")_
**[21:05] Me:** 📷 photo ([file](file:///…/media/…jpg)): _image description (BLIP): …_
```

- One `##` heading per day, so it is easy to jump to "the conversation of 3 December".
- Links to media use absolute `file://` paths into the archive. Media is not copied, so the private folder stays small.
- The transcript is labeled with its engine, so it is never mistaken for the literal audio. Even turbo can miss a filler ("ehm") or mishear a name, so the audio link stays the ground truth.

### Daily run

- A **systemd user service + timer**, `OnCalendar=hourly` with `Persistent=true`. Runs are cheap when nothing changed: only new items are processed, and the Whisper model only loads when there is something to transcribe. Because Signal needs the unlocked keyring, the service runs in the user session, and the run is also triggered shortly after login (e.g. `OnStartupSec` or a login hook), not only at a fixed night-time hour.
- A lock file prevents two runs at once.
- Each run appends a short report to `<output_dir>/../sync-log.md` (or a similar file in the private folder): per chat, the new messages, new transcriptions and errors. On error the run also sends a desktop notification (`notify-send`).

### Private folder (private, outside this repo)

The private folder, created with mode 700, is not a git repo and must never be pushed to GitHub. Set up:

- `CLAUDE.md`: the assistant instructions, migrated from the owner's claude.ai project. It contains rules to:
  - read `chats/` for source material;
  - always quote verbatim with date and time when recalling what someone said, and say when something is a transcript;
  - keep insights in `inzichten/` and session summaries in `journaal/`.
- `.claude/settings.json`: `autoMemoryDirectory` pointing at `<folder>/geheugen/` (absolute path), so Claude's memory stays inside the folder, and a high `cleanupPeriodDays` (e.g. 36500), so Claude Code does not delete this project's session transcripts in `~/.claude/projects/` after the default of 30 days. **The owner wants to keep them.** Verify whether a project-level `cleanupPeriodDays` applies to this project only. If the cleanup only honours the user-level setting, ask the owner before changing it there, because that affects every project. Claude still writes lasting insights to `journaal/`. Those transcripts cannot be moved per project. T3 thread history also stays in T3's own store.
- `sync.toml` (see above).
- Optional: convert an export of the old claude.ai project (Settings → Privacy → Export data; `conversations.json`, `projects.json`) to Markdown in `journaal/archief-claude-ai/`.

### Limits of capturing deleted messages (Signal)

Signal Desktop removes a message from its database when it processes a "delete for everyone". The hourly sync can only capture a message if Signal Desktop was **running and connected** while the message existed, and the sync ran before the delete arrived. When the laptop was off or Signal Desktop was closed, the message and its deletion arrive together at the next start, and the message is never stored. Keeping Signal Desktop running (autostart) improves the capture rate. This is best effort and the docs must say so.

## Left to the builder

- How to fetch Signal incrementally (`--start` vs `--old`), and the exact de-duplication key. Verify against a real export.
- Whether `sigexport` reads the Flatpak Signal path and the keyring without a password prompt in a systemd user service. If not, document the fallback (run on login, or `--password` from a secret store, never in plain text in the config).
- How to keep the existing HTML output working next to the new Markdown output.
- Tests: the Markdown writer (fixtures), merge and de-duplication, and the state file. No live network in tests.
