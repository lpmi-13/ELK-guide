globalThis.KibanaApplicationAdapters ||= [];
globalThis.KibanaApplicationAdapters.push({
  name: 'apm',
  commands: new Set(['select_apm_service', 'select_apm_environment', 'open_transaction_group', 'select_trace_sample', 'select_span', 'open_error_details', 'navigate_to_correlated_logs']),

  // The row or tab a step is about. The trace sample's own Logs tab (verified 9.5.2: a role=tab beside
  // Timeline and Metadata, no test subject) lists the logs written during that trace.
  named(command) {
    const value = command.value || {};
    switch (command.type) {
      case 'navigate_to_correlated_logs': return 'Logs';
      case 'select_apm_service': return value.service || null;
      case 'open_transaction_group': return value.transaction || null;
      case 'select_span': return value.span || null;
      default: return null;
    }
  },

  anchor(command, host, signal) {
    return host.waitForNaming(command.target, this.named(command), signal);
  },

  async perform(command, host, coach, {timingScale = 1, signal} = {}) {
    const fallback = await host.waitFor(command.target, 20000, signal);
    const target = await host.waitForNaming(command.target, this.named(command), signal) || fallback;
    await host.pointAt(target, coach, timingScale, signal, command.narration || 'Open the highlighted APM evidence.', {activate: true});
    const types = {select_apm_service:'apm_service_selected',select_apm_environment:'apm_environment_selected',open_transaction_group:'transaction_group_opened',select_trace_sample:'trace_sample_selected',select_span:'span_selected',open_error_details:'error_details_opened',navigate_to_correlated_logs:'correlated_logs_opened'};
    return {type: types[command.type], details: command.value || {}, state_after: {app: 'apm'}};
  },

  // The run's APM search: the environment and window it opened on (the launch URL kibana-bootstrap keeps
  // as `home`), with no query. Null when the run didn't open in APM.
  earned() {
    let config = null;
    try { config = JSON.parse(sessionStorage.getItem('incident-coach:auto-connect') || 'null'); } catch (_error) { return null; }
    const home = new URL(config?.home || '/', location.origin);
    const match = /^((?:\/s\/[^/]+)?)\/app\/apm\b/.exec(home.pathname);
    if (!match) return null;
    return {
      space: match[1],
      environment: home.searchParams.get('environment') || config.runId || 'ENVIRONMENT_ALL',
      rangeFrom: home.searchParams.get('rangeFrom') || 'now-15m',
      rangeTo: home.searchParams.get('rangeTo') || 'now',
    };
  },

  // The service a step's page belongs to: the step's own, else the one the learner is looking at.
  service(command) {
    if (command.value?.service) return command.value.service;
    const shown = /\/app\/apm\/services\/([^/?#]+)\//.exec(location.pathname)?.[1];
    return shown ? decodeURIComponent(shown) : null;
  },

  // Where a step's control lives: the Service inventory (the services), a service's overview (its
  // transaction groups) or a transaction group's page (its trace samples, waterfall and Logs tab).
  // Null when the step doesn't say enough to find its page.
  page(command, earned) {
    const base = `${earned.space}/app/apm/services`;
    if (command.type === 'select_apm_service' || command.type === 'select_apm_environment') return {path: base, params: {}};
    const service = this.service(command);
    if (!service) return null;
    if (command.type === 'open_transaction_group') {
      return {path: `${base}/${encodeURIComponent(service)}/overview`, service, params: {transactionType: 'request', latencyAggregationType: 'avg'}};
    }
    const transaction = command.value?.transaction || (location.pathname.endsWith('/transactions/view') ? new URLSearchParams(location.search).get('transactionName') : null);
    if (!transaction) return null;
    return {path: `${base}/${encodeURIComponent(service)}/transactions/view`, service, transaction, params: {transactionType: 'request', latencyAggregationType: 'avg', transactionName: transaction}};
  },

  onPage(page) {
    const here = location.pathname.replace(/\/$/, '');
    if (decodeURIComponent(here) !== decodeURIComponent(page.path)) {
      // A service's Transactions tab lists the same transaction groups as its overview.
      const transactionsTab = page.path.endsWith('/overview') && decodeURIComponent(here) === decodeURIComponent(page.path.replace(/\/overview$/, '/transactions'));
      if (!transactionsTab) return false;
    }
    return !page.transaction || new URLSearchParams(location.search).get('transactionName') === page.transaction;
  },

  searchDiffers(earned) {
    const params = new URLSearchParams(location.search);
    return params.get('environment') !== earned.environment || params.get('rangeFrom') !== earned.rangeFrom
      || params.get('rangeTo') !== earned.rangeTo || (params.get('kuery') || '') !== '';
  },

  // A learner can leave a step's page or change what APM shows mid-step. In gremlin runs, a learner who
  // opened APM's Settings (or left for Add data) left Show me with no control to use, and a window
  // narrowed to the last few minutes left no trace sample for the result to show. Every APM step acts on
  // one page with the run's search, so take the learner back to that page, with the run's environment
  // and window and no query, before the coach acts. A pushed URL and a popstate move APM in place,
  // without reloading Kibana, as they do for dashboards and the Alerts page.
  async returnHome(command, host, coach, signal) {
    if (!this.commands.has(command.type)) return true;
    const earned = this.earned();
    const page = earned && this.page(command, earned);
    if (!page) return true;
    const arrived = this.onPage(page);
    if (arrived && !this.searchDiffers(earned)) return true;
    coach.showTarget(null, arrived ? 'Putting the investigation search back so the evidence is visible…' : 'Going back to the page this step needs…');
    this.pushSearch(arrived ? location.pathname : page.path, arrived ? location.search : '', earned, page.params);
    const deadline = Date.now() + 15000;
    while (Date.now() < deadline && !(this.onPage(page) && !this.searchDiffers(earned) && this.ready(command, host))) await host.wait(100, signal);
    // Give APM a moment to fetch for the restored window before the coach points at a row.
    await host.wait(1000, signal);
    return this.onPage(page);
  },

  // The result card's page is the one the step opened: when the learner changes its window or query
  // while the coach acts or while they read the card, put the run's search back on that page.
  resultDiffers(command) {
    if (!this.commands.has(command.type) || !/\/app\/apm\/services\b/.test(location.pathname)) return false;
    const earned = this.earned();
    return Boolean(earned && this.searchDiffers(earned));
  },

  async restoreResult(command, host, coach, signal) {
    const earned = this.earned();
    if (!earned) return;
    coach.showTarget(null, 'Putting the investigation search back so the evidence is visible…');
    this.pushSearch(location.pathname, location.search, earned);
    const deadline = Date.now() + 6000;
    while (this.searchDiffers(earned) && Date.now() < deadline) await host.wait(100, signal);
    await host.wait(1000, signal);
  },

  // Open `path` with its parameters (`search`, then `defaults` for those it lacks) and the run's search.
  pushSearch(path, search, earned, defaults = {}) {
    const url = new URL(location.origin);
    url.pathname = path;
    const params = new URLSearchParams(search);
    const base = {comparisonEnabled: 'true', offset: '1d', serviceGroup: '', anomalyThreshold: 'major', ...defaults};
    for (const [key, value] of Object.entries(base)) if (!params.has(key)) params.set(key, value);
    params.set('environment', earned.environment);
    params.set('rangeFrom', earned.rangeFrom);
    params.set('rangeTo', earned.rangeTo);
    params.set('kuery', '');
    url.search = params.toString();
    history.pushState(history.state, '', url);
    dispatchEvent(new PopStateEvent('popstate', {state: history.state}));
  },

  // The step's control is on screen: the named service or transaction group, the trace's waterfall.
  ready(command, host) {
    const named = this.named(command);
    if (command.type === 'select_apm_service' || command.type === 'open_transaction_group') return Boolean(host.namedCandidate(command.target, named));
    return Boolean(document.querySelector("[data-test-subj='traceItemRowContent']"));
  }
});
