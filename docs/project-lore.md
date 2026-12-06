# Project Lore

Non-obvious technical discoveries: facts that caused surprising failures, took significant time to debug, or save 30+ minutes if known upfront.
Recording guidelines: `CLAUDE.md` and the `/project-lore` skill.

---

## Build System

**ruff ignores `.gitignore` when the project directory is not a git repository.**
`respect-gitignore` only applies inside a git work tree, so scratch `.py` files in `tmp/` are linted and fail `just verify`.
Fix: run `git init`, or delete scratch `.py` files from `tmp/` before the gate.

---

## espflash

**`espflash reset` leaves a native-USB ESP32-S3 in download mode, so the app never boots after a bench flash.**
Its closing reset on a USB Serial/JTAG port does not return the chip to the app.
Fix: reset on the open pyserial port, RTS high and DTR low for 0.2 s, as `serial_lines._hard_reset` does.

**`ESPFLASH_SKIP_UPDATE_CHECK=1` makes every espflash call fail; the value must be `true`.**
espflash parses it as a clap bool, so keep `device.ESPFLASH_ENV` at `"true"`.

**A merged image built from a bare ELF does not boot on the rustyfarian consumers ("efuse blk rev").**
Their `flash.sh` passes a cached IDF v5.3.3 `--bootloader`, while espflash 4.x bundles a v5.5.1 bootloader.
Fix: build the remote image through the consumer's own `image` command, never from an ELF path alone.

---

## Serial Monitoring

**After a reset, old-boot output survives in three places: the line queue, the reader's partial line, and the driver's input buffer.**
A USB-serial bridge (CH340, FT232) keeps unread bytes across the reset, and stale bytes then satisfy an `expect`.
Fix: clear all three, with `reset_input_buffer()` right before the pulse, as `SerialLines._pulse` does.

**A shared "reset done" `Event` lets a pulse that was already running answer a reset requested after it started.**
Fix: number the requests and serve only those a pulse claimed before it began; claim and withdraw under one lock.

**Opening a USB Serial/JTAG port rebooted the chip even with `dtr = rts = False` set before `open()`.**
macOS asserts both lines on open and pyserial applies DTR before RTS, passing through RTS high with DTR low, the reset condition.
Fix: set `dtr = True, rts = False` before open and drop DTR after it (4/4 opens reset before, 0/5 after, S3, 2026-11-09).
This holds only for the ESP's RTS/DTR interlock; on a DTR auto-reset board raising DTR is the reset, so `reset = "dtr"` boards keep DTR low.
pyserial does not promise glitch-free modem lines during open, so a DTR auto-reset board can still reboot when the port opens.

**A watch window's drain cannot remove a boot banner that has not arrived yet.**
`SerialLines.__enter__` returned before the startup pulse, so the ROM's `rst:0x`/`ESP-ROM:` landed inside step 1 and failed its reboot `reject`.
Fix: `__enter__` waits for the startup pulse and a quiet boot, without draining; see `docs/bugs/002-startup-reset-banner-in-first-window-2026-11-17.md`.

**Silence on a native-USB port right after a reset is the re-enumeration, not a finished boot.**
The USB Serial/JTAG link drops for 0.5–3 s after the pulse, so a "no line for N seconds" rule fires during the outage.
Fix: count quiet time only while the port is open, restart it on every reconnect, and cap it with `BOOT_SETTLE`.

---

## Host Probes

**`os.killpg(pgid, 0)` raises `PermissionError`, not `ProcessLookupError`, on macOS once a process group holds only zombies.**
Linux answers ESRCH only after every member is reaped, so the teardown crashed with `Operation not permitted` on macOS alone.
Fix: treat both alike in `probe_lines.end_group` and `group_gone`, and signal the group even after the leader exited.

---

## Regex Patterns

**Finding `(?P=name)` by text search misreads regex syntax: inside `[...]`, after `\`, or in a verbose comment it is literal text.**
Verbose mode can come from leading global flag groups (`(?i)(?x)`) or a scoped `(?x:...)` that `(?-x:...)` switches off.
Fix: scan with `config._scan`, which tracks escapes, classes, comments and the verbose state per group.

---

## Test Infrastructure

**`from . import server` returns the package attribute when one exists, so faking a missing module via `sys.modules` alone does nothing.**
A leftover `rustyfarian_bench.server` attribute made the "extra is absent" test start a real `uvicorn.run` and hang the suite.
Fix: delete both the `sys.modules` entry and the attribute, and patch `uvicorn.run` to raise, as `tests/test_cli.py::_no_server` does.

**A test that fakes the seam it should verify passes while the fix never runs.**
The re-detect tests patched `Session._still_fits` to always answer yes, so they passed although `_hub_guard` read `touched` before its `yield`, when it is always empty, and never dropped the cache.
A test on the real `_device_for` path caught it.
Fix: drive new tests through the real path, and mutation-check them (revert the fix for a moment, the test must fail).

**Test data must reach every function it passes through, not only the first.**
The `1-1.3:1.0` location was fed to `location_of` in tests but never to `port_at`, so a resolver that found no bridge board passed review and 2,300 tests.
Fix: list the board with its real pyserial location in the fake lister of runner-level tests.

**A default argument `lister=list_ports.comports` binds the original function at import, so `monkeypatch.setattr(list_ports, "comports", fake)` never reaches it.**
Two agents hit this with `port_matches_usb` and `usb_identity_of` in review round 7: the fake listing reached `_is_hub_device` (which looked `comports` up per call) but not the USB identity check.
Fix: default listers to `None` and read `list_ports.comports` at call time, as `device._listing` does.

**A test that fakes `device.wait_for` can still run the real espflash through the probe at a learned USB location.**
On a Mac with espflash installed it answered "no device found", so 12 hub tests passed; on CI, which has no espflash, `probe` raised `MissingTool` and 9 of them failed.
Fix: fake espflash at `subprocess.run`; the autouse `no_real_espflash` guard in `tests/conftest.py` now fails any test that reaches the real one.

---

## SmartUSBHub

**pyserial reports a usb-serial bridge's location with the interface suffix (`1-1.3:1.0`), a CDC ACM board's without (`1-1.3`).**
On the Pi, CH340/CP2102 boards on `ttyUSB*` and native-USB boards on `ttyACM*` behind the same hub channel give different strings, so an exact comparison misses one kind.
Fix: compare only the port part, `device.port_path(location)`, on both sides; it bit `hub_map` and later `port_at`.

**The hub's control port (`1a86:fe0c`, labelled COM on the unit) shares its VID with the CH340 and shows up as `/dev/ttyACM*`.**
`device.KNOWN_VIDS` and `PORT_PREFIXES` matched it, so `detect`, `boards --probe` and every remote job ran espflash against the hub.
Fix: `device.is_hub_port` excludes it before any probe.

**The hub reads 0 mA below about 30 mA, an idle ESP32-C3 included, and its reading trails a switch by about 40 ms.**
`max_ma = 30` therefore proves "radio off", not sleep, and the first samples after `power = "off"` still show the old current.
Fix: judge the mean (it absorbs the lag), and keep `peak_ma` off "off" steps.

**A board on a powered hub channel whose `/sys/bus/usb/devices/1-1:1.0/1-1-portN/state` reads `not attached` has a charge-only cable.**
The channel showed 4.8 V and the board's LEDs lit, yet nothing enumerated until the cable was swapped.

---

## Remote Bench Server

**An `Exception` raised from ASGI middleware while FastAPI reads the body becomes a 400, not your status code.**
Fix: the size limit raises `server._TooLarge`, a `BaseException`, which `_BodyLimit` turns into a 413.

**A private-CA certificate without key identifiers fails `submit` with "Missing Authority Key Identifier", though `curl` accepts it.**
Python 3.13+ sets `VERIFY_X509_STRICT` in `ssl.create_default_context()`.
Fix: issue it with `subjectKeyIdentifier`, `authorityKeyIdentifier` and a `subjectAltName`, as mkcert does.

**`urllib.request.urlopen` sends an `http://127.0.0.1` request through `HTTP_PROXY`, bearer token included, in the clear.**
`proxy_bypass()` exempts loopback only when `NO_PROXY` names it, and macOS falls back to the system proxy settings.
Fix: `client._opener` adds `ProxyHandler({})` for a loopback URL; it never shows in `opener.handlers`, since it has no `<scheme>_open`.

---

## Bench Host Provisioning

**`community.sops.sops_encrypt` into a missing directory fails with "no matching creation rules found", though `.sops.yaml` is fine.**
The module runs sops with the target directory as its working directory.
Fix: create the directory first, as `deploy/ansible/ca-init.yml` does.

**`ansible-playbook -i localhost,` discovers an interpreter for `localhost` instead of using the one Ansible runs in.**
It found Homebrew's Python without `cryptography` and PyYAML, while implicit localhost uses `ansible_playbook_python`.
Fix: the controller playbooks and the `bench` role's delegated signing task set `ansible_python_interpreter: "{{ ansible_playbook_python }}"`.

**ansible-core 2.19+ renders an `assert`'s `fail_msg` even when the assertion passes.**
A `fail_msg` reading a skipped task's result fails the play with "object of type 'dict' has no attribute".
Fix: give every registered field in `fail_msg` the same `default(...)` as in `that`.

**A handler queued in a run that fails later never runs, and the next run never queues it again.**
Fix: `force_handlers = true` in `deploy/ansible/ansible.cfg`; the locale is checked against `locale -a` instead of a handler.

**`just pi-provision-dev` installs nothing when the Pi already has the same `.devN` version, so new code never reaches it.**
The `bench` role skips the install when `uv tool list` already shows that version, and `dev-wheel` takes it from `pyproject.toml`.
Fix: bump `.devN` before every `pi-provision-dev` that carries new code (found before the v0.9.0 Pi check, 2026-11-24).

---

## Bench Display

**The Waveshare 3.5" (A) on a Pi 5 needs no Waveshare download: both variants of the stock `piscreen` overlay drive it.**
Waveshare's `fbcp` needs DispmanX, absent on the Pi 5; a white panel is only the backlight with no overlay.
`sudo dtoverlay piscreen,drm,speed=16000000` brings `/dev/fb0` up without a reboot and `dtoverlay -r piscreen` takes it down, as `deploy/display-probe.sh` does.

**`rotate=` on `piscreen` differs per driver: fbtft starts at 270 and is landscape at 90/270, DRM starts at 0 and is landscape at 0/180.**
Both showed the panel upside down at their defaults.
Fix: DRM `rotate=180`, fbtft `rotate=90`; after a change, `virtual_size` must read `480,320`.

**Headless, the SPI panel is framebuffer 0 and fbcon takes it: the login prompt lands on the panel and `consoleblank` blanks it after ten minutes.**
Fix: the display role's udev rule writes `0` to the fbcon `vtconsole` `bind`; `echo 1 > /sys/class/vtconsole/vtconN/bind` gives it back.

**A probe that keeps only the first letter of a free-text answer invents results: "white, blue, green, red" became "still white".**
Fix: `deploy/display-probe.sh` accepts single letters only; read the saved log before recording a verdict.

**On Raspberry Pi OS a plain `GROUP=` in an `/etc/udev/rules.d/9x-` rule does not stick on an input node: `99-com.rules` sorts later.**
Fix: the touch rule uses `GROUP:=` and `MODE:=`; `DeviceAllow=char-input r` admits every input device, so this mode alone narrows the kiosk's reads.
The ADS7846 is `event5` only after four HDMI nodes and `pwr_button`, so the kiosk finds it by name (`deploy/touch-probe.sh`).
