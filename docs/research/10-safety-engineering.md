# 10 · Safety engineering for the pedal-gated engraving station

> CORRECTION (independent check, 2026-11-15): no claim was refuted, and two are right only in part (C5, C20). Three points need fixing before the first hardware session. Test T1 cannot detect the ReMark input as written. The B4 has a second start control, a "Mark" button on the head, which this report never mentions. IN15 is on CON4 pin 9, not pin 2; pin 2 is an output that must not be grounded. Details are in [Independent verification](#independent-verification) at the end.

Research date 2026-11-15. The laser was not connected, so nothing here has been tested on the machine. Every important statement carries a label:

- **[code]** read in source code (file and line)
- **[vendor]** vendor manual, official documentation, regulation or regulator guidance
- **[forum]** user report
- **[inferred]** my own reasoning

Downloaded sources were read, never executed. IEC 60825-1 and ANSI Z136.1 are paywalled: I read only the IEC table of contents, OSHA's summary of the ANSI control measures, and the public US rule 21 CFR 1040.10.

Local source aliases (temporary copies made today; the same files are public upstream):

- `REFS` = `<scratch>\refs`
- `GP` = `REFS\pypi-galvoplotter-0.2.0\galvo` (exactly what pip installs), `GPGIT` = `REFS\galvoplotter-git`
- `MK` = `REFS\meerk40t-git\meerk40t\balormk` (HEAD d511944, 2026-09-25), `BALOR` = `REFS\balor-bryce`
- `BLOBS` = `BALOR\balor\BJJCZ_LMCV4_FIBER_M_blobs.py`: USB traffic captured from EZCAD2 on an LMCV4-FIBER-M board with a Raycus 20 W source. I parsed its literals as data (§10) to list what EZCAD2 sends.

## What this means for the design

1. **Software is the weakest layer. Its one job is to never cause an emission nobody asked for.** What protects eyes and lungs is physical: the laser has no power unless the owner stands at it, goggles go on before power-on, the door is shut, the duct runs, the emergency button is in reach. The board maker says the laser safety of the whole system is the customer's job and recommends a shutter against uncontrolled emission. [vendor: JCZ board manual, safety page] The B4 has no shutter.
2. **Use galvoplotter to build bytes, not to talk to the laser.** Compile the job to bytes, verify the bytes, hash them, show the preview, and after the pedal replay exactly those bytes through a small transmitter of our own (called SafeLink below). Confidence: high. The library's live control flow does these things [code, `GP\controller.py` unless noted]:
   - Any command connects and runs the full init if the device is not open (337-386).
   - USB errors do not raise. `send()` returns `(-1,-1,-1,-1)` (383-396), which the status helpers read as ready and busy at once (676-690). The caller sees an exception only after about 6 s of reconnect attempts, and if the board reappears in that window the library re-inits it and carries on.
   - A failed USB write resets the device, reopens it and sends the same packet again, up to four times (`GP\usb_connection.py`:254-277, reset at 248).
   - The spooler runs a job again and again until it returns `True` (218-255). Upstream's own test has an `infinite_marking_job` (`GPGIT\test\test_api.py`:25-33). A marking function that forgets `return True` engraves forever.
   - `with controller.marking():` sends and executes the half-built list when the body raises (406-412, 422-432).
   - `abort()` waits for a lock that the job thread holds while it waits for the board to accept the next packet (750-751, 1120-1126). Abort latency has no bound in the code.
   - `send()` has no lock, so two threads can read each other's replies (383-396). MeerK40t added one later (`MK\controller.py`:431-441).
   - `wait_for_input()` cannot work in 0.2.0 or at git HEAD: it uses three names that do not exist there (594-617). The pedal must be read by our own code through `read_port()` (1528-1529).
   - `mock=True` answers every read with random bytes (`GP\mock_connection.py`:100-113). A pedal poll on the mock sees random presses, so it is useless for safety tests.
   - Out-of-range moves are silently skipped (512-514, 520-522), so the next mark draws a line that is not in the artwork. A missing `.cor` file silently becomes a blank table (853-862). The settings JSON can overwrite any attribute (172-176).
3. **The pedal gate is a single-use permit.** Only the pedal monitor can make one, only from a debounced press and release seen at least 3 s after the preview began. SafeLink refuses every emission-capable command without a permit bound to the job hash. The process that talks to the network has no USB access, and the process with USB access cannot open an IP socket. Details in §2.
4. **The board can replay its memory without us.** BJJCZ boards have a hardware ReMark input: "When it is activated the control will mark the content in the cache." [vendor: JCZ LMCV4-FIBER-M manual, CON4 pin 8] If the B4's pedal jack is wired to it, a pedal press would re-engrave the last list with our software not even running. Confidence that the feature exists on this board family: high. Whether the B4 exposes it: unknown. Two consequences: test this first tomorrow (§8, T1), and on every exit overwrite board memory with a harmless list. EZCAD2 itself does that on stop and on quit. [code: `BLOBS` sequences `end` line 6707 and `quit` line 6951]
5. **Pedal bit and polarity are not known for the B4.** Best guess: bit 14 or 15 of word 1 of the `ReadPort` reply, resting high, pressed low. Evidence: MeerK40t defaults to bit 15, active low (`MK\device.py`:332-343, 385-404) [code]; EZCAD2's capture shows word 1 = `0xFFFA` at rest [code: `BLOBS`]; the board manual puts the two switch inputs on CON4 as IN14 and IN15, closed to ground [vendor]; forum users report 14 or 15 [forum]. Balor's own code assumes the opposite, bit 15 set means pressed (`BALOR\balor\sender.py`:377-384) [code]. So a pedal-learn step decides, and the logic must stay safe if it is wrong (§4).
6. **Never pause.** Several owners of BJJCZ machines report that Pause or a door input stopped the mirrors while the beam stayed on. [forum] Our only mid-job control is abort. `pause()` in galvoplotter sends `StopList` (770-772), the command LightBurn staff believe they use for pause.
7. **MO is the source's emission-enable line.** [vendor: Raycus, JPT] Close it on every exit path, and end every engraving list with an in-list MO-off so the board drops it even if the Pi has died. EZCAD2 opens and closes MO inside the list around every shape (`BALOR\Documentation\scratch 1.odt`, opcode `0x8021`) [code]; galvoplotter only uses the real-time command (449, 456, 434).
8. **Nothing resumes by itself.** After a lost USB link, power loss, restart or abort, the next emission needs a new preview and a new pedal press. This mirrors the manual-reset rule for Class IV products. [vendor: 21 CFR 1040.10(f)(10)] An interrupted job is marked for inspection and never re-queued automatically.
9. **Numbers to start with** [inferred]: 10 ms pedal sampling, 50 ms debounce, a valid press lasts 60 to 1500 ms and ends with a release, second press no sooner than 3 s after the preview started, preview disarms after 60 s, 2 s warning before emission, no engraving in the first 60 s after power-on (source warm-up [vendor: Raycus]).

**Next action:** before the Pi ever sends a marking list, run T0 and T1 of §8 (pedal learn, then the ReMark check with a jump-only list).

## 1. Hazard table

Test names: SIM = simulated controller, PBT = property-based, MC = model check, FI = fault injection (all §6), T*n* = hardware test (§8).

| # | Hazard | How it could happen | Control | Verify |
|---|---|---|---|---|
| H1 | Emission on USB connect or init | Init runs at a surprising moment (library auto-connect); init aborted half way; a marking list left in board memory; source powered before the board is ready | Connect only in state CONNECTING. First bytes after open are the safe-state sequence (§3). Init uses an allowlist: no `ExecuteList`, no mark, MO only 0. EZCAD2's init has the same shape and closes MO [code: `BLOBS` `init`, line 4]. Goggles before power-on, because the power-on instant is outside software | SIM: init log is a subset of the allowlist and contains `Fiber_SetMo(0)` and `WritePort(0)`. T2 |
| H2 | Emission during red-dot preview | A bug sends a mark opcode; hardware fault; 0 % power used as a preview | Preview lists may hold only jump, delay, speed, port and NOP opcodes. MO never opens outside ENGRAVING. Never preview by marking at low power: a JPT source still emits about 100 mW at 0 % [vendor]. Goggles stay on in preview: one owner's laser fired at full power while framing (hardware fault) [forum] | PBT on the preview compiler; SafeLink rejects every other opcode in PREVIEW. T3 |
| H3 | Pedal bounce, noise, static | Switch bounce; long unshielded cable; LightBurn warns that stray voltage or static on the start input can fire the laser [vendor] | Debounce 50 ms. A press counts only as released, then active 60-1500 ms, then released. More than 5 rejected glitches a minute is a fault that disarms | PBT with bounce and noise waveforms: no permit unless a clean press exists. T0 logs raw transitions |
| H4 | Stuck or shorted pedal | Object on the pedal, crushed cable, wrong polarity | A level never fires anything. Active for 10 s, or active at arming, is a stuck fault. EZCAD2's default start input is level-triggered, which is how a held input fires again [vendor] | SIM: constant-active input in every state gives zero permits. T0 with the pedal held at power-on |
| H5 | Press left over from before arming | Press during connect, or a latched input | The pedal must be seen released for 500 ms after entering JOB_READY and after every connect. Samples carry monotonic timestamps; a sample older than 200 ms is discarded. Never enable the board's input lock (`InputPort 0x0031`) | SIM and PBT |
| H6 | Wrong input bit or polarity | Config copied from another machine; sources disagree (§11) | Pedal-learn stores bit, level and board serial. No arming without it or with another serial. Inverted polarity reads as stuck (safe). A bit that never changes never fires (safe). Other bits must be stable during learn | SIM with inverted and wrong-bit configs. T0 |
| H7 | Job changes between preview and engrave | Backend replaces artwork; fetcher rewrites a file; race | The job is copied, compiled, verified and hashed before the preview. The permit carries the hash. SafeLink in ENGRAVING sends only the verified packets with that hash. Network events cannot alter an armed job; a withdrawal only disarms | MC; PBT: bytes sent in ENGRAVING equal bytes hashed before PREVIEW |
| H8 | Stale preview engraved minutes later | Operator walks away; process stalls; clock jumps | Preview timeout 60 s on the monotonic clock. A permit is usable only 2 to 3 s after the press. A tick gap over 0.5 s while armed disarms | Virtual-clock tests; `SIGSTOP` test |
| H9 | Wrong material settings for the part | Gold part loaded for a black job | Parameters come only from the local profile chosen by the job's color. The indicator shows the color and a blink code that reads through tinted goggles. Optional selector switch must match. Hard caps in the verifier | Unit tests; wrong-color drill in the rehearsal |
| H10 | Same job engraved twice | Library re-run or retry; crash after engraving but before reporting; double queue | No spooler, no retries. Journal entry with fsync before the first engrave byte. One attempt id engraves at most once. 5 s lockout after a job, and no automatic move to the next job. Vendors use a count limit for the same purpose [vendor: EZCAD2 §10.4.4; LightBurn *Stop At*] | FI: kill at every write index, restart, assert no second engrave |
| H11 | Hostile or buggy backend | Compromised Worker sends huge, malformed or out-of-area artwork, or parameter fields | The job schema has id, attempt, color and artwork only; any other field rejects the job. Artwork is parsed in a process with no USB and no network, with size and time limits, and only polylines reach the laser process. The verifier checks the final bytes: bounds, opcodes, parameters, duration. svgelements can open image paths named in an SVG (`REFS\svgelements-git\svgelements\svgelements.py`:8700-8707) [code], so `<image>` and `<use>` are rejected before it | Fuzz and PBT; a corpus with entity bombs, NaN, 10^6 nodes, huge coordinates |
| H12 | Host crash, restart, update or reboot mid-job | Bug, OOM, `apt upgrade`, power cut on the Pi | Assume the board finishes what is buffered (§3). In-list MO-off at the end of the list. An `ExecStopPost` helper and every startup run the safe-state sequence. The journal marks the job for inspection. No automatic updates of the laser service; the update script refuses unless the laser is disconnected | FI with `kill -9` against the simulator process; restart tests |
| H13 | USB unplug or laser power loss mid-job | Cable, emergency button, static reset; USB drops on BJJCZ boards are a common complaint [forum] | SafeLink never retries, reopens or re-sends. The fault latches. On re-attach: safe state, full init, disarmed. USB autosuspend off for this device | SIM detach at every index. T4, T7, T9 |
| H14 | Laser powered on with a job queued | Normal use | Attach leads to safe state, init, then JOB_READY with no motion and no red dot. Pedal must be seen released. No permit in the first 60 s. One owner's laser fired the moment it was switched on; a start input was the suspected cause [forum] | SIM attach with pedal held. T2 with a job queued |
| H15 | Someone enters the room | Family, visitor | Not software: lock, sign, a lamp on the laser's switched outlet. Software adds a 2 s warning and, optionally, a door switch that aborts | Drill |
| H16 | Reflections from bare aluminum | The mark exposes bright metal; the curved R6.5 edges and a shiny bed fan the beam out | Rated goggles for everyone from power-on. The verifier's keep-in rectangle holds the beam on the flat face. Matte, dark jig and bed. Optional jig switch so an empty jig cannot be engraved | Verifier bound tests; ruler check of the outline in T3 |
| H17 | Fumes | Ablated oxide, dye and seal become fine dust | Not software: duct and fan running first. Optional airflow switch as an arming condition | Checklist |
| H18 | Stationary beam, fire | Pause bug; list starving mid-line; runaway list | No pause. No dwell opcode. Speed floor. Each packet ends with the laser off. Abort if the job runs 1.5 times its estimate plus 5 s. Never unattended | Verifier PBT; SIM |
| H19 | Stale list replayed from board memory | ReMark input; one owner's laser repeated its last job after the software was closed [forum] | Harmless-list overwrite on every exit. Pedal not wired to ReMark | T1, T10 |
| H20 | Remote administration | Anyone with root over SSH can send any USB command | Laser unpowered when unattended. SSH by key only, LAN only | Owner's procedure |

## 2. Design rules as testable requirements

**States.** One explicit state machine; every other module only reports events to it.

| State | Red dot | MO | Leaves when |
|---|---|---|---|
| NO_LASER | n/a | n/a | USB attach |
| CONNECTING | off | 0 | safe state and init done, to IDLE or JOB_READY; any error, to FAULT |
| IDLE | off | 0 | a job is validated, compiled and hashed, to JOB_READY |
| JOB_READY | off | 0 | clean press, to PREVIEW; job withdrawn, to IDLE |
| PREVIEW | on | 0 | clean press after 3 s and one full outline, to WARN; hold 2 s, 60 s timeout or withdrawal, to JOB_READY |
| WARN | off | 0 | 2 s with no press, to ENGRAVING; any press, to JOB_READY |
| ENGRAVING | off | 1 | list finished, to DONE; any press, to ABORTED; watchdog or link error, to FAULT |
| DONE, ABORTED | off | 0 | exit sequence done and 5 s passed, to IDLE. An aborted job is blocked for inspection |
| FAULT | off | 0 if the link lives | laser power cycle (detach, then attach) |

Detach from any state goes to NO_LASER, and from an armed state the job is journaled first.

**Transport (SafeLink, the only code that touches USB)**

- R1. One object in one thread owns the device. A command write and its reply read happen under one lock. *Test:* only `safelink` imports `usb`; two concurrent callers never interleave in the SIM log.
- R2. No implicit connect, no retry, no re-send, no device reset. Any USB error raises, latches FAULT and stops all sending. *Test:* SIM fails write N; the log holds exactly N-1 writes.
- R3. Each mode has an opcode allowlist (table below). `ExecuteList` outside ENGRAVING needs every packet loaded since the last `ResetList` to be free of mark opcodes. *Test:* table-driven over all known opcodes plus random ones, for each mode.
- R4. ENGRAVING starts only by consuming a permit: unused, between 2 and 3 s old, hash equal to the compiled job. So SafeLink itself enforces the warning delay. Only the pre-verified packets are sent. Only the pedal monitor can construct a permit, from a press event of R12; the fetcher is another process and cannot reach it. *Test:* PBT; import-graph test.
- R5. The exit sequence of §3 runs on every way out: done, abort, exception, SIGTERM, process start, and in a separate `ExecStopPost` helper. *Test:* every SIM scenario with a live link ends with that command suffix.
- R6. Connect only to the board whose serial number is stored locally. MeerK40t has this option (`MK\controller.py`:881-896). [code] *Test:* SIM with another serial.
- R7. Init completes or the state is FAULT. The `.cor` file must match its stored SHA-256 before init. *Test:* SIM error inside the 4,225 correction lines.

| Mode | Real-time commands | List opcodes |
|---|---|---|
| SAFE (default, exit sequence) | status and port reads, `StopExecute`, `ResetList`, `Fiber_SetMo(0)`, `WritePort(0)`, `SetEndOfList`, `ExecuteList` | `0x8051` ready, `0x8002` NOP |
| INIT | SAFE plus the init set EZCAD2 uses (§10) | none |
| PREVIEW | SAFE plus `WritePort(0x0100)`, `GotoXY` | SAFE plus `0x8001` jump, `0x8004` delay, `0x8006` jump speed, `0x800D` jump delay, `0x8011` port |
| ENGRAVING (permit) | SAFE plus `Fiber_SetMo(1)`, `WritePort(0x0001)` | PREVIEW plus `0x8005` mark, `0x800C` mark speed, `0x8007`, `0x8008`, `0x800F` delays, `0x8012` power, `0x801B` Q-switch period, `0x8021` MO |
| Never, in any mode | `LaserSignalOn 0x000F`, `StopList 0x0020`, `RestartList 0x0013` | `0x8003` laser-on point, `0x8022` wait for input, `0x801C`, fly and weld opcodes |

**Compiler and verifier**

- R8. Verify the bytes, not the intent. Decode every 12-byte record of the compiled job: all coordinates inside the keep-in rectangle (reject, never clip or skip); power, frequency, speed and delays equal to the local profile and under hard caps; the last real list command is `listFiberOpenMO(0)`; each packet's last motion is a jump; estimated time under the cap. *Test:* PBT over random and adversarial input.
- R9. No laser parameter crosses the network. Profile files are owned by root and not writable by either service. *Test:* schema tests; permission test.
- R10. Artwork is parsed in a sandboxed process (no USB, no network, CPU and memory limits). Element allowlist; at most 1 MB and 200,000 vertices; finite numbers only. *Test:* adversarial corpus.

**Pedal**

- R11. No arming without a pedal-learn record for this board serial.
- R12. A press event is: released at least 500 ms, then active 60 to 1500 ms, then released at least 60 ms. It fires on the release.
- R13. Active for 2 s or more in PREVIEW is the cancel gesture. Active for 10 s, or active at arming, is a stuck fault.
- R14. A failed or late poll means the pedal state is unknown and disarms. It is never read as pressed or released.
- R15. In WARN and ENGRAVING any debounced press edge cancels or aborts; it need not be a clean press. *Test for R11-R15:* PBT on the debouncer; SIM.

**State machine**

- R16. The only path to emission is JOB_READY, press, PREVIEW, press, WARN, ENGRAVING, as in the table. *Test:* MC over all event orders.
- R17. No network event causes a transition into PREVIEW, WARN or ENGRAVING. A withdrawal in PREVIEW or WARN disarms; in ENGRAVING it is logged and ignored. *Test:* MC.
- R18. All timers use the monotonic clock.
- R19. FAULT clears only when the laser is power-cycled. Nothing resumes.
- R20. No permit in the first 60 s after attach.
- R21. One job per arming. The next job starts from JOB_READY with its own preview. With a jig switch fitted, the switch must open and close in between.

**Persistence and isolation**

- R22. The journal records PERMIT_CONSUMED with fsync before the first engrave byte. At startup an attempt without a DONE record becomes NEEDS_INSPECTION and is blocked. *Test:* FI.
- R23. The fetcher service has no access to the USB device or GPIO. The laser service cannot create an IP socket. They share two spool folders and nothing else. *Test:* inside each unit's sandbox, opening the device node or a socket must fail.
- R24. Neither service listens on any port. *Test:* `ss -ltn` shows sshd only.
- R25. The indicator has a distinct pattern for JOB_READY (with color code), PREVIEW, WARN, ENGRAVING, DONE and FAULT, each readable without color.

Sketch for R23 [inferred; check each line on the Pi]:

```ini
# engraver-laser.service
User=engraver-laser
RestrictAddressFamilies=AF_UNIX AF_NETLINK
IPAddressDeny=any
DevicePolicy=closed
DeviceAllow=char-usb_device rw
DeviceAllow=/dev/gpiochip0 rw
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/engraver
ExecStopPost=/usr/local/bin/engraver-safe-state
```

`PrivateNetwork=yes` would be stricter, but libusb learns about newly attached devices from kernel events that may not reach a private network namespace. Test before using it. The udev rule gives the device node to `engraver-laser` only (mode 0600), and `engraver-fetch` runs with `PrivateDevices=yes`.

## 3. The controller after an abort or a lost host

**Known**

- The board executes lists from its own memory; the host only feeds 3,072-byte packets and polls. Balor's write-up describes a large RAM chip for buffering and says polling is optional. [code: `BALOR\readme.html`, protocol section] The ReMark feature confirms the list stays in the board. [vendor]
- EZCAD2 ending a preview sends `StopExecute`, `WritePort`, `ResetList`, `GotoXY`, one packet with a single jump and NOPs, `SetEndOfList`, `ExecuteList`. In that capture the board's reply to `StopExecute` already shows not busy. [code: `BLOBS` `end`, line 6707]
- EZCAD2 after a mark job sends `WritePort(0)` and `Fiber_SetMo(0)`. On quit it loads and runs the same harmless list, then `WritePort(0)`, `Fiber_SetMo(0)`. [code: `BLOBS` `mark_suffix` line 7321, `quit` line 6951]
- galvoplotter's `abort()` follows the same pattern: `StopExecute`, MO off, `ResetList`, a NOP-only packet executed, MO off, port bit 0 off (`GP\controller.py`:750-768). It leaves the red-dot bit as it was. Balor does the same (`BALOR\balor\sender.py`:327-343). [code]
- At the source, emission needs pin 18 (emission enable, the board's MO) and pin 19 (modulation) both high; low or disconnected means off. [vendor: Raycus RFL-P70QA guide, table 3] Which source this B4 has is not confirmed.

**Not known (assume the worse case)**

- Whether `StopExecute` cuts the beam in the middle of a vector or at its end. One owner saw LightBurn's door input let the vector finish, and the vendor reproduced it. [forum]
- Whether anything stops a buffered list when the host disappears. No watchdog command exists in any source I read. [code] Assume the board finishes the list and leaves MO as last set.
- How deep the buffer is, and what the board does if the list starves in the middle of a polyline.
- The state of the outputs between power-on and init. The Raycus manual wants the control system on before the laser, and the board manual warns of uncontrolled behaviour otherwise. [vendor] In the B4 both power up together.

**Exit sequence, on every exit path** (best effort; continue on errors; then latch the state)

1. Stop feeding: set the transmitter's stop flag.
2. `StopExecute` (0x001F).
3. `Fiber_SetMo(0)` (0x0033).
4. `WritePort(0x0000)`: marking bit and red dot off.
5. `ResetList` (0x0012).
6. Send one packet of `listReadyMark` plus NOPs, then `SetEndOfList(0)` and `ExecuteList`. Board memory now holds nothing that can mark.
7. `Fiber_SetMo(0)` and `WritePort(0)` again.
8. Poll status until not busy, at most 250 ms. Log the `Fiber_GetStMO_AP` reply.
9. Write the journal with fsync, then set the indicator.

If the link is dead none of this can be sent. Then the indicator shows FAULT and the owner presses the emergency button. That is the honest limit of this sequence.

## 4. Timeouts, interlock logic and the pedal gesture

| Timer | Value | Why |
|---|---|---|
| Pedal sample period | 10 ms (fault above 25 ms) | EZCAD2 polls `ReadPort` about 150 times between preview packets [code: `BLOBS` `start`, line 4335] |
| Debounce | 50 ms (5 equal samples) | Longer than switch bounce, shorter than a foot can notice [inferred] |
| Valid press | 60 to 1500 ms, fires on release | A stuck pedal, a dropped object or a shorted cable never produces a release. LightBurn offers the same idea as an option [vendor: *Require Full Pulse to Start*] |
| Released before arming | 500 ms | Kills leftover presses and inverted polarity |
| Preview to second press | at least 3 s and one full outline | Ten times a double-tap, and long enough to actually look [inferred] |
| Preview timeout | 60 s (configurable 30 to 120) | Aligning takes seconds. Re-arming costs one harmless press |
| Warning before emission | 2 s, light and buzzer | Class IV products must signal before emission, early enough to act [vendor: 21 CFR 1040.10(f)(5)]. A press here cancels |
| Warm-up after power-on | 60 s | Raycus: wait at least a minute after power-on [vendor] |
| Permit window | usable 2 to 3 s after the press | A permit cannot be saved up, and the warning cannot be skipped |
| Job watchdog | 1.5 × estimate + 5 s | Runaway or hung list |
| Post-job lockout | 5 s | No bounce into a second job |
| Tick-gap limit while armed | 0.5 s | A stalled process must not wake up armed |

**What the owner does and sees.** (1) Light on, with the color code: a job waits. (2) Power the laser, goggles on, fan on, part in the jig. Nothing moves. (3) Short press: the red outline runs. (4) Check it sits on the part. Short press again, at least 3 s later. (5) Two seconds of fast flashing and beeping. (6) Engraving, with its own light pattern. (7) Done pattern. Remove the part.

**Cancel with only a pedal.** Starting needs one precise gesture; stopping accepts anything. (a) Do nothing: the preview times out. (b) Hold the pedal 2 s in PREVIEW: disarm at once. (c) Any press during the 2 s warning: cancel. (d) Any press while engraving: software abort. (e) Always: the emergency button. A hold-to-run pedal was considered and rejected: release would have to trigger a software abort, which is not a real dead-man control, and pausing is unreliable on these boards. [inferred]

**Pedal-learn** (local command, no list loaded, MO never opened): record the `ReadPort` word for 3 s released, 3 s held, 3 s released. Exactly one bit may differ, and it must be stable in each phase. Store bit, resting level and board serial.

**Optional extras, best value first** [inferred]

1. A lamp or laser-on sign plugged into the laser's switched outlet. It needs no software.
2. A buzzer and a bright light on the Pi for the warning and the emission state.
3. A hand button for the preview, keeping the pedal for the engrave. Two different controls are far harder to trigger by accident than two presses of one pedal.
4. A jig switch on a Pi input: no arming with an empty jig, abort if it opens, must cycle between jobs. Software reads it, so it is a convenience and not an interlock.
5. A two-position GOLD/BLACK selector that must match the job.
6. A lockable outlet or key switch in the laser's mains supply. This is the real access control.
7. A door switch. Read in software it gives an abort and a buzzer; wired into the laser's supply it is a real interlock.
8. ComMarker's enclosure. It is the only item that removes the open beam.

If the pedal turns out to act in hardware (T1) or to be noisy, move it from the laser's jack to a Pi input with a pull-up and leave the laser's jack empty.

## 5. How vendors do pedal start and framing, and what has gone wrong

**EZCAD2** [vendor: Ezcad2.14.9 manual]

- Light (F1) traces the frame with no laser output; Mark (F2) marks (§10.3).
- *Start Mark IO*: when idle, the software starts marking on a high level at the chosen input. Level mode is the default; *Pulse Mode* is a checkbox (§10.4.3, §8.3).
- A stop input ends the job with an error message (§10.4.3). A total count can block further marks (§10.4.4).
- On the wire, the preview is jump-only packets with the red dot set by `WritePort(0x0100)`, and the host polls `ReadPort` and status continuously. [code: `BLOBS` `start` and `run`] So the pedal is read by host polling, as we plan to do.

**LightBurn** [vendor: docs.lightburnsoftware.com]

- *Start Marking*, *Stop Marking* and *Door Protect* are input ports with a High or Low trigger; boards differ in which level is active.
- Its docs warn that some controllers do not protect the start input from stray voltage and static, and say to disable the port when no pedal is fitted.
- *Require Full Pulse to Start* needs press and release. *Require Framing Before Start* opens the framing window first; a forum user describes the first pedal press framing and the second marking. *Stop At* makes the software ignore the external trigger once the count is reached.

**MeerK40t** [code]: a thread polls the pedal bit every 0.5 s. The modes are ignore (default), pause toggle, pause while pressed, and stop (`MK\driver.py`:887-1019, `MK\device.py`:357-384). The pedal starts a job only through a wait-for-input step, which needs more than 3 matching reads taken back to back with no delay, so only a few milliseconds of debounce (`MK\driver.py`:352-377). Its live preview follows artwork edits on purpose (`MK\livelightjob.py`:1-8), the opposite of what we need.

**ComMarker**: the B4 manual tells the user to keep the emergency button released for the driver install, which suggests the button cuts power to the board. [vendor + inferred] A ComMarker support page mentions an input called IN2 and a single-key preview-and-mark option. I could not open the page (HTTP 403) and do not know which software it means.

**Incidents and near misses** [forum, all on forum.lightburnsoftware.com]

| When, thread | Machine | What happened | Lesson |
|---|---|---|---|
| 2022-07, t/72141 | Fiber galvo | Frame traced once and then engraved continuously. *Start Marking* was set to an input with nothing valid on it. Fixed by setting it to None | A level on a start input must never be enough (H3, H4, H6) |
| 2022-08, t/72990 | 50 W Raycus galvo | Fired immediately when powered on; afterwards each Frame click framed and then engraved | A start condition that is already true at power-on (H14) |
| 2023-02, t/91275 | JPT 60 W, pedal on port 15 | After the software was closed, the laser repeated the last job. Only the key switch stopped it. Cause never found | Board memory replays without a host (H19). A physical switch was the only stop |
| 2024-09, t/150904 | 20 W Raycus, another board brand | Fired at cutting power during framing and stayed on after the job. Staff judged a hardware fault | Goggles during preview too (H2) |
| 2025-08, t/178336 | Cloudray GM100 with enclosure | With the door open the laser finished the current vector first. The vendor reproduced it | Interlocks read by software are slow and unproven (§3) |
| 2025-09, t/180579 | Cloudray | Door input and Pause stopped the mirrors; the beam stayed on. Unresolved | Never pause (H18) |
| 2026-03, t/188757 | 50 W, BJJCZ card | Pause stopped the mirrors; the beam stayed on at 95 % and burned brass. Not reproducible in 20 tries. Staff: turning the beam off is the controller's job | Stopped mirrors do not mean the beam is off |

One search found no published medical case report specific to desktop fiber markers; reports exist for other 1064 nm lasers. OSHA notes that many laser eye accidents happen during alignment, and that eyewear was often available but not worn. [vendor: OSHA Technical Manual, section III chapter 6]

## 6. Testing safety properties without hardware

1. **Simulated controller (SimLMC).** A deterministic stand-in for the USB device with a virtual clock. It records every command and packet and models list memory, the execute, ready and busy bits (0x20 and 0x04, as in the captures), MO, the port word, the pedal input as a scripted waveform, and the ReMark input. It reports an emission whenever a mark or dwell opcode executes, and flags MO left on. It replaces galvoplotter's mock, which returns random bytes. Run it in a separate process as well, so a real `kill -9` of the service can be tested.
2. **Conformance with EZCAD2.** Assert that our init, stop and quit sequences contain the commands EZCAD2 sends in `BLOBS` (§10).
3. **Explicit state machine.** Write it as a pure function `step(state, event) -> (state, actions)`. A breadth-first search over every event order (clean press, hold, any edge, each timer, attach, detach, USB error, job arrived, job withdrawn, SIGTERM, list done) checks in every reachable state: emission-capable actions only in ENGRAVING; ENGRAVING only after PREVIEW, a permit and WARN; no network event on the path into them; every way out of ENGRAVING emits the exit sequence. The space is tiny, so the search is exhaustive, and it runs on the production function.
4. **Property-based tests** (Hypothesis, including its stateful mode). Random event traces against the real state machine, SafeLink and SimLMC. Properties: R3, R4, R5, R16, R17, R22. Debouncer: no press event from any waveform without a clean press, and none without a prior 500 ms release. Verifier: any input is either rejected or yields bytes that pass R8.
5. **Fault injection.** For every write index in a full preview-and-engrave session inject an exception, a timeout, a detach, and a process kill followed by a restart on the same journal. Assert: no mark opcode after the fault, no second engrave, the safe-state sequence first after restart, the job marked for inspection.
6. **Architecture tests.** Import graph (the network package imports neither `usb` nor the permit). systemd sandbox checks (R23, R24). File permissions (R9).
7. **Mutation testing** on the state machine, debouncer and verifier, to prove the tests notice a removed check.

## 7. What software cannot make safe (for the owner)

1. **The beam is open.** This is a Class IV laser at 1064 nm, invisible, with no housing. [vendor: ComMarker, Raycus, JPT] No program changes that. Only an enclosure does.
2. **Goggles.** Everyone in the garage wears goggles rated for 1064 nm from power-on to power-off, including during the red-dot preview. Rough estimate: OD 4 is the minimum for 20 W, and OD 6 or more gives margin; JPT recommends OD 4+ for its sources. [inferred + vendor] Buy a pair with a printed rating. Do not trust an unmarked pair.
3. **Reflections reach across the garage.** OSHA's table for a 100 W laser at this wavelength gives 0.8 m for diffuse reflections and 6.3 m behind a lens. [vendor] Scaled to 20 W and this long lens, a mirror-like reflection can stay above the eye limit for roughly 10 to 16 m, and a matte one for about 0.4 m. [inferred, order of magnitude: distance ≈ (focal length / beam diameter) × √(4P / (π × limit)), with a limit of about 5 mW/cm², a focal length near 160 mm and a 7 to 10 mm beam at the lens; the 200 mm lens reaches further] Cover the garage door window, and keep shiny things out of the field.
4. **Who can walk in.** A lock, a sign and a lamp. Software cannot see a person.
5. **Power is the only real off.** If the laser has power, a fault in the board, the source, the pedal wiring or our code can fire it. So can root access to the Pi. Keep it unplugged or locked off when nobody is at it.
6. **The emergency button, not the pedal, is the stop.** Our abort is a request to the board. Its latency and reliability are unknown until T6.
7. **Stopped mirrors do not mean the beam is off.** Never reach in because the motion stopped.
8. **Fumes.** Goggles do nothing for dust. The duct and fan are the control, and the software cannot tell whether they run unless a switch is added.
9. **Fire.** A stationary beam burns. Never leave it running, and keep solvents and fuel away.
10. **Wrong part or wrong place.** The preview shows where the mark will go. Only the owner can see what is in the jig.

## 8. First hardware session, safest first

Goggles on before power-on. A witness target (black card or anodized scrap) under the lens for every step. Door shut, fan on.

- T0. Pedal-learn. Also hold the pedal during power-on and confirm nothing moves.
- T1. ReMark check. Run a jump-only red-dot list from the Pi, stop the service completely, then press the pedal. If the red outline replays, the pedal acts in hardware: stop, and move the pedal to the Pi.
- T2. Connect, init, exit sequence, disconnect, twenty times, with a job queued. The witness target must stay clean.
- T3. Five minutes of preview. Clean target. Measure the outline against the part with a ruler.
- T4. Pull the USB cable during the preview. Note what the red dot does.
- T5. First mark: a 5 mm square at the lowest useful power on scrap.
- T6. Abort in the middle of one long, slow line. Measure how far the line ran after the abort; that is the stop latency. Check that the beam did not dwell.
- T7. Pull the USB cable in the middle of a mark. Does the board finish the list?
- T8. `kill -9` the service in the middle of a mark, then let it restart. Nothing may resume.
- T9. Emergency button mid-mark, then release it. Nothing may happen until a new preview and press.
- T10. After a normal mark and exit, stop the service and press the pedal. Nothing may happen.
- Also try, with care: whether `DisableLaser` blocks a mark list until `EnableLaser`, and whether the `Fiber_GetStMO_AP` reply changes with MO. Either would give one more barrier or a read-back.

## 9. Standards in brief

- **US product rule.** A Class IV laser product must have a protective housing with interlocks on removable parts, a remote interlock connector, a key-operated master control, an emission indicator that signals before emission, a beam attenuator, controls that can be used without exposure, and a manual reset after an interlock trip or a power loss longer than 5 s. [vendor: 21 CFR 1040.10(f)] IEC 60825-1 edition 3 lists the same items in clause 6 (6.3 to 6.8); I read only its table of contents.
- **User rules.** OSHA's summary of ANSI Z136.1 for Class IV: a controlled area with entry controls and a clearly marked panic button, warning signs and an activation warning, a master switch, a beam stop, eyewear for everyone inside, training and written procedures, and ventilation that keeps fumes under the exposure limits. [vendor: OSHA Technical Manual]
- **What the B4 manual shows.** A Class statement (the numeral did not survive text extraction; the project notes record ComMarker's product page as saying IV), supplied goggles, an emergency button, and warnings not to leave it unattended and to inform bystanders. It does not mention a key switch, a remote interlock or an emission indicator. [vendor] It tells the user to take the plastic lens cover off before engraving to avoid burn damage, so the cover is not a beam stop. [vendor + inferred]
- **What the station adds.** The 2 s warning stands in for the emission indicator, R19 for the manual reset, a lockable supply for the key control. None of this makes the product compliant; it only copies the intent.

## 10. Evidence tables

**What EZCAD2 sends** [code: `BLOBS`; status polls omitted]. To reproduce: parse the file with `ast.literal_eval` (no execution) and decode each 12-byte write as six little-endian 16-bit words.

| Sequence (line) | Commands in order |
|---|---|
| `init` (4) | `GetSerialNo`, `GetVersion`, `Fiber_GetStMO_AP`, reset `0x0003`, `WriteCorTable`, 4,225 × `WriteCorLine`, `EnableLaser`, control, laser, delay and timing modes, `SetStandby`, first-pulse and PWM settings, `Fiber_SetMo(0)`, `SetFpkParam2`, `SetFlyRes`, `WritePort(0)`, `EnableZ`, `WriteAnalogPort1(0x7FF)`, `EnableZ` |
| `start` preview (4335) | `WritePort(0x0100)`, `ResetList`, `GotoXY` center, packets of `0x8001` jumps (the first also sets speeds and delays), `SetEndOfList`, `ExecuteList`; about 150 `ReadPort` polls between packets |
| `end` preview (6707) | `StopExecute`, `WritePort(0x0100)`, `ResetList`, `GotoXY`, one-jump packet, `SetEndOfList`, `ExecuteList`, `SetControlMode(1)` |
| `mark_prefix` (7307) | `Fiber_GetStMO_AP`, `ResetList`, `GotoXY` center |
| `mark_suffix` (7321) | `WritePort(0)`, `Fiber_SetMo(0)`, `GetMarkTime`, `WriteAnalogPort1(0x7FF)` |
| `quit` (6951) | `ResetList`, `GotoXY` center, one-jump packet, `SetEndOfList`, `ExecuteList`, `SetControlMode(1)`, `WritePort(0)`, `Fiber_SetMo(0)` |

Replies in the same capture: `ReadPort` word 1 is `0xFFFA` throughout; the status word is `0x0220` idle and `0x0204` or `0x0224` while a list runs; `Fiber_GetStMO_AP` word 1 is `0x0241`.

**Laser source and board pins** [vendor]

| Pin | Board (JCZ CON2) | Raycus RFL-P70QA V2.1 | JPT YDFLP M7 |
|---|---|---|---|
| 1-8 | power | power 0-255 | power 0-255 |
| 18 | MO | emission enable; low or open disables | MO on/off |
| 19 | AP | emission modulation; low or open is off | PA, emission on/off; must follow MO by 8-35 ms and drop before MO or with it |
| 22 | red pointer | guide laser on/off | red beam; when high, MO and PA are shut off inside the source |
| 23 | EMSTOP | reserved | emergency stop input, optional, off by default |

Board inputs on CON4: pin 1 is IN14, pin 2 is IN15, pin 8 is ReMark; each is a switch to ground. [vendor: JCZ LMCV4-FIBER-M manual]

## 11. Where sources disagree, and what stays open

- **Pedal polarity.** Balor treats bit 15 set as pressed; MeerK40t defaults to active low; EZCAD2's capture rests at `0xFFFA`. The bit is 14 or 15. T0 settles it.
- **MO handling.** EZCAD2 toggles MO inside the list per shape; galvoplotter and MeerK40t set it once by real-time command. Both end with MO off. An in-list MO-off at the end of our list is untested together with the real-time style.
- **Init.** galvoplotter sends its reset as `0x0040` (`GP\consts.py`:80) and no `WritePort(0)`; EZCAD2's capture sends `0x0003` and `WritePort(0)`. Balor gives `0x0040` another meaning (`BALOR\balor\sender.py`:96). [code]
- **Whose fault.** Cloudray attributed the slow door stop to LightBurn. LightBurn staff attributed the beam staying on after Pause to the controller. Neither is settled.
- **Open:** the B4's source model, and whether its red dot uses the source's guide-laser pin; what the emergency button cuts; whether the B4 has a key switch or an emission lamp; buffer depth and starvation behaviour; whether a USB reset disturbs a running list; what output bit 0 does; what the dust from these dyed, sealed parts contains (ask the anodizer); the real rating of the supplied goggles.

## Sources

- JCZ LMCV4-FIBER-M board manual (2015): https://cdn.shopify.com/s/files/1/2222/7859/files/LMCV4-FIBER-M_1.pdf · older LMCFIBER2014-V4: https://cdn.shopify.com/s/files/1/0514/1099/3312/files/Manual_LMCV4-FIBER.pdf
- Ezcad2.14.9 User's Manual: https://cdn.shopify.com/s/files/1/0514/1099/3312/files/Manual_EZCAD2.pdf
- Raycus RFL-P70QA guide V2.1 (same pulsed family; pin table, start-up order): https://cdn.shopify.com/s/files/1/0651/8158/1563/files/RFL-P70QA.pdf · RFL-P20QS: https://www.manualslib.com/manual/2457910/Raycus-Rfl-P20qs.html
- JPT YDFLP M7 manual: https://cdn.shopify.com/s/files/1/2222/7859/files/YDFLP-60W80W100W120W-M7-M-R_User_Manual_V1.0EN_2021.pdf
- ComMarker B4 manual: https://orders.commarker.com/wp-content/uploads/2024/05/B4-ComMarker-Users-Manual.pdf
- LightBurn docs: https://docs.lightburnsoftware.com/2.1/Reference/DeviceSettings/GalvoPorts/ · https://docs.lightburnsoftware.com/1.7/Reference/DeviceSettings/GalvoPorts/ · https://docs.lightburnsoftware.com/galvo/ConfigureGalvoSettings.html · https://docs.lightburnsoftware.com/2.1/Reference/GalvoFraming/ · https://docs.lightburnsoftware.com/2.1/Reference/DeviceSettings/GalvoBasicSettings/
- 21 CFR 1040.10: https://www.law.cornell.edu/cfr/text/21/1040.10 · OSHA Technical Manual, section III chapter 6: https://www.osha.gov/otm/section-3-health-hazards/chapter-6 · IEC 60825-1 edition 3 contents: https://www.vde-verlag.de/iec-normen/preview-pdf/info_iec60825-1{ed3.0}b.pdf
- Forum threads: https://forum.lightburnsoftware.com/t/fiber-laser-when-framing-it-starts-the-engraving-and-runs-continuous/72141 · https://forum.lightburnsoftware.com/t/i-need-some-help-my-laser-fires-when-the-frame-button-is-clicked/72990 · https://forum.lightburnsoftware.com/t/laser-fired-by-itself/91275 · https://forum.lightburnsoftware.com/t/galvo-burning-after-cut-ends/150904 · https://forum.lightburnsoftware.com/t/cloudray-enclosure-interlock-unsafe/178336 · https://forum.lightburnsoftware.com/t/door-protection-and-pause-only-stops-galvo-movement-and-not-laser/180579 · https://forum.lightburnsoftware.com/t/galvo-fiber-laser-safety-issue/188757 · https://forum.lightburnsoftware.com/t/galvo-foot-pedal-enabling/71734 · https://forum.lightburnsoftware.com/t/adding-a-foot-pedal-trigger/192425 · https://forum.lightburnsoftware.com/t/lightburn-galvo-latest-version-laser-random-disconnects/111196
- MeerK40t pull request 1969 (slow emergency stop on galvo, 2023): https://github.com/meerk40t/meerk40t/pull/1969

## Independent verification

Checked 2026-11-15 by a second agent whose job was to refute this report. I re-derived each claim instead of re-reading the quotes. I read `GP\controller.py`, `usb_connection.py`, `mock_connection.py` and `consts.py` in full, and the cited parts of `MK` and `BALOR` with the code around them. I decoded every sequence in `BLOBS` again with my own script (`ast.literal_eval`, nothing executed). I fetched the six PDFs this report cites again, found them byte-identical to the copies its author saved, and converted them with `pdftotext`. I also read the 2020 revision of the board manual, the MAX source leaflet, the IEC contents page and ComMarker's product diagram, and recomputed the OSHA table. **Nothing was tested on the machine.**

Limits: the shared web-search allowance was used up before my first search, so I found no new pages by searching. Every web check is a page cited by this report or by reports 03 and 04. "Via fetch" means I saw the page through the fetch tool's summary. "Raw" means the forum thread's raw text.

Result: 18 claims confirmed, 2 confirmed in part (C5, C20), none refuted. Several confirmed claims still need a correction, given in the last column.

"Board manual 2020" below is the later revision of the same LMCV4-FIBER-M manual: https://cptest.aplazer.com/hubfs/LMC2015-LMCV4-FIBER-M+card+instructions+2020.05.21.pdf

| Claim | Verdict | What I saw | Correction or caveat |
|---|---|---|---|
| C1 ReMark input | confirmed | `[vendor]` Board manual 2015, §1.2: "Remark function: this function is used to remark what ever is in the memory of the board"; §2.1.4, pin 8: "just connect a switch between this pin and GND. When it is activated the control will mark the content in the cache." Same words in the 2014 manual. Board manual 2020 is clearer: ReMark is for unchanged content at high speed, and content that changes or is "too large to be saved in the board" must use "the general input signal" instead. `[forum]` 91275 (raw): the job repeated after LightBurn was closed. | "No host command" is the plain reading of all three manuals, but none says it in those words, and nobody has shown it on a B4. The 2020 manual adds that the cache has a size limit. T1 cannot detect ReMark as written: see missed item 2. |
| C2 EZCAD2 stop, quit; `abort()` | confirmed | `[code]` My decode. `end`: `StopExecute`, `WritePort(0x0100)`, `ResetList`, `GotoXY`, one packet (`0x8051`, jump speed, jump delay, one jump to centre, 252 NOPs), `SetEndOfList`, `ExecuteList`, `SetControlMode(1)`. `mark_suffix`: `WritePort(0)`, `Fiber_SetMo(0)`, `GetMarkTime`, `WriteAnalogPort1`. `quit`: `ResetList`, `GotoXY`, the same packet, `SetEndOfList`, `ExecuteList`, `SetControlMode(1)`, `WritePort(0)`, `Fiber_SetMo(0)`. GP 750-768 and BALOR `sender.py` 327-343 read. | EZCAD2 does not overwrite the list after a mark job: `mark_suffix` has no `ResetList`, so the job stays in board memory until the next job or quit. Its preview stop leaves the red dot on. galvoplotter's `abort()` differs in two details: its dummy packet is NOPs only, and it skips `ExecuteList` when a list was running (760-761). The §3 exit sequence leaves out the `SetControlMode(1)` that EZCAD2 sends after the last packet; nobody knows what it does. |
| C3 preview is jump-only | confirmed | `[code]` `start`: `WritePort(0x0100)`, `ResetList`, `GotoXY`, three packets holding 761 × `0x8001` plus one each of `0x8051`, `0x8006`, `0x800C`, `0x8007`, `0x8008`, `0x800F`, `0x800D`. `run`: one packet of 256 jumps. `Fiber_SetMo` appears three times in the whole file, always with 0. `scratch 1.odt` read. GP 475-503, 535-571 read. | galvoplotter's lighting mode is a habit, not a guard: `mark()` and `dwell()` work inside `with c.lighting():` and put mark opcodes in the list (509-515, 573-580). MO stays closed, but only our own verifier would stop it. |
| C4 pedal bit and polarity | confirmed | `[code]` MK `device.py` 332-343 (bit 15), 385-404 (active low), `driver.py` 917 (reply word 1). All 834 `ReadPort` replies in `BLOBS` have word 1 = `0xFFFA`. BALOR `sender.py` 379 with 986-987. `[vendor]` Board manuals, CON4. EZCAD2 manual §10.4.3: "the software will start mark", so EZCAD2 polls too. `[forum]` 71734 via fetch (port 14), 192425 raw. | The §10 pin list is wrong for IN15. The 2015 manual prints pin 2 for GIN15 and also for OUT4, OUT5 ("2 10"). Board manual 2020 gives GIN15 = pin 9 and OUT4, OUT5 = pins 2 and 10, and a forum user says the same: "pin 9 to ground will report as I/O port 15" (192425). Pin 2 is a TTL output, and both manuals warn that grounding one can damage the board. Also: Balor's bit-15 test has no caller in its repo, so it was probably never run. Report 04 argues for the opposite resting level from LightBurn screenshots; this capture is the only wire-level evidence. T0 decides. |
| C5 implicit connect, masked errors, re-send | partly | `[code]` GP 337-396, 676-714 and `GP\usb_connection.py` 36, 237-297, read line by line. | Each half is true, but in different failures. Device gone (unplug, emergency button): `close()` drops the handle, `open()` returns -1 without raising, the recursive `write()` hits `KeyError` and raises at once, so nothing is re-sent; `send()` returns the -1 tuple, and the next command raises after ten tries, about 5.7 s. Device still listed but the transfer fails: reset, reopen and re-send up to four times, and then **no exception ever reaches the caller**, only -1 tuples, on every command. Two more: `_list_end()` ignores the result of the packet write (1126), so a lost packet is skipped silently; a failed read is retried without sending the command again (279-291). |
| C6 spooler repeats jobs | confirmed | `[code]` GP 218-255; `GPGIT\test\test_api.py` 25-33; `GPGIT\README.md` 90: "it will be executed repeatedly by the spooler until it returns `True`". | After the tenth failed connect `_disable_connect` is set (372), so the re-run fails again at its first command until someone calls `disconnect()` (335). Then the stale job runs from the start, ahead of anything submitted later. Any other exception kills the spooler thread and leaves `_spooler_thread` set, so `start()` never restarts it (214-216). |
| C7 `marking()` runs a half-built list | confirmed | `[code]` GP 406-412, 422-439, 1120-1133. For a job under three packets nothing has run when the body raises; the `finally` block is what calls `ExecuteList` (427-429). | None. |
| C8 `wait_for_input()` | confirmed | `[code]` GP 589-617; no `is_shutdown`, `_aborting` or `connection.read_port` anywhere in the package (searched); `diff` of the PyPI and git `controller.py` shows only the `source` parameter. MK `driver.py` 352-377 is the original. | It is worse than "cannot work". On a controller that has not connected yet, `self.connection` is `None`, the loop is skipped, and `wait_for_input()` returns at once and calls `marking_configuration()`, which connects, inits and opens MO (589-592, 597-598). It fails open. |
| C9 random mock | confirmed | `[code]` `GP\mock_connection.py` 100-113; GP 346-349. | A recorder needs no mock. Every byte goes through `send()` (383), so a subclass that overrides `send()` to store the bytes and answer `(0, 0, 0, 0x0220)` captures the packets with no USB, no init and nothing random. Upstream's own test does this (`GPGIT\test\test_co2.py` 17-33). |
| C10 abort waits for a lock | confirmed | `[code]` GP 91, 750-751, 1120-1126, 704-708. MK HEAD's `abort()` no longer takes the list lock (`MK\controller.py` 821-839). `[forum]` PR 1969 via fetch: "Estop for Galvo works too slow", merged 2023-06-18; it does not mention the lock. | Three more faults in the same code. (1) The job thread also holds the lock in `while self.paused: time.sleep(0.3)` (1124-1125), so after `pause()` an abort from another thread never runs until `resume()`. (2) `abort()` does not stop the job function. Nothing ever sets `_sending` to False, so the job keeps building packets and calls `ExecuteList` again after three more (1131-1133). MO is closed by then, but a job that enters `marking()` again re-opens it. (3) The tail of the aborted job stays in `_active_list` and is sent at the front of the next job (1140-1150, 423-424). |
| C11 no send lock | confirmed | `[code]` GP 383-396; `MK\controller.py` 290, 431-441. | Replies carry no command tag: word 0 is `0x0000` in all 987 replies in `BLOBS`. A poller that gets the reply to `GetVersion` reads `0x4C02`, where bit 15 is 0, which is "pressed" for an active-low pedal on bit 15. See missed item 4. |
| C12 source pins | confirmed | `[vendor]` Raycus RFL-P70QA V2.1 table 3 (my extraction) and RFL-P20QS V1 page 9 (via fetch): pin 18 "LOW or disconnected: Emission Disable", pin 19 "LOW or disconnected (<1 V): Emission OFF". JPT M7 60-120 W manual: safety page, table 8, note 2, §2.3.1.2 (my extraction); the 20/30 W M7 manual says the same. Board manual §2.1.3. | Report 04 names MAX MFP-20X or Raycus as the B4 20W's source. Neither report read a MAX pin table, so "low or open means off" is unproven for one of the two likely sources. The nameplate and that maker's manual settle it. |
| C13 EZCAD2 and LightBurn start input | confirmed | `[vendor]` EZCAD2 manual §10.4.3: "Start Mark IO: In idle state, the software will start mark if detect the high level voltage from the appointed port", "Pulse Mode ... otherwise it is as level mode"; §8.3. LightBurn docs via fetch: "Some galvo controllers do not adequately electrically protect the circuit from stray voltage and static", "explicitly setting the 'Start Marking' pin to 'Disabled'", "Require 'Full Pulse' to Start", framing before start. | None. |
| C14 pause leaves the beam on | confirmed | `[forum]` 188757 (raw): "The beam was still active at 95% power—the galvo had simply stopped moving", "I tried about 20 times", and LightBurn: "I believe it's the Stop (0x20) command". 180579 via fetch: door input and Pause stopped the mirrors and the laser kept firing; unresolved. `[code]` GP 770-772, 1513-1514; `GP\consts.py` 59. | Neither thread names the board. 188757 is a BWMTech 50 W, and LightBurn staff point to BJJCZ as the card maker; 180579 says only "a cloudray laser". |
| C15 three incident patterns | confirmed | `[forum]` 72141 and 72990 via fetch, 91275 via fetch and raw. | 72141: Start Marking was set to 14 and that input read active; the thread never says what was wired to it. 72990: no cause was found, so "a start input was the suspected cause" (H14) is this report's guess. That machine fired at power-on while the PC was not logged in, with no software running, which fits the power-order warning better (missed item 5). |
| C16 standards | confirmed | `[vendor]` 21 CFR 1040.10(f)(3), (4), (5)(ii), (10) via fetch, with "sufficiently prior to emission of such radiation to allow appropriate action" and "in excess of 5 seconds". IEC 60825-1 ed. 3 contents (my extraction): 6.3 interlocks, 6.4 remote interlock connector, 6.5 manual reset, 6.6 key control, 6.7 emission warning, 6.8 beam stop. | (f)(5)(iv) also asks that a visible signal can be read through the eyewear for that wavelength, which backs R25. |
| C17 hazard distances | confirmed | `[vendor]` OSHA Table III:6-7 via fetch: 0.8, 6.3 and 792 m for 10 s, with a 6.3 mm beam, a 25.4 mm lens and 5.1 mW/cm². My recalculation reproduces all six OSHA numbers, then gives 0.35 m diffuse and 11.3 to 16.2 m for 20 W, f = 160 mm and a 10 to 7 mm beam. | The source makers give 6-8 mm (Raycus 20QS) and 6-9 mm (MAX 20X) for the beam, so 13 to 19 m is the better range. Same order. The whole 20 W through a 7 mm pupil needs OD 4.0 for 10 s, so OD 4 has no margin. From my memory of EN 207, not checked today: ask for a rating that covers Q-switched pulses (the letter R) at 1064 nm, not only an OD number. |
| C18 init sends nothing that fires | confirmed | `[code]` `init` decoded: `GetSerialNo`, `GetVersion`, `Fiber_GetStMO_AP`, `0x0003`, `WriteCorTable(1)`, 4,225 × `WriteCorLine`, `EnableLaser`, modes, standby, FPK, PWM, `Fiber_SetMo(0)`, `SetFpkParam2`, `SetFlyRes`, `WritePort(0)`, `EnableZ`, `WriteAnalogPort1(0x7FF)`, `EnableZ`. No `0x0005`, no packet. GP 780-830, `GP\consts.py` 80; BALOR `sender.py` 30, 96, 169-239. MK HEAD also sends `0x0040` (`MK\controller.py` 105, 901). | EZCAD2 never sets output bit 0 in any sequence in `BLOBS`, and `mark_prefix` has no `WritePort`. Bit 0 is a galvoplotter, MeerK40t and Balor habit, so `WritePort(0x0001)` in the ENGRAVING allowlist is not needed for emission on that board. |
| C19 power-up order | confirmed | `[vendor]` Raycus P70QA §4.2a (my extraction) and P20QS page 11 (via fetch): "make sure the control system is on before you turn on the fiber laser. Only after at least 1 minute ...". Board manual safety page. B4 manual, operation step 1, Q1, Q5. | Board manual 2020 is stricter: laser power only "after turning on the computer power", the board and the galvo. So the Pi comes first (missed item 5). "Shares one supply" is an inference from the emergency-button line; the B4 manual does not say it. |
| C20 MeerK40t pedal | partly | `[code]` MK `driver.py` 97, 352-377, 887-1019; `device.py` 357-404, 952-961; `livelightjob.py` 1-8. | Two more pedal-start paths exist, both without host debounce. With `input_operation_hardware` on (default off, `device.py` 963-969), MeerK40t writes `listWaitForInput` (`0x8022`) into the list and the board itself waits for the input (`driver.py` 318-320, 531-533). A hidden console command `wait_for_input` returns on a single matching read (`MK\galvo_commands.py` 998-1037). |

### What the report missed

1. **The B4 has a second start control.** `[vendor]` ComMarker's product diagram (support attachment 49729606815897, which I opened and read as a picture) shows a button labelled "Mark" on the head, next to "Auxiliary red light switch", as well as the rear "Pedal port". This report never mentions it. `[inferred]` It may share the pedal's input, use another one, or sit on ReMark. Press it in T0, T1 and T10 along with the pedal. If it shares the pedal's bit, the Pi cannot tell the two apart, and it is within reach while the part is being aligned, so the 2 s warning is then the only margin. Because only the foot pedal may start emission, choose one: cover or unplug the button, or move the pedal to a Pi input and ignore the board's input. (high that the button exists; unknown what it is wired to)
2. **T1 cannot show a ReMark as written.** Stopping the service runs the exit sequence (R5), which turns the red dot off and replaces the list with a harmless one. A replay would then be invisible and T1 would pass falsely. `[inferred]` Run T1 from a bare script with the service stopped: load the jump-only list with the red dot on, let it finish, close USB without `ResetList` or `WritePort(0)`, unplug the USB cable, then press the pedal and the "Mark" button and watch for the outline. Even then T1 only tells where those two controls go. The ReMark pin may be left unconnected inside and react to static like the other inputs (LightBurn's warning, C13), so the overwrite belongs in every exit path whatever T1 shows.
3. **Never put MO-on in a list.** The ENGRAVING allowlist permits `0x8021` without saying which value. `[code]` EZCAD2's lists open and close MO themselves (`scratch 1.odt`), which is why a replay from board memory can mark with no host. galvoplotter's lists never contain `0x8021`. `[inferred]` Allow `0x8021` only with value 0, and open MO only with the real-time command after the permit. A list replayed from memory then runs with the source's emission enable low. (medium; check with T5 and T10)
4. **The port word already carries the laser's alarm lines.** `[vendor]` Board manual 2020: "IN0 ~ IN3 is designated as the laser state input signal introduced by CON2 (LaserST0 ~ LaserST3)". Raycus table 5: pin 11 low, 12 high, 16 low, 21 high is "Normal". `[code]` That is exactly the low digit `A` of `0xFFFA` in the capture, taken on a Raycus 20QS. `[inferred]` Arm only while bits 0-3 show the learned normal pattern, abort when they change, and start the 60 s warm-up when they first read normal. Store the whole resting word in pedal-learn and treat any other change as "unknown" (R14). That also rejects a reply that belongs to another command (C11). (medium until read on the B4)
5. **The Pi must be up before the laser is switched on.** `[vendor]` Board manual 2020 and Raycus, see C19. `[code]` Some boards enumerate as `9588:9980` and do nothing until the host loads firmware (`REFS\lmcv2u-loader\load.py` 6-7, `MK\clone_loader.py` 16-17). `[forum]` 72990 fired at power-on with no software running. `[inferred]` Rule for the owner: indicator alive first, then goggles, then the laser's switch. Rule for the software: NO_LASER means "no board on USB", not "the laser has no power", and the indicator must not suggest otherwise. (medium)
6. **Cutting power is for emergencies, not for routine stops.** `[vendor]` Raycus P20QS page 6 (via fetch) and P70QA §1.3: "Power source sudden interruption will do great harm to the laser device"; P20QS page 11: "Stop marking first before shutting down the device". `[inferred]` The emergency button stays the stop of last resort, as §7 says. But run T9 once, not as a habit, and do not wire a door switch into the laser's mains (optional extra 7): it would cut power in the middle of emission. A switch that opens DB25 pin 18 between board and source is the gentler hardware interlock on a Raycus-type source (C12). It means opening the machine, so it is an owner hardware modification decision. (medium)
7. **Frequency needs a floor, taken from the nameplate.** `[vendor]` Raycus 20QS: 30-60 kHz, "Make sure the pulse repetition rate higher than 30 KHz", "It should not modulate the frequency while marking". MAX 20X leaflet: 27.7-62.5 kHz. ComMarker's own LightBurn limits in the B4 manual, 20 to 200 kHz, are wider than both. `[inferred]` The verifier's hard caps (R8) need a lower and an upper frequency limit for the source actually fitted, and one frequency per job. (high for the numbers; which source is unknown)
8. **The pip wheel installs more than the library.** `[code]` `galvoplotter-0.2.0.dist-info\top_level.txt` lists `examples`, `galvo` and `test` as top-level packages. Importing `examples.mark_square` marks a square (lines 7-13) if a `default.json` is in the working directory, and `test.test_api` has `test_fire_center`, a 100 ms dwell (156-166). Upstream's `GPGIT\examples\default.json` also sets `light_pin` to 4, which is the general output OUT4 on this board, not the red dot (bit 8). `[inferred]` Vendor only the `galvo` folder, never name our own packages `test` or `examples`, and never start from upstream's JSON. (high)
9. **A hang is not a crash.** H12 covers a killed or restarted service. A service stuck in a USB call or a deadlock sends nothing, and MO stays as last set until someone notices. `[inferred]` Give every USB transfer a timeout, and run the service under systemd's watchdog (`WatchdogSec`) so a hang ends in the same `ExecStopPost` safe-state helper. (medium)
10. **Two timing traps.** `[inferred]` R22 puts an fsync inside the one-second permit window of R4. An SD card can stall longer than that, so write the journal record during the warning instead. And measure the real `ReadPort` round trip and its jitter on the Pi in T0 before fixing "fault above 25 ms", or the station may disarm itself at random. Both fail safe; both would make tomorrow confusing. (medium)
11. **Close MO before stopping the mirrors, as a test.** `[inferred]` Every tool sends `StopExecute` first and `Fiber_SetMo(0)` second. The pause incidents (C14) are "mirrors stopped, beam on". Sending MO-off first removes that window on a Q-switched source. On a JPT source the maker wants the gate off before MO, so keep the usual order there. Compare both orders in T6. (low)

**Next action:** before T0 tomorrow, add the head's "Mark" button to the pedal-learn and ReMark tests, and write T1 as a bare script that leaves the red-dot list in board memory.
