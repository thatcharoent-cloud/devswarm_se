# An offline calculator change

Preview the [real terminal transcript](TRANSCRIPT.md) or open the [asciicast v2 recording](calculator.cast) locally in a compatible player. The recording uses short aliases for temporary paths. Its run ID belongs to a different disposable checkout.

Follow the [installation steps](../../README.md) and run `python -m devswarm.demo`. The module ships in the wheel. [The brief](goal.md) is fixed. No target argument is accepted. A new temporary directory holds the calculator, Git history, worktrees and evidence. Keep the directory until review is complete.

The coordinator validates a scripted two-task plan. Backend changes only calc.py and tester changes only test_calc.py after backend. Inference, review and sandbox commands are simulated. The integrated test gate separately reads the exact Git blobs, checks them against the fixed fixture and runs real pytest in a fresh directory with a third check the workers cannot modify. No arbitrary generated program runs on the host. A scripted APPROVE verdict is not human acceptance.

Inspect the actual diff printed on success. From the printed demo directory, replace RUN_ID below with the printed ID.

```bash
devswarm status RUN_ID
git -C calculator diff main...swarm/RUN_ID
cat .swarm/runs/RUN_ID/PR.md
cat .swarm/runs/RUN_ID/READINESS.json
cat .swarm/runs/RUN_ID/acceptance.txt
```

The check covers existing addition, positive and zero exponents, and a negative base. Confirm the SHA matches the branch. A failure exits nonzero. Inspect the reported run directory. A fresh invocation starts a separate example.

For an optional design gate, start `python -m devswarm.demo --design`. Inspect the design, then in another terminal with the same environment change to the printed demo directory. Only if you accept, run `devswarm approve-design RUN_ID`. Press Enter in the original terminal to resume the scripted coordinator. Without approval it stops. The example omits the PM and QA-agent stages. Do not use the general CLI resume command for this fixed script.

Leave the candidate for inspection. Only a separate human decision with `devswarm approve RUN_ID` from the demo directory merges into the disposable main branch. To decline, use `devswarm reject RUN_ID --reason "Explain the concern"`. No remote is configured.
