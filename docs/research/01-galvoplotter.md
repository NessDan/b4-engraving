# galvoplotter 0.2.0: what it sends, its bugs, and how to use it safely

> CORRECTION (2026-11-15, independent check): no claim below was refuted, but four points change what gets built. Details are in "Independent verification" at the end of this file. (1) Section 3 says a list packet that times out part-way is sent again in full. It is not: pyusb returns the short byte count without raising, galvoplotter ignores it, and the truncated packet counts as sent. (2) Section 7, bug 1: `wait_for_input()` does not always raise. On a controller that has not connected yet it skips the wait and goes straight to `marking_configuration()`, which opens MO. (3) Section 7, bug 17 is no longer a tie: a second real EZCAD2 recording sends polygon delay 10 where galvoplotter's default sends 100, so use value/10. (4) Section 9 leaves out input 14 as a pedal candidate, which research note 04 found to be the best supported one for ComMarker. Before writing the driver, also read items 1 to 8 of "What the report missed".

> Research note 01, written 2026-11-15, before any hardware test. The laser was not connected. No downloaded code was run: this comes from reading source, decoding one stored USB capture, and vendor documents.

**Labels.** [code] = read in source at the cited line. [capture] = decoded from the real EZCAD2 USB traffic stored in Balor (`B/BJJCZ_LMCV4_FIBER_M_blobs.py`, parsed with `ast.literal_eval`, not executed). It is one LMCV4-FIBER-M machine, not a B4. [vendor] = vendor document. [forum] = user report. [inferred] = my reasoning, unproven.

**Paths.** All under `<scratch>\refs\`. `G/` = `pypi-galvoplotter-0.2.0\galvo\`, `GIT/` = `galvoplotter-git\`, `M/` = `meerk40t-git\meerk40t\balormk\`, `B/` = `balor-bryce\balor\`. `ctl` = `G/controller.py`, `usb` = `G/usb_connection.py`, `blobs` = the capture file.

## 1. What this means for the design

1. **Vendor the `galvo/` package into this repo. Do not `pip install galvoplotter` on the laser Pi.** The release is from 2023 and needs about ten fixes for our use (section 7). The wheel also installs top-level `examples` and `test` packages, and `examples/mark_square.py` marks a square when imported if a `default.json` sits in the working directory (section 12).
2. **One thread owns the laser. Never call `submit()`.** There is no lock around USB I/O and replies carry no command ID, so a reply read by the wrong thread can look like a pedal press (sections 3, 6, 9). Other threads only set flags.
3. **Replace the USB layer with a strict one.** The stock layer hides every failure: it resets the device and retries up to four times mid-stream, returns `(-1,-1,-1,-1)` instead of raising, then silently re-initialises the board on the next command (section 3). Ours: no retry, no reset, raise on anything, and a new controller object after every disconnect.
4. **Every wait needs a timeout and a cancel check.** Stock `wait_ready`, `wait_idle` and `wait_finished` loop forever and cannot be interrupted (section 6). Override `status()` to poll with one `ReadPort`, which returns the pedal bits and the status together.
5. **`marking_configuration()` is the arming point.** It sends `Fiber_SetMo(1)` at once, before any list runs (section 5). Call it only after a validated pedal press. Leave marking only through `initial_configuration()` or `abort()`. Never switch lighting to marking directly, and never use `with c.marking():` for a real job: on an exception it executes the half-built list.
6. **The pedal rule is enforced by our code, not by the board**, as far as is known. The library has no working pedal logic. So: debounce, require release before press, treat `-1` as a fault, and find the pedal's bit and polarity on the real machine before anything else (section 9).
7. **Validate before streaming.** The library silently skips out-of-range points, passes or wraps bad power and frequency, and ignores misspelled settings (sections 7, 8, 11). Check the whole job against the jig window and local limits before the first packet.
8. **Load the machine's `.cor` file and fail closed if it cannot be read.** `cor_file=None`, or an unreadable file, leaves the board without a correction table and nothing reports it (section 10).
9. **Plan for the host dying mid-job.** The board runs its buffered list on its own, and nothing in the protocol as used here stops it when USB goes quiet [inferred]. The E-stop and the owner being present stay the last barrier.

## 2. What was audited

- `G/` is the exact wheel content: the SHA-256 of all five `.py` files matches `galvoplotter-0.2.0.dist-info/RECORD` [code]. PyPI has no newer release; wheel and sdist were uploaded 2023-09-27 [vendor: PyPI JSON].
- Git HEAD (fc35136, 2023-10-27) differs from the wheel in one thing: a `source="fiber"` constructor argument (`GIT/galvo/controller.py:39, 139`). The wheel hard-codes `self.source = "fiber"` (`ctl:138`), so the README's "you can specify `source`" only works through the settings file [code].
- galvoplotter is a 2023 fork of MeerK40t's balormk driver. MeerK40t HEAD (d511944, 2026-09-25) has since fixed several of the bugs below; those fixes are cited as evidence.
- The project has one GitHub issue (#6, closed 2025): a 2025 JCZ board worked once the Windows driver was swapped [forum].

## 3. USB behaviour (question 1)

| Item | Value | Source |
|---|---|---|
| Device | VID 0x9588, PID 0x9899, chosen by index from `usb.core.find(find_all=True)` | [code] usb:13-14, 42-83 |
| Endpoints | OUT 0x02 for commands and lists, IN 0x88 for replies. Bulk, 512 bytes at high speed per the firmware image MeerK40t loads into unprogrammed boards | [code] usb:16-17; M/clone_loader.py:98-100 |
| Command | 12 bytes: six little-endian uint16 (opcode, p1..p5) | [code] ctl:1152-1156 |
| List packet | exactly 3072 bytes = 256 commands, padded with opcode 0x8002 | [code] ctl:22-23, 1140-1150; usb:256 |
| Reply | 8 bytes = four LE uint16. Word 0 is 0 in every captured reply. Words 1-2 are data. Word 3 is status | [code] ctl:393-394; B/sender.py:981-987; [capture] |
| No reply | list packets and `WriteCorLine` are written without a read | [code] ctl:1126, 1470 |
| Timeout | 100 ms per write and per read | [code] usb:36, 261, 282 |

Status bits: 0x20 READY (room for another list packet), 0x04 BUSY (list executing), 0x40 axis moving (`ctl:18-20`). MeerK40t also reads 0x08 as paused (`M/controller.py:1499-1514`). In the capture: idle `0x0220`, just after a packet `0x0200`, executing `0x0224` (`blobs:4335, 7339`).

**Replies cannot be matched to commands** [capture]. Word 0 is `0000` in all 987 captured replies, and a command that returns no data repeats the last query's data: after `GetVersion` answered `4C02 0009`, the replies to `SetFpkParam2`, `SetFlyRes` and `WritePort` carry `4C02 0009` too (`blobs:4`).

**Open.** A failed `set_configuration()` is logged and ignored (`usb:117-131`). The device is stored before the interface is claimed, so `is_open()` is true after a failed `open()` (`usb:213`). A USBError during detach or claim is swallowed and `open()` still reports success (`usb:225-228`).

**Close always resets.** `close()` tries a kernel re-attach, releases the interface, disposes, then calls `device.reset()` (`usb:237-252, 182-191`), which is `libusb_reset_device`, a USB port reset [vendor: pyusb `core.py`, libusb docs]. `disconnect()`, `shutdown()` and every failed connect attempt pass through it. What the board does on a port reset is unknown.

**Retry inside write and read** [code]. On any `USBError`, including a 100 ms timeout:
- `write()`: `close()` with reset, `open()`, then the same packet again. Up to 4 retries, then `ConnectionError` (`usb:254-277`).
- `read()`: the same, but only the read repeats. The command is not sent again (`usb:279-297`).
- `init_laser()` is not run again, because the device is still marked open.
- `send()` turns the final `ConnectionError` into `(-1,-1,-1,-1)`, and most callers ignore the return value (`ctl:383-396`). No exception reaches us.
- If the device is really gone, the next command enters `connect_if_needed()`: up to 10 tries about 0.6 s apart, each success followed by a full `init_laser()`, then `ConnectionRefusedError` and a latch that only `disconnect()` clears (`ctl:337-381`).

**What that can leave behind during a job** [inferred from the code above; the board's side is unknown]:
1. The board keeps executing its buffered list while the host resets and retries. No `StopExecute` is sent.
2. A list packet that timed out part-way is sent again in full. If the first part was accepted, the board sees duplicated commands, or a stream shifted by a multiple of 512 bytes. 512 is not a multiple of 12, so later commands would be garbage.
3. After a read timeout, a late reply stays queued and every later reply is off by one. Replies are untagged, so nothing detects it.
4. If the device drops and returns inside the retry window, the board is re-initialised mid-job (reset command, correction table, MO closed) while the host's `_list_executing` flag and packet count are stale. The rest of the job is then never executed, or executed without the head-of-list settings, and the job still ends as if it had finished.
5. A short reply raises `struct.error`, which `send()` does not catch (`ctl:394-396`). Inside `init_laser()` that leaves the device open and half-initialised. MeerK40t added the catch (`M/controller.py:440`).

Mid-job USB drops are a commonly reported problem on BJJCZ fiber machines under LightBurn [forum: two threads in Sources]. Expect to hit this path in real use.

## 4. Exact command sequences (question 2)

RT = realtime 12-byte command, reply read. L = appended to the list buffer. Values are the constructor defaults (`ctl:36-82`).

**Connect.** `connect_if_needed()` (`ctl:337-381`) opens USB, then runs `init_laser()` (`ctl:780-830`):

| # | Command | Parameters | Note |
|---|---|---|---|
| 1 | RT GetSerialNo 0x0009 | | |
| 2 | RT GetVersion 0x0007 | 0 | EZCAD2 sends 1 here [capture] |
| 3 | RT Reset 0x0040 | | **Sources disagree.** EZCAD2 sent 0x0003 at this point [capture]. Balor names 0x0003 RESET and 0x0040 "is lite version" (`B/sender.py:30, 96`). MeerK40t HEAD still sends 0x0040 (`M/controller.py:105, 901`) |
| 4 | RT WriteCorTable 0x0015 | 0 if `cor_file` is None. Else 1, then 4225 × WriteCorLine 0x0010 (dx, dy, 0 for the first else 1), no replies | section 10 |
| 5 | RT EnableLaser 0x0004 | | EZCAD2 sends it at start-up too [capture] |
| 6-9 | RT SetControlMode 0x0016, SetLaserMode 0x001B, SetDelayMode 0x0017, SetTiming 0x001C | 0, 1, 1, 1 | |
| 10-13 | RT SetStandby 0x001D, SetFirstPulseKiller 0x001A, SetPwmHalfPeriod 0x001E, SetPwmPulseWidth 0x0006 | (2000, 20), 200, 125, 125 | |
| 14 | RT Fiber_SetMo 0x0033 | 0 | closes MO |
| 15-16 | RT SetFpkParam2 0x002E, SetFlyRes 0x0032 | (0xFFB, 1, 409, 100), (0, 99, 1000, 25) | |
| 17-19 | RT EnableZ 0x003A, WriteAnalogPort1 0x0022, EnableZ 0x003A | -, 0x7FF, - | then sleep 50 ms |

Steps 5 to 19 match the captured EZCAD2 start-up in order and value (`blobs:4`). EZCAD2 additionally sends `Fiber_GetStMO_AP 0x0034`, a real correction table, and `WritePort 0` before the first `EnableZ`. galvoplotter never zeroes the output port at connect.

**Lighting.** `lighting_configuration()` from initial (`ctl:484-503`): RT ResetList 0x0012; L listReadyMark 0x8051; L listWritePort 0x8011 with bit 0 cleared and the light bit set.
- `light(x, y)` (`ctl:535-552`): L listWritePort only if the light bit was off; L listJumpSpeed 0x8006 only if `light_speed` is set and changed; L listJumpDelay 0x800D (8, 0) when changed; L listJumpTo 0x8001 (x, y, 0, distance).
- `dark(x, y)` (`ctl:554-571`): the same with the light bit cleared and `dark_speed`. `goto(x, y)` (`ctl:517-533`): no port write, `goto_speed`, then the same jump.
- No jump speed is sent in lighting unless `light_speed`, `dark_speed` or `goto_speed` is set. All three default to None.

**Marking.** `marking_configuration()` from initial (`ctl:451-473`): RT ResetList; RT WritePort 0x0021 with bit 0 set; **RT Fiber_SetMo 0x0033 = 1**; L listReadyMark; L listDelayTime 0x8004 = 800 (8 ms); L listWritePort; then `set()` (`ctl:982-995`): L listJumpSpeed 1000; L listMarkCurrent 0x8012 = 2048; L listQSwitchPeriod 0x801B = 667; L listMarkSpeed 0x800C = 50; L listLaserOnDelay 0x8007 (100, 0); L listLaserOffDelay 0x8008 (100, 0); L listPolygonDelay 0x800F (100, 0).
- `goto(x, y)`: L listJumpDelay (8, 0) when changed; L listJumpTo. `mark(x, y)` (`ctl:509-515`): L listMarkTo 0x8005 (x, y, 0, distance).

**Flush and finish.** `initial_configuration()` (`ctl:422-439`): L listEndOfList 0x8002; flush (poll for READY, bulk packet, RT SetEndOfList 0x0019 = 0); RT ExecuteList 0x0005 if not yet executing; poll until not BUSY; RT Fiber_SetMo 0; RT WritePort with bit 0 cleared and the light bit unchanged; RT GetMarkTime 0x0041 (3).

**`abort()`** (`ctl:750-768`), holding the list lock: RT StopExecute 0x001F; RT Fiber_SetMo 0; RT ResetList; then, unless `dummy_packet=False`, a fresh list holding one listEndOfList is flushed (poll for READY, packet, RT SetEndOfList) and RT ExecuteList is sent if the host did not think a list was executing; counters reset; RT Fiber_SetMo 0; RT WritePort with bit 0 cleared. The light bit is left as it was.

**`shutdown()`** (`ctl:196-210`): set `_shutdown`; clear the queue; `abort()`, which first connects and initialises the board if it was not connected; join the spooler thread; `disconnect()` with its USB reset.

**`pause()`** (`ctl:770-772`): `paused = True`; RT StopList 0x0020. **`resume()`** (`ctl:774-778`): RT RestartList 0x0013; `paused = False`.

What EZCAD2 itself did on the captured machine [capture]:
- Red light (`blobs:4335`): RT WritePort 0x0100; RT ResetList; RT GetPositionXY; RT GotoXY; list = listReadyMark, listJumpSpeed, listMarkSpeed, four delays set to 0, then only listJumpTo; SetEndOfList(0) after each packet; one ExecuteList after the second packet; `ReadPort` polled between packets.
- Stop red light (`blobs:6707`): RT StopExecute; RT ResetList; a short list that jumps to centre; ExecuteList. This is where the "dummy packet" in `abort()` comes from.
- Marking: no realtime `Fiber_SetMo(1)`. Balor, which replays EZCAD2, opens MO inside the list with listFiberOpenMO 0x8021 (1) then listDelayTime 800 (`B/command_list.py:787-812`). After marking: RT WritePort 0; RT Fiber_SetMo 0; GetMarkTime (`blobs:7321`).

## 5. What can cause emission (question 3)

| Command | Where galvoplotter sends it | Known | Assumed |
|---|---|---|---|
| Fiber_SetMo 0x0033 = 1 | `marking_configuration()` only (`ctl:449, 456`) | The board has an MO output on laser-connector pin 18 and AP on pin 19 [vendor BJJCZ]. Raycus: pin 18 "is the start signal of the MO", pin 19 "is the input for the optical output signal" [vendor Raycus]. EZCAD2 sends `Fiber_SetMo 0` at start-up and after marking [capture] | That 0x0033 drives pin 18, and that MO alone gives no working beam. Some leakage with MO open is possible |
| listMarkTo 0x8005 | `mark()` only (`ctl:515`) | Captured red-light lists contain none. Balor uses it for cuts | That the board raises AP and pulses PRR during it |
| listLaserOnPoint 0x8003 | `dwell()` only (`ctl:577`) | README: fires at the current position | The same gating, standing still |
| listFiberOpenMO 0x8021 | never (defined `ctl:1342`) | EZCAD2's in-list MO switch, per Balor | |
| LaserSignalOn 0x000F | never (defined `ctl:1466`) | Name only. Balor marks it as not seen on the wire (`B/sender.py:40`) | Treat as "beam on now". Never call it |
| EnableLaser 0x0004 | `init_laser()` (`ctl:791`) | EZCAD2 sends it at program start with no emission [capture] | It enables outputs and does not fire. Whether `DisableLaser 0x0002` blocks a mark is unknown and worth one test as a second barrier |
| Output bit 0 (`laser_pin`) | set entering marking, cleared leaving (`ctl:446, 453, 435, 766`) | EZCAD2 writes port 0 after marking; Balor sets bit 0 before running (`B/sender.py:294`) | Meaning unknown. MO, AP and PRR are dedicated pins, not general outputs [vendor], so bit 0 is probably a "marking" indicator |
| Output bit 8 (`light_pin`) | lighting | EZCAD2 wrote 0x0100 for the red pointer [capture]. The board has RedPt on pin 22 [vendor] | That the B4 uses bit 8. `GIT/examples/default.json` says 4 |

- **Init** sends nothing that opens MO or marks. It sends `EnableLaser` and `Fiber_SetMo 0`, as EZCAD2 does [code, capture]. Sure about the bytes, not about what `EnableLaser` does electrically.
- **Lighting** sends only ResetList, listReadyMark, listWritePort, listJumpSpeed, listJumpDelay, listJumpTo, listEndOfList, SetEndOfList, ExecuteList and status polls, then Fiber_SetMo 0, WritePort, GetMarkTime [code].
- **But `mark()` and `dwell()` are not tied to the marking configuration.** Called in lighting they are appended like any jump. Called in `initial` they stay in the buffer and lead the next list, even a lighting one, because neither configuration call starts a fresh buffer (`ctl:1140-1150, 475-503`). Marks with MO closed may also harm the source: Raycus says pin 18 must be on before pin 19 [vendor, via a manual mirror].
- **MO stays open** from the moment `marking_configuration()` returns until `initial_configuration()` or `abort()` completes. If our code raises in between, it stays open (section 7, bug 9).
- `listWritePort` and `WritePort` write all 16 output bits. A wrong `light_pin` drives some other output. Do not sweep unknown bits with `examples/gpio_detect.py` while the source is powered.

## 6. Threads, flushing and waits (question 4)

- Constructing a controller starts no thread and does no USB I/O. The first command connects (`ctl:383-386`).
- **Spooler.** `submit()` starts a non-daemon thread that calls `queue[0](controller)` again and again until it returns True, then removes it and calls `initial_configuration()` (`ctl:182-255`).
- **Locks.** `_spooler_lock` guards the queue. `_list_build_lock` (re-entrant) guards list building, flushing and `abort()` (`ctl:86, 91, 751, 1121, 1136, 1143`).
- **Not guarded:** `send()`, which is a write followed by a read (`ctl:383-396`); `connect_if_needed()`; `_port_bits`; `laser_configuration`. MeerK40t later added `_send_lock` around the write and read (`M/controller.py:290, 431`).
- A realtime call from a second thread, which is the README's model for pause, abort and jog, can therefore swap replies with the job thread. For `read_port()` that means another command's data.
- `abort()` from a second thread waits for the list lock while the job thread is inside a flush, which lasts as long as the board takes to free buffer space. It also does not stop the job thread: that thread keeps appending, and after three more packets `ExecuteList` goes out again (`ctl:1131-1133`).
- `submit()` can lose a job: `start()` skips creating a thread while the old one sits between its last queue check and clearing `_spooler_thread` (`ctl:212-216, 226, 255`). Any exception other than the two connection errors kills the thread and leaves `_spooler_thread` set, so later jobs never run (`ctl:239-250`).

**Single thread, no spooler.** Supported and shown as README Example 1: call the configuration and plot methods directly, then `initial_configuration()`. `wait_for_machine_idle()` also works with an empty queue (`ctl:728-748`).

**Flushing** (`_list_end`, `ctl:1120-1133`). A packet goes out when a 257th command is written, or from `initial_configuration()` or `abort()`. Each flush: `wait_ready()`, block while `paused`, bulk write, RT SetEndOfList(0), count the packet. **Execution starts** when the third packet has been sent (`> 2`), or inside `initial_configuration()` for jobs of one or two packets (`ctl:427-429`). So a short job does nothing until `initial_configuration()`, and a long one starts marking while the host is still building it.

**Waits** (`ctl:676-714`). All three send `GetVersion` and test word 3 every 10 ms. `wait_ready`: until READY. `wait_idle`: until not BUSY. `wait_finished`: until READY and not BUSY. There is no timeout. The only exit is `_sending == False`, which nothing ever sets (`ctl:84`), and setting it makes `send()` drop every command, `abort()` included (`ctl:384-385`). After a failed read the status is `-1`, which tests as READY and BUSY both true.

**Unknown: buffer underrun.** galvoplotter sends `ExecuteList` once. If the host is late with a packet and the board runs dry, the tail of the job might never run while the job ends normally [inferred]. EZCAD2 re-sent ExecuteList after a marking packet [capture: `blobs:7339`]. Test with a red-light list and a deliberate pause.

## 7. Bugs and hazards (question 5)

| # | Item | Verdict | Evidence |
|---|---|---|---|
| 1 | `_wait_for_input_protocol` uses `self.connection.read_port()`, `.is_shutdown` and `self._aborting` | **Confirmed.** None exists in the package. `wait_for_input()` runs `initial_configuration()` and then raises AttributeError. It was copied from MeerK40t's driver, where `connection` is the controller | ctl:589-617; M/driver.py:352-377 |
| 2 | Mock replies are random; connect sets the mock's `send` and `recv` to `print` | **Confirmed.** Status and pedal bits are random, so waits end by chance and pedal logic cannot be tested. Every command and reply is printed | G/mock_connection.py:100-113; ctl:346-349 |
| 3 | `set()` ignores a `delay_polygon` override | **Corrected.** The override is sent for that call but never stored (`self.delay_polygon = self.delay_polygon`), so the next `set()` reverts | ctl:977-980, 995 |
| 4 | `set_pulse_width` uses `self.pulse_width` | **Confirmed.** A direct call sends the stored value, or raises TypeError when it is None. Keep `pulse_width` None on a non-MOPA source | ctl:1076-1080 |
| 5 | `mark`, `goto`, `light`, `dark` skip out-of-range points | **Confirmed, silently.** They also skip a move to the point the software believes it is at | ctl:510-514, 518-522 |
| 6 | `rotary_position` | **Confirmed.** `pos[1] << 16 & pos[2]` is always 0. Not used by us | ctl:664 |
| 7 | `abort()` while `paused` never returns | New. The flush inside abort loops on `paused` while holding the list lock. MeerK40t clears `paused` first | ctl:757-759, 1124-1125; M/controller.py:825 |
| 8 | Waits have no timeout and no cancel | New. Section 6 | ctl:84, 692-714 |
| 9 | An exception during marking leaves MO open and bit 0 set | New. Only `initial_configuration()` or `abort()` closes MO. `with c.marking():` does call the former, which executes the partial list and waits for it | ctl:406-412, 441-473 |
| 10 | Stale list commands | New. Plot commands written in `initial` lead the next list | ctl:1140-1150 |
| 11 | Stale position | New. `_last_x`, `_last_y` start at centre and survive abort and reconnect. A first `goto()` equal to them is skipped, so the first mark starts from wherever the mirrors really are | ctl:156-157, 518-519 |
| 12 | Stale state after reconnect | New. `laser_configuration`, `_port_bits`, `_list_executing` and a half-built list survive `disconnect()`. The next session can skip ResetList and listReadyMark | ctl:328-335, 476-477 |
| 13 | Direct lighting/marking switches act at once | New. Marking to lighting sends realtime `Fiber_SetMo 0` and WritePort while queued marks may still run. Lighting to marking opens MO with no open-MO delay, and writes bit 0 only if the light bit was on | ctl:444-449, 478-483 |
| 14 | Every jump uses the short delay | New. `goto()` uses `delay_jump_long` only when the caller passes `distance_limit` | ctl:523-532 |
| 15 | No clamping | New. Power above 100 is sent above 0xFFF. Frequency below 0.31 kHz wraps (`& 0xFFFF`), and 0 divides by zero. A value above 65535 or below 0 raises `struct.error` in the middle of list building. MeerK40t clamps power | ctl:1042-1049, 1098-1114; M/controller.py:946 |
| 16 | Zero delay gets the negative flag | New. `0x0000 if delay > 0 else 0x8000`. MeerK40t uses `>= 0` | ctl:1208, 1216, 1253; M/controller.py:1227 |
| 17 | Polygon delay unit: **sources disagree** | galvoplotter sends the value as given plus a sign word. MeerK40t HEAD sends value/10 and no sign word. For "100 µs" that is 100 against 10. Unresolved | ctl:1255-1261; M/controller.py:1289-1300 |
| 18 | Correction file errors | New. OSError falls back to no table, silently. UnicodeDecodeError or struct.error escapes from `init_laser()` and leaves the device open and half-initialised | ctl:853-862, 912-919; M/controller.py:1124-1128 |
| 19 | Settings are `__dict__.update` | New. Section 11 | ctl:172-176 |
| 20 | `shutdown()` side effects | New. It connects and initialises the board if needed, can raise after 6 s, and ends with a USB reset. A later `submit()` silently restarts the spooler | ctl:196-216 |
| 21 | `generate_job` swallows AttributeError raised inside the called method | New. Hides real bugs | `G/__init__.py:20-24` |

## 8. Units and conversions (question 6)

| Quantity | Conversion | Rounding and limits | Source |
|---|---|---|---|
| Position | 0..0xFFFF per axis, centre 0x8000. mm to units is the caller's job | `int()` truncates. Out of range is skipped silently in plot calls; `goto_xy` and `jog` raise `struct.error` instead | ctl:39-40, 1162-1170, 1458-1461 |
| Axis names | galvoplotter calls the first parameter x. Balor calls the same field y. MeerK40t defaults to swap XY and flip Y | Orientation on the bed must be found by test | B/command_list.py:151-156; M/device.py:195-209 |
| `galvos_per_mm` | default 500, a 131 mm field. Used only for speeds | | ctl:51, 1095 |
| Speeds (mark, travel, light, dark, goto) | mm/s × galvos_per_mm / 1000 = units per ms | `int()` truncates; clamp at 0xFFFF; one step is 2 mm/s at 500; below one step gives 0; a travel speed of 0 is not sent | ctl:1086-1096, 997-1009, 1197-1200, 1243-1245 |
| Power | percent × 4095 / 100 into listMarkCurrent | `round()`, no clamp. The source takes 8 bits, 0-255 [vendor Raycus], so the real step is about 0.4% | ctl:1109-1114 |
| Frequency | kHz to Q-switch period = 20000 / kHz, in 50 ns units. 30 kHz gives 667 | `round()`, then `& 0xFFFF` | ctl:1072, 1098-1107; B/command_list.py:340-347 |
| Laser-on, laser-off, jump, polygon delay | value as given (docstrings say µs) plus a sign word | `int()`. See bugs 16 and 17 | ctl:1202-1261 |
| `delay_open_mo` | ms × 100 into listDelayTime, which counts 10 µs. 8 ms gives 800, as EZCAD2 | | ctl:470-471; B/command_list.py:809 |
| `delay_end` | µs / 10 into listDelayTime. Only `dwell()` adds it. MeerK40t adds it before leaving marking | add it ourselves | ctl:580; M/driver.py:330 |
| `wait(ms)`, `dwell(ms)` | ms × 100, in 10 µs units | split into chunks of at most 60000 (600 ms) | ctl:573-587 |
| `distance` field of jump and mark | straight-line distance in units from the last point | clamp at 0xFFFF | ctl:1163-1165, 1188-1190 |

## 9. Reading the pedal (question 7)

- `w0, port, w2, status = c.read_port()` sends RT ReadPort 0x0025 (`ctl:1528-1529`). Word 1 holds the 16 input bits and word 3 the status (`ctl:601`; `B/sender.py:986-987`; `M/driver.py:917`). Captured idle reply: `0000 FFFA 0000 0220` [capture].
- One `ReadPort` therefore gives the pedal and READY/BUSY together. EZCAD2 polls exactly this between packets (`blobs:4335`), and Balor uses it for its ready and busy checks (`B/sender.py:264-273`).
- After a USB failure the tuple is all `-1`, so every bit reads 1. Check for it.
- `foot_pin=15` is stored as `self.footpedal_pin` (`ctl:95`) and read nowhere in the package [code: searched]. `light_pin=8` is the output bit toggled for the red pointer (`ctl:94, 482, 501, 626-641`). `laser_pin` is not a constructor argument: it is fixed at 0 (`ctl:96`) and is the output bit set while marking.
- **Which bit is the B4's pedal? Sources disagree.**
  - 15: the Balor and MeerK40t default. The -M board has GIN15 on CON4 pin 2, a switch to ground [code; vendor BJJCZ].
  - "IN2": ComMarker's support article on the pedal, as quoted by a search engine. The page itself returned 403 to a direct fetch [vendor, unverified].
  - ComMarker's B4 documentation lists input 15 as the enclosure door sensor in LightBurn.
- **Polarity.** Inputs are switches to ground [vendor], idle reads 1 in the capture, and MeerK40t defaults to pressed = 0 (`M/device.py:386-388`). Balor treats 1 as pressed (`B/sender.py:379`). Measure it.
- **ReMark input.** The board has one: "When it is activated the control will mark the content in the cache" [vendor BJJCZ, CON4 pin 8]. If the B4's pedal jack were wired there, a press would re-run the last list with no host involved. Check with a red-light list in the cache before any marking.
- `listWaitForInput 0x8022` exists (`ctl:1351-1357`, documented as "Unknown"), and MeerK40t offers it as an optional hardware wait (`M/driver.py:319-320`). If it works, the board itself would hold a loaded job until the pedal input changes, which would be a stronger form of the safety rule. One test, not a design assumption.
- `InputPort 0x0031` ("lock input port") may latch short presses. Its values are labelled differently in the two code bases (`ctl:1595-1608`; `B/sender.py:781-796`). Unknown.

## 10. Correction files (question 8)

- `init_laser()` calls `write_correction_file(self.cor_file)` (`ctl:789, 853-862`).
- **`None`:** one command, `WriteCorTable(0)`, and no table lines (`ctl:875-876`). Balor sent `WriteCorTable(1)` and 4225 zero lines instead (`B/sender.py:254-262`). Either way the board applies no lens correction, and sizes rest on our own scale factor alone [inferred].
- **File given** (`ctl:878-927`): read 22 bytes. If they decode as UTF-16 to `LMC1COR_1.0`, skip 506 more bytes and read 65 × 65 pairs of float64. Otherwise skip 14 bytes, so the table starts at 0x24, and read pairs of int32. Each value becomes 16-bit sign-magnitude (`-v + 0x8000` for negatives). It is sent as `WriteCorTable(1)` and 4225 × `WriteCorLine(dx, dy, flag)`, with no replies, on every connect.
- **Errors:** bug 18. A truncated int-format file reads as zeros with no error.
- **Scale.** `GalvoController.get_scale_from_correction_file(path)` returns units per mm (`ctl:864-873`). MeerK40t sets field size = 65536 / scale (`M/gui/balorconfig.py:219-222`). Use it for `galvos_per_mm`. Our notes mention a 125 mm EZCAD2 field for a B4, which would be 524.3 units per mm. Check it against the file.
- All of this can be tested on the PC with the real `.cor` file and no laser.

## 11. The settings file (question 9)

- `GalvoController(settings_file=path)` ends its constructor with `self.__dict__.update(json.load(fp))` (`ctl:172-176`). The file overrides constructor arguments.
- Keys are attribute names, not argument names: `footpedal_pin` not `foot_pin`, `standby_param_1` not `standby_p1`, plus `laser_pin`, `source`, `mock`. See `GIT/examples/default.json`, which is not in the wheel.
- Nothing is validated. A misspelled key is ignored and the default stays in force: 50% power, 30 kHz, 100 mm/s (`ctl:41-44`). Any attribute can be set, internals included.
- **Matter for a fiber source:** `source`, `cor_file`, `galvos_per_mm`, `light_pin`, `power`, `frequency`, `mark_speed`, `travel_speed`, `light_speed`, `dark_speed`, the delays (`delay_laser_on`, `delay_laser_off`, `delay_polygon`, `delay_end`, `delay_open_mo`, `delay_jump_short`, `delay_jump_long`), and `pulse_width: null` unless the source is MOPA. `fpk` is ignored for fiber (`ctl:1058-1060`).
- The start-up values (`first_pulse_killer`, `pwm_*`, `standby_param_*`, the four modes, `fpk_*`, `fly_resolution_*`) equal what EZCAD2 sent on the captured machine [capture]. The B4's own EZCAD2 configuration may differ. Compare when its files are copied.
- Frequency limits belong to the source, not the library. Raycus 20 W Q-switched manuals give 20-60 kHz and warn against running below the minimum [vendor, via a manual mirror]. The B4's source model is not known yet.
- **Do not use `settings_file`.** Load, validate (known keys only, ranges) and assign in our own code. That also keeps anything from the network away from these attributes.

## 12. Python 3.13, dependencies, packaging (question 10)

- Pure Python. Imports are `struct, threading, time, contextlib, copy, json, random` and `usb` [code]. None was removed in 3.12 or 3.13. The files parse as valid Python (checked with `ast.parse` under 3.10; not run). Not tested on 3.13.
- One dependency, `pyusb` (`METADATA`). pyusb 1.3.1 on PyPI declares Python 3.13; Debian trixie's `python3-usb` is 1.2.1 [vendor]. It needs `libusb-1.0-0` when it searches for devices, not at import.
- The wheel is tagged `py2.py3-none-any` with no `python_requires`, though the code uses f-strings. `galvo.VERSION` says "0.1.2" (`G/__init__.py:4`).
- `top_level.txt` lists `examples`, `galvo`, `test`. The import name is `galvo`.
- **The example modules act at import.** `examples/mark_square.py` builds a controller from `"default.json"` in the working directory and marks a square, with no `__main__` guard (lines 5-13). `light_simple_cross.py` and `position_sync_grid.py` do the same with the red light. `default.json` is not in the wheel, so they stop with FileNotFoundError unless a file of that name is present.

## 13. Recommendation and pseudocode (question 11)

**Vendor it.** Copy the five files of `galvo/` from the 0.2.0 wheel into the repo, with the MIT licence and the wheel's SHA-256 (`187945020af2a15f8c51696b0f86ec4893924353feeaac449416414cd199175b`). Install only `pyusb` on the Pi. Keep the vendored controller for its command sequences, which follow EZCAD2 and are proven on many machines through MeerK40t, and put our own code around it:
- `StrictUsb`: our transport with the same five methods (`is_open`, `open`, `close`, `write`, `read`). It raises on any USB error or short transfer and never resets. Inject it by setting `c.connection` before the first command; `connect_if_needed()` only creates one when it is None (`ctl:345-351`). `disconnect()` sets it back to None.
- `Station(GalvoController)`: overrides `status()` and the waits, validates input, and exposes only preview, engrave and abort.
- A fake transport for tests that scripts status and pedal bits and records every packet. Core test: no `Fiber_SetMo 1`, listMarkTo or listLaserOnPoint is ever written before the fake pedal was pressed.

Not PyPI, for the reasons in section 1. Not a rewrite today, because the first hardware day should run sequences known to work elsewhere. Behind `Station`, a small driver of our own can replace the vendored controller later. It needs about 25 opcodes.

```python
from galvo.controller import GalvoController, BUSY, READY

class UsbFault(Exception): pass                  # likewise Cancelled and PedalPressed

class Station(GalvoController):
    on_poll = None                               # callable(port_bits, status); may raise
    max_job_s = 120                              # longest time a list may take to finish
    def status(self):                            # replaces the GetVersion poll (ctl:398-400)
        w0, port, _, st = self.read_port()       # one round trip: inputs and status
        if w0 == -1: raise UsbFault("no reply")  # the stock transport reports failure as -1
        if self.on_poll: self.on_poll(port, st)
        return st
    def _wait(self, done, limit_s):
        t0 = time.monotonic()
        while not done(self.status()):
            if time.monotonic() - t0 > limit_s: raise UsbFault("wait timed out")
            time.sleep(0.005)
    def wait_ready(self): self._wait(lambda s: s & READY, 10)
    def wait_idle(self):  self._wait(lambda s: not s & BUSY, self.max_job_s)

class StrictUsb:                                 # the five methods the controller calls (ctl:355-393)
    def __init__(self): self.dev = None
    def is_open(self, index=0): return self.dev is not None
    def open(self, index=0):
        dev = usb.core.find(idVendor=0x9588, idProduct=0x9899)
        if dev is None: return -1                # the controller retries, then raises ConnectionRefusedError
        dev.set_configuration(); usb.util.claim_interface(dev, 0)
        self.dev = dev; return index
    def close(self, index=0):                    # no device.reset()
        dev, self.dev = self.dev, None
        if dev is not None: usb.util.dispose_resources(dev)
    def write(self, index=0, packet=None):       # USBError is not a ConnectionError, so send() cannot hide it
        if self.dev.write(0x02, packet, timeout=1000) != len(packet): raise UsbFault("short write")
    def read(self, index=0):
        r = self.dev.read(0x88, 8, timeout=1000)
        if len(r) != 8: raise UsbFault("short read")
        return r

class Pedal:                                     # one event per press; must be seen released first
    def __init__(self, bit, pressed_level, hold=3):
        self.bit, self.level, self.hold, self.n, self.armed = bit, pressed_level, hold, 0, False
    def update(self, port):
        down = ((port >> self.bit) & 1) == self.level
        self.n = self.n + 1 if down == self.armed else 0     # armed waits for down, unarmed for up
        if self.n < self.hold: return False
        self.n, self.armed = 0, not self.armed
        return not self.armed                    # True only when a full press has just completed
```

The same `Pedal` object runs through idle, preview and marking. A pedal that is still held from the press that started the job cannot cancel it; a new press can.

**(a) Red-dot preview that polls the pedal.** One short list per pass, started from `initial` each time, so the switch to marking later begins from a clean state.

```python
def preview_until_pedal(c, outline, pedal, cancel):
    """outline: closed list of (x, y) ints. Sends no emission-capable command."""
    assert c.laser_configuration == "initial" and c._active_list is None
    c.light_speed = c.dark_speed = PREVIEW_MM_S        # otherwise no jump speed is sent
    def on_poll(port, status):
        if cancel.is_set(): raise Cancelled
        if pedal.update(port): raise PedalPressed       # debounced, release then press
    try:
        while True:
            c.on_poll = None
            c.goto_xy(*outline[0], distance=0xFFFF)     # RT: real position now equals _last_x/_last_y
            c.lighting_configuration()                  # RT ResetList; L ReadyMark, WritePort(light)
            for _ in range(LOOPS):                      # about half a second of tracing per list
                for x, y in outline[1:] + outline[:1]:
                    c.light(x, y)
            c.on_poll = on_poll
            c.initial_configuration()                   # flush, ExecuteList, wait: pedal polled every 5 ms
    except PedalPressed:
        return True
    finally:
        safe_abort(c)                                   # also on Cancelled and UsbFault, which propagate
```

**(b) Hatch marking with cancel checks.** The whole job is built and checked before this is called.

```python
def engrave(c, hatch, pedal, cancel):
    """hatch: list of (x0, y0, x1, y1) ints. Laser parameters are already on c, from local settings."""
    assert c.laser_configuration == "initial" and c._active_list is None
    check_window(hatch); check_limits(c)                # the library would skip or wrap silently
    def on_poll(port, status):
        if cancel.is_set() or pedal.update(port): raise Cancelled   # a press during marking stops it
    try:
        c.light_off()                                   # RT WritePort: red pointer off
        c.goto_xy(hatch[0][0], hatch[0][1], distance=0xFFFF)
        c.on_poll = on_poll
        c.marking_configuration()                       # ARMED: RT Fiber_SetMo(1) goes out here
        for i, (x0, y0, x1, y1) in enumerate(hatch):
            c.goto(x0, y0, distance_limit=LONG_JUMP)    # L JumpDelay when changed, L JumpTo
            c.mark(x1, y1)                              # L MarkTo
            if i % 16 == 15: c.status()                 # cancel, pedal and USB check per chunk
        c.list_delay_time(int(c.delay_end / 10.0))      # end delay, as MeerK40t adds
        c.initial_configuration()                       # flush, run, wait idle, RT Fiber_SetMo(0), bit 0 off
        c.on_poll = None
        return not (c.status() & BUSY)                  # a real reply and an idle board
    except BaseException:
        safe_abort(c)
        raise
```

With the stock waits a cancel is only seen between chunks while the list is being built, and building is far faster than marking. The thread then sits in `wait_ready()` or `wait_idle()` for seconds with no cancel point. The overridden `status()` is what brings a cancel down to about 5 ms plus one round trip.

**(c) Safe abort.**

```python
def safe_abort(c):
    """Idempotent, never raises. False means the laser state is unknown: tell the owner to hit the E-stop."""
    c.on_poll = None                    # the hook must not raise inside abort's own wait
    c.paused = False                    # stock abort() hangs while paused (bug 7)
    ok = True
    try:
        c.abort()                       # RT StopExecute, Fiber_SetMo(0), ResetList, empty list, Fiber_SetMo(0), WritePort
    except Exception:
        ok = False
        for cmd in (c.stop_execute, lambda: c.set_fiber_mo(0), c.reset_list):
            try: cmd()                  # raw commands, no list state involved
            except Exception: pass
    try:
        c.light_off(override_list=False)    # force a realtime WritePort with the red pointer cleared
        ok = ok and not (c.status() & BUSY)
    except Exception:
        ok = False
    return ok                           # if False, also discard this controller object
```

Run `safe_abort` at service start, on SIGTERM and in a systemd `ExecStopPost`. `abort(dummy_packet=False)` is a variant with no wait at all, six realtime commands. Whether the board needs the empty list afterwards is unknown.

## 14. Not settled, and the order to test it

1. Does the B4 enumerate as 9588:9899, and do `GetSerialNo` and `GetVersion` answer with word 0 = 0 and status `0x..20`?
2. Pedal bit and polarity. Watch `read_port()[1]` while pressing. Also note what the door sensor and the E-stop do to the inputs and to USB.
3. Does a pedal press re-run a cached red-light list with our software idle (ReMark)?
4. Red pointer bit (8, then 4), axis orientation, and scale against a ruler with the `.cor` file loaded.
5. In red light only: `abort()` mid-loop; `abort(dummy_packet=False)`; status afterwards; unplugging USB mid-loop (does the dot keep moving?); a 2 s pause between packets (underrun); what `close()`'s USB reset does to a running list.
6. Does the `.cor` file from the machine's USB drive parse here (label, scale)? This needs no laser.
7. Only then marking, on scrap at low power: one line; abort mid-mark; whether `DisableLaser` blocks a mark; polygon delay 100 against 10.
8. Still open on paper: what 0x0040 does compared with 0x0003; what output bit 0 is; the B4's source model and its frequency limits; whether `listWaitForInput` can gate a job on the pedal in hardware.

## Sources

- Local code: `G/`, `GIT/`, `M/`, `B/` as defined at the top.
- PyPI metadata: https://pypi.org/pypi/galvoplotter/json and https://pypi.org/pypi/pyusb/json
- galvoplotter repository and its one issue: https://github.com/meerk40t/galvoplotter and https://github.com/meerk40t/galvoplotter/issues/6
- pyusb 1.3.1 source (`Device.reset`, `read`, error classes): https://raw.githubusercontent.com/pyusb/pyusb/v1.3.1/usb/core.py and https://raw.githubusercontent.com/pyusb/pyusb/v1.3.1/usb/backend/libusb1.py
- libusb `libusb_reset_device`: https://libusb.sourceforge.io/api-1.0/group__libusb__dev.html
- Debian trixie `python3-usb` 1.2.1-2: https://packages.debian.org/trixie/python3-usb
- BJJCZ LMCV4-FIBER-M manual (2015, pin tables, GIN15, ReMark): https://cdn.shopify.com/s/files/1/2222/7859/files/LMCV4-FIBER-M_1.pdf
- BJJCZ LMCFIBER2014-V4 manual: https://cdn.shopify.com/s/files/1/0514/1099/3312/files/Manual_LMCV4-FIBER.pdf
- Raycus RFL-P20QB manual, pins 18 and 19 and 8-bit power (mirror): https://www.manualslib.com/manual/1725704/Raycus-Rfl-P20qb.html
- Raycus RFL-P20Q manual, pin order and 20 kHz minimum (mirror; read only through search excerpts): https://manualshive.com/en/manual/raycus/rfl-p20q/3910789?page=9
- ComMarker support article on the pedal, "IN2" (403 on direct fetch; read only through a search excerpt): https://support.commarker.com/hc/en-us/articles/49951193314457
- LightBurn galvo port settings: https://docs.lightburnsoftware.com/1.7/Reference/DeviceSettings/GalvoPorts/
- Forum reports of mid-job USB disconnects: https://forum.lightburnsoftware.com/t/lightburn-galvo-latest-version-laser-random-disconnects/111196 and https://forum.lightburnsoftware.com/t/disconnected-laser-mid-job/176636

## Independent verification

> Added 2026-11-15 by a second agent that did not write this report. Every claim was re-derived from the sources, not from the report's quotes. Nothing from the downloaded code was run and nothing was tested on hardware. Web search was not available (the session's search budget was used up), so web facts come from direct fetches only: PyPI, the GitHub API, pyusb's source, the libusb and LightBurn docs, Debian's package page and the BJJCZ manual PDF. ComMarker's pedal article returned 403 again.

**Extra evidence used here.**
- `pcap` = `refs\balor-bryce\Documentation\ThreeOvals.pcap`. A second real EZCAD2 recording from the same LMCV4-FIBER-M machine: 12 seconds, 3,358 replies, the device's own USB descriptors and one complete two-packet marking job. The report did not decode it. Read with a parser of my own, as data.
- `pyusb` = the pyusb 1.2.1 source in `station\.venv\Lib\site-packages\usb\`. That is the version Debian trixie ships (python3-usb 1.2.1-2) [vendor: Debian package page]. The logic cited is the same in 1.3.1 on GitHub.
- Other labels and path names are the report's own.

**Result: 17 claims confirmed, 3 confirmed in part (C04, C13, C14), none refuted.** The report is careful and its line numbers are right. The three partial ones each hide something the design needs.

| Claim | Verdict | Evidence | Correction |
|---|---|---|---|
| C01 | confirmed | [code] All 20 files in the wheel's RECORD hash-match (my own run), and the extracted files equal the zip members. The wheel's SHA-256 equals PyPI's, and 0.2.0 is the latest release [vendor: PyPI JSON]. GitHub HEAD is fc35136 of 2023-10-27 [vendor: GitHub API], the same commit as the local clone. The diff is the `source` argument and `self.source = source`. | Git also holds `examples/default.json` and `test/test.json`, which the wheel lacks. Upstream has an open, unmerged pull request (#7, 2026-07-22) that repairs the spooler after an aborted job. |
| C02 | confirmed | [code] usb:13-17, 36, 256-262, 281-283; ctl:18-23, 393-394, 1152-1156. [capture] The descriptors in `pcap`: 9588:9899, one vendor-class interface, four bulk endpoints of 512 bytes (0x01, 0x81, 0x02, 0x88). All 987 + 3,358 replies are 8 bytes. [code] pyusb core.py:974: timeouts are milliseconds. | None. A useful number from `pcap`: replies took 0.12 ms at the median and 6.6 ms at worst. |
| C03 | confirmed | [capture] Word 0 is 0 in all 987 replies of `blobs` and all 3,358 of `pcap`. In `blobs` init, the replies to SetFpkParam2, SetFlyRes and WritePort carry GetVersion's 4C02 0009. | Not every command repeats old data: EnableZ answers 0000 0000. Both recordings are of one machine, not a B4. |
| C04 | partly | [code] usb:237-252, 254-297 and ctl:337-396 behave as claimed. pyusb core.py:957-962 and libusb1.py:910-911: `reset()` is `libusb_reset_device`, a USB port reset [vendor: libusb docs]. | A timeout after part of the data has moved is not an error. pyusb returns the short byte count without raising (libusb1.py:936-940; libusb documents this), and galvoplotter throws away the return value of `write()` (usb:260-262). A truncated 3072-byte packet therefore counts as sent: no retry, no reset, no -1. The retry path runs only when zero bytes moved. |
| C05 | confirmed | [code] ctl:383-396 has no lock. `_list_build_lock` appears only at ctl:751, 1121, 1136, 1143, and `_spooler_lock` only around the queue. M/controller.py:290, 431. | None. MeerK40t needs its lock because it now polls the pedal from a second thread (M/driver.py:887-1019). |
| C06 | confirmed | [code] ctl:451-456 and 444-449. `set_fiber_mo(1)` only at 449 and 456. `list_mark` is called only from 515 and `list_laser_on_point` only from 577. `laser_signal_on` and `list_fiber_open_mo` have no callers. | Coming from lighting, bit 0 goes out through the list or not at all; only Fiber_SetMo(1) is realtime in both branches. `wait_for_input()` also ends in `marking_configuration()` (see C13). |
| C07 | confirmed | [code] ctl:780-830, 475-503, 535-571. [capture] `blobs` init decoded again: from EnableLaser on, the same order and values. | Leaving lighting through `initial_configuration()` also sends Fiber_SetMo(0), WritePort and GetMarkTime (ctl:433-437). All three are harmless. EZCAD2 has one GetVersion and one WritePort(0) in between. |
| C08 | confirmed | [code] ctl:398-400, 676-714. `_sending` is assigned once, at ctl:84. | A consequence worth stating: after a failed read `wait_ready()` returns at once, so the next list packet goes out unchecked. MeerK40t HEAD's waits are the same except for `is_shutdown` (M/controller.py:789-819). |
| C09 | confirmed | [code] ctl:1120-1150, 422-431. | EZCAD2 also sent ExecuteList once, but after the second packet, and then SetControlMode(1) once the data was complete [capture: `blobs` start, end, quit; `pcap`]. Section 6's "EZCAD2 re-sent ExecuteList after a marking packet" is not what the recordings show: `blobs:7339` is one fragment that Balor replays after every packet (B/sender.py:302-310). |
| C10 | confirmed | [code] ctl:750-768, 1124-1125. M/controller.py:821-839 sets `paused = False` first. | None. |
| C11 | confirmed | [code] ctl:406-412, 422-439. | Two more places send Fiber_SetMo(0): `lighting_configuration()` called from marking (ctl:478-480) and `init_laser()` on a reconnect (ctl:810). Neither runs when an exception is raised. |
| C12 | confirmed | [code] ctl:509-571, 423-424, 498-502, 1140-1150. | The skip test compares the caller's value before `int()` with the stored integer, so float input can produce a zero-length mark (ctl:510, 1191-1195). |
| C13 | partly | [code] ctl:1528-1529, 95, 589-617; M/driver.py:352-377, 917; B/sender.py:377-384, 986-987. [capture] Every ReadPort reply (834 in `blobs`, 106 in `pcap`) has FFFA in word 1, and word 3 changes with the machine's state. | `wait_for_input()` raises only when a connection object exists. On a new or disconnected controller `self.connection` is None, so the loop condition at ctl:597-599 is false before `is_shutdown` is touched. No wait happens, and ctl:592 runs `marking_configuration()`, which connects and opens MO. It fails open. Smaller: the 834 status words are 0x0220 (366), 0x0224 (460), 0x0204 (7) and 0x0200 (1). |
| C14 | partly | [code] M/device.py:332-334 and 386-388; M/controller.py:259, 300; B/sender.py:379. [vendor] BJJCZ manual (PDF fetched, text extracted by me): CON4 pin 2 is GIN15, referenced to ground. [capture] Bit 15 is 1 in every ReadPort reply. ComMarker's article gave 403 again, so "IN2" stays unverified. | Still open; only the machine settles it. Four caveats. (a) Input 14 is missing from the claim. Research note 04 found ComMarker's own LightBurn screenshot and two forum owners with the pedal on 14 [vendor and forum, per note 04, not re-checked], and the manual makes In14 (XORG0, CON4 pin 1) a switch-to-ground input [vendor, checked]. (b) "IN2" may be nothing more than the EZCAD2 manual's example for its command-file syntax [vendor, via another agent's text extract; inferred]. (c) Balor's footswitch code is called by none of its scripts and would fire at idle on its own machine, so it is weak evidence for "1 = pressed". (d) Bits 0 and 2 read 0 at idle in both recordings, so no idle level for input 2 can be taken from them. |
| C15 | confirmed | [code] ctl:853-862, 875-876, 921-927, 864-873; M/gui/balorconfig.py:219-222. [capture] EZCAD2 sent WriteCorTable(1) and 4,225 lines, flag 0 then 1, with no replies. | `except OSError` is wider than it looks: pyusb's `USBError` is an `IOError` (pyusb core.py:280). See item 3 below. The scale reading was not checked against a real `.cor` file. |
| C16 | confirmed | [code] ctl:172-176, 36-82, 94-96, 112-113. | A key can also replace a method: `"abort": 0` in the file makes `c.abort()` a TypeError. |
| C17 | confirmed | [code] ctl:1086-1114, 1162-1261, 470-471, 573-587; B/command_list.py:188-193, 340-347, 759-769. [capture] The marking list in `pcap`: QSwitchPeriod 0x03E8, MarkCurrent 0x07FF, LaserOnDelay 0064 with sign word 8000, DelayTime 0x0320 (8 ms) and 0x001E (300 µs). | None. |
| C18 | confirmed | [code] ctl:1208, 1216, 1253, 1255-1261; M/controller.py:1227, 1240, 1287, 1289-1300. | No longer a tie. EZCAD2's real marking list holds `listPolygonDelay 000A 0000` [capture: `pcap`], and MeerK40t's own test expects 000A for its default of 100 (`meerk40t-git/test/test_drivers_galvo.py:14`). Value/10 with no sign word matches EZCAD2. galvoplotter's default would send ten times that [inferred: the EZCAD2 setting on that machine was not recorded]. |
| C19 | confirmed | [code] `top_level.txt`, RECORD and `examples/mark_square.py:5-13` in the wheel. | svgelements 1.9.6 installs a top-level `test` package too (its `top_level.txt` in the dev venv). The dev venv on the PC already holds galvoplotter 0.2.0 as a test oracle (`station/requirements-dev.txt`). That is fine there. Keep it off the Pi. |
| C20 | confirmed | [code] Imports listed again with `ast`. All 15 `.py` files of the wheel compile under CPython 3.13.15 with warnings as errors (compiled only, not run). [vendor] PyPI lists Python 3.13 for pyusb 1.3.1. | The Pi gets pyusb 1.2.1 from apt, not 1.3.1. It predates 3.13; reading its source found only standard modules that still exist. Still not run on 3.13 or on a Pi. |

### Corrections to the report's text

1. **Section 3, "What that can leave behind", item 2.** Wrong for a partial transfer (C04). A truncated packet is accepted in silence. The board then holds a partial 3072-byte packet, and what it does with the next 12-byte command is unknown.
2. **Section 7, bug 1, and section 9.** `wait_for_input()` fails open on a controller with no connection (C13).
3. **Section 6, "Unknown: buffer underrun".** EZCAD2 did not send ExecuteList again (C09). The underrun question itself stays open.
4. **Section 7, bug 17, and section 8.** Use value/10 for the polygon delay (C18). Confirm on the machine by looking at corners.
5. **Section 9.** Add input 14 to the pedal candidates (C14).
6. **Section 3, last sentence.** One of the two forum threads does not name the controller and ended when a LightBurn update fixed it, so it says little about USB drops on BJJCZ boards [forum].
7. **Section 11, frequency.** Another agent's text extract of the Raycus RFL-P10Q/20QE/30Q/50QB manual gives 30 to 60 kHz for the P20QE and 20 to 60 kHz only for the P10Q, with power adjustable from 10 to 100% [vendor, via that extract, not re-fetched]. galvoplotter's 30 kHz default may sit exactly on the floor. Take both limits from the label on the B4's source.

### What the report missed

1. **A partial USB write is silent.** [code] See C04. Our transport must compare the byte count on every write and treat any timeout as fatal. The report's `StrictUsb` sketch does compare; the description of the stock library was the wrong part.
2. **`wait_for_input()` can arm the laser without waiting.** [code] See C13. Delete it from any vendored copy.
3. **A strict transport turns a USB error during the correction-table upload into "no table".** [code] `write_correction_file()` catches `OSError` (ctl:857-862). pyusb's `USBError` is an `OSError` (pyusb core.py:280), and so is `ConnectionError`. With the stock transport a failed write comes back as -1 instead. With a transport that lets `USBError` out, one failed write among the 4,225 lines lands in that handler. If the next command gets through, `WriteCorTable(0)` follows and init carries on with no lens correction. Remove that handler, read and check the `.cor` file before connecting, and raise an error type of our own that is not an `OSError`.
4. **The strict transport can be swapped out without notice.** [code] `disconnect()` sets `connection = None` (ctl:333), and so does the connect latch when it fires (ctl:341). After a `disconnect()` the next command builds a stock `USBConnection` (ctl:345-351). The report says to use a new controller after every disconnect. Make it impossible instead: override `connect_if_needed()` so only our transport can ever be created.
5. **EZCAD2 switches MO inside the list, not with a realtime command.** [capture: `pcap`] Each run of marks is wrapped as listFiberOpenMO(1), 8 ms wait, marks, 300 µs wait, listFiberOpenMO(0). No realtime Fiber_SetMo(1) exists in either recording; all four realtime Fiber_SetMo commands carry 0. [inferred] A list that ends with listFiberOpenMO(0) closes MO by itself even if the Pi has crashed. With galvoplotter's realtime open, MO stays open until the host closes it. End every marking list with the end delay and listFiberOpenMO(0), and keep the realtime close as well. Whether the B4's board honours 0x8021 needs a test.
6. **EZCAD2 ends every finite list with SetControlMode(1).** [capture] After the last SetEndOfList and ExecuteList, in 3 of 3 finite lists (`blobs` end and quit, `pcap`). In the endless red-light stream it is not sent. Balor replays it (B/sender.py:312-315). galvoplotter and MeerK40t never send it. What it does is unknown. MeerK40t working without it on many machines suggests it is optional [inferred]. Add it to the underrun test.
7. **GetMarkTime gives a free end-of-job check.** [capture: `pcap`] The reply was 0x5872 = 22,642 and the board had been BUSY for 0.2264 s, so the unit is 10 µs. Compare it with the expected duration after every job. A list that ran short, or twice, shows up.
8. **The galvoplotter test oracle would lock in its differences from EZCAD2.** [code] `station/requirements-dev.txt` installs galvoplotter to compare our driver's bytes with. Where the two differ, EZCAD2 is the reference: polygon delay (C18), MO in the list (item 5), ExecuteList after the second packet, QSwitchPeriod before MarkCurrent (also MeerK40t HEAD's order, M/controller.py:676-678), SetControlMode(1), and output bit 0 (item 9).
9. **Output bit 0 is not needed for marking on the recorded machine.** [capture: `pcap`] No WritePort precedes the job and the list holds no listWritePort. The only port write is WritePort(0) afterwards. What bit 0 drives on a B4 is unknown, so leave it clear unless a test shows a need.
10. **Pedal noise and press handling.** [vendor: LightBurn docs] LightBurn warns that a start input can fire a job from static or electrical noise, and offers a setting that demands press and release. [vendor: EZCAD2 manual, via another agent's text extract] EZCAD2's Start Mark IO is a software poll of an input for a high level, with an optional pulse mode. Both support the report's debounce design, and both show that the stock programs start a job from software, as ours will.
11. **The board answers fast, so a timeout means a fault.** [capture: `pcap`] 3,358 replies under EZCAD2 on Windows: 0.12 ms at the median, none slower than 6.6 ms. A reply that takes 100 ms is therefore a real fault, not a tight timeout, and a ReadPort poll every 5 ms costs little. [inferred] The Pi's own timing has not been measured.

### Next action

On the first hardware day, before our own driver sends anything, record EZCAD2's USB traffic on the Windows PC (USBPcap with Wireshark, which the owner would need to install): start-up, red light, one pedal press, one small mark. That one recording shows the pedal bit and its level (ReadPort word 1 changes), this machine's start-up values, its polygon-delay and MO encoding, and whether the B4 follows the same ExecuteList and SetControlMode pattern. It settles C14, C18 and items 5, 6 and 9 with EZCAD2 as the only program talking to the laser. Balor's own documentation recommends the same first step.
