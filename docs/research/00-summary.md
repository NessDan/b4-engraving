# 00 · Research summary: what the eleven reports established, and how far to trust them

Written 2026-11-15 from the eleven reports in this folder, read in full. It adds no knowledge of its own. Where it says a report is wrong, it gives the reason.

**Read this first.**
- Nothing in any report was tested on the B4 or on the Pi. All of it comes from source code, documents, forum posts, and two recordings of EZCAD2's USB traffic.
- Both USB recordings are of **one machine**: Bryce Schroeder's LMCV4-FIBER-M board with a 20 W Q-switched source. They are not of a B4. Reports call them CAP, `blobs` or `pcap`.
- Eight reports end with an "Independent verification" section by a second agent. Its findings override the report's own text (section 4). Reports 03, 05 and 07 were never checked, but the station code already leans on them (section 5).
- Every verifier had no web search left. They could only re-read pages the report already cited.

## 1. The reports at a glance

"Verified" gives the second agent's count: confirmed, partly confirmed, refuted.

| # | Title | Question it answers | Verified? | Most important findings |
|---|---|---|---|---|
| 01 | galvoplotter 0.2.0 | What does the galvoplotter library send to the laser, what are its bugs, and how can it be used safely? | Yes: 17, 3, 0 | Copy its five `galvo/` files into the repo; never `pip install` it (its `examples/mark_square.py` marks a square on import if a `default.json` is present). Its USB layer hides failures, so replace it with a strict one. `marking_configuration()` opens the oscillator at once with a realtime `Fiber_SetMo(1)`: that is the arming point. Its waits have no timeout and `wait_for_input()` fails open. |
| 02 | MeerK40t `balormk` driver | How does the mature MeerK40t driver do it, and what does galvoplotter lack? | Yes: 15, 5, 0 | 88 methods are identical in the two; port MeerK40t's fixes (polygon delay ÷ 10, send lock, abort clears pause, end delay). The pedal is an input bit that software polls; MeerK40t has no mode where the pedal starts a job. A B4 20W still marked at 0 % power (ComMarker: 1–10 % floor). Axes need a swap. |
| 03 | BJJCZ LMC protocol and hardware interface | What is on the wire and on the connectors: opcodes, status bits, lists, inputs and outputs, source signals? | **No** | The board runs whatever list it is sent; the pedal rule exists only in our software. No watchdog: a started list runs to its end with the Pi dead. EZCAD2 switches the oscillator inside the list with 0x8021. One speed count may be 1.28 ms, not 1 ms, so galvoplotter would run at 78 % of the asked speed. |
| 04 | ComMarker B4 20W | What do the vendor and owners say about this machine: source, lenses, settings, ports, Linux? | Yes: 17, 3, 0 | First guess for the 110 lens is a 125 mm field (524.3 units per mm). "Galvo 2 is X". ComMarker's LightBurn picture has pedal 14 High and door 15 Low, but it is a B6 MOPA profile. The emergency stop takes the board off USB. The head has a "Mark" button nobody documents. |
| 05 | EZCAD2 `markcfg7` and `.cor` files | What is in the machine's config and correction files, and how should an importer read them? | **No** | `markcfg7` is plain `KEY=VALUE` text; `FIELDSIZE`, `GALVOX` and `STARTMARKPORT` matter. It holds no pen timing. `.cor` has two layouts, 68,128 and 33,836 bytes; read strictly. Scale must come from a real mark, not the red dot. |
| 06 | Marking dyed anodized aluminium | Which settings and test grids should the first marks on gold and black anodizing use? | Yes: 12, 8, 0 | Starting profiles: gold 50 %, 1200 mm/s, 45 kHz, 0.04 mm; black 40 %, 1500 mm/s, 45 kHz, 0.04 mm (placeholders). Limits: 30–60 kHz, 10 % power floor, dose cap 1.0 J/mm². Expect no dark mark on gold from this source. Gold fades because the mark is matte and gold is a mirror. |
| 07 | Geometry pipeline | How does SVG artwork become galvo hatch lines? | **No** | The draft design holds up. The end-plate artwork uses white knock-outs that the contract would ignore. 0.001 mm seams in the QR code let hatch lines burn inside modules. svgelements shifts by 0.5 mm and turns unknown paints black. Start unidirectional at 45°; preview the window plus the job's hull. |
| 08 | Raspberry Pi platform | How should the Pi be set up: GPIO, display, service sandbox, USB, reliability? | Yes: 16, 4, 0 | gpiozero on lgpio from apt, venv with `--system-site-packages`. A fixed service user; the USB node `root:laser 0660`, not `0666`. Several sandbox options break USB or GPIO. "No listening sockets" needs a syscall filter (plus the io_uring calls), the bind filter and nftables. Logs vanish at reboot by default. |
| 09 | Optional remote queue backend | How should an optional job queue and device API be built? | Yes: 15, 5, 0 | Any remote backend is a mailbox only: no start call, no laser settings. Bearer token, only its SHA-256 stored server-side. The station sends an explicit `User-Agent` (some proxies/WAFs block Python's default `urllib` header). |
| 10 | Safety engineering | How is the pedal-gated station made safe, and what can software not do? | Yes: 18, 2, 0 | Software's one job is never to emit unasked. Compile, verify and hash the bytes; send them through one small transmitter (SafeLink) with opcode allow-lists and a single-use pedal permit. Two presses and a 2 s warning. ReMark can replay the board's memory, so leave a harmless list on every exit. Never pause. |
| 11 | Prior art and alternatives | Which software options exist, and has anyone done this before? | Yes: 15, 4, 0, 1 unverifiable | Choose vendored galvoplotter under our own service; MeerK40t is the second opinion and fallback; Windows last. Nobody was found driving a BJJCZ galvo from a Pi. A newer board (FBLI-B-LV7) may frame but not fire. LightBurn's UDP control has no authentication. |

## 2. What the reports agree is unknown until the real machine is tested

Merged from all eleven. Each line names where it is raised. "(v)" means the verification section of that report.

**Which machine we have**
1. USB ID at power-on: `9588:9899` (go) or `9588:9980` (firmware upload first). 01 §14.1; 02 §10.1; 03 §8.1 and "Not settled"; 04 rec 9; 08 open 9; 11 §6 and §7.
2. Which controller board the B4 carries (the 2015 LMCV4-FIBER-M of the recordings, a later revision, or the 2025 FBLI-B-LV7 that may frame but not fire). 03 rec 3; 04 (v) C3; 11 item 8, §7.
3. Whether galvoplotter (or MeerK40t) makes this B4's source fire at all. 11 §7; 04 §6.
4. The source's brand and model (MAX MFP-20X or Raycus), its frequency range, and whether its pin table matches ("low or open means off" is unread for MAX). 03 "Not settled" 1; 04 §1 and (v) C9; 06 open 1; 10 §11 and (v) C12.
5. What the emergency stop cuts, and whether the B4 has a key switch or emission lamp. 04 §7; 01 §14.2; 10 §11.

**Pedal and inputs**
6. The pedal's input bit (14, 15, 2 or 4 are all named somewhere) and which level means pressed. 01 §14.2; 02 §10.2; 03 "Not settled" 2; 04 checks 4; 05 §5.3; 10 rec 5, T0; 11 item 4.
7. Whether the pedal, or the head's "Mark" button, is wired to ReMark, which makes the board repeat its cached list with no computer. 01 §14.3; 03 rec 4; 04 checks 6; 10 T1 and (v) items 1-2; 11 (v) C04.
8. What the head's "Mark" button is wired to. 04 §4; 10 (v) item 1.
9. The resting input word, and the "normal" pattern of bits 0-3 (the source's alarm lines) and their order. 03 §8.3 and "Not settled" 10; 02 (v) tests 1; 10 (v) item 4.
10. Whether `listWaitForInput` (0x8022) can make the board itself wait for the pedal. 01 §9; 02 (v) item 9; 03 "Not settled" 9; 11 §7.
11. The `ReadPort` round trip and its jitter on the Pi. 10 (v) item 10; 01 (v) item 11.

**Outputs, red dot, field**
12. Which output bit drives the red pointer (8 or 4), and whether the pointer is simply always on. 01 §14.4; 02 §10.3; 03 §8.4; 04 (v) item 6; 05 §5.3; 10 §11.
13. What output bit 0 does. 01 §14.8; 02 §10.3; 03 "Not settled" 7; 10 §11.
14. Axis swap and flips. 01 §14.4; 02 §10.4; 04 rec 4; 05 rec 4; 07 §10.
15. Field size (110 or 125 mm), and whether our `jcz11.cor` parses (size, label, scale). 01 §14.6; 02 §10.9; 04 rec 3 and (v) item 1; 05 "Not settled" 1; 11 §7.
16. Scale on each axis separately, measured on a real mark. 02 (v) C13; 05 §3.2 and §5.3; 07 §10.
17. The red dot's offset and scale against the beam. 02 §10.5; 05 rec 3; 07 open 7.
18. Contents of our own `markcfg7`, and whether `MarkParam.lib` is on the stick. 04 checks 1; 05 "Not settled" 1.

**Protocol and timing**
19. Speed tick: 1.00 or 1.28 ms per count. 03 "Not settled" 6; 06 open 10 and (v) item 2.
20. Jump-delay unit. 02 §10.7; 03 "Not settled" 6; 05 "Not settled" 6.
21. Polygon delay: 100 or 10 on the wire, and whether it acts only through the angle word. 01 §14.7; 02 §10.6 and (v) item 6; 03 "Not settled" 6.
22. Whether 0x8000 in the laser-on delay's second word means negative. 02 (v) C19; 05 "Not settled" 6.
23. `0x0003` against `0x0040` at init; `SetControlMode(1)` after `ExecuteList`. 01 §14.8 and (v) item 6; 02 (v) tests 5; 03 "Not settled" 7.
24. Status bits 0x0200 and 0x0002; what `Fiber_GetStMO_AP` and `GetMarkTime` return. 02 §10.12; 03 "Not settled" 7; 10 T-list.
25. Status on the B4 when idle, previewing and marking; whether BUSY is set in the `ExecuteList` reply. 02 §10.8 and (v) C16.
26. Whether a running list survives a USB pull, a Pi crash or a USB port reset, and what the outputs do at power-up before any host. 01 §14.5; 02 §10.11; 03 "Not settled" 3; 08 open 8; 10 §3, T4, T7; 11 (v) item 9.
27. Buffer underrun: what happens if the host is late with a packet; how much RAM holds the list. 01 §6, §14.5; 03 "Not settled" 8; 10 §3.
28. Whether `StopExecute` (abort) drops the beam mid-vector, and how fast; whether the dummy packet after abort is needed; MO-off before or after `StopExecute`. 01 §13(c), §14.5; 03 "Not settled" 4; 10 T6 and (v) item 11.
29. What `EnableLaser`, `DisableLaser` and the EMSTOP pin do; whether `DisableLaser` blocks a mark. 01 §14.7; 03 "Not settled" 5; 10 §8.
30. Whether the board obeys an in-list `listFiberOpenMO(0)` at the end of a list. 01 (v) item 5; 02 (v) tests 4; 10 §11.
31. Whether anything marks between shapes while the oscillator stays on across jumps. 02 §10.10.

**Marking results**
32. Whether the Pi's numbers mark the same as EZCAD2's (speed, power, power map below 20 %). 05 "Not settled" 7; 06 open 10, grid X.
33. Real line width, focus height, and the white window on gold and on black; whether gold needs more dose. 06 open 3-4; 07 open 4.
34. Whether any setting makes a mark darker than gold at every angle. 06 open 5-6.
35. Whether the white mark leaves the oxide (multimeter test) or is bare metal. 06 (v) C5, item 8.
36. Unidirectional against bidirectional hatching, and the delays this head needs. 06 open 9; 07 open 6.
37. Whether the 0.15–0.20 mm logo linework survives on gold. 07 open 4.
38. Whether a low power value from the Pi emits (the 1–10 % floor). 06 (v) C15.

**The Pi, not the laser**
39. Kernel branch; whether `SocketBindDeny` is enforced (needs `libbpf1`); whether lgpio or numpy need a blocked system call; Wi-Fi power saving; gpiozero (must be 2.0 or later) and lgpio versions; GPIO power-on pull states; `needrestart`. 08 open 1-7, 10, and (v) extra checks.
40. Hatch run time on a Pi 4; `pyexpat.EXPAT_VERSION`. 07 open 8.
41. Whether libusb sees a newly attached laser inside `PrivateNetwork=yes`. 10 §2.

**The backend, untested until the first deploy** (09 "Not settled" and (v) tests): whether Access can protect a path on a `workers.dev` hostname; whether the station's HTTP client gets a 403 (error 1010); a 1 MB artwork as a bound D1 parameter; the domain's mail (MX) records; `checkProfile()` CPU time against the 10 ms limit.

## 3. Where reports contradict each other or their own verification

Each item gives both statements and where they are, then what a verification section supports. "My note" marks this summary's own reasoning, drawn only from the reports. Cases where a verifier overturned its own report and no other report is involved are listed in section 4 instead.

### Pedal, inputs and connector pins

1. **Which CON4 pin is input 15.** 03 §3.1: GIN15 is **CON4 pin 9**; OUT4 and OUT5 are pins 2 and 10. Against it: 01 §9 and 01 (v) C14 ("CON4 pin 2 is GIN15", checked against the manual), 04 (v) C3 (pin 2), 10 §10 ("pin 2 is IN15"), 11 (v) C05 (pins 1 and 2). **10 (v) C4 settles it for pin 9:** the 2015 manual prints pin 2 for GIN15 *and* for OUT4/OUT5; the 2020 manual gives GIN15 = pin 9 and OUT4/OUT5 = pins 2 and 10, and a forum user confirms pin 9. Pin 2 is a TTL output, and both manuals warn that grounding one can damage the board. Do not ground pin 2.
2. **What an unpressed input reads.** 04 (v) item 4 guesses an input with nothing wired reads 0 and a pressed switch reads 1, so "expect bits 14 and 15 both 0 at rest" (rated low). 03 §3.1, 10 rec 5 and 11 (v) C05: inputs are switches to ground, pulled up, so rest = 1 and pressed = 0. The recordings show `0xFFFA` at rest, bits 14 and 15 set (01 (v) C13, 02 (v) C4, 10 (v) C4, 11 (v) C05). 10 (v) C4 says the recording "is the only wire-level evidence". My note: 04's verifier reasoned from other brands' LightBurn settings; the recording is of this board family, so it outweighs the guess, though it is not a B4.
3. **Pressed level.** MeerK40t: pressed = low (02 §3.2). Balor's code and the EZCAD2 manual ("high level"): pressed = high (02 §3.2, 04 §3.3, 11 item 4). 04 §3.3 also counts ComMarker's screenshot (Start Marking "High") and LightBurn's "most boards use High". 02 (v) C4, 10 (v) C4 and 11 (v) C05 call Balor's test weak evidence (no caller, and it would fire at once on its own board). No verifier settles it; all say measure. My note: "high" in EZCAD2 and LightBurn may be a logical setting, not the wire level; no report shows which.
4. **Which bit is the pedal.** 01 §9 lists 15 and "IN2" and omits 14. 01 (v) C14 adds 14 (ComMarker's picture, two owners). 04 rec 1: probably 14. 05 §1.2: sample B has 14, sample A has 4. 02 (v) C4: on the B4, bit 15 may be the door input. 03 rec 3: "the only free inputs are bit 14 and bit 15" on the -M board. My note: sample A (port 4, door 6) is an SPI machine on another board, which 03's statement does not cover. No verifier settles the bit.
5. **Two verifiers describe the same recording differently.** 02 (v) C4: "all 834 `ReadPort` replies are `0000 FFFA 0000 0220`", so the status never changed. 01 (v) C13: the same 834 replies have status 0x0220 (366), 0x0224 (460), 0x0204 (7) and 0x0200 (1). Both cannot be right. My note: 01 (v)'s counts fit 03 §3.3 (about 150 `ReadPort` polls between packets *during* a preview, when BUSY is set) and 10 §10; 02 (v) probably reported word 1 and generalised. 11 (v) C03's "all 106 ReadPort replies are `0000 fffa 0000 0220`" is about the other recording (`pcap`), where all reads were at idle.
6. **"The pedal is not a hardware trigger; software is the only gate."** 02 rec 4 ("high confidence"), 03 rec 1, 04 rec 2, 11 item 2 ("the power switch and emergency stop are the only hardware barrier"). Against: 04 (v) C4 (EZCAD2 has an undocumented "Enable use hard input signal" box), 11 (v) C04 and 10 rec 4 (the ReMark input repeats the board's cached list with no computer), 02 §3.2 and 10 (v) C20 (MeerK40t's `input_operation_hardware` makes the board itself wait for an input). Verification supports the caution: every program *reads* the pedal in software, but the board has at least one path that does not need a host.

### Commands, units and recordings

7. **Unit of `GetMarkTime`.** 03 §1.2 and 01 (v) item 7: 10 µs per count (0x5872 = 22,642 = 226.42 ms, equal to the measured busy time). 02 (v) item 7: 0x0002D898 for one small square, "plausibly microseconds". 01 (v) supports 10 µs with a measured match; 02 (v) gives no measurement.
8. **Putting "oscillator on" inside the list.** 10 §2 allows list opcode `0x8021` in ENGRAVING with no value stated. 02 (v) item 2 and 10 (v) item 3: allow `0x8021` with value 0 only; never let a list open MO, because a replayed list would then fire by itself. 11 (v) item 3 and 03 §1.4: EZCAD2 opens MO in the list, so try that first if the B4 traces but does not mark. Verification (two sections) supports value 0 only in normal use.
9. **Output bit 0 while marking.** 10 §2 allows `WritePort(0x0001)` in ENGRAVING, and galvoplotter and MeerK40t set bit 0 for the whole job (01 §5, 02 §4). 03 §1.4 item 4, 01 (v) item 9 and 10 (v) C18: EZCAD2 never sets bit 0, so it is not needed for marking on the recorded board. Verification supports leaving it clear until a test shows a need.
10. **What galvoplotter does when USB fails.** 01 §3: a packet that timed out part-way is "sent again in full". 02 §2.2 and 11 §1a: −1 reads as BUSY, so `wait_idle()` never ends. 03 §1.1, 10 rec 2 and 11 §1a: "retries up to four times". 08 rec 12: it "cannot tell that the laser went away". The verifiers agree on a different picture: a partial write is *not* an error and the truncated packet counts as sent (01 (v) C04); with the board gone there is one close and one failed open, then an exception after about 5.7–6 s, so waits end (02 (v) C9, 10 (v) C5); with the board still listed but transfers failing, it resets and re-sends up to four times and then returns only −1 tuples, never an exception (10 (v) C5); it notices an unplug on its next command (08 (v) C15). 01 (v) C08 adds that after one failed read `wait_ready()` returns at once.
11. **`wait_for_input()`.** 01 bug 1, 02 D8, 04 §4, 10 rec 2 and 11 §1a: it "cannot work" and raises. 01 (v) C13, 02 (v) C3, 10 (v) C8 and 11 (v) C03: on a controller that has not connected yet it skips the wait and calls `marking_configuration()`, which opens MO. It fails open. Verification supports "fails open". Delete it.
12. **The red pointer.** 04 §3.3: bit 8, "high for the bit". 05 §1.2: `REDLIGHTOUTPORT=-1` is normal on fibre machines; treat as bit 8. Galvoplotter's sample settings say 4 (01 §5, 02 §9). 04 (v) item 6: a review of the B4 60W MOPA says the pointer is a separate diode that "remains on continuously", so bit 8 may do nothing. 10 (v) item 8: bit 4 is OUT4 on this board, not the red dot. Unsettled; the verifiers add caution.
13. **The source's frequency floor and pulse data.** 01 §11: "Raycus 20 W Q-switched manuals give 20-60 kHz". 04 §1 table (reseller page): Raycus P20QE 20–60 kHz, 90–130 ns, "1 mJ max". Against: 06 §2.1 (both Raycus manuals: 30–60 kHz, 120–150 ns, 0.66 mJ at 30 kHz), 03 §4.1 (P20QS 30–60 kHz, P30QS 40–60), 01 (v) item 7 (P20QE 30–60). 06 (v) C2 confirms the manuals and explains the 20: that guide's general caution covers the 10 W model, and the reseller table says 20–60. Verification supports 30–60 kHz for both Raycus 20 W models. **My note, a further conflict:** 03's header and 10 (v) item 4 say the recorded machine has a Raycus RFL-P20QS, yet the recording ran at 20 kHz (03 §1.4 and §5: QSwitchPeriod 1000; 05 §4: 20 kHz = 0x03E8), below that model's stated 30 kHz floor. Either the source is not a P20QS, or the floor is not enforced. Either way the recordings do not prove 20 kHz safe for our source.
14. **The sign of the laser-on delay.** 03 §5 table: EZCAD2's default pen was −100 µs ("`LaserOnDelay 100/0x8000`"). 02 (v) C19 and 05 §4: Balor's notes never say what EZCAD2 showed on screen, so "0x8000 means negative" is MeerK40t's reading, unproven. 02 (v) supports "unproven". Separately, ComMarker's two screenshots disagree: −300 (EzCad2.14.11, default pen) against +300 (EzCad2.9.4, a photo pen) (04 §3.2); 04 (v) C14 finds a third picture with −300. Library defaults are +100.
15. **Speed conversion.** 03 §5: one speed count is one galvo unit per 1.28 ms, so galvoplotter and MeerK40t move at 78 % of the asked speed and "burn hotter". 05 rec 12 and §4 table: galvoplotter's speed conversion "match[es] EZCAD2's own traffic", rated High. Neither report was verified. 06 (v) item 2 recomputed 03's six speed pairs and found 1.28 fits all six within one count, and notes **the station already uses 1.28** (`model.py` L217-219). **My note:** 05's own figures also clash with 03's scale. 05 §3.2 calls the correction table's ±983 and ±1,654 units "about 1.9 and 3.3 mm on that machine" (roughly 500 units per mm); 03 §5 gives that machine 397.5 and 375.7 units per mm, at which those offsets would be about 2.6 and 4.2 mm. The tick test in 03 §8 (item 5) settles both.
16. **Are pen delays in `markcfg7`?** 04 §3.1: jump speed, jump delays and the four TC delays "come in with `markcfg7`". 05 §1.3: neither sample file has any such key; they are pen parameters in `MarkParam.lib`. 05 says so explicitly. Not verified either way; our own stick settles it.

### Field, scale and geometry

17. **Field size of the 110 mm lens.** 02 rec 9: "a 110 mm field is 595.8" (MeerK40t's default). 04 rec 3 and 05 rec 2: 125 mm, 524.29 units per mm. 02 (v) C13: 595.8 is a nominal default, not a B4 value; the B4 note says 125. 04 (v) C5 and item 2: ComMarker's own pictures show 100, 110, 125 and 150 mm, so they settle nothing. 05 rec 2: the station's `field_size_mm` defaults to 110.0. Verification supports 125 as the first guess, from the `.cor` header or `FIELDSIZE`, then a measured mark.
18. **Can the red dot measure scale?** 02 (v) tests 2: trace a 73 × 43 mm rectangle in red and measure both sides "before anything is marked". 04 checks 5: a red-light 50.00 mm square "to settle scale". Against: 05 rec 3 (EZCAD2 and LightBurn keep a separate red-dot scale; B4 profiles show 1.010–1.037 and offsets of −0.70 and −1.50 mm, so a red-dot scale bakes in 1–4 % error) and 07 §7 ("the red dot is not the beam"). Neither 03 nor 05 nor 07 was verified, and no verifier addressed this. My note: 05 and 07 cite the vendors' own separate red-dot settings; scale should come from a real mark.
19. **What frequency band to enforce.** 04 rec 6: validate 20–200 kHz, prefer 30–60. 05 rec 9 and §5.2 step 10: 27–60 kHz, "per ComMarker". 06 rec 2: 30–60 kHz. The station holds two bands: `PlanLimits` 30–60 and `ControllerSettings` 20–100, and only the second is in the trusted verifier (06 (v) C4 and item 1). 10 (v) item 7: take both limits from the nameplate. Verification supports 30–60 for a Raycus, 27.7–62.5 for a MAX, set in the trusted verifier.
20. **Unit of the first pulse killer.** 02 §4 table: `first_pulse_killer` 200, unit µs (MeerK40t's label). 05 §4 and §6 item 5: EZCAD2 showed 40 µs for the same wire value of 200. Neither verified. My note: 05 cites what EZCAD2 displayed; 02 cites a label. 03 §4.2 thinks it does nothing on a fibre source anyway.
21. **USB permissions.** 02 §7 cites MeerK40t's `MODE="0666"` rule; 04 §6 calls the owner's `0666` rule "the one already in our Pi guide". 08 §4: group `laser`, mode `0660`. 10 §2: owned by the laser service user only, mode `0600`. 08 (v) C12 and 11 (v) item 6 support restricting it, and 08 (v) C12 warns that the guide's old `99-lmc.rules` with `0666` would override the new rule. The guide needs updating.
22. **Width of the face.** When using a physical jig around a multi-piece workpiece (for example an 80 mm main body plus two 1.5 mm end plates), distinguish the datum face from the overall part width so scale margins and jig stops stay aligned with the engrave window.
23. **Hatch direction.** 06 §2.4: first value "alternating"; one-way only if line ends look like a zipper. 07 rec 4 and §5: start unidirectional, because untuned delays show as a comb on both edges when lines alternate. Neither verifier addressed it.
24. **Thinnest line.** 06 rec 7 and §4 recommend 0.3 mm minimum feature width on anodized gold; finer 0.15–0.20 mm vector linework should be verified on a test grid before committing to a production preset.
25. **Job time.** 06 §7: a typical design is about 15 s, a full face about 70 s, with 0.5–1 ms overhead per line and no jump travel counted. 07 §5: the revision B top takes 44 s at 0.03 mm (26 s at 0.05 mm), and jump travel is the largest part (93 m at 4000 mm/s). 06 (v) C13 confirms 06's sums but not the model. My note: both agree jobs are well under the 300 s limit; 06's figures leave out jumps.
26. **Spot size.** 06 §2.2: about 47 µm (33–59). 07 §4 and §10 set its thresholds against "an assumed 40 µm spot". 04 §2: comparable lenses list 30–32 µm; expect a 0.04–0.05 mm line. Only 06 was verified (C11 reproduced 47.3 µm). Measure the line on the first grid.
27. **What the hidden logo layers would do.** 07 §1: a reader that ignores `display:none` would paint the white copy over the black and *erase* the wordmark. 09 §8: a parser that ignores CSS would *burn* the wordmark five times. 09 (v) C15: a union of paths would hide the mistake; a path-by-path engraver would burn it five times. My note: both are right under different rules; with 07's "white subtracts" rule, 07's outcome applies.

### The station's software design

28. **One service or two.** 08 §3: one user `engraver` that has both HTTPS out and the USB device. 10 R23: a fetcher with network and no USB, and a laser service with USB and no IP socket. The contracts now follow 10, with `PrivateNetwork=yes` on the station service (09 (v) C1). But 10 §2 warns that libusb may not learn about newly attached devices inside a private network namespace and says "test before using it", and 08 (v) C7 confirms libusb needs a netlink udev monitor to start. My note: no report shows `PrivateNetwork=yes` working with libusb hot-plug; test it on the Pi.
29. **Which fields a job may carry.** 10 H11: a job has "id, attempt, color and artwork only; any other field rejects the job". 09 and `device-api.md`: a job also carries `kind`, `label` and `order_ref` (09 §2, (v) C1). 09 (v) C1: `kind` comes from the network and decides whether a `test` job skips the calibration gate, so the gate must depend on a local setting instead.
30. **Leases.** 11 rec 11 and §5: "Lease with expiry and heartbeat for delivery". 09 rec 5 and §3: with one station, time-based leases "add a failure mode and protect against nothing"; use `have`, acknowledged event ids and the attempt number. Neither verifier addressed the other. Both agree an interrupted engraving is never retried automatically.
31. **Python packages from apt.** 08 rec 2: "All Python dependencies can come from apt." 08 (v) item 2: `station/pyproject.toml` needs `gpiozero>=2.0` and `svgelements>=1.9.6`; trixie has 1.6.2 and 1.7.2. 07 §3 and §6 also say to take svgelements from PyPI or vendor it. Verification supports a pinned PyPI lock file for these.
32. **Poll interval.** 09 §9: 10 s while a job is sent or engraving. 09 (v) item 10: `device-api.md` clamps to 15 s, and fast polling while a job waits for days is wasteful.

### Hardware reports from the forums

33. **The B4 on Linux.** 02 §7: the owner "never got LightBurn on Linux to connect". 02 (v) C17, 04 (v) C10 and 11 (v) C12: he etched steel as root on 2024-03-27 and solved permissions with a udev rule on 2024-04-15; the machine is a B4 **30W MOPA**, not a 20W. Verification supports "it worked".
34. **The B4 20W's source brand.** 04 §1: MAX or Raycus "depending on the batch". 04 (v) C9: Raycus rests on one sentence that reads like a software setting; MAX is documented. Read the nameplate.

## 4. Corrections made by the verifiers

No verifier refuted a claim outright. These are the statements a verification section overturned or narrowed. Quote the corrected version, not the old one. Items already explained in section 3 are listed by number only.

**01 · galvoplotter**
- A partial USB write is not retried; it is silently counted as sent (C04). Section 3, item 10.
- `wait_for_input()` fails open (C13). Section 3, item 11.
- EZCAD2 did **not** re-send `ExecuteList` after a marking packet; it sent it once, after the second packet, then `SetControlMode(1)` (C09). `blobs:7339` is a fragment Balor replays.
- Polygon delay is no longer a tie: EZCAD2 sends `000A` for 100 µs, so use value ÷ 10 (C18).
- Add input 14 to the pedal candidates; "IN2" may only be the EZCAD2 manual's syntax example (C14).
- Not every command repeats old reply data: `EnableZ` answers `0000 0000` (C03).
- One of the two "USB drop" forum threads does not name the controller (item 6).
- Raycus P20QE is 30–60 kHz, not 20–60 (item 7). Section 3, item 13.
- Missed: a USB error during the correction upload becomes "no table" under a strict transport, because `USBError` is an `OSError` (item 3); `disconnect()` lets a stock transport back in (item 4); end every marking list with `listFiberOpenMO(0)` (item 5).

**02 · MeerK40t**
- 35 commits is a floor (GitHub shows 35 per page). MeerK40t's controller *can* be vendored with a stand-in `service` object; it is only more work (C1).
- `wait_for_input` fails open (C3).
- Balor is weak evidence for "pressed reads 1"; 15 is a library default, not a B4 fact, and may be the B4's door input (C4).
- MeerK40t's merged pedal thread treats a pedal already "pressed" at the first poll as a press; when its Input wait ends by abort it still calls `program_mode()` and arms; `input_passes_required = 3` is four back-to-back reads, a few milliseconds, so debounce by time (C5).
- galvoplotter's spooler has three more faults: abort blocks behind a paused job; any other exception kills the spooler for good; after `ConnectionRefusedError` it re-runs the job from its first line, so a half-marked part is marked again (C7).
- A swapped reply can read as a pedal press (`0x4C02` has bit 15 clear) (C8).
- Waits: section 3, item 10 (C9). A missing udev rule looks the same as "laser off" (C10).
- MeerK40t's "full" preview traces each element's convex hull, not its outline; galvoplotter sends jump delay 8 in preview where EZCAD2 sends 0 (C11).
- Scale: 595.8 is a nominal default; the B4 is probably 524; the two axes differed by 5.8 % on Bryce's machine; a 13 % error uses all the design margin (C13). Section 3, items 17 and 22.
- A truncated `.cor` raises `struct.error`; a file in an unknown layout is read silently as the old format (C14).
- Paused status 0x0228 has BUSY clear, so `wait_idle()` returns during a pause (C16).
- The Linux forum machine is a B4 30W MOPA and it did mark (C17). Section 3, item 33.
- "Negative on-delay = magnitude + 0x8000" is MeerK40t's reading, not Balor's notes (C19).
- 0x0003 against 0x0040 at init is a real difference to try, not "low concern" (C20).

**04 · ComMarker B4**
- The pedal-14 / door-15 picture is a B6 MOPA profile, with "Require full pulse" on: a hint, not a fact (C1).
- The 2015 manual says GIN15 is "referenced to ground", not explicitly "switch to ground" (C3). Its pin is in section 3, item 1.
- "Not a hardware trigger" is not proven (C4). Section 3, item 6.
- ComMarker's B4 LightBurn article contradicts itself (100 mm, "Galvo 1 is X: Yes", 1–20 kHz in one picture; 125 mm in the next) (C5).
- Nobody in the 125 mm thread measured a mark (C6). The 110.00 mm EZCAD2 screenshot is weak evidence (C7).
- Raycus in a 20W is unproven (C9).
- The emergency stop powers the machine off; expect a cold start (C11).
- A failed read (−1 in every word) reads as a pedal press (C13).
- −300 µs for Start TC has a third ComMarker picture behind it; galvoplotter's `delay_end` is used only by `dwell()` (C14).
- Missed: ComMarker's pictures settle nothing for our unit (item 2); a B6 profile shows jump speed 4000 mm/s and jump delay 500 µs (item 3); the red pointer may be always on (item 6); **the first galvoplotter command is not read-only**: it runs the full init, so goggles on from the first command (item 7); ComMarker sells a $1,000 SDK conversion to a BSL DBK21B board (item 8).

**06 · Anodized marking**
- The limits it asked for are now in the contract, but only in the untrusted planner; the trusted verifier still allows 20–100 kHz and has no power floor or energy cap (C4, item 1).
- "Bright white means the oxide is still there" is a hypothesis; the white mark may be bare metal. Test with a multimeter (C5, item 8).
- The two recipes differ by about a factor of two at their middles, not "two to four" (C6).
- "Only a MOPA" makes dark marks is true among desktop fibre lasers only; 100–500 kHz is practice, not a requirement; pulse length is what matters (C8).
- "Fading cannot be removed by settings" says more than one sample shows (C9).
- Focus tolerance: aim for **±0.3 mm**, not ±0.5 mm (C11).
- Two grid blocks made as two jobs need **74 mm**: they fit the 76 mm window, not the 73 mm design area (C12).
- AMADA's second pass is not faster. The matching in-band pass is **60 kHz at about a third of the power (25–30 %) and a third of the speed (400–600 mm/s)**, not "60 kHz at double speed" (C17).
- ComMarker's 0.15 mm minimum line width was not confirmed (C19).
- **Design item 6 is wrong:** the grid contract can make G1 and block A of G2 only; not two-pass cells, grid D, the focus ladder, coupon C or X (item 6).
- Missed: ComMarker's own first test runs at 20 kHz, below the 30 kHz floor (item 3); Raycus says the pulse train must never pause more than 100 µs while enabled, wait a minute after power-on, and stop marking before switching off (item 4); make the 5 ms frequency-change rule a verifier rule (item 5); grid labels will not read on gold (item 7); a non-telecentric lens sends reflections up to 13° off vertical (item 9); the fastest G1 rows dose more than the table says (item 10).

**08 · Raspberry Pi**
- The package lists are not the whole image; `rpi-usb-gadget` is also in it (C1, item 4).
- Add `WorkingDirectory=%t/engraver` for lgpio (C4).
- The LED freezes only on a signal (SIGTERM without handler, SIGKILL, watchdog abort), not on a normal exit (C5).
- `ProtectClock=yes` alone does **not** close the device list in systemd 257; the unit is still right because it sets `DevicePolicy=closed` (C6).
- The error from `ProcSubset=pid` is a `FileNotFoundError`, not `PinUnknownPi` (C8).
- No-listening-sockets: add `io_uring_setup io_uring_enter io_uring_register` to the `~` filter; the real condition for the bind filter is `libbpf.so.1`, not BTF; neither layer stops UDP reception (C9).
- The hardware watchdog is fed by the kernel; a hung kernel is caught in about 15 s (C11).
- The project guide's `99-lmc.rules` with `0666` must go (C12).
- galvoplotter does notice an unplug, on its next command (C15).
- With no display attached there may be no `/dev/fb0` (C17).
- Raspberry Pi Connect is two steps from active (C19). Pull-downs and plug fit under a 3.5 inch display unchecked (C20).
- Missed: the real names are package `laserstation` and entry point `laserstationd` (item 1); version floors (item 2, section 3 item 31); Wi-Fi power saving should be assumed on (item 5).

**09 · Backend**
- `kind` comes from the network and lets a `test` job skip calibration; make the gate local. A stolen token cannot add jobs, but can read queued artwork and post false events (C1).
- Python's default `urllib` user agent is commonly blocked by upstream CDN/WAF rules with HTTP 403, so `net.client` always sets an explicit station `User-Agent`.
- One `db.batch()` for all events of a sync, not one per event; use `ON CONFLICT(event_id) DO NOTHING`, not `OR IGNORE` (C4).
- If Access cannot protect a path on `workers.dev`, keep `/admin` closed and run the admin page locally; never protect the whole Worker (C8).
- The Stripe HMAC key is the whole `whsec_…` string (C11).
- Free email to the owner needs Email Routing, which fails if the domain's MX is elsewhere (C13).
- "A 1 MB bound parameter fits" is still a guess; rows over 100 KB may not survive an SQL export (C14).
- Missed: events for local test jobs will jam the queue on a foreign key (item 2); rule 3 can mark a finished job "interrupted" (item 3); the token hash needs an exact recipe (item 5); the 10 ms CPU limit cannot be tested locally (item 7); one design can be paid twice (item 8).

**10 · Safety engineering**
- **T1 cannot detect ReMark as written**, because stopping the service clears the list and the red dot. Run it from a bare script that leaves the red-dot list in board memory (item 2).
- **The head's "Mark" button** is a second start control the report never mentions (item 1).
- IN15 is CON4 pin 9; pin 2 is an output (C4). Section 3, item 1.
- USB failure behaviour: section 3, item 10 (C5).
- EZCAD2 does not overwrite board memory after a mark job, only on preview stop and quit; its preview stop leaves the red dot on (C2).
- galvoplotter's lighting mode does not stop `mark()` or `dwell()` (C3).
- The power-on incident (72990) fits the power-order warning better than a start input (C15).
- Reflection hazard distance is 13 to 19 m; OD 4 has no margin; ask for a rating that covers Q-switched pulses (C17).
- `WritePort(0x0001)` is not needed in ENGRAVING (C18). Section 3, item 9.
- Power-on order: the Pi first, then the laser (C19, item 5).
- Missed: allow `0x8021` with value 0 only (item 3); arm only while bits 0–3 show the normal pattern (item 4); do not wire a door switch into the laser's mains (item 6); a frequency floor from the nameplate (item 7); a hang needs the systemd watchdog (item 9); the fsync in R22 sits inside the 1 s permit window, so write the journal during the warning (item 10).

**11 · Prior art**
- "Software structure alone keeps the pedal rule" and "the only hardware barrier" are wrong: ReMark (C04, item 1).
- "Same wire code as MeerK40t" holds for opcodes, USB layer and start-up order, not for values (polygon delay, zero delays, first pulse killer); byte logs will differ (C02).
- Only one report says EZCAD2 fires the FBLI-B-LV7 where LightBurn does not; the ComMarker 60 W thread says nothing about EZCAD2 (C13).
- EZCAD2 does have MultiFileMark and server-fed variable text (C18).
- Moonraker's pause-after-each-job is on its configuration page (C20).
- Missed: **section 6's first mark and MeerK40t fallback start emission from a typed command, which the hard rule forbids** (item 5); a stale or bad reply looks like a press, so "full pulse" alone does not protect (item 2); `0666` gives every account the laser (item 6); never run upstream's tests or examples, one fires for 100 ms (item 8); a restarted service can find the board busy (item 9).

**03, 05, 07** had no verifier. See section 5.

## 5. Never verified: the claims in 03, 05 and 07 the project leans on most

These three reports had no second agent. Below are the ten claims in each that the design and the station code lean on most. Each says where it can be checked: in source code (C), in the USB recordings in the Balor repository (R), in the machine's own files (F), or on the machine (M). Where another report or verifier touched the claim, that is noted.

### 03 · LMC protocol and hardware interface

| # | Claim (03's words and numbers) | Where in 03 | Check against |
|---|---|---|---|
| 1 | Framing: a single command is 12 bytes, six little-endian 16-bit words. A reply is 8 bytes, four words, and word 3 is always the status. A list packet is exactly 3,072 bytes, 256 commands, padded with 0x8002. OUT endpoint 0x02, IN endpoint 0x88; 0x01 and 0x81 are EZCAD2's dongle check. | §1.1 | C, R. Reports 01 and 02 and their verifiers agree on all of this. |
| 2 | EZCAD2's start-up sends **0x0003** where galvoplotter sends **0x0040**. Every other init value in galvoplotter equals the recording. | §1.2, §1.4 item 5 | R, then M. 01 and 02 verifiers saw the same 0x0003 in the recording. |
| 3 | EZCAD2 never sends a realtime `Fiber_SetMo(1)`. It wraps every shape in the list: `JumpTo, FiberOpenMO 1, DelayTime 800, MarkTo × 49 (128 for the other two), DelayTime 30, FiberOpenMO 0`. So appending `listFiberOpenMO(0)` (0x8021) makes the board drop the oscillator itself. | §1.3, §1.4, rec 7 | R for the sequence (01 verifier, item 5, saw the same). M for whether the B4's board obeys 0x8021. |
| 4 | Status bits: 0x0004 BUSY, 0x0020 READY, 0x0200 always set, 0x0002 seen once in the reply to `ExecuteList` (0x0206). BUSY is already set in the reply to `ExecuteList`, and `StopExecute`'s own reply already shows BUSY cleared. Idle 0x0220, absorbing a packet 0x0200, running 0x0204 or 0x0224. | §2.1, §1.2 | R, then M. 02 verifier (C16) saw BUSY in the `ExecuteList` reply 4 of 4 times. |
| 5 | `GetMarkTime(3)` returns the duration of the last list in **10 µs** per count: 0x5872 = 226.42 ms, equal to the busy time in the recording. | §1.2, rec 12 | R. The 01 verifier (item 7) agrees; the 02 verifier guessed microseconds (section 3, item 7). |
| 6 | Inputs in ReadPort word 1: bits 0–3 are the source's status lines LASERST0–3 (CON2 pins 11, 12, 16, 21, idle 0, 1, 0, 1); bit 14 is XORG0 on CON4 pin 1; **bit 15 is GIN15 on CON4 pin 9**; ReMark is CON4 pin 8 and no port bit. Inputs are switches to ground, so a pressed pedal should read 0. Idle word 0xFFFA. | §3.1 | The board manual and M. The pin 9 claim conflicts with two verifiers (section 3, item 1). |
| 7 | Output bit 8 (0x0100) is the red pointer, CON2 pin 22. Bits 4 and 5 are TTL outputs on CON4 pins 2 and 10. Bit 0 is never set by EZCAD2. | §3.2 | R, manual, M. See section 3, items 1 and 12. |
| 8 | Units on the wire: `listDelayTime` 10 µs per count (0x320 = 8 ms, 0x1E = 300 µs); `listPolygonDelay` 10 µs per count; `listQSwitchPeriod` 50 ns per count (20 kHz = 1000, 33 kHz = 606); `listMarkCurrent` 0–4095 (50 % = 0x07FF, 90 % = 3685); `listLaserOnDelay` µs plus a second word 0x8000 when negative. | §1.3, §5 | R and Balor's `notes.odt`. The polygon unit is now agreed by the 01 and 02 verifiers. The sign word is not (section 3, item 14). |
| 9 | **Speed tick.** 4000, 3000, 2000, 1000, 800 and 500 mm/s went out as 2035, 1526, 1017, 508, 407 and 254 (0.50875 counts per mm/s). With Bryce's scale of 397.5 and 375.7 units per mm, one speed count is one galvo unit per **1.28 ms** (1.35 ms on the other axis), not per 1 ms. So galvoplotter moves at **78 %** of the speed asked. The job-time check: 224.24 ms predicted against 226.42 ms measured. | §5, rec 11 | R and M (03 §8 test 5: 100 jumps of 20,000 units at count 1000; 2.00 s means 1 ms, 2.56 s means 1.28 ms). **The station already uses 1.28** (`model.py` L217-219, per the 06 verifier). Report 05 says the opposite (section 3, item 15). |
| 10 | **No watchdog.** No opcode is a keep-alive; a started list runs to its end with the Pi dead or the cable out. The board has 2 MB of RAM (one NETSOL S6R1616V1M), room for about 174,000 commands. ReMark (CON4 pin 8) re-marks the cached list with no computer. The angle word of `listMarkTo` is the turn at each vertex, 0x8000 for 90° or more, and the polygon delay is probably scaled by it, so galvoplotter (angle 0) may get no corner pause at all. | §2.2, §5 item 3-4, §7 | C, R and M (03 §8 test 6: pull USB during a preview). The angle-word reading is "low to medium confidence" in 03 itself. |

### 05 · EZCAD2 `markcfg7` and `.cor` files

| # | Claim (05's words and numbers) | Where in 05 | Check against |
|---|---|---|---|
| 1 | `markcfg7` is plain text: first line `[LMC_CFG]`, then about 390 `KEY=VALUE` lines, no spaces; integers and C `%e` floats (`1.250000e+002`); `STOPIOMSG0`–`15` in a legacy Chinese code page (read as `gbk`); both samples start `CFGSIZE=12824`. | §1.1 | F: our own `110mm\plug\markcfg7`. Based on two forum samples read through a fetch tool. |
| 2 | `FIELDSIZE` is the field side in mm. The B4's 110 mm lens file should say **125**, which is **524.288** galvo units per mm. The station's `FieldCalibration.field_size_mm` defaults to **110.0** (`model.py` L161), which would make everything **13.6 %** too big (a 73 mm design at 83 mm). | rec 2, §1.2 | F, then a measured mark. 04 and its verifier support 125 from other owners' files. |
| 3 | `GALVOX=1` means "Galvo 2 is X axis" (so `swap_xy = true`); `GALVONEGATE0/1` negate galvo 1 and 2; the B4 is expected at 1 and 0, 0. | §1.2, §4, rec 4 | F, then the red-light letter F test. |
| 4 | Pedal: `STARTMARKPORT` is the input bit, `m_nMarkStartPortLowValid` the active-low flag, `STARTSIGNALPULSEMODE` the press-and-release option. LightBurn's port numbers are EZCAD2's numbers and the same bit numbers galvoplotter uses (0–15). Sample B has 14, sample A has 4. | §1.2, §2 | F and M. The "same numbering" claim is `[inferred]` in 05. |
| 5 | `REDLIGHTOUTPORT=-1` is normal on fibre machines and should be read as "use bit 8". | §1.2 | F and M. See section 3, item 12 (the pointer may be always on). |
| 6 | `markcfg7` holds **no** pen timing: no Start TC, Laser Off TC, End TC, Polygon TC, jump speed or jump delay. Those are in `MarkParam.lib`, an INI-style file with keys `LOOP`, `MARKSPEED`, `POWERRATIO`, `FREQ` (Hz), `JUMPSPEED`, `STARTTC`, `LASEROFFTC`, `POLYTC`, `QPULSEWIDTH`. | §1.3 | F. Contradicts 04 (section 3, item 16). |
| 7 | Two `.cor` layouts. Float: label `LMC1COR_1.0` in UTF-16LE, scale is float number 43 at offset 0x170, table at 0x210, **68,128 bytes**. Integer: ASCII label `JCZ_COR_2_1`, scale is the float64 at 0x1C, table at 0x24, **33,836 bytes**. The B4's `jcz11.cor` is probably the integer layout. | §3.1 | C (galvoplotter L864-919, MeerK40t L1070-1133) and F. 02 gives the same sizes. Label of the integer layout seen only through a fetch tool. |
| 8 | The header scale is galvo units per mm; field = 65536 / scale (110 → 595.78, 125 → 524.288, 167.5 → 391.26, 230 → 284.94). The scale can be wrong in float files (one gave a 10 × 10 mm field). | §3.1 | C and F. |
| 9 | galvoplotter 0.2.0 failures: an unknown variant is read as integers from 0x24 with no error; a truncated integer file gives zeros; a truncated float file raises `struct.error`; a label that is not valid UTF-16 raises `UnicodeDecodeError` ("29 % of random headers"); a missing file sends "no table" and init still logs that the file was sent. | §3.4 | C. 01 and 02 verifiers confirm the truncation and decode cases. |
| 10 | The table is 65 × 65 offsets in galvo units, one node every 1,024 units, sign-magnitude; zero at the centre and four corners, up to ±983 and ±1,654 units at the edge middles. It holds no overall size. EZCAD2's connect-time constants (`FPK` 40 µs on screen, 200 on the wire; `PWMTICKPERIOD` 5000 and `PWMTICKPULSEWIDTH` 1; analog FPK 5 V, 0 V, 100, 1000 µs; `m_nIPGTickleFreq` 80000; open MO 8 ms) equal galvoplotter's defaults exactly. Conversions: speed word = mm/s × units per mm ÷ 1000; frequency 20000 ÷ kHz; power % × 4095 ÷ 100; polygon ÷ 10. | §3.2, §4 | C and R (`BJJCZ_LMCV4_FIBER_M_blobs.py` L22-4248, L4249-4281). The speed formula conflicts with 03 (section 3, item 15). |

### 07 · Geometry pipeline

| # | Claim (07's words and numbers) | Where in 07 | Check against |
|---|---|---|---|
| 1 | Every artwork file has a root like `width="81mm" height="62mm" viewBox="-0.5 -0.5 81 62"`: 1 unit = 1 mm, and user (0, 0) is the corner of the **80 × 61 mm** face. | §1 | The SVG files and `concepts.html` L595-596. |
| 2 | Distinguish the inner workpiece face from any outer end plates or jig stops when setting `[jig]` origin offsets. | §1 | Jig datum notes (section 3, item 22). |
| 3 | Engraved content is inside `<g id="engrave">`; guides use `fill="none" stroke="#2f7de1" stroke-width="0.12"`. | §1 | The SVG files. |
| 4 | The end-plate artwork cuts shapes out with **white** fills painted over black: 19 knock-outs on the USB-A plate, 6 on the USB-C plate. The contract (module-contracts.md:134) ignores non-engrave colours, which would engrave solid blocks. Rule: black adds, white subtracts, in document order. | rec 1, §1 | The SVG files and the converter's tests. |
| 5 | QR seams: rounding to three decimals leaves 0.001 mm gaps. In 180 of 600 scanline positions a hatch line fell into a seam and marked up to 11 mm inside modules that should stay bare. A three-sub-line vote fixed it (0 of 600). | rec 2, §1, §5 | Re-run on `bottom-spec-label-rev-b.svg`. |
| 6 | svgelements pitfall 1: with defaults the output is 3.7795 × (x + 0.5); with `ppi=25.4` it is in mm but still shifted by 0.5, scale 1.00000054. | §3 | C (svgelements L965-968, L8888-8896, L9147-9176) and a unit test. Read, not run. |
| 7 | Other svgelements behaviour: `on_error` defaults to `"ignore"` (half-parsed paths kept); any unknown paint, including `url(#gradient)`, becomes opaque black; `display:none` hides the subtree; children of `symbol`, `mask`, `marker`, `a`, `switch` are drawn; `<use>` recursion is a denial of service. | §3 | C (line numbers given in 07 §3). Read, not run. |
| 8 | `flatten.py` is Wang's formula. At 0.01 mm the revision B top has 3,221 vertices (2,508 at 0.02, 4,157 at 0.005, 6,073 at 0.002). | §4 | C (`flatten.py` L36-37, 62-64, 87-98). |
| 9 | MeerK40t's hatch pairs sorted crossings, so it is even-odd over everything: hatching outlines together leaves an overlap blank, hatching them one by one hatches it twice. The station must union paths, each with its own fill rule. | §5 | C (`geomstr.py` L3539-3597, `fills.py` L131-220). |
| 10 | Pi packages: Debian 13 has `python3-svgelements` **1.7.2** (use PyPI 1.9.6 or vendor it), `python3-shapely` 2.1.0, `python3-numpy` 2.2.4; piwheels does not serve 64-bit Pi OS. The revision B top has **0.15 to 0.20 mm** linework, below the profile's 0.3 mm rule. Hatch runs in 0.1 s on the PC; a Pi 4 is guessed 10 to 20 times slower. | §1, §6 | Debian package pages, the SVG, and a run on the Pi. 08 agrees on the versions. |
