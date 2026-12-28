# Calculator demo transcript

Recorded from the installed 0.3.0rc1 wheel built at c0748fd. The command was `python -m devswarm.demo`. Blank-line whitespace was normalized. Temporary paths were shortened to $DEMO, $VENV and $FIXTURE. The reviewer and its confidence are scripted. No approval command was executed.

[Walkthrough](README.md) · [Timed terminal recording](calculator.cast)

```text
Demo directory: $DEMO
Scripted mock inference, review and sandbox. Only the separate fixture pytest is real.
⚠️ Pre-existing test files detected (1: test_calc.py). Cumulative quality gates will run all repository tests.
📋 Plan generated: 2 tasks scheduled in dependency order.

🚀 Starting Task: [power-backend] Update calc.py (Role: backend)
🔍 Running deterministic quality gates for [power-backend]...
✅ Task [power-backend] passed quality gates and merged into swarm/run_20261228T063257504373Z

🚀 Starting Task: [power-tester] Update test_calc.py (Role: tester)
🔍 Running deterministic quality gates for [power-tester]...
✅ Task [power-tester] passed quality gates and merged into swarm/run_20261228T063257504373Z

📋 Run finalized: Integration branch swarm/run_20261228T063257504373Z (bffccfbc909f)
✨ Pull Request generated: $DEMO/.swarm/runs/run_20261228T063257504373Z/PR.md
   Readiness State : merge-ready (Risk Tier: low)
   Scripted mock reviewer Verdict: APPROVE (Confidence: 90%)

Only after inspecting the evidence, from the run launcher directory:
   devswarm approve run_20261228T063257504373Z
diff --git a/calc.py b/calc.py
index 4693ad3..0ddc923 100644
--- a/calc.py
+++ b/calc.py
@@ -1,2 +1,6 @@
 def add(a, b):
     return a + b
+
+
+def power(a, b):
+    return a ** b
diff --git a/test_calc.py b/test_calc.py
index d509f32..511537c 100644
--- a/test_calc.py
+++ b/test_calc.py
@@ -1,5 +1,10 @@
-from calc import add
+from calc import add, power


 def test_add():
     assert add(2, 3) == 5
+
+
+def test_power():
+    assert power(2, 3) == 8
+    assert power(5, 0) == 1

Candidate bffccfbc909f48c5901772eba73297626f46e2a7
============================= test session starts ==============================
platform darwin -- Python 3.13.7, pytest-9.2.0, pluggy-1.7.0 -- $VENV/bin/python
cachedir: .pytest_cache
rootdir: $FIXTURE
configfile: ../../../dev/null
collecting ... collected 3 items

test_calc.py::test_add PASSED                                            [ 33%]
test_calc.py::test_power PASSED                                          [ 66%]
test_acceptance.py::test_negative_base PASSED                            [100%]

============================== 3 passed in 0.01s ===============================

Evidence: $DEMO/.swarm/runs/run_20261228T063257504373Z/READINESS.json, $DEMO/.swarm/runs/run_20261228T063257504373Z/PR.md, $DEMO/.swarm/runs/run_20261228T063257504373Z/acceptance.txt
Pending human acceptance. From $DEMO run devswarm status run_20261228T063257504373Z
```
