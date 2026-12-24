# Daily Chat Sync Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a `sync` command that runs unattended and keeps a configured set of Signal and Telegram one-to-one chats up to date. It stores messages append-only, transcribes new voice notes locally with Whisper large-v3-turbo, and writes one verbatim Markdown file per person into a private folder. A systemd user timer runs it hourly.

**Architecture:** New importable package `chatsync/`, because the hyphenated `social-archive.py` cannot be imported:
- Pure core: config, store, merge, markdown.
- Thin platform adapters: Signal via `sigexport`, Telegram via Telethon.
- One runner that ties them together, with a lock and a run report.

`social-archive.py` gains a `sync` subcommand that delegates to `chatsync.cli`. The existing transcription and image description (`common.transcribe_media`, `common.describe_images`) are reused unchanged, apart from one new model option.

**Tech Stack:** Python 3.14 (`tomllib`), Telethon, signal-export (`python -m sigexport`), openai-whisper, pytest, systemd user units.

**Spec:** `docs/superpowers/specs/2026-12-24-daily-sync-design.md`

## Global Constraints

- **No personal data in the repo.** No chat names, contact names, message text or real config in code, tests, fixtures or docs. Fixtures use invented names (`Alice`, `Bob`).
- **The config file lives outside the repo.** Its path comes from `--config <path>`, or from env `CHAT_ARCHIVE_SYNC_CONFIG`.
- **Append-only.** Never remove a stored message. Edits keep earlier versions. Messages missing at the source are marked, not dropped.
- **No summarizing or cleaning of message text** in the Markdown output.
- **Audio never leaves the machine by default.** The `sync` default is local Whisper `large-v3-turbo`.
- **Paths are anchored to the repo root** (`Path(__file__).resolve().parent…`), never to the current working directory. This covers the Telegram output dir too.
- **Unattended:** `sync` never calls `input()`. A failure in one chat is recorded and the next chat continues.
- **Tests:** no network, no Telethon login, no real `sigexport`. Mock them with fakes or subprocess stubs.
- **Python env:** the main checkout's venv (`~/projects/prive/telegram-archive-tool/venv`) has broken console-script shebangs, because it was created under an old path. Always call `venv/bin/python -m <module>`, never `venv/bin/<script>`.

## Review Focus

1. **`sigexport` fails, or returns nothing for a chat.** Do not mark any stored message as deleted. Record an error for that chat. Covered by a test in Task 3.
2. **Timezones.** Telegram dates are UTC and Signal dates are naive local time. Day headings and times must be in local time, and a message at 00:30 local must not land under the previous day. Tested in Task 2 (normalization) and Task 4 (rendering).
3. **Two Signal messages from the same sender in the same second.** Both are kept as separate messages with stable keys. Tested in Task 5.
4. **A configured chat cannot be found** (renamed contact, typo). That chat gets an error in the report, the other chats still sync, and the exit code is non-zero. Tested in Task 7.
5. **A second run starts while a long first run (full history plus transcription) is still busy.** The second run exits at once with code 0 and the log line `another sync is running`. Tested in Task 7.

---

### Task 0: Carry over the venv-path fix and add the test setup

**Files:**
- Modify: `run.sh`, `social-archive.py` (apply the uncommitted diff from the main checkout)
- Create: `requirements-dev.txt`, `tests/__init__.py`, `tests/conftest.py`, `pytest.ini`

- [ ] **Step 1:** Apply the main checkout's uncommitted edits to this branch:
  ```bash
  git -C ~/projects/prive/telegram-archive-tool diff -- run.sh social-archive.py | git apply
  ```
  Expected: `run.sh` exports `PATH="$SCRIPT_DIR/venv/bin:$PATH"`, and `run_sigexport` resolves `sigexport_bin`.
- [ ] **Step 2:** Change `run_sigexport` to run `[sys.executable, "-m", "sigexport", ...]` instead of the console script, so the broken shebang no longer matters.
- [ ] **Step 3:** Create `requirements-dev.txt` containing `pytest>=8`. Create `pytest.ini` with `testpaths = tests`. Add a `conftest.py` that puts the repo root on `sys.path`. Install pytest with `~/projects/prive/telegram-archive-tool/venv/bin/python -m pip install -r requirements-dev.txt`.
- [ ] **Step 4:** Run `~/projects/prive/telegram-archive-tool/venv/bin/python -m pytest`. Expected: `no tests ran`, exit code 5.
- [ ] **Step 5: Commit** with message `chore: run sigexport via python -m, add pytest setup`.

---

### Task 1: Sync config

**Files:**
- Create: `chatsync/__init__.py`, `chatsync/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces:
  - `@dataclass ChatConfig(platform: Literal["signal","telegram"], name: str, slug: str)`
  - `@dataclass SyncConfig(output_dir: Path, transcription: str, describe_images: bool, telegram_session: Optional[str], window_days: int, chats: list[ChatConfig])`
  - `load_sync_config(path: Path) -> SyncConfig`
  - `class ConfigError(Exception)`

- [ ] **Step 1: Write failing tests**
  - `test_loads_minimal_config`: a TOML file with `output_dir = "~/x/chats"` and one signal chat `name="Alice"`, `slug="alice"`. Expect `output_dir == Path.home()/"x/chats"` and `transcription == "large-v3-turbo"`. Expect the defaults `describe_images is True` and `window_days == 7`.
  - `test_rejects_bad_slug`: `slug="../alice"` raises `ConfigError`. Only `^[a-z0-9-]+$` is allowed.
  - `test_rejects_duplicate_slug`: two chats with `slug="alice"` raise `ConfigError`.
  - `test_telegram_chat_requires_session`: a telegram chat without top-level `telegram_session` raises `ConfigError`.
  - `test_rejects_unknown_platform`: `platform="whatsapp"` raises `ConfigError`.
- [ ] **Step 2:** Run `python -m pytest tests/test_config.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement `load_sync_config` with `tomllib`. Expand `~` in `output_dir`. TOML keys: `output_dir`, `transcription`, `describe_images`, `telegram_session`, `window_days`, `[[chat]]` (`platform`, `name`, `slug`).
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5: Commit** with message `feat(sync): load and validate sync config`.

---

### Task 2: Store, message model and merge

**Files:**
- Create: `chatsync/store.py`
- Test: `tests/test_store.py`

**Interfaces:**
- Produces:
  - `@dataclass Message(key: str, date: datetime, sender: str, text: str, media: Optional[dict] = None, status: Literal["active","deleted"] = "active", status_noticed: Optional[datetime] = None, edits: list[dict] = field(default_factory=list))`
    - `date` is always timezone-aware, in local time.
    - `sender` is `"Me"` or the contact's display name.
    - `edits` holds items `{"text": str, "noticed": iso str}`, oldest first.
    - `media` has the same keys as today: `type, path, filename`, plus optional `transcription, transcription_model, description`.
  - `to_local(dt: datetime) -> datetime`: naive is treated as local time; the result is aware and in local time.
  - `@dataclass ChatStore(platform: str, name: str, slug: str, last_sync: Optional[datetime], last_message_id: Optional[int], messages: list[Message])`
  - `load_store(path: Path, platform: str, name: str, slug: str) -> ChatStore`: returns an empty store if the file is missing.
  - `save_store(store: ChatStore, path: Path) -> None`: writes JSON atomically (temp file, then `os.replace`).
  - `@dataclass MergeResult(added: int, edited: int, deleted: int, skipped_deletion_check: bool)`
  - `merge(store: ChatStore, fetched: list[Message], window_start: datetime, now: datetime) -> MergeResult`: changes `store.messages` in place and keeps them sorted by `(date, key)`.

- [ ] **Step 1: Write failing tests**
  - `test_merge_adds_new_messages`: an empty store plus 2 fetched messages gives `added == 2`, sorted by date.
  - `test_merge_records_edit`: stored `k1` with text `"hi"`, fetched `k1` with text `"hello"`. Expect `text == "hello"`, `edits == [{"text": "hi", "noticed": now.isoformat()}]`, `edited == 1`.
  - `test_merge_marks_missing_in_window_deleted`: stored `k1` (inside the window) and `k2` (before `window_start`); only `k3` fetched. Expect `k1.status == "deleted"`, `k1.status_noticed == now`, `k2.status == "active"`, `deleted == 1`.
  - `test_merge_keeps_deleted_text`: the deleted message still has its text, and `len(store.messages)` never decreases.
  - `test_fetched_deleted_flag_marks_deleted`: a fetched message with `status="deleted"` (a Signal tombstone) whose key is already stored marks the stored one as deleted and keeps the stored text.
  - `test_empty_fetch_skips_deletion_check`: the store has 3 messages in the window and `fetched == []`. Expect no status change and `skipped_deletion_check is True`. *(Review Focus 1)*
  - `test_store_roundtrip`: save, then load, gives equal `ChatStore`, including aware datetimes and `edits`.
  - `test_to_local_naive_and_utc`: `to_local(datetime(2026,12,23,23,30, tzinfo=UTC))` equals the same instant in local time, and a naive input keeps its wall-clock time with the local tz attached. *(Review Focus 2)*
- [ ] **Step 2:** Run `python -m pytest tests/test_store.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. Store file: `archive/<platform>/output/<slug>/store.json`, holding `{"version": 1, "platform", "name", "slug", "last_sync", "last_message_id", "messages": [...]}`. Datetimes are ISO strings with offset.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5: Commit** with message `feat(sync): append-only chat store with edit and deletion tracking`.

---

### Task 3: Signal adapter

**Files:**
- Create: `chatsync/signal_source.py`
- Modify: `social-archive.py`:
  - move `detect_media_type`, `SIGNAL_SOURCE_CANDIDATES` and `detect_signal_source` into `chatsync/signal_source.py`;
  - import them back in `social-archive.py`, so behaviour is unchanged.
- Test: `tests/test_signal_source.py`, `tests/fixtures/signal/Alice/data.json` (invented content)

**Interfaces:**
- Consumes: `Message`, `to_local` (Task 2).
- Produces:
  - `run_sigexport_for(chats: list[str], dest: Path, start: Optional[datetime], source: Optional[Path]) -> None`. It runs `[sys.executable, "-m", "sigexport", str(dest), "--chats", ",".join(chats), "--no-html", "--no-stickers"]`, plus `--start <iso>` when given, plus `--source <dir>` (auto-detected when `None`). It raises `SignalExportError` on a non-zero exit.
  - `parse_signal_chat(chat_dir: Path) -> list[Message]`:
    - key `f"sig:{raw['date']}|{sender}|{n}"`, where `n` is the 0-based ordinal among earlier lines with the same `date` and `sender` in file order;
    - text built as in today's `load_signal_export` (quote, body, sticker, reactions);
    - `status="deleted"` when `raw.get("deleted")` is true;
    - `media` built from the first existing attachment.
  - `class SignalExportError(Exception)`

- [ ] **Step 1: Write failing tests**
  - `test_parse_builds_keys_and_text`: the fixture has 3 lines, 2 of them with the same `date` and `sender`. Expect keys ending in `|0` and `|1`, and `"Me"` mapped to sender `"Me"`. *(Review Focus 3)*
  - `test_parse_marks_deleted_flag`: a line with `"deleted": true` gives `status == "deleted"`.
  - `test_parse_dates_are_local_aware`: `"2026-12-23T00:30:00.000000"` parses to an aware local datetime with `.date() == date(2026,12,23)`. *(Review Focus 2)*
  - `test_sigexport_command_line`: monkeypatch `subprocess.run` and assert the exact argv above, with `--start 2026-12-17T10:00:00+01:00` when a start is given.
  - `test_sigexport_failure_raises`: a fake `returncode=1` raises `SignalExportError`. *(Review Focus 1, together with Task 7)*
- [ ] **Step 2:** Run the tests. Expected: FAIL.
- [ ] **Step 3:** Implement, and move the helpers out of `social-archive.py`. `--chats` takes contact names exactly as `sigexport --list-chats` prints them; the folder name in `dest` is the chat name sigexport writes.
- [ ] **Step 4:** Run `python -m pytest -v`. Expected: PASS. Also run `python social-archive.py --help`; it must still work.
- [ ] **Step 5: Commit** with message `feat(sync): signal export adapter with stable message keys`.

---

### Task 4: Markdown writer

**Files:**
- Create: `chatsync/markdown.py`
- Test: `tests/test_markdown.py`

**Interfaces:**
- Consumes: `ChatStore`, `Message` (Task 2).
- Produces:
  - `render_chat(store: ChatStore, title: str, synced_at: datetime, source_dir: Path) -> str`
  - `write_chat(store: ChatStore, title: str, synced_at: datetime, source_dir: Path, out_path: Path) -> None` (atomic write)

Exact format, from the spec:
- Header: `# <title> (<Platform>)`, then `_Last synced: YYYY-MM-DD HH:MM. Messages: <n>. Source: <source_dir>_`.
- One `## YYYY-MM-DD` heading per local day.
- A line per message: `**[HH:MM] <sender>:** <text>`.
- A deleted message: `**[HH:MM] <sender>:** ~~<text>~~ _(deleted at source, noticed YYYY-MM-DD HH:MM)_`
- An edited message: `… <text> _(edited; earlier: "<old text>")_`, with all earlier versions in order, separated by `; `.
- A voice or video message: `🎤 voice note M:SS ([audio](file://<abs path>))`, followed by the line `> Transcript (automatic, Whisper <model>; the audio is the source): "<text>"`. If there is no transcript, use `> Transcript: not available`.
- A photo: `📷 photo ([file](file://<abs path>)): _image description (BLIP): <description>_`
- Other files: `📎 file ([file](file://<abs path>))`
- A text with several lines: the second and later lines are indented by 2 spaces. A line that starts with `#` or `>` is escaped with a backslash, so a message can never create a heading or quote of its own.

`M:SS` comes from the optional `media["duration"]` in seconds; leave it out when missing.

- [ ] **Step 1: Write failing tests**
  - `test_render_day_headings_local_time`: one message at `2026-12-23T23:30Z` with local tz `Europe/Brussels` (`monkeypatch.setenv("TZ", ...)` + `time.tzset()`) appears under `## 2026-12-24` as `[00:30]`. *(Review Focus 2)*
  - `test_render_deleted_and_edited`: the exact lines from the format above.
  - `test_render_voice_with_and_without_transcript`: the exact two variants, with model `large-v3-turbo`.
  - `test_render_escapes_heading_and_multiline`: text `"# not a heading\nsecond"` renders as `\# not a heading` with `  second` on the next line.
  - `test_render_has_no_message_text_changes`: text with `"ehm, ik ik bedoel"` is rendered byte-for-byte.
- [ ] **Step 2:** Run the tests. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5: Commit** with message `feat(sync): verbatim markdown writer per chat`.

---

### Task 5: Telegram adapter and anchored output path

**Files:**
- Create: `chatsync/telegram_source.py`
- Modify: `social-archive.py`:
  - move `get_sender_name` and `download_media_tg` into `chatsync/telegram_source.py` and import them back;
  - anchor the Telegram `output_dir` to the repo root.
- Test: `tests/test_telegram_source.py`

**Interfaces:**
- Consumes: `Message`, `to_local` (Task 2).
- Produces:
  - `async fetch_telegram(client, chat: str, media_dir: Path, since: datetime) -> list[Message]`. It resolves `chat` with `client.get_entity`, then walks `client.iter_messages(entity)` from newest to oldest and stops at the first message older than `since`. Each message becomes a `Message`:
    - key `f"tg:{message.id}"`;
    - sender `"Me"` when `message.out`, else `get_sender_name`;
    - media through `download_media_tg`.
  - `class ChatNotFound(Exception)`: raised when `get_entity` fails.

- [ ] **Step 1: Write failing tests**, with a fake client (async iterator of simple objects carrying `id, date, text, out, sender_id, media=None`):
  - `test_fetch_stops_at_since`: messages at days -1, -5 and -10 with `since` = -7 days. Expect 2 results, and the iterator is not consumed past the first message that is too old.
  - `test_fetch_marks_me_and_keys`: `out=True` gives sender `"Me"` and key `"tg:42"`.
  - `test_unknown_chat_raises`: `get_entity` raising `ValueError` leads to `ChatNotFound`. *(Review Focus 4)*
- [ ] **Step 2:** Run the tests. Expected: FAIL.
- [ ] **Step 3:** Implement, and move the helpers. In `run_telegram`, replace `Path("archive")` with `REPO_ROOT / "archive"`, where `REPO_ROOT = Path(__file__).resolve().parent`.
- [ ] **Step 4:** Run `python -m pytest -v`. Expected: PASS.
- [ ] **Step 5: Commit** with message `feat(sync): telegram fetch adapter, anchor telegram output path`.

---

### Task 6: Whisper large-v3-turbo option and model metadata

**Files:**
- Modify: `common.py` (`TRANSCRIPTION_METHODS`, `add_transcription_arg`, `select_transcription_method`)
- Create: `chatsync/media.py`
- Test: `tests/test_media.py`

**Interfaces:**
- Produces:
  - A new entry `TRANSCRIPTION_METHODS["10"] = {"name": "large-v3-turbo", "type": "local", "speed": "Fast", "quality": "Best"}`, with `"10"` added to the argparse choices and to the local block of the interactive menu.
  - `method_key_for(value: str) -> str`: accepts a key (`"10"`) or a model name (`"large-v3-turbo"`). Raises `ValueError` otherwise.
  - `process_media(messages: list[Message], chat_dir: Path, transcription: str, describe: bool) -> int`. It returns the number of new transcriptions. It:
    - calls `common.transcribe_media` (and `common.describe_images` when `describe`) on dicts that share their `media` dicts with the messages;
    - sets `media["transcription_model"]` to the model name on media that gained a transcription in this call, and to `"unknown"` for transcripts that came from the cache without a model;
    - sets `media["duration"]` from `common.get_audio_duration`.
  - It must not import `common` (which loads Whisper and torch) when no message has voice, video or photo media.

- [ ] **Step 1: Write failing tests**, with `common.transcribe_media` and `common.describe_images` monkeypatched to fakes:
  - `test_method_key_for_name_and_key`: `"large-v3-turbo"` gives `"10"`, `"10"` gives `"10"`, and `"foo"` raises `ValueError`.
  - `test_process_media_sets_model_on_new_only`: one cached transcript and one new one. Expect `transcription_model` to be `"unknown"` and `"large-v3-turbo"`, and a return value of `1`.
  - `test_process_media_text_only_does_not_import_common`: only text messages, and `"common" not in sys.modules` afterwards. Run it in a subprocess, or remove `common` from `sys.modules` first.
- [ ] **Step 2:** Run the tests. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run `python -m pytest -v`. Expected: PASS.
- [ ] **Step 5: Commit** with message `feat: whisper large-v3-turbo option and per-transcript model metadata`.

---

### Task 7: Runner, lock, report and `sync` subcommand

**Files:**
- Create: `chatsync/runner.py`, `chatsync/cli.py`
- Modify: `social-archive.py` (`main()`: if `sys.argv[1:2] == ["sync"]`, call `chatsync.cli.main(sys.argv[2:])` and exit with its code)
- Test: `tests/test_runner.py`

**Interfaces:**
- Consumes: everything above.
- Produces:
  - `@dataclass ChatResult(slug: str, added: int, edited: int, deleted: int, transcribed: int, error: Optional[str])`
  - `run_sync(cfg: SyncConfig, now: datetime, signal_fetch: Callable[[list[ChatConfig], Optional[datetime]], dict[str, list[Message]]], telegram_fetch: Callable[[ChatConfig, datetime], list[Message]]) -> list[ChatResult]`. The fetchers are injected so tests can use fakes. The real implementations in `cli.py` call Task 3 (one `sigexport` run for all Signal chats, into a temp dir; attachments are moved into `archive/signal/output/<slug>/media/`) and Task 5 (one Telethon client per run, using `sessions/<telegram_session>`).
  - `cli.main(argv: list[str]) -> int`:
    - takes `--config`, with env fallback;
    - takes a non-blocking `fcntl.flock` on `archive/.sync.lock`, and if the lock is taken prints `another sync is running` and returns 0;
    - runs the sync, then appends the report to `<output_dir>/../sync-log.md`;
    - calls `notify-send "Chat sync" "<n> chat(s) failed"` when any chat failed (ignored if `notify-send` is missing);
    - returns 1 if any chat failed, else 0.
  - The fetch window per chat:
    - first run (`last_sync is None`): `since = None` for Signal (full export) and `datetime.min` for Telegram;
    - later runs: `since = min(last_sync, now) - timedelta(days=cfg.window_days)`.
    - After a successful merge, call `process_media`, `write_chat` to `<output_dir>/<slug>.md`, set `last_sync = now`, and call `save_store`.

Report format, appended per run:
```
## 2026-12-24 08:00
- alice: +3 messages, 1 edited, 0 deleted, 1 transcribed
- bob: ERROR chat not found: Bob
```

- [ ] **Step 1: Write failing tests** (temp dirs for archive and output; the fake fetchers return `Message` lists):
  - `test_first_run_writes_markdown_and_store`: one signal chat and one telegram chat. Both `<slug>.md` files exist, and `store.json` has `last_sync == now`.
  - `test_failure_in_one_chat_does_not_stop_others`: the telegram fetcher raises `ChatNotFound("Bob")`. The signal chat is still written, its `ChatResult.error is None`, the telegram result has `error == "chat not found: Bob"`, and `cli.main` returns 1. *(Review Focus 4)*
  - `test_signal_export_error_marks_nothing_deleted`: the signal fetcher raises `SignalExportError`. The stored messages are unchanged, the error is recorded, and the Markdown file is not rewritten. *(Review Focus 1)*
  - `test_second_run_uses_window`: after a run at day 0, a run at day 1 calls the telegram fetcher with `since == day0 - 7 days`.
  - `test_lock_held_exits_zero`: hold the lock in the test, then `cli.main([...])` returns 0 and prints `another sync is running`. *(Review Focus 5)*
  - `test_report_appended`: `sync-log.md` contains the lines in the format above.
- [ ] **Step 2:** Run the tests. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run `python -m pytest -v`. Expected: PASS. Also run `python social-archive.py sync --help`; it shows the `--config` option.
- [ ] **Step 5: Commit** with message `feat(sync): unattended sync runner with lock and run report`.

---

### Task 8: systemd user timer and docs

**Files:**
- Create: `systemd/chat-archive-sync.service.in`, `systemd/chat-archive-sync.timer`, `scripts/install-sync-timer.sh`
- Modify: `README.md` (a new "Daily sync" section)

**Interfaces:**
- `install-sync-timer.sh <config-path>`:
  - fills `@REPO@`, `@PYTHON@` (the repo's `venv/bin/python`) and `@CONFIG@` into the service file;
  - copies both units to `~/.config/systemd/user/` and runs `systemctl --user daemon-reload && systemctl --user enable --now chat-archive-sync.timer`;
  - supports `--uninstall`.
- Service: `Type=oneshot`, `WorkingDirectory=@REPO@`, `ExecStart=@PYTHON@ @REPO@/social-archive.py sync --config @CONFIG@`, `Nice=10`.
- Timer: `OnCalendar=hourly`, `OnStartupSec=5min`, `Persistent=true`.

- [ ] **Step 1:** Write the units and the script. Run `systemd-analyze --user verify` on the generated files. Expected: no errors.
- [ ] **Step 2:** In the README section, explain:
  - the config file (an example with invented names) and that it must live outside the repo;
  - how to install the timer;
  - where the log and the run report are;
  - the deletion-capture limit for Signal (word it as in the spec: best effort, Signal Desktop must be running and connected; autostart recommended).
- [ ] **Step 3: Commit** with message `feat(sync): systemd user timer and docs`.

---

### Task 9: Live setup and verification (owner's machine, not committed)

This task touches private data and the owner's private folder. Run it together with the owner. Nothing from it goes into git.

- [ ] **Step 1:** Write ``<private-folder>/sync.toml`` with the owner's chats. Use the exact names from `python -m sigexport --list-chats` and the Telegram chat, with `transcription = "large-v3-turbo"`. Ask the owner to confirm the names.
- [ ] **Step 2:** Run `venv/bin/python social-archive.py sync --config <that file>` by hand. Expected:
  - 4 Markdown files in `chats/`;
  - Signal messages up to today, not only up to September;
  - exit code 0;
  - a report line per chat.

  Check one known voice note in the Markdown against the audio.
- [ ] **Step 3:** Run it a second time. Expected: `+0 messages` for each chat, and the run finishes in well under a minute.
- [ ] **Step 4:** Install the timer with `scripts/install-sync-timer.sh`. Then run `systemctl --user start chat-archive-sync.service` and check `journalctl --user -u chat-archive-sync -n 50`. This shows whether `sigexport` can read the Flatpak Signal DB and the keyring from the user service. If it cannot, stop and report to the owner. Do not store a password in plain text.
- [ ] **Step 5:** Set up the private folder:
  - `CLAUDE.md`, using the owner's claude.ai project memory (the project has no custom instructions; the owner copies the memory text from the project's *Memory → View*), plus the rules from the spec: verbatim quotes with date and time, transcripts labeled as transcripts, insights in `inzichten/`, session notes in `journaal/`;
  - the folders `chats/`, `inzichten/`, `journaal/`, `geheugen/`;
  - `.claude/settings.json` with `"autoMemoryDirectory": "<absolute path of private-folder>/geheugen"`.
- [ ] **Step 6:** Check whether a project-level `cleanupPeriodDays` is honoured for this project alone (Claude Code docs or settings reference). If it is, set `36500` in the project's `.claude/settings.json`. If it only works at user level, **ask the owner** before changing `~/.claude/settings.json`.
- [ ] **Step 7:** Leave Signal Desktop autostart as a recommendation in the final report. Do not change the owner's autostart without asking.
