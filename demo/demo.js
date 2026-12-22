// Online demo only: answers the console's API calls in the browser from the
// synthetic fixtures. Nothing is sent anywhere and nothing can be changed.
// This file is never part of an installation.
(function () {
  'use strict';
  const fixtures = window.FortiLensFixtures.create(Date.now());
  // The Firewall dashboard page, which stands in for Grafana.
  const DASHBOARD = 'grafana.html';
  const original = window.fetch.bind(window);
  const json = (status, payload) => new Response(JSON.stringify(payload), {status, headers: {'Content-Type': 'application/json'}});
  const readOnly = {
    error: 'demo_read_only',
    message: 'This online demo uses synthetic data and is read-only. Install FortiLens to connect your own FortiGate.',
  };

  window.fetch = function (input, init) {
    const url = new URL(typeof input === 'string' ? input : input.url, location.href);
    if (url.origin !== location.origin || !url.pathname.includes('/api/')) return original(input, init);
    const method = ((init && init.method) || (typeof input === 'string' ? 'GET' : input.method) || 'GET').toUpperCase();
    // A report preview sends nothing, so the demo answers it; every other write is refused.
    if (method === 'POST' && url.pathname.endsWith('/api/notifications/preview')) {
      let kind = 'daily';
      try {kind = JSON.parse((init && init.body) || '{}').kind || kind;} catch (error) { /* keep the daily summary */ }
      return Promise.resolve(json(200, fixtures.preview(kind)));
    }
    if (method !== 'GET') return Promise.resolve(json(403, readOnly));
    const answer = fixtures.respond(url, {dashboard: DASHBOARD, jitter: 0.85 + Math.random() * 0.3});
    return Promise.resolve(answer ? json(answer.status, answer.payload) : json(404, {error: 'not_found', message: 'This view is not part of the online demo.'}));
  };

  if (window.top !== window) return;
  // The management service names the first embedded view in its HTML; a static
  // site cannot, so the demo does the same right after the frame is parsed.
  // Every embedded view needs an entry here, or loading it directly reloads once
  // and then builds the frame itself.
  const initialViews = {
    devices: 'console/devices.html#overview', vlans: 'console/vlans.html#overview', reports: 'console/reports.html#reports',
    applications: 'console/applications.html#applications', websites: 'console/websites.html#websites', people: 'console/people.html#people', live: 'console/live.html#live',
    wan: 'console/index.html#wan', quality: 'console/index.html#quality', monitoring: DASHBOARD,
  };
  window.FortiLensDemoInitialView = function () {
    const view = new URL(location.href).searchParams.get('view');
    const frame = document.getElementById('console-frame');
    if (frame && Object.prototype.hasOwnProperty.call(initialViews, view)) {
      frame.dataset.initialView = view;
      frame.src = initialViews[view];
    }
  };

  // What each page answers, and its section in the console guide.
  const GUIDE = 'https://github.com/Rafattitas/fortilens/blob/main/docs/getting-started/CONSOLE_GUIDE.md#';
  const pages = {
    home: ['Is anything wrong? Link state, newest log, usage today and running services on one screen.', 'overview'],
    live: ['Who is using the Internet right now, by device, application, segment and line. Select a line to see who fills it.', 'live-usage'],
    wan: ['Which line is down, losing packets or full, when it happened, what each line carried and who used it.', 'internet-links'],
    monitoring: ['The native Grafana dashboard of an installation: firewall load, link quality and interface traffic over time.', 'firewall-dashboard'],
    devices: ['Which device used the most, from the logs received. Select a device to see its daily and monthly history.', 'devices'],
    people: ['Which person used the most, when the FortiGate knows who signed in. Select a person to see their devices.', 'people'],
    vlans: ['How much each VLAN or interface used. Segments that sent no logs are listed too.', 'segments'],
    applications: ['Which applications used the Internet, and which devices used them.', 'applications'],
    websites: ['Which websites used the Internet, and which devices visited them. Off until enabled in an installation.', 'websites'],
    reports: ['Totals for a period: the largest consumers and the usage per segment.', 'reports'],
    quality: ['Why a figure looks low: records received, processed, pending and excluded.', 'data-quality'],
    alerts: ['What is wrong now, and every alert sent to Telegram or email with its delivery.', 'system'],
    diagnostics: ['Whether FortiLens itself works: services, storage and read-only checks that say what to do.', 'system'],
    settings: ['How an installation is configured. Changes are reviewed before they apply; this demo saves nothing.', 'system'],
  };

  // A small, dismissible label so nobody mistakes the demo for a live
  // installation. It also says what the open page answers.
  const label = () => {
    const box = document.createElement('aside');
    box.id = 'demo-label';
    box.setAttribute('aria-label', 'About this demo');
    box.innerHTML = '<div><strong>Online demo</strong><span>Synthetic data. Read-only.</span>' +
      '<a href="https://github.com/Rafattitas/fortilens" rel="noopener">Get FortiLens</a>' +
      '<button type="button" aria-label="Hide demo label">×</button></div>' +
      '<p><span></span> <a rel="noopener">Read the guide</a></p>';
    const explain = () => {
      const [text, section] = pages[location.hash.slice(1)] || pages.home;
      box.querySelector('p span').textContent = text;
      box.querySelector('p a').href = GUIDE + section;
    };
    const style = document.createElement('style');
    style.textContent = '#demo-label{position:fixed;right:16px;bottom:40px;z-index:50;max-width:min(430px,calc(100vw - 32px));' +
      'padding:8px 10px 8px 14px;border:1px solid var(--line,#c7cecd);border-radius:6px;background:var(--panel,#f3f5f4);' +
      'color:var(--ink,#14191b);font-size:13px;line-height:1.45;box-shadow:0 4px 16px rgba(0,0,0,.18)}' +
      '#demo-label div{display:flex;gap:10px;align-items:center;white-space:nowrap}#demo-label p{margin:4px 0 2px}' +
      '#demo-label span{color:var(--sub,#4a5559)}#demo-label a{color:var(--acc,#0c5a70);font-weight:600}' +
      '#demo-label button{margin-left:auto;border:0;background:none;color:var(--sub,#4a5559);font-size:18px;line-height:1;cursor:pointer;padding:0 4px}' +
      '@media (max-width:640px){#demo-label div span,#demo-label p{display:none}}';
    explain();
    window.addEventListener('hashchange', explain);
    box.querySelector('button').addEventListener('click', () => {
      window.removeEventListener('hashchange', explain);
      box.remove();
    });
    document.head.appendChild(style);
    document.body.appendChild(box);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', label); else label();
})();
