# AGENTS.md — rithmic-connector

The credential-gated, **read-only** Rithmic futures market-data connector for the FKS platform. This repository exists to be read — by brokers, prop firms and data vendors verifying what the software does to an account. There is no other component that touches the broker connection.

## Shared context

Read the shared agent context first: `soul.md` and `memory.md` (especially §6) in the [agents repo](https://github.com/nuniesmith/agents).

## The one rule that defines this repo

- **Read-only is enforced by constants plus tests, and it is absolute.** Never add order placement, order management, or anything that could be mistaken for it — not behind a flag, not "for later". If a task seems to need it, stop and take it to Jordan; the answer will almost certainly be a different repo.
- **One session per credential.** The R|Trader Pro phone app fights this connector for the session. "Permission denied" means another session is active — it does **not** mean a missing CME entitlement (that diagnosis was made once and retracted).
- Rithmic is the FKS *live-data* layer only once a passing edge exists; it is not a research tool. Jordan's data quote ($141.99/mo) is on hold — don't sign up for anything.
- Credentials never appear in code, tests, logs or commits. Presence and length only.
- Verify with `cargo test` / clippy; a PR is ready only when its own CI (`ci.yml`) is green on its own head.
