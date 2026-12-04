class IncidentBriefing {
  constructor(root) {
    this.root = root;
    this.active = null;
    if (!root.querySelector('style[data-incident-briefing]')) {
      const style = document.createElement('style');
      style.dataset.incidentBriefing = '';
      style.textContent = IncidentBriefing.styles;
      root.append(style);
    }
  }

  node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  }

  // A moment as Discover's own times read it: 24-hour local time ("14:03").
  clock(moment) {
    const pad = number => String(number).padStart(2, '0');
    return `${pad(moment.getHours())}:${pad(moment.getMinutes())}`;
  }

  // How long ago a moment was, counted when the briefing opens, so a report read late still adds up.
  ago(moment) {
    const minutes = Math.round((Date.now() - moment.getTime()) / 60_000);
    if (minutes < 1) return 'just now';
    return minutes === 1 ? '1 minute ago' : `${minutes} minutes ago`;
  }

  // Each moment the report names, as a clock time beside how long ago it was. The service sends the
  // moments themselves, so the time stays right however long after the run began the briefing is read.
  timedFacts(briefing) {
    const noticed = briefing.noticed_at ? new Date(briefing.noticed_at) : new Date(Date.now() - Number(briefing.detected_offset_minutes || 0) * 60_000);
    const facts = [`Noticed at ${this.clock(noticed)} (${this.ago(noticed)}).`];
    for (const fact of briefing.timed_facts || []) {
      const moment = new Date(fact.at);
      if (!Number.isNaN(moment.getTime())) facts.push(String(fact.text).replace('{time}', this.clock(moment)).replace('{ago}', this.ago(moment)));
    }
    return facts;
  }

  modeCopy(mode) {
    return {
      demonstration: {label: 'Demonstration', action: 'Begin demonstration', waiting: 'Demonstration will automatically begin', back: 'Return to the demonstration'},
      guided: {label: 'Guided practice', action: 'Begin guided practice', waiting: 'Guided practice will automatically begin', back: 'Return to guided practice'},
      challenge: {label: 'Challenge', action: 'Begin investigation', waiting: 'Challenge will automatically begin', back: 'Return to the investigation'},
    }[mode] || {label: mode, action: 'Begin investigation', waiting: 'Investigation begins', back: 'Return to the investigation'};
  }

  // `ready` (a promise) holds the briefing in its loading state until Kibana can answer a click: it can be
  // read meanwhile, but its button waits and its countdown has not started. Kibana's start-up scripts
  // keep the page from responding at all while they run, so a live button would seem to do nothing.
  show(briefing, {review = false, ready = null} = {}) {
    if (this.active) return this.active.promise;
    const dialog = this.node('dialog', 'incident-briefing');
    dialog.setAttribute('aria-labelledby', 'incident-briefing-title');
    dialog.setAttribute('aria-describedby', 'incident-briefing-facts');

    const hero = this.node('div', 'briefing-hero');
    const image = this.node('img', 'briefing-hero-image');
    image.src = briefing.graphic;
    image.alt = '';
    image.decoding = 'async';
    hero.append(image);
    const heroShade = this.node('div', 'briefing-hero-shade');
    const source = this.node('div', 'briefing-source');
    const sourceIcon = this.node('span', `briefing-source-icon icon-${briefing.source.icon}`);
    sourceIcon.setAttribute('aria-hidden', 'true');
    const sourceCopy = this.node('span', 'briefing-source-copy');
    sourceCopy.append(
      this.node('strong', '', briefing.source.label),
      this.node('small', '', briefing.source.detail),
    );
    source.append(sourceIcon, sourceCopy);
    const status = this.node('div', 'briefing-status');
    status.append(this.node('span', 'briefing-severity', briefing.severity), this.node('span', 'briefing-state', 'Investigating'));
    heroShade.append(source, status);
    hero.append(heroShade);

    const main = this.node('div', 'briefing-main');
    const eyebrow = this.node('div', 'briefing-eyebrow');
    eyebrow.append(
      this.node('span', '', 'Incoming incident'),
      this.node('span', 'briefing-mode', this.modeCopy(briefing.mode).label),
    );
    const title = this.node('h1', '', briefing.headline);
    title.id = 'incident-briefing-title';

    const triageRequest = (briefing.signals || []).find(signal => /triage request/i.test(signal.label));
    const facts = [
      briefing.summary,
      ...this.timedFacts(briefing),
      briefing.impact,
      ...(triageRequest ? [`${String(triageRequest.value).replace(/\.\s*$/, '')}.`] : []),
    ];
    const factList = this.node('ul', 'briefing-facts');
    factList.id = 'incident-briefing-facts';
    for (const value of facts) {
      const item = this.node('li', 'briefing-fact');
      const text = this.node('p', '');
      // A quoted name, such as the alert rule that fired, is set apart as it is on the coach's cards.
      if (typeof IncidentCoachPanel !== 'undefined') IncidentCoachPanel.fillText(text, value);
      else text.textContent = value;
      item.append(text);
      factList.append(item);
    }
    main.append(eyebrow, title, factList);

    const copy = this.modeCopy(briefing.mode);
    const footer = this.node('footer', 'briefing-footer');
    const timing = this.node('div', 'briefing-timing');
    let seconds;
    let countdownText;
    if (!review) {
      countdownText = this.node('span', 'briefing-countdown-copy');
      seconds = this.node('strong', 'briefing-seconds');
      countdownText.append(document.createTextNode(`${copy.waiting} in `), seconds);
      const timerTrack = this.node('span', 'briefing-timer-track');
      timerTrack.append(this.node('span', 'briefing-timer-fill'));
      timing.append(countdownText, timerTrack);
    }
    const begin = this.node('button', 'briefing-begin', review ? copy.back : copy.action);
    begin.type = 'button';
    footer.classList.toggle('review', review);
    if (!review) footer.append(timing);
    footer.append(begin);
    const loading = !review && Boolean(ready);
    if (loading) {
      footer.classList.add('loading');
      countdownText.hidden = true;
      timing.prepend(this.node('span', 'briefing-loading-copy', 'Preparing Kibana… Read the briefing while it loads.'));
      begin.disabled = true;
      begin.textContent = 'Preparing Kibana…';
    }

    dialog.append(hero, main, footer);
    this.root.append(dialog);

    let resolvePromise;
    const promise = new Promise(resolve => { resolvePromise = resolve; });
    const duration = Math.max(0, Number(briefing.duration_ms) || 30_000);
    let startedAt = Date.now();
    let interval;
    let timeout;
    const updateCountdown = () => {
      const remaining = Math.max(0, duration - (Date.now() - startedAt));
      seconds.textContent = `0:${String(Math.ceil(remaining / 1000)).padStart(2, '0')}`;
    };
    let waiting = loading;
    const dismiss = () => {
      if (dialog.open) dialog.close('continue');
    };
    begin.addEventListener('click', () => { if (!waiting) dismiss(); });
    dialog.addEventListener('cancel', event => {
      event.preventDefault();
      if (!waiting) dismiss();
    });
    dialog.addEventListener('close', () => {
      clearInterval(interval);
      clearTimeout(timeout);
      dialog.remove();
      this.active = null;
      resolvePromise();
    }, {once: true});

    const startCountdown = () => {
      waiting = false;
      startedAt = Date.now();
      updateCountdown();
      interval = setInterval(updateCountdown, 250);
      timeout = setTimeout(dismiss, duration);
      const fill = dialog.querySelector('.briefing-timer-fill');
      // Settle the empty bar (after the loading stripe) before it starts to fill.
      fill.getBoundingClientRect();
      requestAnimationFrame(() => {
        fill.style.transitionDuration = `${duration}ms`;
        fill.style.transform = 'scaleX(1)';
      });
    };

    this.active = {briefing, dialog, promise, dismiss};
    dialog.showModal();
    if (loading) {
      // Keep the focus inside the dialog while its only button is disabled.
      dialog.tabIndex = -1;
      dialog.focus();
      Promise.resolve(ready).catch(() => {}).then(() => {
        if (!dialog.open) return;
        footer.classList.remove('loading');
        timing.querySelector('.briefing-loading-copy')?.remove();
        countdownText.hidden = false;
        begin.disabled = false;
        begin.textContent = copy.action;
        startCountdown();
        begin.focus();
      });
    } else {
      if (!review) startCountdown();
      begin.focus();
    }
    return promise;
  }

  close() {
    this.active?.dismiss();
  }

  static styles = `
    dialog.incident-briefing { pointer-events:auto;width:min(900px,calc(100vw - 32px));max-width:none;max-height:calc(100vh - 32px);overflow:auto;box-sizing:border-box;border:1px solid #2f4960;border-radius:18px;padding:0;background:#f7fafc;color:#142331;box-shadow:0 28px 90px #06111ccc;font:14px system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
    dialog.incident-briefing::backdrop { background:rgba(5,14,24,.82);backdrop-filter:blur(5px); }
    .briefing-hero { position:relative;height:210px;overflow:hidden;background:#071a2b; }
    .briefing-hero-image { display:block;width:100%;height:100%;object-fit:cover;object-position:center 47%; }
    .briefing-hero-shade { position:absolute;inset:0;display:flex;align-items:flex-start;justify-content:space-between;gap:16px;padding:24px;box-sizing:border-box;background:linear-gradient(180deg,rgba(4,16,29,.2),rgba(4,16,29,.12) 38%,rgba(4,16,29,.82)); }
    .briefing-source { display:flex;align-items:center;gap:11px;max-width:70%;padding:10px 13px;border:1px solid #96c8e652;border-radius:12px;background:#071a2bd9;color:#fff;box-shadow:0 8px 24px #0004;backdrop-filter:blur(8px); }
    .briefing-source-icon { position:relative;flex:0 0 auto;width:34px;height:34px;border-radius:10px;background:#163d58;border:1px solid #4dbde26b; }
    .briefing-source-icon::before,.briefing-source-icon::after { content:"";position:absolute;inset:50% auto auto 50%;transform:translate(-50%,-50%); }
    .icon-pulse::before { width:19px;height:10px;border-left:2px solid #54d6ff;border-bottom:2px solid #54d6ff;transform:translate(-50%,-64%) skewY(-32deg); }
    .icon-page::before { width:15px;height:18px;border:2px solid #54d6ff;border-radius:8px 8px 5px 5px; }
    .icon-page::after { width:5px;height:2px;border-radius:2px;background:#54d6ff;top:79%; }
    .icon-ticket::before { width:19px;height:13px;border:2px solid #54d6ff;border-radius:3px; }
    .icon-ticket::after { width:2px;height:9px;border-left:2px dotted #54d6ff; }
    .icon-channel::before { width:18px;height:14px;border:2px solid #54d6ff;border-radius:5px; }
    .icon-channel::after { width:6px;height:6px;border-left:2px solid #54d6ff;transform:translate(-65%,60%) rotate(-35deg); }
    .icon-probe::before { width:6px;height:6px;border:2px solid #54d6ff;border-radius:50%;box-shadow:0 0 0 4px #163d58,0 0 0 6px #54d6ff66; }
    .icon-deploy::before { width:15px;height:15px;border:2px solid #54d6ff;transform:translate(-50%,-50%) rotate(45deg); }
    .briefing-source-copy { min-width:0; }.briefing-source-copy strong,.briefing-source-copy small { display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis; }.briefing-source-copy strong { font-size:13px; }.briefing-source-copy small { margin-top:2px;color:#add2e6;font-size:11px; }
    .briefing-status { display:flex;gap:7px;align-items:center; }.briefing-status span { padding:6px 9px;border-radius:999px;color:#fff;font-size:11px;font-weight:760;letter-spacing:.055em;text-transform:uppercase;box-shadow:0 5px 18px #0005; }.briefing-severity { background:#c83d2e; }.briefing-state { background:#8c5200; }
    .briefing-main { padding:26px 30px 20px; }
    .briefing-eyebrow { display:flex;align-items:center;gap:9px;color:#a12d22;font-size:11px;font-weight:800;letter-spacing:.09em;text-transform:uppercase; }.briefing-eyebrow span:first-child::before { content:"";display:inline-block;width:7px;height:7px;margin-right:7px;border-radius:50%;background:#d13b2d;box-shadow:0 0 0 5px #d13b2d18; }.briefing-mode { padding-left:9px;border-left:1px solid #bdc9d3;color:#456074; }
    .incident-briefing h1 { max-width:650px;margin:11px 0 22px;font-size:29px;line-height:1.16;letter-spacing:-.025em;color:#0b2030; }
    .incident-briefing .ui-name { font-family:ui-monospace,'SFMono-Regular','Cascadia Mono','Roboto Mono','DejaVu Sans Mono',Menlo,monospace;font-size:.9em;font-weight:600;color:#0a4772;background:#e1ecf8;border:1px solid #b3cae2;border-radius:5px;padding:0 .3em;-webkit-box-decoration-break:clone;box-decoration-break:clone; }
    .briefing-facts { display:grid;gap:14px;margin:0;padding:20px 22px;list-style:none;border:1px solid #d8e2e9;border-radius:12px;background:#fff;box-shadow:0 3px 12px #18364e0a; }.briefing-fact { position:relative;padding:0 0 0 22px; }.briefing-fact::before { content:"";position:absolute;left:2px;top:7px;width:8px;height:8px;border-radius:50%;background:#1784a8;box-shadow:0 0 0 4px #1784a815; }.briefing-fact p { margin:0;color:#21394a;font-size:14px;line-height:1.5; }
    .briefing-footer { position:sticky;bottom:0;display:flex;align-items:center;justify-content:space-between;gap:20px;padding:16px 30px;border-top:1px solid #d6e0e7;background:#fff;box-shadow:0 -8px 28px #1730470c; }.briefing-footer.review { justify-content:flex-end; }.briefing-timing { flex:1;min-width:150px; }.briefing-countdown-copy { display:block;margin-bottom:7px;color:#5c7080;font-size:12px; }.briefing-seconds { color:#163247;font-variant-numeric:tabular-nums; }.briefing-timer-track { display:block;width:min(320px,100%);height:5px;overflow:hidden;border-radius:5px;background:#d9e5ec; }.briefing-timer-fill { display:block;width:100%;height:100%;border-radius:inherit;background:linear-gradient(90deg,#0b8fbe,#43c79e);transform:scaleX(0);transform-origin:left;transition-property:transform;transition-timing-function:linear; }
    .briefing-begin { flex:0 0 auto;border:0;border-radius:8px;padding:10px 16px;background:#0879a5;color:#fff;font:700 13px system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;box-shadow:0 5px 14px #0879a52e;cursor:pointer; }.briefing-begin:hover { background:#06688e; }.briefing-begin:focus-visible { outline:3px solid #55bde4;outline-offset:3px; }
    .briefing-begin:disabled { background:#d9e5ec;color:#4d6475;box-shadow:none;cursor:progress; }
    .briefing-loading-copy { display:block;margin-bottom:7px;color:#5c7080;font-size:12px; }
    .briefing-footer.loading .briefing-timer-fill { width:35%;transform:translateX(-100%);transition:none;animation:briefing-loading 1.3s ease-in-out infinite; }
    @keyframes briefing-loading { to { transform:translateX(290%); } }
    dialog.incident-briefing:focus { outline:none; }
    @media (max-width:700px) { dialog.incident-briefing { width:calc(100vw - 16px);max-height:calc(100vh - 16px);border-radius:13px; }.briefing-hero { height:170px; }.briefing-hero-shade { padding:14px; }.briefing-source { max-width:64%; }.briefing-source-copy small { display:none; }.briefing-status { flex-direction:column;align-items:flex-end; }.briefing-main { padding:20px 18px 16px; }.incident-briefing h1 { margin-bottom:18px;font-size:23px; }.briefing-eyebrow { flex-wrap:wrap; }.briefing-footer { padding:13px 18px; } }
    @media (prefers-reduced-motion:reduce) { .briefing-timer-fill { transition:none!important; } .briefing-footer.loading .briefing-timer-fill { animation:none;transform:none; } dialog.incident-briefing::backdrop { backdrop-filter:none; } }
  `;
}

globalThis.IncidentBriefing = IncidentBriefing;
