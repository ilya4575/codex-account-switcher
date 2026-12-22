/* Codex Account Switcher — in-app login autofill/automation.
 * Injected via CDP Page.addScriptToEvaluateOnNewDocument, so it survives every
 * navigation of the OAuth flow (auth.openai.com, accounts.google.com, phone step).
 * Talks to the host through the __ddLoginSend binding; the host answers with
 * window.__ddLoginReply({type,value}).
 */
(function () {
  if (window.__ddLoginInstalled) return;
  window.__ddLoginInstalled = true;

  var creds = window.__ddCreds || {};
  var S = {
    email: false, password: false, googleEmail: false, googlePassword: false,
    googleClicked: false, phoneAsked: false, codeAsked: false,
    captcha: false, blocked: false, lastClick: 0, lastClickKey: ''
  };

  function send(obj) {
    try { if (typeof window.__ddLoginSend === 'function') window.__ddLoginSend(JSON.stringify(obj)); } catch (e) {}
  }
  function q(sel) { try { return document.querySelector(sel); } catch (e) { return null; } }
  function qa(sel) { try { return Array.prototype.slice.call(document.querySelectorAll(sel)); } catch (e) { return []; } }
  function text(el) { return ((el && (el.innerText || el.textContent)) || '').trim(); }
  function byText(sel, re) { var els = qa(sel); for (var i = 0; i < els.length; i++) { if (re.test(text(els[i]))) return els[i]; } return null; }

  function setVal(el, val) {
    if (!el) return false;
    try {
      var proto = Object.getPrototypeOf(el);
      var desc = Object.getOwnPropertyDescriptor(proto, 'value');
      if (desc && desc.set) desc.set.call(el, val); else el.value = val;
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    } catch (e) { try { el.value = val; } catch (e2) {} return false; }
  }

  function click(el) {
    if (!el) return;
    try { el.scrollIntoView({ block: 'center' }); } catch (e) {}
    try { el.click(); } catch (e) {}
  }

  function clickOnce(key, el) {
    if (!el) return false;
    var t = Date.now();
    if (key === S.lastClickKey && t - S.lastClick < 2500) return false;
    S.lastClickKey = key; S.lastClick = t;
    click(el);
    return true;
  }

  window.__ddLoginReply = function (payload) {
    try {
      var p = typeof payload === 'string' ? JSON.parse(payload) : payload;
      if (p.type === 'phone' && p.value) window.__ddPhone = String(p.value);
      if (p.type === 'code' && p.value) window.__ddCode = String(p.value);
      if (p.type === 'manual') { window.__ddManual = true; }
    } catch (e) {}
  };

  function isCaptcha(bodyText) {
    return bodyText.indexOf('verify you are human') >= 0 ||
      bodyText.indexOf('are you a robot') >= 0 ||
      bodyText.indexOf('verify you are a human') >= 0 ||
      !!q('iframe[src*="arkose"]') || !!q('iframe[title*="challenge"]') ||
      !!q('#challenge-form') || !!q('[data-testid="captcha"]');
  }

  function isGoogleBlocked(bodyText) {
    return bodyText.indexOf('this browser or app may not be secure') >= 0 ||
      bodyText.indexOf("couldn't sign you in") >= 0 ||
      bodyText.indexOf('disallowed_useragent') >= 0 ||
      bodyText.indexOf('this browser may not be secure') >= 0;
  }

  function submitFor(step) {
    var btn = byText('button[type="submit"], button, [role="button"]',
      /^(continue|next|verify|submit|sign in|log in|continue with|next step|далее|войти|продолжить)$/i);
    if (!btn) btn = q('button[type="submit"]');
    return clickOnce(step, btn);
  }

  function tick() {
    try {
      var bt = (document.body ? document.body.innerText : '').toLowerCase();

      if (!S.blocked && isGoogleBlocked(bt)) { S.blocked = true; send({ type: 'google_blocked' }); return; }
      if (!S.captcha && isCaptcha(bt)) { S.captcha = true; send({ type: 'captcha' }); return; }

      // OpenAI / generic email step
      var email = q('input[type="email"], input[name="email"], #email-input, input[autocomplete="username"]');
      if (email && !S.email && creds.email) {
        setVal(email, creds.email); S.email = true; send({ type: 'filled_email' });
        submitFor('email'); return;
      }

      // OpenAI password step
      var pw = q('input[type="password"]');
      if (pw && !S.password && creds.password) {
        setVal(pw, creds.password); S.password = true; send({ type: 'filled_password' });
        submitFor('password'); return;
      }

      // Google path — click the provider button once
      if (creds.mode === 'google' && !S.googleClicked) {
        var g = byText('button, a, div[role="button"]', /google/i);
        if (g && /google/i.test(text(g))) { S.googleClicked = true; click(g); send({ type: 'clicked_google' }); return; }
      }

      // Google identifier / password pages (accounts.google.com)
      if (creds.mode === 'google' && /accounts\.google\.com/.test(location.host)) {
        var gEmail = q('input[type="email"]');
        if (gEmail && !S.googleEmail && creds.google_email) {
          setVal(gEmail, creds.google_email); S.googleEmail = true; send({ type: 'filled_google_email' });
          clickOnce('g-email-next', q('#identifierNext, button')); return;
        }
        var gPw = q('input[type="password"]');
        if (gPw && !S.googlePassword && creds.google_password) {
          setVal(gPw, creds.google_password); S.googlePassword = true; send({ type: 'filled_google_password' });
          clickOnce('g-pw-next', q('#passwordNext, button')); return;
        }
      }

      // Phone verification
      var phone = q('input[type="tel"], input[name="phone"], input[autocomplete="tel"], input[inputmode="tel"]');
      if (phone) {
        if (!S.phoneAsked) { S.phoneAsked = true; send({ type: 'need_phone' }); }
        if (window.__ddPhone && phone.value !== window.__ddPhone) {
          setVal(phone, window.__ddPhone); send({ type: 'filled_phone' });
          submitFor('phone'); return;
        }
      }

      // SMS / OTP code
      var code = q('input[autocomplete="one-time-code"], input[name="code"], input[inputmode="numeric"], input[name="otp"]');
      if (code) {
        if (!S.codeAsked) { S.codeAsked = true; send({ type: 'need_code' }); }
        if (window.__ddCode && code.value !== window.__ddCode) {
          setVal(code, window.__ddCode); send({ type: 'filled_code' });
          submitFor('code'); return;
        }
      }
    } catch (e) {}
  }

  setInterval(tick, 500);
  send({ type: 'installed' });
})();
