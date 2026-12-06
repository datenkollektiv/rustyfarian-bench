# ADR-004: The bench drives a SmartUSBHub itself, through its own client and a learned channel map

## Status
Accepted

## Context
A Mixed Signal Lab SmartUSBHub Pro 4CH USB2.0 (`HBP_USB2_4CH`) is attached to the bench host.
It switches VBUS and D+/D- per channel and reports each channel's voltage and current, over a USB CDC control port (`1a86:fe0c`, `/dev/ttyACM*`).
The bench wants it for current checks and fault injection (cold boot, power loss, losing the USB host) inside scenarios.
`serve` refuses a `probe` or `run` command on an unattended step, so a hub driven from consumer commands would never run on the Pi.
Board detection treats every `0x1A86` device and every `/dev/ttyACM*` as a candidate board, so it would probe the hub's control port.
Current readings are uncalibrated: about 10 mA resolution, nothing below about 30 mA, samples about every 10 ms.

## Decision
- Scenarios ask for hub actions declaratively, with the step modifiers `power`, `data` and `current`; the bench performs them, locally and under `serve`.
- `hub.py` is our own client for the protocol's fixed 6- and 7-byte frames, on pyserial; the vendor SDK is not a dependency.
- `hub map` learns which USB location sits behind each channel by switching channels off one by one, and stores it in a host-side `hub-map.toml`.
- At run time the picked port's USB location resolves its channel; nothing is toggled to find it.
- Detection never treats `1a86:fe0c` as a board.
- Power and data of every channel a run touched are restored in the same `finally` as `teardown`.

```mermaid
flowchart LR
    toml["bench.toml<br/>power / data / current"] --> config["config.py<br/>parse + validate"]
    config --> runner["runner.py / steps.py<br/>act at step start,<br/>sample during window,<br/>restore in finally"]
    runner --> hubmap["hub_map.py<br/>port location → channel"]
    runner --> hub["hub.py<br/>SmartUSBHub client<br/>(pyserial, V1/V2 frames)"]
    hubmap --> mapfile[("hub-map.toml<br/>host-side")]
    cli["cli: hub status / map /<br/>power / data / measure"] --> hub
    cli --> hubmap
    device["device.py<br/>excludes 1a86:fe0c"] -.-> runner
```

## Consequences
- Hub scenarios run on the Pi without opening a door for consumer commands on the host.
- The base install stays pyserial-only, and the client is tested against a fake serial port without hardware.
- A board replugged into another channel still resolves; a new hub or a moved hub needs `hub map` again.
- `hub map` cuts power to every board on the hub for a few seconds, so it runs on demand, never on each provision.
- Our client follows the protocol document by hand; a firmware change to the frames is ours to track.
- Current checks are trend checks: a powered C3 SuperMini without Wi-Fi already reads 0 mA, so `max_ma = 30` proves "radio off", not sleep; only states above about 30 mA (Wi-Fi, LEDs) are distinguishable.

## Alternatives Considered
|                        Alternative | Pros                                  | Cons                                           | Why Rejected                             |
|-----------------------------------:|:--------------------------------------|:-----------------------------------------------|:-----------------------------------------|
|      A `hub` command in `run`/`probe` | No schema change                      | `serve` refuses it on unattended steps         | Fault injection matters most on the Pi   |
|      Vendor SDK `smartusbhub` (PyPI) | Full API, maintained by the vendor    | New dependency, vendor licence, broad surface  | Six-byte frames do not justify it        |
|  `hub_channel` per board in config | Simple, explicit                      | Stale after every replug                       | Boards are replugged often on this bench |
| Toggle channels at run time        | No stored state                       | Resets the other boards on the hub every step  | Disturbs boards outside the job          |
