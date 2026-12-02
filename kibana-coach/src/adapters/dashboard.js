globalThis.KibanaApplicationAdapters ||= [];

// Kibana's "Explore in Discover" panel action opens the panel's records in a new tab (verified 9.5.2:
// window.open of an /app/r?l=DISCOVER_APP_LOCATOR link), which would leave the coach — and the
// learner's session — behind in this one. Keep that one navigation in this tab instead. When the coach
// clicks it, hold the link so the step can report before the page goes (see `navigate`).
(() => {
  const nativeOpen = window.open;
  window.open = function open(url, target, features) {
    try {
      const destination = new URL(url, location.href);
      if (/\/app\/dashboards/.test(location.pathname) && destination.origin === location.origin && /\/app\/(r|discover)(\/|$)/.test(destination.pathname)) {
        const deferred = globalThis.__coachDeferredNavigation;
        if (deferred) deferred.url = destination.href;
        else location.assign(destination.href);
        return null;
      }
    } catch (_error) { /* not a URL we keep */ }
    return nativeOpen.call(window, url, target, features);
  };
})();

globalThis.KibanaApplicationAdapters.push({
  name: 'dashboard',
  commands: new Set(['set_dashboard_control', 'interact_with_panel_value', 'open_panel_drilldown', 'inspect_panel', 'view_panel_underlying_data']),

  panelAction(command) {
    return command.type === 'inspect_panel' ? 'embeddablePanelAction-openInspector' : 'embeddablePanelAction-ACTION_OPEN_IN_DISCOVER';
  },

  // A step opens on the panel it names and, for a panel action, on that action itself (shown, since it
  // otherwise only appears while the pointer is over the panel).
  async anchor(command, host, signal) {
    const home = this.home();
    if (home && !this.onHome(home)) return null;
    if (command.type === 'interact_with_panel_value') return this.panel(command.value?.panel, host, signal);
    if (command.type !== 'inspect_panel' && command.type !== 'view_panel_underlying_data') return null;
    const panel = await this.panel(command.value?.panel, host, signal);
    this.showPanelActions(panel);
    return panel?.querySelector(`[data-test-subj='${this.panelAction(command)}']`) || null;
  },

  // A panel's actions are `visibility:hidden; opacity:0` until it is hovered (verified 9.5.2:
  // `.embPanel__hoverActions`), and a highlight around them would be an empty box. The coach's pointer
  // isn't a real one, so hold them open while it points at them.
  showPanelActions(panel) {
    const bar = panel?.querySelector('.embPanel__hoverActions');
    if (!bar) return;
    bar.style.setProperty('visibility', 'visible', 'important');
    bar.style.setProperty('opacity', '1', 'important');
    bar.style.setProperty('pointer-events', 'auto', 'important');
  },

  hidePanelActions(panel) {
    const bar = panel?.querySelector('.embPanel__hoverActions');
    if (!bar) return;
    for (const property of ['visibility', 'opacity', 'pointer-events']) bar.style.removeProperty(property);
  },

  async perform(command, host, coach, {timingScale = 1, signal} = {}) {
    const value = command.value || {};
    const narration = command.narration || 'Use the dashboard in view mode.';
    await this.leaveEditMode(host, coach, signal);
    await this.restoreSearch(command, host, coach, signal);
    if (command.type === 'interact_with_panel_value') {
      await this.filterForValue(value, host, coach, timingScale, signal, narration);
      return {type: 'panel_value_selected', details: {value: String(value.value), panel: value.panel}, state_after: {app: 'dashboard'}};
    }
    if (command.type === 'inspect_panel' || command.type === 'view_panel_underlying_data') {
      const panel = await this.panel(value.panel, host, signal);
      this.showPanelActions(panel);
      const action = panel?.querySelector(`[data-test-subj='${this.panelAction(command)}']`)
        || (panel && await this.panelMenuAction(panel, command, host, coach, timingScale, signal))
        || await host.waitFor(command.target, 20000, signal);
      if (command.type === 'inspect_panel') {
        await host.pointAt(action, coach, timingScale, signal, narration, {activate: true});
        this.hidePanelActions(panel);
        await this.showRequests(host, signal);
        return {type: 'panel_inspected', details: {panel: value.panel}, state_after: {app: 'dashboard'}};
      }
      const deferred = globalThis.__coachDeferredNavigation = {url: null};
      try {
        await host.pointAt(action, coach, timingScale, signal, narration, {activate: true});
        const deadline = Date.now() + 5000;
        while (!deferred.url && Date.now() < deadline) await host.wait(100, signal);
      } finally {
        globalThis.__coachDeferredNavigation = null;
        this.hidePanelActions(panel);
      }
      return {type: 'panel_underlying_data_opened', details: {panel: value.panel}, state_after: {app: 'dashboard'}, navigate: deferred.url};
    }
    const target = host.targetNaming(command.target, value.value, await host.waitFor(command.target, 20000, signal));
    await host.pointAt(target, coach, timingScale, signal, narration, {activate: true});
    const types = {set_dashboard_control: 'dashboard_control_changed', open_panel_drilldown: 'panel_drilldown_opened'};
    return {type: types[command.type], details: value, state_after: {app: 'dashboard'}};
  },

  // The coach's steps use the dashboard in view mode. A learner can switch it to edit mode, where a
  // panel's hover bar trades Inspect for editing actions: in a gremlin run, Show me found no Inspect on
  // the panel and opened Explore in Discover instead. Verified 9.5.2: a pushed `_a=(viewMode:view)` and a
  // popstate leave edit mode in place (Exit edit is `dashboardViewOnlyMode`, shown only in edit mode).
  async leaveEditMode(host, coach, signal) {
    const editing = () => Boolean(document.querySelector("[data-test-subj='dashboardViewOnlyMode']"));
    if (!editing()) return;
    coach.showTarget(null, 'Switching the dashboard back to view mode…');
    const url = new URL(location.href);
    const [route, query = ''] = url.hash.slice(1).split('?');
    const params = new URLSearchParams(query);
    params.set('_a', KibanaRison.encode({viewMode: 'view'}));
    url.hash = `${route}?${params}`;
    history.pushState(history.state, '', url);
    dispatchEvent(new PopStateEvent('popstate', {state: history.state}));
    const deadline = Date.now() + 5000;
    while (editing() && Date.now() < deadline) await host.wait(100, signal);
    await host.wait(500, signal);
  },

  // A panel's hover bar shows only some of its actions; the rest are in its menu (verified 9.5.2: in edit
  // mode Inspect is there), which opens as a popover outside the panel. Open it and return the action.
  async panelMenuAction(panel, command, host, coach, timingScale, signal) {
    const toggle = panel.querySelector("[data-test-subj='embeddablePanelToggleMenuIcon']");
    if (!toggle) return null;
    await host.pointAt(toggle, coach, timingScale, signal, 'Open the panel’s menu.', {activate: true, hold: false});
    const subject = this.panelAction(command);
    const deadline = Date.now() + 3000;
    while (Date.now() < deadline) {
      const item = [...document.querySelectorAll(`[data-test-subj='${subject}']`)].find(node => !node.closest("[data-test-subj='dashboardPanel']"));
      if (item) return item;
      await host.wait(100, signal);
    }
    return null;
  },

  // A learner may have typed a query, added or pinned pills, or changed the window, and every panel
  // follows that search: in a gremlin run, a query that matched nothing left the status-code panel empty,
  // so the step had no value to click, and Explore in Discover would have carried the query on. Before
  // the coach acts, put back the search the earlier steps earned: their window (`restore_state.time`), no
  // query, and only the pills they earned (`earned_filter`, the value the isolate step selected, which
  // the service's restore_state doesn't track on a dashboard). Verified 9.5.2: a dashboard keeps its query
  // and pills out of the URL, but reads a pushed `_a` (replacing its query and pills) and `_g` (its window
  // and pinned pills) without a reload.
  async restoreSearch(command, host, coach, signal) {
    if (!/\/app\/dashboards/.test(location.pathname)) return;
    const earned = this.earnedFilters(command);
    const time = command.restore_state?.time || null;
    if (!this.searchDiffers(earned, time)) return;
    const url = this.restoredUrl(location.href, earned, time);
    if (!url) return;
    coach.showTarget(null, 'Putting the investigation search back so the evidence is visible…');
    history.pushState(history.state, '', url);
    dispatchEvent(new PopStateEvent('popstate', {state: history.state}));
    const deadline = Date.now() + 6000;
    while (this.searchDiffers(earned, time) && Date.now() < deadline) await host.wait(100, signal);
    // Give the panels a moment to fetch for the restored search before the coach points at one.
    await host.wait(1500, signal);
  },

  // The run's dashboard: the page the run opened on (kept by kibana-bootstrap at the handoff), when that
  // is a dashboard view.
  home() {
    let home = null;
    try { home = JSON.parse(sessionStorage.getItem('incident-coach:auto-connect') || 'null')?.home; } catch (_error) { return null; }
    const match = /^(\/(?:s\/[^/]+\/)?app\/dashboards)#(\/view\/[^?]+)/.exec(home || '');
    return match ? {path: match[1], route: match[2]} : null;
  },

  onHome(home) {
    return location.pathname === home.path && location.hash.slice(1).split('?')[0] === home.route;
  },

  // A learner can leave the run's dashboard mid-step: its breadcrumb opens the list of dashboards, and the
  // logo opens Home. In a gremlin run, the time-window step then had no date box to use and failed at
  // every Try again. Every step of a dashboard run acts on that dashboard, so take the learner back to it
  // first, keeping the window they chose (`_g`). Verified 9.5.2: from the list and from Home, a pushed URL
  // and a popstate bring the dashboard back in place, without reloading Kibana.
  async returnHome(command, host, coach, signal) {
    if (!this.commands.has(command.type) && command.type !== 'set_time_range') return true;
    const home = this.home();
    if (!home || this.onHome(home)) return true;
    coach.showTarget(null, 'Going back to the dashboard…');
    const global = this.globalState(location.href);
    const url = new URL(location.href);
    url.pathname = home.path;
    url.search = '';
    url.hash = global ? `${home.route}?_g=${KibanaRison.encode(global)}` : home.route;
    history.pushState(history.state, '', url);
    dispatchEvent(new PopStateEvent('popstate', {state: history.state}));
    const deadline = Date.now() + 15000;
    while (Date.now() < deadline) {
      if (this.onHome(home) && document.querySelector("[data-test-subj='dashboardPanel']")) return true;
      await host.wait(100, signal);
    }
    return false;
  },

  earnedFilters(command) {
    const plain = filter => filter && filter.field && filter.value != null && !Array.isArray(filter.value) && !filter.type && !filter.negate;
    return [...(command.restore_state?.filters || []), command.value?.earned_filter].filter(plain);
  },

  // Whether the page's search is other than the earned one: any query, a pill that isn't earned (or a
  // missing, negated or disabled one), or a window other than the earned window.
  searchDiffers(earned, time) {
    if ((document.querySelector("[data-test-subj='queryInput']")?.value || '').trim()) return true;
    const pills = [...document.querySelectorAll("[data-test-subj*='filter-key-']")].map(node => node.getAttribute('data-test-subj') || '');
    const holds = (subject, filter) => !/(^|\s)filter-(negated|disabled)(\s|$)/.test(subject)
      && subject.match(/filter-key-([^\s]+)/)?.[1]?.replace(/\.(keyword|text)$/, '') === filter.field
      && new RegExp(`(^|\\s)filter-value-${String(filter.value).replace(/\s+/g, '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(\\s|$)`).test(subject);
    if (pills.length !== earned.length || !earned.every(filter => pills.some(subject => holds(subject, filter)))) return true;
    if (!time?.from) return false;
    const current = this.globalState(location.href)?.time || {};
    const same = (a, b) => a === b || (!Number.isNaN(Date.parse(a)) && Date.parse(a) === Date.parse(b));
    return !(same(current.from, time.from) && same(current.to || 'now', time.to || 'now'));
  },

  globalState(href) {
    const [, query = ''] = new URL(href).hash.slice(1).split('?');
    const raw = new URLSearchParams(query).get('_g');
    if (!raw) return null;
    try { return KibanaRison.parse(raw); } catch (_error) { return null; }
  },

  // The dashboard's URL with the earned search: no pinned pills and the earned window in `_g` (the rest
  // of it, such as the refresh setting, kept), the earned pills and an empty query in `_a`.
  restoredUrl(href, earned, time) {
    const url = new URL(href);
    const [route, query = ''] = url.hash.slice(1).split('?');
    if (!route) return null;
    const params = new URLSearchParams(query);
    const global = {...(this.globalState(href) || {}), filters: []};
    if (time?.from) global.time = {from: time.from, to: time.to || 'now'};
    const pill = filter => ({
      '$state': {store: 'appState'},
      meta: {alias: null, disabled: false, key: filter.field, negate: false, params: {query: String(filter.value)}, type: 'phrase'},
      query: {match_phrase: {[filter.field]: String(filter.value)}},
    });
    params.set('_g', KibanaRison.encode(global));
    params.set('_a', KibanaRison.encode({filters: earned.map(pill), query: {language: 'kuery', query: ''}}));
    url.hash = `${route}?${params}`;
    return url.href;
  },

  // The dashboard panel titled `title` (verified 9.5.2: `dashboardPanel` wrapping the hover actions
  // and an `embeddablePanelTitle`), or null when none carries that title.
  async panel(title, host, signal) {
    const find = () => [...document.querySelectorAll("[data-test-subj='dashboardPanel']")]
      .find(panel => panel.querySelector("[data-test-subj='embeddablePanelTitle']")?.textContent?.trim() === title) || null;
    const deadline = Date.now() + 20000;
    while (title && !find() && Date.now() < deadline) await host.wait(100, signal);
    return find();
  },

  // Filter every panel to one chart value the way a learner can see and repeat (verified 9.5.2 Lens):
  // each legend entry carries a `legend-<value>` actions button whose menu offers
  // `legend-<value>-filterIn` ("Filter for"). A bar on the canvas has no element to point at.
  async filterForValue({value, panel: title}, host, coach, timingScale, signal, narration) {
    const panel = await this.panel(title, host, signal);
    const scope = panel || document;
    const subject = `legend-${value}`;
    const actions = () => [...scope.querySelectorAll("[data-test-subj^='legend-']")].find(node => node.getAttribute('data-test-subj') === subject && node.getClientRects().length);
    const deadline = Date.now() + 20000;
    while (!actions() && Date.now() < deadline) await host.wait(100, signal);
    const button = actions();
    if (!button) throw new Error(`Kibana target not found: legend entry ${value}`);
    // Point at the entry itself (its actions button only shows on hover), then open its menu.
    await host.pointAt(button.closest('.echLegendItem') || button, coach, timingScale, signal, narration, {activate: false, hold: false});
    button.click();
    const filterFor = () => [...document.querySelectorAll("[data-test-subj$='-filterIn']")].find(node => node.getAttribute('data-test-subj') === `${subject}-filterIn`);
    const menuDeadline = Date.now() + 5000;
    while (!filterFor() && Date.now() < menuDeadline) await host.wait(100, signal);
    if (!filterFor()) throw new Error(`Kibana target not found: Filter for ${value}`);
    await host.pointAt(filterFor(), coach, timingScale, signal, `Filter for ${value}, so every panel shows only it.`, {activate: true});
    // Let the pill land before the step reports, so the observer takes it as the coach's, not the learner's.
    const pillDeadline = Date.now() + 3000;
    while (!document.querySelector(`[data-test-subj*='filter-value-${CSS.escape(String(value))}']`) && Date.now() < pillDeadline) await host.wait(100, signal);
  },

  // Open the inspector's Requests view on its Request tab, which shows the query behind the panel's number
  // (verified 9.5.2: inspectorViewChooser → inspectorViewChooserRequests → inspectorRequestDetailRequest).
  // The Data view only repeats the chart's buckets, and the Statistics tab only gives a hit count.
  async showRequests(host, signal) {
    const chooser = await host.waitFor('kibana.inspector_view_chooser', 8000, signal).catch(() => null);
    if (!chooser) return;
    chooser.click();
    const option = () => document.querySelector("[data-test-subj='inspectorViewChooserRequests']");
    const deadline = Date.now() + 3000;
    while (!option() && Date.now() < deadline) await host.wait(100, signal);
    option()?.click();
    const request = () => document.querySelector("[data-test-subj='inspectorRequestDetailRequest']");
    const tabDeadline = Date.now() + 3000;
    while (!request() && Date.now() < tabDeadline) await host.wait(100, signal);
    request()?.click();
  },
});
