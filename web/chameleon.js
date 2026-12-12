"use strict";
/*
 * Chameleon Protocol demo — a labelled simulation.
 *
 * This mirrors the real protocol's policy rules in miniature: an observer
 * measures mean size / rate / estimated compressibility / idle time over a
 * sliding window, a deterministic policy recommends a form, and morphing is
 * two-phase (morph-propose -> morph-accept) at a message boundary with the
 * epoch incrementing and sequence numbers continuous. Timers are scaled
 * down so a full scenario fits in about a minute; byte counts use the same
 * overhead model as SPEC.md. No network traffic leaves the browser.
 */

var FORMS = {
  text: {
    name: "TEXT",
    desc: "HTTP-like headers a human can read off the wire. Highest overhead, best debuggability.",
    sample: "MSG {seq} {len}\r\nKind: data\r\nEpoch: {epoch}\r\n\r\n…payload…\r\n"
  },
  binary: {
    name: "BINARY",
    desc: "Compact length-prefixed binary frames. Low per-message overhead for chatty traffic.",
    sample: "[tag|kind|epoch u32|seq u32|len u32|payload]  (14-byte header)"
  },
  compressed: {
    name: "COMPRESSED",
    desc: "Binary frame with a zlib-compressed payload. Wins on bulk compressible data, loses on small payloads.",
    sample: "[tag|kind|epoch u32|seq u32|clen u32|olen u32|zlib stream]"
  },
  batched: {
    name: "BATCHED",
    desc: "Several small messages coalesced into one compressed frame. Saves bytes, adds bounded flush latency.",
    sample: "[tag|kind=batch|epoch u32|first seq u32|clen u32|count u16|zlib(inner records)]"
  }
};

/* Policy thresholds — same heuristics as SPEC.md section 8, timers scaled. */
var POLICY = {
  minDwellS: 1.2,       /* real: 2.0s */
  cooldownS: 0.8,       /* real: 1.0s */
  idleTimeoutS: 2.5,    /* real: 5.0s */
  bulkMinBytes: 1024,
  batchMinRate: 20,
  compressMaxRatio: 0.7,
  batchFlushS: 0.3,     /* bounded flush latency while BATCHED */
  windowSize: 64
};

/* Traffic phases of the scenario. ratio = estimated zlib ratio of payloads. */
var PHASES = {
  chatty: { label: "chatty small messages", durationS: 9,  ratePerS: 6,   payloadBytes: 24,   ratio: 0.95, next: "bulk" },
  bulk:   { label: "bulk compressible transfer", durationS: 10, ratePerS: 1.4, payloadBytes: 4096, ratio: 0.18, next: "rapid" },
  rapid:  { label: "rapid small messages", durationS: 9,  ratePerS: 40,  payloadBytes: 18,   ratio: 0.9,  next: "idle" },
  idle:   { label: "idle — no traffic", durationS: 7,  ratePerS: 0,   payloadBytes: 0,    ratio: 1,    next: "chatty" }
};

/* ---- overhead model (mirrors SPEC.md wire layouts) ---- */
function textBytes(seq, epoch, payloadLen, kind) {
  var head = "MSG " + seq + " " + payloadLen + "\r\nKind: " + kind +
             "\r\nEpoch: " + epoch + "\r\n\r\n";
  return head.length + payloadLen + 2; /* trailing CRLF */
}
function binaryBytes(payloadLen) { return 14 + payloadLen; }
function compressedBytes(payloadLen, ratio) {
  return 18 + Math.max(8, Math.round(payloadLen * ratio));
}
function encodedBytes(form, seq, epoch, payloadLen, ratio, kind) {
  if (form === "text") return textBytes(seq, epoch, payloadLen, kind || "data");
  if (form === "binary") return binaryBytes(payloadLen);
  if (form === "compressed") return compressedBytes(payloadLen, ratio);
  /* batched single message == batch of one */
  return 20 + Math.max(8, Math.round((9 + payloadLen) * ratio));
}
function batchFrameBytes(queue, ratio) {
  var inner = 0;
  for (var i = 0; i < queue.length; i++) inner += 9 + queue[i];
  return 20 + Math.max(8, Math.round(inner * ratio));
}

/* ---- observer: sliding window over sent payloads ---- */
function Observer(windowSize) {
  this.windowSize = windowSize;
  this.records = []; /* {at, size, ratio} */
  this.lastAt = null;
}
Observer.prototype.record = function (size, ratio, now) {
  this.records.push({ at: now, size: size, ratio: ratio });
  if (this.records.length > this.windowSize) this.records.shift();
  this.lastAt = now;
};
Observer.prototype.stats = function (now) {
  var n = this.records.length;
  var idle = this.lastAt === null ? 0 : now - this.lastAt;
  if (n === 0) {
    return { messages: 0, meanSize: 0, ratePerS: 0, ratio: 1, idleS: idle };
  }
  var total = 0, weightedRatio = 0;
  for (var i = 0; i < n; i++) {
    total += this.records[i].size;
    weightedRatio += this.records[i].size * this.records[i].ratio;
  }
  /* Rate from inter-arrival times, so the first message of a phase does
     not look like an infinite burst. */
  var span = this.records[n - 1].at - this.records[0].at;
  return {
    messages: n,
    meanSize: total / n,
    ratePerS: n > 1 && span > 0 ? (n - 1) / span : 0,
    ratio: total > 0 ? weightedRatio / total : 1,
    idleS: idle
  };
};

/* ---- policy: deterministic recommendation, hysteresis included ---- */
function recommend(current, stats, now, lastMorphAt) {
  /* Idle downgrade to TEXT, exempt from cooldown (SPEC 7.4 / 8 rule 1). */
  if (stats.idleS >= POLICY.idleTimeoutS && current !== "text") return "text";
  /* Wait for a few samples before judging a new traffic shape. */
  if (stats.messages < 4) return null;
  /* Hysteresis: minimum dwell + cooldown, so oscillating load cannot flap. */
  if (now - lastMorphAt < Math.max(POLICY.minDwellS, POLICY.cooldownS)) return null;
  var target;
  if (stats.meanSize >= POLICY.bulkMinBytes && stats.ratio <= POLICY.compressMaxRatio) {
    target = "compressed";            /* bulk + compressible */
  } else if (stats.ratePerS >= POLICY.batchMinRate && stats.meanSize < POLICY.bulkMinBytes) {
    target = "batched";               /* many small rapid */
  } else {
    target = "binary";                /* small chatty */
  }
  return target === current ? null : target;
}

function reasonFor(form) {
  if (form === "binary") return "chatty";
  if (form === "compressed") return "bulk";
  if (form === "batched") return "rapid";
  return "idle";
}

/* ---- simulation state ---- */
var state = {
  playing: true,
  auto: true,
  speed: 1,
  now: 0,
  phase: "chatty",
  phaseElapsed: 0,
  form: "text",
  epoch: 0,
  seq: 0,
  morphs: 0,
  lastMorphAt: -Infinity,
  pending: null,      /* {form, acceptAt} while a morph is proposed */
  queue: [],          /* payload sizes queued while BATCHED */
  lastFlushAt: 0,
  sendAccumulator: 0,
  observer: new Observer(POLICY.windowSize),
  bytes: { chameleon: 0, text: 0, binary: 0 },
  messages: 0
};

var reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
var els = {};
["loading", "app", "lane", "form-name", "form-desc", "status", "wire-sample",
 "client-detail", "bytes-chameleon", "bytes-text", "bytes-binary",
 "count-messages", "count-morphs", "count-queued", "savings",
 "play-pause", "auto", "morph-log"].forEach(function (id) {
  els[id] = document.getElementById(id);
});

function fmtBytes(n) {
  if (n < 1024) return n + " B";
  return (n / 1024).toFixed(1) + " KiB";
}

function log(message) {
  var li = document.createElement("li");
  li.textContent = message;
  els["morph-log"].insertBefore(li, els["morph-log"].firstChild);
  while (els["morph-log"].children.length > 30) {
    els["morph-log"].removeChild(els["morph-log"].lastChild);
  }
}

function setStatus() {
  els.status.textContent =
    "Phase: " + PHASES[state.phase].label +
    ". Form: " + FORMS[state.form].name + ", epoch " + state.epoch +
    (state.pending ? ". Morph to " + FORMS[state.pending.form].name + " proposed, awaiting morph-accept." : ".");
}

function renderForm() {
  document.body.setAttribute("data-form", state.form);
  els["form-name"].textContent = FORMS[state.form].name;
  els["form-desc"].textContent = FORMS[state.form].desc;
  els["wire-sample"].textContent = FORMS[state.form].sample
    .replace("{seq}", String(Math.max(1, state.seq)))
    .replace("{len}", String(PHASES[state.phase].payloadBytes || 24))
    .replace("{epoch}", String(state.epoch));
  setStatus();
}

function renderCounters() {
  els["bytes-chameleon"].textContent = fmtBytes(state.bytes.chameleon);
  els["bytes-text"].textContent = fmtBytes(state.bytes.text);
  els["bytes-binary"].textContent = fmtBytes(state.bytes.binary);
  els["count-messages"].textContent = String(state.messages);
  els["count-morphs"].textContent = String(state.morphs);
  els["count-queued"].textContent = String(state.queue.length);
  els["client-detail"].textContent = "seq " + state.seq + " · epoch " + state.epoch;

  var vsText = state.bytes.text - state.bytes.chameleon;
  var vsBinary = state.bytes.binary - state.bytes.chameleon;
  if (state.messages === 0) {
    els.savings.textContent = "No messages yet.";
  } else if (vsText > 0) {
    els.savings.textContent =
      "Morphing has saved " + fmtBytes(vsText) + " versus fixed TEXT so far" +
      (vsBinary > 0
        ? ", and " + fmtBytes(vsBinary) + " versus fixed BINARY."
        : "; fixed BINARY is still ahead by " + fmtBytes(-vsBinary) +
          " — morph control messages cost bytes, and pure chatty traffic is where fixed binary wins.");
  } else {
    els.savings.textContent =
      "Morphing is currently behind fixed TEXT by " + fmtBytes(-vsText) +
      " — morph-propose / morph-accept control messages are not free.";
  }
}

/* ---- packet animation (skipped under reduced motion) ---- */
var livePackets = 0;
function spawnPacket(label, control, returning) {
  if (reducedMotion.matches || livePackets >= 14) return;
  var packet = document.createElement("span");
  packet.className = "packet" + (control ? " control" : "") +
                     (returning ? " to-client" : "");
  packet.textContent = label;
  els.lane.appendChild(packet);
  livePackets++;
  /* Force reflow so the transition runs from the start position. */
  void packet.offsetWidth;
  packet.classList.add(returning ? "go" : "to-server");
  window.setTimeout(function () {
    if (packet.parentNode) packet.parentNode.removeChild(packet);
    livePackets--;
  }, 1000);
}

/* ---- sending ---- */
function flushBatch(reason) {
  if (state.queue.length === 0) return;
  var count = state.queue.length;
  var bytes = batchFrameBytes(state.queue, PHASES[state.phase].ratio);
  state.bytes.chameleon += bytes;
  state.queue = [];
  state.lastFlushAt = state.now;
  spawnPacket("batch ×" + count, false, false);
  if (reason === "boundary") {
    log("Flushed queued batch of " + count + " before the morph boundary (never morph mid-message).");
  }
}

function sendMessage(at) {
  var phase = PHASES[state.phase];
  state.seq++;
  state.messages++;
  state.observer.record(phase.payloadBytes, phase.ratio, at);

  /* Fixed-form baselines count the same payload in TEXT / BINARY. */
  state.bytes.text += textBytes(state.seq, state.epoch, phase.payloadBytes, "data");
  state.bytes.binary += binaryBytes(phase.payloadBytes);

  if (state.form === "batched") {
    state.queue.push(phase.payloadBytes); /* coalesced; counted at flush */
  } else {
    state.bytes.chameleon += encodedBytes(
      state.form, state.seq, state.epoch, phase.payloadBytes, phase.ratio);
    spawnPacket("#" + state.seq + " " + phase.payloadBytes + "B", false, false);
    spawnPacket("echo #" + state.seq, false, true);
  }
}

/* ---- two-phase morph negotiation ---- */
function proposeMorph(target) {
  state.seq++; /* control messages consume sequence numbers too */
  var payload = JSON.stringify({
    type: "morph-propose", form: target, epoch: state.epoch + 1,
    reason: reasonFor(target)
  });
  state.bytes.chameleon += encodedBytes(
    state.form, state.seq, state.epoch, payload.length, 0.9, "control");
  state.pending = { form: target, acceptAt: state.now + 0.45 };
  spawnPacket("morph-propose → " + target, true, false);
  log("seq " + state.seq + ": morph-propose " + state.form + " → " + target +
      " (epoch " + (state.epoch + 1) + ", reason: " + reasonFor(target) +
      "), encoded in current " + FORMS[state.form].name + " form.");
  setStatus();
}

function acceptMorph() {
  var target = state.pending.form;
  state.pending = null;
  flushBatch("boundary"); /* a batch never straddles a morph */
  state.seq++;
  var payload = JSON.stringify({
    type: "morph-accept", form: target, epoch: state.epoch + 1
  });
  state.bytes.chameleon += encodedBytes(
    state.form, state.seq, state.epoch, payload.length, 0.9, "control");
  spawnPacket("morph-accept " + target, true, true);

  var from = state.form;
  state.form = target;
  state.epoch++;
  state.morphs++;
  state.lastMorphAt = state.now;
  log("morph-accept: " + from + " → " + target + " at a message boundary. " +
      "Epoch now " + state.epoch + "; sequence continues at " + state.seq +
      " (no reset, no gap, no duplicate).");
  renderForm();
}

/* ---- phase control ---- */
function setPhase(name, manual) {
  state.phase = name;
  state.phaseElapsed = 0;
  state.sendAccumulator = 0;
  /* A fresh phase is fresh traffic: reset the observer window so stale
     statistics from the previous phase cannot drive the policy — but keep
     the last-message time, so the idle timeout still measures from the
     final message before an idle phase. */
  var lastAt = state.observer.lastAt;
  state.observer = new Observer(POLICY.windowSize);
  state.observer.lastAt = lastAt === null ? state.now : lastAt;
  if (state.form === "batched") flushBatch("phase");
  var buttons = document.querySelectorAll(".phase");
  for (var i = 0; i < buttons.length; i++) {
    buttons[i].setAttribute("aria-pressed",
      buttons[i].getAttribute("data-phase") === name ? "true" : "false");
  }
  log("Traffic phase: " + PHASES[name].label + (manual ? " (chosen manually)." : "."));
  renderForm();
}

/* ---- main tick ---- */
var TICK_MS = 120;
function tick() {
  if (!state.playing) return;
  var dt = (TICK_MS / 1000) * state.speed;
  state.now += dt;
  state.phaseElapsed += dt;

  var phase = PHASES[state.phase];

  /* Generate traffic for this phase, spreading message timestamps across
     the tick so the observer's rate estimate sees the true rate. */
  state.sendAccumulator += phase.ratePerS * dt;
  var due = Math.floor(state.sendAccumulator);
  state.sendAccumulator -= due;
  for (var i = 0; i < due; i++) {
    sendMessage(state.now - dt + (dt * (i + 1)) / due);
  }

  /* Bounded flush latency while BATCHED. */
  if (state.form === "batched" && state.queue.length > 0 &&
      state.now - state.lastFlushAt >= POLICY.batchFlushS) {
    flushBatch("timer");
  }

  /* Complete a pending morph negotiation. */
  if (state.pending && state.now >= state.pending.acceptAt) acceptMorph();

  /* Ask the policy; propose only at a boundary, never while one is pending.
     (A partial frame would defer/reject the morph in the real protocol;
     this simulation only ever proposes between whole messages.) */
  if (!state.pending) {
    var stats = state.observer.stats(state.now);
    var target = recommend(state.form, stats, state.now, state.lastMorphAt);
    if (target) proposeMorph(target);
  }

  /* Auto-advance the scenario. */
  if (state.auto && state.phaseElapsed >= phase.durationS) {
    setPhase(phase.next, false);
  }

  renderCounters();
}

/* ---- controls ---- */
els["play-pause"].addEventListener("click", function () {
  state.playing = !state.playing;
  els["play-pause"].textContent = state.playing ? "Pause" : "Play";
  els["play-pause"].setAttribute("aria-pressed", state.playing ? "true" : "false");
  log(state.playing ? "Simulation resumed." : "Simulation paused.");
});

els.auto.addEventListener("change", function () {
  state.auto = els.auto.checked;
  log(state.auto
    ? "Auto scenario on: phases advance on their own."
    : "Auto scenario off: the current phase runs until you pick another.");
});

var phaseButtons = document.querySelectorAll(".phase");
for (var i = 0; i < phaseButtons.length; i++) {
  phaseButtons[i].addEventListener("click", function (event) {
    setPhase(event.currentTarget.getAttribute("data-phase"), true);
    renderCounters();
  });
}

var speedButtons = document.querySelectorAll(".speed");
for (var j = 0; j < speedButtons.length; j++) {
  speedButtons[j].addEventListener("click", function (event) {
    state.speed = parseFloat(event.currentTarget.getAttribute("data-speed"));
    for (var k = 0; k < speedButtons.length; k++) {
      speedButtons[k].setAttribute("aria-pressed",
        speedButtons[k] === event.currentTarget ? "true" : "false");
    }
    log("Simulation speed " + state.speed + "×.");
  });
}

/* ---- boot: loading state first, then reveal ---- */
function boot() {
  renderForm();
  renderCounters();
  els.loading.hidden = true;
  els.app.hidden = false;
  els.app.setAttribute("aria-busy", "false");
  window.setInterval(tick, TICK_MS);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", boot);
} else {
  boot();
}
