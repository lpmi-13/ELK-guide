// Minimal rison codec for Discover's URL state (`_g` / `_a`). Rewriting that state is the reliable
// way to put a search back as it should be: Discover re-syncs its query, filters and time window
// from the URL, which avoids driving several fragile popovers just to delete what the learner added.
const KibanaRison = {
  notIdChar: " '!:(),*@$",

  parse(text) {
    let index = 0;
    const fail = () => { throw new Error(`Unreadable URL state near "${text.slice(index, index + 12)}"`); };
    const value = () => {
      const char = text[index];
      if (char === '(') {
        index += 1;
        const object = {};
        while (text[index] !== ')') {
          if (index >= text.length) fail();
          const key = value();
          if (text[index] !== ':') fail();
          index += 1;
          object[key] = value();
          if (text[index] === ',') index += 1;
        }
        index += 1;
        return object;
      }
      if (char === '!') {
        const next = text[index + 1];
        index += 2;
        if (next === 't') return true;
        if (next === 'f') return false;
        if (next === 'n') return null;
        if (next !== '(') fail();
        const list = [];
        while (text[index] !== ')') {
          if (index >= text.length) fail();
          list.push(value());
          if (text[index] === ',') index += 1;
        }
        index += 1;
        return list;
      }
      if (char === "'") {
        index += 1;
        let result = '';
        while (text[index] !== "'") {
          if (index >= text.length) fail();
          if (text[index] === '!') index += 1;
          result += text[index];
          index += 1;
        }
        index += 1;
        return result;
      }
      const number = /^-?\d+(\.\d+)?([eE][+-]?\d+)?/.exec(text.slice(index));
      if (number) {
        index += number[0].length;
        return Number(number[0]);
      }
      const start = index;
      while (index < text.length && !KibanaRison.notIdChar.includes(text[index])) index += 1;
      if (index === start) fail();
      return text.slice(start, index);
    };
    const result = value();
    if (index !== text.length) fail();
    return result;
  },

  encode(value) {
    if (value === null || value === undefined) return '!n';
    if (value === true) return '!t';
    if (value === false) return '!f';
    if (typeof value === 'number') return Number.isFinite(value) ? String(value) : '!n';
    if (Array.isArray(value)) return `!(${value.map(item => KibanaRison.encode(item)).join(',')})`;
    if (typeof value === 'object') {
      return `(${Object.entries(value).map(([key, item]) => `${KibanaRison.encode(key)}:${KibanaRison.encode(item)}`).join(',')})`;
    }
    const text = String(value);
    const bareId = text && !/^[-0-9]/.test(text) && ![...text].some(char => KibanaRison.notIdChar.includes(char));
    return bareId ? text : `'${text.replace(/!/g, '!!').replace(/'/g, "!'")}'`;
  },
};

globalThis.KibanaRison = KibanaRison;

// Explains why a KQL query did not do what the learner meant, from nothing but the query text, the
// data view's field names and (when known) the result count. Verified against Kibana 9.5.2 by
// capturing the Elasticsearch request: `field is 503` / `field = 503` go out as one free-text
// multi_match across every field (0 hits), and a bare `503` is free text that only finds the right
// documents by luck. Returns null when there is nothing specific to say, so the caller keeps its
// generic wording.
const QueryExplainer = {
  operator: /(^|[\s(])(?:not\s+)?([A-Za-z_@][\w.@-]*)\s*(?:==?|\s(?:is|equals)\s)\s*("[^"]*"|[^\s()]+)/gi,

  // Clause text outside quoted strings, so a colon inside "/api/x:1" is not read as a field link.
  unquoted(query) {
    return query.replace(/"(?:[^"\\]|\\.)*"/g, match => ' '.repeat(match.length));
  },

  known(field, fields) {
    const base = field.replace(/\.(keyword|text)$/, '');
    return fields.has(field) || fields.has(base);
  },

  distance(left, right) {
    const previous = Array.from({length: right.length + 1}, (_, index) => index);
    for (let i = 1; i <= left.length; i += 1) {
      let diagonal = previous[0];
      previous[0] = i;
      for (let j = 1; j <= right.length; j += 1) {
        const above = previous[j];
        previous[j] = Math.min(previous[j] + 1, previous[j - 1] + 1, diagonal + (left[i - 1] === right[j - 1] ? 0 : 1));
        diagonal = above;
      }
    }
    return previous[right.length];
  },

  closest(field, fields) {
    let best = null;
    for (const candidate of fields) {
      const score = QueryExplainer.distance(field.toLowerCase(), candidate.toLowerCase());
      if (!best || score < best.score || (score === best.score && candidate.length < best.field.length)) best = {field: candidate, score};
    }
    // Only a near miss is worth suggesting; a distant "closest" field would be a guess.
    return best && best.score <= Math.max(2, Math.floor(field.length / 3)) ? best.field : null;
  },

  // {kind, message, fix?, field?, value?} for the first mistake found, or null.
  explain(query, fieldNames = [], {resultCount = null} = {}) {
    const text = String(query || '').trim();
    if (!text) return null;
    const fields = new Set(fieldNames);
    const bare = QueryExplainer.unquoted(text);

    // missing_colon: `field is value`, `field = value`, `field == value`, `field equals value`.
    // Matched on the original text (the value may be quoted), ignoring anything inside quotes.
    const wrong = [...text.matchAll(QueryExplainer.operator)]
      .filter(match => bare[match.index + match[1].length] === text[match.index + match[1].length])
      .filter(match => (fields.size ? QueryExplainer.known(match[2], fields) : match[2].includes('.')));
    if (wrong.length) {
      let fix = text;
      // Rewrite from the end so earlier offsets stay valid.
      for (const match of [...wrong].reverse()) {
        const start = match.index + match[1].length;
        const end = match.index + match[0].length;
        const negated = /^not\s+/i.test(text.slice(start, end));
        fix = `${fix.slice(0, start)}${negated ? 'not ' : ''}${match[2]}: ${match[3]}${fix.slice(end)}`;
      }
      return {
        kind: 'missing_colon',
        field: wrong[0][2],
        message: `Kibana searched every field for the text ‘${text}’. KQL links a field to a value with a colon.`,
        fix,
      };
    }

    const links = [...bare.matchAll(/(?<![\w.@-])([A-Za-z_@][\w.@-]*)\s*:/g)].map(match => ({field: match[1], index: match.index, end: match.index + match[0].length}));

    // unknown_field: the name before a colon is not a field in this data view.
    if (fields.size) {
      const unknown = links.find(link => !link.field.includes('*') && !QueryExplainer.known(link.field, fields));
      if (unknown) {
        const suggestion = QueryExplainer.closest(unknown.field, fields);
        return {
          kind: 'unknown_field',
          field: unknown.field,
          suggestion,
          message: `No field named ${unknown.field} in this data view.${suggestion ? ` Did you mean ${suggestion}?` : ''}`,
          fix: suggestion ? `${text.slice(0, unknown.index)}${suggestion}${text.slice(unknown.index + unknown.field.length)}` : undefined,
        };
      }
    }

    // value_absent: a valid `field: value`, but nothing in the window has that value.
    if (resultCount === 0 && links.length) {
      const link = links[links.length - 1];
      const raw = /^\s*("[^"]*"|[^\s()]+)/.exec(text.slice(link.end));
      const value = raw ? raw[1].replace(/^"|"$/g, '') : '';
      if (value && !/[*<>]/.test(value)) {
        return {
          kind: 'value_absent',
          field: link.field,
          value,
          message: `No ${link.field} values of ‘${value}’ in this window. Check the field's Top values.`,
        };
      }
    }

    // free_text_luck: a bare value with no field that happened to find documents.
    if (resultCount > 0 && !links.length && !/[<>=]/.test(bare) && !/\b(and|or|not)\b/i.test(bare) && !bare.includes('*')) {
      return {
        kind: 'free_text_luck',
        value: text,
        message: `This worked, but it searches every field for ${text}. Naming the field says what you mean.`,
      };
    }
    return null;
  },
};

globalThis.QueryExplainer = QueryExplainer;

// How long a step's opening card waits for the control it keeps clear of (see resolveAnchor).
const ANCHOR_WAIT_MS = 3000;

class KibanaAdapter {
  constructor() {
    this.registry = null;
    this.performing = false;
    this.typingIntervalMs = 70;
  }

  async initialize() {
    const registryUrl = globalThis.chrome?.runtime?.getURL
      ? chrome.runtime.getURL('selectors/kibana-9.5.json')
      : `${globalThis.__coachAssetBase || '/incident-coach/assets/'}selectors/kibana-9.5.json`;
    this.registry = await fetch(registryUrl).then(response => response.json());
  }

  resolve(name) {
    for (const selector of this.registry?.targets?.[name] || []) {
      const element = document.querySelector(selector);
      if (element && element.getClientRects().length) return element;
    }
    return null;
  }

  setNativeValue(element, value, {data = value, inputType = 'insertText', commit = true} = {}) {
    const prototype = element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(prototype, 'value').set.call(element, value);
    element.dispatchEvent(new InputEvent('input', {bubbles: true, inputType, data}));
    if (commit) element.dispatchEvent(new Event('change', {bubbles: true}));
  }

  // `clearFirst: false` types over the old value the way a person does after selecting it, so the box is
  // never empty on the way. Kibana's relative time count reads an empty box as a change of direction
  // ("hours ago" flips to "hours from now") and shows a validation error until the value is finished.
  async typeValue(element, value, signal, coach, {clearFirst = true} = {}) {
    element.focus();
    if (clearFirst) this.setNativeValue(element, '', {data: null, inputType: 'deleteContentBackward', commit: false});
    let typed = '';
    const characters = Array.from(String(value));
    const typing = {skip: false};
    this.activeTyping = typing;
    try {
      for (const [index, character] of characters.entries()) {
        if (signal?.aborted) throw new DOMException('Demonstration stopped', 'AbortError');
        if (typing.skip) {
          this.setNativeValue(element, String(value), {data: String(value).slice(typed.length), commit: false});
          break;
        }
        element.dispatchEvent(new KeyboardEvent('keydown', {key: character, bubbles: true}));
        typed += character;
        this.setNativeValue(element, typed, {data: character, commit: false});
        element.dispatchEvent(new KeyboardEvent('keyup', {key: character, bubbles: true}));
        if (index < characters.length - 1) await this.wait(this.typingIntervalMs, signal);
      }
      element.dispatchEvent(new Event('change', {bubbles: true}));
      coach?.clearActionTarget?.();
      await this.holdAction?.();
    } finally {
      if (this.activeTyping === typing) this.activeTyping = null;
    }
  }

  // Type into a Monaco editor (Discover's ES|QL editor) as a learner would. Monaco ignores synthetic key
  // events, but takes text inserted into its focused textarea (verified 9.5.2: document.execCommand
  // ('insertText') one character at a time, auto-closed brackets overtyped). Advance completes the rest at
  // once. Returns whether the editor then holds exactly the query.
  async typeIntoMonaco(editor, value, signal) {
    const area = editor.querySelector('textarea');
    if (!area) return false;
    const text = String(value);
    const shown = () => [...editor.querySelectorAll('.view-line')].map(line => line.textContent).join('\n').replace(/\u00a0/g, ' ');
    area.focus();
    document.execCommand('selectAll');
    const typing = {skip: false};
    this.activeTyping = typing;
    try {
      let index = 0;
      for (; index < text.length; index += 1) {
        if (signal?.aborted) throw new DOMException('Demonstration stopped', 'AbortError');
        if (typing.skip) break;
        document.execCommand('insertText', false, text[index]);
        await this.wait(this.typingIntervalMs, signal);
      }
      if (index < text.length) document.execCommand('insertText', false, text.slice(index));
    } finally {
      if (this.activeTyping === typing) this.activeTyping = null;
    }
    await this.wait(150, signal);
    return shown().replace(/\s+/g, ' ').trim() === text.replace(/\s+/g, ' ').trim();
  }

  advanceTyping() {
    if (!this.activeTyping) return false;
    this.activeTyping.skip = true;
    return true;
  }

  async waitFor(name, timeout = 20000, signal) {
    const deadline = Date.now() + timeout;
    while (Date.now() < deadline) {
      const element = this.resolve(name);
      if (element) return element;
      await this.wait(100, signal);
    }
    throw new Error(`Kibana target not found: ${name}`);
  }

  // Resolves once Kibana can answer a click: it has drawn its own page, then the page has gone `quiet`
  // ms without a stall longer than `stall` ms. Kibana's ~200 start-up scripts run on the page's only
  // thread as they arrive, and nothing on the page responds while they do (measured 2026-12-01: up to 4 s
  // at a time on a throttled link, and the learner's "Begin" click did nothing for several seconds).
  // A tab in the background has its timers slowed to once a second, so it is never counted as quiet:
  // the wait continues once the learner looks at it. After `timeout` ms it resolves anyway.
  whenInteractive({quiet = 800, stall = 200, timeout = 45000} = {}) {
    const started = performance.now();
    const drawn = () => document.querySelector('#kibana-body, [data-test-subj="kibanaChrome"]');
    return new Promise(resolve => {
      let last = performance.now();
      let quietSince = last;
      const beat = () => {
        const now = performance.now();
        if (now - last > stall || document.hidden || !drawn()) quietSince = now;
        last = now;
        if (now - quietSince >= quiet || now - started >= timeout) resolve();
        else setTimeout(beat, 50);
      };
      setTimeout(beat, 50);
    });
  }

  // Resolve a step's anchor for the opening card, tolerating a target the registry does not hold
  // (some packs point add_filter at the filter bar) or one that never appears — returning null instead
  // of throwing. The anchor is only the control the card keeps clear of while it is read (nothing is
  // spotlit until the action starts); perform() resolves and drives the controls the step actually
  // acts on, so a missing anchor must never abort the demonstration. A stop/pause (AbortError) still
  // propagates so the run unwinds. Given the command, the anchor is the element the card's words are
  // about when that can be told: a named span, host or panel action rather than the first thing the
  // registry's selector happens to match.
  //
  // The opening card waits on this, so the wait is short: a control that isn't on the page yet (the
  // sort menu of a table hidden behind Field statistics) appears only once the action switches views,
  // and waiting it out left the learner with no coach on screen for half a minute.
  async resolveAnchor(name, signal, command = null) {
    if (command) {
      const application = (globalThis.KibanaApplicationAdapters || []).find(item => item.commands.has(command.type));
      const anchor = application?.anchor || (command.type === 'add_filter' ? () => this.resolve('kibana.add_filter') : null);
      const named = await Promise.resolve(anchor?.call(application, command, this, signal)).catch(error => {
        if (error.name === 'AbortError') throw error;
        return null;
      });
      if (named) return named;
    }
    if (!name || !this.registry?.targets?.[name]) return this.resolve(name);
    try {
      return await this.waitFor(name, ANCHOR_WAIT_MS, signal);
    } catch (error) {
      if (error.name === 'AbortError') throw error;
      return null;
    }
  }

  async perform(command, coach, {timingScale = 1, signal, readBeat, holdAction} = {}) {
    if (command.type === 'orient') return null;
    if (command.type === 'request_diagnosis' || command.type === 'request_answer') return null;
    this.performing = true;
    this.readBeat = readBeat;
    this.holdAction = holdAction;
    try {
      // A step acts on the run's own page: a learner who wandered off it is taken back first. Only a step
      // (with its command id), not the coach's own repairs, which act on the page the learner is on.
      if (command.command_id) {
        for (const application of globalThis.KibanaApplicationAdapters || []) await application.returnHome?.(command, this, coach, signal);
      }
      const applicationAdapter = (globalThis.KibanaApplicationAdapters || []).find(item => item.commands.has(command.type));
      if (applicationAdapter) {
        const startedOn = location.href;
        try {
          return await applicationAdapter.perform(command, this, coach, {timingScale, signal});
        } catch (error) {
          // A learner who clicks a link while the coach acts (APM's Settings, a second after Show me) takes
          // the control away with the old page. A surface that can find its step's page goes back there
          // and acts once more, rather than failing a step the learner asked to see.
          if (!command.command_id || !applicationAdapter.returnHome || location.href === startedOn || !/^Kibana target (not found|disappeared)/.test(error.message)) throw error;
          await applicationAdapter.returnHome(command, this, coach, signal);
          return await applicationAdapter.perform(command, this, coach, {timingScale, signal});
        }
      }
      // add_filter drives the Add-filter popover and resolves its own targets, so it must not
      // pre-resolve command.target (packs historically point it at the unregistered filter bar).
      if (command.type === 'add_filter') return await this.addFilter(command.value, coach, timingScale, signal);
      const target = await this.waitFor(command.target, 20000, signal);
      if (command.type === 'set_time_range') return await this.setTimeRange(command, target, coach, timingScale, signal);
      if (command.type === 'enter_query') return await this.enterQuery(command.value, coach, timingScale, signal, target);
      if (command.type === 'open_trace') return await this.openTrace(command, target, coach, timingScale, signal);
      throw new Error(`Unsupported semantic command: ${command.type}`);
    } finally {
      this.performing = false;
      this.readBeat = null;
      this.holdAction = null;
    }
  }

  // A surface that keeps its search outside Discover's URL state (APM's environment and window) says
  // whether the page differs from the run's search, and puts it back, so a result card can show its
  // evidence. A gremlin learner chose the last minute while the coach opened a service, and the
  // Transactions table the card talked about was empty.
  resultViewDiffers(command) {
    const application = (globalThis.KibanaApplicationAdapters || []).find(item => item.commands.has(command.type));
    return Boolean(application?.resultDiffers?.(command, this));
  }

  keepsResultView(command) {
    return Boolean((globalThis.KibanaApplicationAdapters || []).find(item => item.commands.has(command.type))?.resultDiffers);
  }

  async restoreResultView(command, coach, signal) {
    const application = (globalThis.KibanaApplicationAdapters || []).find(item => item.commands.has(command.type));
    if (!application?.resultDiffers?.(command, this)) return;
    await application.restoreResult(command, this, coach, signal);
  }

  async pointAt(target, coach, timingScale, signal, activity, {activate = false, showClick = true, hold = true, targetName = null, arrive = true} = {}) {
    // Every application adapter uses this path. Reveal controls inside scrollable panels before
    // placing the spotlight or cursor, so the visible pointer lands on the control we act on.
    const informationOnly = !activate && !showClick;
    // Caption the action before that scroll, so the card says what is happening while the list moves.
    if (!informationOnly && activity) coach.showTarget(null, activity);
    // Kibana can replace a control between finding it and pointing at it (a learner's click closes the
    // date box, and its input goes): find the live one first.
    if (target?.isConnected === false && targetName) target = await this.waitFor(targetName, 3000, signal);
    await coach.cursor.reveal(target, {timingScale, signal});
    // The card moves out of the way (and its text changes) first; the control lights up and the cursor
    // sets off only once it has settled, so two things never move at once.
    if (informationOnly) await coach.showInfo(target, activity);
    else await coach.showTarget(target, activity, {arrive});
    if (signal?.aborted) throw new DOMException('Demonstration stopped', 'AbortError');
    // A pointer with no click is an explanation, not an action. Use the same timed reading beat
    // as the other cards so the note shows a countdown and advances automatically. Advance can
    // still finish the beat early, and the cursor must land before the action can continue.
    if (informationOnly) {
      const read = this.readBeat ? this.readBeat(activity) : coach.waitForAdvance(signal);
      await Promise.all([coach.cursor.moveTo(target, {timingScale, signal}), read]);
      coach.clearActionTarget?.();
      return;
    }
    await coach.cursor.moveTo(target, {timingScale, signal});
    // Discover can replace a control while the cursor travels to it. Clicking the detached node
    // looks convincing but does nothing, so reacquire the live control and move the cursor there.
    for (let attempts = 0; activate && target.isConnected === false; attempts += 1) {
      if (!targetName || attempts >= 3) throw new Error(`Kibana target disappeared before click: ${targetName || activity}`);
      target = await this.waitFor(targetName, 3000, signal);
      await coach.cursor.reveal(target, {timingScale, signal});
      await coach.showTarget(target, activity);
      await coach.cursor.moveTo(target, {timingScale, signal});
    }
    if (showClick) coach.cursor.click();
    if (activate) target.click();
    if (activate && hold) {
      coach.clearActionTarget?.();
      await this.holdAction?.();
    }
  }

  relativeTimeRange(value = {}) {
    const relative = /^now-(\d+)([mhdw])$/i.exec(String(value?.from || ''));
    const amount = relative?.[1] || '10';
    const unitCode = (relative?.[2] || 'm').toLowerCase();
    const unitName = {m: 'minute', h: 'hour', d: 'day', w: 'week'}[unitCode] || 'minute';
    return {amount, unitCode, unitName, unitLabel: `${unitName}${amount === '1' ? '' : 's'}`};
  }

  // Read the window Kibana currently has applied — from the `_g` global state in the URL (the source
  // of truth however it was set), falling back to the date picker's button label. Mirrors the action
  // observer's readTimeRange so the demonstration can tell when a range is already what it would set.
  currentTimeRange() {
    const href = (typeof location !== 'undefined' && location.href) || '';
    const candidates = [href];
    try { candidates.push(decodeURIComponent(href)); } catch (_error) { /* malformed escape */ }
    for (const text of candidates) {
      const match = text.match(/time:\(from:([^,]+),to:([^)]+)\)/);
      if (match) {
        const clean = value => value.replace(/^['"]|['"]$/g, '').trim();
        return {from: clean(match[1]), to: clean(match[2])};
      }
    }
    const node = document.querySelector("[data-test-subj='dateRangePickerControlButton']")
      || document.querySelector("[data-test-subj='superDatePickerShowDatesButton']")
      || document.querySelector("[data-test-subj='dateRangePickerInput']");
    const label = (node?.textContent || node?.value || '').trim();
    const relative = /last\s+(\d+)\s*(second|minute|hour|day|week)s?/i.exec(label);
    if (relative) {
      const unit = {second: 's', minute: 'm', hour: 'h', day: 'd', week: 'w'}[relative[2].toLowerCase()];
      return {from: `now-${relative[1]}${unit}`, to: 'now'};
    }
    return {from: '', to: ''};
  }

  // A window's start as a date when it is one ('2026-11-07T14:00:00.000Z'), or null for "now-15m".
  absoluteStart(value = {}) {
    const text = String(value?.from || '').trim();
    if (!/^\d{4}-\d{2}-\d{2}T/.test(text)) return null;
    const date = new Date(text);
    return Number.isNaN(date.getTime()) ? null : date;
  }

  // A start as a learner types it into Kibana's date box, in the browser's time as Discover shows it
  // (verified 9.5.2: "Nov 7 14:00 to now" applies a fixed start; a bare "14:00 to now" is ignored).
  typedStart(date) {
    const pad = number => String(number).padStart(2, '0');
    return `${date.toLocaleString('en-US', {month: 'short'})} ${date.getDate()} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }

  // Set a window that starts at a fixed time and runs to now, typed into the date box as a learner
  // would. Unlike "the last 15 minutes", its start stays put while the investigation goes on.
  async setAbsoluteStart(command, start, toggle, coach, timingScale, signal) {
    const typed = `${this.typedStart(start)} to now`;
    const done = {type: 'time_range_changed', details: {from: command.value.from, to: 'now'}, state_after: {time_from: command.value.from, time_to: 'now'}};
    const applied = () => {
      const current = this.currentTimeRange();
      return Math.abs(new Date(current.from).getTime() - start.getTime()) < 1000 && /^now$/i.test(current.to || 'now');
    };
    if (applied()) {
      await this.pointAt(toggle, coach, timingScale, signal, `The window already starts at ${this.typedStart(start)}, so there's nothing to change here.`, {showClick: false});
      return done;
    }
    for (let attempt = 0; attempt < 3; attempt += 1) {
      // Discover may redraw the picker while the first histogram loads; open it again and retry.
      const liveToggle = attempt ? await this.waitFor('kibana.time_picker', 5000, signal) : toggle;
      await this.pointAt(liveToggle, coach, timingScale, signal, 'Open the date box.', {activate: true, hold: false, targetName: 'kibana.time_picker'});
      const input = await this.waitFor('kibana.time_input', 3000, signal).catch(error => {
        if (error.name === 'AbortError') throw error;
        return null;
      });
      if (!input) continue;
      try {
        await this.pointAt(input, coach, timingScale, signal, `Type the start, “${typed}”, and press Enter.`, {activate: true, hold: false, targetName: 'kibana.time_input'});
        await this.typeValue(input, typed, signal, coach);
        input.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));
      } catch (error) {
        // A learner click can close the date box while the pointer is moving toward its input.
        // Reopen it and try again while this step is still active.
        if (error.name === 'AbortError' || !/^Kibana target (not found|disappeared): kibana\.time_input/.test(error.message) || attempt === 2) throw error;
        continue;
      }
      const deadline = Date.now() + 3000;
      while (!applied() && Date.now() < deadline) await this.wait(100, signal);
      if (applied()) return done;
    }
    throw new Error('Kibana did not take the typed start. Try this step again.');
  }

  async setTimeRange(command, toggle, coach, timingScale, signal) {
    const start = this.absoluteStart(command.value);
    if (start) return this.setAbsoluteStart(command, start, toggle, coach, timingScale, signal);
    const range = this.relativeTimeRange(command.value);
    // If the window is already exactly what we'd set, opening the picker to re-enter the same range
    // is a confusing no-op (e.g. an incident whose recommended window matches the view's default).
    // Point at the picker, say it's already correct, and complete the step without touching it.
    const target = {from: String(command.value?.from ?? '').trim().toLowerCase(), to: String(command.value?.to ?? 'now').trim().toLowerCase()};
    const current = this.currentTimeRange();
    if (target.from && current.from.toLowerCase() === target.from && (current.to || 'now').toLowerCase() === target.to) {
      await this.pointAt(toggle, coach, timingScale, signal, `The window is already the last ${range.amount} ${range.unitLabel}, so there's nothing to change here.`, {showClick: false});
      return {type: 'time_range_changed', details: command.value, state_after: {time_from: command.value.from, time_to: command.value.to}};
    }
    let number = null;
    let unit = null;
    let apply = null;
    for (let attempt = 0; attempt < 3; attempt += 1) {
      // Discover may redraw the picker while the first histogram loads. Re-open it and retry the
      // visible controls rather than silently changing the URL and skipping the demonstration.
      const liveToggle = attempt ? await this.waitFor('kibana.time_picker', 5000, signal) : toggle;
      await this.pointAt(liveToggle, coach, timingScale, signal, 'Open the time picker.', {activate: true, targetName: 'kibana.time_picker'});
      number = this.resolve('kibana.time_value');
      unit = this.resolve('kibana.time_unit');
      apply = this.resolve('kibana.time_apply');
      if (number && unit && apply) break;
      const customRange = await this.waitFor('kibana.time_custom_range', 1200, signal).catch(error => {
        if (error.name === 'AbortError') throw error;
        return null;
      });
      if (!customRange) continue;
      try {
        await this.pointAt(customRange, coach, timingScale, signal, 'Choose Custom range.', {activate: true, targetName: 'kibana.time_custom_range'});
      } catch (error) {
        if (error.name === 'AbortError' || attempt === 2) throw error;
        continue;
      }
      number = this.resolve('kibana.time_value');
      unit = this.resolve('kibana.time_unit');
      apply = this.resolve('kibana.time_apply');
      if (number && unit && apply) break;
    }
    if (!number || !unit || !apply) throw new Error('Kibana time picker controls did not remain available. Try this step again.');
    await this.pointAt(number, coach, timingScale, signal, `Type ${range.amount} under Start date.`, {activate: true, hold: false, targetName: 'kibana.time_value'});
    number = await this.waitFor('kibana.time_value', 3000, signal);
    await this.typeValue(number, range.amount, signal, coach, {clearFirst: false});
    const unitPattern = new RegExp(`^${range.unitName}s?(?: ago)?$`, 'i');
    const unitOption = Array.from(unit.options || []).find(option => unitPattern.test(option.textContent.trim()));
    await this.pointAt(unit, coach, timingScale, signal, `Choose “${unitOption?.textContent.trim() || range.unitLabel}” as the unit.`, {activate: true, hold: false, targetName: 'kibana.time_unit'});
    unit = await this.waitFor('kibana.time_unit', 3000, signal);
    const matchingOption = Array.from(unit.options).find(option => unitPattern.test(option.textContent.trim()));
    unit.value = matchingOption?.value || range.unitCode;
    unit.dispatchEvent(new Event('input', {bubbles: true}));
    unit.dispatchEvent(new Event('change', {bubbles: true}));
    coach.clearActionTarget?.();
    await this.holdAction?.();
    await this.pointAt(apply, coach, timingScale, signal, `Apply the Last ${range.amount} ${range.unitLabel} range.`, {activate: true, targetName: 'kibana.time_apply'});
    return {type: 'time_range_changed', details: command.value, state_after: {time_from: command.value.from, time_to: command.value.to}};
  }

  async enterQuery(query, coach, timingScale, signal, existingInput = null, activity = 'Replace the search with the new query.') {
    const input = existingInput || await this.waitFor('kibana.query_bar', 20000, signal);
    await this.pointAt(input, coach, timingScale, signal, activity, {activate: true, hold: false});
    await this.typeValue(input, query, signal, coach);
    const submit = this.resolve('kibana.query_submit');
    if (submit) {
      // The button reads Update once the query has changed, and Refresh otherwise.
      const submitLabel = submit.textContent?.trim();
      await this.pointAt(submit, coach, timingScale, signal, submitLabel ? `Click ${submitLabel} to run the query.` : 'Run the query and refresh the results.', {activate: true});
    } else {
      input.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', bubbles: true}));
      await this.holdAction?.();
    }
    return {type: 'query_submitted', details: {query}, state_after: {query}};
  }

  async addFilter(filter, coach, timingScale, signal) {
    // Kibana 9.5.2 encodes negation in the operator ("is not"); honour an explicit negate flag
    // or a "not" operator. Verified popover selectors: addFilter -> filterFieldSuggestionList ->
    // filterOperatorList -> filterParams -> saveFilter. Any failure falls back to a KQL clause.
    const negate = filter.negate === true || /\bnot\b/i.test(String(filter.operator || ''));
    try {
      return await this.addFilterViaPopover(filter, negate, coach, timingScale, signal);
    } catch (error) {
      if (signal?.aborted) throw error;
      const input = await this.waitFor('kibana.query_bar', 20000, signal);
      const value = Array.isArray(filter.value) ? `(${filter.value.map(item => `"${item}"`).join(' or ')})` : `"${filter.value}"`;
      const clause = `${negate ? 'not ' : ''}${filter.field}: ${value}`;
      const query = input.value.trim() ? `(${input.value.trim()}) and ${clause}` : clause;
      await this.enterQuery(query, coach, timingScale, signal, input, `Add ${clause} to the query.`);
      return {type: 'filter_added', details: filter, state_after: {query, filters: [{field: filter.field, value: filter.value, negate}]}};
    }
  }

  async addFilterViaPopover(filter, negate, coach, timingScale, signal) {
    const addButton = await this.waitFor('kibana.add_filter', 20000, signal);
    await this.pointAt(addButton, coach, timingScale, signal, 'Open Add filter.', {activate: true});
    const fieldInput = await this.waitFor('kibana.filter_field', 8000, signal);
    await this.pointAt(fieldInput, coach, timingScale, signal, `Choose the ${filter.field} field.`, {activate: true, hold: false});
    await this.typeValue(fieldInput, filter.field, signal, coach);
    await this.pickComboOption(filter.field, signal);
    // "is one of" keeps any of several values (verified 9.5.2: a phrases filter, read on its pill as
    // "<field>: is one of a, b"); its value box is a combo box that takes each value with Enter.
    const values = Array.isArray(filter.value) ? filter.value.map(String) : [String(filter.value)];
    const named = String(filter.operator || '').toLowerCase();
    const operatorLabel = ['is', 'is not', 'is one of', 'is not one of'].includes(named) ? named
      : values.length > 1 ? (negate ? 'is not one of' : 'is one of') : negate ? 'is not' : 'is';
    const operatorInput = await this.waitFor('kibana.filter_operator', 8000, signal);
    await this.pointAt(operatorInput, coach, timingScale, signal, `Set the operator to "${operatorLabel}".`, {activate: true, hold: false});
    await this.typeValue(operatorInput, operatorLabel, signal, coach);
    await this.pickComboOption(operatorLabel, signal, true);
    const valueInput = await this.waitFor('kibana.filter_params', 8000, signal);
    if (/one of/.test(operatorLabel)) {
      const listed = values.length > 1 ? `${values.slice(0, -1).join(', ')} and ${values[values.length - 1]}` : values[0];
      await this.pointAt(valueInput, coach, timingScale, signal, `Enter ${listed}.`, {activate: true, hold: false});
      for (const value of values) {
        const input = this.resolve('kibana.filter_params') || valueInput;
        await this.typeValue(input, value, signal, coach);
        input.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));
        await this.wait(350, signal);
      }
    } else {
      await this.pointAt(valueInput, coach, timingScale, signal, `Enter the value ${filter.value}.`, {activate: true, hold: false});
      await this.typeValue(valueInput, values[0], signal, coach);
    }
    const save = await this.waitFor('kibana.filter_save', 8000, signal);
    await this.pointAt(save, coach, timingScale, signal, `Click ${save.textContent?.trim() || 'Add filter'} to apply it.`, {activate: true});
    await this.settle(400, timingScale, signal);
    const value = /one of/.test(operatorLabel) ? values : filter.value;
    return {type: 'filter_added', details: {...filter, value, operator: operatorLabel}, state_after: {}};
  }

  async pickComboOption(text, signal, exact = false) {
    await this.wait(400, signal);
    const options = [...document.querySelectorAll("[data-test-subj^='comboBoxOptionsList'] [role='option'], .euiComboBoxOption__content")];
    const norm = value => String(value).trim().toLowerCase();
    const match = options.find(option => exact ? norm(option.textContent) === norm(text) : norm(option.textContent).includes(norm(text))) || options[0];
    if (!match) throw new Error(`No combo option matched "${text}"`);
    match.click();
    await this.holdAction?.();
  }

  async openTrace(command, toggle, coach, timingScale, signal) {
    const visibleTraceElement = this.resolve('kibana.first_trace_value');
    const visibleTrace = visibleTraceElement?.textContent?.trim() || '';
    await this.pointAt(toggle, coach, timingScale, signal, 'Expand the first slow result to read its fields.', {activate: true});
    await this.settle(350, timingScale, signal);
    const traceElement = this.resolve('kibana.trace_field');
    const expandedTrace = traceElement?.matches?.("[data-test-subj='tableDocViewRow-trace.id-value']") ? traceElement.textContent.trim() : '';
    const traceId = visibleTrace || expandedTrace;
    if (!traceId) throw new Error('Expanded document did not expose trace.id');
    const traceSource = expandedTrace ? traceElement : visibleTraceElement;
    if (traceSource) {
      await this.pointAt(traceSource, coach, timingScale, signal, 'Read trace.id. Every service involved in this request carries this same ID.', {showClick: false});
    }
    const traceQuery = `scenario.id: "${command.run_id}" and trace.id: "${traceId}"`;
    const queryInput = await this.waitFor('kibana.query_bar', 20000, signal);
    await this.enterQuery(
      traceQuery,
      coach,
      timingScale,
      signal,
      queryInput,
      'Search for this trace ID instead of the service, to see every service in the same request.',
    );
    await this.wait(Math.min(6000, 500 * timingScale), signal);
    return {type: 'trace_opened', details: {trace_id: traceId}, state_after: {trace_id: traceId, query: traceQuery}};
  }

  // The demonstration's "What this shows" beat points at what a step produced, not at the control it
  // used. Resolve that evidence once Kibana has drawn it — the hit count after a refetch, Top values
  // after their stats load, the doc viewer's rows after scrolling them into view. Targets are
  // functions returning the live element, because a virtualized row can be re-rendered while it is
  // ringed; columns are result-table columns to ring. Either may be empty: the beat still explains.
  // `text` is what the card on screen says (the result card's evidence; a goal card passes its line).
  async findEvidence(command, signal, text = command.evidence) {
    const columns = command.learning_focus?.length ? command.learning_focus
      : command.type === 'add_column' && command.value?.field ? [command.value.field] : [];
    const chosen = command.evidence_focus || this.defaultEvidenceFocus(command);
    // A card rings what it talks about. The hit count sits beside the chart, query or pill, but it is
    // ringed only when the card says something about it ("the hit count drops to..."); a number the
    // card never mentions is one more box to look at, whatever it reads.
    const focus = chosen && {...chosen, count: /\bhit count\b/i.test(text || '')};
    // The fields the card talks about (a document's pinned rows, a Top values list, a filtered field):
    // the panel keeps their result-table columns clear as well, since those hold the same values.
    const fields = [focus?.field, ...(Array.isArray(focus?.fields) ? focus.fields : [])].filter(field => typeof field === 'string' && field);
    if (focus?.kind === 'columns') return {targets: [], columns: focus.fields || columns, fields};
    let targets = [];
    try {
      if (focus) targets = await this.evidenceTargets(focus, signal);
    } catch (error) {
      if (error.name === 'AbortError') throw error;
    }
    const primaryTargetIndex = focus?.kind === 'field_cardinality'
      ? (focus.fields || []).indexOf(focus.primary_field) : -1;
    return {targets, columns, fields, primaryTargetIndex};
  }

  defaultEvidenceFocus(command) {
    const value = command.value || {};
    const registered = (...names) => ({kind: 'registered', names});
    switch (command.type) {
      // Discover redraws its histogram; every panel of a dashboard follows the picker above them.
      case 'set_time_range': return /\/app\/dashboards/.test(location.pathname) ? registered('kibana.time_picker') : {kind: 'histogram'};
      case 'enter_kql': return {kind: 'query'};
      case 'add_filter':
      case 'filter_top_value':
      case 'set_filter_inclusion': return {kind: 'filter', field: value.field, value: value.value};
      case 'filter_field_present': return {kind: 'filter', field: value.field, value: 'exists'};
      case 'show_field_statistics': return {kind: 'field_cardinality', fields: value.fields || []};
      case 'open_surrounding_documents': return {kind: 'document', fields: ['message', 'trace.id']};
      case 'sort_column': return {kind: 'columns', fields: [value.field || '@timestamp']};
      case 'open_field_statistics': return {kind: 'top_values', field: value.field};
      case 'inspect_field': return command.target === 'kibana.esql_first_result' ? {kind: 'esql_row', value: value.value} : {kind: 'top_values', field: value.field};
      case 'expand_document': return {kind: 'document', fields: []};
      case 'switch_query_language': return registered('kibana.esql_editor');
      case 'enter_esql': return registered('kibana.esql_results');
      case 'interact_with_panel_value': return {kind: 'panel_filter', value: value.value, panels: [value.panel]};
      case 'inspect_panel': return registered('kibana.inspector_panel');
      case 'view_panel_underlying_data':
      case 'navigate_from_alert_to_source': return registered('kibana.result_count');
      case 'select_apm_service': return registered('kibana.apm_transactions_table');
      case 'open_transaction_group': return registered('kibana.apm_latency_distribution', 'kibana.apm_trace_sample_pager');
      case 'select_trace_sample': return registered('kibana.apm_waterfall');
      case 'select_span': return {kind: 'span_details'};
      case 'navigate_to_correlated_logs': return registered('kibana.apm_trace_logs');
      case 'select_inventory_type': return registered('kibana.inventory_map');
      case 'select_metric': return registered('kibana.metric_selector', 'kibana.inventory_map');
      case 'select_infrastructure_entity': return {kind: 'entity', value: value.value};
      // A host's logs stay in its details flyout; a pod's "Kubernetes Pod logs" link opens Discover.
      case 'navigate_from_metrics_to_logs': return registered(document.querySelector("[data-test-subj='infraAssetDetailsFlyout']") ? 'kibana.inventory_logs' : 'kibana.result_count');
      case 'open_alert': return {kind: 'alert_summary', scope: 'alertsFlyout'};
      case 'inspect_alert_reason': return {kind: 'alert_summary', scope: 'alertDetails'};
      default: return null;
    }
  }

  async evidenceTargets(focus, signal) {
    const registered = name => () => this.resolve(name);
    if (focus.kind === 'top_values') return [await this.topValuesEvidence(focus, signal)];
    if (focus.kind === 'document') return this.documentEvidence(focus.fields || [], signal, focus);
    if (focus.kind === 'registered') {
      await this.waitForTargets(focus.names, signal);
      if (focus.names.includes('kibana.result_count')) await this.resultsSettled(signal);
      return focus.names.map(registered);
    }
    if (focus.kind === 'esql_row') {
      await this.waitForNaming('kibana.esql_first_result', focus.value, signal, 8000);
      return [() => this.namedCandidate('kibana.esql_first_result', focus.value) || this.resolve('kibana.esql_first_result')];
    }
    if (focus.kind === 'panel_filter') {
      const panel = title => () => [...document.querySelectorAll("[data-test-subj='dashboardPanel']")]
        .find(node => node.querySelector("[data-test-subj='embeddablePanelTitle']")?.textContent?.trim() === title) || null;
      // A goal card that names a panel before anything is filtered (goal_focus) rings the panel alone:
      // with no value, findFilterPill would ring whichever pill happens to be there.
      const pill = focus.value == null || focus.value === '' ? [] : [() => this.findFilterPill(null, focus.value)];
      return [...pill, ...(focus.panels || []).filter(Boolean).map(panel)];
    }
    if (focus.kind === 'span_details') return this.spanDetailsEvidence(signal);
    if (focus.kind === 'entity') return [await this.entityEvidence(focus, signal)];
    if (focus.kind === 'inventory_outlier') {
      await this.waitForNaming('kibana.infrastructure_entity', focus.value, signal, 8000);
      return [registered('kibana.metric_selector'), () => this.namedCandidate('kibana.infrastructure_entity', focus.value)];
    }
    if (focus.kind === 'alert_summary') return this.alertSummaryEvidence(focus, signal);
    if (focus.kind === 'request_line') return this.requestLineEvidence(focus.text, signal, focus.through);
    if (focus.kind === 'table_row') return [await this.tableRowEvidence(focus, signal)];
    // A boolean check that should find nothing: the query that asked and Discover's "No results".
    if (focus.kind === 'no_results') {
      const prompt = () => document.querySelector("[data-test-subj='discoverNoResults']");
      const deadline = Date.now() + 8000;
      while (!prompt() && Date.now() < deadline) await this.wait(100, signal);
      return [registered('kibana.query_bar'), prompt];
    }
    // Field statistics (verified 9.5.2: one `dataVisualizerRow row-<field>` table row per field, its
    // distinct count in `dataVisualizerTableColumnDistinctValues`): each named field's row, so its name
    // and its count of distinct values are ringed together and the card keeps clear of both.
    if (focus.kind === 'field_cardinality') {
      const deadline = Date.now() + 10000;
      while (!document.querySelector("[data-test-subj='dataVisualizerTable-loaded']") && Date.now() < deadline) await this.wait(100, signal);
      return (focus.fields || []).map(field => () => document.querySelector(`[data-test-subj~='row-${String(field).replace(/['\\]/g, '\\$&')}']`));
    }
    // Wait for Discover's refreshed results, ringed count or not; a goal card can ask before they are first drawn.
    await this.waitForTargets(['kibana.result_count'], signal, 8000);
    await this.resultsSettled(signal);
    const count = focus.count ? [registered('kibana.result_count')] : [];
    if (focus.kind === 'histogram') return [registered('kibana.histogram'), ...count];
    if (focus.kind === 'query') return [registered('kibana.query_bar'), ...count];
    if (focus.kind === 'filter') {
      return [() => this.findFilterPill(focus.field, focus.value), ...count, ...(focus.histogram ? [registered('kibana.histogram')] : [])];
    }
    return [];
  }

  // Wait for each named target; one that never renders still leaves the others ringed. A page that a
  // step has just opened can take a while to draw them.
  async waitForTargets(names, signal, timeout = 15000) {
    const deadline = Date.now() + timeout;
    while (Date.now() < deadline && names.some(name => !this.resolve(name))) await this.wait(100, signal);
  }

  // The smallest visible element inside `scope` whose text matches, e.g. a label with its value.
  smallestWithText(scope, pattern) {
    let best = null;
    let bestArea = Infinity;
    for (const node of scope?.querySelectorAll('div, span, section, h2, h3, h4, tr') || []) {
      if (!pattern.test(node.textContent || '')) continue;
      const rect = node.getBoundingClientRect();
      const area = rect.width * rect.height;
      if (area && area < bestArea) {
        best = node;
        bestArea = area;
      }
    }
    return best;
  }

  // The line of the inspector's request that says what a panel counts. The request is in a Monaco editor,
  // which only renders the lines in view, so wheel down until that line is among them.
  // The first result row, in the table's order, whose `field` cell reads `value` — after a sort,
  // the first request on a new version (verified 9.5.2: grid cells carry their column and row index).
  // The grid draws only the rows near its viewport, so scroll down until that row exists, then leave
  // two rows above it in view: the card's "the rows above it" has to be on screen too. The target is a
  // function, because the grid can re-render the row while it is ringed.
  async tableRowEvidence(focus, signal) {
    const column = `[data-gridcell-column-id='${String(focus.field).replace(/['\\]/g, '\\$&')}']`;
    const find = () => {
      // A cell's own text carries the grid's keyboard hint ("2.4.0↵"); its content element holds the value.
      const value = cell => (cell.querySelector("[data-datagrid-cellcontent='true']") || cell).textContent.trim();
      const cells = [...document.querySelectorAll(column)].filter(cell => value(cell) === String(focus.value) && cell.getClientRects().length);
      cells.sort((left, right) => Number(left.getAttribute('data-gridcell-row-index')) - Number(right.getAttribute('data-gridcell-row-index')));
      return cells[0]?.closest('.euiDataGridRow, [role="row"]') || cells[0] || null;
    };
    const deadline = Date.now() + 8000;
    while (!document.querySelector(column) && Date.now() < deadline) await this.wait(100, signal);
    const table = document.querySelector("[data-test-subj='discoverDocTable']") || document.body;
    const scroller = this.scrollableAncestor(document.querySelector(column), table);
    if (scroller) {
      scroller.scrollTop = 0;
      await this.wait(150, signal);
      while (!find() && scroller.scrollTop + scroller.clientHeight < scroller.scrollHeight - 1) {
        scroller.scrollTop += Math.max(80, Math.round(scroller.clientHeight * 0.6));
        await this.wait(150, signal);
      }
      const row = find();
      if (row) {
        const rect = row.getBoundingClientRect();
        scroller.scrollTop = Math.max(0, scroller.scrollTop + rect.top - scroller.getBoundingClientRect().top - rect.height * 3);
      } else {
        scroller.scrollTop = 0;
      }
      await this.wait(150, signal);
    }
    return find;
  }

  // The inspector request's line holding text and, with through, the lines below it down to the first
  // holding through (at most three more), so a range's field and its bound are ringed together.
  async requestLineEvidence(text, signal, through = null) {
    const viewer = "[data-test-subj='inspectorRequestCodeViewerContainer']";
    const line = () => [...document.querySelectorAll(`${viewer} .view-line`)].find(node => node.textContent.includes(text)) || null;
    const deadline = Date.now() + 8000;
    while (!document.querySelector(`${viewer} .view-line`) && Date.now() < deadline) await this.wait(100, signal);
    // Monaco reads the legacy wheelDeltaY (verified 9.5.2: a synthetic event with only deltaY scrolls nothing).
    const wheel = () => document.querySelector(`${viewer} .monaco-scrollable-element`)
      ?.dispatchEvent(new WheelEvent('wheel', {deltaY: 120, wheelDeltaY: -120, wheelDelta: -120, bubbles: true, cancelable: true}));
    for (let attempt = 0; attempt < 40 && !line(); attempt += 1) {
      wheel();
      await this.wait(100, signal);
    }
    // It first appears at the bottom edge; bring it up into the middle of the code.
    const code = document.querySelector(viewer)?.getBoundingClientRect();
    for (let attempt = 0; attempt < 12 && line() && code && line().getBoundingClientRect().top > code.top + code.height / 2; attempt += 1) {
      wheel();
      await this.wait(100, signal);
    }
    if (!through) return [line];
    // Monaco reuses its line nodes, so their order in the document isn't the order on screen: sort by top.
    const below = () => {
      const start = line();
      if (!start || start.textContent.includes(through)) return [];
      const lines = [...document.querySelectorAll(`${viewer} .view-line`)]
        .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
      const after = lines.slice(lines.indexOf(start) + 1, lines.indexOf(start) + 4);
      const end = after.findIndex(node => node.textContent.includes(through));
      return end < 0 ? [] : after.slice(0, end + 1);
    };
    return [line, ...[0, 1, 2].map(index => () => below()[index] || null)];
  }

  // APM's span details flyout (verified 9.5.2) has no test subjects on its summary: a labelled Name and
  // a duration reading "3,400 ms (92% of transaction)". A failing span also lists its error.type.
  async spanDetailsEvidence(signal) {
    const flyout = () => [...document.querySelectorAll('.euiFlyout')].filter(node => node.getClientRects().length).pop() || null;
    const name = () => this.smallestWithText(flyout(), /^Name\s*\S/);
    const duration = () => this.smallestWithText(flyout(), /\d\s*(?:ms|s|μs)\s*\(\d+% of transaction\)/);
    const errorType = () => {
      const key = [...(flyout()?.querySelectorAll("[data-test-subj='dot-key']") || [])].find(node => node.textContent.trim() === 'error.type');
      return key?.closest('tr') || key?.parentElement || null;
    };
    const deadline = Date.now() + 8000;
    while (!(name() && duration()) && Date.now() < deadline) await this.wait(100, signal);
    return errorType() ? [name, duration, errorType] : [name, duration];
  }

  // What a selected host or pod reads. A host's details flyout leads with a tile for each metric; a pod
  // opens a small menu, so its own tile in the inventory is what shows the value.
  async entityEvidence({value, metric}, signal) {
    const tile = () => {
      const wanted = /memory/i.test(metric || '') ? 'infraAssetDetailsKPImemoryUsage' : 'infraAssetDetailsKPIcpuUsage';
      const flyout = document.querySelector("[data-test-subj='infraAssetDetailsFlyout']");
      return flyout?.querySelector(`[data-test-subj='${wanted}']`) || null;
    };
    const target = () => tile() || this.namedCandidate('kibana.infrastructure_entity', value);
    const deadline = Date.now() + 8000;
    while (!tile() && !document.querySelector("[data-test-subj='nodeContextMenu']") && Date.now() < deadline) await this.wait(100, signal);
    return target;
  }

  // An alert's identity and state, in its flyout or on its details page, plus the Reason that says what
  // crossed the rule's threshold (verified 9.5.2: a "Reason" heading above the text, no test subject).
  async alertSummaryEvidence({scope}, signal) {
    const root = () => document.querySelector(`[data-test-subj='${scope}']`);
    const title = () => root()?.querySelector("[data-test-subj='alertsFlyoutTitle'], [data-test-subj='alertDetailsPageTitle']") || null;
    const status = () => root()?.querySelector("[data-test-subj='alertLifecycleStatusBadge']") || null;
    // In the flyout the heading and its text share a wrapper; on the details page they are siblings.
    const reason = () => {
      const heading = [...(root()?.querySelectorAll('h1, h2, h3, h4, h5, h6') || [])].find(node => node.textContent.trim() === 'Reason');
      let text = heading?.nextElementSibling;
      while (text && !text.textContent.trim()) text = text.nextElementSibling;
      return text || this.smallestWithText(root(), /^Reason\s*\S/);
    };
    const deadline = Date.now() + 15000;
    while (!(title() && status() && reason()) && Date.now() < deadline) await this.wait(100, signal);
    return [title, status, reason];
  }

  // Discover keeps the previous hit count on screen while it refetches, and its global loading
  // indicator doesn't track that search. Wait for its own busy markers (the same ones the observer
  // reads) to clear — allowing a moment for one to appear — so the beat never rings a stale count.
  async resultsSettled(signal, {grace = 600, timeout = 8000} = {}) {
    const busy = () => document.querySelector("[data-test-subj='discoverDataGridUpdating'], [data-test-subj='loadingSpinner'], [data-test-subj='globalLoadingIndicator']");
    const startedAt = Date.now();
    let sawBusy = false;
    while (Date.now() - startedAt < timeout) {
      if (busy()) sawBusy = true;
      else if (sawBusy || Date.now() - startedAt >= grace) return;
      await this.wait(100, signal);
    }
  }

  // The pill for field (and value, when its test subject carries it); Add filter names the base field
  // and a Top values "+" its `.keyword` multi-field, so compare without the suffix.
  findFilterPill(field, value) {
    const pills = [...document.querySelectorAll("[data-test-subj*='filter-key-']")].map(node => {
      const subject = node.getAttribute('data-test-subj') || '';
      return {
        node,
        field: subject.match(/filter-key-([^\s]+)/)?.[1]?.replace(/\.(keyword|text)$/, ''),
        value: subject.match(/filter-value-([^\s]+)/)?.[1],
      };
    });
    // The test subject drops a value's spaces ("filter-value-failedtransactions").
    const wanted = value == null ? null : `filter-value-${String(value).replace(/\s+/g, '')}`;
    const namesValue = pill => wanted != null && (pill.node.getAttribute('data-test-subj') || '').includes(wanted);
    const sameField = field == null ? pills : pills.filter(pill => pill.field === field);
    return (sameField.find(namesValue) || sameField[0] || pills[pills.length - 1])?.node || null;
  }

  // A field's Top values popover (verified 9.5.2): the list renders once its stats load, one
  // `dscFieldStats-topValues-bucket` per value. Ring the row for `value`, or the whole list.
  async topValuesEvidence({field, value}, signal) {
    const popover = () => [...document.querySelectorAll('[data-popover-panel]')].filter(panel => panel.getClientRects().length)
      .find(panel => !field || panel.querySelector("[data-test-subj='fieldPopoverHeader_fieldDisplayName']")?.textContent?.trim() === field);
    const list = () => popover()?.querySelector("[data-test-subj='dscFieldStats-topValues']");
    const deadline = Date.now() + 8000;
    while (!list() && Date.now() < deadline) await this.wait(100, signal);
    const row = () => value == null ? null : [...(list()?.querySelectorAll("[data-test-subj='dscFieldStats-topValues-bucket']") || [])]
      .find(bucket => bucket.querySelector("[data-test-subj='dscFieldStats-topValues-formattedFieldValue']")?.textContent?.trim() === String(value));
    return () => row() || list() || popover() || null;
  }

  // The expanded event (verified 9.5.2): the doc viewer lists fields as `tableDocViewRow-<field>-name`
  // / `-value` cells, 25 rows to a page, inside a scrolling flyout body — so the fields a step needs
  // can be off-screen or on another page. Walk the page to learn where each sits; if one is on another
  // page, show 100 rows and walk again. Then pin them, which lifts them to the top of the table side
  // by side; without pin controls, scroll so they share the view (or start at the first).
  // `open` is for a page the step has just opened (Explore in Discover), whose table doesn't show these
  // fields as columns: the first record is opened to read them.
  async documentEvidence(fields, signal, {open = false} = {}) {
    if (open && !this.resolve('kibana.doc_viewer')) {
      await this.waitForTargets(['kibana.first_result'], signal, 20000);
      await this.resultsSettled(signal);
      this.performing = true;
      try { this.resolve('kibana.first_result')?.click(); } finally { this.performing = false; }
    }
    const {viewer, row, scroller: fieldsScroller} = await this.documentTable(signal, fields);
    const scroller = fields.length ? fieldsScroller : null;
    if (scroller) {
      let found = await this.locateRows(fields, row, scroller, signal);
      if (found.size < fields.length && await this.showMoreDocumentRows(viewer, signal)) {
        found = await this.locateRows(fields, row, scroller, signal);
      }
      if (found.size && await this.pinDocumentFields([...found.keys()], row, scroller, signal)) {
        scroller.scrollTop = 0;
      } else if (found.size) {
        const top = Math.min(...[...found.values()].map(span => span.top));
        const bottom = Math.max(...[...found.values()].map(span => span.bottom));
        const room = scroller.clientHeight;
        scroller.scrollTop = Math.max(0, bottom - top <= room ? top - (room - (bottom - top)) / 2 : top - 12);
      }
      await this.wait(150, signal);
    }
    return fields.map(field => () => row(field));
  }

  // The open document's field table: the viewer, a lookup for a field's row, and the element its rows
  // scroll in (null when they all fit). `fields` are the rows the step needs, and `press` shows a move it
  // makes to reach them (a plain click without it).
  async documentTable(signal, fields = [], press = null) {
    const viewer = await this.waitFor('kibana.doc_viewer', 8000, signal);
    // A logs view opens the record on its overview; the fields are on the Table tab (verified 9.5.2).
    const tableTab = viewer.querySelector("[data-test-subj='docViewerTab-doc_view_table']");
    if (tableTab && tableTab.getAttribute('aria-selected') !== 'true') {
      tableTab.click();
      await this.wait(300, signal);
    }
    const anyRow = () => viewer.querySelector("[data-test-subj^='tableDocViewRow-']");
    const deadline = Date.now() + 8000;
    while (!anyRow() && Date.now() < deadline) await this.wait(100, signal);
    const row = field => {
      const name = document.querySelector(`[data-test-subj='docViewerFlyout'] [data-test-subj='tableDocViewRow-${String(field).replace(/['\\]/g, '\\$&')}-name']`);
      return name?.closest("[role='row'], tr") || name;
    };
    // A learner can keep the table to the selected columns ("Selected only", verified 9.5.2: the switch
    // `unifiedDocViewerShowOnlySelectedFieldsSwitch`, which Kibana remembers across reloads). A gremlin
    // turned it on and reloaded, and the field Show me pins had no row: Show me failed at every attempt.
    const only = document.querySelector("[data-test-subj='docViewerFlyout'] [data-test-subj='unifiedDocViewerShowOnlySelectedFieldsSwitch']")
      || viewer.querySelector("[data-test-subj='unifiedDocViewerShowOnlySelectedFieldsSwitch']");
    if (fields.length && only?.getAttribute('aria-checked') === 'true' && !fields.every(field => row(field))) {
      if (press) await press(only);
      else {
        this.performing = true;
        try { only.click(); } finally { this.performing = false; }
      }
      const until = Date.now() + 3000;
      while (only.getAttribute('aria-checked') === 'true' && Date.now() < until) await this.wait(100, signal);
      await this.wait(200, signal);
    }
    return {viewer, row, scroller: anyRow() ? this.scrollableAncestor(anyRow(), viewer) : null};
  }

  // Pin the fields a step compares the way a learner would, one at a time, so the demonstration shows
  // how it's done. Kibana draws a row's pin only while the pointer is over that row (verified 9.5.2:
  // `.kbnDocViewer__fieldsGrid__pinAction` is transparent until then), and the coach's cursor is drawn,
  // not a real pointer, so the pin is shown while the cursor goes to it. A pinned row moves to the top.
  // False when the viewer has no pin controls (the result beat then scrolls the rows into view instead).
  async pinFieldsVisibly(fields, coach, timingScale, signal) {
    const {viewer, row, scroller} = await this.documentTable(signal, fields,
      button => this.pointAt(button, coach, timingScale, signal, 'Show every field, not only the selected ones.', {activate: true, hold: false}));
    const pinFor = field => document.querySelector(`[data-test-subj='docViewerFlyout'] [data-test-subj='unifiedDocViewer_pinControlButton_${String(field).replace(/['\\]/g, '\\$&')}']`);
    // The pins go one after another without a pause between them: the cursor and the highlight move
    // straight on to the next row, quicker than an ordinary move, and only the last pin is held.
    const quick = Math.min(timingScale, 0.7);
    const wanted = fields.filter(field => !/unpin/i.test(pinFor(field)?.getAttribute('aria-label') || ''));
    let shown = 0;
    for (const field of fields) {
      if (scroller) {
        let found = await this.locateRows([field], row, scroller, signal);
        if (!found.size && await this.showMoreDocumentRows(viewer, signal)) found = await this.locateRows([field], row, scroller, signal);
        const place = found.get(field);
        if (!place) continue;
        scroller.scrollTop = Math.max(0, place.top - (scroller.clientHeight - (place.bottom - place.top)) / 2);
        await this.wait(150, signal);
      }
      const pin = pinFor(field);
      if (!pin) return false;
      if (/unpin/i.test(pin.getAttribute('aria-label') || '')) continue;
      const shows = pin.closest('.kbnDocViewer__fieldsGrid__pinAction');
      shows?.style.setProperty('opacity', '1');
      // The cursor and spotlight show how it's done, so the card keeps its caption rather than
      // describing the pin.
      const last = field === wanted[wanted.length - 1];
      try {
        await this.pointAt(pin, coach, quick, signal, '', {activate: true, hold: last, arrive: shown === 0});
      } finally {
        shows?.style.removeProperty('opacity');
      }
      shown += 1;
      if (!last) await this.wait(120, signal);
    }
    if (shown) coach.clearActionTarget?.();
    if (scroller) scroller.scrollTop = 0;
    return true;
  }

  // Pin each field (verified 9.5.2: unifiedDocViewer_pinControlButton_<field>, labelled "Pin field" /
  // "Unpin field"; Kibana keeps pins per data view, and every run has its own). Pinning moves a row,
  // so find each one afresh. False when a field has no pin control to use.
  async pinDocumentFields(fields, row, scroller, signal) {
    for (const field of fields) {
      await this.locateRows([field], row, scroller, signal);
      const pin = document.querySelector(`[data-test-subj='docViewerFlyout'] [data-test-subj='unifiedDocViewer_pinControlButton_${String(field).replace(/['\\]/g, '\\$&')}']`);
      if (!pin) return false;
      if (/unpin/i.test(pin.getAttribute('aria-label') || '')) continue;
      this.performing = true;
      try { pin.click(); } finally { this.performing = false; }
      await this.wait(250, signal);
    }
    return true;
  }

  // Scroll through the doc viewer once, recording where each field's row sits in the scrolled content.
  async locateRows(fields, row, scroller, signal) {
    const found = new Map();
    const record = () => {
      const origin = scroller.getBoundingClientRect().top - scroller.scrollTop;
      for (const field of fields) {
        const rect = row(field)?.getBoundingClientRect();
        if (rect?.height && !found.has(field)) found.set(field, {top: rect.top - origin, bottom: rect.bottom - origin});
      }
    };
    scroller.scrollTop = 0;
    await this.wait(120, signal);
    record();
    while (found.size < fields.length && scroller.scrollTop + scroller.clientHeight < scroller.scrollHeight - 1) {
      scroller.scrollTop += Math.max(80, Math.round(scroller.clientHeight * 0.75));
      await this.wait(120, signal);
      record();
    }
    return found;
  }

  // Put the doc viewer's fields on one page (verified 9.5.2: its "Rows per page" control is
  // tablePaginationPopoverButton → tablePagination-100-rows; Kibana remembers it as discover:pageSize).
  async showMoreDocumentRows(viewer, signal) {
    const button = viewer.querySelector("[data-test-subj='tablePaginationPopoverButton']");
    if (!button) return false;
    this.performing = true;
    try {
      button.click();
      const choice = () => document.querySelector("[data-popover-panel] [data-test-subj='tablePagination-100-rows']");
      const deadline = Date.now() + 2000;
      while (!choice() && Date.now() < deadline) await this.wait(100, signal);
      const option = choice();
      if (!option) return false;
      option.click();
      await this.wait(400, signal);
      return true;
    } finally {
      this.performing = false;
    }
  }

  scrollableAncestor(node, boundary) {
    for (let element = node?.parentElement; element && element !== boundary.parentElement; element = element.parentElement) {
      const overflow = getComputedStyle(element).overflowY;
      if ((overflow === 'auto' || overflow === 'scroll') && element.scrollHeight > element.clientHeight + 4) return element;
    }
    return null;
  }

  // Close the popovers a demonstration step opened and left up (a field's Top values), so they don't
  // pile up over the next step's controls and evidence. Verified 9.5.2: an Escape keydown inside the
  // panel closes it. The doc viewer is a flyout, not a popover, so an opened event stays open.
  closeTransientPopovers() {
    const panels = [...document.querySelectorAll('[data-popover-panel]')].filter(panel => panel.getClientRects().length);
    this.performing = true;
    try {
      for (const panel of panels) {
        (panel.querySelector('[tabindex], button') || panel)
          .dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', code: 'Escape', keyCode: 27, bubbles: true, cancelable: true}));
      }
    } finally {
      this.performing = false;
    }
  }

  // Discover's chart can be hidden independently of its time range. A result
  // that explains the histogram must put it back before it points to the bars.
  histogramHidden() {
    return /\/app\/discover/.test(location.pathname) &&
      Boolean(document.querySelector("[data-test-subj='dscShowHistogramButton']")?.getClientRects().length);
  }

  async restoreHistogram(coach, signal) {
    if (!this.histogramHidden()) return false;
    const show = document.querySelector("[data-test-subj='dscShowHistogramButton']");
    const wasPerforming = this.performing;
    this.performing = true;
    try {
      await this.pointAt(show, coach, 1, signal, 'Show the histogram to read the time window.', {activate: true, hold: false});
      await this.waitFor('kibana.histogram', 8000, signal);
    } finally {
      this.performing = wasPerforming;
    }
    return true;
  }

  // Whether `command` carries on in the popover open now: it filters from the Top values of the same
  // field (`openFieldPopover` reuses an open one rather than clicking the field again, which would
  // close it). Then a demonstration leaves it open between the step that read it and this one.
  reusesOpenPopover(command) {
    const field = command?.value?.field;
    if (!field || !['filter_top_value', 'filter_field_present'].includes(command.type)) return false;
    const panels = [...document.querySelectorAll('[data-popover-panel]')].filter(panel => panel.getClientRects().length);
    return panels.length > 0 && panels.every(panel =>
      panel.querySelector("[data-test-subj='fieldPopoverHeader_fieldDisplayName']")?.textContent?.trim() === field);
  }

  // A demonstration may be interrupted while the Add filter editor is open. Cancel its
  // incomplete draft before replaying the step, then dismiss any field menus it opened.
  cancelIncompleteAction() {
    const cancel = this.resolve('kibana.filter_cancel');
    if (cancel?.getClientRects().length) cancel.click();
    this.closeTransientPopovers();
  }

  // Discover's URL state: the parsed `_a` (app) and `_g` (global) rison plus what is needed to write
  // it back. Null when this page has no Discover state to read.
  readDiscoverUrlState() {
    const hash = location.hash || '';
    const split = hash.indexOf('?');
    if (split < 0 || !/\/app\/discover/.test(location.pathname)) return null;
    const params = hash.slice(split + 1).split('&').map(part => {
      const at = part.indexOf('=');
      return at < 0 ? [part, null] : [part.slice(0, at), decodeURIComponent(part.slice(at + 1))];
    });
    const read = key => {
      const entry = params.find(([name]) => name === key);
      if (!entry?.[1]) return {};
      try { return KibanaRison.parse(entry[1]); } catch (_error) { return null; }
    };
    const app = read('_a');
    const global = read('_g');
    if (!app || !global) return null;
    return {hash, split, params, app, global};
  }

  // The visible candidate for target `name` whose text names `text` (a service, transaction, span,
  // chart value, entity or alert), else `fallback`. A pack names what to pick; a generic selector's
  // first match would be whichever row happens to come first.
  targetNaming(name, text, fallback) {
    if (text == null || text === '') return fallback;
    return this.namedCandidate(name, text) || fallback;
  }

  // An exact match first, so "POST /checkout" is never taken for "POST /checkout/retry".
  namedCandidate(name, text) {
    if (text == null || text === '') return null;
    const wanted = String(text).trim().toLowerCase();
    const read = element => element.textContent.trim().toLowerCase();
    const candidates = (this.registry?.targets?.[name] || []).flatMap(selector => Array.from(document.querySelectorAll(selector)))
      .filter(element => element.getClientRects().length);
    return candidates.find(element => read(element) === wanted) || candidates.find(element => read(element).includes(wanted)) || null;
  }

  // Lists and waterfalls render after the page does, and their first rows are not the ones a step is
  // about, so give the named row a moment to appear before settling for the fallback.
  async waitForNaming(name, text, signal, timeout = 6000) {
    if (text == null || text === '') return null;
    const deadline = Date.now() + timeout;
    while (Date.now() < deadline) {
      const named = this.namedCandidate(name, text);
      if (named) return named;
      await this.wait(100, signal);
    }
    return null;
  }

  // What the learner is looking at, for the service to check evidence against: the time range, the
  // query (KQL or ES|QL) and the filter pills, read from the URL state Kibana keeps however they were
  // set (`_g`/`_a`, or APM's rangeFrom/rangeTo/kuery parameters). Null when the page carries none.
  currentView() {
    const hash = location.hash || '';
    const split = hash.indexOf('?');
    const raw = split < 0 ? (location.search || '').replace(/^\?/, '') : hash.slice(split + 1);
    const params = new Map(raw.split('&').filter(Boolean).map(part => {
      const at = part.indexOf('=');
      let value = at < 0 ? '' : part.slice(at + 1);
      try { value = decodeURIComponent(value); } catch (_error) { /* keep it encoded */ }
      return [at < 0 ? part : part.slice(0, at), value];
    }));
    const rison = key => {
      if (!params.get(key)) return {};
      try { return KibanaRison.parse(params.get(key)) || {}; } catch (_error) { return null; }
    };
    const app = rison('_a');
    const global = rison('_g');
    if (!app || !global) return null;
    const time = global.time || (params.has('rangeFrom') ? {from: params.get('rangeFrom'), to: params.get('rangeTo')} : null);
    const esql = typeof app.query?.esql === 'string' ? app.query.esql : null;
    const language = esql != null ? 'esql' : app.query?.language === 'lucene' ? 'lucene' : 'kql';
    const query = esql ?? (typeof app.query?.query === 'string' ? app.query.query : params.get('kuery') || '');
    const filters = [...(global.filters || []), ...(app.filters || [])].map(filter => {
      const meta = filter.meta || {};
      const value = meta.type === 'phrases' || meta.type === 'range' ? meta.params : meta.params?.query ?? meta.value;
      return {field: meta.key || null, type: meta.type || 'phrase', value: value ?? null, negate: Boolean(meta.negate), disabled: Boolean(meta.disabled)};
    });
    if (!time && !query && !filters.length) return null;
    return {app: location.pathname.match(/\/app\/([^/?#]+)/)?.[1] || '', time_from: time?.from || null, time_to: time?.to || null, language, query, filters};
  }

  // Put Discover's search back to `state` (see the service's restore_state): drop whatever query and
  // filter pills are applied now and apply the ones the completed steps established instead. The
  // window is kept unless `includeTime` asks for it too (it is only reset when the query and filters
  // alone don't bring results back). `merge` keeps the learner's own query and pills and only re-adds
  // earned filters that are missing; `timeOnly` touches nothing but the window. Returns false when the
  // page has no Discover state to rewrite.
  restoreDiscoverState(state = {}, {includeTime = false, merge = false, timeOnly = false} = {}) {
    const current = this.readDiscoverUrlState();
    if (!current) return false;
    const {hash, split, params, app, global} = current;
    const dataViewId = app.dataSource?.dataViewId || app.index;
    const esql = typeof app.query?.esql === 'string';
    const pill = filter => {
      const value = filter.value == null ? '' : String(filter.value);
      // "is one of" (verified 9.5.2: meta type phrases, params and value the list of values).
      if (Array.isArray(filter.value)) {
        const values = filter.value.map(String);
        return {
          '$state': {store: 'appState'},
          meta: {alias: null, disabled: false, index: dataViewId, key: filter.field, negate: Boolean(filter.negate), params: values, type: 'phrases', value: values},
          query: {bool: {minimum_should_match: 1, should: values.map(item => ({match_phrase: {[filter.field]: item}}))}},
        };
      }
      // "Filter for field present" (verified 9.5.2: meta type exists, value "exists").
      if (filter.type === 'exists') {
        return {
          '$state': {store: 'appState'},
          meta: {alias: null, disabled: false, index: dataViewId, key: filter.field, negate: Boolean(filter.negate), type: 'exists', value: 'exists'},
          query: {exists: {field: filter.field}},
        };
      }
      return {
        '$state': {store: 'appState'},
        meta: {alias: null, disabled: false, index: dataViewId, key: filter.field, negate: Boolean(filter.negate), params: {query: value}, type: 'phrase'},
        query: {match_phrase: {[filter.field]: value}},
      };
    };
    if (timeOnly) {
      includeTime = true;
    } else if (merge) {
      const existing = [...(app.filters || []), ...(global.filters || [])];
      const holds = filter => existing.some(item => !item.meta?.disabled
        && String(item.meta?.key || '').replace(/\.(keyword|text)$/, '') === filter.field
        && (Array.isArray(filter.value) ? Array.isArray(item.meta?.params) && [...item.meta.params].map(String).sort().join() === filter.value.map(String).sort().join()
          : String(item.meta?.type === 'exists' ? 'exists' : item.meta?.params?.query ?? '') === String(filter.value ?? ''))
        && Boolean(item.meta?.negate) === Boolean(filter.negate));
      app.filters = [...(app.filters || []), ...(state.filters || []).filter(filter => !holds(filter)).map(pill)];
    } else {
      if (!esql) app.query = {language: 'kuery', query: state.query || ''};
      app.filters = (state.filters || []).map(pill);
      global.filters = [];
    }
    const time = state.time || state.baseline_time;
    if (includeTime && time?.from) global.time = {from: time.from, to: time.to || 'now'};
    this.writeDiscoverUrlState(current, app, global);
    return true;
  }

  // Discover is in ES|QL mode, but `state` (a step's restore_state or result_state) is a search in the
  // data view: the learner switched to ES|QL during a step that works in the data view. A step that
  // switches to ES|QL itself is left alone: finding Discover already there completes it.
  esqlInsteadOfDataView(state, command = null) {
    return state?.language === 'kql' && command?.type !== 'switch_query_language'
      && Boolean(this.readDiscoverUrlState()) && this.currentView()?.language === 'esql';
  }

  // Discover is on a data view, but `state` is a search in ES|QL: the learner pressed "Switch to Classic"
  // during an ES|QL step, or while its result card was up.
  dataViewInsteadOfEsql(state) {
    return state?.language === 'esql' && Boolean(this.readDiscoverUrlState()) && this.currentView()?.language !== 'esql';
  }

  // Take Discover back to ES|QL with the query the earlier steps left (see the Discover adapter's returnToEsql).
  async returnToEsql(state, signal) {
    const discover = (globalThis.KibanaApplicationAdapters || []).find(item => item.name === 'discover');
    if (!discover) throw new Error('Discover could not go back to ES|QL.');
    await discover.returnToEsql(this, state?.esql, signal);
  }

  // Take Discover from ES|QL mode back to the run's data view (see the Discover adapter's leaveEsql).
  async leaveEsql(signal) {
    const discover = (globalThis.KibanaApplicationAdapters || []).find(item => item.name === 'discover');
    if (!discover) throw new Error('Discover could not go back to the data view.');
    await discover.leaveEsql(this, signal);
  }

  // Run an ES|QL query through Discover's URL state. 9.5's ES|QL editor is Monaco, which ignores
  // synthetic typing, so the coach points at the editor and applies the query this way instead.
  runEsql(query) {
    const current = this.readDiscoverUrlState();
    if (!current) return false;
    this.writeDiscoverUrlState(current, {...current.app, dataSource: {type: 'esql'}, query: {esql: query}}, current.global);
    return true;
  }

  writeDiscoverUrlState({hash, split, params}, app, global) {
    const encode = value => encodeURIComponent(KibanaRison.encode(value)).replace(/%(21|27|28|29|2A|2C|3A|40|24)/gi, escaped => decodeURIComponent(escaped));
    const replaced = new Map([['_a', encode(app)], ['_g', encode(global)]]);
    const rebuilt = params.map(([name, value]) => replaced.has(name)
      ? `${name}=${replaced.get(name)}`
      : value == null ? name : `${name}=${encodeURIComponent(value)}`);
    for (const [name, value] of replaced) if (!params.some(([key]) => key === name)) rebuilt.push(`${name}=${value}`);
    const next = `${hash.slice(0, split)}?${rebuilt.join('&')}`;
    if (next !== hash) location.hash = next;
  }

  // Field names the query explainer can check a query against: the Discover sidebar's field rows
  // plus, once loadFieldNames() has fetched them, every field of the current data view (the sidebar
  // collapses its Empty/Meta groups, so it alone would call real fields unknown).
  fieldNames() {
    const names = new Set(this.dataViewFields?.names || []);
    for (const node of document.querySelectorAll("[data-test-subj^='dscFieldListPanelField-']")) {
      names.add(node.getAttribute('data-test-subj').replace(/^dscFieldListPanelField-/, ''));
    }
    return [...names];
  }

  async loadFieldNames() {
    const dataViewId = (() => {
      const app = this.readDiscoverUrlState()?.app;
      return app?.dataSource?.dataViewId || app?.index;
    })();
    if (!dataViewId || this.dataViewFields?.id === dataViewId) return this.fieldNames();
    const space = location.pathname.match(/^\/s\/([^/]+)/)?.[1];
    try {
      const response = await fetch(`${space ? `/s/${space}` : ''}/api/data_views/data_view/${encodeURIComponent(dataViewId)}`, {credentials: 'same-origin'});
      if (response.ok) {
        const body = await response.json();
        this.dataViewFields = {id: dataViewId, names: Object.keys(body.data_view?.fields || {})};
      }
    } catch (_error) { /* the sidebar's fields are still usable */ }
    return this.fieldNames();
  }

  // A brief pause that only lets Kibana's DOM catch up after a click — a popover opening, a filter
  // applying. Unlike cursor moves and reading beats, a settle must NOT stretch with the demonstration's
  // slow timingScale (30×), or a quarter-second wait becomes a multi-second stall — e.g. the time
  // picker sitting open on "Open the time picker" for ~7s. Cap it at a short, deliberate beat while
  // leaving the un-scaled guided/"Show me" pace (timingScale 1) exactly as it was.
  settle(base, timingScale, signal) {
    return this.wait(Math.min(750, base * timingScale), signal);
  }

  wait(milliseconds, signal) {
    if (signal?.aborted) return Promise.reject(new DOMException('Demonstration stopped', 'AbortError'));
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        signal?.removeEventListener('abort', abort);
        resolve();
      }, milliseconds);
      const abort = () => {
        clearTimeout(timer);
        reject(new DOMException('Demonstration stopped', 'AbortError'));
      };
      signal?.addEventListener('abort', abort, {once: true});
    });
  }
}

globalThis.KibanaAdapter = KibanaAdapter;
