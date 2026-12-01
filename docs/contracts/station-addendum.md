# Addendum to `station.md`

> Written 2026-11-15 (late) by Claude. These points came out of three things that happened after `station.md` was written: the deployment was tested on the real Pi, the lamps package was built and attacked, and three reviewers went through the bring-up script (`docs/commissioning.md`) and listed what the commands could not do. Where this file and `station.md` differ, this file wins.
>
> **Checked against the code 2026-11-16.** Sections 1 to 9 are built as written, with the small differences marked "As built". `station.md` now records the rest of what the builders and fixers chose. The "Still open" list at the end is brought up to date.
>
> **Amended 2026-11-17** for the owner's decision of 2026-11-16 (the laser fires on the release after a completed two-second hold) and the work that came with it: sections 1, 3 and 7 and "Still open". Confirmed on the Windows PC only.

## 1. Entry points, paths and systemd

- `python3 -m laserstation.stationd --config PATH`, `python3 -m laserstation.fetchd --config PATH`, `python3 -m laserstation.safeoff --config PATH`. Defaults: `/etc/laser-station/station.toml` and `/etc/laser-station/fetcher.toml`.
- `laserctl` is `python3 -m laserstation.cli`. Its config is `--config PATH`, else the environment variable `LASERSTATION_CONFIG`, else `/etc/laser-station/station.toml`.
- `station/config/station.example.toml`: simulated mode, `commissioned = false`, `state_dir = "/var/lib/laser-station"`, `spool_dir = "/var/spool/laser-station"`, `run_dir = "/run/laser-station"`, the indicator set to the Pi's own lamp. It must load and run as shipped on the Pi.
- `station/config/fetcher.example.toml`: `spool_dir` as above, `token_file = "/etc/laser-station/device-token"`, the backend address as `https://backend.example.invalid` with a comment.
- `run_dir/status.json` is written atomically with mode 0644. Its top-level keys include `mode` (the `StationMode` value, lower case), `message`, `problem`, `written_at`. `deploy/install.sh` reads `mode` to refuse an update during a job.
- The station service is `Type=notify` with a 20 s watchdog. `stationd` sends `READY=1` once both loops are running, `WATCHDOG=1` at least every 5 s while both loops' heartbeats are fresh, and `STOPPING=1` on the way out. Use the standard library (a datagram to `$NOTIFY_SOCKET`; a leading `@` means the abstract namespace). When `$NOTIFY_SOCKET` is not set (the dev PC, tests), do nothing.
- As built 2026-11-17: after every stop systemd runs `safeoff`, then `screenoff`, then `python3 -m laserstation.ui.lampback --config PATH`, which gives the Pi's own green lamp back its kernel trigger (`station.md`, Services). The new unit file needs `deploy\deploy.ps1 -Bootstrap` once. `deploy/install.sh` also refuses an update while `status.json` says `releasing`.
- The station service cannot create an internet socket: systemd allows it `AF_UNIX` and `AF_NETLINK` only (see `deploy/laser-station.service` and `docs/research/12-usb-hotplug-in-a-sandbox.md`). Nothing in the station process may try to.

## 2. Is the controller there?

`present()` reads sysfs, never libusb: a device directory under `/sys/bus/usb/devices` whose `idVendor` is `9588` and `idProduct` is `9899`. The sysfs root is injectable for tests. Any other product id from vendor `9588` counts as "something is there but it is not the running controller": `doctor usb` reports it and the station does not open it. libusb is used only to talk to a controller that sysfs says is present.

## 3. Lamps that may be lying stop the pedal going live

The real indicators have a read-only `healthy` attribute (it is not in the `Indicator` protocol; read it with `getattr(indicator, "healthy", True)`). While it is false:

- the supervisor offers no job, so nothing arms;
- a job that is ARMED or in PREVIEW is withdrawn;
- a job in HOLDING or MARKING is left alone (as built, also in RELEASING, STARTING and ENGRAVING: only ARMED and PREVIEW are withdrawn);
- the status shows problem `STATION_ERROR` with the detail "The lamps are not working."

As built 2026-11-18, after review: **the screen counts as the lamps do**, since it is the station's only indicator (the owner's decision of 2026-11-18). `Station(screen_healthy=...)` is `stationd.ScreenThread.healthy`: False while the screen is not built yet, once its feeder has stopped stepping (`FEEDER_ALIVE_S`, 1 s) or shows the fault frame, while the panel reports a fault or a hanging transfer (`St7789Display.healthy`), and once it is dark for a fault or for good (`St7789Display.showing`: no frame yet, a frame that cannot be converted, no frame for `stale_after_s`, `go_dark`). A backlight dimmed for want of a change is not unhealthy: arming starts from an idle screen. A check that raises counts as False. While it is False the three rules above hold, with the detail "The screen is not working."; for the first `SCREEN_GRACE_S` (15 s) after the start the screen may still be starting, so nothing arms ("The screen is still starting.") but no problem is shown. With no screen configured (`[display] kind = "none"`) nothing is checked: **whether hardware mode may arm without a screen is the owner's call**. A dead screen cannot show its own PROBLEM 6; the green LED and `laserctl status` do.

As built 2026-11-18 (late), after a review of commit 1289113 (its M1): **a screen that stops during a hold cannot let the lift fire.** The rules above leave a job in HOLDING or RELEASING alone, so a feeder that stalled 1.9 s into a hold left HOLD lit while the hold completed, and the lift engraved. The withdrawal rule is unchanged (ARMED and PREVIEW only). Two guards use the gate's existing rows instead, and no row was added: a hold that begins while `screen_healthy` is False is answered "no" (row 18: back to PREVIEW, "hold_cancelled"), and the laser loop refuses the start at the lift unless the screen confirms that LIFT was on the glass for this hold when the foot came up (row 24: ARMED, `StopLink`, "start_refused"; `station.md`, laser loop step 4; `ui.md`, "The lift fires only under LIFT"). After either, the job is ARMED or in PREVIEW, so a screen still not working then withdraws it. While the pedal is live the screen counts as not working once its feeder has not stepped for `FEEDER_ALIVE_S` (1 s) or the panel has had no frame for `STALE_LIVE_S` (1 s), both shorter than the 2 s hold, and the lift's own check wants LIFT on the glass since before the foot came up and confirmed within the last 0.5 s. **Optional extension:** also withdraw a job in HOLDING or RELEASING while the screen is not working (row 34 takes both to SPENT with `StopLink`). It is not needed to keep the lift from firing, and it changes this section's rule, so it was not built.

## 4. The plan is checked again in the trusted process

The plan comes from the child process, which is not trusted. After `prepare_job` returns and before the job is offered, the supervisor checks the plan itself with a pure function in the parent (`jobs.planner.check_plan(plan, limits, field)`; add it if the planner does not have it): every pass's power and frequency inside `PlanLimits`, speed positive and finite, every point finite and inside `field.window_mm`, and the totals (time, mark length, paths) inside the limits. For hatch passes it also bounds the dose, taking the line spacing from the plan's own geometry when the pass does not carry it. A plan that fails makes the job FAILED with the reason. The byte verifier then ties the bytes to that plan, as before.

As built: `check_plan` exists and also checks the speed range, the energy per millimetre of line, lines marked twice and passes that pile up (`jobs.md`). The supervisor's `check_prepared(prepared, job, config, *, test_spec=None)` runs it and three more checks before the verifier: **each pass must be the material's pass of that name with its settings and hatch spacing, in order** (or, for a test grid, a cell or the label with the grid's settings and hatch spacing), **every mark point must lie inside the convex red outline within 0.01 mm**, and **every outline corner and mark point must lie inside the jig's engrave window mapped to FIELD within 0.01 mm** (added 2026-11-29). `verify_preview` is also called with `plan=plan`. "The outline equals the corners of `bounds_mm`" was not used, because it is not true for a turned jig. **Not as built:** the outline is bounded by the engrave window, not held tight around a smaller mark inside it.

As built 2026-11-28, **the dark-mark trial** (`jobs.md`, "The dark-mark trial"). `check_prepared` asks `testgrid.dark_trial_of(job, test_spec, jig, limits)` and passes the answer to `check_plan(..., dark_trial=...)`. It is True only for a local test job whose stored grid spec says `dark_trial` and whose artwork names that spec. Then, and only for that job, a hatch pass may put 7.0 J/mm² into the part (0.14 J/mm of line), and two crossed passes may mark one place. The plan's own flag is never believed: a plan that claims the trial for any other job is refused, and so is a trial's plan without the flag. A stored spec edited to claim the trial is refused ("the job was not made as one"), and the job fails. For every grid job `check_prepared` now also runs `check_grid_job` itself (a local test job, a usable spec), which before only the child and the store checked. In a trial each cell may also have a pass named `cell r<row> c<column> cross` with the cell's settings. `laserctl render` makes the same decision the same way.

## 5. Doctor commands

- **Anything that leaves something switched on keeps the link open for a stated time, then runs the exit sequence.** `SafeLink.close()` always writes the harmless list and switches the outputs off, so a command that returned at once would switch off what it had just switched on. `doctor redlight on --seconds N` (default 30, at most 300), `doctor square --mm M --seconds N` (M from 5 to 100 and inside the field window, default 20; N default 20, at most 300; since 2026-11-19 also `--at X,Y`, the square's centre in field millimetres, default `0,0`, see `station.md`), `doctor arrow --seconds N`. Each prints a countdown.
- **Added 2026-11-20:** `doctor square --stream` and `doctor run-dry` (see `station.md` and `lmc.md`, "The streamed preview"). Like every doctor command that leaves something on, each keeps the link open for a stated time and then runs the exit sequence. `run-dry` prints no closing line: its last line is its finding.
- **`doctor remark-test --seconds N`** (default 120): uploads a jump-only list that traces a 20 mm square with the red pointer, runs it once so the controller holds it, then stays connected and sends nothing but status and input reads, 20 times a second, while the person presses the pedal and the head's Mark button. It reports each input bit that changed and whether the controller went busy by itself. Its last line is one of: "The controller replayed the list by itself: YES" or "...: NO". Only then the exit sequence. As built: the list traces the square for about 1 s (one 27 ms loop could slip between two status reads), and rests at a corner, 10 mm from the centre each way (since 2026-11-19 the list is the trace's lead-in, which ends on that corner); YES exits 1 and NO exits 0; when the connection is lost the last line is "...: NOT KNOWN, because the connection was lost.", after a line saying whether anything but status reads was sent after the trace.
- **`doctor pedal-learn --phase-seconds N`** (default 4): the first and last 0.75 s of each phase are ignored, and each phase is announced at the machine as well as on the PC: the configured indicator shows "release" as dark and "hold" as lit, with a beep at each change if there is a buzzer.
- **`doctor inputs`** prints each sample's time and how long the read took, and at the end the shortest, median and longest read and the longest gap between samples. `--watch-attach` starts with the laser off, waits for the controller to appear (sysfs), opens it and prints the first words it reads.
- **`doctor stop-test`** prints, in milliseconds from the start of the list: when the stop was sent and when the controller stopped being busy, then the status words.
- **`doctor cor`** (new): the correction file's layout, scale and SHA-256, and the table entries at the four corners and the centre as our reader decodes them.
- **`doctor log-summary FILE`** (new): the decoded commands of a doctor byte log, one per line, for comparing with a recording of EZCAD2.
- Before the pedal is learned, only `usb`, `connect`, `inputs`, `pedal-learn` and `cor` exist. Everything else waits for a pedal tap as its go, as `station.md` says. As built, `log-summary` also works before `pedal-learn`, because it only reads a file and commissioning step B5 needs it.

## 6. `laserctl`

- `testgrid`: `--rows NAME=v1,v2,...` and `--columns NAME=...` take any of the four axis names in `jobs.md` (`power_pct`, `speed_mm_s`, `frequency_khz`, `line_spacing_mm`). The base pass comes from the material's first pass and can be changed with `--power-pct`, `--speed-mm-s`, `--frequency-khz`, `--line-spacing-mm`. Added 2026-11-20, for compact test grids: `--cell-mm` and `--gap-mm` set the grid's `cell_mm` and `gap_mm`; left out, the grid's own defaults stand (5 and 1 mm). The command line takes any number above 0; `make_test_grid` refuses a cell under 1 mm, a gap under 0.5 mm, a label wider than its column or taller than its row, and a grid outside the engrave window, each in one sentence, and nothing is added. Added 2026-11-28, so several grids can sit side by side on one part: `--origin-mm X,Y` sets the grid's `origin_face_mm`, the first cell's top-left corner on the face (two numbers from 0, else the parser refuses it; left out, 6,12 stands); a grid it takes out of the engrave window is refused as above. Added 2026-11-28: `--dark-trial`, a switch that takes no value, makes the job the dark-mark trial of `jobs.md` (two crossed passes per cell; for this job only, at most 7.0 J/mm² per pass in place of 1.0). With it the labels keep the material's own first pass, untouched by `--power-pct`, `--speed-mm-s` and `--frequency-khz`: at the cells' slow speeds a label stroke would exceed the line energy limit. The command prints one more line, starting "WARNING:", that says the cap is raised for this job only, why, and to run it only with extraction on. A cell over 7.0 is refused by name and nothing is added. `enqueue` has no such option.
- `cancel --all-waiting` cancels every job that has not started.
- `render` draws the job as the operator sees the plate from his side (the face's top edge farthest from him), with the face outline and the engrave window drawn in, and prints that orientation in words.
- `status --json` prints the status file as it is.

## 7. Configuration keys added

- `mark_button = "unknown" | "covered" | "disconnected" | "not_present"`: what was decided about the Mark button on the head. Hardware mode with `commissioned = true` refuses `"unknown"`.
- `replays_by_itself = "unknown" | "no" | "yes"`: the result of `doctor remark-test`. Hardware mode with `commissioned = true` requires `"no"`.
- `ezcad_import` does not propose `jump_delay`: its unit is unknown until `doctor timing`.
- As built, added 2026-11-16: `controller.stall_limit_s` (required; 0.05 to 0.5 s; the example ships 0.25). A `station.toml` written before that day is refused as "missing" until the key is copied from the example. As built 2026-11-17, the value reaches `SafeLink` through the laser loop, and it must be above `pedal.debounce_s` (see `station.md`, config).
- As built, added 2026-11-17: `gate.release_window_s` (required; 0.5 to 5 s, and less than the pedal's `stuck_s` minus `hold_s`; the example ships 3.0). After the hold, how long lifting the foot still engraves. A `station.toml` written before that day is refused as "missing" until the key is copied, through `station.toml.next` (`deploy/README.md`). The Pi's own `station.toml`, written for release `0fe12ec`, is expected not to have it (not read: only root and the station can read the file).

## 8. Warm-up

While the gate is warming up (60 s after the laser is switched on), a hold is not accepted. The station sets `warming_up` and the message says so with the seconds left ("Warming up: wait 40 s, then tap."). The preview's 60 s timeout is unchanged for now; the bring-up script tells the operator to tap after the wait.

## 9. The spool and the journal, as built

These come from the builders and attackers of `spool.py`, `net` and `jobs/store.py`. The supervisor must follow them.

- `Spool.take_jobs`, `take_cancels`, `take_rejects` and `take_acks` remove nothing. The supervisor calls `discard(path)` for every entry it was given, good or bad, once it has dealt with it.
- When `store.add_job` or `store.add_rejected` returns false, the pair is already known: call `store.repeat_final_event` for it, even if `get_job` returns nothing (the pair may have been answered with a cancel before its job file was read).
- Spool writers can raise `OSError` (a full disk, a folder swapped for a file). The supervisor catches it, shows `STATION_ERROR`, and carries on with what it can.
- **A journal that disappears must not look like a first start.** When the supervisor first creates the journal it also writes `state_dir/journal-created` (the date and the journal's file name). If that marker exists and the journal does not, `stationd` refuses to start the laser loop, shows `STATION_ERROR` with "The job database is missing. Do not engrave until someone has looked.", and makes no new journal. Only `laserctl journal-reset --yes-i-checked-the-blanks` (run by a person) removes the marker.
- The spool's top folder is mode 0750 (`deploy/laser-station.tmpfiles.conf`): neither service can rename the six folders inside it. `Spool.ensure_layout` must therefore not be relied on in production; the folders are made at boot.
- The journal is opened in WAL mode, so `laserctl` must run as the station's user (the `deploy/laserctl` wrapper does this). Never open the journal as root.

## Still open (not built)

- The journal keeps every artwork for ever, and a hostile backend could send about one job every few seconds. A cap on stored artwork, and a size limit for the spool (a small tmpfs would do, since everything in the spool can be rebuilt), are still to be decided.
- The code paths that only exist on Linux (publishing by hard link, removing a planted folder through folder handles, FIFOs and symlinks in the spool) have never run under the test suite on Linux. The first full test run on the Pi covers them.

- `red_light_bit = "none"` for a machine whose pointer is always on or switched by hand. It needs a change in `model.py` and in the `lmc` dialects. Until then the configuration refuses it with a sentence saying it is not supported yet.
- A command that reads a USB recording of EZCAD2 (`.pcapng`) and compares it with our dialect.
- The byte verifier's own limits (`MarkLimits`) hold only a power ceiling and a time ceiling. The power floor, the frequency band and the dose cap are checked on the plan (point 4), not on the bytes. The same holds for the dark-mark trial's raised cap of 2026-11-28 (point 4): the bytes of a trial are checked against its plan like any others, and nothing in the bytes or in `MarkLimits` knows about the dose.

Added 2026-11-16 (details in `lmc.md`, `interlock.md` and the repo's `README.md`, "Not done yet"):
- Closed 2026-11-17: `controller.stall_limit_s` now reaches `SafeLink`; a stall inside the start refuses it; the pause in the harmless-list wait no longer faults.
- Built 2026-11-17 on Claude's recommendation, **waiting for the owner's confirmation**: when the pedal cannot be read reliably while the laser starts or engraves, the job stops ("The pedal could not be read while engraving.").
- Decided by the owner 2026-11-16 and built 2026-11-17: the laser fires on the release after a completed hold, so a lasting contact no longer fires. The residual (a part that makes all three movements by itself) is in `interlock.md`.
- `commands.take_commands` still reads the command table through the store's private `_write()`.
- The whole-station test with `fetchd`, a fake backend and a kill during engraving.
- The red outline is not held to be tight.
