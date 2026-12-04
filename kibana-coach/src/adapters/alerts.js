globalThis.KibanaApplicationAdapters ||= [];

// The alert details page's "View in Discover" (verified 9.5.2: `alertDetailsPage_viewInDiscover_<rule
// type>`, an /app/r?l=DISCOVER_APP_LOCATOR link) opens with target=_blank, which would leave the coach —
// and the learner's session — behind in this tab. Follow it here instead, a moment after the click, so
// the observer's report of it goes out before the page does.
document.addEventListener('click', event => {
  const link = event.target.closest?.("a[data-test-subj^='alertDetailsPage_viewInDiscover_'][href]");
  if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey) return;
  event.preventDefault();
  const destination = kibanaHere(link.getAttribute('href'));
  setTimeout(() => location.assign(destination), 150);
}, true);

// A Kibana link as it opens on this page's origin. Kibana writes an alert's link (kibana.alert.url) from
// its server.publicBaseUrl when one is set: an alert made while it was http://localhost:5601 sent an
// iximiuz learner to their own machine. A link to another origin's /s/<space>/... or /app/... is a
// Kibana page, so it opens here, where this lab's Kibana is.
function kibanaHere(href) {
  const url = new URL(href, location.href);
  if (url.origin !== location.origin && /^\/(s\/[^/]+\/)?app\//.test(url.pathname)) {
    return `${location.origin}${url.pathname}${url.search}${url.hash}`;
  }
  return url.href;
}

globalThis.KibanaApplicationAdapters.push({
  name: 'alerts',
  commands: new Set(['open_alert', 'filter_alerts', 'inspect_alert_reason', 'inspect_alert_history', 'navigate_from_alert_to_source']),

  // This run's alert, by its rule name, rather than whichever row the table lists first.
  anchor(command, host, signal) {
    if (command.type !== 'open_alert' || !this.onAlertsList()) return null;
    return host.waitForNaming(command.target, command.value?.value, signal);
  },

  async perform(command, host, coach, {timingScale = 1, signal} = {}) {
    const value = command.value || {};
    const narration = command.narration || 'Open the alert.';
    if (command.type === 'open_alert') {
      await this.returnToAlerts(host, coach, signal);
      await this.listAlert(value.value, host, coach, timingScale, signal);
      // A learner may already have an alert open, and the row's expand button can then close its flyout
      // rather than open it (a gremlin run left the result card over a page with no flyout). Close it
      // first, then open the alert, and press again if its flyout still isn't showing.
      await this.closeFlyout(host, signal);
      for (let attempt = 0; attempt < 2; attempt += 1) {
        const button = await this.expandButton(value.value, host, signal);
        await host.pointAt(button, coach, timingScale, signal, narration, {activate: true});
        if (await this.flyoutShown(host, signal, 10000)) break;
      }
      return {type: 'alert_opened', details: {value: value.value}, state_after: {app: 'alerts'}};
    }
    if (command.type === 'navigate_from_alert_to_source') {
      await this.reopenAlert(value.value, {details: true}, host, coach, timingScale, signal);
      // Point at the link without following it: the step reports first, then the coach opens it here.
      const link = await host.waitFor(command.target, 20000, signal);
      await host.pointAt(link, coach, timingScale, signal, narration, {activate: false});
      return {type: 'alert_source_opened', details: {value: value.value}, state_after: {app: 'alerts'}, navigate: kibanaHere(link.getAttribute('href'))};
    }
    if (command.type === 'inspect_alert_reason') await this.reopenAlert(value.value, {details: false}, host, coach, timingScale, signal);
    const target = host.targetNaming(command.target, value.value, await host.waitFor(command.target, 20000, signal));
    await host.pointAt(target, coach, timingScale, signal, narration, {activate: true});
    if (command.type === 'inspect_alert_reason') await host.waitFor('kibana.alert_source_link', 15000, signal).catch(() => null);
    const types = {filter_alerts: 'alerts_filtered', inspect_alert_reason: 'alert_reason_inspected', inspect_alert_history: 'alert_history_inspected'};
    return {type: types[command.type], details: {value: value.value}, state_after: {app: 'alerts'}};
  },

  // The alert flyout with its title and its Alert details button (verified 9.5.2: `alertsFlyout`,
  // `alertsFlyoutTitle`), held for a moment so a flyout that is closing doesn't count.
  async flyoutShown(host, signal, milliseconds) {
    const shown = () => document.querySelector("[data-test-subj='alertsFlyout'] [data-test-subj='alertsFlyoutTitle']") && host.resolve('kibana.alert_reason');
    const deadline = Date.now() + milliseconds;
    while (Date.now() < deadline) {
      if (shown()) {
        await host.wait(300, signal);
        if (shown()) return true;
      }
      await host.wait(100, signal);
    }
    return false;
  },

  async closeFlyout(host, signal) {
    const flyout = () => document.querySelector("[data-test-subj='alertsFlyout']");
    flyout()?.querySelector("[data-test-subj='euiFlyoutCloseButton']")?.click();
    const deadline = Date.now() + 3000;
    while (flyout() && Date.now() < deadline) await host.wait(100, signal);
  },

  // A later step needs the alert still open (its flyout for Alert details, its details page for View in
  // Discover), but a learner may have closed the flyout, reloaded the page or gone back to the table.
  // Open it again on the way, as the earlier steps did. The table also lists routine alerts, and the one
  // open may be one of those: that counts as no alert open. `name` is the alert's rule; without it, or on
  // a page that is neither the table nor an alert, the step goes on as it would have.
  async reopenAlert(name, {details}, host, coach, timingScale, signal) {
    const present = async (target, milliseconds) => host.waitFor(target, milliseconds, signal).then(() => true, error => {
      if (error.name === 'AbortError') throw error;
      return false;
    });
    const ours = () => this.openAlertName().includes(name);
    if (!name || (await present(details ? 'kibana.alert_source_link' : 'kibana.alert_reason', 1500) && ours())) return;
    if (!(await present('kibana.alert_reason', 500) && ours())) {
      const other = this.openAlertName();
      if (!await this.returnToAlerts(host, coach, signal)) return;
      await this.closeFlyout(host, signal);
      await this.listAlert(name, host, coach, timingScale, signal);
      const button = await this.expandButton(name, host, signal);
      await host.pointAt(button, coach, timingScale, signal, other ? 'Open the alert the page named.' : 'Open the alert again.', {activate: true});
      if (!await present('kibana.alert_reason', 10000) || !details) return;
    }
    const open = await host.waitFor('kibana.alert_reason', 5000, signal);
    await host.pointAt(open, coach, timingScale, signal, "Open the alert's details page again.", {activate: true});
    await present('kibana.alert_source_link', 15000);
  },

  // The rule of the alert open now: its flyout's title over the table, or its details page's title
  // (verified 9.5.2: `alertsFlyoutTitle` and `alertDetailsPageTitle` are each the rule's name). Empty
  // when no alert is open.
  openAlertName() {
    const title = document.querySelector("[data-test-subj='alertsFlyout'] [data-test-subj='alertsFlyoutTitle']")
      || document.querySelector("[data-test-subj='alertDetailsPageTitle']");
    return title?.textContent?.trim() || '';
  },

  onAlertsList() {
    return /\/app\/observability\/alerts\/?$/.test(location.pathname);
  },

  // The query string the run's Alerts page opened with (`home`, kept by kibana-bootstrap.js), so a
  // learner brought back sees the table as the run began: a run can open it with every status listed,
  // where the page's own default lists active alerts only. Empty when the run didn't open there.
  homeSearch() {
    let home = null;
    try { home = JSON.parse(sessionStorage.getItem('incident-coach:auto-connect') || 'null')?.home; } catch (_error) { return ''; }
    if (typeof home !== 'string') return '';
    const url = new URL(home, location.origin);
    return /\/app\/observability\/alerts\/?$/.test(url.pathname) ? url.search : '';
  },

  // A learner may have left the Alerts page for another part of Kibana (Observability's Overview, from
  // the breadcrumbs, say), where no step of this pack can act, and a demonstration then failed its step
  // again at every Try again. Take the page back to the Alerts table in place (verified 9.5.2: a history
  // push and popstate switch apps without a reload, in about a second, from Overview, Integrations or
  // Rules) so the step can go on. False if the table never came.
  async returnToAlerts(host, coach, signal) {
    if (this.onAlertsList()) return true;
    coach.showTarget(null, 'Going back to the Alerts page…');
    const url = new URL(location.href);
    url.pathname = url.pathname.replace(/\/app\/.*$/, '/app/observability/alerts');
    url.search = this.homeSearch();
    url.hash = '';
    history.pushState(history.state, '', url);
    dispatchEvent(new PopStateEvent('popstate', {state: history.state}));
    const deadline = Date.now() + 10000;
    while (Date.now() < deadline) {
      if (this.onAlertsList() && document.querySelector("[data-test-subj='expand-event']")) return true;
      await host.wait(100, signal);
    }
    return false;
  },

  // The run's alert has to be in the table before the coach can open it, but a learner may have searched,
  // narrowed the window, grouped the table or picked a Status that leaves it out. Put the page's own
  // search back, as Discover's restore does: the query, window, pills and grouping through the URL
  // (verified 9.5.2: the page re-reads `_a` on a history change, without reloading), then each control
  // (Status, Rule, Group, Tags) that still holds a selection, with its own Clear button, since the
  // controls don't re-read the URL.
  async listAlert(name, host, coach, timingScale, signal) {
    const listed = () => Boolean(this.expandButtonNow(name, {strict: true}));
    const within = async milliseconds => {
      const deadline = Date.now() + milliseconds;
      while (!listed() && Date.now() < deadline) await host.wait(100, signal);
      return listed();
    };
    if (await within(1500)) return;
    const search = this.searchListingAll(location.search);
    if (search != null) {
      coach.showTarget(null, 'Clearing the Alerts search so the alert is listed again…');
      const url = new URL(location.href);
      url.search = search;
      history.pushState(history.state, '', url);
      dispatchEvent(new PopStateEvent('popstate', {state: history.state}));
      if (await within(6000)) return;
    }
    const selected = [...document.querySelectorAll("[data-test-subj='control-frame']")]
      .filter(frame => frame.querySelector("[data-test-subj='optionsListSelections']"))
      .map(frame => frame.querySelector("[data-test-subj='embeddablePanelAction-clearControl']"))
      .filter(Boolean);
    for (const clear of selected) {
      clear.closest("[data-test-subj='control-frame']")?.dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));
      await host.pointAt(clear, coach, timingScale, signal, 'Clear this control, so the alert is listed again.', {activate: true});
    }
    if (selected.length) await within(6000);
  },

  // The page's `_a` with the query, pills, window and grouping a learner may have changed set back to the
  // page's own (verified 9.5.2 defaults: no query or pills, the last 24 hours, no grouping), the rest
  // (its controls' settings) kept. Null when the URL holds no `_a` to rewrite.
  searchListingAll(search) {
    const params = new URLSearchParams(search);
    if (!params.get('_a')) return null;
    let app;
    try { app = KibanaRison.parse(params.get('_a')); } catch (_error) { return null; }
    if (!app || typeof app !== 'object') return null;
    Object.assign(app, {kuery: '', filters: [], rangeFrom: 'now-24h', rangeTo: 'now', groupings: ['none']});
    params.set('_a', KibanaRison.encode(app));
    return `?${params.toString()}`;
  },

  // The expand (open details) button on the alerts table row whose rule is `name` (verified 9.5.2: the
  // data grid's `expandColumn` cell beside a `kibana.alert.rule.name` cell in the same row). `strict`
  // refuses any other alert's row.
  expandButtonNow(name, {strict = false} = {}) {
    const cells = [...document.querySelectorAll("[data-gridcell-column-id='kibana.alert.rule.name']")];
    // A grid cell's text ends in a screen-reader marker ("↦"), so match on containment.
    const cell = cells.find(item => !name || item.textContent.includes(name)) || (strict ? null : cells[0]);
    const row = cell?.getAttribute('data-gridcell-row-index');
    return row == null ? null : document.querySelector(`[data-gridcell-column-id='expandColumn'][data-gridcell-row-index='${row}'] button`);
  },

  async expandButton(name, host, signal) {
    const find = () => this.expandButtonNow(name);
    const deadline = Date.now() + 20000;
    while (!find() && Date.now() < deadline) await host.wait(100, signal);
    const button = find();
    if (!button) throw new Error(`Kibana target not found: alert ${name}`);
    return button;
  },
});
