// vicikit dashboard: auto-refresh of the live panel. No inline script (CSP: script-src 'self').
(function () {
  "use strict";
  function startRefresh(el) {
    var url = el.getAttribute("data-refresh-url");
    var secs = parseInt(el.getAttribute("data-refresh-seconds") || "10", 10);
    var state = document.getElementById("refresh-state");
    if (!url || !(secs > 0)) return;
    function tick() {
      if (document.hidden) return;
      el.classList.add("refreshing");
      fetch(url, { credentials: "same-origin", headers: { "X-Requested-With": "fetch" } })
        .then(function (r) {
          if (r.redirected || r.status === 401 || r.status === 403) { window.location.reload(); return null; }
          if (!r.ok) throw new Error("HTTP " + r.status);
          return r.text();
        })
        .then(function (html) {
          if (html === null) return;
          el.innerHTML = html;
          if (state) state.textContent = "updated " + new Date().toLocaleTimeString();
        })
        .catch(function (e) { if (state) state.textContent = "refresh failed (" + e.message + "), retrying"; })
        .then(function () { el.classList.remove("refreshing"); });
    }
    setInterval(tick, secs * 1000);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) tick(); });
  }
  function confirmButtons() {
    document.querySelectorAll("[data-confirm]").forEach(function (b) {
      b.addEventListener("click", function (ev) { if (!window.confirm(b.getAttribute("data-confirm"))) ev.preventDefault(); });
    });
  }
  function autoSubmit() {
    document.querySelectorAll("select[data-autosubmit]").forEach(function (s) {
      s.addEventListener("change", function () { if (s.form) s.form.submit(); });
    });
  }
  document.addEventListener("DOMContentLoaded", function () {
    var live = document.getElementById("live");
    if (live) startRefresh(live);
    confirmButtons();
    autoSubmit();
  });
})();
