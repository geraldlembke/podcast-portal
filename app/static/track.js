/* Besucherzählung ohne Cookies. Es wird nichts gespeichert, was eine Person erkennbar macht.
   Gesendet werden: Aufruf, Verweildauer, Scrolltiefe, Wiedergabe von Folgen und Klicks auf Aktionen.
   Bei "Do Not Track" oder "Global Privacy Control" bleibt dieses Skript stumm. */
(function () {
  var nav = navigator, KEY = "ps-zaehlung";
  function choice() { try { return localStorage.getItem(KEY) || ""; } catch (e) { return ""; } }
  function setChoice(v) { try { localStorage.setItem(KEY, v); } catch (e) {} }
  /* Hinweisleiste: Die Seite setzt keine Cookies. Besucher können die Zählung ablehnen. */
  function banner(force) {
    if (!force && choice()) return;
    var old = document.getElementById("ps-hinweis"); if (old) old.remove();
    var b = document.createElement("div"); b.id = "ps-hinweis"; b.setAttribute("role", "dialog"); b.setAttribute("aria-label", "Hinweis zu Cookies und Reichweitenmessung");
    b.innerHTML = '<p><b>Keine Cookies.</b> <span class="lang">Diese Seite setzt keine Cookies. Zur Verbesserung der Inhalte zählen</span><span class="kurz"> Wir zählen</span><span class="lang"> wir</span> Aufrufe und Wiedergaben anonym<span class="lang">, ohne Cookies und</span> ohne Speicherung Ihrer IP-Adresse. Mehr dazu im <a href="/datenschutz">Datenschutz</a>.</p><div><button type="button" class="ok">Okay</button><button type="button" class="no">Nicht zählen</button></div>';
    document.body.appendChild(b);
    b.querySelector(".ok").onclick = function () { setChoice("ja"); b.remove(); };
    b.querySelector(".no").onclick = function () { setChoice("nein"); b.remove(); };
  }
  function ready(f) { if (document.readyState !== "loading") f(); else document.addEventListener("DOMContentLoaded", f); }
  ready(function () {
    banner(false);
    var l = document.getElementById("ps-priv"); if (l) l.addEventListener("click", function (e) { e.preventDefault(); banner(true); });
  });
  if (nav.doNotTrack === "1" || nav.globalPrivacyControl || choice() === "nein") return;
  var path = location.pathname, t0 = Date.now(), vis = 0, vsince = document.hidden ? 0 : Date.now(), maxScroll = 0, left = false;
  function send(o) {
    o.path = o.path || path;
    var s = JSON.stringify(o);
    try { if (nav.sendBeacon && nav.sendBeacon("/api/ev", new Blob([s], { type: "text/plain" }))) return; } catch (e) {}
    try { fetch("/api/ev", { method: "POST", body: s, keepalive: true, headers: { "Content-Type": "text/plain" } }); } catch (e) {}
  }
  var q = new URLSearchParams(location.search);
  send({ k: "view", ref: document.referrer || "", utm: q.get("utm_source") || q.get("utm_campaign") || "" });

  function visibleSecs() { return Math.round((vis + (vsince ? Date.now() - vsince : 0)) / 1000); }
  function scrollPct() {
    var d = document.documentElement, h = d.scrollHeight - window.innerHeight;
    var p = h <= 0 ? 100 : Math.round(100 * (window.scrollY || d.scrollTop) / h);
    if (p > maxScroll) maxScroll = Math.min(100, p);
  }
  window.addEventListener("scroll", scrollPct, { passive: true }); scrollPct();
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) { if (vsince) { vis += Date.now() - vsince; vsince = 0; } flushAll(); }
    else vsince = Date.now();
  });
  function leave() { if (left) return; left = true; scrollPct(); send({ k: "leave", v: Math.min(visibleSecs(), 3600), w: maxScroll }); flushAll(); }
  window.addEventListener("pagehide", leave);

  /* Audio: Start einmal je Seitenaufruf, Fortschritt bei 25/50/75/100 %, gehörte Sekunden */
  var st = new WeakMap();
  function srcOf(a) {
    var u = a.currentSrc || a.getAttribute("src") || "", m = u.match(/\/media\/([^/]+\/[^/?#]+?)(?:\.mp3)?(?:[?#].*)?$/);
    return m ? m[1] : "";
  }
  function state(a) { var s = st.get(a); if (!s) { s = { played: false, last: 0, heard: 0, marks: {} }; st.set(a, s); } return s; }
  function flush(a) { var s = state(a); if (s.heard >= 1) { send({ k: "listen", v: Math.round(s.heard), src: srcOf(a) }); s.heard = 0; } }
  function flushAll() { document.querySelectorAll("audio").forEach(flush); }
  document.addEventListener("play", function (e) {
    var a = e.target; if (!a || a.tagName !== "AUDIO") return;
    var s = state(a); s.last = a.currentTime;
    if (!s.played) { s.played = true; send({ k: "play", src: srcOf(a), l: "web" }); }
  }, true);
  document.addEventListener("timeupdate", function (e) {
    var a = e.target; if (!a || a.tagName !== "AUDIO" || a.paused) return;
    var s = state(a), d = a.currentTime - s.last;
    if (d > 0 && d < 2) s.heard += d;
    s.last = a.currentTime;
    if (a.duration > 0) {
      var p = 100 * a.currentTime / a.duration;
      [25, 50, 75].forEach(function (m) { if (p >= m && !s.marks[m]) { s.marks[m] = 1; send({ k: "progress", v: m, src: srcOf(a) }); } });
    }
  }, true);
  document.addEventListener("pause", function (e) { if (e.target && e.target.tagName === "AUDIO") flush(e.target); }, true);
  document.addEventListener("ended", function (e) {
    var a = e.target; if (!a || a.tagName !== "AUDIO") return;
    var s = state(a); if (!s.marks[100]) { s.marks[100] = 1; send({ k: "progress", v: 100, src: srcOf(a) }); }
    flush(a);
  }, true);

  /* Klicks */
  function qid(el) { var b = el.closest && el.closest("#fb[data-qid],#bestellen[data-qid]"); if (b) return b.getAttribute("data-qid");
    var f = el.closest && el.closest("details.faq"); return f && f.id ? f.id.replace(/^f-/, "") : ""; }
  document.addEventListener("click", function (e) {
    var t = e.target; if (!t || !t.closest) return;
    var b = t.closest(".probe");
    if (b) {
      var m = (b.getAttribute("data-src") || "").match(/\/media\/([^/]+\/[^/?#]+?)(?:\.mp3)?$/);
      send({ k: "click", l: "frage-probe:" + qid(b) });
      if (m && !b.classList.contains("playing")) send({ k: "play", src: m[1], l: "probe" });
      return;
    }
    var sum = t.closest("details.faq > summary");
    if (sum && !sum.parentNode.open) { send({ k: "click", l: "frage-auf:" + qid(sum) }); return; }
    var a = t.closest("a"); if (!a) { if (t.closest("#fq-mic")) send({ k: "click", l: "sprache" }); return; }
    var href = a.getAttribute("href") || "", ev = a.getAttribute("data-ev");
    if (ev) { send({ k: "click", l: ev }); return; }
    if (a.classList.contains("share") && qid(a)) { send({ k: "click", l: "frage-teilen:" + qid(a) }); return; }
    if (a.classList.contains("play") && qid(a)) { send({ k: "click", l: "frage-folge:" + qid(a) }); return; }
    if (a.closest(".pubdock")) { send({ k: "click", l: href.indexOf("mailto:") === 0 ? "dock-frage" : "dock-keynote" }); return; }
    if (href.indexOf("mailto:") === 0) { send({ k: "click", l: "mailto" }); return; }
    if (href.indexOf("tel:") === 0) { send({ k: "click", l: "tel" }); return; }
    try { var u = new URL(href, location.href); if (u.host !== location.host && /^https?:$/.test(u.protocol)) send({ k: "click", l: ("ext:" + u.hostname).slice(0, 110) }); } catch (x) {}
  }, true);
  document.addEventListener("ps-bestellt", function (e) { send({ k: "click", l: "frage-bestellen:" + (e.detail || "") }); });
  document.addEventListener("submit", function (e) { if (e.target && e.target.id === "chat-form") send({ k: "click", l: "ki-frage" }); }, true);
})();
