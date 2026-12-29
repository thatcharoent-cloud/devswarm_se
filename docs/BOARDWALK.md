# Boardwalk • A human-reviewed multi-agent trial

The first Boardwalk passed its checks. The maintainer rejected it after trying it. That difference between passing tests and wanting to use the product was the most useful result of this experiment.

Boardwalk is a local task board built with Python's standard library, SQLite and inline HTML, CSS and JavaScript. We used disposable Git repositories, live models through OpenRouter, and Docker with Chromium and Selenium. The maintainer approved the specification and architecture and made the final product decision. A coding coordinator intervened during both runs.

![Boardwalk with seven sample tasks across Todo, Doing and Done](images/boardwalk-1440.png)

[Mobile view at 390 pixels](images/boardwalk-390.png) · Both captures use synthetic tasks in a fresh database, rendered from the accepted source.

## What changed after rejection

The first version could create, move, filter and delete tasks. Its large header and prominent form left too little room to scan the board. We kept the API and storage intact and changed the brief to prioritize finding a task and acting on it.

A coordinator supplied notes from three public references. The PM agent compared them and proposed browser checks.

| Reference | Decision | Check |
| --- | --- | --- |
| [Linear board layout](https://linear.app/docs/board-layout) | Keep all three statuses visible with counts | Verify equal lanes on desktop and stacked lanes on narrow screens |
| [Trello card filtering](https://support.atlassian.com/trello/docs/filtering-for-cards-on-a-board/) | Combine title or project search with an exact project filter | Intersect the filters, then clear both and verify the full list returns |
| [Notion board properties](https://www.notion.com/help/boards) | Put the project above the title and show progress alongside the next action | Create a task, move it through all states and reopen it |

## What needed intervention

- The architect invented API routes. The coordinator checked the existing handler and corrected the blueprint before the owner approved it.
- Generated QA files imported an absent server class and proposed skipped browser cases. The coordinator reused the existing Selenium fixtures, verified that new checks failed against the old UI and froze the corrected suite.
- The planner exceeded time and file limits. The validator rejected those plans. A revised six-task plan passed.
- Several development sessions exhausted output or outbound message limits. The coordinator narrowed the supplied context, assembled the model's dashboard response and applied scoped fixes through task worktrees. Changes included filtered counts, mobile sizing, progress semantics and a persistence test.
- Review caught missing form identifiers and input limits. We restored them and reran verification. A truncated review response required a second review with more output space. The final reviewer saw a shortened diff, so the coordinator also checked the search implementation directly.

## Evidence and limits

| Observation | Result |
| --- | --- |
| Original candidate | Local Git ID `15b818f`, changes requested |
| Revised candidate | Local Git ID `405301806f93`, accepted by the maintainer on 29 December 2026 UTC |
| Independent verification | 39 tests passed from a Git archive in an isolated container |
| DevSwarm gates | Compile, tests, security and end-to-end checks passed. Six of six criteria passed |
| Browser checks | 375, 390 and 1440 pixel layouts, keyboard actions, filtering, persistence and long titles |
| Inference | DeepSeek V3.2 initially, then V4.1 Flash 1214 during development and review |
| Observed OpenRouter spend | About USD 0.19 across the trial and revision, estimated from key usage changes. Excludes coordinator usage and local compute |

The Git IDs identify local trial commits. This report documents one assisted experiment. It does not establish independent adoption, unattended completion or a general cost benchmark. No Boardwalk deployment was made.

## What contributors can reproduce

From a development checkout with the test dependencies installed, run:

```sh
python -m pytest -q tests/devswarm/test_product_review.py tests/devswarm/test_run_recovery.py
```

These offline regressions exercise source validation, browser evidence checks, QA repair, budgeted retries and review coverage. They do not recreate the live run. The [runbook](OPERATIONS_RUNBOOK.md) describes the recovery behavior added **after** the experiment. A useful follow-up is to repeat the trial on another existing application and record how often the coordinator must intervene.
