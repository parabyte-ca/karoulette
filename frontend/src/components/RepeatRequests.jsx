import { useCallback, useEffect, useState } from "react";
import { api } from "../lib/api";
import { decodeEntities, formatDuration } from "../lib/format";

const FIRST = { queued: "waiting in the queue", playing: "singing now", played: "sung" };

/** Picks refused as repeats, for the host to allow anyway or decline. Renders nothing when none are waiting.
 *  ``ping`` changes whenever the list may have changed (a repeat_requests message, or the queue moving). */
export default function RepeatRequests({ eventId, ping, push, Wrap = "section", className = "card" }) {
  const [list, setList] = useState([]);
  const [busy, setBusy] = useState(null);
  const load = useCallback(() => {
    api(`/api/host/events/${eventId}/repeat-requests`).then(setList).catch(() => {});
  }, [eventId]);
  useEffect(() => { load(); }, [load, ping]);

  const decide = async (r, decision) => {
    setBusy(r.id);
    try {
      await api(`/api/host/events/${eventId}/repeat-requests/${r.id}/${decision}`, { method: "POST" });
      push(decision === "allow" ? `🔁 Added “${decodeEntities(r.title)}” for ${r.name}` : `Declined ${r.name}'s repeat`,
        decision === "allow" ? "success" : "info");
    } catch (e) {
      push(e.message, "error");
    } finally {
      setBusy(null);
      load();
    }
  };

  if (!list.length) return null;
  return (
    <Wrap className={`${className} repeat-requests`} data-testid="repeat-requests">
      <h3>🔁 Repeat requests ({list.length})</h3>
      <ol className="results">
        {list.map((r) => (
          <li key={r.id} className="result">
            <div className="r-text">
              <div className="r-title">{decodeEntities(r.title)}</div>
              <div className="r-meta">
                {r.name}{r.duet_name ? ` & ${r.duet_name}` : ""}
                {r.duration_s ? ` · ${formatDuration(r.duration_s)}` : ""}
                {r.first ? ` · already ${FIRST[r.first.status] || r.first.status} (${r.first.name})` : " · no longer a repeat"}
              </div>
            </div>
            <div className="song-actions row">
              <button className="btn btn-primary" disabled={busy === r.id} onClick={() => decide(r, "allow")}>Allow anyway</button>
              <button className="btn" disabled={busy === r.id} onClick={() => decide(r, "decline")}>Decline</button>
            </div>
          </li>
        ))}
      </ol>
    </Wrap>
  );
}
