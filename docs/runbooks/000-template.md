# <Plan kind> Plan — <id> — <YYYY-MM-DD>

<!--
Lifecycle: copy to var/<kind>/<YYYY-MM-DD>-<id>-plan.md, tick it during the run, then copy it to var/<kind>/<YYYY-MM-DD>-<id>-record.md.
Evidence files go beside it; var/ is gitignored.
Blocks: one click, repo root, a subshell each, `just` recipes only, no `#` inside, bash and zsh safe, fence tag bash.
Expectations quote visible lines, never an exit code alone.
Logs are quoted from source, in order, plus the lines that must never appear.
-->

**Goal:** <one sentence: what is true when this plan has passed>
**Target:** <system, device, or environment, with version or commit>
**Commit:** <the commit this plan runs on>
**Previous:** <link to the last record of this plan, or none>
**Manual actions:** <the only things done by hand, e.g. "unplug the device"; no network changes>
**Status:** <DRAFT / under way / PASSED / FAILED, plus what is open>

## Decisions

- [ ] D1 <question>.
  - Recommendation: <answer and one-line reason>.

## Pre-flight

- [ ] Inputs are done: <ids, tickets, gates>.
- [ ] Every recipe this plan uses exists: <list>; gaps: <none, or one line each>.
- [ ] The gate passes on the commit this plan names.

```bash
(just verify)
```

Expect, as the last line, `<the gate's final line, e.g. verify: ok>`; any `FAIL` line fails pre-flight.

## Steps

### 0. Baseline

- [ ] <what the baseline shows, one sentence>

In a terminal of its own, left open for the whole run:

```bash
(cd "$OTHER_REPO" && just tunnel)
```

Expect `<the helper's ready line>`.

```bash
(just status)
```

Expect `<line 1>`, `<line 2>`; keep the output as `var/<kind>/<date>-<id>-step0-status.<ext>`.

### 1. <Check name>

- [ ] <what this step proves, one sentence>
- [ ] <the manual action, if any; note the time as T0>

Log, in this order:

- `<exact log line 1>`
- `<exact log line 2>`

Log, never: `<line that would mean failure>`, `<another>`.

```bash
(just inspect)
```

Expect `<field>: <value>` later than T0.

Gap: <only if the recipe does not exist yet>.

### N. End

- [ ] The system is back in its starting state.

```bash
(just status)
```

Expect `<the same lines as the baseline>`.

## Result

| # | Check | Result | Evidence |
|:--|:--|:--|:--|
| 0 | Baseline | Not run | |
| 1 | <check> | Not run | |
| N | End | Not run | |

## Deviations

- None yet.

## Observed, not judged

- None yet.

## Rollback

<the one block that restores the starting state, or why nothing needs rolling back>
