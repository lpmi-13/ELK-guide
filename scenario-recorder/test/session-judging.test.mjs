// How the audit judges a step the coach acted on, when a gremlin learner was busy on the page too. Two of
// G-13's findings were the gremlin's own doing: a search it started after a result card appeared, and a
// page it went to (the Elastic logo) while a card was up, judged as the step's pivot.
import assert from 'node:assert/strict';
import {test} from 'node:test';
import {LearnerTab, sameControl} from '../audit/session.mjs';

function makeTab() {
  const findings = [];
  const notes = [];
  const record = {fail: (code, message) => findings.push({code, message}), note: message => notes.push(message)};
  return {tab: new LearnerTab(null, record, {}), findings, notes};
}

// A step the coach acted on, with a pointer, a click and a result card whose rings were read.
function actedStep(extra = {}) {
  return {
    message: {step_id: 'scope', type: 'switch_query_language', mode: 'demonstration'},
    coachActs: true, clicks: [{}], inputs: [], pointerClicks: [{}], cursorSeen: true, cursorOutside: false,
    resultSeen: true, resultChecked: true, resultChecks: [], rings: 1, resultAt: 1000,
    apps: new Set(['discover']), resultOnDestination: false, ...extra,
  };
}

const page = busy => ({page: {url: 'http://localhost:5601/s/lab-x/app/discover#/', busy, pills: [], queryBar: null}});

test('a busy Discover under a result card fails, unless the learner changed the page after the card appeared', () => {
  const coach = makeTab();
  assert.deepEqual(coach.tab.resultProblems(actedStep(), page(true)), ['the result card was shown while Discover was still searching']);

  const learner = makeTab();
  learner.tab.learnerActedAt = 1500;
  assert.deepEqual(learner.tab.resultProblems(actedStep(), page(true)), []);
  assert.match(learner.notes[0], /change the learner made after the result card appeared/);

  // A gremlin action from before the card doesn't excuse it.
  const before = makeTab();
  before.tab.learnerActedAt = 900;
  assert.equal(before.tab.resultProblems(actedStep(), page(true)).length, 1);
});

test('a step that saw two pages fails as a pivot, unless the learner went to the other page', () => {
  const coach = makeTab();
  coach.tab.finishCommand(actedStep({apps: new Set(['discover', 'home'])}));
  assert.deepEqual(coach.findings.map(item => item.code), ['pivot_result_not_on_destination']);

  const learner = makeTab();
  learner.tab.finishCommand(actedStep({apps: new Set(['discover', 'home']), learnerLeft: true}));
  assert.deepEqual(learner.findings, []);
  assert.match(learner.notes[0], /went to another page during the step/);
});

test('a demonstration step the learner fought over is the control its own step works', () => {
  assert.equal(sameControl('set_time_range', {kind: 'time_window', subject: ''}), true);
  assert.equal(sameControl('set_time_range', {kind: 'surface_click', subject: 'superDatePickerShowDatesButton'}), true);
  assert.equal(sameControl('set_time_range', {kind: 'surface_click', subject: 'field-host.name-showDetails'}), false);
  assert.equal(sameControl('enter_kql', {kind: 'query', subject: ''}), true);
  assert.equal(sameControl('filter_top_value', {kind: 'surface_click', subject: 'field-event.outcome-showDetails'}), true);
  assert.equal(sameControl('expand_document', {kind: 'time_window', subject: ''}), false);
});
