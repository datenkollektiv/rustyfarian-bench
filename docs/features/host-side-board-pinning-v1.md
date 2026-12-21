---
gate: hardware
gate-note: rustyfarian-kiteduino's `bench-submit c3-kiteduino hal_c3_led --part kiteduino-1` passes on the Pi beside `watchtower-1`
desk-work: available
---

# Feature: Host-side Board Pinning v1

Requested from rustyfarian-kiteduino (var/requests/rustyfarian-kiteduino-submit-part-2026-12-21.md), 2026-12-21.

A remote check names its board by the host's `parts.toml` name, so a public consumer repo needs no MAC.
Today `submit` pins only by a committed `mac`, which family rule B08 forbids, so two same-chip boards end the job as `error` under `--unique-board`.

## Decisions
| Decision | Reason | Rejected Alternative |
|---:|:---|:---|
| Client `submit --part NAME`; `POST /jobs` gains an optional `part` | Same shape as `flash --part` and `POST /flash` | Client resolves via `GET /boards` |
| The host resolves `part` with `BoardRegistry.resolve_target` | One resolution path; same 422 text as `/flash` | A second resolver for jobs |
| The resolved MAC goes into the job's `bench.toml` `mac` pin | The run waits for that MAC, so a swap after submit fails detection | Pin the resolved port |
| `part` replaces a committed `mac` from `bench.toml` | The request asks for it; the host knows its boards | Refuse the job on a conflict |
| `submit` checks the name against `GET /boards` before the build | An unknown name fails in seconds, not after a build | Fail only at `POST /jobs` |
| No `submit --port` in v1 | Only a verified port can be pinned, and that port has a name | `--port` as in `flash` |
| No `submit --probe` in v1 | `boards --probe` covers the unverified bridge boards | Copy `flash --probe` |
| `GET /boards` lists `features: ["submit-part"]`; the job echoes `part` | An older `serve` drops `part` silently and would run unpinned | Rely on the `serve` version string |
| The chip is checked only where known (a probed snapshot `chip`) | A never-probed native board is checked at run time by chip and MAC | Refuse every board without a known chip |
| The client prints its own `boards --probe` hint for an unverified part | `submit` has no `--probe`; the server text stays `resolve_target`'s | Change the shared 422 text |

## Constraints
- `POST /jobs` without `part` behaves exactly as today.
- The `bench.toml` schema and `results.jsonl` stay unchanged.
- `client.py` stays stdlib-only, and `remote.py` stays free of web-framework imports.
- Local `run` and `flash` are untouched.
- An unknown or unverified part never queues a job.

## Open Questions
- [x] How does a new client notice an older `serve` that silently drops `part` and runs unpinned?
  `submit --part` refuses before the build unless `GET /boards` lists `submit-part`, and warns with the job id when the reply lacks the `part` echo.
- [x] Does the job record (`job.json`, kiosk status) carry the part name?
  `job.json` carries `part` (defaulted, so an older record loads) but no MAC; the kiosk display stays a follow-up.
- [x] Does the run check the chip in `bench.toml` against the pinned board before flashing?
  Only where known: a probed chip must match, else 422; a never-probed native board is left to run-time detection.

## State
- [x] Design approved
- [x] Core implementation (`POST /jobs` `part`, client `submit --part`)
- [x] Tests passing (part resolution, 422 paths, pre-build check, mac replacement)
- [x] Documentation updated (README submit section, CHANGELOG; AGENTS.md lists no submit options)
- [ ] Pi run with two C3s attached (gate)

## Session Log
- 2026-12-21 — Feature doc created via /feature from the kiteduino request; host-side resolution chosen
- 2026-12-21 — Implemented `submit --part` and `POST /jobs` `part` with tests (mutation-checked) and docs; version 0.9.1.dev3; Pi gate open
