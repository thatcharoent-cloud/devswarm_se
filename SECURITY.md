# Security policy

## Private reporting

Email **thatcharoent@wit.edu** with the subject **DevSwarm security report**. This is the project maintainer's private reporting route. Do not disclose a suspected vulnerability in public issues, PRs, discussions or screenshots.

Provide the affected release or commit, platform, expected boundary, observed impact and the smallest reproduction you can create in a disposable repository. Replace sensitive values with synthetic examples. Do not include credentials, personal data, proprietary source, payloads, full logs or .swarm contents. Test only systems you control and have permission to test. If a key has been exposed, revoke it at its issuer.

The maintainer handles reports on a best-effort basis, prioritizes reproducible risks and may request clarification. There is no guaranteed response or fix time. Coordinate a fix and disclosure timing privately before sharing technical details. Report conduct concerns under the [code of conduct](CODE_OF_CONDUCT.md).

## Supported scope

Security fixes target current development and the latest release candidate under evaluation. Reports about earlier 0.x snapshots are welcome. No maintained backport series or production support commitment exists. Include an exact revision whenever possible.

Use a trusted local workspace. Treat model responses and repository inputs as untrusted. Never expose the local dashboard to the internet. Review the [privacy and consent limits](docs/CONFIGURATION.md) before working with any provider. The offline demo verifies a fixed fixture. It gives no assurance about arbitrary generated code.
