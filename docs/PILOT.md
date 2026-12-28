# Try a change before trusting it

DevSwarm SE helps a Python developer review a proposed change across multiple Git worktrees. A passing agent report alone leaves questions. Which files changed? Were the tests run against that commit? Who decides whether the change lands?

The offline demo makes those questions concrete. The [diagram](../README.md) shows the full workflow. In this fixed example, a backend worker implements power, a dependent tester updates tests, and the verification step checks a third case outside both workers' files. The real [terminal recording](../examples/mock_quickstart/calculator.cast) and [transcript](../examples/mock_quickstart/TRANSCRIPT.md) show a two-file change on bffccfbc909f with three pytest passes. The example remains unmerged. Inference, routine sandbox commands and reviewer judgment are scripted.

## 1. Reproduce the calculator

Use the [source setup](../README.md) at the intended revision or the [verified local wheel](RELEASE_NOTES.md). Follow the [calculator tutorial](../examples/mock_quickstart/README.md) to inspect the result. Find the negative-base test in acceptance.txt. It runs separately from the two files in the diff. A different run ID and Git SHA are expected.

## 2. Rehearse a feature review on an existing repository

Use the disposable calculator as the existing repository. Change to the demo root printed by your own run, with your virtual environment still active. In a fresh demo with just one run, execute these commands.

```bash
RUN_ID=$(basename .swarm/runs/run_*)
git -C calculator status --short
git -C calculator worktree list
git -C calculator rev-parse main "swarm/$RUN_ID"
git -C calculator diff --stat "main...swarm/$RUN_ID"
devswarm status "$RUN_ID"
cat ".swarm/runs/$RUN_ID/READINESS.json"
cat ".swarm/runs/$RUN_ID/acceptance.txt"
```

Compare the two revisions to base_sha and candidate_sha. Match the candidate to acceptance.txt. Inspect the full diff before trusting the summary. Stop on a mismatch, unexpected files or missing tests. Here the two tasks are done and final acceptance is pending. No approval is needed to finish this exercise.

For a real target, start with a trusted, disposable clone and a separate launcher directory. Agree on the small change, allowed paths, invariants and executable checks before implementation. Review the PM specification and architecture at their pauses, then compare QA mappings to those checks. See the [CLI workflow](../README.md) for the sequence. This extension requires separate provider authorization and sandbox validation. The scripted calculator cannot implement a new goal.

## 3. Check provider choices without sending a prompt

In an empty launcher directory outside the checkout, activate the installed environment and run these read-only checks.

```bash
devswarm config validate
devswarm providers doctor --mock
```

Find the five resolved paths and inspect the reviewer and backend bindings. The catalog indicates whether pricing data is listed. It cannot verify live availability, network access or costs. Before any live use, review [configuration and privacy](CONFIGURATION.md), the planner override, model names, exact destination, budget and authorization for each data class. Keep research, payload logging and code sharing disabled for this exercise. Never send private data to test a key.

## Opt-in collaboration plan

The owner chose discovery by people already interested in agent orchestration, Git worktrees and reproducible software checks. No invitations, messages, quotas or recruitment of acquaintances. Keep the material local until the owner separately authorizes publication and hosted verification passes. For a future public repository, make the demo and [bounded contribution ideas](ROADMAP.md) easy to find. Let interested readers initiate contact through sanitized issues or contributions. Only the maintainer may authorize external posts.

### Draft repository introduction

> I’m testing DevSwarm SE, a Python CLI for reviewing agent-generated Git changes. If you work on agent evaluation or Git isolation, you can try the [calculator walkthrough](https://github.com/thatcharoent-cloud/devswarm_se) in a clean environment. It uses scripted agents, creates a real Git diff and runs three real tests. It stops before merge. I’m especially interested in whether you can tell which commit was tested and what still needs your judgment. If you get stuck, the first confusing step and your Python version would help. Please leave out code, keys, logs and personal details.

Optional prompts for volunteers follow. Could you finish unaided? Where did you hesitate? Which evidence did you trust? Would you try it in a real repository? Which integration did you miss? Ask permission before retaining or quoting feedback. Use the [evidence log](ADOPTION_EVIDENCE.md) for aggregate findings. Direct vulnerabilities to the [private reporting route](../SECURITY.md).
