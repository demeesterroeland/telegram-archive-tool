from datetime import datetime, timedelta, timezone

from chatsync.store import (ChatStore, Message, load_store, merge, save_store,
                            to_local)

NOW = to_local(datetime(2026, 12, 24, 12, 0))
WINDOW = NOW - timedelta(days=7)


def msg(key, days_ago=1, text="hi", **kwargs):
    return Message(key, NOW - timedelta(days=days_ago), "Alice", text, **kwargs)


def store(*messages):
    return ChatStore("signal", "Alice", "alice", None, None, list(messages))


def test_merge_adds_new_messages():
    s = store()
    result = merge(s, [msg("k2", 1), msg("k1", 2)], WINDOW, NOW)
    assert result.added == 2
    assert [m.key for m in s.messages] == ["k1", "k2"]


def test_merge_records_edit():
    s = store(msg("k1", text="hi"))
    result = merge(s, [msg("k1", text="hello")], WINDOW, NOW)
    assert s.messages[0].text == "hello"
    assert s.messages[0].edits == [{"text": "hi", "noticed": NOW.isoformat()}]
    assert result.edited == 1


def test_merge_keeps_edits_oldest_first_and_counts_no_repeat():
    s = store(msg("k1", text="a"))
    merge(s, [msg("k1", text="b")], WINDOW, NOW)
    merge(s, [msg("k1", text="c")], WINDOW, NOW)
    result = merge(s, [msg("k1", text="c")], WINDOW, NOW)
    assert [e["text"] for e in s.messages[0].edits] == ["a", "b"]
    assert result.edited == 0


def test_merge_marks_missing_in_window_deleted():
    s = store(msg("k1", 2), msg("k2", 30))
    result = merge(s, [msg("k3", 1)], WINDOW, NOW)
    by_key = {m.key: m for m in s.messages}
    assert by_key["k1"].status == "deleted"
    assert by_key["k1"].status_noticed == NOW
    assert by_key["k2"].status == "active"
    assert result.deleted == 1


def test_merge_keeps_deleted_text():
    s = store(msg("k1", text="secret"))
    merge(s, [msg("k3")], WINDOW, NOW)
    assert len(s.messages) == 2
    assert {m.key: m.text for m in s.messages}["k1"] == "secret"


def test_merge_does_not_redate_or_recount_deletion():
    s = store(msg("k1"))
    merge(s, [msg("k2")], WINDOW, NOW)
    result = merge(s, [msg("k2")], WINDOW, NOW + timedelta(hours=1))
    assert result.deleted == 0
    assert s.messages[0].status_noticed == NOW


def test_fetched_deleted_flag_marks_deleted():
    s = store(msg("k1", text="hi"))
    result = merge(s, [msg("k1", text="", status="deleted")], WINDOW, NOW)
    assert result.deleted == 1
    assert result.edited == 0
    assert s.messages[0].status == "deleted"
    assert s.messages[0].status_noticed == NOW
    assert s.messages[0].text == "hi"
    assert s.messages[0].edits == []


def test_fetched_deleted_unknown_key_is_added_as_deleted():
    s = store()
    result = merge(s, [msg("k1", text="", status="deleted")], WINDOW, NOW)
    assert result.added == 1
    assert s.messages[0].status == "deleted"
    assert s.messages[0].status_noticed == NOW


def test_empty_fetch_skips_deletion_check():
    s = store(msg("k1"), msg("k2"), msg("k3"))
    result = merge(s, [], WINDOW, NOW)
    assert [m.status for m in s.messages] == ["active"] * 3
    assert result.skipped_deletion_check is True
    assert result.deleted == 0


def test_merge_keeps_stored_media_fields():
    media = {"type": "audio", "path": "media/a.ogg", "filename": "a.ogg"}
    s = store(msg("k1", media={**media, "transcription": "words"}))
    merge(s, [msg("k1", media=dict(media))], WINDOW, NOW)
    assert s.messages[0].media == {**media, "transcription": "words"}


def test_store_roundtrip(tmp_path):
    path = tmp_path / "out" / "store.json"
    original = ChatStore("signal", "Alice", "alice", NOW, 42, [
        msg("k1", media={"type": "audio", "path": "p", "filename": "f"},
            edits=[{"text": "old", "noticed": NOW.isoformat()}]),
        msg("k2", status="deleted", status_noticed=NOW, text="café"),
    ])
    save_store(original, path)
    loaded = load_store(path, "signal", "Alice", "alice")
    assert loaded == original
    assert loaded.messages[0].date.tzinfo is not None
    assert [p.name for p in path.parent.iterdir()] == ["store.json"]


def test_load_missing_store_is_empty(tmp_path):
    loaded = load_store(tmp_path / "store.json", "signal", "Alice", "alice")
    assert loaded == ChatStore("signal", "Alice", "alice", None, None, [])


def test_to_local_naive_and_utc():
    utc = datetime(2026, 12, 23, 23, 30, tzinfo=timezone.utc)
    converted = to_local(utc)
    assert converted == utc
    assert converted.utcoffset() == utc.astimezone().utcoffset()

    naive = datetime(2026, 12, 23, 23, 30)
    local = to_local(naive)
    assert local.tzinfo is not None
    assert local.replace(tzinfo=None) == naive


def test_merge_reverts_deleted_message_that_is_fetched_again():
    s = store(msg("k1", status="deleted", status_noticed=NOW))
    result = merge(s, [msg("k1")], WINDOW, NOW + timedelta(hours=1))
    assert s.messages[0].status == "active"
    assert s.messages[0].status_noticed is None
    assert (result.added, result.edited, result.deleted) == (0, 0, 0)


FAILED = "look\n[media download failed]"
PHOTO = {"type": "photo", "path": "p/a.jpg", "filename": "a.jpg"}


def test_merge_keeps_text_when_only_a_download_note_appears():
    s = store(msg("k1", text="look", media=dict(PHOTO)))
    result = merge(s, [msg("k1", text=FAILED)], WINDOW, NOW)
    assert (s.messages[0].text, s.messages[0].edits, result.edited) == ("look", [], 0)
    assert s.messages[0].media == PHOTO


def test_merge_drops_download_note_once_the_media_arrives():
    s = store(msg("k1", text=FAILED))
    result = merge(s, [msg("k1", text="look", media=dict(PHOTO))], WINDOW, NOW)
    assert (s.messages[0].text, s.messages[0].edits, result.edited) == ("look", [], 0)
    assert s.messages[0].media == PHOTO


def test_merge_records_a_real_edit_next_to_a_note():
    s = store(msg("k1", text=FAILED))
    result = merge(s, [msg("k1", text="see\n[media download failed]")], WINDOW, NOW)
    assert s.messages[0].text == "see\n[media download failed]"
    assert [e["text"] for e in s.messages[0].edits] == [FAILED]
    assert result.edited == 1


OLD_VOICE = {"type": "voice", "path": "p/a.ogg", "filename": "a.ogg",
             "transcription": "old words", "transcription_model": "small",
             "duration": 3.0, "description": "d"}
NEW_VOICE = {"type": "voice", "path": "p/b.ogg", "filename": "b.ogg"}


def test_merge_replaced_media_starts_clean_and_keeps_the_earlier_one():
    s = store(msg("k1", media=dict(OLD_VOICE)))
    result = merge(s, [msg("k1", media=dict(NEW_VOICE))], WINDOW, NOW)

    message = s.messages[0]
    assert message.media == NEW_VOICE
    assert message.edits == [{"text": "hi", "noticed": NOW.isoformat(),
                              "media": OLD_VOICE}]
    assert result.edited == 1


def test_merge_replaced_media_and_text_is_one_edit(tmp_path):
    s = store(msg("k1", text="a", media=dict(OLD_VOICE)))
    result = merge(s, [msg("k1", text="b", media=dict(NEW_VOICE))], WINDOW, NOW)

    assert [(e["text"], e["media"]) for e in s.messages[0].edits] == [
        ("a", OLD_VOICE)]
    assert result.edited == 1
    save_store(s, tmp_path / "store.json")
    assert load_store(tmp_path / "store.json", "signal", "Alice", "alice") == s


def sent(key, at, text="hi", **kwargs):
    return Message(key, at, "Me", text, **kwargs)


def test_merge_drops_a_copy_that_came_back_under_another_key():
    # Relinking Signal Desktop re-dates sent messages by about a second.
    at = NOW - timedelta(days=1)
    s = store(sent("old", at, edits=[{"text": "h", "noticed": "x"}]))
    result = merge(s, [sent("new", at + timedelta(seconds=1.2))], WINDOW, NOW)
    assert [(m.key, m.status) for m in s.messages] == [("new", "active")]
    assert s.messages[0].edits == [{"text": "h", "noticed": "x"}]
    assert (result.added, result.deleted) == (0, 0)


def test_merge_cleans_up_a_copy_marked_deleted_earlier():
    at = NOW - timedelta(days=1)
    s = store(sent("old", at, status="deleted", status_noticed=WINDOW),
              sent("new", at + timedelta(seconds=1)))
    result = merge(s, [sent("new", at + timedelta(seconds=1))], WINDOW, NOW)
    assert [m.key for m in s.messages] == ["new"]
    assert (result.added, result.deleted) == (0, 0)


def test_merge_keeps_the_transcript_of_a_rekeyed_voice_note():
    at = NOW - timedelta(days=1)
    s = store(sent("old", at, text="", media={"filename": "a.ogg",
                                              "transcript": "hallo"}))
    merge(s, [sent("new", at + timedelta(seconds=1), text="",
                   media={"filename": "b.ogg"})], WINDOW, NOW)
    assert [m.key for m in s.messages] == ["new"]
    assert s.messages[0].media == {"filename": "b.ogg", "transcript": "hallo"}


def test_merge_keeps_a_real_deletion_next_to_other_messages():
    at = NOW - timedelta(days=1)
    other_text = sent("new", at + timedelta(seconds=1), text="other")
    later = sent("later", at + timedelta(seconds=30))
    s = store(sent("old", at), later)
    result = merge(s, [other_text, sent("later", later.date)], WINDOW, NOW)
    assert {m.key: m.status for m in s.messages} == {
        "old": "deleted", "new": "active", "later": "active"}
    assert result.deleted == 1


def test_merge_keeps_an_empty_tombstone():
    at = NOW - timedelta(days=1)
    s = store(sent("old", at, text="", status="deleted", status_noticed=WINDOW),
              sent("new", at + timedelta(seconds=1), text=""))
    merge(s, [sent("new", at + timedelta(seconds=1), text="")], WINDOW, NOW)
    assert [m.key for m in s.messages] == ["old", "new"]


def test_merge_pairs_each_twin_with_one_old_copy():
    at = NOW - timedelta(days=1)
    s = store(sent("old1", at), sent("old2", at + timedelta(seconds=2)))
    merge(s, [sent("new1", at + timedelta(seconds=1))], WINDOW, NOW)
    assert {m.key: m.status for m in s.messages} == {
        "old2": "deleted", "new1": "active"}


def test_merge_matches_a_twin_that_got_a_reaction_since():
    at = NOW - timedelta(days=1)
    s = store(sent("old", at, text="see you"))
    merge(s, [sent("new", at + timedelta(seconds=1),
                   text="see you\n(Alice: \U0001F44D)")], WINDOW, NOW)
    assert [m.key for m in s.messages] == ["new"]
