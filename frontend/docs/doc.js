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
  if (vals.origin && /^https:\/\/[^\s"<>/]+$/.test(vals.origin)) {
    vals.home = vals.origin + '/home'; vals.privacy = vals.origin + '/privacy'; vals.terms = vals.origin + '/terms';
    var host = vals.origin.replace(/^https:\/\//, '').split(':')[0].split('.');
    vals.domain = 'https://' + host.slice(-2).join('.');   // checked by the https pattern below, shown without it
  }
  document.querySelectorAll('[data-fill]').forEach(function (el) {
    var v = vals[el.getAttribute('data-fill')];
    if (v && /^https:\/\/[^\s"<>]+$/.test(v)) el.textContent = el.getAttribute('data-fill') === 'domain' ? v.slice(8) : v;
  });
})();
