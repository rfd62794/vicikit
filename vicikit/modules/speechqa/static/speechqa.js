// Upload a recording for local scoring (raw body; CSRF in a header). External file because the dashboard CSP forbids inline scripts.
document.addEventListener('DOMContentLoaded', function () {
  var form = document.getElementById('sq-up');
  if (!form) return;
  form.addEventListener('submit', async function (e) {
    e.preventDefault();
    var f = document.getElementById('sq-file').files[0];
    if (!f) return;
    var msg = document.getElementById('sq-msg');
    msg.textContent = 'Transcribing\u2026 (about 10 s for a short call)';
    var qs = new URLSearchParams({filename: f.name, agent: document.getElementById('sq-agent').value,
                                  list_type: document.getElementById('sq-lt').value});
    var r = await fetch(form.dataset.url + '?' + qs, {method: 'POST', body: f,
      headers: {'X-CSRF-Token': form.dataset.csrf, 'Content-Type': 'application/octet-stream'}});
    var j = await r.json();
    if (r.ok) { location = j.url; } else { msg.textContent = j.error || ('failed ' + r.status); }
  });
});
