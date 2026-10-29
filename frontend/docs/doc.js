// Fill in this panel's own addresses when the page is opened from the panel
// (channels page passes ?redirect=...&origin=...).  Without them the
// placeholders stay as "https://你的域名/...".
(function () {
  var q = new URLSearchParams(location.search);
  var vals = { redirect: q.get('redirect'), origin: q.get('origin') };
  if (!vals.redirect && location.pathname.indexOf('/static/docs/') === 0) {
    vals.origin = location.protocol + '//' + location.hostname;
    vals.redirect = vals.origin + '/api/v1/oauth/youtube/callback';
  }
  document.querySelectorAll('[data-fill]').forEach(function (el) {
    var v = vals[el.getAttribute('data-fill')];
    if (v && /^https:\/\/[^\s"<>]+$/.test(v)) el.textContent = v;
  });
})();
