"""The host's override of the no-repeats rule: refused repeats wait for the host to allow or decline."""
import pytest

from app.engine import EngineError
from app.engine.repeats import MAX_PENDING_PER_SINGER
from tests.conftest import add, singer_order, video


def refused(engine, guest, n):
    with pytest.raises(EngineError) as err:
        add(engine, guest, n)
    assert err.value.status == 409
    return err.value


def test_refused_repeat_waits_for_the_host_then_queues_normally(engine, make_event):
    eid, (a, b, c) = make_event()
    for p in (a, b, c):
        add(engine, p, 900 + p["id"])
    add(engine, a, 42)  # Alex's round-2 song
    engine.drain()
    err = refused(engine, b, 42)
    assert err.keep_messages and "host can still allow it" in err.message
    pings = [m for m in engine.drain() if m.get("screens_only")]
    assert pings and pings[-1]["message"] == {"type": "repeat_requests", "data": {"count": 1}}

    [req] = engine.repeat_requests(eid)
    assert req["name"] == "Blake" and req["first"] == {"name": "Alex", "status": "queued"}
    item = engine.allow_repeat(eid, req["id"])
    assert item["guest_id"] == b["id"] and item["round_no"] == 2  # the normal rules place it
    assert singer_order(engine, eid)[3:] == ["Alex", "Blake"]
    assert engine.repeat_requests(eid) == []
    notes = [m for m in engine.drain() if m["message"]["type"] == "notice" and m["guest_id"] == b["id"]]
    assert notes and "allowed" in notes[0]["message"]["data"]["text"]
    with pytest.raises(EngineError):
        engine.allow_repeat(eid, req["id"])  # already handled


def test_decline_and_one_request_per_song(engine, make_event):
    eid, (a, b) = make_event(names=("Alex", "Blake"))
    add(engine, a, 7)
    refused(engine, b, 7)
    refused(engine, b, 7)  # asking twice keeps one request
    [req] = engine.repeat_requests(eid)
    engine.decline_repeat(eid, req["id"])
    assert engine.repeat_requests(eid) == []
    assert not any(q["video_id"] == video(7)["video_id"] and q["guest_id"] == b["id"]
                   for q in engine.snapshot(eid)["queue"])


def test_other_limits_still_apply_when_allowed(engine, make_event):
    eid, (a, b) = make_event(names=("Alex", "Blake"), max_songs_per_singer=1)
    add(engine, a, 7)
    add(engine, b, 8)
    refused(engine, b, 7)  # refused as a repeat before the song limit is checked
    [req] = engine.repeat_requests(eid)
    with pytest.raises(EngineError) as err:
        engine.allow_repeat(eid, req["id"])
    assert err.value.message.startswith("Couldn't add it for Blake:")
    assert len(engine.repeat_requests(eid)) == 1  # still waiting; allow it once Blake's song has played


def test_requests_drop_out_when_the_singer_leaves_or_the_event_ends(engine, make_event):
    eid, (a, b, c) = make_event()
    add(engine, a, 7)
    refused(engine, b, 7)
    refused(engine, c, 7)
    engine.leave(b["id"])
    assert [r["name"] for r in engine.repeat_requests(eid)] == ["Casey"]
    engine.end_event(eid)
    assert engine.repeat_requests(eid) == []


def test_pending_requests_are_capped_per_singer(engine, make_event):
    eid, (a, b) = make_event(names=("Alex", "Blake"))
    songs = range(50, 51 + MAX_PENDING_PER_SINGER)
    for n in songs:
        add(engine, a, n)
    for n in songs:
        err = refused(engine, b, n)
    assert not err.keep_messages and err.message.endswith("Pick another!")
    assert len(engine.repeat_requests(eid)) == MAX_PENDING_PER_SINGER


def test_no_requests_when_repeats_are_allowed_anyway(engine, make_event):
    eid, (a, b) = make_event(names=("Alex", "Blake"), prevent_duplicates=False)
    add(engine, a, 7)
    add(engine, b, 7)
    assert engine.repeat_requests(eid) == []
