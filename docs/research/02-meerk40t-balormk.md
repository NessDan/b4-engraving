# 02 · MeerK40t `balormk` driver: how the mature implementation does it, and what galvoplotter lacks

> CORRECTION (independent check, 2026-11-15): nothing was refuted, but four critical claims hold only in part: the pedal bit and its polarity (C4), what a USB failure does to the wait loops (C9), the scale (C13) and the Linux forum report (C17). Read [Independent verification](#independent-verification) at the end before relying on them. It also lists ten things this report missed.

Researched 2026-11-15 from source code and the web. **Nothing here was run against a laser.**
Labels: `[code]` read in source, with file and line. `[vendor]` vendor or official documentation. `[forum]` user report. `[inferred]` my own reasoning. Where I'm less than sure, I say so.

Source folders, all under `<scratch>\refs\`:

| Short name | Folder | What it is |
|---|---|---|
| **MK** | `meerk40t-git\meerk40t\balormk\` | MeerK40t main, commit `d511944`, 2026-09-25, version 0.9.9040. MIT licence |
| **GP** | `pypi-galvoplotter-0.2.0\galvo\` | The wheel pip installs. Uploaded 2023-09-27, still the latest release. MIT licence |
| **BALOR** | `balor-bryce\` | Bryce Schroeder's original reverse engineering. GPL-3: read it, don't copy from it |

## What this means for the design

1. **Vendor galvoplotter into our repo and patch it.** Don't pip-install it and don't try to reuse MeerK40t's controller. `[code]` GP is a standalone copy of MK's controller from September 2023: 88 of its methods are still identical to MK's. MK's version needs a MeerK40t kernel `service` object for every setting, log line and coordinate (MK controller.py L231-296), so it can't run alone. `[inferred]` GP is unmaintained: no release since 2023, one unanswered pull request, and its wheel also installs top-level packages called `examples` and `test` (`galvoplotter-0.2.0.dist-info\top_level.txt`).
2. **Port these fixes into the vendored copy** (details in section 2): polygon delay divided by 10 (D1), zero delays sent as positive (D2), a lock around USB write+read and tolerance of short replies (D3), the `.cor` label decoding fallback (D12), abort that clears the pause flag (D6), timeouts in the wait loops (D7), an end delay before leaving marking (D19). Replace `wait_for_input`, which cannot work as shipped (D8).
3. **One thread owns the laser.** Don't use GP's spooler. `[code]` It has no way to stop a running job function, and removing a marking job leaves the master oscillator on (D9). Our own loop appends commands, checks a stop flag between them, and does all USB traffic itself.
4. **The pedal is only an input bit that software polls.** `[code]` MeerK40t, Balor and EZCAD2 all read it by polling `ReadPort`; pressing it fires nothing by itself (section 3.2). The board does have a wait-for-input list command, but MeerK40t documents it as unknown and leaves it off. `[inferred]` So the rule that only the pedal fires lives entirely in our state machine. Build it the way MeerK40t's pending pull request does: take the level at start-up as the baseline, act on a press edge only after a release has been seen, debounce, and ignore presses while busy. `[vendor]` LightBurn warns that an enabled start input can fire from electrical noise.
5. **Armed means `marking_configuration()`.** `[code]` That call switches the master oscillator on with a realtime command and it stays on until `initial_configuration()` or `abort()` (section 3.5). `[inferred]` Never call it before the second pedal press. Wrap the marking in `try/finally` so it always ends in `initial_configuration()` or, on any error, `abort()`. Send `abort()` once at every service start in case the last run died while armed.
6. **There is no zero-power dry run.** `[forum]` A B4 20W still marked at 0 % power, and ComMarker support said the source has a minimum output of 1–10 % (section 7). Only the red-light preview, which uses jump commands alone, is safe for testing motion.
7. **The preview is a stream of jump commands with the red pointer bit toggled** (section 3.1). GP already has it: `lighting()`, `light()`, `dark()`. Leave lighting, pass through the initial configuration, then enter marking; the direct light-to-mark switch skips the oscillator warm-up delay (D15).
8. **We need our own coordinate transform.** `[code]` Balor documents the first position parameter as Y and the second as X, and MK's defaults fit that: `swap_xy` and `flip_y` are on. GP has no transform at all (section 4; section 9, item 5).
9. **Set `galvos_per_mm` ourselves.** `[code]` GP's default 500 means a 131 mm field. A 110 mm field is 595.8. The `.cor` file header holds the true scale (section 5).
10. **Laser settings are typed in by hand.** `[code]` Neither project can read EZCAD2's `markcfg7`. Both read `.cor` files. MK's EZCAD material-library importer gives the name map from EZCAD pen settings to ours (section 5).
11. **Write our own fake controller for tests.** `[code]` Both mocks answer with random bytes, so status bits are noise (section 6).
12. **Software stop is a convenience, not a safety device.** `[inferred]` `abort()` is about ten USB transfers, and none of them arrives if the Pi or the cable has failed. The physical emergency stop is the safety device.

## 1. File map of `meerk40t\balormk`

| File | Lines | What it does |
|---|---|---|
| `plugin.py` | 133 | Registers the device and four presets (fibre, fibre MOPA, CO2, UV); the MOPA preset only sets `pulse_width_enabled` (L49-76). Refuses to load without pyusb |
| `device.py` | 1219 | `BalorDevice` service. Declares every setting and default, builds the view (lens size, flips), the spooler and the driver |
| `driver.py` | 1040 | `BalorDriver`. Turns cut objects into controller calls (`plot_start` L379-609), pause, resume, reset, the wait-for-input loop, and the pedal polling thread |
| `controller.py` | 1682 | `GalvoController`. Command numbers, USB send, list packets, mode changes, the init sequence, the `.cor` loader, and a method per raw command |
| `usb_connection.py` | 315 | pyusb wrapper: find `9588:9899`, claim it, write to endpoint 0x02, read 8 bytes from 0x88, retry |
| `mock_connection.py` | 163 | Fake connection. Logs packets and answers with random bytes |
| `livelightjob.py` | 560 | The red-light preview job (full outline, hull, bounds, crosshair, fixed geometry) |
| `galvo_commands.py` | 1243 | Console commands: light jobs, `estop`, `pause`, `resume`, `pulse`, `usb_connect`, `raw`, `port`, `red`, status queries, `correction`, `wait_for_input`, `clone_init` |
| `clone_loader.py` | 458 | Firmware uploader for boards that show up as `9588:9980` |
| `balor_params.py` | 167 | Per-operation parameter accessors with defaults |
| `cylindermod.py` | 182 | Optional wrapper that bends coordinates for cylinders |
| `gui\*.py` | 1617 | wx windows: settings tabs, USB log, operation properties, a correction-file screen that cannot export (`corscene.py` L560) |
| `README.md` | 202 | Overview. `[code]` Partly wrong: it shows settings `laser_type` and `max_power` and commands `balor connect`, `controller.execute_job` that don't exist in the code (L106-168) |

## 2. `controller.py` and `usb_connection.py`: galvoplotter 0.2.0 against MeerK40t

`[code]` I parsed both `GalvoController` classes and compared them method by method. 88 methods are identical apart from whitespace: every raw single command, most raw list commands, the port helpers, the `.cor` table readers, frequency and power conversion. 48 differ. 36 exist only in GP (spooler, `marking()` and `lighting()` contexts, `set_*` helpers, `dwell`, `wait`, `wait_for_input`, rotary). 21 exist only in MK (`rapid_mode`, `program_mode`, `light_mode`, `set_settings`, `power`, `frequency`, raw mode, `get_execution_status`, `define_pins`). GitHub lists 35 later commits to MK's file, October 2023 to January 2026: <https://github.com/meerk40t/meerk40t/commits/main/meerk40t/balormk/controller.py>.

The modes are the same thing under two names: GP `initial_configuration` L422-439 = MK `rapid_mode` L464-481. GP `marking_configuration` L441-473 = MK `program_mode` L486-532. GP `lighting_configuration` L475-503 = MK `light_mode` L534-561.

### 2.1 Differences that matter to us

All line numbers are in each project's `controller.py` unless another file is named. All rows are `[code]`; the last column is `[inferred]`.

| # | Topic | galvoplotter 0.2.0 | MeerK40t | Consequence |
|---|---|---|---|---|
| D1 | Polygon delay units | Sends the value unchanged plus a sign word (L1255-1261). Default 100 | Sends `delay / 10`, clamped to 0–65535, no sign word (L1289-1300). Changed by commit `3616dfe`, 2025-08-17: <https://github.com/meerk40t/meerk40t/commit/3616dfe> | GP's corner pause is ten times MK's for the same setting. EZCAD2's own traffic shows `0F 80 0A 00`, value 10 (BALOR `Documentation\scratch 1.odt`). Medium confidence that MK is right; test it |
| D2 | Zero delays | `0x0000 if delay > 0 else 0x8000` (L1208, L1216, L1253, L1323, L1489): a delay of 0 goes out flagged negative | `>= 0` (L1227, L1240, L1287, L1362, L1550) | Only bites when a delay is set to 0 |
| D3 | USB send | No lock: write, then read (L383-396) | `_send_lock` around write+read (L290, L431-441), added with the pedal thread in pull request 3149. Also catches `struct.error` on a short reply (commit `45ed1cc`) | In GP, two threads talking at once can get each other's replies |
| D4 | Laser absent | The connect error escapes `send()`: any command raises `ConnectionRefusedError` after 10 tries, about 6 s; later commands raise at once until `disconnect()` is called (L337-381, L328-335) | `send()` returns `(-1,-1,-1,-1)` instead (L421-430) | The laser is normally off. Look for the USB device before touching the controller, catch the error, call `disconnect()` to reset |
| D5 | Clone boards | Nothing | Runs `clone_init` after the first failed connect (L386-387) | Only for `9588:9980` boards, section 8 |
| D6 | Abort while paused | `abort()` never clears `paused`; its own `_list_end()` then waits in `while self.paused` (L750-768, L1120-1125). It hangs until `resume()`. It also holds the list lock | Sets `paused = False` first and takes no lock (L821-839) | Don't use GP's pause, or patch it |
| D7 | Wait loops | Can only end when the status changes or an exception escapes: the escape flag `_sending` is set at L84 and never changed (L692-714) | End on `is_shutdown` (L789-819) | Add a timeout and our stop flag to every wait |
| D8 | `wait_for_input` | Cannot work: L598 reads `self.connection.is_shutdown` and `self._aborting`, L600 calls `self.connection.read_port()`. None of the three exists | The same loop lives in `driver.py` L352-377, where `connection` is the controller | Write our own pedal loop on `controller.read_port()` |
| D9 | Cancelling a job | `remove()` only drops the job from the queue (L188-194); nothing switches the oscillator off. `shutdown()` aborts, but a job function that is still running keeps appending and sending (L196-255) | The driver checks an abort flag before every segment, aborts and returns (`driver.py` L412-413, L842-848) | Own job loop with a stop flag |
| D10 | Jump delay | `goto()` sends `delay_jump_short` = 8 (L517-533) | Settings exist (`device.py` L715-751) but nothing reads them. MK's own expected list has no jump delay (`test\test_drivers_galvo.py` L5-22) | EZCAD2 sends this command with values 0 to 8 (BALOR `Documentation\notes.odt`). Units unknown. Keep GP's behaviour |
| D11 | Speed scale | `galvos_per_mm`, default 500 (L51, L1086-1096) | From the lens: 65535 / 110 mm = 595.8 (`device.py` L1076-1084; L1020-1032) | Wrong value scales every speed. 500 on a 110 mm field runs 16 % slow |
| D12 | `.cor` label | `label.decode("utf-16")` can raise `UnicodeDecodeError` (L868, L914) | Falls back to UTF-8 (L1074-1077, L1124-1127). Commit `e13e8b6`, 2025-06-01 | Port it |
| D13 | Missing `.cor` | An unreadable file silently becomes no correction at all (L853-862) | The same, but logged (L1056-1068) | Check the file ourselves and refuse to run without it |
| D14 | Red-light helpers | `light_on()` and `light_off()` also write the port, by list or realtime depending on the configuration (L625-651) | They only flip the bit; the caller writes (L991-1001) | API difference only |
| D15 | Light straight to mark | No warm-up delay; port bit 0 is written only if the light was on (L444-449) | Realtime port write, also no warm-up delay (L489-494) | Always go lighting → initial → marking |
| D16 | Init pulse-killer values | Sends (0xFFB, 1, 409, 100) (L812-814) | Bug: `fpk2_p4 = self.service.fpk2_p3` sends (0xFFB, 1, 409, 409) (L869, L924) | GP is right here; EZCAD2 sends 0x64 = 100 (BALOR `balor\sender.py` L68-70) |
| D17 | Parameter order | Fibre: pulse width, power, frequency (L987-991) | Frequency, then power (L676-678), changed 2025-10-20 (`test\test_drivers_galvo.py` L4) | EZCAD2 also sends frequency first. Low risk |
| D18 | Extras | None | Serial-number check (L881-896), pin reload (L298-300), UV source (L955-961), raw mode (L461), a log line per list command (L229, L604-613) | Not needed |
| D19 | End delay | None added. `delay_end` is used only by `dwell()` (L580) | Appends `listDelayTime(delay_end / 10)` before leaving marking (`driver.py` L598) | Add it at the end of our marking sequence |

### 2.2 `usb_connection.py`

`[code]` The two files do the same thing. Same ID `0x9588:0x9899`, write endpoint 0x02, read endpoint 0x88, 100 ms timeout, 8-byte replies, packets of exactly 12 or 3072 bytes (MK L13-17, L32, L272-315; GP L13-17, L36, L254-297). MK only adds translation plumbing and Windows driver hints (L236-247). Shared behaviour to know:

- On any USB error in a write or read, both close the device, which includes a USB reset (MK L183-193, L254-270), reopen it and retry up to four times. `init_laser()` is not run again. A failed read is retried without re-sending the command.
- After the last failure `send()` returns `(-1,-1,-1,-1)`. `[inferred]` −1 has every bit set, so the board then looks READY and BUSY at once: `wait_ready()` passes and `wait_idle()` never ends.
- A failed `set_configuration()` is logged and ignored, with a hint that moving the cable to another USB socket may cure it (MK L113-128).

### 2.3 Traps present in both

- `[code]` Packets are 256 commands of 12 bytes, padded with `listEndOfList` (0x8002). Before each packet the code waits for READY; after each it sends `SetEndOfList(0)`. `ExecuteList` goes out only after the third packet, or when the mode is left (GP L1120-1133, L422-432; MK L567-587, L464-474). A job of 512 commands or fewer does nothing until then.
- `[inferred]` The host-side list buffer isn't cleared on entering marking. Commands appended after an abort would be sent at the start of the next job (GP L441-473, L750-768).
- `[code]` Status is polled every 10 ms with `GetVersion` (0x0007), using word 3 of the reply (GP L398-400, L676-714).
- `[code]` `init_laser()` runs on every connect: reset, upload the `.cor` table (4,225 writes), enable laser, modes, standby, pulse killer, PWM, oscillator off, second pulse-killer set, fly resolution, enable Z, analog port 0x7FF (GP L780-830; MK L853-935). It doesn't write the output port.
- `[inferred]` After `ExecuteList` both go straight to `wait_idle()`. If BUSY rose late, the end-of-job sequence would run early. MeerK40t has worked this way for years, so probably fine; worth one look.

## 3. How MeerK40t does each workflow

### 3.1 Red-light outline preview (`livelightjob.py`)

- `[code]` The preview is a spooler job with priority −1 (L57). `execute()` runs `pre_job`, sleeps in 50 ms steps until stopped, then runs `post_job` (L155-173). The tracing itself runs in a second thread (L175-216).
- `[code]` `pre_job` calls `rapid_mode()` then `light_mode()` (L294-315). From idle, `light_mode()` resets the list, appends `listReadyMark`, clears port bit 0, sets the light bit and appends `listWritePort` (controller.py L534-561). The oscillator is not touched.
- `[code]` Whenever the artwork changes: `abort()`, light off with a realtime port write, `goto_xy` to the last position, set the speeds to `redlight_speed`, `light_mode()` again (L183-197).
- `[code]` `trace_redlight` (L218-267) walks the points. The first point of each sub-path is a `dark()` move (light bit off), the rest are `light()` moves (light bit on). Both are `listJumpTo`. Out-of-range points are clamped. At the end it jumps dark to the first point. The outer loop repeats this for ever; the wait for READY before each packet is the only throttle.
- `[code]` Points are shifted and rotated by the red-light correction (L483-511), mapped through the view, and resampled every 100 galvo units, about 0.17 mm (L31, L513-538).
- `[code]` Stop: `post_job` cancels the thread, calls `abort()`, sets the light on or off and writes the port (L317-341). Sending a normal job stops lower-priority jobs first (`meerk40t\core\spoolers.py` L676-687). That is how MeerK40t goes from outline to burn.
- `[code]` EZCAD2's own preview is the same idea: an endless run of jump commands with every delay at 0 (BALOR `Documentation\scratch 1.odt`, the capture taken as lighting starts).
- `[inferred]` MeerK40t has offset and angle settings for the red pointer because the red beam is not exactly on the marking beam. Expect to calibrate the same thing.

### 3.2 Start on foot pedal, and wait for input

- `[code]` Pedal state is `read_port()` (0x0025), reply word 1, bit `footpedal_pin`, default 15 (`driver.py` L911-917; `device.py` L332-343). BALOR reads the same bit, mask 0x8000 (`balor\sender.py` L377-384, L986-987).
- `[code]` **Polarity is disputed.** MK defaults to active low: pressed means the bit reads 0 (`device.py` L386-404; `driver.py` L928-946). BALOR treats a 1 as pressed. Measure it.
- `[code]` **MK has no mode in which the pedal starts the job.** The pedal actions are `ignore` (default), `pause_resume_toggle`, `pause_while_pressed` and `stop` (`device.py` L358-384). A thread polls every 0.5 s and acts on changes only (`driver.py` L97, L887-1019). Merged 2026-01-06: <https://github.com/meerk40t/meerk40t/pull/3149>.
- `[code]` An arm-and-start pedal mode is an open, unmerged pull request: <https://github.com/meerk40t/meerk40t/pull/3273> (2026-09-18). It ignores a pedal already held when polling starts, needs release and re-press, and ignores presses while a job is queued or running. MK's manual already describes it (`docs\manual\chapters\appC-driver-settings.tex` L398-400), so manual and code disagree.
- `[code]` The supported way is an Input operation inside the job. On reaching it the driver, by default, calls `rapid_mode()` (flush, wait idle, oscillator off), polls `read_port()` until the masked bits match on more than `input_passes_required` reads in a row, sleeping 50 ms after a mismatch, then calls `program_mode()` (`driver.py` L352-377, L531-537). So MeerK40t waits for the pedal with the oscillator off. Copy that.
- `[code]` The alternative, `input_operation_hardware`, appends `listWaitForInput(mask, 0)` (0x8022) so the board waits (`driver.py` L532-533). Its docstring only says the command is unknown (controller.py L1390-1396), and the value argument is ignored. Low confidence it works. Don't use it.
- `[code]` EZCAD2 polls too: BALOR's notes say that once EZCAD2 has started, it sends the board a 0x25 or 0x07 query every few milliseconds to watch it (BALOR `Documentation\examples.txt` L98-100). `[inferred, high confidence]` The pedal is not a hardware trigger in any of these programs.
- `[vendor]` LightBurn says to set the Start Marking port to None when no foot switch is fitted, because electrical noise can otherwise start a job. It also has an option that needs a press and a release before starting. <https://docs.lightburnsoftware.com/2.0/Reference/DeviceSettings/GalvoPorts/>

### 3.3 Pause and resume

- `[code]` Pause is `StopList` (0x0020), resume is `RestartList` (0x0013) (controller.py L841-851; `driver.py` L764-787). While paused the producer sleeps in 50 ms steps and `_list_end()` in 0.3 s steps (L576-577). The oscillator stays on.
- `[code]` Status values noted from real hardware: idle 0x0220, running 0x0224, paused 0x0228 (`galvo_commands.py` L855-864).
- `[inferred]` Recommendation: no pause. A job takes seconds, and pause leaves the source armed.

### 3.4 Emergency stop and abort

- `[code]` Console `estop`: stop the job object, clear the queue, set the driver's abort flag, call `driver.reset()` (`galvo_commands.py` L260-276), which calls `connection.abort()` (`driver.py` L789-797). The producer loop then sees the flag, aborts again and returns (L842-848).
- `[code]` `abort()` (controller.py L821-839): `StopExecute` (0x001F), clear pause, `Fiber_SetMo(0)`, `ResetList` (0x0012), send one dummy packet with `SetEndOfList(0)` and `ExecuteList`, reset counters, `Fiber_SetMo(0)` again, port bit 0 off, realtime `WritePort`. The red-light bit is left alone. BALOR's abort is the same recipe (`balor\sender.py` L327-343).

### 3.5 Start and end of a marking job

- `[code]` Start, `program_mode()` from idle (controller.py L486-532): `ResetList`; port bit 0 on and realtime `WritePort`; **realtime `Fiber_SetMo(1)`**; `listReadyMark`; `listDelayTime` of `delay_openmo` (8 ms); `listWritePort`; `listJumpSpeed`.
- `[code]` Each segment: `set_settings` appends, only when changed, pulse width if enabled, jump speed, Q-switch period, power, mark speed, and the on, off and polygon delays (L643-708). Then `listJumpTo` or `listMarkTo`.
- `[code]` End: `listDelayTime(delay_end / 10)` (`driver.py` L598); then `rapid_mode()`: `listEndOfList`, send, `ExecuteList` if not yet running, wait until not BUSY, **`Fiber_SetMo(0)`**, port bit 0 off, `WritePort`, `GetMarkTime(3)` (controller.py L464-481); then red light on or off (`driver.py` L604-609).
- `[code]` MK's own expected list for a 10 mm square (`test\test_drivers_galvo.py` L5-22): ReadyMark, DelayTime 0x320, WritePort 0x0001, JumpSpeed, QSwitchPeriod, MarkCurrent, MarkSpeed, LaserOnDelay 0x64, LaserOffDelay 0x64, PolygonDelay 0x0A, JumpTo, MarkTo ×4, DelayTime 0x1E, EndOfList.
- `[code]` **EZCAD2 does it differently.** It switches the oscillator inside the list around every shape: `listFiberOpenMO 1`, wait 8 ms, marks, wait 300 µs, `listFiberOpenMO 0` (BALOR `Documentation\scratch 1.odt`, the first capture, a square marked once; `balor\command_list.py` L787-812). MK and GP switch it once per job with the realtime command and leave it on across jumps. `[inferred]` Both are reported to mark. From code alone I can't say which the B4's source prefers.

## 4. Device settings and defaults

`[code]` Settings are declared in `device.py`. Lines in the Applied column are in `controller.py` unless another file is named. The GP column gives the constructor name and default. Names such as Start TC are EZCAD2's labels for the same delay.

| Setting | Default | Units | Meaning | Applied | GP |
|---|---|---|---|---|---|
| `source` | `fiber` | | fibre, CO2 or UV command set | L451-459, L676-686, L937-974 | `source`, fixed to fibre in the wheel (L138) |
| `lens_size` | `110mm` | length | Field width; the bed is this square | `device.py` L143-155, L1133-1160 | none |
| galvo units per mm | 595.8 | | 65535 / `lens_size` | L1020-1032 | `galvos_per_mm` 500 |
| `corfile_enabled`, `corfile` | off, none | path | Lens correction table | L856, L903, L1056-1141 | `cor_file` none |
| `flip_x`, `flip_y`, `swap_xy`, `rotate` | off, on, on, 0 | | Axis mapping | `device.py` L183-237, L1149-1159 | none |
| `interp` | 5 | galvo units | Step when flattening curves. The on-screen label wrongly calls it a number of points | `driver.py` L241-245, L427-431 | none |
| `light_pin` | 8 | output bit | Red pointer | L298-300, L991-1001 | `light_pin` 8; the sample settings in `galvoplotter-git\examples\default.json` L4 say 4 |
| `footpedal_pin` | 15 | input bit | Pedal, in ReadPort word 1 | `driver.py` L916-917 | `foot_pin` 15 |
| output bit 0 (fixed) | | | On while marking. Purpose not stated | L476, L492, L498 | `laser_pin` 0 (L96) |
| `pedal_mode` | `ignore` | | Pedal action during a job | `driver.py` L908-998 | none |
| `pedal_active_low` | on | | Pressed means the bit reads 0 | `driver.py` L928-946 | none |
| `input_passes_required` | 3 | reads | Matching reads in a row | `driver.py` L353 | same name, unusable (D8) |
| `input_operation_hardware` | off | | Let the board wait for input | `driver.py` L532-533 | none |
| `redlight_speed` | 3000 | mm/s | Preview speed | `livelightjob.py` L189-196 | `light_speed`, `dark_speed` |
| `redlight_delay_dark`, `redlight_delay_light` | 1, 1 | labelled µs | Jump delay in the preview | `livelightjob.py` L229-230, L260-265 | `delay_jump_short` |
| `redlight_offset_x`, `redlight_offset_y`, `redlight_angle` | 0 mm, 0 mm, 0° | | Red pointer correction | `livelightjob.py` L483-511 | none |
| `redlight_preferred` | off | | Leave the pointer on after a job | `driver.py` L604-609 | none |
| `default_power` | 500 | per mille | 50 %. Sent as 0–4095 | L670-672, L953-954, L1045-1050 | `power` 50 (%) |
| `default_speed` | 100 | mm/s | Mark speed, sent in galvo units per ms | L688, L1263-1276 | `mark_speed` 100 |
| `default_rapid_speed` | 2000 | mm/s | Jump speed | L532, L663-668, L1208-1215 | `travel_speed` 2000 |
| `default_frequency` | 30 | kHz | Sent as period 20000 / f, in 50 ns steps | L673, L963-968, L1034-1043 | `frequency` 30 |
| `pulse_width_enabled` | off | | MOPA only | L650-661 | none |
| `default_pulse_width` | 4 | ns | One of 1, 2, 4, 6, 9, 13, 20, 30, 45, 55, 60, 80, 100, 150, 200, 250 | L650-661, L1425-1435 | `pulse_width` none |
| `default_fpk` | 10 | % | CO2 and UV only | L976-989 | `fpk` none |
| `delay_laser_on` | 100 | µs, may be negative | Wait from mirror start to laser on (Start TC) | L694-708, L1217-1227 | same, 100 |
| `delay_laser_off` | 100 | µs | Wait before laser off (Laser Off TC) | L1229-1241 | same, 100 |
| `delay_polygon` | 100 | µs, sent ÷10 | Pause at corners (Poly TC) | L1289-1300 | same, 100, sent raw (D1) |
| `delay_end` | 300 | µs, sent ÷10 | Wait after the last mark (End TC) | `driver.py` L598 | same, 300, unused (D19) |
| `delay_openmo` | 8 | ms, sent ×100 | Wait after oscillator on | L516-517 | `delay_open_mo` 8 |
| `delay_jump_short`, `delay_jump_long`, `delay_distance_long` | 8, 200, 10 mm | labelled µs | **Not applied anywhere in MK** | `device.py` L715-751 | short 8 on every `goto`; long only if a distance limit is passed |
| `first_pulse_killer` | 200 | µs | `SetFirstPulseKiller` 0x001A, at connect | L916 | same |
| `pwm_half_period`, `pwm_pulse_width` | 125, 125 | not stated | 0x001E, 0x0006, at connect | L918-921 | same |
| `standby_param_1`, `standby_param_2` | 2000, 20 | not stated | `SetStandby` 0x001D | L914 | `standby_p1`, `standby_p2` |
| `timing_mode`, `delay_mode`, `laser_mode`, `control_mode` | 1, 1, 1, 0 | not stated | 0x001C, 0x0017, 0x001B, 0x0016 | L906-913 | same |
| `fpk2_p1` to `fpk2_p4` | 0xFFB, 1, 409, 100 | labelled V, V, µs, µs | `SetFpkParam2` 0x002E | L924 (bug D16) | `fpk_max_voltage`, `fpk_min_voltage`, `fpk_t1`, `fpk_t2` |
| `fly_res_p1` to `fly_res_p4` | 0, 99, 1000, 25 | not stated | `SetFlyRes` 0x0032 | L926 | `fly_resolution_1` to `_4` |
| `mock` | off | | Use the fake connection | L370 | `mock` |
| `machine_index` | 0 | | **Ignored**: the controller hard-codes 0 (L286) | none | `machine_index` 0 |
| `serial_enable`, `serial` | off, empty | | Refuse other boards | L881-896 | none |

- `[code]` The connect-time numbers (modes, standby, PWM, pulse killer, fly resolution) are what EZCAD2 sent to one 20 W Q-switched machine in 2021. BALOR's comments record the EZCAD2 values 0x0FFB, 1, 0x199, 0x64 for the second pulse-killer command and 0x0000, 0x0063, 0x03E8, 0x0019 for fly resolution (BALOR `balor\sender.py` L68-75, L169-188). GP and MK copied them. `[inferred]` They are captured, not understood. The B4's own values are in its EZCAD2 configuration.
- `[code]` Units confirmed by BALOR's captures (`Documentation\notes.odt`): laser on and off delays 1 µs per unit; wait command 10 µs per unit; power 4095 = 100 %; Q-switch period 50 ns per unit; a negative on-delay is sent as the magnitude with 0x8000 in the next word.
- `[vendor]` LightBurn describes the same delays, all in microseconds, and says too long a polygon delay over-burns corners while too short a one rounds them. <https://docs.lightburnsoftware.com/2.0/Reference/CutSettingsEditor/GalvoSpecificCutSettings/>

## 5. EZCAD2 configuration and `.cor` files

- `[code]` **No `markcfg7` import.** A search of the whole MeerK40t tree for `markcfg` and `mrkcfg` finds nothing. Device settings are entered by hand.
- `[code]` MeerK40t imports two other EZCAD things. Project files `.ezd` (`meerk40t\extra\ezd.py`; pen fields at L343-374). Material libraries `.lib` and `.ini` (`meerk40t\gui\materialmanager.py` L1619-1813), which give the name map: `MARKSPEED` → speed, `POWERRATIO` ×10 → power, `FREQ` ÷1000 → kHz, `JUMPSPEED` → jump speed, `STARTTC` → `delay_laser_on`, `LASEROFFTC` → `delay_laser_off`, `POLYTC` → `delay_polygon`, `QPULSEWIDTH` → pulse width, `LOOP` → passes. Use this map to carry EZCAD2 test-grid results to the Pi.
- `[code]` **`.cor` files are read by both, identically apart from D12.** The first 22 bytes are a label. If it is UTF-16 `LMC1COR_1.0`, skip 506 more bytes, then read 65 × 65 pairs of 8-byte floats. Otherwise skip 14 more bytes (36 in all; BALOR also seeks to 0x24, `balor\sender.py` L241-252), then read 65 × 65 pairs of 32-bit integers. Negative values become magnitude + 0x8000 (MK L1088-1133).
- `[code]` Upload at every connect: `WriteCorTable(1)`, then 4,225 `WriteCorLine(dx, dy, 0 for the first, else 1)` with no reply read (MK L903, L1135-1141, L1530-1531). With no file: `WriteCorTable(0)` (L1085-1086).
- `[code]` The header holds a scale: float 43 of 63 in the new format, the float at offset 0x1C in the old (MK L1070-1083). The GUI sets `lens_size = 65536 / scale` mm (`gui\balorconfig.py` L212-223). So the scale is galvo units per mm: feed it to `galvos_per_mm`.
- `[inferred]` Expected sizes are 68,128 bytes (new) or 33,836 (old) if nothing follows the table. I couldn't check a real file: BALOR's `default.cor` is a different 21,125-byte dump.

## 6. Mock device and the status word

- `[code]` **Neither project simulates the board.** MK's mock returns 8 random bytes unless the last write set a canned reply (`mock_connection.py` L146-163). Two commands do: `GetSerialNo` → the text `meerk40t`; `ReadPort` → input bits taken from the PC keyboard through wx (Caps Lock = pedal, Ctrl = bit 0, Shift = bit 1, Alt = bit 2), all 0 without wx (L59-89). GP's mock is random for everything (GP `mock_connection.py` L100-113), and its `close()` raises `KeyError` if not open (L50).
- `[inferred]` With random replies READY and BUSY flip on every poll, so the waits end by luck. MK's tests compare only the list text written; GP's only check that nothing hangs.
- `[code]` Every single command is answered with 8 bytes, four little-endian words (MK L436-439). Word 3 is the status after any command: BALOR stores the last word of every reply as the board's condition (`balor\sender.py` L967-987). So one `ReadPort` gives the pedal (word 1) and the status (word 3) together. `[inferred]`

| Bit | Name | How the code uses it |
|---|---|---|
| 0x04 | BUSY | A list is executing; a red-light job counts as busy too (BALOR `balor\sender.py` L269-273). `wait_idle()` loops while set (MK L813-819) |
| 0x20 | READY | The board can take another packet. Waited for before each packet (MK L575, L805-811; BALOR L264-267) |
| 0x40 | AXIS | A rotary or stepper axis is moving (MK L797-803) |
| 0x08 | paused | From `GetListStatus` word 3 (MK L1499-1514) |
| 0x0200 | unknown | Set in all three noted values 0x0220, 0x0224, 0x0228 (`galvo_commands.py` L855-858) |

| Command | What the code does with the reply |
|---|---|
| `GetVersion` 0x0007 | Word 3 = status (MK L443-445) |
| `GetSerialNo` 0x0009 | Four words shown as a hex serial (MK L876-880) |
| `GetListStatus` 0x000A | Word 3 bits 0x04 and 0x08; word 2 bit 0 is shown as the list-running flag (`galvo_commands.py` L863-872) |
| `ReadPort` 0x0025 | Word 1 = 16 input bits (`driver.py` L917; `gui\balorconfig.py` L180-191) |
| `GetAxisPos` 0x002A | Words 1 and 2 = 32-bit position (`galvo_commands.py` L708-711) |
| `GetMarkTime` 0x0041, argument 3 | Logged raw. The code comment says the meaning of the payload isn't known (MK L1671-1676) |
| `Fiber_GetStMO_AP` 0x0034 | Printed raw. BALOR guesses it is the source's status lines (`balor\sender.py` L82-88) |
| All other single commands | Reply read and ignored |
| `WriteCorLine` 0x0010, list packets | No reply is read |

## 7. ComMarker, laser sources and known hardware problems

- `[code]` MK and GP never mention ComMarker, B4, Raycus, MAX or IPG. JPT appears only in the name of list command 0x8050, `listJptSetParam`, which is documented as unknown and never called (MK L1455-1462). MOPA pulse width goes through `listFiberYLPMPulseWidth` (0x8026). For the non-MOPA B4, leave pulse width unset.
- `[code]` BALOR's test machine was an LMCV4-FIBER-M with a 20 W Q-switched source (`balor\sender.py` L35, L76-78; `balor\command_list.py` L805). Everything in MK and GP descends from that one machine plus later user reports.
- `[forum]` MeerK40t's issue tracker has no hits for the word commarker (searched 2026-11-15). galvoplotter has had one issue, a Windows driver question: <https://github.com/meerk40t/galvoplotter/issues/6>, and one unanswered pull request about spooler recovery after aborts: <https://github.com/meerk40t/galvoplotter/pull/7>.
- `[forum]` A B4 on Linux shows as `9588:9899 BJJCZ USBLMCV4`. One owner's board was absent from `lsusb` until the emergency stop was released. That owner never got LightBurn on Linux to connect (March 2024). <https://forum.lightburnsoftware.com/t/linux-commarker-b4-setup-in-lightburn/132122>
- `[forum]` B4 20W: a 0 % power test still marked. ComMarker support replied in that thread (2026-05-14) that the laser has a "minimum output power" protection, usually 1 % to 10 %. <https://forum.lightburnsoftware.com/t/commarker-b4-20w-fiber-unable-to-lower-power-to-zero/189707>
- `[code]` Problems the code itself admits: USB configuration failures that may clear on another USB socket (MK `usb_connection.py` L123-127); a note that detaching the kernel driver can raise a USB error (L82); a 50 ms sleep after init, added for a race condition the author couldn't explain (BALOR `balor\sender.py` L142; kept at MK L934, GP L829); many list commands documented only as unknown or not understood (MK L1310-1462).
- `[vendor]` MeerK40t's manual gives the Linux rule `SUBSYSTEM=="usb", ATTR{idVendor}=="9588", ATTR{idProduct}=="*", MODE="0666"` (`docs\manual\chapters\ch04-connecting-your-laser.tex` L254-255). It covers both product IDs.

## 8. `clone_loader.py`

- `[code]` It uploads firmware to boards that power up as USB `9588:9980` (L16-17). It sends vendor control requests with `bRequest=0xA0`: `wValue=0xE600` with data 01, then one request per chunk (address and up to 16 bytes), then `0xE600` with data 00 (L324-365).
- `[inferred, high confidence]` That is the standard RAM download of a Cypress EZ-USB FX2 chip; 0xE600 is its CPU reset register. The file's own docstring describes it as FPGA initialisation. The image holds a USB descriptor with ID `9588:9899`, the strings `BJJCZ` and `USBLMCV2`, and endpoints 0x02 and 0x88 (L96-106), so the board comes back as the normal ID.
- `[code]` Data comes from a built-in chunk list (L22-321), the default (`galvo_commands.py` L1208-1215), or from a Windows driver file such as `Lmcv2u.sys`, read as 22-byte records from an offset chosen by the file's MD5. Six hashes are known; an unknown file is read at a guessed offset 0x4440 (L340-349, L368-381).
- `[code]` MK runs it automatically after the first failed connect (controller.py L386-387). GP has nothing like it. `[inferred]` A RAM download is lost at power-off, so it would be needed after every power-up.
- `[code]` The standalone `lmcv2u-loader` does the same for boards labelled `FIBER/CO2-V` (`refs\lmcv2u-loader\load.py` L6-7, L47-58).
- **For us:** needed only if `lsusb` shows `9588:9980`. `[forum]` B4 reports show `9588:9899`.

## 9. Where the sources disagree

1. **Polygon delay units.** GP sends µs unchanged; MK divides by 10 (D1).
2. **Pedal polarity.** MK: pressed reads 0 by default. BALOR: pressed reads 1 (section 3.2).
3. **Pedal bit.** MK, GP and BALOR say 15. `[forum]` One LightBurn user found his on 14 (<https://forum.lightburnsoftware.com/t/galvo-foot-pedal-enabling/71734>). A ComMarker support article reportedly names input IN2; I saw that only as a search-result summary, because the page refused the fetch (<https://support.commarker.com/hc/en-us/articles/49951193314457>). Unverified.
4. **Red pointer bit.** 8 in MK (`device.py` L345-356), BALOR (`balor\sender.py` L371-375) and GP's constructor (L49); 4 in galvoplotter's own sample settings (`galvoplotter-git\examples\default.json` L4). That file isn't in the wheel, so the installed examples can't find it.
5. **Axis order.** BALOR: jump and mark take (y, x) (`balor\command_list.py` L151-155, L196-202). MK and GP name the first parameter x. MK's test shows scene point (20 mm, 20 mm) going out as (0xD174, 0x2E8B), that is (110 − y, x) (`test\test_drivers_galvo.py` L15, L100).
6. **Oscillator control.** Realtime, once per job (MK, GP), against in-list around each shape (EZCAD2, BALOR) (section 3.5).
7. **Reset command.** MK and GP call 0x0040 `Reset` (MK L105). BALOR calls 0x0040 `IS_LITE_VERSION`, with a comment that it seems to put the board into a reduced mode for EZCAD Lite, and uses 0x0003 for reset (`balor\sender.py` L30, L96). MeerK40t sends 0x0040 with argument 0 at every connect and works in the field, so low concern.
8. **MK manual against MK code.** The manual lists an arm-and-start pedal action and a 0.25 s poll setting; the code has neither (section 3.2).
9. **MK comments against MK code.** Comments name the lock `_usb_lock` and `list_lock` (`driver.py` L93, L891-892); it is `_send_lock`.
10. **lmcv2u-loader.** Its README says `9588:9880`; its code says 0x9980 (`README.md` L3, `load.py` L7).

## 10. Not settled: check on the machine

1. Does `lsusb` show `9588:9899` or `9588:9980`?
2. Which bit of `ReadPort` word 1 changes with the pedal, and which level means pressed? Log all 16 bits released and pressed.
3. Which output bit drives the red pointer: 8, 4 or another? What does output bit 0 do on the B4?
4. Axis mapping: trace an asymmetric shape with the red pointer and compare with the jig.
5. How far is the red pointer from the real mark, in x, y and angle?
6. Polygon delay units: time a many-cornered path at 0, 100 and 1000. Needs real marking on scrap.
7. Jump delay: units, and whether leaving it at 8 gives clean line starts.
8. Status word on the B4 when idle, running a preview, and running a mark. Does BUSY rise at once after `ExecuteList`?
9. The B4's `.cor`: size, label, scale. The EZCAD2 values for the connect-time settings in section 4.
10. With the oscillator on across jumps, is anything marked between shapes?
11. How much of a buffered list still runs if the USB cable is pulled? Try it during a red-light preview only.
12. What `Fiber_GetStMO_AP` and `GetMarkTime` return, logged raw.

## Independent verification

Checked 2026-11-15 by a second agent that was told to doubt this report. I re-read the cited source myself, re-ran the method comparison (files parsed, never executed) and read the GitHub, PyPI, LightBurn and forum pages again. Nothing was run against a laser.

Limits: web search was not available to me (the session's search budget was spent), so I could not look for second sources. The web pages were read through a page summariser. ComMarker's support site answered 403.

One more source, which this report did not use (reports 01, 03 and 10 do): **CAP** = BALOR `balor\BJJCZ_LMCV4_FIBER_M_blobs.py`. It is the USB traffic between EZCAD2 and Bryce's LMCV4-FIBER-M board, stored as data: 987 commands with their replies, plus list packets. I decoded it with a script that only parses the file.

**Result: 15 claims confirmed, 5 confirmed in part (C4, C9, C13, C14, C17), none refuted.** The recommendation to vendor galvoplotter and patch it stands. Line numbers are in each project's `controller.py` unless a file is named.

| Claim | Verdict | What I saw | Correction or caveat |
|---|---|---|---|
| C1 snapshot | Confirmed | `[code]` My own parse of both classes: GP has 172 methods, MK 157; 136 shared, 88 identical apart from whitespace (89 if one comment is ignored too) and 48 different; 36 only in GP, 21 only in MK. MK L231-300 needs `service` for its log channel, settings and signals, L1029-1031 for speed conversion, and imports `meerk40t.balormk.*` (L15-16). `[vendor]` PyPI: 0.2.0 uploaded 2023-09-27, still the latest. GitHub's history of MK's file: 35 commits, 2023-10-19 to 2026-01-04, on its first page. | The counts are exact. "Cannot run without MeerK40t" is true as shipped; a small stand-in `service` object would run it, so vendoring MK's controller is possible, only more work than patching GP. GitHub shows 35 commits a page and there is an older page, so 35 is a floor. |
| C2 polygon delay | Confirmed | `[code]` GP L1255-1261: `abs(delay)` plus `0x0000 if delay > 0 else 0x8000`. MK L1289-1300: `int(min(65535, max(0, delay / 10.0)))`, one word. MK test L14 expects `000a`. BALOR `scratch 1.odt`: `0F 80 0A 00` in the marking captures; `notes.odt`: "0x000A (usually)". `[vendor]` GitHub commit 3616dfe, "Make polygon delay positive and value / 10", 2025-08-17, no reason given, at the end of two days of polygon-delay commits. | In favour of MK: in the same captures EZCAD2's End TC of 300 goes out as 30 in the wait command, so tens of microseconds is this board's habit. What EZCAD2 showed on screen for the polygon delay isn't recorded, so the test in section 10 is still needed. See also missed item 6. |
| C3 `wait_for_input` | Confirmed | `[code]` GP L589-617. Grep of the wheel: `_aborting` is never assigned; `is_shutdown` and `read_port` are not defined on `USBConnection` or `MockConnection`; `read_port` exists only on the controller (L1528). GitHub HEAD differs from the wheel by one constructor argument and doesn't fix it. | It is worse than "cannot work". While `self.connection` is still `None` (nothing sent yet), the loop condition at L597-599 is false, so the wait returns at once and `wait_for_input()` goes straight on to `marking_configuration()` (L589-592). It fails open. |
| C4 pedal bit | Partly | `[code]` MK `driver.py` L911-917, `device.py` L332-343 and L386-404: as stated. BALOR `sender.py` L377-384 tests `port[0] & 0x8000`, and `send_command` returns words 1 and 2 (L986-987), so that is word 1 bit 15, set meaning pressed. No Balor script ever installs the footswitch callback. CAP: all 834 `ReadPort` replies are `0000 FFFA 0000 0220` (first at L4283-4284), so on Bryce's board bit 15 rests at 1. MK `mock_connection.py` L75-76 sets the bit to 1 for "pedal down", against MK's own active-low default. | Two caveats. (1) Balor is weak evidence for "pressed reads 1": on its author's board that branch would have fired on the first read, and nothing shows it was ever used. MK contradicts itself. Polarity is open; design for neither. (2) 15 is a library default, not a B4 fact. Reports 03 to 05 in this folder (not re-checked by me) cite ComMarker's LightBurn settings with the door sensor on input 15 and the pedal on 14. So on the B4 bit 15 may be the door input. |
| C5 no start mode | Confirmed | `[code]` MK `device.py` L358-384: four choices, none starts a job. `driver.py` L97 (0.5 s), L887-1019. No `arm` or start mode and no `pedal_poll_interval` anywhere in `balormk\` (grep). Input operation: `driver.py` L531-537 and L318-326 call `rapid_mode()` first, which sends `Fiber_SetMo(0)` (controller L464-481). Manual `appC-driver-settings.tex` L398-400 describes the unmerged mode. `[vendor]` GitHub today: PR 3273 "Add an ARM/Start mode for the foot pedal in balor", opened 2026-09-18, still open; PR 3149 merged 2026-01-06. | Four things to know before copying MK. (a) The merged pedal thread treats a pedal that reads "pressed" at its first poll as a new press (`driver.py` L923-946). Only the open PR takes a baseline. (b) When the Input wait ends because of an abort or shutdown, MK still calls `program_mode()` (L535-537), which switches the oscillator on until the next abort check. An ended wait must not arm. (c) `input_passes_required` = 3 is 4 reads back to back, a few milliseconds, with no pause between matching reads (L371-375). Debounce by time. (d) PR 3273's text doesn't mention debouncing; that part of recommendation 4 is the report's own, and right. |
| C6 oscillator | Confirmed | `[code]` GP L441-473: `reset_list`, `port_on(0)`, `write_port`, `set_fiber_mo(1)`. Off again in L422-439, L750-768, L478-483 and at connect (L809-810). MK L486-532, L451-459, L464-481, L821-839. Light configuration from idle: GP L484-502, MK L542-560, no oscillator command. CAP: EZCAD2 sent `Fiber_SetMo` three times, always with 0 (L4267, the quit sequence, L7323), and never set output bit 0 around a mark. | (a) GP's light to mark path (L444-449) writes bit 0 only into the list, and only if the red light was on. (b) Coming from marking, both light configurations do send `Fiber_SetMo(0)`, without flushing the list first. (c) The "on" is a realtime command that EZCAD2 never sends, and nothing on the board undoes it if the Pi dies while armed. See missed item 2. |
| C7 spooler cancel | Confirmed | `[code]` GP L188-194, L196-210, L218-255, L750-768, L1120-1125. GP's own test cancels a marking job with `remove()` and never leaves the marking configuration (`galvoplotter-git\test\test_api.py`, `test_api_cancel_2job`). MK `driver.py` L412-413, L842-848; controller L821-839 (L825). | Three more faults in GP's spooler. (a) A job thread parked in `_list_end()` during a pause holds `_list_build_lock`, so `abort()` from another thread blocks at L751 before `StopExecute` has gone out. (b) Any exception from a job other than the two connection errors ends the spooler thread without clearing `_spooler_thread` (L239-255), so `start()` never starts another (L212-216). (c) After `ConnectionRefusedError` the spooler waits, then calls the same job function again from its first line (L244-250): a half-marked part would be marked again. MK's flag has a gap too: a producer already inside `_list_end()` sends its packet after the abort's `ResetList` (L567-587 against L821-833). |
| C8 send lock | Confirmed | `[code]` GP L383-396, no lock. MK L290, L431-441. `[vendor]` GitHub: PR 3149 added the send lock; commit 45ed1cc "Cover abrupt turning off of laser", 2025-08-31. CAP: word 0 of all 987 replies is 0x0000, and a command that returns nothing repeats the previous query's words 1 and 2 (L20-23, L4249-4276). | This matters more than "swapped replies" suggests. A reply carries nothing that says which command it answers. A `ReadPort` that receives a status poll's reply reads `0x4C02` as the input word on the reference board: bit 15 clear, bit 14 set. Depending on bit and polarity, that is a pedal press. See missed item 1. |
| C9 wait loops | Partly | `[code]` GP L383-396, L398-400, L676-714; `_sending` is assigned only at L84 (grep). GP `usb_connection.py` L254-297, L208-235, L237-252. MK L421-441, L789-819. -1 has both 0x04 and 0x20 set. | Right for MeerK40t, half right for galvoplotter. In GP `connect_if_needed()` is outside the `try` (L386). With the board gone, the first failed command returns the -1 tuple and the next raises `ConnectionRefusedError` about 6 s later, so GP's waits end with that exception. They spin for ever only if the board stays on the bus and stops answering. MK swallows the error (L425-428), so MK's waits are the ones that never end. Also: the four retries happen only while re-opening works. With the board gone it is one close, one failed `open()` (which returns -1, it doesn't raise), then `ConnectionError`. And if the board comes back within those 6 s, `init_laser()` runs again, the status reads idle and the job ends normally. See missed item 3. |
| C10 laser absent | Confirmed | `[code]` GP L337-381: ten failed opens, two 0.3 s sleeps each, the tenth raising after its first sleep: 5.7 s plus USB time. L369-377 sets `_disable_connect`; L338-344 then raises at once; L328-335 clears it. GP `send()` has no `try` around the connect (L386). MK L421-430 returns the error tuple. | A missing udev rule looks the same as "laser off": the failed `set_configuration()` is only logged (GP `usb_connection.py` L117-131) and `open()` returns -1. Tell them apart ourselves: device absent from the bus, or present but not openable. |
| C11 red-light preview | Confirmed | `[code]` MK `livelightjob.py` L31, L203-216 (endless loop), L218-267 (`dark` to the first point of each sub-path, `light` for the rest, all through `list_jump`), L317-341, L483-538; controller L734-756, L534-561; `device.py` L453-459. BALOR `scratch 1.odt`: EZCAD2's preview is jumps only, speed 0x05F6 (3000 mm/s at Bryce's scale), every delay 0. CAP: EZCAD2 switches the pointer with a realtime `WritePort 0x0100`, which is bit 8. | Differences worth knowing. EZCAD2 sends one jump per corner and leaves the pointer on; MK resamples and blanks. MK's "full" mode traces each element's convex hull where it has one (L464-481), not its true outline. GP's `light()` and `dark()` send a jump delay of 8 before the jumps unless told otherwise (L535-571); EZCAD2 uses 0 and MK 1. |
| C12 axis order | Confirmed | `[code]` BALOR `command_list.py` L151-155 and L196-202: "TRAVEL (y, x, …)" and "CUT (y, x, …)". BALOR `scratch 1.odt`, "straight line at 0,-10 with width 10x20": the 20 mm extent is in the first word, the 10 mm one in the second. MK `device.py` L183-217, L1149-1153; `core\view.py` L254-293 works out as first = 65535 - y, second = x; test L15-19 with L100 matches a rectangle traced forwards. GP L1162-1170 writes x then y untouched. | None. The B4's own mapping is set in its EZCAD2 configuration (which galvo is X, which axes are inverted), so the red-light test in section 10 decides. |
| C13 scale | Partly | `[code]` GP L51, L1086-1096. MK `device.py` L1076-1084; controller L1020-1032, L1070-1083; `gui\balorconfig.py` L212-223. All as stated. | Three caveats for recommendation 9. (1) In GP `galvos_per_mm` only converts speeds. Positions are raw galvo units from the caller, so the size of the engraving is entirely our transform. (2) 595.8 is MK's default for a nominal 110 mm lens, not a B4 value. The project's laser note has a B4 20W owner with a 125 mm field in EZCAD2, which would be 524. (3) One number may not fit both axes. In BALOR's EZCAD2 captures a square is 3975 units along one axis and 3757 along the other, 5.8 % apart (`scratch 1.odt`, "two squares"), and Bryce writes "about 10%" (`Documentation\examples.txt` L78-79). EZCAD2 applies that on the host. The 73 mm design has 5 mm of margin each side on the 83 mm face; a 13 % scale error uses all of it. That the `.cor` header holds this scale is MK's reading, untested on a ComMarker file. |
| C14 `.cor` and markcfg7 | Partly | `[code]` Grep of MK, GP and BALOR for `markcfg` and `mrkcfg`: nothing. MK L903, L1056-1141; GP L853-927. MK `extra\ezd.py` (pen fields L343-374) and `gui\materialmanager.py` L1619-1813 exist as described. | "Silently no correction" is true only when the file can't be opened (`except OSError`, GP L857-862, MK L1061-1068). A truncated file raises `struct.error` out of the connect in both. A file in any other layout is read as the old format with no check, so a wrong table is uploaded without a word. In GP a label that isn't valid UTF-16 raises `UnicodeDecodeError` out of every connect (L914). So D13 is right and urgent: check size (68,128 or 33,836 bytes) and label ourselves, and log a hash. |
| C15 mocks | Confirmed | `[code]` GP `mock_connection.py` L100-113. MK `mock_connection.py` L50-96, L146-163. | MK's canned `ReadPort` reply has a status word of 0, so it never reads READY. |
| C16 status word | Confirmed | `[code]` MK L206-208, L443-445, L771-819, L1499-1514; `galvo_commands.py` L855-864. BALOR `sender.py` L264-273, L986. CAP agrees from a second machine: status 0x0220 in 487 replies (idle), 0x0224 in 476 (list running, marking and red light alike), 0x0200 just after a packet until the board is ready again, 0x0204 or 0x0206 in the reply to `ExecuteList` itself. | On that board BUSY is already set in the `ExecuteList` reply (4 of 4), which answers the worry in section 2.3 about BUSY rising late. Check the same on the B4. Paused (0x0228) has BUSY clear, so `wait_idle()` returns during a pause. Bit 0x0002 shows briefly after `ExecuteList`; meaning unknown. |
| C17 clone loader | Partly | `[code]` MK `clone_loader.py` L16-17, L324-365, L96-106 (descriptor bytes `88 95 99 98`, strings BJJCZ and USBLMCV2), L433-454; controller L386-387; `galvo_commands.py` L1196-1215. `lmcv2u-loader\load.py` L6-7, L47-58. Request 0xA0 to address 0xE600 is the Cypress FX2 download, as the report infers. `[forum]` The LightBurn thread, both pages. | The forum machine is a B4 **30W MOPA**, not our 20W, and it is the only B4 in the thread; the other `lsusb` line is from a helper's unnamed machine. Section 7 says its owner never connected. On page 2 he reports a mark on steel with LightBurn run as root (2024-03-27), then access without root after adding this rule (2024-04-15): `SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="9588", ATTR{idProduct}=="9899", MODE="0666"`. So one B4-family board has marked from Linux, on a PC, with LightBurn. Still nothing for a 20W, a Pi or these libraries. |
| C18 zero power | Confirmed | `[forum]` The thread, read today: posts of 2026-05-13 and 05-14. A 0 % test burn marked. The owner quotes ComMarker's email: the laser "has a 'minimum output power' protection (usually 1%–10%)" and below that "may automatically maintain output at the minimum level, which is normal". | One owner, using LightBurn, relaying ComMarker's words; and I read it through a summariser as well. No second source. The conclusion doesn't depend on it: treat any list that holds a mark command as live. |
| C19 EZCAD2 oscillator | Confirmed | `[code]` BALOR `scratch 1.odt`, "Marking square once": jump, `21 80 01 00`, `04 80 20 03` (800 × 10 µs), four marks, `04 80 1E 00` (300 µs), `21 80 00 00`, jump home. `notes.odt` for the units. `command_list.py` L787-812. Neither MK nor GP ever calls `list_fiber_open_mo` (grep). CAP L7307-7326: around a mark EZCAD2 sends no realtime "on"; afterwards it sends `WritePort 0`, `Fiber_SetMo(0)` and `GetMarkTime(3)`. | One detail in section 4 is not supported: Balor's notes do not say that a negative on-delay is sent as magnitude plus 0x8000. The captures show `07 80 64 00 00 80` in some sessions and `07 80 32 00 00 00` in others and never say what was on screen. "Flag means negative" is MK's reading. If it is right, EZCAD2's value on that machine was -100 where MK and GP default to +100. |
| C20 connect defaults | Confirmed | `[code]` CAP L4249-4274 holds what EZCAD2 actually sent: control 0, laser 1, delay 1, timing 1, standby 0x07D0 and 0x14, pulse killer 0xC8, PWM 0x7D twice, `0FFB 0001 0199 0064`, `0000 0063 03E8 0019`. BALOR `sender.py` L68-75, L169-188; `examples.txt` L176-177. GP L53-70, L780-830. MK L869, L286; `delay_jump_*` and `machine_index` are read nowhere outside `device.py` (grep). | CAP shows two things EZCAD2 does at connect that MK and GP don't. It sends command **0x0003** (L20), Balor's `RESET`, where MK and GP send 0x0040, which EZCAD2 never sends in the capture and Balor names `IS_LITE_VERSION`. And it writes the output port to 0 (L4275). Section 9 item 7 rates the 0x0040 question "low concern"; the capture makes it a real difference to try on the B4. |

### What this report missed

1. **A bad reply can look like a pedal press.** `[code]` On any failure `send()` returns -1 in every word (GP L385-396, MK L422-441), so every input bit reads 1. Replies don't name their command (CAP), and a status poll's reply has `0x4C02` where `ReadPort` has the inputs. MK's mock answers with zeros, GP's with random bits. Whatever the bit and polarity turn out to be, one of these reads as "pressed". `[inferred]` The pedal reader needs all of: one thread and one command at a time; the -1 tuple rejected; after any timeout, the endpoint read dry before anything is trusted; the other 15 input bits equal to their learned rest pattern; a release seen first, then a press that holds for a set time (tens of milliseconds) across several good reads.
2. **Let the board switch the oscillator off.** `[code]` MK and GP switch it on and off with realtime commands, so it stays on if the Pi process dies, the cable drops or an exception skips the cleanup. EZCAD2 does both inside the list (0x8021). `[inferred]` Take half of each: keep the realtime "on" at arming, and make `listFiberOpenMO(0)` the last command of every marking list, after the End TC wait, so the board disarms itself when the list ends whether or not the Pi is still there. GP has `list_fiber_open_mo()` already. Don't copy EZCAD2's in-list "on": a list that arms the source by itself would fire if the board ever replayed it, and reports 03 and 10 describe a board input that repeats the list in memory. Untested; item 7 may show whether it worked.
3. **A USB fault during a mark must fail the job, not continue it.** `[code]` Both libraries retry by closing, resetting and reopening the USB device, then sending the same packet again or reading again without re-sending (GP `usb_connection.py` L254-297), and they reconnect with a full `init_laser()` in the middle of a job (GP L355-359, L386). Afterwards the status reads idle, so the job ends "normally" with part of the list lost, or possibly a packet sent twice. `[inferred]` While marking: no retries. Any USB error means `abort()` if it can be sent, the job recorded as "failed, part may be marked", and nothing more until the owner decides. Never start the same mark twice automatically, including after a Pi restart: write "marking started" to disk before arming.
4. **Out-of-range points are dropped silently, which can burn a stray line.** `[code]` GP's `goto()` and `mark()` return without a word if a coordinate is outside 0–65535 (L509-522); MK's do the same (L714-729). A dropped jump followed by a valid mark burns a line from wherever the beam was. GP also sends power above 100 % unclamped (L1109-1114; MK clamps at L946). `[inferred]` Before the first command goes out, check every point against the design window in galvo units and every setting against its limits, and refuse the whole job otherwise.
5. **GP's `marking()` block runs the partial list when an error leaves it.** `[code]` Its `finally` calls `initial_configuration()`, which sends and executes whatever is buffered (L406-412, L422-432). So on our stop flag or any exception, call `abort()` before leaving the block; after that the `finally` does nothing (L423-424). Recommendation 5 names the right two calls; this is the order they must come in.
6. **The corner-angle word.** `[code]` EZCAD2 fills the third word of every mark command with the turn at that vertex: 0x8000 at the 90° corners of a square, 0x4000 on what Bryce calls a gentle turn, values in between on a hexagon, 0 for a first segment or a straight run (BALOR `scratch 1.odt`; `notes.odt` under 0x8005). MK and GP always send 0 (GP L1187-1195, MK L1188-1194). `[inferred]` If the board scales the polygon delay by it, which "delay mode 1" hints at, then with 0 everywhere the polygon delay may do nothing: corners may round at speed, and the factor of ten in D1 could not be seen. Low confidence, and it affects quality only. One test on scrap decides.
7. **Two checks EZCAD2 makes that MK and GP skip.** `[code]` CAP: before a mark EZCAD2 reads `Fiber_GetStMO_AP` (0x0034; 0x0241 on Bryce's healthy source, L7309-7310), and after it reads `GetMarkTime(3)` (0x0002D898 for one small square, plausibly microseconds, L7325-7326). `[inferred]` Log both from the first connect, and log 0x0034 idle, armed and after a job to see whether it follows the oscillator. Later: refuse to arm unless the source status is the known good value, and treat a mark time far from the expected one as "not engraved".
8. **`settings_file` is a raw `__dict__.update()`.** `[code]` GP L172-176: any key in that JSON overwrites any attribute, private ones included. Keep the file local, validate it ourselves, and never build it from job data.
9. **A second gate inside the board, worth one test.** `[inferred]` `listWaitForInput` (0x8022) as the first command of the marking list would make the board itself wait for the pedal before any mark, so a bad reply on the host (item 1) could not start a mark alone. MK never tested it and passes level 0 (`driver.py` L532-533); this report says not to use it. Try it once, in a red-light-only list, before deciding.
10. **A mark list with the oscillator off is not a dry run either.** `[inferred]` From memory of IPG-style source manuals, not checked today: they forbid switching the amplifier while the oscillator is off. So recommendation 6 holds in its strict form: only jump commands are safe for motion tests.

### Tests to add to section 10

1. Log words 1 and 2 of `ReadPort` and of `GetVersion` at rest, so we know what a swapped reply would look like. Log `Fiber_GetStMO_AP` idle, armed and after a job.
2. Red light: trace the 73 × 43 mm rectangle and measure both sides. That gives a scale for each axis before anything is marked.
3. Red light: a list that starts with `listWaitForInput` for the pedal bit. Does the board wait, and does `abort()` end the wait?
4. First mark on scrap: does an in-list oscillator "off" at the end of the list work (item 2)? Then a small square at speed, with angle 0 and with real angles (item 6).
5. At connect: 0x0003 as EZCAD2 sends, against 0x0040 as MK and GP send. Any difference in the replies or in behaviour?

Pages read for this check: <https://pypi.org/pypi/galvoplotter/json>, <https://github.com/meerk40t/meerk40t/pull/3273>, <https://github.com/meerk40t/meerk40t/pull/3149>, <https://github.com/meerk40t/meerk40t/commit/3616dfe>, <https://github.com/meerk40t/meerk40t/commits/main/meerk40t/balormk/controller.py>, <https://github.com/meerk40t/galvoplotter/pull/7>, <https://docs.lightburnsoftware.com/2.0/Reference/DeviceSettings/GalvoPorts/>, and the three LightBurn forum threads linked above (the Linux one on both pages).

**Next action:** before any station code reads the pedal through galvoplotter's `read_port()`, build items 1, 3 and 4 into the laser thread's contract: reply checks, no retries while marking, and a bounds check before anything is sent.
