"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const boot = JSON.parse($("boot").textContent);
  const cams = boot.cameras;
  const count = cams.length;
  const host = window.deviceHost;
  const auth = "t=" + encodeURIComponent(boot.token);
  const api = (path) => path + (path.includes("?") ? "&" : "?") + auth;
  const TOUR = [0, 5, 10, 30];
  const THUMB_MS = 3000;
  const THUMB_TICK_MS = 400;
  const THUMB_TIMEOUT_MS = 25000;
  const STALL_MS = 20000;
  const FIRST_FRAME_MS = 12000;
  const app = $("app");
  const stage = $("stage");
  const feeds = [$("feed-a"), $("feed-b")];
  const state = {
    cam: Math.min(Math.max(boot.cam || 1, 1), count || 1),
    full: false, paused: false, rotated: false, tour: 0,
    on: false, gen: 0, front: 0, cid: "", cidCam: 1, seq: 0, firstTimer: 0, retryTimer: 0, lastOk: 0, uiTimer: 0, toastTimer: 0,
  };
  const vid = Math.random().toString(36).slice(2);
  const tiles = [];

  const store = {
    get(key) { try { return localStorage.getItem("cctv." + boot.device + "." + key); } catch { return null; } },
    set(key, value) { try { localStorage.setItem("cctv." + boot.device + "." + key, value); } catch { /* storage unavailable */ } },
  };

  const wanted = () => !document.hidden && !(host && host.screen === "off");
  const camName = (n) => (cams[n - 1] && cams[n - 1].name) || "Camera " + n;

  function toast(text) {
    const el = $("toast");
    el.textContent = text;
    el.classList.add("show");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => el.classList.remove("show"), 1600);
  }

  function setPill(kind, label) {
    const pill = $("live");
    pill.className = "pill " + kind;
    $("live-label").textContent = label;
  }

  function showPoster() {
    const el = $("veil");
    const tile = tiles[state.cam - 1];
    el.style.backgroundImage = tile && tile.url ? "url(" + tile.url + ")" : "";
    el.classList.toggle("poster", !!(tile && tile.url));
    veil("Connecting", camName(state.cam));
  }

  function veil(title, sub, fail, retry) {
    const el = $("veil");
    el.classList.add("show");
    el.classList.toggle("fail", !!fail);
    if (fail) { el.classList.remove("poster"); el.style.backgroundImage = ""; }
    $("veil-title").textContent = title;
    $("veil-sub").textContent = sub || "";
    $("retry").hidden = !retry;
  }
  const unveil = () => {
    const el = $("veil");
    el.classList.remove("show", "poster");
    el.style.backgroundImage = "";
  };

  function beacon(extra) {
    if (!state.cid) return;
    new Image().src = api("/beat/" + boot.device + "/" + state.cam + "?vid=" + state.cid + (extra || "") + "&r=" + Date.now());
  }

  function releaseStream(cid, cam) {
    if (cid) new Image().src = api("/beat/" + boot.device + "/" + cam + "?vid=" + cid + "&bye=1&r=" + Date.now());
  }

  function stopFeeds() {
    clearTimeout(state.firstTimer);
    clearTimeout(state.retryTimer);
    state.gen += 1;
    if (state.cid) releaseStream(state.cid, state.cidCam);
    state.cid = "";
    state.on = false;
    feeds.forEach((img) => { img.onload = img.onerror = null; img.removeAttribute("src"); img.classList.remove("on"); });
    setPill("off", "PAUSED");
  }

  function connect() {
    if (!wanted() || state.paused || !count) return;
    clearTimeout(state.retryTimer);
    clearTimeout(state.firstTimer);
    const gen = ++state.gen;
    const previous = state.cid;
    const previousCam = state.cidCam;
    const incoming = 1 - state.front;
    const img = feeds[incoming];
    const cid = vid + "-" + gen;
    state.cid = cid;
    state.cidCam = state.cam;
    state.on = true;
    state.lastOk = Date.now();
    setPill("warn", "CONNECTING");
    if (!feeds[state.front].classList.contains("on") || state.cam !== previousCam) showPoster();

    img.onload = () => {
      if (gen !== state.gen) return;
      img.onload = null;
      state.lastOk = Date.now();
      clearTimeout(state.firstTimer);
      const old = feeds[state.front];
      img.classList.add("on");
      if (old !== img) {
        old.classList.remove("on");
        old.onload = old.onerror = null;
        old.removeAttribute("src");
      }
      state.front = incoming;
      if (previous) releaseStream(previous, previousCam);
      unveil();
      $("freeze").classList.remove("on");
      setPill("live", "LIVE");
      tiles.forEach((tile) => tile.el.classList.toggle("live", tile.n === state.cam));
      scheduleGlow();
    };
    img.onerror = () => {
      if (gen !== state.gen) return;
      failed("Camera unavailable", "Retrying…");
    };
    img.src = api("/stream/" + boot.device + "/" + state.cam + ".mjpg?vid=" + cid + "&r=" + Date.now());
    state.firstTimer = setTimeout(() => {
      if (gen === state.gen && !feeds[incoming].classList.contains("on")) failed("No picture", "The camera is not responding");
    }, FIRST_FRAME_MS);
  }

  function failed(title, sub) {
    clearTimeout(state.firstTimer);
    state.gen += 1;
    const old = state.cid;
    state.cid = "";
    if (old) releaseStream(old, state.cidCam);
    state.on = false;
    feeds.forEach((img) => { img.onload = img.onerror = null; img.removeAttribute("src"); img.classList.remove("on"); });
    setPill("warn", "OFFLINE");
    veil(title, sub, true, true);
    state.retryTimer = setTimeout(reconnectWhenReachable, 2500);
  }

  async function reconnectWhenReachable() {
    if (!wanted() || state.paused || state.on) return;
    try {
      const response = await fetch("/health", { cache: "no-store" });
      if (!wanted() || state.paused || state.on) return;
      if (response.ok) { connect(); return; }
    } catch { /* origin not reachable yet */ }
    state.retryTimer = setTimeout(reconnectWhenReachable, 2500);
  }

  function sync() {
    if (wanted()) {
      if (!state.paused && !state.on) connect();
      startThumbs();
    } else {
      if (state.on) stopFeeds();
      stopThumbs();
    }
  }

  function selectCamera(n, direction) {
    if (!count || boot.solo) return;
    n = ((n - 1 + count) % count) + 1;
    if (n === state.cam && state.on) { restartTour(); return; }
    state.cam = n;
    store.set("cam", String(n));
    updateHeader();
    updateTiles();
    if (state.paused) { state.paused = false; applyPaused(); }
    if (state.on) connect();
    else sync();
    restartTour();
    if (direction) toast(camName(n));
  }
  const step = (delta) => selectCamera(state.cam + delta, delta);

  function updateHeader() {
    $("cam-name").textContent = count ? camName(state.cam) : boot.name;
    $("cam-count").textContent = count > 1 ? state.cam + " / " + count : "";
  }

  function buildWall() {
    const wall = $("wall");
    cams.forEach((cam) => {
      const tile = document.createElement("button");
      tile.type = "button";
      tile.className = "tile";
      tile.setAttribute("aria-label", cam.name);
      const img = document.createElement("img");
      img.alt = "";
      const num = document.createElement("span");
      num.className = "num";
      num.textContent = String(cam.n);
      const badge = document.createElement("i");
      badge.className = "badge";
      const name = document.createElement("span");
      name.className = "name";
      name.textContent = cam.name;
      tile.append(img, num, badge, name);
      tile.addEventListener("click", () => { tile.blur(); selectCamera(cam.n, 0); });
      wall.append(tile);
      tiles.push({ el: tile, img, n: cam.n, failures: 0, visible: true, url: "", next: 0 });
    });
    if ("IntersectionObserver" in window) {
      const observer = new IntersectionObserver((entries) => {
        entries.forEach((entry) => {
          const tile = tiles.find((t) => t.el === entry.target);
          if (tile) tile.visible = entry.isIntersecting;
        });
      }, { root: wall, rootMargin: "80px" });
      tiles.forEach((t) => observer.observe(t.el));
    }
  }

  function updateTiles() {
    tiles.forEach((t) => t.el.classList.toggle("active", t.n === state.cam));
    const active = tiles[state.cam - 1];
    if (active && active.el.scrollIntoView) active.el.scrollIntoView({ block: "nearest", behavior: "auto" });
  }

  let thumbTimer = 0;
  let thumbBusy = false;
  let thumbGapUntil = 0;
  function startThumbs() {
    if (thumbTimer || state.full || !count || boot.solo) return;
    thumbTimer = setInterval(thumbTick, THUMB_TICK_MS);
    thumbTick();
  }
  function stopThumbs() { clearInterval(thumbTimer); thumbTimer = 0; }

  async function loadThumb(tile) {
    try {
      const abort = new AbortController();
      const cut = setTimeout(() => abort.abort(), THUMB_TIMEOUT_MS);
      let response;
      try {
        response = await fetch(api("/thumb/" + boot.device + "/" + tile.n + ".jpg"), { cache: "no-store", signal: abort.signal });
      } finally {
        clearTimeout(cut);
      }
      if (!response.ok) throw new Error(String(response.status));
      const url = URL.createObjectURL(await response.blob());
      const old = tile.url;
      tile.url = url;
      tile.img.src = url;
      if (old) URL.revokeObjectURL(old);
      tile.failures = 0;
      tile.img.classList.add("ok");
      tile.el.classList.remove("off");
      return true;
    } catch {
      tile.failures += 1;
      if (tile.failures >= 2) tile.el.classList.add("off");
      return false;
    }
  }

  async function thumbTick() {
    const now = Date.now();
    if (thumbBusy || now < thumbGapUntil || !wanted()) return;
    const due = tiles.filter((t) => t.visible && now >= t.next).sort((a, b) => a.next - b.next)[0];
    if (!due) return;
    thumbBusy = true;
    const started = Date.now();
    let ok = false;
    try {
      ok = await loadThumb(due);
    } finally {
      const took = Date.now() - started;
      due.next = Date.now() + (ok ? Math.max(THUMB_MS, took * 20) : Math.max(THUMB_MS * 2, took * 20));
      thumbGapUntil = Date.now() + took;
      thumbBusy = false;
    }
  }

  async function pollStatus() {
    if (!wanted()) return;
    try {
      const response = await fetch(api("/api/" + boot.device + "/status"), { cache: "no-store" });
      if (!response.ok) return;
      const data = await response.json();
      const mine = data.cameras[state.cam - 1];
      const showing = state.on && feeds[state.front].classList.contains("on");
      tiles.forEach((tile) => tile.el.classList.toggle("live", showing && tile.n === state.cam));
      if (!state.on || !mine) return;
      if (mine.live) {
        state.lastOk = Date.now();
        if (showing) setPill("live", mine.fps > 0 ? "LIVE · " + (mine.fps < 3 ? mine.fps.toFixed(1) : Math.round(mine.fps)) + " FPS" : "LIVE");
      } else if (Date.now() - state.lastOk > STALL_MS) {
        failed("Stream stalled", "Reconnecting…");
      } else if (showing) {
        setPill("warn", "STALLED");
      }
    } catch { /* next poll will tell */ }
  }

  const glowCanvas = document.createElement("canvas");
  glowCanvas.width = glowCanvas.height = 6;
  const glowCtx = glowCanvas.getContext("2d", { willReadFrequently: true });
  let glowTimer = 0;
  function scheduleGlow() {
    clearTimeout(glowTimer);
    glowTimer = setTimeout(updateGlow, 700);
  }
  function updateGlow() {
    clearTimeout(glowTimer);
    if (!state.on || state.full || !wanted()) return;
    try {
      glowCtx.drawImage(feeds[state.front], 0, 0, 6, 6);
      const px = glowCtx.getImageData(0, 0, 6, 6).data;
      let r = 0, g = 0, b = 0;
      for (let i = 0; i < px.length; i += 4) { r += px[i]; g += px[i + 1]; b += px[i + 2]; }
      const n = px.length / 4;
      const max = Math.max(r, g, b) / n || 1;
      const lift = Math.min(1.8, 150 / max);
      app.style.setProperty("--glow", "rgba(" + Math.min(255, Math.round(r / n * lift)) + "," + Math.min(255, Math.round(g / n * lift)) + "," + Math.min(255, Math.round(b / n * lift)) + ",.42)");
    } catch { /* tainted or not decoded yet */ }
    glowTimer = setTimeout(updateGlow, 4000);
  }

  function applyPaused() {
    app.classList.toggle("paused", state.paused);
    $("btn-pause").classList.toggle("active", state.paused);
    $("btn-pause").querySelector("use").setAttribute("href", state.paused ? "#i-play" : "#i-pause");
    $("btn-pause").querySelector("span").textContent = state.paused ? "Resume" : "Pause";
  }

  function togglePause() {
    if (!state.on && !state.paused) return;
    if (!state.paused) {
      const canvas = $("freeze");
      const img = feeds[state.front];
      try {
        canvas.width = img.naturalWidth || 480;
        canvas.height = img.naturalHeight || 270;
        canvas.getContext("2d").drawImage(img, 0, 0);
        canvas.classList.add("on");
      } catch { /* freeze frame unavailable */ }
      const frozen = canvas.classList.contains("on") && feeds[state.front].classList.contains("on");
      state.paused = true;
      stopFeeds();
      if (frozen) unveil();
      else { canvas.classList.remove("on"); veil("Paused", camName(state.cam), true, false); }
      tiles.forEach((tile) => tile.el.classList.remove("live"));
      setPill("off", "PAUSED");
      stopTour();
      toast("Paused");
    } else {
      state.paused = false;
      toast("Resumed");
      connect();
      restartTour();
    }
    applyPaused();
  }

  function setTour(index) {
    state.tour = index;
    const seconds = TOUR[index];
    app.classList.toggle("touring", seconds > 0);
    $("btn-tour").classList.toggle("active", seconds > 0);
    $("tour-label").textContent = seconds ? "Every " + seconds + "s" : "Tour";
    store.set("tour", String(index));
    restartTour();
  }
  function cycleTour() { if (count < 2 || boot.solo) return; setTour((state.tour + 1) % TOUR.length); toast(TOUR[state.tour] ? "Tour every " + TOUR[state.tour] + " s" : "Tour off"); }
  function stopTour() { const fill = $("tour-fill"); fill.classList.remove("run"); fill.style.animationDuration = ""; }
  function restartTour() {
    stopTour();
    const seconds = TOUR[state.tour];
    if (!seconds || state.paused || count < 2) return;
    const fill = $("tour-fill");
    void fill.offsetWidth;
    fill.style.animationDuration = seconds + "s";
    fill.classList.add("run");
  }
  $("tour-fill").addEventListener("animationend", () => {
    if (!wanted() || state.paused) { restartTour(); return; }
    let next = state.cam;
    for (let i = 0; i < count; i += 1) {
      next = (next % count) + 1;
      if (!tiles[next - 1].el.classList.contains("off")) break;
    }
    selectCamera(next, 1);
  });

  function poke() {
    app.classList.add("ui");
    clearTimeout(state.uiTimer);
    if (state.full) state.uiTimer = setTimeout(() => app.classList.remove("ui"), 3500);
  }

  function setFull(on) {
    state.full = on;
    app.classList.toggle("mode-full", on);
    app.classList.toggle("mode-focus", !on);
    $("btn-full").querySelector("use").setAttribute("href", on ? "#i-collapse" : "#i-expand");
    $("btn-full").querySelector("span").textContent = on ? "Exit" : "Full";
    $("btn-full").classList.toggle("active", on);
    $("btn-rotate").hidden = !on;
    if (on) { stopThumbs(); poke(); } else { app.classList.add("ui"); clearTimeout(state.uiTimer); startThumbs(); scheduleGlow(); updateTiles(); }
    applyRotation();
  }

  function applyRotation() {
    stage.classList.toggle("rotated", state.rotated);
    $("btn-rotate").classList.toggle("active", state.rotated);
  }

  function back() {
    if (state.full) { setFull(false); return true; }
    return false;
  }

  document.querySelectorAll("#tools button, #prev, #next, #retry").forEach((b) => b.addEventListener("click", () => b.blur()));
  $("prev").addEventListener("click", (e) => { e.stopPropagation(); step(-1); poke(); });
  $("next").addEventListener("click", (e) => { e.stopPropagation(); step(1); poke(); });
  $("btn-pause").addEventListener("click", () => { togglePause(); poke(); });
  $("btn-tour").addEventListener("click", () => { cycleTour(); poke(); });
  $("btn-full").addEventListener("click", () => setFull(!state.full));
  $("btn-rotate").addEventListener("click", () => { state.rotated = !state.rotated; store.set("rot", state.rotated ? "1" : "0"); applyRotation(); poke(); });
  $("retry").addEventListener("click", () => { clearTimeout(state.retryTimer); state.on = false; connect(); });

  let pointer = null;
  const canCycle = count > 1 && !boot.solo;
  stage.addEventListener("pointerdown", (e) => {
    pointer = e.target.closest && e.target.closest(".nav, #retry") ? null : { x: e.clientX, y: e.clientY, t: Date.now() };
  });
  stage.addEventListener("pointerup", (e) => {
    if (!pointer) return;
    const dx = e.clientX - pointer.x;
    const dy = e.clientY - pointer.y;
    const quick = Date.now() - pointer.t < 500;
    pointer = null;
    const along = state.full && state.rotated ? dy : dx;
    const across = state.full && state.rotated ? dx : dy;
    if (canCycle && Math.abs(along) > 48 && Math.abs(along) > Math.abs(across) * 1.5) {
      step(along < 0 ? 1 : -1);
      poke();
    } else if (quick && Math.abs(dx) < 12 && Math.abs(dy) < 12) {
      if (state.full) { if (app.classList.contains("ui")) { app.classList.remove("ui"); clearTimeout(state.uiTimer); } else poke(); }
      else setFull(true);
    }
  });
  stage.addEventListener("pointercancel", () => { pointer = null; });

  window.addEventListener("keydown", (event) => {
    const key = event.key;
    if (key === "ArrowLeft" || key === "MediaTrackPrevious") step(-1);
    else if (key === "ArrowRight" || key === "MediaTrackNext") step(1);
    else if (key === "Enter") setFull(!state.full);
    else if (key === "ArrowUp") cycleTour();
    else if (key === "ArrowDown" || key === "MediaPlayPause" || key === " ") togglePause();
    else if (key === "Escape" || key === "BrowserBack") { if (!back()) return; }
    else return;
    event.preventDefault();
    poke();
  });

  document.addEventListener("visibilitychange", sync);
  document.addEventListener("freeze", () => { stopFeeds(); stopThumbs(); });
  document.addEventListener("resume", sync);
  window.addEventListener("pagehide", () => { stopFeeds(); stopThumbs(); });
  window.addEventListener("pageshow", sync);
  window.addEventListener("online", sync);
  if (host && host.addEventListener) {
    host.addEventListener("suspend", () => { stopFeeds(); stopThumbs(); });
    host.addEventListener("resume", () => setTimeout(sync, 500));
    host.addEventListener("screenchange", sync);
  }
  setInterval(() => { if (state.on) beacon(); }, boot.beat_ms || 5000);
  setInterval(pollStatus, 3000);

  function init() {
    if (count <= 1 || boot.solo) app.classList.add("single");
    const savedCam = parseInt(store.get("cam") || "", 10);
    if (!boot.solo && !new URLSearchParams(location.search).has("cam") && savedCam >= 1 && savedCam <= count) state.cam = savedCam;
    state.rotated = store.get("rot") === "1";
    buildWall();
    updateHeader();
    updateTiles();
    applyPaused();
    $("btn-rotate").hidden = true;
    setTour(Math.min(parseInt(store.get("tour") || "0", 10) || 0, TOUR.length - 1));
    if (!count) { veil("No cameras", "Add cameras in the integration setup", true, false); return; }
    sync();
  }
  init();
})();
