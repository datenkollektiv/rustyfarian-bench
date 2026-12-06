# AGENTS.md

> Use this file as the fast-path operating guide for AI coding agents.
> Prefer repository truth over assumptions — check the files referenced below.

## Project Overview

`rustyfarian-bench` is a Python CLI that runs guided, rerunnable hardware bench tests for the rustyfarian ESP32 crates.
Consumer repos describe boards and checks as TOML under `bench/`; this tool builds, flashes, reads serial output and judges each step.

## Architecture

- `cli.py` — `run`, `list`, `detect`, `submit`, `boards`, `flash`, `serve`, `kiosk`, `hub` subcommands (entry point `rustyfarian-bench`).
- `ui.py` — terminal output and prompts.
- `config.py` — loads `bench/bench.toml`, the optional git-ignored `bench/bench.local.toml` (per-machine `mac`, `usb_id`, `usb_serial`, `baud`) and `bench/<board>/*.toml` scenarios.
- `device.py` — polls serial ports and asks `espflash board-info` which chip answers; skips a SmartUSBHub control port.
- `serial_lines.py` — background pyserial reader that reopens the port across USB re-enumeration.
- `steps.py` — judges `expect` / `duration` / `confirm` steps against the line stream.
- `commands.py` — runs a host command (setup, teardown, `run` hooks) to completion in its own process group; POSIX only.
- `probe_lines.py` — a host command as a line source, so a probe step judges its stdout like serial lines.
- `runner.py` — one session: build, find board, flash, reset, guide steps, append to `results.jsonl`.
- `remote.py` — stdlib-only core of the remote bench: job files in `outbox/<id>/`, the refusal boundary, the child-process runner and the single worker, which also runs board probes.
- `remote.py` flash job — a generated one-step scenario (`flash_scenario`, `APP_UP`) run through the same `run` child with `--port`.
- `boards.py` — stdlib-only board list: attached ports, the `parts.toml` loader, verified MACs, the probe registry (per-port dedupe, 30 s cooldown) and `resolve_target` for a flash job's port or part.
- `probe_port.py` — `python -m` entry a probe runs as a child: `espflash board-info` on one port, one JSON line out.
- `flash_image.py` — stdlib-only `python -m` entry a job's flash runs: plans a merged image by its partition table (flat without one), writes it with `espflash write-bin`/`erase-region`, keeping NVS.
- `flash_image.py` `chip_of` reads the chip from the bootloader header.
- `server.py` — FastAPI app and `serve()` over `remote.py`: `/jobs`, `POST /flash`, `GET /boards`, `POST /boards/probe` and `GET /boards/probe/{id}`; imported only with the `serve` extra.
- `client.py` — `submit`: builds the image, uploads it with the scenario over `urllib` and polls for the verdict; `boards` lists and probes the host's boards; `flash` uploads an image for one board.
- `status.py` — stdlib-only kiosk status file: the small world-readable JSON record `serve` writes and the panel reads.
- `kiosk.py` — paints the status record onto the SPI panel's framebuffer; needs the `kiosk` extra (Pillow).
- `hub.py` — stdlib + pyserial SmartUSBHub client: the fixed 6/7-byte frames, power, data, voltage, current, polling.
- `hub_map.py` — learns which USB location sits behind each hub channel and stores it in `hub-map.toml`.
- `identity.py` — one identity per board (MAC, USB location, confirmed tty) and the resolver that every flash, hook, prompt, teardown and the serial reader ask for a port.
- `hubsteps.py` — a run's hub actions: `power`/`data` switches, the restore at the end, the `current` sampler thread, its judging and the `.current<N>.csv`.
- `kiosk_layout.py`, `kiosk_sleep.py`, `kiosk_touch.py` — stdlib-only screens as drawing primitives, idle bookkeeping and the evdev touch reader.

## Development Workflow

- `just setup` — a fresh clone: the locked venv with all extras; `just setup bench-host` adds the Ansible collections.
- `just verify` — no plaintext in `shared-secrets/`, ruff lint, format check, `mypy --strict`, pytest; the non-modifying gate.
- `just pre-commit` — `ruff format`, then `verify`.
- `just detect` — probe the connected boards.
- `just deploy-lint` — lint the bench host provisioning in `deploy/` (Ansible, cloud-init); needs the network, so it is not part of `verify`.
- `just audit` — pip-audit over the locked dependencies, all extras; needs the network, so it is not part of `verify`.
- Dependencies are managed with uv (`uv.lock` committed, Python pinned in `.python-version`); never use pip or a hand-activated venv.

## Key Conventions

- Never use `espflash monitor`: without a TTY it can leave a USB-JTAG chip in the flash stub.
- Build and flash commands come from the consumer's `bench.toml` (`commands.build`, `commands.flash` with `{port}`), not from this repo.
- `mypy --strict` covers `tests/` too, and ruff line length is 100.
- Unit tests never need a board: fake serial ports and `espflash` subprocess calls.

## Coding Principles

- **State assumptions** before starting; when a task has several valid readings, present them rather than picking silently.
- **Simplicity first:** the minimum code that solves the problem.
  - No features beyond what was asked.
  - No abstractions for single-use code.
  - No error handling for impossible scenarios.
- **Surgical changes:** touch only what the task requires, so every changed line traces to the request.
  - Do not improve adjacent code, comments or formatting.
  - Remove the orphans your change creates (unused imports, variables, functions).
  - Do not remove pre-existing dead code unless asked.
- **Recorded knowledge is load-bearing:** verify it before acting on it.
  - README notes, comments and lore files capture point-in-time facts that quietly drift.
  - Treat a recorded claim, especially one that steers automated behaviour, as a hypothesis to confirm against the current code.

## Important Files

- `README.md` — session flow, consumer layout, step kinds and modifiers.
- `justfile` and `pyproject.toml` — the gate and the tool configuration.
- `deploy/README.md` — the Raspberry Pi bench host from a blank SD card: cloud-init seed, Ansible, SOPS secrets in the gitignored `shared-secrets/`.
- `deploy/README.md` also covers the board catalogue in the gitignored `deploy/ansible/parts.toml`.
- `docs/project-lore.md` — point-in-time debugging discoveries; verify entries against current code before acting on them.
