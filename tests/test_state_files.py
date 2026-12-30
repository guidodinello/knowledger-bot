import json
from pathlib import Path

import pytest

from knowledger.persistence import CorruptDataError
from knowledger.poller import Channel, PollerState, load_channels
from knowledger.queue import OldQueueSchemaError, Queue, QueueEntry


def test_queue_missing_file_is_empty(tmp_path: Path) -> None:
    queue = Queue(path=tmp_path / "q.json")
    assert queue.peek() == []


def test_queue_rejects_old_array_schema(tmp_path: Path) -> None:
    path = tmp_path / "q.json"
    path.write_text(json.dumps([{"project_id": "p", "video_id": "v"}]))
    queue = Queue(path=path)
    with pytest.raises(OldQueueSchemaError):
        queue.peek()
    assert json.loads(path.read_text()) == [{"project_id": "p", "video_id": "v"}]  # untouched


def test_queue_rejects_corrupt_entry_schema(tmp_path: Path) -> None:
    path = tmp_path / "q.json"
    path.write_text(json.dumps({"version": 2, "entries": [{"project_id": "p"}]}))
    queue = Queue(path=path)
    with pytest.raises(CorruptDataError):
        queue.peek()


def _entry(
    video_id: str,
    *,
    overwrite_doc_uuid: str | None = None,
    transcript: str = "t",
) -> QueueEntry:
    return QueueEntry(
        project_id="p",
        video_id=video_id,
        file_name="f",
        transcript=transcript,
        chat_id=1,
        video_title="T",
        queued_at="now",
        channel_name="C",
        overwrite_doc_uuid=overwrite_doc_uuid,
    )


def test_queue_enqueue_dedups_on_project_and_video(tmp_path: Path) -> None:
    queue = Queue(path=tmp_path / "q.json")
    entry = _entry("v")
    first = queue.enqueue(entry)
    second = queue.enqueue(entry)
    assert first is not None
    assert second is None
    assert len(queue.peek()) == 1


@pytest.mark.parametrize(
    ("waiting", "requested", "kept"),
    [
        pytest.param(None, "old-doc", "old-doc", id="overwrite-replaces-plain"),
        pytest.param("old-doc", "newer-doc", "newer-doc", id="newer-overwrite-replaces-overwrite"),
        # The poller asks for a plain upload at every check with a dead token.
        pytest.param("old-doc", None, "old-doc", id="plain-does-not-cancel-overwrite"),
    ],
)
def test_second_request_for_a_queued_video(
    tmp_path: Path,
    waiting: str | None,
    requested: str | None,
    kept: str,
) -> None:
    queue = Queue(path=tmp_path / "q.json")
    first = queue.enqueue(_entry("v", overwrite_doc_uuid=waiting, transcript="first"))
    assert first is not None

    second = queue.enqueue(_entry("v", overwrite_doc_uuid=requested, transcript="second"))

    [entry] = queue.peek()
    assert entry.overwrite_doc_uuid == kept
    assert entry.transcript == ("second" if kept == requested else "first")
    assert second == (entry if kept == requested else None)


def test_request_that_replaces_one_being_uploaded_is_not_finished_with_it(tmp_path: Path) -> None:
    queue = Queue(path=tmp_path / "q.json")
    queue.enqueue(_entry("v"))
    uploading = queue.claim()
    assert uploading is not None
    queue.enqueue(_entry("v", overwrite_doc_uuid="old-doc"))

    queue.ack(uploading.id)

    assert [e.overwrite_doc_uuid for e in queue.peek()] == ["old-doc"]


def test_queue_entry_missing_channel_name_fails_closed(tmp_path: Path) -> None:
    # channel_name is a required field (no default) so that no upload ever silently
    # goes unrecorded in the weekly recap — a version-2 queue file written before the
    # field existed must be fixed up (see scripts/backfill_channel_name.py) rather than
    # loading with a silently blank value.
    path = tmp_path / "q.json"
    path.write_text(
        json.dumps(
            {
                "version": 2,
                "entries": [
                    {
                        "project_id": "p",
                        "video_id": "v",
                        "file_name": "f",
                        "transcript": "t",
                        "chat_id": 1,
                        "video_title": "T",
                        "queued_at": "now",
                    },
                ],
            },
        ),
    )
    with pytest.raises(CorruptDataError):
        Queue(path=path).peek()


def _saved_entry(video_id: str, entry_id: str | None) -> dict[str, object]:
    """An entry in the queue file. With None, it has no id."""
    entry: dict[str, object] = {
        "project_id": "p",
        "video_id": video_id,
        "file_name": "f",
        "transcript": "t",
        "chat_id": 1,
        "video_title": "T",
        "queued_at": "now",
        "channel_name": "C",
        "state": "pending",
    }
    return entry if entry_id is None else entry | {"id": entry_id}


def test_finishing_an_entry_whose_id_was_missing_or_repeated_keeps_the_others(
    tmp_path: Path,
) -> None:
    path = tmp_path / "q.json"
    entries = [
        _saved_entry("a", "same"),
        _saved_entry("b", "same"),
        _saved_entry("c", None),
        _saved_entry("d", None),
    ]
    path.write_text(json.dumps({"version": 2, "entries": entries}))
    queue = Queue(path=path)

    assert queue.recover_abandoned() == 3  # the first "same" keeps its id
    claimed = queue.claim_by_id("same")
    assert claimed is not None
    queue.ack(claimed.id)

    assert claimed.video_id == "a"
    assert [e.video_id for e in queue.peek()] == ["b", "c", "d"]


def test_the_queue_file_keeps_its_format_through_a_claim(tmp_path: Path) -> None:
    path = tmp_path / "q.json"
    entry = _saved_entry("a", "1") | {"upload_attempts": 0, "overwrite_doc_uuid": None}
    pending = {name: value for name, value in entry.items() if name not in ("id", "state")}
    pending |= {"id": "1", "state": "pending", "claimed_at": None}  # in the order it's saved
    path.write_text(json.dumps({"version": 2, "entries": [pending]}, indent=2))
    before = path.read_bytes()
    queue = Queue(path=path)

    assert queue.claim() is not None
    assert json.loads(path.read_text())["entries"][0]["state"] == "in_flight"
    queue.release("1")

    assert path.read_bytes() == before


def test_recovering_a_normal_queue_leaves_the_file_as_it_was(tmp_path: Path) -> None:
    path = tmp_path / "q.json"
    entries = [_saved_entry("a", "1"), _saved_entry("b", "2")]
    # Not how the bot formats it, so any rewrite would change the bytes.
    path.write_text(json.dumps({"version": 2, "entries": entries}))
    before = path.read_bytes()

    assert Queue(path=path).recover_abandoned() == 0

    assert path.read_bytes() == before


def test_poller_state_missing_file_is_empty(tmp_path: Path) -> None:
    state = PollerState.load(tmp_path / "state.json")
    assert state.seen == set()
    assert state.pending == []


def test_poller_state_corrupt_file_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("not json")
    with pytest.raises(CorruptDataError):
        PollerState.load(path)
    assert path.read_text() == "not json"  # untouched — no baseline reseed side effect


def test_poller_state_malformed_schema_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"seen": ["a"]}))  # missing "pending"
    with pytest.raises(CorruptDataError):
        PollerState.load(path)


def test_poller_state_round_trips_baseline_seeded(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    state = PollerState(path=path, baseline_seeded={"chan-a", "chan-b"})
    state.save()

    loaded = PollerState.load(path)

    assert loaded.baseline_seeded == {"chan-a", "chan-b"}


def test_poller_state_missing_baseline_seeded_key_defaults_empty(tmp_path: Path) -> None:
    """A pre-upgrade state file has no `baseline_seeded` key at all — must load as an
    empty set rather than failing closed, so existing channels get re-seeded once
    (harmlessly) instead of the whole state file being rejected."""
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"seen": ["a"], "pending": []}))

    loaded = PollerState.load(path)

    assert loaded.baseline_seeded == set()


def test_channels_missing_file_is_empty(tmp_path: Path) -> None:
    assert load_channels(tmp_path / "channels.json") == []


def test_channels_corrupt_file_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "channels.json"
    path.write_text("not json")
    with pytest.raises(CorruptDataError):
        load_channels(path)


def test_channels_valid_file_loads(tmp_path: Path) -> None:
    path = tmp_path / "channels.json"
    path.write_text(json.dumps([{"handle": "@x", "name": "X"}]))
    channels = load_channels(path)
    assert channels == [Channel(handle="@x", name="X")]


def test_channels_valid_file_loads_with_project_override(tmp_path: Path) -> None:
    path = tmp_path / "channels.json"
    path.write_text(json.dumps([{"handle": "@x", "name": "X", "project": "Exercise"}]))
    channels = load_channels(path)
    assert channels == [Channel(handle="@x", name="X", project="Exercise")]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
