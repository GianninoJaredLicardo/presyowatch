/*
 * Keeps an eye on the signed-in account while a page is open.
 * If an administrator disables (or the LGU suspends) the account, the server signs it out
 * and this shows a pop-up explaining why, then goes to the login page — no click needed.
 */
(function () {
  var script = document.currentScript;
  var STATUS = script && script.dataset.status;
  if (!STATUS) return;
  var CHECK_MS = 60000;  // each check reads the account once; keep it light on the database quota
  var shown = false;

  var ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return ESC[c]; }); }

  function signedOut(d) {
    if (shown) return;
    shown = true;
    var go = function () { location.href = d.redirect || "/login"; };
    var secs = 10;
    var wrap = document.createElement("div");
    wrap.className = "acct-out";
    wrap.setAttribute("role", "alertdialog");
    wrap.setAttribute("aria-modal", "true");
    wrap.setAttribute("aria-labelledby", "acctOutTitle");
    wrap.innerHTML =
      '<div class="acct-out-card">'
      + '<span class="acct-out-icon"><i class="fa-solid fa-user-lock"></i></span>'
      + '<h5 id="acctOutTitle">' + esc(d.title || "Signed out") + "</h5>"
      + "<p>" + esc(d.message || "You have been signed out.") + "</p>"
      + '<button type="button" class="btn-pw btn-block acct-out-ok">OK</button>'
      + '<small class="acct-out-timer">Going to the login page in <b>' + secs + "</b>s</small>"
      + "</div>";
    document.body.appendChild(wrap);
    document.body.classList.add("acct-out-open");
    var btn = wrap.querySelector(".acct-out-ok");
    btn.addEventListener("click", go);
    btn.focus();
    var timer = wrap.querySelector(".acct-out-timer b");
    var t = setInterval(function () {
      secs -= 1;
      timer.textContent = secs;
      if (secs <= 0) { clearInterval(t); go(); }
    }, 1000);
  }
  window.PWSignedOut = signedOut;

  function check() {
    if (shown || document.hidden) return;
    fetch(STATUS, { headers: { Accept: "application/json" }, credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return r.json().catch(function () { return null; }); })
      .then(function (d) {
        if (!d) return;
        if (d.signed_out) signedOut(d);
        else if (d.active === false) location.reload();  // signed out elsewhere: the server takes it from here
      })
      .catch(function () {});
  }

  setInterval(check, CHECK_MS);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) check(); });
  window.addEventListener("focus", check);
})();
