# AGENTS.md — fks-mobile

Kotlin Multiplatform client for the FKS platform: shared business logic + Compose Multiplatform UI targeting iOS, Android, desktop (JVM) and web (Wasm). Source code only — infrastructure (Docker, compose, CI/CD) lives in the `fks` repo.

## Shared context

Read the shared agent context first: `soul.md` and `memory.md` (especially §5 and §9) in the [agents repo](https://github.com/nuniesmith/agents).

## Standing state

- The app is **queued for TestFlight** (to test the FKS connection on oryx over Tailscale). **Architecture decisions need Jordan's explicit approval before building** — if a task implies one, stop and ask rather than picking a direction.
- The client talks to the live trading platform. Anything that can send commands toward live bots (kill switch, spawner controls) is real-money surface: no new control capability without Jordan's explicit go.
- No credentials or tokens in the repo or the app bundle; the app connects over the tailnet only.
- A PR is ready only when its own CI (`ci.yml`) is green on its own head.
