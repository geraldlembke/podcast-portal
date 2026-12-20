(function () {
  var box = document.getElementById("chat"); if (!box) return;
  var log = document.getElementById("chat-log"), form = document.getElementById("chat-form"),
      input = document.getElementById("chat-q"), go = document.getElementById("chat-go"), sug = document.getElementById("chat-sug");
  var history = [], busy = false;
  var suggestions = []; try { suggestions = JSON.parse(box.getAttribute("data-suggest") || "[]"); } catch (e) {}

  function el(tag, cls, text) { var n = document.createElement(tag); if (cls) n.className = cls; if (text) n.textContent = text; return n; }

  function richText(parent, text, sources) {
    var map = {}; (sources || []).forEach(function (s) { map[s.n] = s; });
    text.split(/\n{2,}/).forEach(function (para) {
      var p = el("p");
      para.split(/(\*\*[^*]+\*\*|\[\d+\])/).forEach(function (part) {
        if (!part) return;
        var m;
        if ((m = part.match(/^\*\*([^*]+)\*\*$/))) { p.appendChild(el("strong", null, m[1])); }
        else if ((m = part.match(/^\[(\d+)\]$/))) {
          var s = map[m[1]];
          if (s) { var a = el("a", "chat-ref", m[1]); a.href = s.url; a.title = s.episode + " ab " + s.time; p.appendChild(a); }
        } else { p.appendChild(document.createTextNode(part)); }
      });
      parent.appendChild(p);
    });
  }

  function addUser(t) { var m = el("div", "msg user"); m.appendChild(el("div", "bubble", t)); log.appendChild(m); m.scrollIntoView({block: "nearest"}); }

  function addBot(res) {
    var m = el("div", "msg bot"), b = el("div", "bubble"); richText(b, res.answer || "Dazu habe ich in den Gesprächen nichts gefunden.", res.sources); m.appendChild(b);
    if (res.sources && res.sources.length) {
      var src = el("div", "chat-src"); src.appendChild(el("strong", null, "Fundstellen"));
      var ul = el("ul");
      res.sources.forEach(function (s) {
        var li = el("li"); li.appendChild(el("span", "chat-ref", s.n));
        var a = el("a"); a.href = s.url;
        a.appendChild(el("strong", null, s.podcast)); a.appendChild(document.createTextNode(" · " + s.date + " · Folge „" + s.episode + "“"));
        li.appendChild(a);
        var k = el("div", "chat-chap", (s.chapter ? "Kapitel „" + s.chapter + "“ · " : "Folgenbeschreibung · ") + (s.time !== "0:00" ? "ab " + s.time : ""));
        li.appendChild(k); ul.appendChild(li);
      });
      src.appendChild(ul); m.appendChild(src);
    }
    if (res.cards && res.cards.length) {
      var cards = el("div", "chat-cards");
      res.cards.forEach(function (c) {
        var a = el("a", "chat-card"); a.href = c.url;
        if (c.cover) { var i = el("img"); i.src = c.cover; i.alt = ""; i.width = 56; i.height = 56; i.loading = "lazy"; a.appendChild(i); }
        var d = el("div"); d.appendChild(el("strong", null, c.title)); d.appendChild(el("span", "mut", c.podcast)); a.appendChild(d); cards.appendChild(a);
      });
      m.appendChild(cards);
    }
    log.appendChild(m); m.scrollIntoView({block: "nearest"});
  }

  function addNote(t, cls) { var m = el("div", "msg bot"); m.appendChild(el("div", "bubble " + (cls || ""), t)); log.appendChild(m); m.scrollIntoView({block: "nearest"}); return m; }

  function setSug(list) {
    sug.textContent = "";
    (list || []).slice(0, 4).forEach(function (q) {
      var b = el("button", "chip", q); b.type = "button"; b.addEventListener("click", function () { ask(q); }); sug.appendChild(b);
    });
  }

  function ask(q) {
    q = (q || "").trim(); if (!q || busy) return;
    busy = true; go.disabled = true; input.value = ""; addUser(q); setSug([]);
    var wait = addNote("Ich suche in den Gesprächen …", "wait");
    function send(attempt) {
      return fetch("/api/chat", {method: "POST", headers: {"Content-Type": "application/json"}, keepalive: false,
          body: JSON.stringify({question: q, history: history})})
        .then(function (r) { return r.json().then(function (j) { return {ok: r.ok, j: j}; }); })
        .catch(function (err) {
          // Auf dem Handy bricht die Verbindung bei langen Antworten manchmal ab: einmal automatisch wiederholen
          if (attempt < 1) { return new Promise(function (res) { setTimeout(res, 1200); }).then(function () { return send(attempt + 1); }); }
          throw err;
        });
    }
    function clean(raw) {
      return raw.replace(/\n?\s*FOLGEFRAGEN:[\s\S]*$/, "").replace(/\[\d+\]/g, "").replace(/\*\*/g, "");
    }
    function sendStream() {
      return fetch("/api/chat/stream", {method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({question: q, history: history})}).then(function (r) {
        var ct = r.headers.get("content-type") || "";
        if (!r.body || ct.indexOf("text/event-stream") < 0) {  // Fehlermeldung als JSON oder kein Streaming möglich
          return r.json().then(function (j) { return {ok: r.ok, j: j}; });
        }
        var reader = r.body.getReader(), dec = new TextDecoder(), buf = "", raw = "", live = null, result = null;
        function show() {
          if (!live) { wait.remove(); live = el("div", "msg bot"); var b = el("div", "bubble"); b.style.whiteSpace = "pre-wrap"; live.appendChild(b); log.appendChild(live); }
          live.firstChild.textContent = clean(raw); live.scrollIntoView({block: "nearest"});
        }
        function handle(block) {
          var line = block.split("\n").filter(function (l) { return l.indexOf("data:") === 0; })[0]; if (!line) return;
          var ev; try { ev = JSON.parse(line.slice(5).trim()); } catch (e) { return; }
          if (ev.t === "delta") { raw += ev.x; show(); }
          else if (ev.t === "done") { result = {ok: true, j: ev}; }
          else if (ev.t === "error") { result = {ok: false, j: {error: ev.error}}; }
        }
        function pump() {
          return reader.read().then(function (s) {
            if (s.done) { return; }
            buf += dec.decode(s.value, {stream: true});
            var parts = buf.split("\n\n"); buf = parts.pop(); parts.forEach(handle);
            return pump();
          });
        }
        return pump().then(function () {
          if (buf) handle(buf);
          if (live) live.remove();
          if (!result) throw new Error("abgebrochen");
          return result;
        });
      });
    }
    function sendAny() {
      return sendStream().catch(function () { return send(0); });  // ohne Streaming oder bei Abbruch wie bisher fragen
    }
    sendAny()
      .then(function (x) {
        wait.remove();
        if (!x.ok) { addNote(x.j.error || "Das hat leider nicht geklappt.", "err"); setSug(suggestions); return; }
        history.push({role: "user", content: q}, {role: "assistant", content: x.j.answer});
        history = history.slice(-6);
        addBot(x.j); setSug(x.j.followups && x.j.followups.length ? x.j.followups : suggestions);
      })
      .catch(function () { wait.remove(); addNote("Die Verbindung hat nicht geklappt. Bitte versuche es noch einmal.", "err"); setSug(suggestions); })
      .then(function () { busy = false; go.disabled = false; input.focus(); });
  }

  form.addEventListener("submit", function (e) { e.preventDefault(); ask(input.value); });
  setSug(suggestions);
})();
