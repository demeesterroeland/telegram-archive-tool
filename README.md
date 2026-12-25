# Chat Archive Tool

Export Telegram, Signal, and WhatsApp chat history to a browsable HTML archive with automatic voice transcription and image descriptions.

## Features

- WhatsApp-style HTML output with media viewer
- Automatic transcription of voice notes and video audio
- Automatic image descriptions using BLIP (local AI, no API)
- Language auto-detection for better transcription accuracy
- Caches transcriptions and descriptions — resumable runs

---

## Requirements

- **Python 3.8+** (the [daily sync](#daily-sync) needs **3.11+**)
- **ffmpeg** (for audio extraction)

### Install ffmpeg

| OS | Command |
|----|---------|
| Ubuntu/Debian | `sudo apt install ffmpeg` |
| macOS | `brew install ffmpeg` |
| Fedora | `sudo dnf install ffmpeg` |
| Arch | `sudo pacman -S ffmpeg` |
| Windows | Download from https://ffmpeg.org/download.html and add to PATH |

### Install Python dependencies

```bash
git clone https://github.com/demeesterroel/telegram-archive-tool.git
cd telegram-archive-tool
python3 -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

---

## Usage

```bash
./run.sh                                                    # fully interactive (auto-uses venv)
./run.sh --platform signal   [options]
./run.sh --platform telegram [options]
./run.sh --platform whatsapp [options]
```

**Common options (both platforms):**

| Flag | Description |
|------|-------------|
| `--platform`, `-p` | `signal`, `telegram`, or `whatsapp` |
| `--chat`, `-c` | Chat name to archive |
| `--start-date` | Start date `YYYY-MM-DD` (inclusive) |
| `--end-date` | End date `YYYY-MM-DD` (inclusive) |
| `--limit` | Max number of messages |
| `--transcription`, `-t` | Transcription method (see below) |

---

## Signal

Signal Desktop must be installed and have your message history.
Runs `sigexport` automatically before prompting for a chat.

```bash
python social-archive.py --platform signal --chat "Jane Doe"
python social-archive.py --platform signal --chat "Jane Doe" --start-date 2024-01-01
python social-archive.py --platform signal --skip-export --chat "Jane Doe" --limit 500
```

**Signal-specific options:**

| Flag | Description |
|------|-------------|
| `--export-dir`, `-e` | Path to sigexport output (default: `./archive/signal/source`) |
| `--signal-source` | Path to Signal config dir (see below) |
| `--skip-export` | Skip running sigexport, use existing export as-is |

**Signal config location** — pass via `--signal-source` if sigexport can't find it automatically:

| Install type | Path |
|---|---|
| Standard | `~/.config/Signal` |
| Flatpak | `~/.var/app/org.signal.Signal/config/Signal` |
| Snap | `~/snap/signal-desktop/current/.config/Signal` |

Flatpak example:
```bash
python social-archive.py --platform signal --chat "Jane Doe" \
  --signal-source ~/.var/app/org.signal.Signal/config/Signal
```

---

## Telegram

Requires API credentials — get from https://my.telegram.org/apps.

```bash
python social-archive.py --platform telegram --session my_account --chat "Jane Doe"
python social-archive.py --platform telegram --session my_account --chat "Jane Doe" --start-date 2024-01-01
python social-archive.py --platform telegram --session my_account --chat username123 --limit 500
```

**Telegram-specific options:**

| Flag | Description |
|------|-------------|
| `--session`, `-s` | Session name (login once, reuse later) |
| `--chat`, `-c` | Accepts name, username, phone number, or ID |

### Getting API credentials

1. Go to https://my.telegram.org/apps
2. Log in with your phone number
3. Create a new application
4. Copy your `api_id` and `api_hash`

---

## WhatsApp

No third-party tool required — export directly from the WhatsApp app.

### How to export a chat

**Android:**
1. Open the chat → tap ⋮ (three dots) → **More** → **Export chat**
2. Choose **Include media** (recommended) or **Without media**
3. Share/save the `.zip` file to your computer
4. Unzip it — you'll get a folder containing `_chat.txt` and media files

**iOS:**
1. Open the chat → tap the contact/group name at the top → **Export Chat**
2. Choose **Attach Media** (recommended) or **Without Media**
3. Share/save the `.zip` file to your computer
4. Unzip it — you'll get a folder containing `_chat.txt` and media files

### Usage

```bash
# Interactive — prompts for export folder and your name
python social-archive.py --platform whatsapp

# Point directly at a single unzipped export folder
python social-archive.py --platform whatsapp --export-dir ~/Downloads/WhatsApp\ Chat\ -\ Jane\ Doe

# Non-interactive with owner name (enables outgoing bubble styling)
python social-archive.py --platform whatsapp \
  --export-dir ~/Downloads/whatsapp-exports \
  --chat "WhatsApp Chat - Jane Doe" \
  --wa-owner "John Smith"

# Date range filter
python social-archive.py --platform whatsapp \
  --export-dir ~/Downloads/whatsapp-exports \
  --start-date 2024-01-01 --end-date 2024-12-31
```

**WhatsApp-specific options:**

| Flag | Description |
|------|-------------|
| `--export-dir`, `-e` | Path to the unzipped WhatsApp export folder |
| `--wa-owner` | Your name exactly as it appears in the export (enables outgoing styling) |

> **Note on `--wa-owner`**: WhatsApp exports use your contact name, not "Me". Run once without it to see all sender names, then re-run with the correct `--wa-owner` value to get proper outgoing/incoming bubble layout.

---

## Daily sync

`sync` brings a fixed set of Signal and Telegram chats up to date without asking anything: it fetches new messages, transcribes new voice and video notes, and writes one Markdown file per chat. A systemd user timer can run it hourly. It is Linux only and needs Python 3.11+.

### Config file

The config holds real names, so keep it **outside this repo**. Pass its path with `--config <path>` or in the `CHAT_ARCHIVE_SYNC_CONFIG` environment variable.

```toml
output_dir = "~/private-notes/chats"   # absolute, or starting with ~
transcription = "large-v3-turbo"       # default: local Whisper
describe_images = true                 # default
window_days = 7                        # default: how far back to look for edits and deletions
telegram_session = "my_account"        # required if there is a Telegram chat
archive_dir = "~/.local/share/chat-archive"  # default: ./archive in this repo

[[chat]]
platform = "signal"
name = "Alice"                         # contact name as `sigexport --list-chats` prints it
slug = "alice"                         # -> <output_dir>/alice.md (a-z, 0-9 and -)

[[chat]]
platform = "telegram"
name = "Bob"                           # username, id, or exact name or group title
slug = "bob"
```

`transcription` takes a key or a name from [Transcription Options](#transcription-options).

`archive_dir` holds, per chat, the store (`<platform>/output/<slug>/store.json`), the media and the transcription caches. The store is the **only copy** of deleted and edited messages: the Markdown can be rebuilt from it, but not the other way round. Keep it outside the repo (`git clean -fdx` deletes ignored files, `archive/` included) and back it up. The legacy `--platform` commands still write to `./archive`.

A Signal chat whose name contains a comma cannot be synced: `sigexport` separates the names with commas. A contact and a group (or two contacts) with the same name fail with `ambiguous chat name` until one of them is renamed in Signal.

A Telegram group is found by its exact title. Two chats with the same title fail with `chat name is not unique`.

For Telegram, log in once interactively first (`./run.sh --platform telegram`), because `sync` never asks for a code.

### First run

Run the first sync by hand, before installing the timer. The first full export and its transcriptions can take long, and the timer's service is stopped after 2 hours.

```bash
./run.sh sync --config ~/private-notes/sync.toml
```

### Install the timer

```bash
scripts/install-sync-timer.sh ~/private-notes/sync.toml
```

The sync then runs every hour and shortly after login, as long as you are logged in (Signal needs the unlocked keyring). The units in `~/.config/systemd/user/` point at this checkout and its `venv`, so run the script again after moving either the repo or the config file.

```bash
systemctl --user list-timers chat-archive-sync.timer   # next run
scripts/install-sync-timer.sh --uninstall              # remove the timer
```

To only write the unit files into `<dir>`, without installing anything:

```bash
scripts/install-sync-timer.sh --dest <dir> ~/private-notes/sync.toml
```

### Log and run report

- Each run appends a short report to `sync-log.md` in the **parent** folder of `output_dir`: per chat the new, edited, deleted and transcribed messages, or the error.
- The journal has the same report, plus counts and errors: `journalctl --user -u chat-archive-sync.service`. Transcripts and descriptions are not printed there.
- If a chat fails, the run sends a desktop notification and exits with status 1. The other chats are still synced.
- A config error, or a run stopped by the service after 2 hours (`TimeoutStartSec`), adds **no line to `sync-log.md`**: look in the journal. A config error also sends a notification; a stopped run does not.
- A Telegram attachment that fails to download leaves `[media download failed]` on the message and is reported as `media download failed: <n>`. Later runs try again as long as the message is within `window_days`.

### What is not archived

A message keeps one attachment. A Signal message with more gets `[+1 more attachment not archived]`, and an attachment `sigexport` could not export gets `[attachment could not be exported]`.

`sigexport` gives no message IDs, so Signal messages are told apart by timestamp, sender and order. Two messages from the same sender in the same millisecond, or in the repeated hour when summer time ends, may be confused with each other.

### Limits of capturing deleted messages (Signal)

Signal Desktop removes a message from its database when it processes a "delete for everyone". The hourly sync can only capture a message if Signal Desktop was **running and connected** while the message existed, and the sync ran before the delete arrived. When the laptop was off or Signal Desktop was closed, the message and its deletion arrive together at the next start, and the message is never stored. Keeping Signal Desktop running (autostart it at login, which is recommended) improves the capture rate. This is best effort.

---

## Output

Writes to `archive/<platform>/output/<chat-name>/`:

| File | Contents |
|------|----------|
| `signal_archive.html` / `chat_export.html` / `whatsapp_archive.html` | Browsable HTML archive |
| `transcriptions.json` | Cached voice/video transcriptions |
| `descriptions.json` | Cached image descriptions |
| `media/` | Symlink to export's media folder (Signal/WhatsApp) or downloaded files (Telegram) |

---

## Transcription Options

Choose at startup with `--transcription` / `-t`:

### Local Whisper (free, runs on your machine)

| Option | Model | Speed | Quality |
|--------|-------|-------|---------|
| `1` | tiny | Fastest | Lowest |
| `2` | base | Fast | Decent |
| `3` | small | Medium | Good — recommended for Dutch |
| `4` | medium | Slow | Very Good |
| `5` | large | Slowest | Best |
| `10` | large-v3-turbo | Fast | Best |

### Cloud API (requires API key)

| Option | Provider | Model | Quality |
|--------|----------|-------|---------|
| `6` | Google Gemini | gemini-flash | Excellent |
| `7` | Google Gemini | gemini-pro | Excellent |

**API keys** — stored in `sessions/config.json` or as environment variables:
```bash
export GEMINI_API_KEY=your_key
```

---

## Image Descriptions

Photos described automatically using BLIP (local model, no API):
- First run downloads ~1GB model
- Results cached in `descriptions.json`
- Skip with Ctrl+C during "PHASE 2b"

---

## Privacy & Security

- All data stored locally
- Session files contain auth tokens — never share or commit them
- Local Whisper and BLIP run entirely on your machine
- `archive/` and `sessions/` are in `.gitignore`

---

## License

MIT — see LICENSE file.
