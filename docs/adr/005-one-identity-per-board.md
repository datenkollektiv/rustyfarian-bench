# ADR-005: One identity per board, one resolver for every port choice

## Status
Accepted

## Context
A SmartUSBHub step ([ADR-004](004-smart-usb-hub.md)) can cut a board's power or data mid-scenario.
The board's tty may then return under another name, and another board may take the old one.
Three external review rounds found paths where the bench flashed, ran a hook or a teardown command, or pulsed RTS on the wrong board.
Each round patched one of six separate places that held a piece of the board's identity: the session's cached device, a MAC pin, learned USB locations, an "unconfirmed" flag, the serial reader's own trust state, and `HubSteps`' location.
The rules started to contradict each other: a `--port` run after a hub example was refused although the board's location named its tty.

## Decision
- `identity.py` holds one `BoardIdentity` per board key in the session: chip, MAC, learned USB location (port part only), last confirmed tty and whether it is confirmed.
- One `Resolver` answers every port question, and nothing else picks a port:
  - `confirm` for the flash: reuse a confirmed tty; with a learned location take the tty there (a detected board must answer with its MAC, else it is looked for by that MAC elsewhere; with no MAC known only the location is polled until the detect timeout, never another port; one deadline covers the lookup, the probe at the location and the fallback, and no probe starts at or after it, the first one included, as in `wait_for`); without a location the detection path of before, byte for byte;
  - `current_tty` for hooks, prompts and teardown: the tty at the location, waiting up to `RESET_GRACE` when no cut is active, else nothing;
  - `trust`, `follow` and `note_missing` for the serial reader, which opens, reopens and pulses only a trusted tty.
- A hub example reads the board's location before the flash, never after: boards may trade tty names while they re-enumerate.
- After every flash with a learned location the tty is taken from that location (none within `RESET_GRACE` fails the example), and every later example of the session, hub steps or not, routes its reader, prompts and hooks through the resolver.
- A hub example that starts without a location never takes a detected board from the cache: it probes first (for the MAC when one is known), so a stale or another board's device never names the location.
- Right before every flash, and before the result or a teardown command names it, every board's port is checked whatever its source (cache, `--port`, USB identity, location): never the hub's control port (an unreadable listing lets this check pass); a `detect = false` board with a configured `usb_id` must also carry `usb_id`/`usb_serial` (an unreadable listing refuses), while a detected board's MAC is its proof.
- A hub switch and the start of the restore unconfirm the identity before anything waits, so an interruption never leaves a stale port confirmed.
- A trust answer is reused only while the tty is the same device node (`st_dev`, `st_ino`); a missing port or a new node forces a fresh check.
- Once a location is learned, `--port` is a starting hint: used while it sits at the location, else the tty at the location (`port moved: X → Y`); before that it is the hard pin it always was.
- After a hub example pinned a detected board's MAC, that MAC stays required for the rest of the session.
- Identities live per session; `serve` builds one per job, so nothing carries over between jobs.

## Consequences
- Every consumer gets the same answer; the six scattered stores and their special cases are gone.
- A run without hub steps learns no location; every board adds port listings before each flash (one; two for a `detect = false` board with a `usb_id`) and makes no other new call, which a test pins.
- A hook or teardown command that needs `{port}` is skipped or fails when the board's tty cannot be confirmed, instead of reaching for a name another board may hold.
- A person who swaps a same-chip board onto the same port between two examples, with no hub involved, is still not detected for `detect = false` boards, and for detected ones only when the MAC is probed again; a known limit.
- Within an example the hub channel (USB location) is the board's identity for hooks, prompts, teardown and the serial reader; a person who plugs another same-chip board into the same channel mid-example is not noticed until the bench next re-probes the MAC; an example that keeps its cached identity, such as a current-only one, does not.
- Once a location is learned, every later example needs the board's tty back at it within `RESET_GRACE` of the flash; firmware that drops USB at once (deep sleep, USB off) fails with "did not return after flashing" even when its steps read no serial.
- A MAC-less board's wait at its location skips a wrong-chip tty until its name leaves the listing; a board swapped in under the same name within one poll is not probed until the deadline, as in `wait_for`.
- The location is read right after detection; a swap between detection and that read (milliseconds, no flash in between) is not caught.
- A two-port USB bridge (e.g. CP2105, FT2232) exposes two ttys at one location, which the location cannot tell apart.
- Boards without a learned location keep the old single-slot cache (except a detected board entering a hub example without a location, which is probed once), so a run without hub steps is unchanged, and two same-chip boards without a `mac` stay interchangeable until a hub step pins one.

## Alternatives Considered
|                         Alternative | Pros                          | Cons                                              | Why Rejected                                       |
|------------------------------------:|:------------------------------|:--------------------------------------------------|:---------------------------------------------------|
|            Keep patching each site  | Small diffs                   | Each review found the next site; rules conflicted | Three rounds without closure                       |
|           `--port` stays a hard pin | Never second-guesses the user | Remote jobs fail after every power cycle          | The location identifies the board better than a name |
|    Re-probe the MAC before each flash | Catches manual swaps too      | An espflash probe resets the board every example  | Cost on every run, also without a hub              |
