'use strict';
// Campus sites that keep their own session behind WebVPN and need a sign-in
// hop before their pages answer.  The hops mirror OneTHU info-lib: the
// registrar (zhjw.cic, HTTP only) is entered by portal roaming; the dorm site
// (myhome, HTTP only) by the identity form of its registered application.
// A read that comes back signed out runs the hop once and retries.
const crypto = require('node:crypto');

const KEY = Buffer.from('wrdvpnisthebest!');

const HOSTS = Object.freeze({
  'zhjw.cic.tsinghua.edu.cn': Object.freeze({
    kind: 'roaming',
    // Portal application "课表"; any registrar app establishes the session.
    roaming_id: '287C0C6D90ABB364CD5FDF1495199962',
    signedOut(path, body) {
      if (/\/sso_fail\.jsp$/i.test(path) || /\/j_acegi_login\.do$/i.test(path)) return true;
      if (/j_acegi_security_check|name=["']?j_password/i.test(body)) return true;
      // Timetable JSONP endpoints answer `m([...])` only when signed in.
      return /\/jxmh_out\.do$/i.test(path) && !/^\s*m\(/.test(body);
    },
  }),
  'myhome.tsinghua.edu.cn': Object.freeze({
    kind: 'id_form',
    url: 'https://id.tsinghua.edu.cn/do/off/ui/auth/login/form/0a993de7e533cd43a594459abdcab27d/1',
    signedOut(path, body) {
      return /LoginCtrl1_txtUserName/.test(body);
    },
  }),
});

// Hostname behind a WebVPN tunnel URL (/http/<hash>/ or /https-8443/<hash>/),
// or the plain hostname for a direct URL.  Unparsable input gives ''.
function targetHost(input) {
  let u;
  try { u = new URL(input); } catch { return ''; }
  if (u.hostname !== 'webvpn.tsinghua.edu.cn') return u.hostname;
  const m = /^\/https?(?:-\d{1,5})?\/([0-9a-f]+)(?:\/|$)/i.exec(u.pathname);
  if (!m || !m[1].startsWith(KEY.toString('hex')) || m[1].length % 2) return '';
  try {
    const d = crypto.createDecipheriv('aes-128-cfb', KEY, KEY);
    return d.update(Buffer.from(m[1].slice(32), 'hex')).toString('utf8');
  } catch { return ''; }
}

// Path of the target page with the tunnel prefix removed.
function targetPath(input) {
  let u;
  try { u = new URL(input); } catch { return ''; }
  if (u.hostname !== 'webvpn.tsinghua.edu.cn') return u.pathname;
  return u.pathname.replace(/^\/https?(?:-\d{1,5})?\/[0-9a-f]+/i, '') || '/';
}

// The sign-in hop a response needs, or null when it is not a known signed-out
// answer of a registered host.
function signInHop(finalUrl, body) {
  const host = targetHost(finalUrl);
  const entry = Object.prototype.hasOwnProperty.call(HOSTS, host) ? HOSTS[host] : null;
  if (!entry || !entry.signedOut(targetPath(finalUrl), String(body || ''))) return null;
  return { host, ...entry };
}

module.exports = { HOSTS, targetHost, targetPath, signInHop };
