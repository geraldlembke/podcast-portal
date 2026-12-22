/* Hörprobe und "Frage als eigenen Podcast bestellen" (Fragenseite und Einzelseite einer Frage) */
(function () {
  function $(id) { return document.getElementById(id); }

  /* Hörprobe: spielt die Stelle der Antwort etwa 40 Sekunden lang */
  var pa = new Audio(), cur = null, start = 0, stopAt = 0; pa.preload = "none";
  function pstop() { pa.pause(); if (cur) { cur.classList.remove("playing"); cur.querySelector(".lbl").textContent = "Hörprobe"; } cur = null; }
  pa.addEventListener("loadedmetadata", function () { if (Math.abs(pa.currentTime - start) > 1) pa.currentTime = start; });
  document.addEventListener("click", function (e) {
    var b = e.target.closest(".probe"); if (!b) return;
    if (cur === b) { pstop(); return; }
    pstop(); cur = b; start = parseFloat(b.dataset.t) || 0; stopAt = start + 40;
    b.classList.add("playing"); b.querySelector(".lbl").textContent = "Pause";
    pa.src = b.dataset.src + "#t=" + start;
    var p = pa.play(); if (p && p.catch) p.catch(pstop);  // direkt beim Antippen starten, sonst sperrt das iPhone den Ton
  });
  pa.addEventListener("timeupdate", function () { if (cur && pa.currentTime >= stopAt) pstop(); });
  pa.addEventListener("ended", pstop);

  var box = $("fb"); if (!box) return;
  var more = $("fb-more"), ans = $("fb-ans");
  /* Auf dem Handy nur drei Zeilen Antwort, damit das Bestellfeld sichtbar bleibt */
  function clamp() { ans.classList.add("clamp"); more.setAttribute("aria-expanded", "false"); more.hidden = false; more.hidden = !(ans.scrollHeight > ans.clientHeight + 4); }
  more.addEventListener("click", function () { ans.classList.remove("clamp"); more.hidden = true; more.setAttribute("aria-expanded", "true"); });
  if (!box.hidden) clamp();
  var form = $("fb-form"), sent = false;

  function say(t, err) { var m = $("fb-msg"); m.textContent = t; m.className = "fb-msg" + (err ? " err" : ""); }

  /* Kasten aus einer Frage der Liste füllen: gilt für jede vorhandene und jede neue Frage */
  function show(el) {
    pstop();
    var card = el.classList.contains("faq"), probe = card ? el.querySelector(".probe") : el;
    var full = card ? el.querySelector("a.play:not(.share)") : el.querySelector("a");
    var title = card ? el.querySelector("h3").textContent : full.textContent;
    var answer = card ? el.querySelector(".ans").textContent : "";
    box.setAttribute("data-qid", el.id.replace(/^f-/, ""));
    $("fb-title").textContent = title;
    $("fb-ans").textContent = answer; $("fb-ans").hidden = !answer;
    var b = box.querySelector(".probe"); b.dataset.src = probe.dataset.src; b.dataset.t = probe.dataset.t;
    $("fb-full").href = full.getAttribute("href"); $("fb-full").textContent = "▶ Ganze Folge ab " + probe.dataset.time;
    if (form) {
      $("fb-q").value = title;
      if (sent) { sent = false; $("fb-send").disabled = false; $("fb-send").hidden = false; say(""); $("fb-prog").hidden = true; }
    }
    box.hidden = false;
    clamp();
    box.scrollIntoView({ block: "start" });
    $("fb-title").focus({ preventScroll: true });
  }
  function fromHash() {
    if (!/^#f-\w+$/.test(location.hash)) return;
    var el = document.querySelector(".faq" + location.hash + ",.oq" + location.hash);
    if (el) show(el);
  }
  if ($("fb-all")) {  // nur auf der Fragenseite
    window.addEventListener("hashchange", fromHash);
    document.addEventListener("click", function (e) {
      var a = e.target.closest("a.order"); if (!a) return;
      if (a.getAttribute("href") === location.hash) { e.preventDefault(); fromHash(); }
    });
    $("fb-all").addEventListener("click", function (e) {
      e.preventDefault(); pstop(); box.hidden = true;
      history.replaceState(null, "", location.pathname + location.search);
      var t = $("top"); if (t) t.scrollIntoView({ block: "start" });
    });
    fromHash();
    /* Der Browser springt nach dem Laden selbst zur Frage in der Liste: danach wieder an den Kasten */
    var up = function () { if (!box.hidden) box.scrollIntoView({ block: "start" }); };
    window.addEventListener("load", function () { setTimeout(up, 60); setTimeout(up, 400); });
    if (document.readyState === "complete") setTimeout(up, 60);
  }

  if (!form) return;
  var mail = $("fb-mail"), send = $("fb-send");
  function follow(tok) {
    if (!tok) return;
    var p = $("fb-prog"), bar = p.querySelector(".ps-bar"), fill = bar.querySelector("i"), n = 0; p.hidden = false;
    (function tick() {
      fetch("/api/audio-status/" + encodeURIComponent(tok), { cache: "no-store" }).then(function (r) { return r.json(); }).then(function (d) {
        fill.style.width = d.percent + "%"; bar.setAttribute("aria-valuenow", d.percent); $("fb-lab").textContent = d.label || "";
        if (d.status === "done" || d.status === "failed" || d.status === "expired" || d.status === "unknown" || ++n > 300) return;
        setTimeout(tick, 3000);
      }).catch(function () { if (++n < 300) setTimeout(tick, 5000); });
    })();
  }
  form.addEventListener("submit", function (e) {
    e.preventDefault();
    var q = $("fb-q"), nl = $("fb-nl"), qid = box.getAttribute("data-qid");
    if (q.value.trim().length < 3) { say("Bitte gib deine Frage ein.", true); q.focus(); return; }
    if (!/^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$/.test(mail.value.trim())) { say("Bitte gib eine gültige E-Mail-Adresse ein.", true); mail.focus(); return; }
    if (!$("fb-consent").checked) { say("Bitte setze noch den Haken beim Datenschutzhinweis.", true); $("fb-consent").focus(); return; }
    send.disabled = true; say("Einen Moment …");
    fetch("/api/audio-auftrag", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question: q.value.trim(), email: mail.value.trim(), consent: true, newsletter: !!(nl && nl.checked), website: $("fb-trap").value }) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        if (!x.ok) { say(x.j.error || "Das hat leider nicht geklappt.", true); send.disabled = false; return; }
        sent = true; send.hidden = true; say("✅ " + (x.j.message || "Danke.") + " Schau gleich in dein Postfach, auch im Spam-Ordner.");
        document.dispatchEvent(new CustomEvent("ps-bestellt", { detail: qid }));
        follow(x.j.job);
      })
      .catch(function () { say("Die Verbindung hat nicht geklappt. Bitte versuche es noch einmal.", true); send.disabled = false; });
  });
})();
