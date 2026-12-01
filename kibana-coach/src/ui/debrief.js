class IncidentDebrief {
  constructor(root) {
    this.root = root;
    // Set by the panel once the investigation is finished: closes it and leaves for the launcher.
    /** @type {(() => void) | null} */
    this.onReturnToMenu = null;
    // Set with it: the learner chose Keep exploring (the panel folds away).
    /** @type {(() => void) | null} */
    this.onKeepExploring = null;
    if (root.querySelector && !root.querySelector('style[data-incident-debrief]')) {
      const style = document.createElement('style');
      style.dataset.incidentDebrief = '';
      style.textContent = IncidentDebrief.styles;
      root.append(style);
    }
  }

  // How the score reads at a glance; the colours follow the score bar's red → amber → green ramp.
  static tier(score) {
    if (score >= 80) return {id: 'strong', label: 'Solved independently'};
    if (score >= 40) return {id: 'steady', label: 'Solved with some help'};
    return {id: 'guided', label: 'Mostly guided'};
  }

  static outcomes = {
    independent: {label: 'On your own', note: 'full credit'},
    hinted: {label: 'With a hint', note: 'half credit'},
    told: {label: 'Hint gave the answer', note: 'no credit'},
    shown: {label: 'Shown to you', note: 'no credit'},
    incomplete: {label: 'Not completed', note: 'no credit'},
  };

  static componentLabels = {
    task_correctness: 'Answer', evidence_quality: 'Evidence', goal_coverage: 'Investigation covered',
    relevance: 'Relevant actions', efficiency: 'Efficiency',
  };

  // How a debrief ends: keep exploring the investigation (the dialog closes), or close it and go back to
  // the launcher for another scenario or mode. Only the guided debrief, whose footer stays in view,
  // focuses Keep exploring on opening; elsewhere focus starts at the top, so a long debrief opens there.
  // Either way Enter never closes the investigation.
  footer(className, {focus = '', keep = 'Keep exploring', leave = 'Close investigation &amp; return to main menu'} = {}) {
    const back = this.onReturnToMenu
      ? `<button type="button" class="debrief-return" data-choice="return-to-menu"${focus === 'return' ? ' autofocus' : ''}>${leave}</button>` : '';
    return `<footer class="${className}"><form method="dialog"><button class="debrief-keep"${focus === 'keep' ? ' autofocus' : ''}>${back ? keep : 'Done'}</button></form>${back}</footer>`;
  }

  // The finished investigation's time for exploring ran out at `endedAt` and its data is gone: a short
  // notice, so Kibana suddenly finding nothing is no surprise. Staying keeps the page (the debrief can
  // still be reviewed); the main menu is where to go next, so it takes the focus.
  showTimeUp(endedAt) {
    const dialog = document.createElement('dialog');
    dialog.className = 'incident-debrief incident-time-up';
    dialog.innerHTML = `<h2>Time’s up for this investigation</h2><p></p>
      ${this.footer('debrief-footer', {focus: 'return', keep: 'Stay on this page', leave: 'Return to main menu'})}`;
    dialog.querySelector('p').textContent = `A finished investigation stays open for exploring for a limited time. This one closed at ${endedAt}, and its data has been removed. Return to the main menu to choose another scenario or mode.`;
    this.wireFooter(dialog, {exploring: false});
    this.root.append(dialog);
    dialog.addEventListener('close', () => dialog.remove());
    dialog.showModal();
  }

  wireFooter(dialog, {exploring = true} = {}) {
    const leave = dialog.querySelector('.debrief-return');
    if (leave && this.onReturnToMenu) leave.onclick = () => this.onReturnToMenu?.();
    // Its own button: the × (or Escape) just closes the debrief.
    const keep = dialog.querySelector('.debrief-keep');
    if (exploring && keep && this.onKeepExploring) keep.onclick = () => this.onKeepExploring?.();
  }

  show(feedback) {
    if (feedback.solo) {
      this.showSolo(feedback);
      return;
    }
    const dialog = document.createElement('dialog');
    dialog.className = 'incident-debrief';
    if (feedback.assistance?.step_count != null) {
      const help = feedback.assistance;
      const steps = help.step_count;
      const score = Math.max(0, Math.min(100, Number(feedback.total) || 0));
      const tier = IncidentDebrief.tier(score);
      // The ring is an SVG circle of circumference 100 (r ≈ 15.915), so the dash length is the score.
      dialog.className = `incident-debrief guided-debrief tier-${tier.id}`;
      dialog.style.setProperty('--score', `${score}%`);
      dialog.style.setProperty('--score-num', String(score));
      dialog.innerHTML = `<div class="gd-hero">
          <form method="dialog"><button class="dialog-close" aria-label="Close debrief">×</button></form>
          <div class="gd-hero-copy">
            <div class="gd-eyebrow"><span class="gd-eyebrow-dot" aria-hidden="true"></span><span>Guided practice</span><span class="gd-badge">Debrief</span></div>
            <h2></h2>
            <span class="gd-tier">${tier.label}</span>
          </div>
          <div class="gd-ring" aria-hidden="true">
            <svg viewBox="0 0 36 36"><circle class="gd-ring-track" cx="18" cy="18" r="15.915"></circle><circle class="gd-ring-fill" cx="18" cy="18" r="15.915" pathLength="100"></circle></svg>
            <div class="gd-ring-value"><strong>${score}%</strong><small>score</small></div>
          </div>
        </div>
        <div class="gd-body">
          <section class="guided-score">
            <div class="guided-score-heading"><strong>Guided practice score</strong><strong>${score}%</strong></div>
            <div class="guided-score-track" role="progressbar" aria-label="Guided investigation score" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${score}" style="--score:${score}%">
              <span class="guided-score-unearned" aria-hidden="true"></span>
              <span class="guided-score-ticks" aria-hidden="true">${Array.from({length: 6}, () => '<i></i>').join('')}</span>
            </div>
            <div class="guided-score-labels" aria-hidden="true">${Array.from({length: 6}, (_, index) => `<span>${index * 20}%</span>`).join('')}</div>
          </section>
          <section class="gd-steps-section" hidden>
            <h3>Step by step</h3>
            <ol class="gd-steps"></ol>
          </section>
          <ul class="gd-stats">
            <li class="gd-stat stat-solo"><span>Steps completed without help</span><strong>${help.independent_steps} of ${steps}</strong></li>
            <li class="gd-stat stat-hint"><span>Hints requested</span><strong>${help.hints} across ${help.hinted_steps} of ${steps} steps</strong></li>
            <li class="gd-stat stat-shown"><span>Show me used</span><strong>${help.demonstrated_steps} times across ${help.shown_steps} of ${steps} steps</strong></li>
          </ul>
        </div>
        ${this.footer('gd-footer', {focus: 'keep'})}`;
      // Headed with the scenario's name, as its launcher card reads.
      dialog.querySelector('.gd-hero h2').textContent = feedback.title || 'Guided practice';
      const list = dialog.querySelector('.gd-steps');
      for (const [index, step] of (feedback.steps || []).entries()) {
        const outcome = IncidentDebrief.outcomes[step.outcome] || IncidentDebrief.outcomes.incomplete;
        const item = document.createElement('li');
        item.className = `gd-step outcome-${step.outcome in IncidentDebrief.outcomes ? step.outcome : 'incomplete'}`;
        item.style.setProperty('--i', String(index));
        item.innerHTML = '<span class="gd-step-marker" aria-hidden="true"></span><span class="gd-step-text"><span class="gd-step-title"></span><span class="gd-step-detail"></span></span><span class="gd-step-chip"></span>';
        item.querySelector('.gd-step-title').textContent = step.title || step.id;
        // Unscored context: time spent, check-ins, and dead ends recovered from.
        item.querySelector('.gd-step-detail').textContent = step.detail || '';
        item.querySelector('.gd-step-detail').hidden = !step.detail;
        item.querySelector('.gd-step-chip').textContent = outcome.label;
        item.querySelector('.gd-step-chip').title = outcome.note;
        list.append(item);
      }
      dialog.querySelector('.gd-steps-section').hidden = !list.children.length;
      this.wireFooter(dialog);
      this.root.append(dialog);
      dialog.addEventListener('close', () => dialog.remove());
      dialog.showModal();
      return;
    }
    const components = Object.entries(feedback.components || {}).filter(([name]) => IncidentDebrief.componentLabels[name])
      .map(([name, score]) => `<li><span>${IncidentDebrief.componentLabels[name]}</span><strong>${score}</strong></li>`).join('');
    const detourSteps = feedback.step_detours || [];
    const result = feedback.scored === false
      ? `Completion: ${feedback.completion ?? 'unscored walkthrough'}${feedback.completion != null ? '%' : ''}`
      : `Score: ${feedback.total}/100`;
    dialog.innerHTML = `<form method="dialog"><button class="dialog-close" aria-label="Close debrief">×</button></form>
      <h2>Investigation debrief</h2><p>${feedback.summary}</p><p class="total">${result}</p>
      <section class="debrief-answers" hidden><h3>Your answer</h3><ul></ul></section>
      <ul>${components}</ul><p>Assistance: ${feedback.assistance.hints} hints; ${feedback.assistance.demonstrated_steps} demonstrated steps.</p>
      <p class="debrief-route"><strong>Reference route:</strong> <span></span></p>
      <section class="debrief-detours" hidden><h3>Detours</h3><ul></ul></section>
      ${this.footer('debrief-footer')}`;
    // Each graded answer beside what the evidence showed, so a miss says what it should have been.
    // The learner's own text goes in as text, never markup.
    const answers = dialog.querySelector('.debrief-answers');
    for (const field of feedback.answer_review || []) {
      const item = document.createElement('li');
      item.className = field.correct ? 'answer-right' : 'answer-wrong';
      item.innerHTML = '<span class="answer-mark" aria-hidden="true"></span><span class="answer-text"><strong></strong><span class="answer-given"></span><span class="answer-expected"></span></span>';
      item.querySelector('strong').textContent = field.label;
      item.querySelector('.answer-mark').textContent = field.correct ? '✓' : '✗';
      item.querySelector('.answer-given').textContent = `You: ${field.submitted || '(blank)'}`;
      item.querySelector('.answer-expected').textContent = field.correct ? '' : `Evidence showed: ${field.expected}`;
      item.querySelector('.answer-expected').hidden = field.correct;
      answers.querySelector('ul').append(item);
    }
    answers.hidden = !(feedback.answer_review || []).length;
    dialog.querySelector('.debrief-route span').textContent = (feedback.reference_steps || feedback.reference_route || []).join(' → ');
    // Challenge mode has no live feedback, so the dead ends and drift it recorded are shown here.
    this.renderDetours(dialog, detourSteps);
    this.wireFooter(dialog);
    this.root.append(dialog);
    dialog.addEventListener('close', () => dialog.remove());
    dialog.showModal();
  }

  // Solo practice finishes only once it is solved, so its debrief has no score: the problem the evidence
  // shows, what the learner's own view held, and the reference route for comparison. The route taken is
  // the learner's own, so nothing here judges it (no detours).
  showSolo(feedback) {
    const dialog = document.createElement('dialog');
    dialog.className = 'incident-debrief solo-debrief';
    dialog.innerHTML = `<form method="dialog"><button class="dialog-close" aria-label="Close debrief">×</button></form>
      <p class="solo-eyebrow"></p>
      <h2></h2>
      <div class="incident-problem"><strong>Problem found</strong><p></p></div>
      <ul class="demo-checks"></ul>
      <details class="solo-route"><summary>How the reference investigation went</summary><ol></ol></details>
      ${this.footer('debrief-footer')}`;
    dialog.querySelector('h2').textContent = feedback.title || 'Challenge';
    const solved = feedback.solved !== false;
    dialog.classList.toggle('solo-unsolved', !solved);
    dialog.querySelector('.solo-eyebrow').textContent = solved ? 'Challenge · solved' : 'Challenge · not solved';
    const problemBox = dialog.querySelector('.incident-problem');
    problemBox.querySelector('p').textContent = feedback.problem || '';
    problemBox.hidden = !feedback.problem;
    const pinned = feedback.pinned || [];
    const others = (feedback.reference_pinned || []).filter(field => !pinned.includes(field));
    // Solved: what the view held. Not solved: what was still missing (never the answer itself, which the
    // "Problem found" box above now shows).
    const lines = (solved ? [
      `Your search kept only the events that show the problem (${feedback.events} of them), with none of them missing.`,
      pinned.length ? `You pinned ${IncidentDebrief.list(pinned)} in one of them.${others.length ? ` The reference investigation also pins ${IncidentDebrief.list(others)}.` : ''}` : '',
    ] : [...(feedback.missing || [])]).filter(Boolean);
    if (feedback.seconds_active != null) lines.push(`${solved ? 'Solved' : 'Finished'} in ${IncidentDebrief.duration(feedback.seconds_active)}.`);
    const checks = dialog.querySelector('.demo-checks');
    for (const line of lines) {
      const item = document.createElement('li');
      item.textContent = line;
      checks.append(item);
    }
    const route = dialog.querySelector('.solo-route ol');
    for (const step of feedback.reference_steps || []) {
      const item = document.createElement('li');
      item.textContent = step;
      route.append(item);
    }
    dialog.querySelector('.solo-route').hidden = !route.children.length;
    this.wireFooter(dialog);
    this.root.append(dialog);
    dialog.addEventListener('close', () => dialog.remove());
    dialog.showModal();
  }

  static list(items) {
    return items.length < 2 ? items.join('') : `${items.slice(0, -1).join(', ')} and ${items[items.length - 1]}`;
  }

  static duration(seconds) {
    const whole = Math.max(0, Math.round(Number(seconds) || 0));
    return whole >= 60 ? `${Math.floor(whole / 60)}m ${String(whole % 60).padStart(2, '0')}s` : `${whole}s`;
  }

  // The dead ends and drift a challenge recorded, one line each. A window that missed the incident comes
  // with what happened, in clock time.
  renderDetours(dialog, detourSteps) {
    const detours = dialog.querySelector('.debrief-detours');
    for (const step of detourSteps) {
      const item = document.createElement('li');
      item.innerHTML = '<strong></strong>';
      item.querySelector('strong').textContent = step.title || step.id;
      for (const line of [...(step.dead_ends || []).map(label => `Dead end: ${label}`), ...(step.notes || []), ...(step.drift || [])]) {
        const span = document.createElement('span');
        span.textContent = line;
        item.append(span);
      }
      detours.querySelector('ul').append(item);
    }
    detours.hidden = !detourSteps.length;
  }

  showDemonstration(summary) {
    const dialog = document.createElement('dialog');
    dialog.className = 'incident-debrief';
    // A compact recap: the finding, then one short line per step. The demonstration already carried
    // the reasoning as it went, so the summary drops the intro sentence, the per-step headings, and
    // the separate evidence/conclusion prose — it is a summary, not a re-teach.
    dialog.innerHTML = `<form method="dialog"><button class="dialog-close" aria-label="Close summary">×</button></form>
      <h2></h2>
      <div class="incident-problem"><strong>Problem found</strong><p></p></div>
      <ul class="demo-checks"></ul>
      ${this.footer('debrief-footer')}`;
    dialog.querySelector('h2').textContent = summary.title || 'Demonstration complete';
    const problem = summary.answer?.conclusion || summary.conclusion || '';
    const problemBox = dialog.querySelector('.incident-problem');
    problemBox.querySelector('p').textContent = problem;
    problemBox.hidden = !problem;
    const checks = dialog.querySelector('.demo-checks');
    const checksToShow = (summary.checks || []).map(check => typeof check === 'string' ? check : (check.detail || check.title || ''));
    // A long route reads better as a few linked observations. Keep the source checks
    // intact for scoring and review, but pair neighboring steps in the visible recap.
    const recap = checksToShow.length > 4 ? checksToShow.reduce((lines, line, index) => {
      if (index % 2 === 0) lines.push(line);
      else {
        const next = /^[A-Z][a-z]/.test(line) ? line[0].toLowerCase() + line.slice(1) : line;
        lines[lines.length - 1] = `${lines[lines.length - 1].replace(/[.!?]$/, '')}; ${next}`;
      }
      return lines;
    }, []) : checksToShow;
    for (const line of recap) {
      const item = document.createElement('li');
      item.textContent = line;
      checks.append(item);
    }
    checks.hidden = !checks.children.length;
    this.wireFooter(dialog);
    this.root.append(dialog);
    dialog.addEventListener('close', () => dialog.remove());
    dialog.showModal();
  }
}

IncidentDebrief.styles = `
    dialog.guided-debrief { --accent:#148d61;--accent-soft:#148d6122;width:min(880px,calc(100vw - 32px));padding:0;border:1px solid #2f4960;border-radius:18px;background:#f7fafc;box-shadow:0 28px 90px #06111ccc;font:16px/1.5 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;animation:gd-rise .45s cubic-bezier(.22,1,.36,1); }
    dialog.guided-debrief.tier-steady { --accent:#d98c00;--accent-soft:#d98c0022; }
    dialog.guided-debrief.tier-guided { --accent:#d84227;--accent-soft:#d8422722; }
    dialog.guided-debrief::backdrop { background:rgba(5,14,24,.82);backdrop-filter:blur(5px); }
    @keyframes gd-rise { from{opacity:0;transform:translateY(14px) scale(.985)} to{opacity:1;transform:none} }
    .gd-hero { position:relative;display:flex;align-items:center;gap:30px;padding:32px 36px 30px;color:#fff;overflow:hidden;background:radial-gradient(120% 140% at 100% 0%,#1d5b7a 0%,#0c2c44 45%,#071a2b 100%); }
    .gd-hero::after { content:"";position:absolute;inset:auto 0 0 0;height:4px;background:linear-gradient(90deg,#0b8fbe,#43c79e 55%,var(--accent)); }
    .gd-hero .dialog-close { position:absolute;top:14px;right:16px;float:none;width:32px;height:32px;border:1px solid #96c8e640;border-radius:50%;background:#071a2b99;color:#d8ecf7;font-size:20px;line-height:1;padding:0;cursor:pointer; }
    .gd-hero .dialog-close:hover { background:#163d58; }
    .gd-hero-copy { flex:1;min-width:0; }
    .gd-eyebrow { display:flex;align-items:center;gap:9px;color:#9fd9ef;font-size:12.5px;font-weight:800;letter-spacing:.09em;text-transform:uppercase; }
    .gd-eyebrow-dot { width:7px;height:7px;border-radius:50%;background:#43c79e;box-shadow:0 0 0 5px #43c79e26; }
    .gd-badge { padding:3px 8px;border:1px solid #96c8e652;border-radius:999px;color:#d8ecf7;background:#071a2b8c;letter-spacing:.07em; }
    .guided-debrief h2 { margin:12px 0 16px;font-size:31px;line-height:1.15;letter-spacing:-.022em;color:#fff;text-transform:none;text-wrap:balance; }
    .gd-tier { display:inline-block;padding:7px 13px;border-radius:999px;background:var(--accent);color:#fff;font-size:12.5px;font-weight:780;letter-spacing:.06em;text-transform:uppercase;box-shadow:0 5px 18px #0006; }
    .gd-ring { position:relative;flex:0 0 auto;width:150px;height:150px;margin-right:22px; }
    .gd-ring svg { width:100%;height:100%;transform:rotate(-90deg); }
    .gd-ring circle { fill:none;stroke-width:3.2; }
    .gd-ring-track { stroke:#ffffff1f; }
    .gd-ring-fill { stroke:var(--accent);stroke-linecap:round;stroke-dasharray:var(--score-num) 100;animation:gd-ring 1.1s .2s cubic-bezier(.22,1,.36,1) both; }
    .gd-ring::before { content:"";position:absolute;inset:12px;border-radius:50%;background:radial-gradient(circle,var(--accent-soft),transparent 70%); }
    @keyframes gd-ring { from{stroke-dasharray:0 100} }
    .gd-ring-value { position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;line-height:1; }
    .gd-ring-value strong { display:block;margin:0;font-size:31px;line-height:1;font-weight:800;letter-spacing:-.02em;font-variant-numeric:tabular-nums; }
    .gd-ring-value small { display:block;margin:0;color:#9fc4d8;font-size:12px;line-height:1;font-weight:700;letter-spacing:.12em;text-transform:uppercase; }
    .gd-body { display:grid;gap:22px;padding:26px 36px 10px; }
    .guided-debrief .guided-score { margin:0;padding:20px 24px;border:1px solid #d8e2e9;border-radius:12px;background:#fff;box-shadow:0 3px 12px #18364e0a; }
    .guided-debrief .guided-score-unearned { animation:gd-bar 1.1s .2s cubic-bezier(.22,1,.36,1) both; }
    @keyframes gd-bar { from{left:0} }
    .gd-steps-section h3 { margin:0 0 10px;color:#456074;font-size:13px;font-weight:800;letter-spacing:.09em;text-transform:uppercase; }
    .gd-steps { position:relative;display:grid;gap:8px;margin:0;padding:0;list-style:none; }
    .guided-debrief .gd-step { --tone:#8a99a6;--tone-soft:#8a99a61a;display:flex;align-items:center;gap:14px;padding:12px 18px;border:1px solid #d8e2e9;border-left:4px solid var(--tone);border-radius:10px;background:#fff;animation:gd-step .4s calc(.35s + var(--i) * 70ms) cubic-bezier(.22,1,.36,1) both; }
    @keyframes gd-step { from{opacity:0;transform:translateX(-8px)} }
    .gd-step.outcome-independent { --tone:#12a56b;--tone-soft:#12a56b1c; }
    .gd-step.outcome-hinted { --tone:#d98c00;--tone-soft:#d98c001f; }
    .gd-step.outcome-shown, .gd-step.outcome-told { --tone:#1f78c1;--tone-soft:#1f78c11c; }
    .gd-step-marker { flex:0 0 auto;width:10px;height:10px;border-radius:50%;background:var(--tone);box-shadow:0 0 0 4px var(--tone-soft); }
    .gd-step-text { flex:1;min-width:0;display:flex;flex-direction:column;gap:2px; }
    .gd-step-title { color:#17304a;font-size:17px;font-weight:600;line-height:1.35; }
    .gd-step-detail { color:#5b6b78;font-size:14px;line-height:1.4; }
    .debrief-answers h3 { margin:16px 0 8px;font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:#3f5060; }
    .incident-debrief .debrief-answers ul { margin:0;padding:0;list-style:none; }
    .incident-debrief .debrief-answers li { display:flex;justify-content:flex-start;align-items:flex-start;gap:10px;padding:7px 0;border-top:1px solid #e1e7ec; }
    .answer-mark { flex:0 0 auto;width:20px;height:20px;border-radius:50%;display:grid;place-items:center;font-size:12px;font-weight:800;color:#fff;background:#12a56b; }
    .answer-wrong .answer-mark { background:#c4412b; }
    .answer-text { display:flex;flex-direction:column;gap:2px;min-width:0; }
    .answer-given, .answer-expected { font-size:15px;color:#3f5060;overflow-wrap:anywhere; }
    .answer-expected { color:#17304a;font-weight:600; }
    .solo-eyebrow { margin:0 0 4px;color:#148d61;font-size:12px;font-weight:800;letter-spacing:.08em;text-transform:uppercase; } .solo-unsolved .solo-eyebrow { color:#a32b1c; }
    .solo-route { margin:14px 0 0;color:#3f5060; } .solo-route summary { cursor:pointer;font-weight:600; } .solo-route ol { margin:8px 0 0;padding-left:22px; }
    .debrief-detours h3 { margin:16px 0 8px;font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:#3f5060; }
    .incident-debrief .debrief-detours li { display:flex;flex-direction:column;align-items:flex-start;gap:2px;padding:6px 0;border-top:1px solid #e1e7ec; }
    .debrief-detours li span { color:#3f5060;font-size:15px; }
    .gd-step-chip { flex:0 0 auto;padding:4px 11px;border-radius:999px;background:var(--tone-soft);color:var(--tone);font-size:12.5px;font-weight:780;letter-spacing:.04em;text-transform:uppercase;filter:saturate(1.1) brightness(.85); }
    .guided-debrief .gd-stats { display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:0;padding:0;list-style:none; }
    .guided-debrief .gd-stat { --tone:#12a56b;display:flex;flex-direction:column-reverse;justify-content:flex-end;gap:6px;padding:16px 18px;border:1px solid #d8e2e9;border-top:4px solid var(--tone);border-radius:10px;background:linear-gradient(180deg,color-mix(in srgb,var(--tone) 7%,#fff),#fff 70%); }
    .gd-stat.stat-hint { --tone:#d98c00; } .gd-stat.stat-shown { --tone:#1f78c1; }
    .gd-stat span { color:#536170;font-size:14px;line-height:1.4; }
    .gd-stat strong { color:#0f2231;font-size:19px;line-height:1.3; }
    .gd-footer { position:sticky;bottom:0;display:flex;justify-content:flex-end;margin-top:16px;padding:16px 36px;border-top:1px solid #d6e0e7;background:#fff;box-shadow:0 -8px 28px #1730470c; }
    .gd-footer form { margin:0; }
    .debrief-footer { display:flex;flex-wrap:wrap;justify-content:flex-end;align-items:center;gap:10px;margin-top:20px;padding-top:16px;border-top:1px solid #e1e7ec; }
    .gd-footer { flex-wrap:wrap;gap:10px; }
    .debrief-footer form, .gd-footer form { margin:0; }
    .debrief-keep, .debrief-return { border-radius:8px;padding:11px 20px;font:700 15px system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;cursor:pointer; }
    .debrief-keep { border:1px solid #9fb2c2;background:#fff;color:#17304a; } .debrief-keep:hover { background:#eef4f8; }
    .debrief-return, footer > form:only-child .debrief-keep { border:1px solid #0879a5;background:#0879a5;color:#fff;box-shadow:0 5px 14px #0879a52e; }
    .debrief-return:hover, footer > form:only-child .debrief-keep:hover { background:#06688e; } .debrief-return:disabled { opacity:.75;cursor:wait; }
    .debrief-keep:focus-visible, .debrief-return:focus-visible { outline:3px solid #55bde4;outline-offset:3px; }
    dialog.incident-time-up { width:min(560px,calc(100vw - 48px)); } .incident-time-up h2 { margin:0 0 10px;text-transform:none; } .incident-time-up p { margin:0;line-height:1.5;color:#2c3e4d; }
    @media (max-width:640px) { .gd-hero { flex-direction:column-reverse;align-items:flex-start;padding:22px 18px; } .gd-ring { width:104px;height:104px; } .gd-body { padding:18px 18px 6px; } .guided-debrief .gd-stats { grid-template-columns:1fr; } .gd-footer { padding:12px 18px; } }
    @media (prefers-reduced-motion:reduce) { dialog.guided-debrief,.gd-ring-fill,.guided-debrief .guided-score-unearned,.guided-debrief .gd-step { animation:none!important; } dialog.guided-debrief::backdrop { backdrop-filter:none; } }
`;

globalThis.IncidentDebrief = IncidentDebrief;
