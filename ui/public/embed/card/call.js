// A small client for Dograh's public call API. Same messages as Dograh's own widget, but steps that
// don't depend on each other run together, and a short drop in the audio doesn't end the call.
const TIMEOUT = { request: 8000, open: 8000, connect: 9000, firstWord: 5000, blip: 8000 };

export class CallError extends Error {
  constructor(kind, detail) { super(detail || kind); this.kind = kind; }
}

async function request(url, options = {}) {
  let res;
  try {
    res = await fetch(url, { ...options, signal: AbortSignal.timeout(TIMEOUT.request) });
  } catch (err) {
    throw new CallError(navigator.onLine === false ? "offline" : "network", String(err));
  }
  if (res.ok) return res.json();
  const detail = String((await res.json().catch(() => ({}))).detail || res.status);
  if (/limit|expired|inactive|invalid embed/i.test(detail) || res.status === 402) throw new CallError("used-up", detail);
  throw new CallError(res.status >= 500 || res.status === 429 ? "network" : "blocked", detail);
}

/**
 * Opening a session reserves one of the card's talks, before any call is made. So one session is kept
 * through cancelled and failed tries until a call starts with it. Dograh returns the talk of a session
 * that is never used after an hour.
 */
export function createSessions(open) {
  const KEEP_MS = 50 * 60 * 1000;
  let held = null, openedAt = 0;
  const drop = () => { held = null; };
  return {
    drop,
    get() {
      if (!held || Date.now() - openedAt > KEEP_MS) {
        const session = held = open();
        openedAt = Date.now();
        session.catch(() => { if (held === session) drop(); });
      }
      return held;
    },
  };
}

/** Dograh's reasons for not starting a call. None of them uses up the session, except the stale ones. */
function refusal(type) {
  if (/^workflow_run_already/.test(type)) return "stale";
  if (type === "concurrency_limit_exceeded") return "busy";
  return type && type !== "quota_check_failed" ? "unavailable" : "network";
}

export const openSession = ({ api, token, context }) => request(`${api}/api/v1/public/embed/init`, {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ token, context_variables: context }),
});

/** How loud each side is right now, 0 to 1. Read from the connection, so it needs no audio permission of its own. */
function meter(pc) {
  let caller = 0, agent = 0, asked = 0;
  return () => {
    const now = performance.now();
    if (now - asked > 90 && pc.connectionState === "connected") {
      asked = now;
      pc.getStats().then((stats) => stats.forEach((s) => {
        if (s.type === "media-source" && s.kind === "audio" && s.audioLevel != null) caller = s.audioLevel;
        if (s.type === "inbound-rtp" && s.kind === "audio" && s.audioLevel != null) agent = s.audioLevel;
      })).catch(() => {});
    }
    return { agent, caller };
  };
}

/**
 * Start a call. Resolves when the agent says its first word, or soon after connecting if it stays quiet:
 * some agents wait before they speak. `on.start` fires when Dograh has started the agent, and
 * `on.end(reason)` once after this resolves. Rejects with "stale" when the session can't be used any more.
 */
export async function startCall({ api, session: opening, stream, audio, on = {}, signal, relayOnly }) {
  const base = `${api}/api/v1`;
  let pc, ws, done = false, live = false, blip = 0, rejectStart;
  const failed = new Promise((_, reject) => { rejectStart = reject; });
  failed.catch(() => {});

  const close = (reason) => {
    if (done) return;
    done = true;
    clearTimeout(blip);
    if (ws) { ws.onclose = ws.onmessage = null; try { ws.close(); } catch {} }
    if (pc) { pc.onconnectionstatechange = pc.onicecandidate = pc.ontrack = null; pc.close(); }
    audio.srcObject = null;
    if (live) on.end?.(reason);
    else rejectStart(reason instanceof CallError ? reason : new CallError(reason));
  };
  signal?.addEventListener("abort", () => close("cancelled"), { once: true });
  const step = (promise) => Promise.race([promise, failed]);
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const within = (ms, promise) => step(Promise.race([promise, wait(ms).then(() => { throw new CallError("slow"); })]));
  if (signal?.aborted) throw new CallError("cancelled");

  try {
    const session = await step(opening);

    // This also tells a dead session from a bad connection, which a refused socket can't.
    const relay = request(`${base}/public/embed/turn-credentials/${session.session_token}`).catch((err) => {
      if (err.kind === "used-up" || err.kind === "blocked") close("stale");
      return null;
    });
    const opened = new Promise((resolve) => {
      ws = new WebSocket(`${base.replace(/^http/, "ws")}/ws/public/signaling/${session.session_token}`);
      let open = false;
      ws.onopen = () => { open = true; resolve(); };
      // Dograh ends the call when this socket closes, so waiting for the audio to stop would only add silence.
      ws.onclose = (e) => {
        if (!open) relay.then(() => close("network"));
        else close(e?.reason === "call ended" ? "ended" : live ? "dropped" : "network");
      };
    });
    const [turn] = await within(TIMEOUT.open, Promise.all([relay, opened]));

    // Relay only means just that: never fall back to a direct connection.
    if (relayOnly && !turn?.uris?.length) throw new CallError("network", "No relay server");
    pc = new RTCPeerConnection({
      iceServers: [
        ...(relayOnly ? [] : [{ urls: ["stun:stun.l.google.com:19302"] }]),
        ...(turn?.uris?.length ? [{ urls: turn.uris, username: turn.username, credential: turn.password }] : []),
      ],
      ...(relayOnly ? { iceTransportPolicy: "relay" } : {}),
    });
    const pcId = "PC-" + [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, "0")).join("");
    const send = (type, payload) => { if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type, payload })); };
    const early = [];
    let answered = false, spoke;
    const firstWord = new Promise((resolve) => { spoke = resolve; });

    ws.onmessage = async ({ data }) => {
      let m;
      try { m = JSON.parse(data); } catch { return; }
      try {
        if (m.type === "answer") {
          on.start?.();
          await pc.setRemoteDescription({ type: "answer", sdp: m.payload.sdp });
          answered = true;
          for (const c of early.splice(0)) await pc.addIceCandidate(c).catch(() => {});
        } else if (m.type === "ice-candidate" && m.payload?.candidate) {
          const { candidate, sdpMid, sdpMLineIndex } = m.payload.candidate;
          const c = { candidate, sdpMid, sdpMLineIndex };
          if (answered) await pc.addIceCandidate(c).catch(() => {}); else early.push(c);
        } else if (m.type === "rtf-bot-started-speaking") {
          spoke(); on.agent?.(true);
        } else if (m.type === "rtf-bot-stopped-speaking") {
          on.agent?.(false);
        } else if (m.type === "rtf-bot-text") {
          on.agentText?.(String(m.payload?.text || ""));
        } else if (m.type === "rtf-user-transcription") {
          on.callerText?.(String(m.payload?.text || ""));
        } else if (m.type === "error") {
          close(refusal(m.payload?.error_type));
        } else if (m.type === "call-ended") {
          close("ended");
        }
      } catch { if (!live) close("network"); }
    };
    pc.ontrack = ({ track, streams }) => {
      if (track.kind !== "audio") return;
      audio.srcObject = streams[0] || new MediaStream([track]);
      audio.play?.().catch(() => on.audioBlocked?.());
    };
    pc.onicecandidate = ({ candidate: c }) => send("ice-candidate", {
      candidate: c ? { candidate: c.candidate, sdpMid: c.sdpMid, sdpMLineIndex: c.sdpMLineIndex } : null, pc_id: pcId,
    });
    const connected = new Promise((resolve) => {
      pc.onconnectionstatechange = () => {
        clearTimeout(blip);
        if (pc.connectionState === "connected") { resolve(); on.blip?.(false); }
        else if (pc.connectionState === "failed") close("dropped");
        else if (pc.connectionState === "disconnected") {
          on.blip?.(true);
          blip = setTimeout(() => close("dropped"), TIMEOUT.blip);
        }
      };
    });
    for (const track of stream.getAudioTracks()) pc.addTrack(track, stream);
    await step(pc.setLocalDescription(await step(pc.createOffer())));
    send("offer", {
      sdp: pc.localDescription.sdp, type: "offer", pc_id: pcId,
      workflow_id: Number(session.config.workflow_id), workflow_run_id: Number(session.workflow_run_id),
    });

    await within(TIMEOUT.connect, connected);
    await step(Promise.race([firstWord, wait(TIMEOUT.firstWord)]));
    live = true;
    return { end: () => close("hangup"), levels: meter(pc) };
  } catch (err) {
    close(err);
    throw err instanceof CallError ? err : new CallError("network", String(err));
  }
}
