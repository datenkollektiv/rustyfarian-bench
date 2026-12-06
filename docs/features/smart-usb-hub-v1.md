---
gate: hardware
gate-note: each slice passes on the Pi with the SmartUSBHub Pro 4CH and the C3-MINI-1 (slice gates below)
desk-work: available
---

# Feature: Smart USB Hub v1

Scenarios measure a board's current and inject faults (cold boot, power loss, no USB host) through a SmartUSBHub on the bench host.
Architecture and the client/channel-map decisions: [ADR-004](../adr/004-smart-usb-hub.md).

## Schema

| Modifier  | Values                                         | Acts                                                          |
|:----------|:-----------------------------------------------|:--------------------------------------------------------------|
| `power`   | `"cycle"`, `"off"`, `"on"`                     | at step start; `cycle` = off, `power_off_s` (default 2 s), on |
| `data`    | `"off"`, `"on"`                                | at step start; VBUS stays on                                  |
| `current` | `{ min_ma, max_ma, peak_ma }`, at least one    | sampled over the step window, beside serial judging           |

```toml
[[examples.steps]]
say = "Cold boot: power off 2 s, then on"
power = "cycle"
expect = ['boot:']

[[examples.steps]]
say = "Wi-Fi is off again after the upload"
duration = 10
current = { max_ma = 30 }   # an idle C3 already reads 0: this cannot tell sleep from idle

[[examples.steps]]
say = "Firmware survives losing the USB host"
data = "off"
duration = 15
```

## Decisions
|                                                   Decision | Reason                                                     | Rejected Alternative               |
|-----------------------------------------------------------:|:-----------------------------------------------------------|:-----------------------------------|
|                 `power`, `data`, `current` step modifiers  | `serve` accepts declarative steps, not host commands       | A `hub` command in `run`/`probe`   |
|                       `power` and `reset` exclusive on a step | One way to restart per step                              | Order them                         |
| A `data = "off"` step allows only `duration` (+ `current`) | No serial while D+/D- are cut                              | Let `expect` time out              |
|          A `power = "off"` step allows only `duration` too | No serial while the board is off                           | Let `expect` time out              |
| No `expect` between an "off" and its matching "on", per mode | Fails at load, not after a 30 s timeout on the bench     | Judge at run time                  |
|  A board back under another tty name is followed by location | More ACM ports on the Pi make a rename after a cold boot plausible | Reopen the same name only |
|                   A lost link does not fail a `data = "off"` step | The loss is the point of the step                     | Fail as today                      |
|        `min_ma` and `max_ma` judge the mean, `peak_ma` the top sample | Readings are trend data at about 100 Hz              | Judge every sample                 |
|                          `min_ma` below 30 is a load error | The hub reads nothing below about 30 mA                    | Accept and always fail             |
|          Power and data restored in `teardown`'s `finally` | The next job finds a live board                            | Leave the state to the scenario    |
|                    A failed restore is a warning, not a verdict | Same rule as `teardown`                               | Turn it into `error`               |
|  No hub, no mapped channel, no answer in 1 s (one retry) is `error` | A bench fault, not a firmware fault               | `fail`                             |
|                    `current` with fewer than 5 samples is `error` | Window too short to judge                           | Judge what arrived                 |
|                 `current` only on `duration` steps (v1) | The window is the duration; on `expect` it ends at the match and mixes phases | Window to the match plus `settle` |
|        One lock per hub request; sampling in its own thread | Sampler and power/data requests (a Ctrl-C restore too) never interleave frames | One thread does everything |
|                       A retry overwrites the `.current<N>.csv` | Same rule as `.probe<N>.log`; the result keeps the last attempt | One file per attempt |
|  Results carry `hub = { channel, power, data, current }`; samples in `<example>-<stamp>.current<N>.csv` | Raw data beside the serial log | Samples inline in `results.jsonl` |
|               Own pyserial client; channel map from USB topology | See ADR-004                                         | Vendor SDK; `hub_channel` config   |
|               Detection, USB identity matching, `--port` and the pre-flash check never treat `1a86:fe0c` as a board | The hub's control port shares the CH340's VID          | Rely on espflash failing           |

## Constraints
- A scenario without hub modifiers behaves exactly as today, with or without a hub attached; every board adds a port listing before each flash (rounds 7 and 8).
- The base install stays pyserial-only.
- Readers of `results.jsonl` tolerate entries without the `hub` block.
- `hub map` runs on demand only: it cuts power to every board on the hub.
- `mypy --strict` covers tests, ruff line length 100, and no test needs a board or a hub.

## Slices
| Slice | Content                                                                    | Hardware gate                                                               |
|------:|:---------------------------------------------------------------------------|:----------------------------------------------------------------------------|
|     1 | Detection excludes `1a86:fe0c`; `hub.py`; `hub status/map/power/data/measure`; `just hub-*` | `hub map` on the Pi finds the C3's channel; `boards --probe` leaves the hub alone |
|     2 | `power` and `data` modifiers, restore in `finally`                         | C3-MINI-1 cold boot via `power = "cycle"`; data off/on without a reboot     |
|     3 | `current` modifier, CSV, `hub` results block                               | Wi-Fi connected vs idle differs measurably on the C3                        |

## Open Questions
- [ ] Does the 4CH firmware stream measurements (`0x1A`)? Polling works either way: a query round trip takes 1–3 ms on the Pi, so 100 Hz on one channel is cheap.
- [ ] All four channels were off when first queried: is the power-on default off, and should `hub map` set it (`0x0B`) to on, so a hub power loss does not leave every board dark?
- [ ] Does reopening a CH340/CP2102 port after `data = "on"` toggle DTR/RTS and reset the ESP, spoiling a "no reboot" check?
- [ ] Do the hub's channel labels 1–4 match the order of its internal hub ports, or does only `hub map` know? Yes: `hub map` on the Pi gave CH1–CH4 = `1-1.1`…`1-1.4` (2026-12-07).
- [ ] Does the Pi's service user reach `/dev/ttyACM*` of the hub through `dialout`, or does the `bench` role need a udev rule?
- [ ] Should `serve`'s board list show each board's hub channel?

## State
- [x] Design approved
- [x] Slice 1: detection exclusion, hub client, `hub` CLI, channel map
- [x] Slice 2: `power` and `data` modifiers
- [x] Slice 3: `current` modifier
- [x] Tests passing
- [x] Documentation updated (README step kinds and SmartUSBHub, CHANGELOG, AGENTS.md)
- [x] Each slice's gate passed on the Pi (all three passed 2026-12-07, on the C6)

## Session Log
- 2026-12-06 — Feature doc and ADR-004 created from a brainstorming session; goals are current measurement and fault injection
- 2026-12-06 — On the Pi the hub's DATA side enumerates as `1a86:8091` "USB HUB" (4 ports, high-speed) on usb 3-2, nothing behind it yet; the CMD port (`1a86:fe0c`, the SDK's only match) is not connected; `1a86:55d3` "USB Single Serial" on ttyACM1 is a CH343 board bridge, not the hub
- 2026-12-06 — The control port is labelled **COM** on this unit (the docs say CMD); on the Pi it is `1a86:fe0c` "SmartUSBHub", manufacturer `makerlabtools`, serial `2B98BDDFC1ECABCD`, cdc_acm `/dev/ttyACM2`, group `dialout`
- 2026-12-06 — First read-only queries (`tmp/smart-usb-hub-status.py`): firmware V2.0 (`fd 02 00`: CHANNEL byte = major, VALUE = minor), hardware 3 rev 0; `0xF2` answers the unknown-command echo (`ff ff`), so this firmware speaks V1/V2 frames only; every checksum matched; replies in 1–3 ms; all channels power off, data connected, 5 mV, 0 mA
- 2026-12-06 — C3 SuperMini on CH1, powered by the CH1 button (board LEDs lit): 4818 mV, 0 mA; a running C3 without Wi-Fi sits below the ~30 mA floor, so "sleep" is not a measurable state on this hub
- 2026-12-06 — DATA side on Pi usb 1-1 (`hub 1-1:1.0: 4 ports detected`); with the C3 on CH1 (VBUS 4.83 V) all four `1-1-portN/state` read `not attached`; polling CH1 current gave 1361 samples in 10 s (136/s), all 0 mA; logs in `tmp/smart-usb-hub/`
- 2026-12-06 — The first CH1 cable was charge-only; with a data cable the C3 SuperMini (`303a:1001`, `A0:F2:62:A6:7B:5C`) enumerates at **`1-1.1`** (CH1 = hub port 1), ttyACM0; still 0 mA while connected over native USB (680 samples); one open of the control port failed with `EBUSY` (another holder, gone seconds later, not found), so the client must report a busy hub as `error`, not hang
- 2026-12-06 — Slice 1 implemented: `hub.py`, `hub_map.py`, `hub` CLI, `just hub-*`, detection skips `1a86:fe0c` and `--port` at the hub ends with `PortRequired`; review fixes: map path checked before any power cut, I/O errors as one line, SIGTERM/SIGHUP restore power, corrupt frames resynced, 1 s per request (0.5 s × 2)
- 2026-12-06 — Slice 1 committed (b36ed51); slice 2 implemented: `power`/`data` modifiers, `hubsteps.py`, expected outages and port follow in `serial_lines.py`, restore before `teardown`, `run` restores power on SIGTERM/SIGHUP; `error` and `hub` only appear in result rows of hub steps
- 2026-12-07 — Pi: 0.9.1.dev1 provisioned; `hub status` needs `sudo` there (`/etc/rustyfarian-bench` is `root:bench 0750`); `hub map` mapped all four channels, but pyserial reported `1-1.3:1.0`/`1-1.4:1.0` for bridge boards and `1-1.1` for ACM boards, so the map now matches the port part only (`hub_map.port_path`); `hub status` warns instead of failing on an unreadable map; three boards drew 31–47 mA, VBUS 4.75 V without AUX power
- 2026-12-07 — Slice 1 gate passed: `hub status`, `hub map` (CH1–CH4) and `just pi-boards --probe` listed four boards (C6 and S3 on ttyACM, CH340 C3-MINI-1 and CP2102 WROOM-32 on ttyUSB) and no `1a86:fe0c` port
- 2026-12-07 — Slice 2 gate passed on the Pi: rustyfarian-network `c6/hub-gate` (untracked there), job 20261207-001636-a3b379, 4/4; after `power = "cycle"` a second `link up #1` (rssi -47 vs -49 before) proves a fresh boot; `data = "off"` 15 s and `data = "on"` 20 s passed, but the connect example prints nothing after the lease, so "no reboot" rests on the absence of boot lines; the DTR/RTS question for bridge boards stays open
- 2026-12-07 — Slice 3 planned and started: `current` only on `duration` steps (user decision), sampler thread with a request lock, `judge_current`, CSV beside the log
- 2026-12-07 — Slice 3 implemented and reviewed twice: `CurrentSampler` thread under a per-request lock, `judge_current` (a serial fail stays a fail), CSV written in a `finally`, `max_ma > peak_ma` refused, bounds judged on the printed mean; gate scenario `c6/hub-current` (untracked in rustyfarian-network)
- 2026-12-07 — AUX POWER connected: VBUS 5.08 V on all channels (4.72 V before); Pi on 0.9.1.dev2; slice 3 gate passed (`c6/hub-current`, 3/3): connected mean 86.4 mA (85–90, 3627 samples in 10 s, ~360/s), channel off mean 0.6 mA with 85 mA for the first ~40 ms (the hub's reading trails the switch); the C6 sits on CH3
- 2026-12-07 — External review fixes: `{port}` follows the reader's current port; the queue is drained right before a power or data "on" (a hook in `cycle`, also on Ctrl-C) and kept afterwards, so a `data = "on"` step judges its backlog; power and data cuts tracked separately (`HubSteps.cuts`), the expected outage ends only when both are back; a failed switch drops the queued lines
- 2026-12-07 — External review round 2: after a hub switch the cached board is dropped and the next example re-detects it pinned to its MAC (per board); `{port}` is resolved right before each hook, waiting for the tty at the board's location (a step fails if it does not return, unless a cut is active); no second drain before a hook after a hub "on"; the result and teardown get the port the board returned under; a bug where the cache was never dropped (`touched` read before the steps) was caught by a real-path test
- 2026-12-07 — External review round 3 and a fresh review kept finding port-identity gaps after hub cuts; refactored into one identity per board and one resolver (`identity.py`, ADR-005): six scattered stores removed, `--port` a starting hint once a location is known, trust cached only per device node; TDD: nine finding tests failed on 18a8eda and pass now
- 2026-12-07 — External review round 5 on c894042: a candidate is accepted only if it agrees with all evidence (configured `mac`, `usb_id`, `usb_serial`, learned MAC and location), and the learned location follows the confirmed device; `port_at` takes an `accept` filter; mid-example swaps in the same hub channel and two-port bridges documented as known limits
- 2026-12-21 — External review round 6 on 1514ff9 (five findings, all reproduced): the location is read before the flash and the tty resolved at it after (a board not back fails); a learned location reaches reader, prompts and hooks in later non-hub examples too; `hub map` and the map loader refuse two channels with one location; a timed window after a switch-on fails if the board has not reconnected by the end of the grace; `--port` at the hub is refused for `detect = false` boards, USB identity matching skips `1a86:fe0c`, and `usb_id = "1a86:fe0c"` is a config error; TDD, each finding test failed first
- 2026-12-21 — External review round 7 on b7e791f (three findings, all reproduced): a hub example without a location never takes a detected board from the cache (probed first, by MAC when known); with no MAC known the location is polled until the detect timeout, never open detection; `check_before_flash` refuses the hub port and a port without the configured `usb_id`/`usb_serial` (unlisted or unreadable listing included) before every flash of a `detect = false` board; `device` listers default to `None`, read at call time, so a test's `comports` reaches them
- 2026-12-21 — External review round 8 (three findings, all reproduced): the result and teardown name a port only after the pre-flash check accepted it (port-free teardown still runs); the hub-port refusal covers detected boards too (one listing, no probe); the MAC-less location loop starts no probe after its deadline and skips a wrong-chip tty until it goes, as `wait_for` does
- 2026-12-21 — External review round 9 on 881f9e4 (two reliability findings, no wrong-board operation left): a failing USB listing in teardown skips that command and keeps the result row; one deadline spans the location lookup, the probe there and the fallback `wait_for`, checked right before each probe, the first one included (timeout 0 probes nothing, as `wait_for`); the timeout message names the configured budget
