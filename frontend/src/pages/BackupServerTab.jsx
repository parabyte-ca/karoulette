import { useCallback, useEffect, useState } from "react";
import { api } from "../lib/api";

function when(unix) {
  if (!unix) return null;
  const d = new Date(unix * 1000);
  return Number.isNaN(d.getTime()) ? null : d.toLocaleString("en-CA", { dateStyle: "medium", timeStyle: "short" });
}

function age(s) {
  if (s == null) return "No copy yet";
  if (s < 90) return `${Math.round(s)} seconds old`;
  if (s < 5400) return `${Math.round(s / 60)} minutes old`;
  return `${Math.round(s / 3600)} hours old`;
}

const PHASES = {
  serving: "Serving guests",
  standby: "Standing by",
  switching: "Switching…",
  starting: "Starting…",
};

/** The two servers (README "Backup server"): which one serves, how fresh the copy is, and switching between them. */
export default function BackupServerTab({ push }) {
  const [s, setS] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setS(await api("/api/host/ha"));
      setError("");
    } catch (e) { setError(e.message); }
  }, []);

  useEffect(() => {
    load();
    const t = setInterval(load, 5000);
    return () => clearInterval(t);
  }, [load]);

  const doSwitch = async (force) => {
    const msg = s.serving
      ? "Move Karoulette to the other server? The TV and phones show \"reconnecting\" for a few seconds, then carry on there with everything up to now."
      : force
        ? "Take over without the other server's say-so? Only do this if it is really down: anything added there since this copy was made is lost. The other server is switched off in Cloudflare and steps down when it comes back."
        : "Move Karoulette to this server? The other server hands over its last changes first.";
    if (!window.confirm(msg)) return;
    setBusy(true);
    try {
      const data = await api("/api/host/ha/switch", { method: "POST", body: { force } });
      setS(data);
      push(data.serving ? "This server is now serving guests." : "The other server is now serving guests.", "success");
    } catch (e) { push(e.message, "error"); load(); } finally { setBusy(false); }
  };

  if (!s) {
    return <section className="card">{error ? <p className="error">{error}</p> : <p className="muted">Loading…</p>}</section>;
  }

  if (!s.enabled) {
    return (
      <section className="card">
        <h2>Backup server</h2>
        <p className="muted">No backup server is set up. With one, a second Karoulette (for example a home server
          behind a VPS) keeps a live copy of the database and takes over by itself if this one goes down, even in the
          middle of an event. You can also move between them from here.</p>
        <p>To set it up, follow "Backup server" in the README: a storage bucket for the copy, the same
          {" "}<code>SECRET_KEY</code> and <code>HOST_PIN</code> on both servers, and the <code>HA_…</code> settings
          in each server's <code>.env</code>.</p>
      </section>
    );
  }

  const p = s.peer || {};
  const cf = s.cloudflare || {};
  const ls = s.litestream || {};
  const switching = s.phase === "switching" || s.phase === "starting";
  const countdown = !s.serving && s.down_for_s != null && s.auto_failover_s > 0
    ? Math.max(0, s.auto_failover_s - s.down_for_s) : null;

  return (
    <section className="card">
      <h2>Backup server</h2>
      <p className="muted">Two servers share this event: one serves guests while the other keeps a live copy and
        stands by. If the serving one goes down, the other takes over by itself once Cloudflare confirms it. Moving
        back is up to you, with the button below.</p>

      <dl className="facts">
        <dt>This server</dt>
        <dd><strong>{s.node}</strong>: {PHASES[s.phase] || s.phase}</dd>
        <dt>Other server</dt>
        <dd>
          {p.reachable
            ? <>{p.node}: {PHASES[p.phase] || p.phase}</>
            : <span className="warning">Can't reach it{p.error ? ` (${p.error})` : ""}</span>}
        </dd>
        <dt>{s.serving ? "Last copy sent" : "This server's copy"}</dt>
        <dd>
          {s.serving ? (ls.running ? "Copying continuously" : <span className="warning">Copying has stopped</span>)
            : age(s.copy_age_s)}
        </dd>
        <dt>Cloudflare</dt>
        <dd>
          {!cf.configured ? "Not set up: switching is by hand only"
            : cf.error ? <span className="warning">{cf.error}</span>
              : <>
                This server {cf.own_enabled ? "receives guests" : "is switched off"}
                {cf.peer_enabled != null && <>; the other server {cf.peer_enabled ? "receives guests" : "is switched off"}</>}
                {cf.peer_healthy === false && <span className="warning"> (Cloudflare can't reach it)</span>}
              </>}
        </dd>
        <dt>Switch number</dt><dd>{s.epoch}</dd>
      </dl>

      {s.decision && !s.serving && (
        <div className="status-box" role="status">
          <strong>{countdown != null && countdown > 0
            ? `The other server has been unreachable for ${s.down_for_s} seconds. Taking over in ${Math.round(countdown)} seconds unless it comes back.`
            : "Automatic takeover"}</strong>
          <p>{s.decision}</p>
        </div>
      )}
      {switching && <p className="warning" role="status">Switching servers… This takes a few seconds.</p>}

      <div className="row wrap">
        {s.serving ? (
          <button className="btn btn-primary btn-xl" disabled={busy || switching || !p.reachable}
            onClick={() => doSwitch(false)}>
            {busy ? "Switching…" : "Switch to the other server"}
          </button>
        ) : (
          <>
            <button className="btn btn-primary btn-xl" disabled={busy || switching}
              onClick={() => doSwitch(false)}>
              {busy ? "Switching…" : "Switch here"}
            </button>
            {!p.reachable && (
              <button className="btn btn-danger" disabled={busy || switching} onClick={() => doSwitch(true)}>
                Take over anyway
              </button>
            )}
          </>
        )}
      </div>
      {s.serving && !p.reachable && (
        <p className="muted small">The other server has to be reachable to hand over to it.</p>
      )}

      {s.history?.length > 0 && (
        <details>
          <summary>History</summary>
          <ul>
            {s.history.map((h) => <li key={`${h.at}-${h.text}`}>{when(h.at)}: {h.text}</li>)}
          </ul>
        </details>
      )}
      {ls.log?.length > 0 && (
        <details>
          <summary>Copy log</summary>
          <pre className="log">{ls.log.join("\n")}</pre>
        </details>
      )}
    </section>
  );
}
