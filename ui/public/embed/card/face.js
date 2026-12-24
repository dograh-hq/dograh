// The agent's face. At rest it is the card's own QR code; on a call the same squares become a disc that
// ripples outwards when the agent speaks and inwards when the caller does.
const GOLDEN = Math.PI * (3 - Math.sqrt(5)), TRAIL = 64;
const clamp = (v) => Math.min(1, Math.max(0, v));
const ease = (v) => v * v * (3 - 2 * v);
const mix = (a, b, t) => a + (b - a) * t;

export function createFace(canvas, rows, { levels }) {
  const g = canvas.getContext("2d");
  const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const n = rows.length, dots = [];
  rows.forEach((row, y) => [...row].forEach((c, x) => { if (c === "1") dots.push({ x: x + .5 - n / 2, y: y + .5 - n / 2 }); }));

  // Give every square a seat in the disc near where it already sits, so it drifts rather than teleports.
  const seats = dots.map((_, i) => ({ r: Math.sqrt((i + .5) / dots.length), a: i * GOLDEN }));
  dots.sort((p, q) => Math.hypot(p.x, p.y) - Math.hypot(q.x, q.y));
  for (let i = 0; i < dots.length; i += 30) {
    const turn = (v) => Math.atan2(Math.sin(v), Math.cos(v));
    const band = seats.slice(i, i + 30).sort((p, q) => turn(p.a) - turn(q.a));
    dots.slice(i, i + 30).sort((p, q) => Math.atan2(p.y, p.x) - Math.atan2(q.y, q.x)).forEach((d, k) => {
      Object.assign(d, band[k], { late: .75 * (1 - band[k].r) + .25 * Math.abs(Math.sin(i * 7 + k * 13)) });
    });
  }

  let w = 0, h = 0, form = 0, goal = 0, since = 0, spin = 0, mode = "rest", last = 0, frame = 0;
  const agent = new Float32Array(TRAIL), caller = new Float32Array(TRAIL);
  const resize = () => {
    const dpr = Math.min(devicePixelRatio || 1, 2);
    w = canvas.clientWidth; h = canvas.clientHeight;
    canvas.width = w * dpr; canvas.height = h * dpr;
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    wake();
  };

  function draw(now) {
    frame = 0;
    const dt = Math.min(.05, (now - last) / 1000 || .016);
    last = now;
    // While connecting it gathers but never quite finishes: only the agent's first word completes it.
    goal = mode === "rest" ? 0 : mode === "live" ? 1 : .86 * (1 - Math.exp(-(now - since) / 1900));
    form = calm ? (mode === "rest" ? 0 : 1) : mix(form, goal, 1 - Math.exp(-dt * (mode === "gather" ? 5 : 3.6)));
    if (Math.abs(form - goal) < .002) form = goal;
    const heard = mode === "live" ? levels() : { agent: 0, caller: 0 };
    agent.copyWithin(1, 0); caller.copyWithin(1, 0);
    agent[0] = mix(agent[1], clamp(heard.agent), heard.agent > agent[1] ? .5 : .16);
    caller[0] = mix(caller[1], clamp(heard.caller), heard.caller > caller[1] ? .5 : .16);
    if (!calm) spin += dt * (mode === "gather" ? .55 : .07);

    // Scanners need four light squares on every side of the code.
    const tile = Math.min(w * .7, h * .7, 320), cell = tile / (n + 8), R = Math.min(w * .36, h * .4, 170);
    g.clearRect(0, 0, w, h);
    g.save();
    g.translate(w / 2, h / 2);
    const paper = 1 - clamp(form / .22);
    if (paper > 0) {
      g.globalAlpha = paper; g.fillStyle = "#fff";
      g.beginPath();
      if (g.roundRect) g.roundRect(-tile / 2, -tile / 2, tile, tile, 22);
      else g.rect(-tile / 2, -tile / 2, tile, tile);
      g.fill();
      g.globalAlpha = 1;
    }
    const ink = Math.round(mix(255, 17, paper)); // dark on paper, white on the card's colour
    g.fillStyle = `rgb(${ink},${ink},${ink})`;
    for (const d of dots) {
      const t = ease(clamp(form * 1.75 - d.late * .75));
      const out = agent[Math.min(TRAIL - 1, Math.round(d.r * 34))];
      const inn = caller[Math.min(TRAIL - 1, Math.round((1 - d.r) * 34))];
      const breath = calm ? 0 : .018 * Math.sin(now / 900 + d.r * 4);
      const lift = calm ? 0 : d.r * out * .3 - (1 - d.r * .4) * inn * .12;
      const a = d.a + spin, r = R * (d.r * (1 + breath) + lift);
      const arc = calm ? 0 : Math.sin(t * Math.PI) * cell * 2.4;
      const x = mix(d.x * cell, Math.cos(a) * r, t) - Math.sin(a) * arc;
      const y = mix(d.y * cell, Math.sin(a) * r, t) + Math.cos(a) * arc;
      if (t === 0) { g.fillRect(x - cell / 2, y - cell / 2, cell + .25, cell + .25); continue; }
      const s = mix(cell, cell * (.62 + .2 * d.r) * (1 + out * 1.1 + inn * .7), t);
      g.beginPath();
      if (t > .6 || !g.roundRect) g.arc(x, y, s / 2, 0, 7); else g.roundRect(x - s / 2, y - s / 2, s, s, s * .5 * t / .6);
      g.fill();
    }
    g.restore();
    if (mode !== "rest" || form > 0) wake();
  }
  const wake = () => { if (!frame) frame = requestAnimationFrame(draw); };
  new ResizeObserver(resize).observe(canvas);
  return {
    set(next) {
      if (next === mode) return;
      if (next === "gather") since = performance.now();
      if (next === "rest") { agent.fill(0); caller.fill(0); }
      mode = next; last = performance.now(); wake();
    },
  };
}
