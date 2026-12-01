# 03 · BJJCZ LMC protocol and hardware interface: opcodes, status, lists, I/O ports, fibre source signals

Researched 2026-11-15 from source code, one recorded EZCAD2 USB session and vendor manuals. **Nothing here was run against a laser.**
Labels: `[code]` read in a source repository, with file and line. `[vendor]` vendor or official documentation. `[forum]` user report. `[inferred]` my own reasoning. `[code]` also covers the USB capture and lab notes that ship inside the Balor repository; they are recordings of EZCAD2 itself, which I decoded with a throwaway parser. Nothing from the repositories was executed.

Report 02 (`02-meerk40t-balormk.md`) compares galvoplotter with MeerK40t line by line. This report covers what is on the wire and on the connectors, and refers to 02 instead of repeating it.

| Short | What | Where |
|---|---|---|
| **GP** | galvoplotter 0.2.0, the wheel pip installs | `refs\pypi-galvoplotter-0.2.0\galvo\` |
| **MK** | MeerK40t main, commit `d511944`, 2026-09-25 | `refs\meerk40t-git\meerk40t\balormk\` |
| **BALOR** | Bryce Schroeder's Balor, last commit 2022-11-06 | `refs\balor-bryce\` |
| **LDR** | lmcv2u-loader, 2022-10-08 | `refs\lmcv2u-loader\` |
| **CAP** | EZCAD2's own USB traffic on Bryce's board (LMCV4-FIBER-M rev 20171014, Raycus RFL-P20QS 20 W): `BALOR Documentation\ThreeOvals.pcap` (USBPcap, 12.2 s, 3,359 commands, 2 list packets; times below are seconds into it) and the recorded sequences in `BALOR balor\BJJCZ_LMCV4_FIBER_M_blobs.py` (`init` L4, `start` L4335, `run` L6205, `end` L6707, `quit` L6951, `mark_prefix` L7307, `mark_suffix` L7321) | same |
| **NOTES** | Bryce's notes of EZCAD2 list packets for known drawings and settings: `BALOR Documentation\notes.odt`, `Documentation\scratch 1.odt` | same |
| **V1…V8, F1…F11** | Web pages, listed at the end | |

`refs\` is `<scratch>\refs\`. Line numbers for GP and MK are in `controller.py` unless a file is named.

## What this means for the design

1. **The board fires whatever list any USB host sends. The pedal rule exists only in our software.** `[vendor]` EZCAD2's manual says the software starts a mark when it sees the start input (V3 p.133). `[code]` CAP shows EZCAD2 reading the input port about nine times a second when idle. No opcode ties an input to emission. So: one process owns the USB device, the udev rule gives it to that service's user only, and no value from the network reaches the list builder except geometry.
2. **There is no host watchdog. Assume a list that has started runs to its end with the Pi dead or the cable out.** `[inferred]` from four things: no such opcode exists; the board has 2 MB of buffer RAM; JCZ's manual says a software fault leaves galvo and laser uncontrolled and recommends a shutter; the board has a hardware input that re-marks its cached list with no PC at all (section 7). The real stops are the emergency stop and the mains switch.
3. **Find the pedal's bit by measurement; don't trust the default 15.** `[vendor]` On the LMCV4-FIBER-M the only free inputs are bit 14 (CON4 pin 1) and bit 15 (CON4 pin 9), both a switch to ground, so pressed should read 0. `[forum]` Other owners report 14. Which LMCV4 variant the B4 carries is not confirmed. Section 3.
4. **Check that the pedal is not wired to ReMark (CON4 pin 8).** `[vendor]` That input makes the board repeat the last list by itself. If no ReadPort bit moves when the pedal is pressed, stop and trace the wiring. Whatever the wiring, load a harmless one-command list after every job so the cache never holds a live mark.
5. **A swapped USB reply looks like a pedal press.** `[code]` GP has no lock around write and read (L383-396). The status poll's reply carries 0x4C02 in the word where ReadPort carries the inputs (CAP), and 0x4C02 has bit 15 clear, which is "pressed" on an active-low pedal. One thread does all USB traffic. A press counts only if the other bits of the word look like an input word, it repeats on several reads, and a release was seen first. GP's error reply (−1 in every word) must be treated as a fault, never as data.
6. **Order at the start of a mark: red pointer off, parameters, oscillator on, wait at least 8 ms, first mark.** `[vendor]` Raycus: the oscillator signal must lead the emission gate by 5 ms or the source may be damaged, and a frequency change must come 5 ms before the gate (V4). JPT: 8 to 35 ms, and a high red-pointer line switches the oscillator and amplifier off inside the source until the oscillator is raised again (V5). `[code]` GP waits 8 ms but sets the frequency after the wait, and leaves the red bit set when it leaves preview (sections 1.4 and 2.4). Fix both in the vendored copy.
7. **End every mark list the way EZCAD2 does: end delay, oscillator off inside the list, jump home.** `[code]` EZCAD2 switches the oscillator with list command 0x8021 (CAP). GP switches it with a realtime command and turns it off only after the host sees the job finish (L422-439), so a dead Pi leaves it on. Appending `listFiberOpenMO(0)` makes the board itself drop it.
8. **Never send marks with the oscillator off as a "dry run", and never set GP's `source` to anything but `fiber`.** `[inferred]` That would raise the gate line without the oscillator, the condition Raycus warns about. The only emission-free motion test is a list of jumps.
9. **Any USB error during a job is fatal for that job.** `[code]` After a dropout GP either hangs or, if the board comes back within about 6 s, silently runs the whole init sequence again and keeps streaming the rest of the job into a freshly reset board (section 2.4).
10. **The firmware loader is almost certainly not needed.** `[forum]` B4 owners see `9588:9899 BJJCZ USBLMCV4` (F5). Only boards that show `9588:9980` need it (section 6).
11. **Units to fix or measure:** polygon delay is in 10 µs steps (GP sends ten times too much) and seems to act only through the mark command's angle word, which GP leaves at 0; the speed number is probably galvo units per 1.28 ms, not per 1 ms, so GP would run about 22 % slower than asked; the jump-delay unit is not settled. Speed and jump delay can be measured tomorrow from `GetMarkTime` with jump-only lists; the corner pause needs a real mark (sections 5 and 8).
12. **Use `GetMarkTime(3)` and the laser-status bits for the job report.** `[code]` The reply is the duration of the last list in 10 µs units (CAP). ReadPort bits 0 to 3 are the source's alarm lines (section 3).

## 1. Protocol reference

### 1.1 Framing

- `[code]` USB `9588:9899`, bulk OUT endpoint 0x02 for commands and list packets, bulk IN endpoint 0x88 for replies. Endpoints 0x01 and 0x81 belong to EZCAD2's dongle check and can be ignored (GP `usb_connection.py` L13-17; BALOR `balor\sender.py` L916-921; device descriptor at the start of CAP).
- `[code]` A single command is 12 bytes: six little-endian 16-bit words, opcode then five parameters. The reply is 8 bytes, four words; word 3 is always the status word (GP L1152-1156, L383-396; BALOR `sender.py` L967-989). `WriteCorLine` and list packets get no reply.
- `[code]` A list packet is exactly 3,072 bytes: 256 commands of 12 bytes, opcodes 0x8000 and up, padded with 0x8002 (GP L22-23, L1140-1150; `usb_connection.py` L255-256). CAP's first packet is full; its second ends in 182 pad commands.
- `[code]` Timeout 100 ms. On a USB error GP closes (with a USB reset), reopens and retries up to four times (`usb_connection.py` L36, L237-297).

### 1.2 Single commands galvoplotter sends in a fibre job

Confirmed = seen in CAP with these values. Guess = name from EZCAD2's DLL, behaviour not observed.

| Op | Name | Parameters | Reply words 1, 2 | Effect | Status |
|---|---|---|---|---|---|
| 0x0009 | GetSerialNo | none | 0x0007, 0x0006 on Bryce's board | Identity | Confirmed, CAP `init` |
| 0x0007 | GetVersion | EZCAD2: 1 at init, 0 when polling. GP: 0 | 0x4C02, 0x0009 | Version. Everyone uses it as the status poll (GP L398-400) | Confirmed |
| 0x0040 | "Reset" in GP | none | not captured | First setup command in GP's init (L787; `consts.py` L80). **EZCAD2 sends 0x0003 at this point** (CAP `init`). BALOR names 0x0003 reset and 0x0040 a "lite version" flag (`sender.py` L30, L96) | Sources disagree; MK works in the field with 0x0040 |
| 0x0015 | WriteCorTable | 1 = table follows, 0 = none | | Starts the lens-correction upload (GP L853-862) | Confirmed (1) |
| 0x0010 | WriteCorLine | dx, dy as magnitude plus 0x8000 for negative; 0 for the first entry, 1 after | no reply | 65 × 65 = 4,225 entries (GP L921-927) | Confirmed: 4,225 writes in CAP `init` |
| 0x0004 | EnableLaser | none | | Sent once at init | Sent in CAP; effect is a guess (section 4.2) |
| 0x0016 | SetControlMode | 0 at init | | EZCAD2 also sends 1 right after the last ExecuteList of each job (CAP 5.4120); GP never does | Values confirmed, meaning unknown |
| 0x001B, 0x0017, 0x001C | SetLaserMode, SetDelayMode, SetTiming | 1, 1, 1 | | Mode numbers | Values confirmed, meaning unknown |
| 0x001D | SetStandby | 2000, 20 | | Pulse train while the gate is off | Values confirmed, units unknown |
| 0x001A | SetFirstPulseKiller | 200 | | Length of first-pulse suppression (V3 p.129), for YAG Q-switch drivers | Value confirmed |
| 0x001E, 0x0006 | SetPwmHalfPeriod, SetPwmPulseWidth | 125, 125 | | CO2 tickle and PWM (V3 p.129) | Values confirmed; no use on fibre |
| 0x0033 | Fiber_SetMo | 0 off, 1 on | | Oscillator line, CON2 pin 18 | **Only 0 appears in CAP** (init, end of job, quit). The value 1 is GP and MK practice (GP L449, L456) |
| 0x002E | SetFpkParam2 | 0xFFB, 1, 409, 100 | | Analog pulse killer: max and min voltage, T1, T2 (V3 p.130) | Values confirmed |
| 0x0032 | SetFlyRes | 0, 99, 1000, 25 | | Conveyor ("on the fly") marking | Values confirmed; unused |
| 0x003A | EnableZ | none | 0, 0 | Sent before and after the next command | Confirmed, meaning unknown |
| 0x0022 | WriteAnalogPort1 | 0x07FF | | Analog output to mid-scale | Confirmed; no use with digital power |
| 0x0012 | ResetList | none | | Empties the list buffer before a job | Confirmed |
| 0x0021 | WritePort | 16 output bits | | Sets the output port at once (section 3) | Confirmed: 0x0100 turns the red pointer on, 0 after a job |
| 0x0019 | SetEndOfList | GP: 0. EZCAD2 leaves stale bytes | | Commits the packet just written; READY drops for under 1 ms | Confirmed, CAP 5.4102 |
| 0x0005 | ExecuteList | none | | Starts the list. Its own reply already shows BUSY | Confirmed, CAP 5.4119 |
| 0x001F | StopExecute | none | | Stops at once. Its own reply already shows BUSY cleared | Confirmed for a preview list (CAP `end`) |
| 0x0020, 0x0013 | StopList, RestartList | none | | Pause and resume | Not in CAP. MK notes status 0x0228 while paused (`galvo_commands.py` L855-864) |
| 0x0025 | ReadPort | none | input word, 0 | Reads the 16 inputs | Confirmed: 0xFFFA idle |
| 0x000D | GotoXY | position 1, position 2, angle, distance | current position | Immediate move. EZCAD2 sends it before each job with angle and distance 0 | Confirmed |
| 0x000C | GetPositionXY | none | the two position words | | Confirmed (0x8000, 0x8000 at centre) |
| 0x0041 | GetMarkTime | 3 | low word, high word | Duration of the last list, 10 µs per count | Confirmed: 0x5872 = 226.42 ms, equal to the busy time in CAP |
| 0x0034 | Fiber_GetStMO_AP | none | 0x0241, 0 | Some source status. EZCAD2 asks at init and before each job; GP never | Seen, meaning unknown |

`[code]` Defined in GP but never sent in its normal flow, all guesses from DLL names (`consts.py` L34-87): 0x0002 DisableLaser, 0x000E and 0x000F LaserSignalOff and On, 0x000A GetListStatus, 0x0018 SetMaxPolyDelay, 0x0031 input latch, 0x0023 and 0x0024 analog ports, 0x0026 to 0x002A axis, 0x002B, 0x002D, 0x002F, 0x0030, 0x0036, 0x0038, 0x0039, 0x003B, 0x003C, 0x0062.

### 1.3 List commands

| Op | Name | Parameters and units | Effect | Status |
|---|---|---|---|---|
| 0x8051 | listReadyMark | none | First command of every list | Confirmed |
| 0x8002 | listEndOfList | none | Padding and end marker | Confirmed as padding |
| 0x8001 | listJumpTo | position 1, position 2 (0 to 0xFFFF, centre 0x8000), 0, distance; bit 16 of the distance goes in the next word (BALOR `command_list.py` L130-133) | Move with the gate off at jump speed, then the jump delay. BALOR calls the first position y and the second x; GP calls them x and y | Confirmed |
| 0x8005 | listMarkTo | as above, third word = turn angle at the start of this segment, 0x8000 = 90° or more | Move with the gate on. GP always sends angle 0 (L509-515, L1187-1195) | Confirmed; angle in section 5 |
| 0x8006, 0x800C | listJumpSpeed, listMarkSpeed | speed count | NOTES: 4000, 2000, 500 mm/s were sent as 2035, 1017, 254 | Confirmed; unit in section 5 |
| 0x8007 | listLaserOnDelay | microseconds as magnitude, then 0x8000 if negative | NOTES: 100 with 0x8000, and 120 after the setting was changed to 120 | Confirmed |
| 0x8008 | listLaserOffDelay | microseconds | NOTES: 100, 120, 200 | Confirmed |
| 0x800F | listPolygonDelay | 10 µs per count | NOTES: 10 on the default pen. MK divides by 10 (L1289-1300); **GP sends microseconds unchanged** (L1255-1261) | Probable |
| 0x800D | listJumpDelay | count | EZCAD2 sends 0 to 8, growing with jump length (NOTES). GP sends 8 on every `goto` (L517-533) | Confirmed; unit open |
| 0x8004 | listDelayTime | 10 µs per count | NOTES: 0x320 = 8 ms after oscillator on; 0x1E = 300 µs end delay; 0x20 when the end delay was set to 320 | Confirmed |
| 0x801B | listQSwitchPeriod | 50 ns per count | 20 kHz = 1000, 33 kHz = 606 (NOTES). GP: 20000 / kHz (L1098-1107) | Confirmed |
| 0x8012 | listMarkCurrent | 0 to 4095 | 50 % = 0x07FF, 90 % = 3685 (NOTES). The source takes 8 bits, so `[inferred]` 256 real steps | Confirmed |
| 0x8011 | listWritePort | 16 output bits | Output port from inside the list. GP uses it for the red pointer and bit 0 (L1263-1269) | Not in CAP |
| 0x8021 | listFiberOpenMO | 1 on, 0 off | Oscillator from inside the list. EZCAD2 wraps every shape in it. GP defines it (L1342-1349) and never calls it | Confirmed |
| 0x8003 | listLaserOnPoint | dwell, 10 µs per count per GP (L573-580) | Fires without moving. We never need it | Not in CAP |
| 0x8023 | listChangeMarkCount | 1, 1 | Between repeats of a continuous mark (NOTES) | Seen, unused by GP |
| 0x8022, 0x801F | listWaitForInput (mask, level), listFlyWaitInput | | The board itself waits for an input. Documented as unknown (GP L1351-1357) | Guess; see 02 section 3.2 |

`[code]` Others defined and unused: 0x800A, 0x800B, 0x801E (CO2), 0x8013, 0x801A, 0x801C, 0x801D, 0x8024, 0x8025, 0x8026 (MOPA pulse width, sent only if `pulse_width` is set), 0x8028, 0x8029, 0x8050.

### 1.4 What EZCAD2 actually sent, against what galvoplotter sends

`[code]` EZCAD2 marking three ovals (CAP 5.40 to 5.69 s):

```
Fiber_GetStMO_AP · GetVersion · ResetList · GetPositionXY · GotoXY
packet 1 · SetEndOfList                → status 0x0200, READY again 0.6 ms later
packet 2 · SetEndOfList · ExecuteList  → 0x0204 · SetControlMode(1)
GetVersion × 1128 (about 5 kHz), status 0x0224, until 0x0220 after 226.4 ms
WritePort(0) · Fiber_SetMo(0) · GetMarkTime(3) → 0x5872
```

Its list: `ReadyMark, QSwitchPeriod 1000, MarkCurrent 0x7FF, JumpSpeed 1017, MarkSpeed 254, LaserOnDelay 100/0x8000, LaserOffDelay 100, PolygonDelay 10, JumpDelay 8`, then for each oval `JumpTo, FiberOpenMO 1, DelayTime 800, MarkTo × 49 (128 for the other two), DelayTime 30, FiberOpenMO 0`, then `JumpTo centre` and padding.

`[code]` GP for the same job (L441-473, L933-995, L1120-1133, L422-439): `ResetList · WritePort(bit 0) · Fiber_SetMo(1)`; list `ReadyMark, DelayTime 800, WritePort, JumpSpeed, MarkCurrent, QSwitchPeriod, MarkSpeed, LaserOnDelay, LaserOffDelay, PolygonDelay, JumpDelay 8, JumpTo, MarkTo…, EndOfList`; `SetEndOfList(0)` after each packet; `ExecuteList` after the third packet or at the end; `GetVersion` every 10 ms until not BUSY; `Fiber_SetMo(0) · WritePort · GetMarkTime(3)`.

Differences, all `[code]`:

1. Oscillator: in the list around each shape (EZCAD2) against realtime, once, before the list even starts (GP). EZCAD2 keeps it on across jumps only in raster work (NOTES, raster section).
2. Frequency and power come before the oscillator wait in EZCAD2 and after it in GP.
3. EZCAD2 ends each shape with the end delay and oscillator off. GP adds neither.
4. EZCAD2 never sets output bit 0. GP sets it for the whole job (`laser_pin`, L96).
5. EZCAD2's init sends 0x0003 where GP sends 0x0040, asks `Fiber_GetStMO_AP`, and writes the output port to 0. Every other init value in GP is identical to CAP `init`.
6. EZCAD2 fills the mark-to angle word; GP sends 0.

## 2. Status word and list semantics

### 2.1 Status word (word 3 of every reply)

| Bit | Name | Evidence |
|---|---|---|
| 0x0004 | BUSY, a list is running | `[code]` GP L18. CAP: set from the ExecuteList reply until the list ends |
| 0x0020 | READY, another packet can be written | `[code]` GP L19. CAP: clear for 0.3 to 0.6 ms after SetEndOfList and in the ExecuteList reply |
| 0x0008 | Paused | `[code]` MK `galvo_commands.py` L855-864; MK L1499-1514. Not in CAP |
| 0x0040 | Axis moving | `[code]` GP L20. Not in CAP |
| 0x0200 | Unknown, always set | `[code]` CAP: every reply |
| 0x0002 | Unknown | `[code]` CAP `end`, `quit`: once, in the reply to ExecuteList (0x0206) |

`[code]` Values seen on Bryce's board: idle 0x0220; packet being absorbed 0x0200; running and not ready 0x0204; running and ready 0x0224. This answers the open point in 02: BUSY is already set in the reply to `ExecuteList`, so `wait_idle()` directly after it is sound.

### 2.2 Life of a list

| Command | What it does | Confidence |
|---|---|---|
| ResetList | Empties the buffer and starts a new list | `[code]` CAP sends it before every job and preview |
| list packet + SetEndOfList | Appends 256 commands and commits them. READY says when the next packet may go | `[code]` CAP |
| ExecuteList | Starts running from the first committed command. More packets may follow while it runs: EZCAD2's endless preview does exactly that (CAP `start`, `run`) | `[code]` CAP |
| listEndOfList reached | BUSY clears; the board idles with the outputs as the list left them | `[inferred]` from CAP: status returns to 0x0220 with nothing sent |
| StopExecute | Ends the run immediately | `[code]` CAP `end`, for a preview. `[inferred]` same for a mark |
| StopList, RestartList | Pause, resume | `[code]` MK L841-851. `[forum]` F3: with LightBurn's door input, one user saw the laser finish the current vector before it stopped |

- `[code]` **Buffer size.** The protocol never states it; the host only waits for READY. The board's RAM is one NETSOL S6R1616V1M-YI10, readable in `BALOR Documentation\bjjcz_top.jpg`; `[vendor]` that family is a 16 Mbit (2 MB) static RAM (V8). `[inferred]` At 12 bytes a command that is up to about 174,000 commands, 680 packets, if the firmware uses it all. A whole engraving can sit in the board.
- `[inferred]` **Host stops sending, or cable pulled.** The board runs what was committed and stops at the end marker or at the end of the committed data. Nothing in the protocol is a keep-alive. BALOR's author found that EZCAD2's constant polling is not needed (`BALOR readme.html`, protocol section). The board has its own 5 V supply on CON4 (V1 section 2.1.1), so losing USB does not power it down. Medium confidence; test it with a preview list.
- `[inferred]` **The gate.** No list command switches the emission gate; the board raises it for each `listMarkTo` and `listLaserOnPoint`, shaped by the on and off delays. So the gate is off between shapes and after the last mark, and there is no separate "force off" at the end of a list. The oscillator is different: it stays where the last `Fiber_SetMo` or `listFiberOpenMO` put it. After `StopExecute` in mid-vector the gate should drop because nothing is executing; MK and BALOR still send `Fiber_SetMo(0)` straight after (GP L750-768). Medium confidence; check on scrap.

### 2.3 Command set origin

`[inferred]` The names match SCANLAB's RTC board functions almost one for one (`set_end_of_list`, `execute_list`, `stop_execution`, `set_standby`, `set_firstpulse_killer`, `laser_signal_on`, `enable_laser`, `get_time`). I use that only as a hint for meanings marked "guess".

### 2.4 galvoplotter behaviour that matters at this level

- `[code]` A failed `send()` returns −1 in all four words (L383-396). `[inferred]` −1 has every bit set: READY and BUSY both look true and every input reads 1.
- `[code]` After a dropout the next `send()` calls `connect_if_needed()`, which reopens the device and runs `init_laser()` again (L337-381, reset at L787), then returns to the caller, which carries on with the job. If the board stays away for ten tries it raises `ConnectionRefusedError` instead.
- `[code]` Going straight from preview to marking skips the oscillator wait and sends `Fiber_SetMo(1)` while the red pointer is still on and preview moves are still queued (L444-449). Always pass through `initial_configuration()`.
- `[code]` Leaving preview does not clear the red bit: `lighting_configuration()` sets it (L500-502) and `initial_configuration()` clears only bit 0 (L435-436). Call `light_off()` before marking.
- `[code]` `examples\gpio_detect.py` (L15-31) toggles any output bit from the keyboard. Don't use it on the B4: only bits 4, 5 and 8 are understood.

## 3. I/O ports

### 3.1 Inputs: `ReadPort` reply word 1

| Bit | Signal | Connector | Idle | Evidence |
|---|---|---|---|---|
| 0–3 | LASERST0–3, the source's status lines | CON2 pins 11, 12, 16, 21 | 0, 1, 0, 1 with a healthy Raycus | `[vendor]` V2 section 1.2 says IN0 to IN3 are the laser state inputs from CON2. `[code]` CAP reads 0xFFFA. `[vendor]` Raycus "normal" is pin 11 low, 16 low, 21 high, with 12 always high (V4). The three fit, assuming the pins are in that bit order |
| 4–13 | Not brought out on the -M board | | 1 | `[code]` CAP |
| 14 | XORG0, "In14" in the software | CON4 pin 1, switch to ground | 1 | `[vendor]` V1 section 2.1.4, V2. `[forum]` F1: grounding pin 1 shows as port 14 in LightBurn |
| 15 | GIN15, general input | CON4 pin 9, switch to ground | 1 | `[vendor]` V1, V2. `[forum]` F1: pin 9 shows as port 15 |
| none | ReMark | CON4 pin 8, switch to ground | | `[vendor]` V1, V2. Not a port bit as far as anyone has documented |

- `[vendor]` The inputs want a normally open switch to ground with under 100 Ω contact resistance (V2 section 2.3.1). `[inferred]` So they are pulled up and a pressed pedal reads 0. `[code]` MK defaults to that (`device.py` L386-404); BALOR's code treats 1 as pressed (`sender.py` L377-384). `[inferred]` That would trigger at once on the idle word in CAP, so I take BALOR's polarity to be wrong.
- **Which bit is the B4's pedal?** Not known. `[forum]` 14 on one user's machine (F6); a LightBurn regular says 14 or 15 in nearly all cases; a Cloudray enclosure door switch sat on 15, low trigger (F3); LightBurn's developer says the start pin's wiring and level differ from board to board (F7). ComMarker's enclosure-door notes list port 15 for the door switch, which would leave 14 for the pedal. Measure.
- `[inferred]` Bits 0 to 3 give us a free health check: read them before arming and refuse to mark if they are not the "normal" pattern recorded on a good day. With a JPT source pins 11 and 12 may read differently; pins 16 and 21 mean the same (V5).

### 3.2 Outputs: `WritePort` and `listWritePort`

| Bit | Signal | Evidence |
|---|---|---|
| 8 | Red pointer, CON2 pin 22 "RedPt" | `[code]` EZCAD2 writes 0x0100 to start a preview (CAP `start`; BALOR `BJJCZ_LMCV4_FIBER_M.py` L38). `[vendor]` Pin name from V1. In EZCAD2 the pointer's port is a setting (V3 p.132), so 8 is that machine's value and GP and MK's default (GP L49) |
| 4, 5 | OUT4, OUT5, TTL, CON4 pins 2 and 10 | `[vendor]` V1, V2. Must not be shorted to ground |
| 0 | Set by GP and MK while marking | `[code]` GP L96, L453. Not set by EZCAD2 in CAP. `[inferred]` Possibly EZCAD2's optional "marking" output (V3 p.133). Unknown on the B4 |
| others | Unknown | |

### 3.3 EZCAD2's port options and how the pedal is handled

- `[vendor]` EZCAD2's port dialog has: a stop-marking input (a signal during marking ends the job with an error), an output for the laser's power supply, the red-pointer output (driven high while the pointer shows), a marking output (high while marking), and a start-mark input with a pulse-mode tick box (V3 p.131-133). That manual has no door option and gives no default port numbers or polarity beyond "high".
- `[vendor]` LightBurn's equivalent list is Red Dot, Start Marking, Stop Marking, Done Marking and Door Protect, each with a High or Low trigger, plus an option that needs press and release before a start. It says most boards signal with High and some with Low, and that Start Marking should be None when no pedal is fitted because noise can start a job (V6).
- **Software or board?** Software. `[vendor]` V3 words the start input as something the software detects when idle. `[code]` CAP: idle, EZCAD2 sends ReadPort every 0.116 s (107 polls, median) between bursts of GetVersion; during a preview it sends about 150 ReadPorts between list packets (CAP `start`, `run`); during the 226 ms mark it sent none. `[code]` MK polls the same way (`driver.py` L887-1019). The one board-level trigger is ReMark.
- `[forum]` The door input is polled by the PC as well: with LightBurn the laser finished its vector after the door opened (F3). It is not an interlock.

## 4. The fibre source interface

### 4.1 CON2 (DB25) against the source's own manual

| Pin | JCZ name (V1, V2) | Raycus Q-switched (V4) | JPT M7 (V5) | Driven or read by |
|---|---|---|---|---|
| 1–8 | P0–P7 power | 0 to 255 = 0 to 100 %, not linear | same | `listMarkCurrent` |
| 9 | PLATCH power latch | reserved on QB and QE | latch on rising edge, if enabled in JPT's tool | with the power value |
| 11, 12, 16, 21 | LASERST0–3, inputs | pins 11/16/21: low/low/high normal; low/low/low temperature; low/high/high system alarm; high/low/low supply voltage; pin 12 always high | 16 low and 21 high normal; both low temperature alarm | `ReadPort` bits 0–3 |
| 17 | 5 V out | 5 V for the interface side | not needed | |
| 18 | MO, main oscillator | emission enable | MO | `Fiber_SetMo`, `listFiberOpenMO` |
| 19 | AP, power amplifier | emission modulation: high = light | PA | the board, during marks |
| 20 | PRR, pulse repetition rate | square wave; 30–60 kHz on the P20QS, 40–60 on the P30QS | frequency | `listQSwitchPeriod` |
| 22 | RedPt | guide laser on | red beam on; overrides MO and PA | output bit 8 |
| 23 | EMSTOP, an output of the board | reserved | emergency stop, low = stop, if enabled in JPT's tool | unknown |

### 4.2 What the commands correspond to

- `Fiber_SetMo` and `listFiberOpenMO` → pin 18. `[code]` BALOR took the name from the DLL's "IPG open MO" and tied it to pin 18 (`sender.py` L76-81); CAP shows EZCAD2 using the list form with an 8 ms wait after it, which is EZCAD2's "open MO delay". High confidence.
- Gate, pin 19 → raised by the board while a mark executes. `[inferred]`, high confidence: it is the only signal left that can make the marks in CAP.
- `LaserSignalOn`, `LaserSignalOff` (0x000F, 0x000E) → `[inferred]` the gate by hand, as in EZCAD2's laser test dialog (V3 p.131). Never seen in a capture. **Our code must never send 0x000F.**
- `EnableLaser`, `DisableLaser` (0x0004, 0x0002) → `[inferred]` a master enable for the laser outputs, by analogy with the RTC functions of the same name; possibly the EMSTOP line. EZCAD2 sends EnableLaser once at init. Low confidence. Worth testing whether `DisableLaser` blocks a mark: if it does, it is a second software lock to hold until the pedal press.
- `SetStandby(2000, 20)` → `[inferred]` the pulse train sent while the gate is off (a CO2 tickle or YAG standby). A Q-switched fibre source runs from PRR alone, so it probably does nothing here. Copy the B4's EZCAD2 value.
- `SetFirstPulseKiller(200)`, `SetFpkParam2` → `[vendor]` for a YAG Q-switch driver the board holds back the first pulse for this long, or ramps an analog level over T1 (V3 p.129-130). `[inferred]` The DB25 has no pin for either, so on a fibre source they do nothing; the source tames its own first pulse (JPT sets it in its own tool, V5).

### 4.3 Sequencing rules

- `[vendor]` Raycus QB: pin 18 at least 5 ms before pin 19, or the laser may be damaged; a frequency change at least 5 ms before pin 19 rises; don't change frequency while marking; emission stops 4 to 20 ms after its 24 V fails (V4). QS: wait a minute after power-on.
- `[vendor]` JPT M7: wait 12 s after power-on; oscillator to amplifier 8 to 35 ms, 8 recommended; amplifier off before or with the oscillator; frequency present at least one period before the amplifier; a high red line shuts oscillator and amplifier off inside the source, and emission needs a fresh oscillator edge after the red line drops; the source locks itself on a fault until its power is cycled (V5).
- `[forum]` With the oscillator on and the gate off some light still leaks. EZCAD2 has a "leak handle" option that keeps the oscillator off between marks; without it both EZCAD2 and LightBurn left the oscillator on from the moment they connected (F2, measured on an LMCV4-FIBER-M with a JPT source). `[code]` CAP's per-shape oscillator switching is that option at work. GP's init turns the oscillator off (L809-811).
- `[forum]` Users reading the JPT and EZCAD2 manuals find the same 8 ms figure and the same warning that too short a delay can damage the source (F9).
- `[forum]` A B4 20W still marked at 0 % power; ComMarker told the owner the source has a minimum output (F11).
- **Not known:** which source the B4 20W has. `[vendor]` ComMarker's site gives 20 to 100 kHz for its Q-switched models; I saw that only as a search summary. Read the label on the source, and the fibre type in the B4's EZCAD2 settings.

## 5. Timing parameters

| Parameter (EZCAD2 name) | On the wire | EZCAD2's value in CAP and NOTES | Starting point, 20 W, 110 mm lens | Wrong value looks like |
|---|---|---|---|---|
| Laser on delay (Start TC) | 0x8007, µs, sign word | −100 on the default pen, +50 on another | −100 to +150 µs | Too high: the start of each line is missing. Too low: a burnt dot at the start (V3 p.117, p.122; V6) |
| Laser off delay (Laser Off TC) | 0x8008, µs, never negative | 100, 200 | 100 to 250 µs | Too high: burnt line ends. Too low: lines end short (V6) |
| End delay (End TC) | 0x8004 after the last mark, 10 µs | 300 µs | 200 to 300 µs | Too short: fill lines stop short of the outline. Too long: burn-in at the end (V3 p.122-123) |
| Polygon delay (Polygon TC) | 0x800F, 10 µs | 100 µs | 100 µs | Too short: corners rounded. Too long: corners burnt (V3 p.124) |
| Jump delay (min, max, length limit) | 0x800D before a jump | 0 to 8, reaching 8 for jumps over about 10 mm | 8, as GP sends | Too short: line starts bent or wavy (V3 p.123-124; V6) |
| Jump speed | 0x8006 | 4000 mm/s on the default pen, 2000 in CAP | 2000 to 4000 mm/s | Too fast for the delay: same as above |
| Open MO delay | 0x8004 after oscillator on, 10 µs | 8 ms | 8 ms | Too short: the source vendor's damage warning (section 4.3) |
| Frequency | 0x801B, 50 ns | 20 kHz | inside the source's stated range | Outside the range: vendor forbids it |

`[forum]` Values people settle on for 20 to 60 W fibre heads sit in the same ranges; the on delay is the one that goes negative (F8). `[vendor]` EZCAD2's jump delay is interpolated between a minimum and a maximum up to a length limit; the manual's example uses 100, 500 and 10 mm (V3 p.118).

### Four things the capture says about units

1. **Speed.** `[code]` NOTES: 4000, 3000, 2000, 1000, 800 and 500 mm/s went out as 2035, 1526, 1017, 508, 407 and 254, so 0.50875 counts per mm/s. NOTES also give the scale: a 10 mm side is 3,975 units and a 20 mm side 7,951 units on the second position word (397.5 units per mm), and 10 mm is 3,757 units on the first (375.7). `[inferred]` So one speed count is one galvo unit per 1.28 ms (1.35 ms by the other axis), not per millisecond as GP and MK assume (GP L1086-1096).
2. **The job time agrees.** `[code]` CAP's list has 305 marks, 4 jumps and 24.90 ms of explicit waits, and the board reported 226.42 ms. Distance over speed at one unit per millisecond gives 155.74 ms of motion: 180.64 ms in all, 45.8 ms short. At 1.28 ms per count the motion is 199.34 ms: 224.24 ms, 2.2 ms short. `[inferred]` If right, GP and MK move at 78 % of the speed asked for, and settings copied from EZCAD2 or LightBurn burn hotter on our software.
3. **The angle word is the turn at each vertex, 0x8000 for 90° or more.** `[code]` NOTES: 0 on a straight continuation, 0x4000 after a 45° turn, 0x8000 after 90° and after 135°, about 0x5A37 after 60°. CAP: the oval drawn with 49 segments carries 0x0A72 on every vertex, which is 360° ÷ 49 on that scale; the two ovals of 128 segments carry 855 to 1343, averaging 360° ÷ 128. High confidence.
4. **The polygon delay is probably scaled by that word.** `[inferred]` A full 100 µs at each of CAP's 302 vertices would add 30.2 ms, which fits neither speed figure. Scaled by angle ÷ 0x8000 it adds 1.2 ms; with 0.6 ms of on and off delays and 0.3 ms of jump delays at 10 µs per count the total is 226.35 ms against 226.42 measured. Since GP sends 0 in the angle word, GP probably gets no corner pause at all, whatever delay it sends. Low to medium confidence: one capture.

Jump-delay unit: `[inferred]` 10 µs fits the sum above best, but EZCAD2's usual 100 µs minimum would fit a 100 µs unit. Open.

## 6. Firmware loading

- **When.** `[code]` Only for boards that power up as `9588:9980`; LDR looks for exactly that (`load.py` L6-7; its README L3 misprints it as 9880) and MK's `clone_loader.py` L16-17 the same. `[forum]` These are EZCAD2 clone boards marked "FIBER/CO2-V" with no BJJCZ name; the Windows driver's INF lists both IDs, and the board comes back as `9588:9899` once loaded (F4). `[forum]` A B4 shows `9588:9899 BJJCZ USBLMCV4` straight after power-on, and only once its emergency stop is released, since the stop cuts the controller's power too (F5). `[code]` A genuine LMCV4 in CAP reports `9588:9899` in its device descriptor.
- **How.** `[code]` It reads 22-byte records (length, address, end flag, 16 data bytes) from the Windows driver `Lmcv2u.sys` at offset 0x4440 after checking the file's MD5, and sends each as a vendor control request 0xA0 with the address in wValue, between a write of 1 and a write of 0 to address 0xE600 (`load.py` L14-58; MK `clone_loader.py` L324-365, with six known driver hashes at L368-381). `[vendor]` That is the Cypress EZ-USB FX2 "anchor download" into RAM, and 0xE600 is its CPU reset register (V7). `[code]` The board's USB chip is a CY7C68013A (`BALOR Documentation\bjjcz_top.jpg`). MK carries the same image as a built-in table: about 3.7 KB of 8051 code plus a USB descriptor with `9588:9899`, "BJJCZ" and "USBLMCV2" (L96-106). `[inferred]` So it is the USB chip's firmware, not an FPGA image as both projects call it.
- **Risks.** `[inferred]` It writes RAM only, so it is lost at power-off and must run at every power-up; it cannot brick the board. The real risks are loading it into a board it was not written for, and that the image is taken from the vendor's driver. GP has no loader; MK runs its own automatically after a first failed connect (MK L386-387).

## 7. Watchdog or safety timeout

**None found. Treat it as none.**

- `[code]` No opcode in either table is a keep-alive or timeout (GP `consts.py` L1-87).
- `[vendor]` JCZ's manual says that if the software stops responding, "neither the galvanometer nor the laser can be controlled" (V2, safety section). It tells the integrator to power the laser last and recommends a shutter.
- `[vendor]` ReMark: closing CON4 pin 8 to ground makes the board mark again whatever list it kept from the last job, with no computer involved; meant for fast repeat marking (V1 section 2.1.4, V2 section 1.2).
- `[forum]` One owner's 50 W machine began firing when it was switched on with the PC not yet logged in (F10). Cause never found. It shows the board and source are not inherently safe before software takes control.
- `[vendor]` The sources protect only themselves: Raycus stops when its 24 V fails; JPT locks on over-temperature or low supply (V4, V5).

## 8. Checks for tomorrow, safest first

No emission (lists may contain only 0x8051, 0x8006, 0x800D, 0x8001, 0x8004, 0x8011, 0x8002):

1. `lsusb` with the emergency stop released: `9588:9899` or `9588:9980`?
2. Connect and init. Log ReadPort twenty times a second: idle word, then pedal pressed. Which bit moves, to which level? If none moves, suspect ReMark and stop.
3. Low four bits of the idle word with the source healthy: record them as the "normal" pattern.
4. `WritePort` with only bit 8: does the red pointer come on?
5. Timing by `GetMarkTime(3)`: 100 jumps of 20,000 units at speed count 1000, jump delay 0. 2.00 s means 1 ms per count; 2.56 s means 1.28 ms. Repeat with jump delay 100: the extra time divided by 10,000 is the unit.
6. Start a long preview list, then pull the USB cable: does the red dot keep tracing? Plug in again: what status does the board report?
7. `StopExecute` during a preview: does status go to 0x0220 in the same reply?

With emission, on scrap, operator present, goggles on:

8. First mark with our EZCAD2-style list. Compare `GetMarkTime` with the predicted time.
9. Abort in the middle of a long fill: does light stop at once?
10. Two squares at 2000 mm/s, angle word 0 against 0x8000 at the corners: are the second one's corners sharper?
11. `DisableLaser`, then a short mark: does anything come out?

## Web sources

- V1 JCZ, LMC2015 Fiber_M users' manual, V4, 2015: <https://cdn.shopify.com/s/files/1/2222/7859/files/LMCV4-FIBER-M_1.pdf>
- V2 JCZ, LMC2015 FIBER-M card user manual, 2020-05-21: <https://cptest.aplazer.com/hubfs/LMC2015-LMCV4-FIBER-M+card+instructions+2020.05.21.pdf>
- V3 JCZ, EzCad2UNI user's manual (pen parameters p.117-124, laser control p.128-131, ports p.131-133): <https://cdn.shopify.com/s/files/1/0514/1099/3312/files/Manual_EZCAD2.pdf>
- V4 Raycus RFL-P20QS, pages 9-11: <https://www.manualslib.com/manual/2457910/Raycus-Rfl-P20qs.html>; RFL-P20QB and P30QB, pages 9-11: <https://www.manualslib.com/manual/1725704/Raycus-Rfl-P20qb.html>. The alarm table reached me only as search-result text for the QB and P70Q manuals; check it against the PDF.
- V5 JPT YDFLP-E-20/30-M7 user manual V1.4, pages 11-14: <https://cdn.shopify.com/s/files/1/2222/7859/files/YDFLP-E-20-30-M7-S-R_User_Manual_V1.4EN_2021_6384987b-ce7b-43c3-84e4-50109dac396f.pdf>; JPT YDFLP timing diagram: <https://www.manualslib.com/manual/1447659/Jpt-Ydflp.html?page=16>
- V6 LightBurn, galvo ports: <https://docs.lightburnsoftware.com/2.1/Reference/DeviceSettings/GalvoPorts/>; galvo cut settings: <https://docs.lightburnsoftware.com/2.1/Reference/CutSettingsEditor/GalvoSpecificCutSettings/>
- V7 Infineon, EZ-USB firmware download: <https://community.infineon.com/t5/Knowledge-Base-Articles/Examples-showing-how-to-download-firmware-to-a-EZ-USB-AN21xx-FX-FX1-FX2-FX2LP/ta-p/253105>; fxload source: <https://sources.debian.org/src/fxload/0.0.20081013-3/ezusb.c>
- V8 NETSOL S6R1616V1M, distributor listing (16 Mbit, 1M × 16): <https://gb.profusion.uk/uk/s6r1616v1m-xi10>
- F1 CON4 pins and port numbers: <https://forum.lightburnsoftware.com/t/adding-a-foot-pedal-trigger/192425>
- F2 Oscillator on at connect, leak handle: <https://forum.lightburnsoftware.com/t/lightburn-is-turning-on-laser-at-startup/100915>
- F3 Door input finishes the vector: <https://forum.lightburnsoftware.com/t/cloudray-enclosure-interlock-unsafe/178336>
- F4 Clone board IDs and the loader: <https://forum.lightburnsoftware.com/t/ezcad-2-compactible-clone-board/78198>
- F5 B4 on Linux: <https://forum.lightburnsoftware.com/t/linux-commarker-b4-setup-in-lightburn/132122>
- F6 Pedal on port 14: <https://forum.lightburnsoftware.com/t/galvo-foot-pedal-enabling/71734>
- F7 Start input polarity differs by board (LightBurn staff): <https://forum.lightburnsoftware.com/t/fiber-laser-when-framing-it-starts-the-engraving-and-runs-continuous/72141>
- F8 Delay values in practice: <https://forum.lightburnsoftware.com/t/tc-parameters-dont-seem-to-do-anything-in-my-galvo-laser/159725>
- F9 Open MO delay: <https://forum.lightburnsoftware.com/t/what-is-open-mo-delay-really/172275>
- F10 Laser fired at power-on: <https://forum.lightburnsoftware.com/t/i-need-some-help-my-laser-fires-when-the-frame-button-is-clicked/72990>
- F11 B4 20W minimum output: <https://forum.lightburnsoftware.com/t/commarker-b4-20w-fiber-unable-to-lower-power-to-zero/189707>

Not reached: the shared web-search allowance ran out before I could look for MAX Photonics interface documents or the B4 20W's source brand. JCZ's SDK manual (on Scribd) and ComMarker's own pedal article returned no readable text.

## Not settled

1. The B4's source: brand, frequency range, and whether a high red line blocks emission as on JPT.
2. The pedal's input bit and polarity on the B4, and whether ReMark is wired to anything.
3. Whether a running list survives USB loss (expected: yes), and what the outputs do at power-up before any host connects.
4. Whether `StopExecute` drops the gate in mid-vector, and how fast.
5. What `EnableLaser`, `DisableLaser` and the EMSTOP pin do.
6. Speed tick (1.00 or 1.28 ms), jump-delay unit, and whether the polygon delay follows the angle word.
7. Opcode 0x0003 against 0x0040 at init; `SetControlMode(1)` after `ExecuteList`; output bit 0; status bits 0x0200 and 0x0002; the reply to `Fiber_GetStMO_AP`.
8. How much of the 2 MB RAM the firmware uses for the list.
9. Whether `listWaitForInput` works, as a board-side pedal gate for defence in depth.
10. The bit order of LASERST0–3 against pins 11, 12, 16, 21.
