"""Repeat requests: a pick refused as a repeat waits here until the host allows it or declines it."""
from __future__ import annotations

from .. import logic
from .constants import EngineError

MAX_PENDING_PER_SINGER = 3  # a singer can't fill the host's list by trying every song sung tonight


class RepeatsMixin:
    def _ask_host_for_repeat(self, ev: dict, guest: dict, video: dict, duet_guest_id: int | None) -> bool:
        """Save a refused repeat for the host to decide on. False when the singer already has too many waiting."""
        same = self.db.one("SELECT id FROM repeat_requests WHERE event_id = ? AND guest_id = ? AND video_id = ? "
                           "AND status = 'pending'", (ev["id"], guest["id"], video["video_id"]))
        if same:  # asked again: keep one request, moved to the end of the list
            self.db.execute("UPDATE repeat_requests SET created_at = ?, duet_guest_id = ? WHERE id = ?",
                            (self.clock(), duet_guest_id, same["id"]))
        else:
            waiting = self.db.one("SELECT COUNT(*) AS n FROM repeat_requests WHERE event_id = ? AND guest_id = ? "
                                  "AND status = 'pending'", (ev["id"], guest["id"]))["n"]
            if waiting >= MAX_PENDING_PER_SINGER:
                return False
            self.db.insert(
                "INSERT INTO repeat_requests(event_id, guest_id, duet_guest_id, video_id, title, channel, thumbnail, "
                "duration_s, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ev["id"], guest["id"], duet_guest_id, video["video_id"], (video.get("title") or "")[:200],
                 (video.get("channel") or "")[:120], video.get("thumbnail") or "", video.get("duration_s"),
                 self.clock()))
        self._repeats_changed(ev["id"])
        return True

    def _repeats_changed(self, event_id: int) -> None:
        self.emit_screens(event_id, "repeat_requests", {"count": len(self.repeat_requests(event_id))})

    def repeat_requests(self, event_id: int) -> list[dict]:
        """Waiting requests, oldest first. Requests from singers who have left, or for an ended event, drop out."""
        ev = self.get_event(event_id)
        if ev["status"] == "ended":
            return []
        items = self._items(event_id)
        out = []
        for r in self.db.all(
                "SELECT r.*, g.display_name AS name, d.display_name AS duet_name FROM repeat_requests r "
                "JOIN guests g ON g.id = r.guest_id LEFT JOIN guests d ON d.id = r.duet_guest_id "
                "WHERE r.event_id = ? AND r.status = 'pending' AND g.status = 'active' ORDER BY r.created_at, r.id",
                (event_id,)):
            dup = logic.find_duplicate(items, r["video_id"], r["title"])
            first = None
            if dup:
                first = {"name": self._who(dup["guest_id"]), "status": dup["status"]}
            out.append({"id": r["id"], "guest_id": r["guest_id"], "name": r["name"], "duet_name": r["duet_name"],
                        "video_id": r["video_id"], "title": r["title"], "channel": r["channel"],
                        "thumbnail": r["thumbnail"], "duration_s": r["duration_s"], "created_at": r["created_at"],
                        "first": first})
        return out

    def _repeat_request(self, event_id: int, request_id: int) -> dict:
        r = self.db.one("SELECT * FROM repeat_requests WHERE id = ? AND event_id = ?", (request_id, event_id))
        if not r or r["status"] != "pending":
            raise EngineError("That request has already been handled.", 404)
        return r

    def allow_repeat(self, event_id: int, request_id: int) -> dict:
        """Queue the refused pick for its singer, skipping only the no-repeats rule."""
        r = self._repeat_request(event_id, request_id)
        video = {k: r[k] for k in ("video_id", "title", "channel", "thumbnail", "duration_s")}
        try:
            item = self.queue_song(r["guest_id"], video, r["duet_guest_id"], allow_repeat=True)
        except EngineError as exc:  # another limit still applies: say whose pick it was
            raise EngineError(f"Couldn't add it for {self._who(r['guest_id'])}: {exc.message}", exc.status) from exc
        self.db.execute("UPDATE repeat_requests SET status = 'allowed', decided_at = ? WHERE id = ?",
                        (self.clock(), r["id"]))
        song = logic.song_name(r["title"])
        self.log(event_id, "songs", f"The host allowed a repeat of “{song}” for {self._who(r['guest_id'])}",
                 guest_id=r["guest_id"], item_id=item["id"])
        self.notice(event_id, f"🔁 The host allowed your repeat of “{song}”. It's in the queue!", "success",
                    guest_id=r["guest_id"])
        self._repeats_changed(event_id)
        return item

    def decline_repeat(self, event_id: int, request_id: int) -> None:
        r = self._repeat_request(event_id, request_id)
        self.db.execute("UPDATE repeat_requests SET status = 'declined', decided_at = ? WHERE id = ?",
                        (self.clock(), r["id"]))
        song = logic.song_name(r["title"])
        self.log(event_id, "songs", f"The host declined a repeat of “{song}” for {self._who(r['guest_id'])}",
                 guest_id=r["guest_id"])
        self.notice(event_id, f"The host kept “{song}” to once tonight. Pick another!", "info",
                    guest_id=r["guest_id"])
        self._repeats_changed(event_id)
