# Gremlin testing ledger

Use this ledger to resume exploratory browser testing. Add a dated checkpoint after each batch that changes the findings or the next work. The runner and its options are documented in the [README](../README.md).

## 2026-11-28 checkpoint: Discover MVP complete

The MVP exercises the `http-error-regression` investigation in headless Chrome at 1280 × 800. The [runner](gremlin.mjs) starts a fresh lab run for every episode, makes seeded learner interactions through the UI, then follows each mode's visible route to a debrief. It stays within Discover's investigation controls. In code and artifacts, `challenge` is the solo mode.

The final batch used seed 41, episodes 0 and 1, eight exploratory actions per episode, and all three modes. **All six episodes passed with zero findings; all 48 selected actions were performed and every controller run reached `COMPLETED`.** The [batch summary](../recordings/gremlin/2026-11-27T20-53-53-378Z/summary.json) and each episode's actions, events, screenshots, and replay command are under `recordings/gremlin/2026-11-27T20-53-53-378Z/`.

| Mode | Episode 0 | Episode 1 |
| --- | --- | --- |
| Demo (`demonstration`) | Passed, 0 findings | Passed, 0 findings |
| Guided | Passed, 0 findings | Passed, 0 findings |
| Solo (`challenge`) | Passed, 0 findings | Passed, 0 findings |

Earlier batches exposed these issues, which were fixed and replayed before the final passing batch:

| Finding | Resolution |
| --- | --- |
| Demo result cards could describe evidence hidden by a learner's changed query, filter, or time window. | Restore the earned search before the action and result; refresh the result card if the learner changes the search while reading it. |
| A result card's `Continue` button could revert to `Advance`, letting the runner leave it too early. | Preserve the result card button state when a pending action finishes. |
| Reloading during a paused demo could receive `complete` before feedback existed, leaving a blank, stalled coach. | Reconnect now resends the paused step and shows Resume. |
| A learner click could close the date picker while the demo pointer moved to its input. | Reopen and retry the picker input; if a demo action still fails, offer a visible Try again control. |
| A late solo query event could arrive after answer submission and show a sequence error. | Ignore socket actions once feedback is final. |
| Guided recovery could click a stale `Continue` while the next command arrived. | The runner waits until the old result card is gone before choosing another control. |

Verification during this work: final six-episode browser sweep, 143 coach tests, 244 Python tests, protocol type check, and `git diff --check` passed. The learning service and Kibana gateway were rebuilt for the live sweep.

From `scenario-recorder/`, rerun the baseline with:

```sh
rtk env PW_CHANNEL=chrome node gremlin.mjs --seed 41 --episodes 2 --actions 8
```

Use an episode's `summary.json` replay command to repeat its saved actions and pauses. Browser timing can still change a replay's outcome, so inspect its event log and trace before treating a failure as a product bug. `recordings/` is ignored by Git; the results above remain in this ledger if local artifacts are removed.

## Planned on 2026-11-28: expand unexpected clicks within the investigation UI

The current action set favors known Discover controls: query, time picker, filter pills, result grid, coach controls, answer fields, and reload. The next pass should deliberately click other visible places in the investigation UI, including the chart, field sidebar, menus, flyouts, surrounding page chrome, and the coach card. Keep each episode in a fresh lab run.

1. Expand action selection to sample visible page regions and controls beyond the current list. Record the click coordinates, element role/text or test subject, page URL, open overlays, and coach state before and after each action so unexpected clicks replay and explain themselves.
2. Replace the runner's current immediate failure on leaving Discover with mode-aware checks: can the learner return to the investigation, resume the current step, reach a clear exit, or start again? Treat intentional Stop or navigation as outcomes to classify, and flag a genuinely unclear or unrecoverable state.
3. Keep the six-episode batch above as a regression gate. Start expanded sampling on this scenario in all three modes and at desktop and narrower viewports; use several new seeds before widening to other scenarios or Kibana pages.
4. For each new finding, replay its saved sequence, distinguish runner timing from product behavior, fix the product issue when confirmed, and add the result to this ledger.

## 2026-11-30 checkpoint: expanded Discover click pass

The expanded runner now samples visible chart, field sidebar, menu, flyout, page chrome, coach card, and navigation controls as well as the baseline actions. Each action records its coordinates, intended and actual target, URL, overlays, flyouts, query, and coach state before and after. Deliberate Stop, navigation, unsaved-changes prompts, return to Discover, and launcher restart are classified separately. Guided retries stop after two identical Show me failures. The runner keeps one fresh lab run per case, saves an exact replay command, and captures trace, DOM, screenshots, actions, and events on failure.

| Browser sweep | Result | Artifacts |
| --- | --- | --- |
| `http-error-regression`, desktop 1280 × 800, seed 52, expanded, all three modes | 3/3 passed; 24 exploratory actions covered all new regions | [batch](../recordings/gremlin/2026-11-30T21-55-07-259Z/summary.json) |
| Deliberate Stop, seed 55, all three modes | 3/3 passed; visible launcher offered restart | [demo](../recordings/gremlin/2026-11-30T21-59-41-927Z/http-error-regression_demonstration_seed-55_episode-0/summary.json), [guided and solo](../recordings/gremlin/2026-11-30T22-00-41-573Z/summary.json) |
| Forced navigation, seed 56, solo | Passed; browser Back returned to investigation | [replay](../recordings/gremlin/2026-11-30T22-02-44-102Z/summary.json) |
| `http-error-regression`, narrow 960 × 720, seed 54, expanded, all three modes | 3/3 passed; navigation returned to investigation in demo and guided | [batch](../recordings/gremlin/2026-11-30T22-12-17-408Z/summary.json) |
| `http-error-regression`, narrow 960 × 720, seed 53, expanded, all three modes, after product fixes | 3/3 passed, zero findings; rechecked the chart overlap sequence in a fresh run | [batch](../recordings/gremlin/2026-11-30T23-14-40-668Z/summary.json) |
| `discover-time-window`, desktop, seed 61, expanded | Demo and solo passed; guided initially failed when the field list was collapsed, then its exact saved action sequence passed after the fix | [original batch](../recordings/gremlin/2026-11-30T22-59-02-535Z/summary.json), [guided replay](../recordings/gremlin/2026-11-30T23-05-27-041Z/summary.json) |
| `http-error-regression`, baseline seed 41, two episodes in all three modes, after product fixes | 6/6 passed, zero findings | [batch](../recordings/gremlin/2026-11-30T23-06-45-821Z/summary.json) |

Seed 53 at 960 × 720 and seed 58 at 1280 × 800 also exposed product behavior and were replayed after fixes. Seed 53 demo initially failed when an open field preview put the coach card over a histogram ring; its [exact replay passed](../recordings/gremlin/2026-11-30T22-10-22-183Z/summary.json). Seed 58 guided initially could not advance after the table was hidden; its [exact replay passed](../recordings/gremlin/2026-11-30T22-41-34-398Z/summary.json). One seed 58 replay showed transient flyout/card overlap that an independent replay did not reproduce; the coach now relocates its card immediately when a flyout opens, and the post-fix replay passed. Timing remains a limit on interpreting a single replay.

| Confirmed finding | Fix and check |
| --- | --- |
| An unrelated field preview popover could remain open before Show me, placing the coach card over the chart evidence. | Close transient popovers before the guided or demo action; seed 53 saved demo replay passed. |
| Hiding the documents table left guided Show me unable to expand a result. | Use Discover's Show table button before resolving a result; seed 58 saved guided replay reached debrief. |
| Hiding the histogram during the `discover-time-window` result left its ring missing. | Restore the histogram before the result and after subsequent learner changes; seed 61 saved demo replay passed. |
| The coach host intercepted Cancel on Kibana's unsaved-changes modal. | Lower the host below the modal while it is open; seed 61 guided replay recorded Cancel and returned to the investigation. |
| Collapsing Available fields removed the `url.path` control needed for Show me. | Reveal the needed field group before previewing a field; seed 61 saved guided replay passed with zero findings. |

The optional Kibana `/internal/cloud_connect/cluster_details` 503 seen after visiting Home is recorded as a known silent Kibana response; it does not affect investigation recovery. The runner's browser audit still reports unexpected service failures.

Verification for this checkpoint: 147 coach unit tests and 2 recorder tests passed. The exact saved replays above passed after each fix. The original six-case seed 41 baseline also passed after the fixes, with zero findings across all 48 selected actions. The final narrow seed 53 sweep passed in all three modes. `git diff --check` and JavaScript syntax checks passed.

All four tasks in the 2026-11-28 plan are complete for Discover. Other Kibana applications were outside this click pass.
