/* Shared front-end helpers: toasts, sound alerts, HTMX glue, realtime socket with fallback polling. */
(function () {
  "use strict";

  // ---------------------------------------------------------------- toasts
  function toast(message, level) {
    var box = document.getElementById("toasts");
    if (!box || !message) return;
    var el = document.createElement("div");
    el.className = "toast " + (level || "");
    el.setAttribute("role", level === "error" ? "alert" : "status");
    el.textContent = message;
    box.appendChild(el);
    setTimeout(function () { el.style.opacity = "0"; el.style.transition = "opacity .3s"; }, 4200);
    setTimeout(function () { el.remove(); }, 4600);
  }
  window.toast = toast;

  // HX-Trigger: {"toast": {"message": "...", "level": "success"}}
  document.addEventListener("toast", function (e) {
    var d = e.detail || {};
    toast(d.message || d.value, d.level);
  });
  document.addEventListener("htmx:responseError", function (e) {
    var xhr = e.detail.xhr;
    if (xhr && xhr.getResponseHeader("HX-Trigger")) return;
    toast(xhr && xhr.status === 403 ? "You don't have permission for that." : "Something went wrong. Please try again.", "error");
  });
  document.addEventListener("htmx:sendError", function () { toast("You're offline. Check your connection.", "error"); });

  // CSRF for every HTMX request
  document.addEventListener("htmx:configRequest", function (e) {
    var m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    var meta = document.querySelector("meta[name=csrf-token]");
    var cookieToken = "";
    if (m && m[1]) {
      try { cookieToken = decodeURIComponent(m[1]); } catch (err) { cookieToken = m[1]; }
    }
    var token = (meta && meta.content) || cookieToken;
    if (token) e.detail.headers["X-CSRFToken"] = token;
  });

  // --------------------------------------------------------------- sounds
  var audioCtx = null;
  function beep(kind) {
    try {
      audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
      var notes = kind === "alert" ? [880, 660, 880] : [660, 880];
      notes.forEach(function (f, i) {
        var o = audioCtx.createOscillator(), g = audioCtx.createGain();
        o.type = "sine"; o.frequency.value = f;
        g.gain.setValueAtTime(0.0001, audioCtx.currentTime + i * 0.18);
        g.gain.exponentialRampToValueAtTime(0.25, audioCtx.currentTime + i * 0.18 + 0.02);
        g.gain.exponentialRampToValueAtTime(0.0001, audioCtx.currentTime + i * 0.18 + 0.16);
        o.connect(g); g.connect(audioCtx.destination);
        o.start(audioCtx.currentTime + i * 0.18); o.stop(audioCtx.currentTime + i * 0.18 + 0.17);
      });
    } catch (err) { /* audio blocked until user gesture */ }
  }
  window.beep = beep;
  document.addEventListener("click", function () { if (!audioCtx) { try { audioCtx = new (window.AudioContext || window.webkitAudioContext)(); } catch (e) {} } }, { once: true });

  // ----------------------------------------------------- realtime socket
  // <body data-rt-url="/ws/staff/3/" data-rt-poll="15000">
  // Emits DOM event "rt" (detail = payload) on document.body; HTMX regions use hx-trigger="rt from:body".
  function RealtimeClient(url, pollMs) {
    this.url = url; this.pollMs = pollMs || 15000; this.seen = new Set(); this.retry = 0;
    this.lastEventAt = new Date().toISOString(); this.pollTimer = null; this.reconnectTimer = null;
    this.ping = null; this.ws = null; this.connect();
  }
  RealtimeClient.prototype.setStatus = function (on) {
    document.querySelectorAll("[data-rt-status]").forEach(function (el) {
      el.classList.toggle("on", on); el.classList.toggle("off", !on);
      el.title = on ? "Live" : "Reconnecting… (auto-refresh active)";
    });
    document.querySelectorAll("[data-rt-label]").forEach(function (el) { el.textContent = on ? "Live" : "Reconnecting"; });
  };
  RealtimeClient.prototype.connect = function () {
    var self = this, proto = location.protocol === "https:" ? "wss://" : "ws://";
    if (this.reconnectTimer) { clearTimeout(this.reconnectTimer); this.reconnectTimer = null; }
    if (this.ws && (this.ws.readyState === 0 || this.ws.readyState === 1)) return;
    try { this.ws = new WebSocket(proto + location.host + this.url); } catch (e) { return this.fallback(); }
    this.ws.onopen = function () {
      self.retry = 0; self.setStatus(true); self.stopPolling();
      self.ws.send(JSON.stringify({ type: "catchup", since: self.lastEventAt }));
      clearInterval(self.ping);
      self.ping = setInterval(function () { try { self.ws.send('{"type":"ping"}'); } catch (e) {} }, 25000);
    };
    this.ws.onmessage = function (m) {
      var data; try { data = JSON.parse(m.data); } catch (e) { return; }
      if (!data.event_id) return;
      if (self.seen.has(data.event_id)) return;          // duplicate protection
      self.seen.add(data.event_id);
      if (self.seen.size > 500) { self.seen = new Set(Array.from(self.seen).slice(-250)); }
      self.lastEventAt = new Date().toISOString();
      document.body.dispatchEvent(new CustomEvent("rt", { detail: data }));
      document.body.dispatchEvent(new CustomEvent("rt:" + data.type, { detail: data }));
    };
    this.ws.onclose = function () {
      clearInterval(self.ping); self.ping = null; self.setStatus(false); self.fallback();
      if (!self.reconnectTimer) {
        var delay = Math.min(30000, 1000 * Math.pow(2, self.retry++)) + Math.random() * 500;
        self.reconnectTimer = setTimeout(function () { self.reconnectTimer = null; self.connect(); }, delay);
      }
    };
    this.ws.onerror = function () { try { self.ws.close(); } catch (e) {} };
  };
  RealtimeClient.prototype.fallback = function () {
    if (this.pollTimer) return;
    this.pollTimer = setInterval(function () {
      document.body.dispatchEvent(new CustomEvent("rt", { detail: { type: "poll" } }));
    }, this.pollMs);
  };
  RealtimeClient.prototype.stopPolling = function () { clearInterval(this.pollTimer); this.pollTimer = null; };

  document.addEventListener("DOMContentLoaded", function () {
    var b = document.body;
    if (b.dataset.rtUrl) window.rt = new RealtimeClient(b.dataset.rtUrl, parseInt(b.dataset.rtPoll || "15000", 10));
    document.querySelectorAll("[data-flash]").forEach(function (el) { toast(el.dataset.flash, el.dataset.level); });
  });

  // Staff notifications → toast (+ sound for new orders / requests)
  document.addEventListener("rt", function (e) {
    var d = e.detail || {};
    if (d.type === "notification" && d.data) {
      toast(d.data.title + (d.data.body ? " · " + d.data.body : ""), d.data.level === "danger" ? "error" : d.data.level);
      var counter = document.querySelector("[data-notif-count]");
      if (counter) {
        var cur = parseInt(counter.textContent || "0", 10);
        counter.textContent = (isNaN(cur) ? 0 : cur) + 1;
        counter.hidden = false;
      }
    }
    if ((d.type === "order.created" || d.type === "service.request") && document.body.dataset.sound !== "off") beep();
  });

  // Live timers: <span data-since="ISO">
  function tick() {
    var now = Date.now();
    document.querySelectorAll("[data-since]").forEach(function (el) {
      var sinceMs = Date.parse(el.dataset.since);
      if (isNaN(sinceMs)) return;
      var s = Math.max(0, Math.floor((now - sinceMs) / 1000));
      var m = Math.floor(s / 60), sec = s % 60;
      el.textContent = (m >= 60 ? Math.floor(m / 60) + "h " + (m % 60) + "m" : m + ":" + String(sec).padStart(2, "0"));
      var warn = parseInt(el.dataset.warn || "0", 10) || 0, late = parseInt(el.dataset.late || "0", 10) || 0;
      var isLate = late > 0 && m >= late;
      var isWarn = warn > 0 && m >= warn && !isLate;
      el.classList.toggle("warn", isWarn);
      el.classList.toggle("late", isLate);
    });
  }
  setInterval(tick, 1000);
  document.addEventListener("htmx:afterSwap", tick);
  document.addEventListener("DOMContentLoaded", tick);
})();
