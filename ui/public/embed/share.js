// Only presentation lives here. The headless website widget owns the call.
(() => {
  const widget = window.DograhWidget;
  const call = document.getElementById("call");
  const mute = document.getElementById("mute");
  const status = document.getElementById("status");
  let timer;
  if (!widget) {
    status.textContent = "Couldn’t load the call. Refresh this page to retry.";
    return;
  }

  function show(state, text) {
    clearInterval(timer);
    const live = state === "connected";
    document.body.classList.toggle("live", live);
    mute.hidden = !live;
    mute.textContent = "Mute";
    mute.setAttribute("aria-pressed", "false");
    call.disabled = false;
    call.textContent = live ? "End call" : state === "connecting" ? "Cancel" : state === "failed" ? "Try again" : "Start call";
    status.textContent = text;
    if (live) {
      const started = Date.now();
      status.innerHTML = 'Connected · <time aria-live="off">00:00</time>';
      const clock = status.querySelector("time");
      timer = setInterval(() => {
        const elapsed = Math.floor((Date.now() - started) / 1000);
        clock.textContent = [Math.floor(elapsed / 60), elapsed % 60].map(n => String(n).padStart(2, "0")).join(":");
      }, 1000);
    }
  }

  widget.onStatusChange((state, title, hint) => {
    if (state === "connected" && !mute.hidden) return;
    if (state === "failed") {
      const message = /microphone|^Too many attempts|^This link is unavailable/i.test(hint) ? hint : "Couldn’t connect. Try again or contact the person who shared this link.";
      show("failed", message);
    } else if (state === "connecting") {
      show(state, widget.getState().stream ? "Connecting…" : "Allow microphone access to talk.");
    } else show(state, title);
  });
  call.onclick = () => {
    if (["connecting", "connected"].includes(widget.getState().connectionStatus)) widget.stop();
    else widget.start();
  };
  mute.onclick = () => {
    const muted = mute.getAttribute("aria-pressed") !== "true";
    for (const track of widget.getState().stream?.getAudioTracks() ?? []) track.enabled = !muted;
    mute.setAttribute("aria-pressed", String(muted));
    mute.textContent = muted ? "Unmute" : "Mute";
  };
  window.addEventListener("pagehide", () => widget.stop());
  widget.init().then(() => {
    if (widget.getState().isInitialized) show("idle", "");
    else status.textContent = "This link is unavailable.";
  });
})();
