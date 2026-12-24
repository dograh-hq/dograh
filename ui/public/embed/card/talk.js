import { CallError, createSessions, openSession, startCall } from "./call.js";
import { createCaptions } from "./captions.js";
import { createFace } from "./face.js";

const MAX_TALK_MS = 5 * 60 * 1000;
const $ = (id) => document.getElementById(id);
const app = $("app"), go = $("go"), line = $("line"), audio = $("agent");
// Put in the page by src/app/a/[token]/route.ts. Absent when the card can't be used.
const card = JSON.parse($("card")?.textContent || "null");

const SAY = {
  offline: "You’re offline. Connect to the internet and try again.",
  network: "I couldn’t pick up. Please try again.",
  slow: "I couldn’t pick up. Please try again.",
  busy: "I’m on other calls right now. Please try again in a minute.",
  unavailable: "I can’t take calls right now. Please let the person who shared this card know.",
  dropped: "We got cut off. Tap to call me back.",
  "used-up": "This card has run out. Ask the person who shared it for a new one.",
  blocked: "This card can’t be used here. Ask the person who shared it for a new one.",
  "mic-denied": "I can’t hear you. Allow the microphone for this page, then try again.",
  "mic-missing": "I can’t find a microphone on this device.",
  "mic-busy": "Another app is using your microphone. Close it and try again.",
  "no-support": "This app can’t use the microphone. Open the link in Safari or Chrome.",
};
const LABEL = { idle: "Talk to me", connecting: "Cancel", live: "End", ended: "Talk again", error: "Try again" };
const HELLO = "I’m ready when you are.";
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

let state = "idle", attempt = null, changedAt = -Infinity, speaking = false, callerSpoke = false, agentWords = false, cutIn = false, hintTimer = 0, muted = false;
const face = card && createFace($("face"), card.qr, {
  levels: () => {
    const l = attempt?.call?.levels() || { agent: 0, caller: 0 };
    // Browsers that don't report loudness still get movement while the agent talks.
    const agent = speaking ? Math.max(l.agent * 2.2, .22 + .2 * Math.abs(Math.sin(performance.now() / 170))) : 0;
    return { agent, caller: speaking ? 0 : l.caller * 3 };
  },
});

function show(next, text) {
  if (next !== state) changedAt = performance.now();
  state = next;
  // A screen reader must not talk over the agent.
  line.setAttribute("aria-live", next === "live" ? "off" : "polite");
  app.className = next;
  line.textContent = text;
  go.textContent = LABEL[next];
  clearTimeout(hintTimer); $("hint").textContent = "";
  if (next !== "live") { speaking = false; captions.clear(); }
  if (next !== "live" && next !== "connecting") muted = false;
  if (muted) askToHear();
  face.set(next === "live" ? "live" : next === "connecting" ? "gather" : "rest");
  $("share").hidden = next !== "ended";
}

const captions = createCaptions(line);
const sessions = createSessions(() => openSession({
  api: card.api, token: card.token,
  context: { card_title: card.title, today: new Date().toLocaleDateString("en-CA") },
}));

const askToHear = () => { $("hint").textContent = "Tap anywhere to hear me."; };

function clearHint() {
  clearTimeout(hintTimer);
  if (!muted) $("hint").textContent = "";
}

function hintIfQuiet() {
  clearTimeout(hintTimer);
  if (callerSpoke || muted) return;
  hintTimer = setTimeout(() => { $("hint").textContent = "I’m listening. Say anything."; }, 2500);
}

/** On phones that allow it (Android), the page takes over the whole screen. It needs a recent tap. */
function takeOver() {
  if (matchMedia("(pointer: coarse)").matches && !document.fullscreenElement) {
    document.documentElement.requestFullscreen?.({ navigationUI: "hide" })?.catch(() => {});
  }
}

if (card) show("idle", HELLO);

/** Shows how many talks are left once one has been used. On the last one, offers no more. */
async function refreshTalksLeft() {
  let left = 0, reason = "This card has used all its talks.";
  try {
    const res = await fetch(`${card.api}/api/v1/public/embed/config/${encodeURIComponent(card.token)}`, { cache: "no-store", signal: AbortSignal.timeout(6000) });
    if (res.ok) left = (await res.json()).talks_left;
    else if (res.status === 403) reason = /expired/i.test((await res.json()).detail) ? "This card has expired." : "This card isn’t active any more.";
    else return;
  } catch { return; } // the next talk checks again
  const talks = left ? `${left} ${left === 1 ? "talk" : "talks"} left` : reason;
  $("from").textContent = left && card.from ? `${card.from} · ${talks}` : talks;
  if (!left && (state === "ended" || state === "error")) {
    go.hidden = true; $("share").hidden = true;
    line.textContent = state === "ended" ? "Thanks for talking to me." : "We got cut off.";
  }
}

async function openMic() {
  if (!navigator.mediaDevices?.getUserMedia || !window.RTCPeerConnection) throw new CallError("no-support");
  try {
    return await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  } catch (err) {
    throw new CallError({ NotFoundError: "mic-missing", NotReadableError: "mic-busy" }[err?.name] || "mic-denied");
  }
}

async function talk() {
  const abort = new AbortController();
  const me = attempt = { abort, call: null };
  const mine = () => attempt === me;
  let stream, lock, limit, started = false, heard = false;
  // Browsers let the screen sleep again whenever the page is hidden, so this repeats on return.
  const keepAwake = async () => {
    if (!mine() || document.hidden) return;
    lock = await navigator.wakeLock?.request("screen").catch(() => null);
    if (!mine()) lock?.release().catch(() => {});
  };
  const cleanup = () => {
    clearTimeout(limit);
    document.removeEventListener("visibilitychange", keepAwake);
    stream?.getTracks().forEach((t) => t.stop());
    lock?.release?.().catch(() => {});
    if (mine()) attempt = null;
  };
  callerSpoke = agentWords = false;
  show("connecting", "Allow the microphone so I can hear you.");
  try {
    if (navigator.onLine === false) throw new CallError("offline");
    // The microphone comes first, so a refused prompt never uses up a talk.
    stream = await openMic();
    if (abort.signal.aborted) throw new CallError("cancelled");
    line.textContent = "Getting ready…";
    takeOver();

    const place = () => startCall({
      api: card.api, session: sessions.get(), stream, audio, signal: abort.signal, relayOnly: card.relayOnly,
      on: {
        start: () => { started = true; sessions.drop(); },
        agent: (on) => {
          speaking = on;
          heard = true;
          if (on) cutIn = false;
          else if (cutIn) captions.clear(); // interrupted: the rest was never said
          if (on) clearHint(); else hintIfQuiet();
        },
        agentText: (text) => { agentWords = true; captions.add(text); },
        callerText: () => {
          callerSpoke = true;
          clearHint();
          if (speaking) cutIn = true; else captions.clear();
        },
        blip: (lost) => { if (mine() && state === "live") line.textContent = lost ? "Your connection dropped. Hold on…" : "I’m back. Go on."; },
        audioBlocked: () => { if (mine()) { muted = true; askToHear(); } },
        end: (reason) => {
          cleanup();
          if (reason === "dropped") show("error", SAY.dropped);
          else if (reason === "network" || (reason === "ended" && !heard)) show("error", heard ? SAY.dropped : SAY.network);
          else show("ended", "Thanks for talking to me. Know someone who’d like me? Let them scan this.");
          refreshTalksLeft();
        },
      },
    });
    let retried = false, renewed = false;
    while (!me.call) {
      try {
        me.call = await place();
      } catch (err) {
        // One quiet second try for connection trouble, and one for a session an earlier try used up.
        // Not once the agent has started: that talk is used, and only the visitor should spend another.
        const stale = err.kind === "stale";
        if (stale) sessions.drop();
        const again = stale ? !renewed : !retried && ["network", "slow"].includes(err.kind);
        if (started || !again || abort.signal.aborted) throw err;
        if (stale) renewed = true; else retried = true;
        line.textContent = "Still getting ready…";
        await wait(600);
        if (abort.signal.aborted) throw new CallError("cancelled");
      }
    }
    show("live", agentWords ? line.textContent : "You’re connected. Just talk normally.");
    if (!speaking) hintIfQuiet();
    navigator.vibrate?.(15);
    document.addEventListener("visibilitychange", keepAwake);
    limit = setTimeout(() => me.call.end(), MAX_TALK_MS);
    await keepAwake();
  } catch (err) {
    const current = mine();
    cleanup();
    if (!current || err.kind === "cancelled") return;
    show("error", SAY[err.kind === "dropped" ? "network" : err.kind] || SAY.network);
    go.hidden = err.kind === "used-up" || err.kind === "blocked"; // trying again can't help
  }
}

function hangUp() {
  const now = attempt;
  if (state === "live") { now?.call?.end(); return; }
  attempt = null;
  now?.abort.abort();
  show("idle", HELLO);
}
if (card) {
  go.addEventListener("click", () => {
    // The button changes meaning, so a double tap must not cancel a call or start another.
    if (state !== "live" && performance.now() - changedAt < 800) return;
    if (state === "live" || state === "connecting") hangUp();
    else { takeOver(); talk(); }
  });
  document.addEventListener("click", () => {
    if (muted) audio.play().then(() => { muted = false; clearHint(); }, () => {});
  });
  app.addEventListener("click", (e) => { if (state === "live" && !e.target.closest("button,a")) takeOver(); });
  $("share").addEventListener("click", async () => {
    const link = { title: card.title, text: `Talk to ${card.title}`, url: location.origin + location.pathname };
    try {
      if (navigator.share) return await navigator.share(link);
      await navigator.clipboard.writeText(link.url);
      $("share").textContent = "Link copied";
      setTimeout(() => { $("share").textContent = "Send my link"; }, 2000);
    } catch { /* closed the share sheet */ }
  });
  // A fresh scan on a phone starts by itself. Nothing is used until the visitor allows the microphone.
  const arrived = performance.getEntriesByType("navigation")[0]?.type === "navigate";
  if (arrived && matchMedia("(pointer: coarse)").matches && document.visibilityState === "visible") {
    setTimeout(() => { if (state === "idle") talk(); }, 900);
  }
  // Leaving the page must stop the call, or it keeps using the sharer's minutes.
  window.addEventListener("pagehide", () => { if (attempt) hangUp(); });
}
