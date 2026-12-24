import { startCall, CallError } from "./call.js";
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

let state = "idle", attempt = null, startedAt = 0, speaking = false, callerSpoke = false, agentWords = false, cutIn = false, hintTimer = 0;
const face = card && createFace($("face"), card.qr, {
  levels: () => {
    const l = attempt?.call?.levels() || { agent: 0, caller: 0 };
    // Browsers that don't report loudness still get movement while the agent talks.
    const agent = speaking ? Math.max(l.agent * 2.2, .22 + .2 * Math.abs(Math.sin(performance.now() / 170))) : 0;
    return { agent, caller: speaking ? 0 : l.caller * 3 };
  },
});

function show(next, text) {
  state = next;
  app.className = next;
  line.textContent = text;
  go.textContent = LABEL[next];
  clearTimeout(hintTimer); $("hint").textContent = "";
  if (next !== "live") { speaking = false; captions.clear(); }
  face.set(next === "live" ? "live" : next === "connecting" ? "gather" : "rest");
  $("share").hidden = next !== "ended";
}

const captions = createCaptions(line);

function hintIfQuiet() {
  clearTimeout(hintTimer);
  if (callerSpoke) return;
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
  if (!left && (state === "ended" || state === "error")) { go.hidden = true; $("share").hidden = true; }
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
  let stream, lock, limit;
  const cleanup = () => {
    clearTimeout(limit);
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

    const context = { card_title: card.title, today: new Date().toLocaleDateString("en-CA") };
    const place = () => startCall({
      api: card.api, token: card.token, context, stream, audio, signal: abort.signal, relayOnly: card.relayOnly,
      on: {
        agent: (on) => {
          speaking = on;
          if (on) cutIn = false;
          else if (cutIn) captions.clear(); // interrupted: the rest was never said
          if (on) { clearTimeout(hintTimer); $("hint").textContent = ""; } else hintIfQuiet();
        },
        agentText: (text) => { agentWords = true; captions.add(text); },
        callerText: () => {
          callerSpoke = true;
          clearTimeout(hintTimer); $("hint").textContent = "";
          if (speaking) cutIn = true; else captions.clear();
        },
        blip: (lost) => { if (mine() && state === "live") line.textContent = lost ? "Your connection dropped. Hold on…" : "I’m back. Go on."; },
        audioBlocked: () => { if (mine()) $("hint").textContent = "Tap anywhere to hear me."; document.addEventListener("click", () => audio.play().catch(() => {}), { once: true }); },
        end: (reason) => {
          cleanup();
          if (reason === "dropped") show("error", SAY.dropped);
          else show("ended", "Thanks for talking to me. Know someone who’d like me? Let them scan this.");
          refreshTalksLeft();
        },
      },
    });
    try {
      me.call = await place();
    } catch (err) {
      // One quiet second try for connection trouble. A used-up or cancelled card is final.
      if (!["network", "slow", "dropped"].includes(err.kind) || abort.signal.aborted) throw err;
      line.textContent = "Still getting ready…";
      await wait(600);
      if (abort.signal.aborted) throw new CallError("cancelled");
      me.call = await place();
    }
    show("live", agentWords ? line.textContent : "You’re connected. Just talk normally.");
    speaking = true;
    navigator.vibrate?.(15);
    limit = setTimeout(() => me.call.end(), MAX_TALK_MS);
    lock = await navigator.wakeLock?.request("screen").catch(() => null);
    if (!mine()) lock?.release().catch(() => {});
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
    if (state !== "live" && state !== "connecting") { startedAt = performance.now(); takeOver(); talk(); }
    else if (performance.now() - startedAt > 800) hangUp(); // a double tap must not cancel the call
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
    setTimeout(() => { if (state === "idle") { startedAt = performance.now(); talk(); } }, 900);
  }
  // Leaving the page must stop the call, or it keeps using the sharer's minutes.
  window.addEventListener("pagehide", () => { attempt?.call?.end(); attempt?.abort.abort(); });
}
