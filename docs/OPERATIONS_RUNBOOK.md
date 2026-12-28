# DevSwarm Operations, Release Promotion, and Incident Runbook

## Service Level Objectives (SLOs) & Ownership

- **Service Name**: `devswarm-se`
- **Primary On-Call Owner**: repository maintainer. Targets below are illustrative and unmeasured.
- **Availability / CLI Run Completion SLO**: >= 99.0% verified staging readiness checks pass without unhandled crashes
- **Rollback Recovery Time Objective (RTO)**: <= 10.0 seconds for local packaged slot revert (measured in `rollback_drill.json`)
- **Health Signals Linked at Promotion**:
  - `devswarm config validate` exit code `0`
  - `compute_policy_version()` active config digest stability
  - `staging_record.json` `smoke_passed == true` matching promoted `artifact_digest`
  - `rollback_drill.json` `rto_met == true` matching promoted `artifact_digest`

## Release & Promotion Pipeline

1. **Build & Provenance**:
   - Planned CI (workflow currently excluded from Git) would run unit/integration tests (`pytest -q`), compiles bytecode, builds `devswarm_se-<version>-py3-none-any.whl`, and generate `provenance.json` + CycloneDX `sbom.json`.
   - `provenance.json` binds `artifact_digest` (SHA-256) to `commit_sha`, `ci_run_id`, and static security scan results.
2. **Staging Smoke & Timed Rollback Drill**:
   - `devswarm release stage-and-rollback --artifact <whl> --provenance <prov.json>` verifies live digest against provenance, extracts a wheel into a local staging slot outside the source checkout, runs CLI/config/health probes, reverts to the baseline release slot (`N-1`), and measures rollback duration against `--rto-seconds`.
3. **Production Promotion Authorization**:
   - Production deployment requires explicit release-owner authorization against the exact staged digest (`--live-prod-authorized` only when authorized against target environment).
   - `devswarm release promote` rejects mismatched digests, missing staging/rollback evidence, missing SLO targets, or missing owner/incident links.

## Incident-to-Backlog Workflow

- **Triage**: Any staging smoke failure, digest mismatch, policy violation, failed rollback drill, or escaped defect automatically halts promotion.
- **Incident Logging & Backlog Link**: Record incident ID, affected `commit_sha`, `artifact_digest`, and root cause in the engineering backlog (`docs/OPERATIONS_RUNBOOK.md#incident-to-backlog-workflow` / `.swarm/operations/incidents.jsonl`) with an assigned fix owner before re-enabling promotion.
- **Weekly DORA Review**: Track deployment frequency, lead time for changes, failed deployment recovery time, change fail rate, deployment rework rate, and 30-day escaped defects per service (`record_dora_snapshot`).
