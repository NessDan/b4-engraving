# 05 · EZCAD2 `markcfg7` and `.cor` files: what is in them, what LightBurn takes, and an importer plan

Researched 2026-11-15 from source code and the web. **Nothing here was run against a laser, and nobody has opened this B4's own files yet.**
Labels: `[code]` read in source or captured data, with file and line. `[vendor]` vendor or official documentation. `[forum]` user report. `[inferred]` my own reasoning. Where I'm less than sure, I say so.

How the web samples were read: forum attachments went through the fetch tool, which hands the content to a small model and returns its answer. Text files came back as key lists, and I checked those against screenshots and posts in the same threads. Binary `.cor` files came back as damaged text, so for them only the listed size and the first readable characters count as evidence. Screenshots I looked at myself. No sample file is stored in the repo.

| Short name | What it is |
|---|---|
| **GP** | galvoplotter 0.2.0 as pip installs it: `…\scratchpad\refs\pypi-galvoplotter-0.2.0\galvo\controller.py` |
| **MK** | MeerK40t main, September 2026: `…\scratchpad\refs\meerk40t-git\meerk40t\` |
| **BALOR** | Bryce Schroeder's reverse engineering: `…\scratchpad\refs\balor-bryce\`. GPL-3: read, don't copy |
| **A** | `markcfg7.txt`, 10.1 KB, from a machine with an SPI source on an LMCV4 board. LightBurn forum thread 95279, post 7 |
| **B** | `markcfg7.txt`, 10.2 KB, and `JCZ15.cor.txt`, 33.0 KB, from a Monport 30 W Raycus fibre machine. Thread 129239, post 3 |
| **E** | `SN20220520B1O01E.cor.txt`, 66.5 KB, from an EM-Smart 20 W. Thread 70225, post 9 |

`…\scratchpad\` is `<scratch>\`. My check scripts are in its `work05\` folder. Thread links are under [Sources](#sources). Reports 01, 02 and 04 in this folder cover galvoplotter, MeerK40t and the B4 itself; I point to them instead of repeating them.

## What this means for the design

1. **The importer is a small, safe job. Write it.** `[forum]` `markcfg7` is a plain text file: one `[LMC_CFG]` header, then about 390 `KEY=VALUE` lines (section 1). `[inferred]` Parsing it needs no reverse engineering, only care about which keys to believe. It needs no laser either, so commissioning step 7 (copy the stick and import) can move to the front, before the red-dot steps that depend on scale and orientation. (high)
2. **The B4's field is 125 mm, not 110.** `[forum]` An owner's B4 file says `FIELDSIZE=1.250000e+002`, and LightBurn shows 125 mm with the stock `jcz11.cor` in two owners' profiles and in ComMarker's own screenshot (report 04). That is 524.288 galvo units per mm. `[code]` `FieldCalibration.field_size_mm` defaults to 110.0 today (`station\src\laserstation\model.py` L161). `[inferred]` At 110 everything would come out 13.6 % too big: a 73 mm design would be 83 mm wide. Take the value from the files, then measure. 125 is a scale constant; the usable area is still the lens's 110 mm. (medium-high until we see our file)
3. **Don't measure scale with the red dot.** `[vendor]` EZCAD2 and LightBurn both keep a separate offset and scale for the red pointer because it doesn't land where the beam does. `[forum]` B4 profiles show red-dot scales of 1.037, and 1.010 by 1.020 with offsets of −0.70 and −1.50 mm. `[inferred]` Commissioning step 5 (trace a 20 mm square with the red dot, record the scale) would bake a 1 to 4 % error into the engraving. Scale must come from a real mark, and the preview needs its own trim so the dot matches the mark (goal 2). (medium on the size, high that the two differ)
4. **Expect `swap_xy = true` and no flips, then prove it.** `[forum]` `[vendor]` The B4 runs with "Galvo 2 is X" and no negation. `[code]` BALOR's notes give the first position word as Y and the second as X. `[inferred]` So FIELD x should drive the second position word. The arrow test decides. (medium)
5. **Read `.cor` files strictly.** There are two layouts (section 3). `[forum]` Real files of both exist, at exactly the sizes the code implies. `[inferred]` The B4's `jcz11.cor` is probably the integer layout, 33,836 bytes. Our reader should accept exactly two (label, size) pairs and refuse everything else. (medium)
6. **No silent fallback.** `[code]` GP turns a missing file into "no correction" and still logs that it was sent, reads any unknown variant as integers without complaint, and can crash on an odd label (section 3.4). Our service should refuse to open the controller for jobs when the file is missing, changed (SHA-256) or unrecognized.
7. **Pen timing is not in `markcfg7`.** `[forum]` Neither sample has keys for Start TC, Laser Off TC, End TC, Polygon TC, jump speed or jump delays. `[vendor]` Those are pen parameters. `[inferred]` The importer should also read `MarkParam.lib` from the same EZCAD2 folder and offer its `Default` entry as starting values. Report 04 has ComMarker's: Start TC −300, Laser Off 150, End 300, Polygon 100 µs.
8. **Port numbers from the file are candidates, not facts.** `[forum]` The start input is 4 in A and 14 in B; GP and MK default to 15. `[inferred]` The importer reports `STARTMARKPORT` and its level flag, and commissioning step 3 confirms them. A red-light port of -1 does not mean there is no red dot (section 1.2).
9. **Clamp frequency to the source, not to the file.** `[forum]` B4 configs allow 20 to 200 kHz, but ComMarker told a 20 W owner to use 27 to 60 kHz. Report 04 has the source data sheets. (medium)
10. **Leave the connect-time constants alone.** `[code]` GP's defaults are, value for value, what EZCAD2 sent on Bryce's 20 W fibre machine (section 4). `[inferred]` The importer compares a handful of `markcfg7` keys with their stock values and only raises a flag if the B4 differs.
11. **`CORFILE` holds a dead path.** `[forum]` It is an absolute Windows path from the factory PC, on `E:` or `F:`. Resolve it by file name inside the copied folder.
12. **Settings found in EZCAD2 should carry over.** `[code]` GP's conversions for speed, power, frequency and the on and off delays match EZCAD2's own traffic (section 4). Two cautions: polygon delay differs by a factor of ten between GP and MK, and EZCAD2 has a power map that isn't the identity below 20 %.
13. **Keep the stick's folder somewhere outside Git.** `[code]` This repo's `.gitignore` excludes `*.cor` and `markcfg7`. `[inferred]` A rebuilt Pi needs both, so keep the copy on the PC and record the SHA-256 of each file in the commissioning record.

## 1. `markcfg7`

### 1.1 The file

- `[vendor]` It lives in the EZCAD2 folder under `plug\`, has no extension, and is usually named `markcfg7`, sometimes `markcfg0` (LightBurn, Add a Galvo Laser). `[forum]` EZCAD2's F3 dialog is titled "System markcfg7" (screenshot in thread 95279), so the dialog is an editor for this file.
- `[forum]` Structure in both samples: first line `[LMC_CFG]`, no other section, no comments, then `KEY=VALUE` with no spaces. Keys are ASCII: capitals such as `FIELDSIZE`, and C++ member names such as `m_nIPGOpenMoDelayTimeMs`, `dExcelStartX`, `strExcelCorFile`. A and B have the same keys in the same order. (high)
- `[forum]` Numbers: plain integers (`GALVOX=1`, `MAXPWMFREQ=500000`, `-1` for "none") and C `%e` floats with a three-digit exponent (`1.250000e+002`). Python's `float()` reads both. Some values are empty (`PSW=`, `CORFILE=`).
- `[forum]` `STOPIOMSG0` to `15` hold Chinese text in a legacy code page (they arrived as mojibake). `[inferred]` Read the file as bytes, treat keys as ASCII, decode values with `gbk` and `errors="replace"`, and split each line at the first `=`. `CORFILE` contains spaces and backslashes.
- `[forum]` Both samples start with `CFGSIZE=12824`. `[inferred]` That is probably the size of EZCAD2's settings structure, so it works as a format version: warn if ours differs.
- `[forum]` The file is per lens: each lens has its own EZCAD2 folder, `markcfg7` and `.cor` (threads 127956, 147258). Report 04 has the B4 stick's layout: `110mm\` and `200mm\`, each a complete EZCAD2.

### 1.2 Keys that matter to us

Meanings come from the key name, the EZCAD2 manual's section 10.4 `[vendor]`, and matching sample A against the EZCAD2 and LightBurn screenshots posted with it `[forum]`. "B4" is what I expect in our 110 mm file from reports of other B4s; it is a prediction to check, not a fact. `-1` means "none".

| Key | Meaning | Unit | A | B | B4 |
|---|---|---|---|---|---|
| `FIELDSIZE` | Field: side of the square the full 16-bit range spans | mm | 344.1 | 167.5 | 125 |
| `FIELDOFFSETX`, `FIELDOFFSETY` | Field offset | mm | 0, 0 | 0, 0 | 0, 0 |
| `FIELDANGLE` | Field angle | degrees | 0 | 0 | 0 |
| `GALVOX` | Which galvo is X. 1 = galvo 2 (A: LightBurn shows "Galvo 2 is X axis" on). 0 = galvo 1 `[inferred]` | | 1 | 1 | 1 |
| `GALVONEGATE0`, `GALVONEGATE1` | Negate galvo 1, galvo 2 | 0/1 | 0, 0 | 0, 0 | 0, 0 |
| `GALVOASPECT0`, `1` | Scale per galvo, used when there is no `.cor` | % | 77.221, 71.608 | 100, 100 | 100 |
| `GALVODISTOR0/1`, `GALVOHORVER0/1`, `GALVOTRAPEDISTOR0/1` | Distortion, parallelogram and trapezoid coefficients; LightBurn's bulge, skew, trapezoid `[inferred]`. Manual: default 1.0, range 0.875 to 1.125 | ratio | 1.06/0.975, 0.995/1, 1/1 | all 1 | all 1 |
| `ENABLECORFILE`, `CORFILE` | "Use the correction file", and its path | 0/1, path | 1, empty | 1, `E:\software 15\software15\JCZ15.cor` | 1, ends in `jcz11.cor` |
| `LASERTYPE` | 3 = Fiber (B), 4 = SPI (A). Probably 1 = CO2, 2 = YAG, from the dialog's order `[inferred]` | | 4 | 3 | 3 |
| `m_nIPGSerialNo` | Fibre model list. 0 = LightBurn's IPG_YLP (B), 2 = RAYCUS (A) `[inferred]` | | 2 | 0 | 0 |
| `MINPWMFREQ`, `MAXPWMFREQ` | Frequency limits | Hz | 1000, 500000 | 20000, 200000 | 20000, 200000 |
| `m_nIPGOpenMoDelayTimeMs` | Open MO delay | ms | 8 | 8 | 8 |
| `m_bEnableIPGSetPulseWidth` | Q-pulse width control, MOPA only `[inferred]` | 0/1 | 0 | 0 | 0 |
| `ENFPK`, `FPK` | First pulse killer. EZCAD2 shows it as 40 us | µs | 1, 40 | 1, 40 | |
| `ENPWMTICK`, `PWMTICKPERIOD`, `PWMTICKPULSEWIDTH` | Tickle: on, rate, pulse. EZCAD2 shows 5.000 kHz and 1 us | Hz, µs | 0, 5000, 1 | 1, 5000, 1 | |
| `ENABLEANALOGFPK`, `ANALOGFPKMAXV`, `ANALOGFPKMINV`, `ANALOGFPKTIME`, `ANALOGFPKTIME2` | Analog pulse killer: on, max, min, T1, T2 | V, µs | 0, 5, 0, 100, 1000 | same | |
| `POWERMAP0` … `10` | Power map for 0, 10 … 100 % requested `[inferred]` | % | 10, 15, 20, 30 … 100 | same | |
| `MAXSPEED`, `MINSPEED` | Speed limits | mm/s | 10000, 1 | 10000, 1 | |
| `STARTMARKPORT`, `m_nMarkStartPortLowValid`, `STARTSIGNALPULSEMODE` | Start Mark IO: input number, active-low flag, pulse mode | | 4, 0, 1 | 14, 0, 1 | 14 (report 04) |
| `STOPIOHIGH`, `STOPIOLOW` | Stop Marking inputs, as bit masks by active level `[inferred]`. 32 = input 5 | mask | 0, 32 | 0, 0 | |
| `DOORINPORT`, `m_nDoorInportLowValid` | Door input | | 6, 0 | -1, 0 | -1 |
| `REDLIGHTOUTPORT`, `m_nRedLightOutportLowValid` | Red light pointer output | | 8, 0 | -1, 0 | ? |
| `MARKOUTPORT`, `MARKFINISHOUTPORT`, `m_nMarkFinishPulseTimeMs` | Marking and mark-finished outputs, pulse length | , ms | 1, 2, 200 | -1, -1, 10 | |
| `m_bEnableLockInputport`, `m_bEnableUseHardCheckInput` | Input latching options; meaning not established | 0/1 | 0, 1 | 1, 0 | |
| `REDLIGHTSPEED` | Red light speed | mm/s | 7000 | 3000 | 3000 |
| `REDLIGHTOFFSETX`, `REDLIGHTOFFSETY` | Red light offset against the beam | mm | 0, 0 | 0, 3 | |
| `REDLIGHTSCALE`, `REDLIGHTSCALEY` | Red light size, X and Y | ratio | 1.015, 1.015 | 1, 1 | 1.01 to 1.04 |
| `REDLIGHTSHOWCONTOUR`, `REDCONTMODE`, `REDALWAYSSHOW` | Trace the contour, continuous mode, always on | 0/1 | 1, 0, 0 | 1, 1, 0 | |

- `[forum]` Checks that tie sample A to its screenshots: EZCAD2 shows Max PWM 500.000 kHz, Min 1.0000 kHz, pulse reduction 40 us, simmer 80.0, analog T1 100 us and T2 1000 us; LightBurn shows frame speed 7000, red-dot scale 1.015, Red Dot 8, Start Marking 4, Done Marking 2, Door Protect 6, Busy Light 1, all High, "full pulse" on. Every one matches a key above or its neighbour (`SPISIMMERCUR`, `MARKOUTPORT`). (high for these keys)
- `[forum]` Sample B's `CORFILE` is the same path LightBurn complained about in that thread, and its fibre type and 20 to 200 kHz limits are what the owner described. (high)
- **A red-light port of -1 is normal on fibre machines.** `[forum]` B has -1, and a working B4 LightBurn profile has Red Dot set to None (thread 121006). `[code]` GP, MK and BALOR all drive output bit 8, and report 04 found the board manual's "RedPt / OUT8". `[inferred]` Treat -1 as "use bit 8", and confirm by switching it.
- `[inferred]` Families to ignore: `AXIS*` (two external axes, the rotary), `FLY*` and `m_bFly*` (marking on a conveyor), `DYNAMIC_*` and `m_dOutputDaZ*` (3D focus), `dExcel*`, `SPI*`, `CO2*`, `QSWITCH_*`, counters such as `MARKTOTALTIME`, and `PSW` (the dialog's password).

### 1.3 What is not in it

- `[forum]` No key in A or B holds Start TC, Laser Off TC, End TC, Polygon TC, jump speed, jump delays, mark speed, power or frequency. `[vendor]` The manual keeps them apart too: section 10.2 is the "Marking Parameter Base" (pens), section 10.4 the machine parameters.
- `[code]` MK imports EZCAD2's pen library as an INI file: one `[name]` section per saved pen, with keys `LOOP`, `MARKSPEED`, `POWERRATIO`, `FREQ` (Hz), `JUMPSPEED`, `STARTTC`, `LASEROFFTC`, `POLYTC`, `QPULSEWIDTH` (`meerk40t\gui\materialmanager.py` L1619-1851; keys at L1746-1805; file types `*.lib;*.ini` at L239). `[forum]` The file is `MarkParam.lib`, a flat text file (thread 97785). `[inferred]` Report 04 lists a `PARAM` folder on the B4 stick; look there. I have not seen one. (medium)
- `[vendor]` Units, from JCZ's SDK manual as quoted in a search excerpt of a third-party copy: the TC values are in µs and jump speed in mm/s. The EZCAD2 manual adds that Start TC may be negative and Laser Off TC may not.
- `[inferred]` LightBurn shows machine-specific delay defaults after an import (a B4 profile: −300, 150, 300, 100 µs, the same as ComMarker's EZCAD2 default pen in report 04). Since `markcfg7` has no such keys, LightBurn gets them elsewhere in the folder or the owner typed them. Not settled. Report 04 assumed they arrive with `markcfg7`; the two samples say otherwise.

## 2. How LightBurn imports an EZCAD2 configuration

- `[vendor]` In the new-device wizard for a JCZFiber device, the Import EZCAD Config step takes the `markcfg7` file, shows a preview of what it will set, and can be skipped. Lens correction is imported if the file carries it, and a COR file found during the import is loaded without a further step. Docs: Add a Galvo Laser; Galvo and Basic Settings. The docs never list the fields.
- `[forum]` The preview for a B4's 200 mm folder listed: Laser Type Fiber, Fiber Source Type IPG_YLP, Field Size 230 mm, Field Angle 0, Enable PWM yes, Min Freq 20 kHz, Max Freq 200 kHz, Enable Q-Pulse Width no, Open MO Delay, Correction File, Galvo 1 is X no (thread 143748). That is the best list of what it reads.
- `[forum]` The COR path is used as written. On that B4 it pointed at `F:\jczEZCAD for ComMarker B4\200mm\jcz20.cor`, LightBurn could not find it, and the owner had to load the file by hand in Device Settings. Thread 140045 reports the same for `jcz11.cor`.
- `[forum]` With a COR loaded, LightBurn takes the field size from the COR and locks it: 125.00 mm for `jcz11.cor`; 268.2 mm on machine A although its `FIELDSIZE` is 344.1. Bulge, skew and trapezoid are greyed out. Versions 1.6 and 1.7 leave a per-axis Scale trim editable on top of the COR, which is the same idea as our `scale_x` and `scale_y`.
- `[forum]` LightBurn 1.3 refused sample A's `LASERTYPE=4` as an invalid laser type (thread 95279). `[vendor]` Its docs describe a message about an unsupported laser type for rare sources.

| LightBurn setting | Comes from | Evidence |
|---|---|---|
| Field width, height | The `.cor` header when one loads, else `FIELDSIZE` | `[forum]` screenshots, threads 140045, 121006, 95279 |
| Field angle | `FIELDANGLE` | `[forum]` preview list |
| Galvo 1 or 2 is X; Reverse | `GALVOX`; `GALVONEGATE0/1` `[inferred]` | `[forum]` A: `GALVOX=1` and "Galvo 2 is X axis" on |
| Scale, bulge, skew, trapezoid | `GALVOASPECT`, `GALVODISTOR`, `GALVOHORVER`, `GALVOTRAPEDISTOR`, only without a COR | `[vendor]` legacy docs say they can come from `markcfg7`; name matching is `[inferred]` |
| COR file | `CORFILE`, if that exact path exists | `[vendor]` `[forum]` |
| Laser type, fibre type | `LASERTYPE`, `m_nIPGSerialNo` | `[forum]` preview list, A and B |
| Min and max frequency | `MINPWMFREQ`, `MAXPWMFREQ`, Hz to kHz | `[forum]` A: 1 and 500; B: 20 and 200 |
| Open MO delay | `m_nIPGOpenMoDelayTimeMs` | `[forum]` A: 8.000 ms |
| Frame speed; red-dot scale and offset | `REDLIGHTSPEED`; `REDLIGHTSCALE`, `REDLIGHTSCALEY`, `REDLIGHTOFFSETX/Y` | `[forum]` A: 7000 and 1.015 |
| Red Dot, Start Marking, Done Marking, Door Protect, Busy Light: port and level | `REDLIGHTOUTPORT`, `STARTMARKPORT`, `MARKFINISHOUTPORT`, `DOORINPORT`, `MARKOUTPORT` and their `…LowValid` flags | `[forum]` A: 8, 4, 2, 6, 1, same numbers in file and screenshot |
| Require "full pulse" to start | `STARTSIGNALPULSEMODE` | `[forum]` A |
| Jump speed, jump delays, the four TC delays | Not `markcfg7` (section 1.3) | `[inferred]` |

`[inferred]` So LightBurn's port numbers are EZCAD2's port numbers, and both are the bit numbers GP and MK use (0 to 15 in the input word). The pedal test will confirm that in a minute.

## 3. `.cor` correction files

### 3.1 Two layouts

`[code]` As GP and MK read them (GP L864-919; MK `balormk\controller.py` L1070-1133; the integer case also BALOR `balor\sender.py` L241-252). All values little-endian. Report 01 section 10 and report 02 section 5 walk through the code; this table adds the real files.

| | Float layout | Integer layout |
|---|---|---|
| Chosen when | The first 22 bytes are `LMC1COR_1.0` in UTF-16LE | Anything else |
| Label in a real file | `LMC1COR_1.0`, one zero byte after each letter `[forum]` E | ASCII `JCZ_COR_2_1`, then filler up to byte 28 `[forum]` B |
| After the label | 2 bytes unknown, then 63 float64 (0x18 to 0x20F) | 6 bytes unknown (0x16 to 0x1B), then one float64 |
| Scale | Float number 43, at offset 0x170 | The float64 at offset 0x1C |
| Table starts at | 0x210 (528) | 0x24 (36) |
| Each entry | float64 dx, float64 dy, rounded to integers | int32 dx, int32 dy |
| Entries | 65 × 65, row after row | Same |
| File size | 68,128 bytes | 33,836 bytes |
| Real file | E, listed as 66.5 KB | B's `JCZ15.cor`, listed as 33.0 KB |
| Written by | CorFile2 `[inferred]` | The older CorFile and vendors' `jczNN.cor` files `[inferred]` |

- `[forum]` Both sizes match to the tenth of a kilobyte (68,128 / 1024 = 66.5; 33,836 / 1024 = 33.0), and both labels are where the code looks. Until today nobody in this project had evidence of a real integer-layout file or of its label. (medium-high: sizes are as the forum shows them, labels as the fetch tool rendered them)
- `[inferred]` `JCZ15.cor` is the 150 mm lens file of one vendor; the B4's `jcz11.cor` and `jcz20.cor` follow the same naming. So expect the integer layout for ours. Check: 33,836 bytes and `JCZ_COR_2_1` at the start. (medium)
- **The scale is galvo units per mm.** `[code]` MK sets the lens size to 65536 / scale in mm (`balormk\gui\balorconfig.py` L212-223). `[forum]` In `JCZ15.cor` the last bytes of the float at 0x1C read `…tx@`; 65536 / 167.5 = 391.2597 is stored as `b9 92 c0 bc 27 74 78 40`, which ends the same way, and that machine's `markcfg7` has `FIELDSIZE` 167.5. `[forum]` LightBurn shows 125.00 mm for `jcz11.cor`, and a B4 `markcfg7` says 125. (medium-high)

| Field (mm) | 110 | 125 | 167.5 | 230 |
|---|---|---|---|---|
| Scale = 65536 / field (units per mm) | 595.78 | 524.288 | 391.26 | 284.94 |

- **The header scale can be wrong in float files.** `[forum]` Loading E set LightBurn's field to 10 × 10 mm, and a LightBurn developer said his own EM-Smart file came in with infinite limits (thread 70225). `[inferred]` That fits a stored scale of 6553.6, or of zero. `[code]` MK would divide by zero there: the division is outside its `try` (`balorconfig.py` L218-222).

### 3.2 What the table is

`[code]` BALOR ships the table EZCAD2 sent to Bryce's machine, 4,225 entries of five bytes (`balor\default.cor`), and the same lines sit in his captured start-up sequence (`balor\BJJCZ_LMCV4_FIBER_M_blobs.py` L22-4248). I decoded it with `work05\balor_table.py`:

- Entries are offsets in galvo units on a 65 × 65 grid, one node every 1,024 units. Negative values are stored as magnitude + 0x8000.
- The offset is zero at the centre and at all four corners. It grows to ±983 units in one axis and ±1,654 in the other at the middle of the edges (about 1.9 and 3.3 mm on that machine). It is smooth and symmetric.
- `[inferred]` So the table bends the field (barrel and aspect errors) while pinning the corners. Overall size is not in the table. It comes from the scale, which the software uses to turn mm into galvo units. The board presumably interpolates between nodes, as SCANLAB-style tables do. (medium)
- `[code]` Bryce judged the result too inaccurate on his machine and added his own measured calibration on top (`Documentation\examples.txt` L81-90). `[forum]` A B4 owner who made his own correction file ended up at 126 mm, not 125. `[inferred]` `jczNN.cor` looks like one file per lens model, not per machine. Expect about 1 % of residual scale error, which is 0.7 mm across our 73 mm, so measured `scale_x` and `scale_y` trims are needed for a ±0.2 mm jig.

### 3.3 How galvoplotter and MeerK40t read and send it

- `[code]` Both read 22 bytes, compare with `LMC1COR_1.0`, pick a layout, and build 4,225 pairs of 16-bit sign-magnitude words. Both send `WriteCorTable(1)` and then 4,225 `WriteCorLine(dx, dy, flag)` with flag 0 for the first and 1 after, without reading replies, on every connect (GP L921-927, L1469-1479; MK L1135-1141). `[code]` EZCAD2 itself does exactly that: BALOR's capture, L22 and L24-4248.
- `[code]` With no file both send `WriteCorTable(0)` and nothing else (GP L853-856, L875-876).
- `[code]` GP defines `get_scale_from_correction_file` (L864-873) and never calls it. `galvos_per_mm` stays at 500 unless we set it. MK calls its copy only from the settings window.
- `[code]` MK cannot write a `.cor`: its export button saves a placeholder (`balormk\gui\corscene.py` L554-571).
- `[code]` MK today differs from GP in one way: a label that isn't valid UTF-16 is caught and decoded as UTF-8 instead (MK L1074-1077, L1124-1127).

### 3.4 What galvoplotter 0.2.0 gets wrong

Checked by reading the code and by running the same logic on made-up files (`work05\cor_synth_test.py`, `work05\cor_decode_test.py`; Python 3.10, standard library only).

| Case | What GP does | Evidence |
|---|---|---|
| Float file, `LMC1COR_1.0`, 68,128 bytes | Reads it correctly | `[code]` L905-916; synthetic round trip |
| Integer file, `JCZ_COR_2_1`, 33,836 bytes | Reads it correctly. The label decodes to nonsense without an error, with zero or space filler | `[code]` L917-919; synthetic round trip |
| Any other variant | Reads it as integers from 0x24. No error, garbage table. A float-table file with a changed label came out as junk values up to 25,165 | `[code]` L917-919; synthetic |
| Truncated integer file | No error. Missing entries become zero, because `int.from_bytes(b"")` is 0 | `[code]` L898-900; synthetic |
| Truncated float file | `struct.error`, uncaught, on connect | `[code]` L887; synthetic |
| First 22 bytes not valid UTF-16 | `UnicodeDecodeError`, uncaught, on connect. 29 % of random headers do this | `[code]` L868, L914; only `OSError` is caught at L860 |
| Missing or unreadable file | Sends "no table" and carries on. `init_laser` then logs that the correction file was sent | `[code]` L853-862, L789-790 |

`[inferred]` Variants GP would misread, none of them expected on a B4: 25-point and multi-point CorFile2 files if their header differs (`[forum]` LightBurn called them corrupt in 2022, thread 80753; I have no sample); EZCAD3 files; SeaCAD or BSL files such as `sea.cor`. `[forum]` LightBurn staff said in 2022 that the format is undocumented, that CorFile2 output loads, and that older files were not supported then (threads 70681, 72956). LightBurn 1.6 does load `jcz11.cor`.

## 4. From EZCAD2 to galvoplotter and MeerK40t

`[code]` Conversions are GP L1086-1114 and L1202-1261, and MK `balormk\controller.py` L1020-1050 and L1217-1300. They were checked against EZCAD2's own traffic in BALOR's `Documentation\notes.odt` and `scratch 1.odt`: 20 kHz went out as 0x03E8 and 33 kHz as 0x025E; 50 % power as 0x07FF and 90 % as 0x0E65; jump speed 4000 as 0x07F3; Start TC as its size plus a second word of 0x0000 or 0x8000 (`07 80 32 00 00 00`, `07 80 64 00 00 80`); a Laser Off TC of 120 as `08 80 78 00`; End TC 300 as `04 80 1E 00`; an 8 ms MO delay as `04 80 20 03`; polygon delay as `0F 80 0A 00`.

| EZCAD2 | galvoplotter 0.2.0 | MeerK40t | Conversion | Sure? |
|---|---|---|---|---|
| `FIELDSIZE`, or the `.cor` scale | `galvos_per_mm` (speeds only; GP has no mm positions) | `lens_size` | units per mm = 65536 / mm (MK: 65535) | High |
| `GALVOX` | None | `swap_xy`, default on | 1 → FIELD x drives the second position word | Medium |
| `GALVONEGATE0/1` | None | `flip_x`, `flip_y` | Reverses that galvo. MK's default `flip_y` only undoes its screen's y-down | Low |
| `FIELDOFFSETX/Y`, `FIELDANGLE` | None | `rotate`, 90° steps only | mm and degrees, applied in software. Signs unknown | Low |
| `CORFILE` | `cor_file` | `corfile`, `corfile_enabled` | Path | High |
| Pen speed (`MARKSPEED`) | `mark_speed` | `speed` | Word = mm/s × units per mm ÷ 1000, truncated | High |
| Pen jump speed (`JUMPSPEED`) | `travel_speed`, `goto_speed` | `rapid_speed` | Same | High |
| Pen power (`POWERRATIO`, %) | `power` | `power` = % × 10 | Word = % × 4095 ÷ 100. GP doesn't clamp; MK does (L946) | High; see power map |
| Pen frequency (`FREQ`, Hz) | `frequency`, kHz | `frequency`, kHz | Word = 20000 ÷ kHz, in 50 ns steps | High |
| Start TC | `delay_laser_on` | `delay_laser_on` | µs 1:1. GP and MK send a negative value as its size with 0x8000 in the second word | High for the size, medium for the sign: BALOR's notes don't say which EZCAD2 values were negative |
| Laser Off TC | `delay_laser_off` | `delay_laser_off` | µs 1:1 | High |
| End TC | `delay_end`, used only by `dwell` (L580) | `delay_end`, sent only at job end (`driver.py` L330) | EZCAD2 sends `listDelayTime(µs ÷ 10)` after the last mark of every run | Medium: we send it ourselves |
| Polygon TC | `delay_polygon`, sent unchanged (L1255-1261) | `delay_polygon`, sent ÷ 10 (L1289-1300) | EZCAD2's capture shows 10, so ÷ 10 looks right | Medium (report 02, D1) |
| Min and max jump delay, max limit length | `delay_jump_short`, `delay_jump_long`, and a `distance_limit` argument in galvo units that defaults to none (L517-533) | The same two, plus `delay_distance_long` in mm | EZCAD2 interpolates by distance (manual, 10.2); GP and MK switch at the limit. The capture shows wire values 1 to 8; their unit is not settled | Low |
| `m_nIPGOpenMoDelayTimeMs` | `delay_open_mo` | `delay_openmo` | `listDelayTime(ms × 100)` | High |
| `FPK`, µs | `first_pulse_killer` = 200 | Same, labelled µs | Bryce's EZCAD2 showed 40 µs while the wire carried 200 (`sender.py` L68-70; capture L4261). So × 5 `[inferred]` | Low |
| `PWMTICKPERIOD`, `PWMTICKPULSEWIDTH` | `standby_param_1`, `_2` = 2000, 20 | Same | 2000 × 50 ns is half a 5 kHz period; 20 × 50 ns is 1 µs `[inferred]` | Low |
| `m_nIPGTickleFreq` = 80000 `[inferred]` | `pwm_half_period`, `pwm_pulse_width` = 125, 125 | Same | 2 × 125 × 50 ns is one 80 kHz period | Low |
| `ANALOGFPKMAXV`, `MINV`, `TIME`, `TIME2` | `fpk_max_voltage` … = 4091, 1, 409, 100 | `fpk2_p1` … `p4` | Stock 5 V, 0 V, 100, 1000 µs gave these on the wire. Formula unknown | Low |
| `REDLIGHTSPEED` | `light_speed` | `redlight_speed` | mm/s | High |
| `REDLIGHTOUTPORT` | `light_pin` = 8 | `light_pin` = 8 | Bit number. -1: keep 8 | Medium |
| `REDLIGHTOFFSETX/Y`, `REDLIGHTSCALE`, `…SCALEY` | None | `redlight_offset_x/y`; no scale | mm and ratio, applied to preview points only | Medium |
| `STARTMARKPORT`, `m_nMarkStartPortLowValid` | `footpedal_pin` = 15, stored and unused | `footpedal_pin` = 15, `pedal_active_low` | Bit number and level | Medium |
| `DOORINPORT`, `STOPIOHIGH`, `STOPIOLOW` | None | None | Bit number; masks | Medium |
| `MINPWMFREQ`, `MAXPWMFREQ` | None: GP has no limits | None | Hz ÷ 1000 | High |
| Pen loop count (`LOOP`) | None | passes | Count | High |

- **Connect-time constants.** `[code]` Decoding BALOR's capture (`work05\init_tail.py`; `BJJCZ_LMCV4_FIBER_M_blobs.py` L4249-4281) gives, after the table: enable laser; control mode 0; laser mode 1; delay mode 1; timing 1; standby 2000, 20; pulse killer 200; PWM half period 125; PWM pulse width 125; MO off; pulse-killer set 4091, 1, 409, 100; fly resolution 0, 99, 1000, 25; write port 0; enable Z; analog port 2047; enable Z. Those are GP's defaults exactly (GP L53-70, L780-830). `[inferred]` They are right for a machine like Bryce's, a 20 W Q-switched fibre on an LMCV4 board, which is what the B4 20 W is believed to be. The formulas in the table that tie them to `markcfg7` keys are guesses that happen to fit stock values.
- **Power map.** `[forum]` Both samples carry the same `POWERMAP`: 10, 15, 20, 30 … 100. `[inferred]` If that means 0 % → 10 % and 10 % → 15 %, EZCAD2 raises requests below 20 % and leaves the rest alone. GP is linear. `[code]` In BALOR's capture 33 %, 50 % and 90 % went out unmapped. Whether the map applies to fibre sources at all is not settled; keep test-grid powers at 20 % or more when carrying EZCAD2 settings over, or compare one mark.
- **Minimum speed.** `[code]` One speed step is 1000 ÷ units per mm, 1.9 mm/s at 125 mm, and GP truncates. A speed under one step becomes 0. Enforce a floor in our own limits.

## 5. Importer plan

### 5.1 Shape

A local command, for example `laserctl import-ezcad <copied-folder> --lens 110mm --out <dir>`. It never talks to the laser or the network, never changes the input folder, and never writes the live `station.toml`. It writes three things into `<dir>`:

- `proposed.toml`: a fragment for `FieldCalibration` and the controller section, with every value commented with its source key.
- `import-report.json` and a readable summary: every key it used, the raw text, the converted value, a trust level, and the list of physical checks still owed.
- A copy of the `.cor` file it chose, with its SHA-256, to be installed next to `station.toml`.

The operator, or `laserctl` at their confirmation, applies the fragment after reading the diff. That keeps the rule that laser settings come only from local files a person has seen.

A sketch of the fragment, filled with the values predicted for the B4. The key names are a proposal; `station.toml` has no schema yet.

```toml
# from 110mm\plug\markcfg7 (sha256 ...) and 110mm\jcz11.cor (sha256 ..., JCZ_COR_2_1, 33836 bytes)
[field]
field_size_mm = 125.0        # .cor scale 524.288; FIELDSIZE=1.250000e+002 agrees
swap_xy = true               # GALVOX=1
flip_x = false               # GALVONEGATE0=0, GALVONEGATE1=0; the arrow test decides
flip_y = false
scale_x = 1.0                # measured trims, set after the first mark
scale_y = 1.0
cor_file = "/etc/laser-station/jcz11.cor"

[candidates]                 # confirmed or overwritten by the doctor steps
pedal_bit = 14               # STARTMARKPORT=14
pedal_active_low = false     # m_nMarkStartPortLowValid=0
red_dot_bit = 8              # REDLIGHTOUTPORT=-1, so the usual bit
frequency_khz = [20.0, 200.0]  # MINPWMFREQ, MAXPWMFREQ; the source's range is narrower
preview_speed_mm_s = 3000.0  # REDLIGHTSPEED
preview_scale = [1.0, 1.0]   # REDLIGHTSCALE, REDLIGHTSCALEY
preview_offset_mm = [0.0, 0.0]  # REDLIGHTOFFSETX, REDLIGHTOFFSETY
```

### 5.2 Steps

1. **Find the files.** Walk the folder without following links. Collect every `plug\markcfg7` (any case; note `markcfg0` but don't use it), every `*.cor`, every `MarkParam.lib`, and note whether `Lmcv2u.sys` is there. If there is more than one lens folder, `--lens` is required. Never guess.
2. **Parse `markcfg7`** as in section 1.1. Refuse a file without `[LMC_CFG]` on its first line, with a repeated key, with a line that has no `=`, or over 1 MB. Keep unknown keys in the report untouched.
3. **Check what kind of machine it describes.** `LASERTYPE` must be 3. Report `m_nIPGSerialNo` and `m_bEnableIPGSetPulseWidth`, expected 0 and 0. Warn if `CFGSIZE` isn't 12824.
4. **Field and axes.** Read `FIELDSIZE`, `FIELDOFFSETX/Y`, `FIELDANGLE`, `GALVOX`, `GALVONEGATE0/1`, `ENABLECORFILE`, `CORFILE`. Propose `swap_xy = (GALVOX == 1)`. Report the negate flags as they are and leave `flip_x` and `flip_y` false unless the arrow test says otherwise. A non-zero offset or angle goes into the report as a warning, not into the transform.
5. **Find the `.cor`.** Take the last path component of `CORFILE`, splitting on both `\` and `/`, and look for that name, ignoring case, inside the chosen lens folder. Exactly one match is required.
6. **Read the `.cor` strictly.** Accept only (`LMC1COR_1.0` in UTF-16LE, 68,128 bytes) or (ASCII `JCZ_COR_2_1`, 33,836 bytes). Read the scale and all 4,225 pairs. Refuse non-finite numbers and any offset of 0x8000 or more. Report the largest offsets and whether the centre and corners are near zero.
7. **Cross-check the field.** Field from the file = 65536 / scale. It must lie between 50 and 400 mm and agree with `FIELDSIZE` within 0.5 %. If they disagree, stop and show both; a person picks. Propose `field_size_mm` and leave `scale_x` and `scale_y` at 1.0 for the measured trims.
8. **No `.cor` in use** (`ENABLECORFILE=0`): allowed only if every distortion coefficient is 1.0 and both `GALVOASPECT` values are 100. Otherwise stop: we don't implement EZCAD2's parametric correction, and nobody has published its formulas.
9. **Ports.** Report `STARTMARKPORT` with its level flag and pulse mode as the pedal candidate, `REDLIGHTOUTPORT` as the red-dot candidate (8 when -1), and the door and stop inputs. These go into the report and into a `candidates` table that the doctor steps confirm or overwrite.
10. **Limits and preview.** Propose the frequency window from `MINPWMFREQ` and `MAXPWMFREQ`, and narrow it to the source's range from the material settings (27 to 60 kHz for a 20 W B4, per ComMarker). Propose preview speed from `REDLIGHTSPEED` and the preview trim from the red-light scale and offset keys.
11. **Connect-time constants.** Compare `FPK`, `PWMTICKPERIOD`, `PWMTICKPULSEWIDTH`, the four `ANALOGFPK` values, `m_nIPGTickleFreq` and `m_nIPGOpenMoDelayTimeMs` with the stock values 40, 5000, 1, 5, 0, 100, 1000, 80000 and 8. All equal: keep our defaults. Any difference: flag it and change nothing.
12. **Pens.** If `MarkParam.lib` is there, list each section with speed, power, frequency, the TC values and jump speed, in our units. Offer `Default` as starting values for the test grid. Never write them into a material profile.

### 5.3 Trust: what the file may decide and what a test must

| Value | From the file | Confirmed by | Why not trust the file |
|---|---|---|---|
| Units per mm | Starting value | Mark a 60 × 40 mm rectangle on card or scrap at low power, measure with calipers, set `scale_x` and `scale_y` | Generic per-lens `.cor`; header scale wrong in some files; ComMarker's own screenshots show both 110 and 125 (report 04); the red dot can't stand in for the beam |
| Axis swap and flips | Prediction | Red-dot trace of a letter F or an arrow | A wrong guess engraves a mirror image |
| Correction table | Loaded as is | Once: mark a 90 mm square, compare the four sides and two diagonals | Shows the table is applied and the layout was read correctly |
| Pedal bit and level | Candidate | Watch the input word while pressing | The only thing that may fire the laser |
| Red-dot bit | Candidate, 8 if -1 | Switch it on and off and look | Wrong bit drives some other output |
| Red-dot scale and offset | Starting value | Red outline against a marked outline on the same card | Goal 2: the preview must match the engraving |
| Door and stop inputs | Recorded only | Watch the bits | Unused on an open B4 (report 04) |
| Frequency range | Outer bound | Source nameplate and data sheet | The file allows 20 to 200 kHz; the source may not |
| Pen delays, jump speed and delays | Starting values | Line starts, ends and corners on the test grid, under a loupe | Quality only |
| Power scale | Assumed linear | One square in EZCAD2 and one from the station at the same settings | Power map |
| Field offset and angle | Warning if non-zero | The jig alignment target | Belongs in the jig calibration |

Fine to take as written: open MO delay, red-light speed, laser type as a consistency check, and the connect-time constants when step 11 finds stock values.

### 5.4 Tests for the importer

- Synthetic files for both `.cor` layouts with a known pattern and scale, plus the failure cases of section 3.4. My throwaway versions are in `work05\`.
- A synthetic `markcfg7` built from the key list in section 1.2, including a GBK message line, an empty value, a `CORFILE` with spaces, a duplicate key and a missing header.
- With the owner's agreement: the two public samples A and B as fixtures. They are other people's machine files posted on a forum, so keep them out of the repo unless he says otherwise.
- Tomorrow: run it on the real folder before anything else touches the laser, and compare the report with the "B4" column in section 1.2.

## 6. Where the sources disagree

1. **Field size for the 110 mm lens.** `[forum]` 125 mm: an owner's `markcfg7`, and LightBurn with `jcz11.cor` in several profiles; one owner's own calibration gave 126. `[vendor]` 110 mm: ComMarker's EZCAD2 screenshot and its wizard step (report 04). `[forum]` Forcing 110 in LightBurn made the output far too large. `[inferred]` The other vendor files follow the same pattern of a field larger than the lens name: 167.5 mm for a 150 lens (`JCZ15.cor`) and 230 mm for the B4's 200 lens. I believe 125.
2. **`FIELDSIZE` against the `.cor` scale.** Equal on machine B. On machine A LightBurn shows 268.2 mm from a COR while the file says 344.1; that file has an empty `CORFILE`, so the two were not made together. Hence step 7.
3. **Red pointer bit.** 8 in GP's code, MK, BALOR and sample A. 4 in GP's own example `default.json`. -1 in sample B and None in a working B4 profile.
4. **Pedal input.** 15 in GP and MK. 14 in sample B and in ComMarker's screenshot (report 04). 4 in sample A. A ComMarker support article, visible to me only as a search excerpt, says "IN2" for an unnamed product and software.
5. **First pulse killer.** MK labels its default 200 as µs. Bryce's EZCAD2 showed 40 µs for the same wire value.
6. **Open MO delay.** LightBurn's import preview printed 8000 ms; its settings page and the key name say 8 ms.
7. **Reset.** EZCAD2's captured start-up sends command 0x0003 before the table. GP and MK send 0x0040 (report 02, section 9).
8. **MK's second pulse-killer set.** `[code]` MK reads parameter 4 from the setting for parameter 3 (`balormk\controller.py` L869), so it sends 409 twice. GP sends 409 and 100, as EZCAD2 did.

## 7. Not settled

1. Our B4's files: the stick's real layout, every value in the "B4" column, the size and label of `jcz11.cor`, and whether a `MarkParam.lib` is there.
2. What sits in bytes 11 to 27 of a `JCZ_COR_2_1` header, and what the other 62 header floats of an `LMC1COR_1.0` file mean.
3. Whether EZCAD2 applies anything besides the table and the scale when a `.cor` is in use: the `GALVOASPECT` values, the field offset and the angle.
4. How 25-point and multi-point CorFile2 files are laid out.
5. `LASERTYPE` values other than 3 and 4, and the `m_nIPGSerialNo` list.
6. The wire unit of the jump delay, whether 0x8000 in the laser-on delay's second word really means negative (ComMarker's Start TC is −300), and where LightBurn gets its delay defaults.
7. Whether `POWERMAP` applies to a fibre source.
8. Which way `FIELDANGLE`, the offsets and the negate flags act.
9. What `m_bEnableLockInputport` and `m_bEnableUseHardCheckInput` change on the board.

The quickest way to close items 3, 6 and 7, and to check every "Low" row in section 4: capture EZCAD2's USB traffic once on the Windows PC (start-up, one small square, one pedal press), the way BALOR's `Documentation\examples.txt` L44-53 describes. It needs USBPcap installed on that PC, which is the owner's call.

## Appendix: every key in samples A and B, in file order

For building a synthetic test file and for recognizing unknown keys. The list was transcribed by the fetch tool, so a rare key may be misspelled here: the importer must not fail on a key it doesn't know. `0/1` means two keys with those suffixes; `0..10` means eleven.

- `[LMC_CFG]`, `CFGSIZE`, `LASERTYPE`, `FIELDSIZE`, `FIELDOFFSETX`, `FIELDOFFSETY`, `FIELDANGLE`, `GALVOX`, `GALVODISTOR0/1`, `GALVOHORVER0/1`, `GALVOTRAPEDISTOR0/1`, `GALVOASPECT0/1`, `GALVONEGATE0/1`
- `ENPOWERANALOGOUT`, `ENFREQANALOGOUT`, `ENPWMOUT`, `MAXPWMFREQ`, `MINPWMFREQ`, `ENPWMTICK`, `PWMTICKPERIOD`, `PWMTICKPULSEWIDTH`, `ENFPK`, `FPK`, `STARTCMDBLOCK`
- Each with `0/1`: `ACTIVEAXIS`, `INCERTAXIS`, `AXISID`, `AXISROTATE`, `AXISZEROFLAG`, `AXISZERODIR`, `AXISSTEPPERRO`, `AXISDISTPERRO`, `AXISMINPOS`, `AXISMAXPOS`, `AXISMINSPD`, `AXISMAXSPD`, `AXISMAXG00SPD`, `AXISZEROSPD`, `AXISGEARRATIO`, `AXISPARTDIA`, `AXISACCTIME`, `AXISZEROOFFSETE`, `AXISRETSPACE`, `AXISCOMP`, `AXISHEAR`, `AXISTIMEOUT`, `AXISACCURATEZERO`
- `ENSTARTMARKSIGNAL`, `ENFLYMARK`, `FLYRIGHT2LEFT`, `FLYCONTINUEMODE`, `FLYCONTINUEMODETOTALNUM`, `FLYSPEED`, `ENPOWERADJUSTDELAY`, `MINPOWERDELAY`, `MAXPOWERDELAY`, `MAXFREQDELAY`, `ENMARKSTARTDELAY`, `MARKSTARTDELAY`, `MARKFINISHDELAY`, `MINLINELEN`, `ARCTOL`, `AFTERMODE`, `AFTERPOSX`, `AFTERPOSY`
- `REDLIGHTSPEED`, `REDLIGHTOFFSETX`, `REDLIGHTOFFSETY`, `REDLIGHTOUTPORT`, `REDLIGHTSCALE`, `REDLIGHTSCALEY`, `REDLIGHTSHOWCONTOUR`, `REDLIGHTINPORT`, `DOORINPORT`, `PULSEWIDTHREVERSE`, `ENABLEANALOGFPK`, `FPKDIRLOWTOHIGH`, `ANALOGFPKMAXV`, `ANALOGFPKMINV`, `ANALOGFPKTIME`, `ANALOGFPKTIME2`
- `MARKOUTPORT`, `MARKFINISHOUTPORT`, `STARTMARKPORT`, `LASERPOWERPORT`, `SPLITMARKNOGOTOSTARTPOS1`, `SPLITMARKNOGOTOSTARTPOS2`, `ENABLEDIGITALQSWITCH`, `IPGSLEEPTIME`, `HWFLYMARKBYORDER`, `FLYDISCHECKSTARTPORT`, `TOTALPARTNUM`
- `m_nIPGOpenMoDelayTimeMs`, `m_nIPGSerialNo`, `m_bEnableCo2QuickPulseMode`, `m_bPowerOffSaveFile`, `m_bDisableContinueOptimizeMode`, `SIDEREDLIGHTOUTPORT`, `SIDEREDLIGHTOUTPORTLOWVALID`, `m_nLaserReadyOutport`, `m_nLaserReadyOutportLowValid`, `m_nLaserReadyInport`, `m_nLaserReadyInportLowValid`, `m_bEnableMarkPause`, `m_bEnableLockInputport`, `m_dMarkTimeRatio`
- `POWERANALOGMAP0..10`, `POWERMAP0..10`, `FREQANALOGMAP0..10`, `PIXELMAP0..10`, then `CURRENTMAP0_0`, `CURRENTMAP1_0` through `CURRENTMAP0_10`, `CURRENTMAP1_10`
- `STOPIOHIGH`, `STOPIOLOW`, `STOPIOMSG0..15`, `PSW`, `ENABLECORFILE`, `CORFILE`, `AUTORESETCOUNT`, `STARTSIGNALPULSEMODE`, `DISMARKWHENREACHTOTALCOUNT`, `FLYHWENABLE`, `FLYSIMU`, `FLYMULTI`, `MARKTOTALTIME`, `MARKTOTALTIMEMS`
- `DYNAMIC_RADIUS_0`, `DYNAMIC_Z_0` through `DYNAMIC_RADIUS_9`, `DYNAMIC_Z_9`, `ENABLE_DYNAMIC`, `INCREMENTZ`, `MICROINCREMENTZ`, `LINEARZ`, `DYNJUMPSPEED`, `DYNMARKSPEED`, `RECTLENGTH`, `ENCO2FPK`, `CO2FPKSTARTPOWER`, `CO2FPKINCPOWER`, `SHOWSTARTDLG`, `ENEXEBATFILE`, `REDCONTMODE`, `REDALWAYSSHOW`, `SPIWAVE`, `SPICONTINUES`, `SPISIMMERCUR`, `STEPMARKMODE`, `MAXSPEED`, `MINSPEED`
- `m_nRedLightOutportLowValid`, `m_nMarkOutportLowValid`, `m_nMarkFinishOutportLowValid`, `m_nMarkFinishPulseTimeMs`, `m_nMarkStartPortLowValid`, `m_nMarkLaserPowerPortLowValid`, `m_nRedInportLowValid`, `m_nDoorInportLowValid`, `DYNAMIC_Z_OUTSIDE`, `DYNAMIC_MODE`, `m_nEnableAnalogCurrentFpk`, `m_nAnalogCurrentFpkTime`
- `m_bReverseEncoder`, `m_bEnFlyEncoderFixOffset`, `m_dFlyEncoderFixOffset`, `m_nFlayEncoderFixOffsetDelayTime`, `m_bFlyEncoderLowSpeedMode`, `m_bFlyEncoderAddToY`, `m_bEnableExcelCorFile`, `dExcelStartX`, `dExcelEndX`, `dExcelSpaceX`, `dExcelStartY`, `dExcelEndY`, `dExcelSpaceY`, `strExcelCorFile`
- `QSWITCH_StartTime`, `QSWITCH_HighTime`, `FLY_ENHARDSTARTSIGNAL`, `FLY_STARTINPORT`, `m_nEnableIPGTickle`, `m_nIPGTickleFreq`, `m_bIPGEnableLaserLeakHandle`, `m_bHwFlyEnMarkHoldEntOrder`, `m_nFirstLaserOnComp`, `m_nFirstLaserOnPtX`, `m_nFirstLaserOnPtY`, `m_bEnableIPGSetPulseWidth`, `m_bEnableOutputDaZ`, `m_dOutputDaZDelayMs`, `m_bEnableHideLaserType`, `m_bEnableUseHardCheckInput`, `m_bDisableCheckLaserState`, `m_bAlarmIsSizeBigThanPeri`, `m_bEnableEncoderOnlyA`, `m_nAlarmOutport`, `m_nAlarmOutportLowValid`, `m_bEnableIPGPrepump`, `m_nEnableLaserExtOutput`, `m_nEnableFiberLaserStateCheckInMarking`
- For each index 0 to 16, in turn: `m_dOutputDaZMap`, `m_dOutputDaZScale`, `m_dOutputScaleX`, `m_dOutputScaleY`

## Sources

| Source | What I used it for |
|---|---|
| LightBurn forum 95279, <https://forum.lightburnsoftware.com/t/trying-to-get-lightburn-to-work-with-a-jcz-lmcv4-spi-controller/95279>. File: <https://forum.lightburnsoftware.com/uploads/short-url/2ClX3uQpu1MhTiQVVh962bIqEgu.txt> | Sample A, with EZCAD2 and LightBurn 1.3.01 screenshots of the same machine |
| LightBurn forum 129239, <https://forum.lightburnsoftware.com/t/fiber-monport-with-30w-raycus-with-wrong-config-file/129239>. Files: <https://forum.lightburnsoftware.com/uploads/short-url/hIeCuZ55LT16So9Xa27IQummwBl.txt>, <https://forum.lightburnsoftware.com/uploads/short-url/gjfJ3FQD4G85QKY2TSteL8zfxK2.txt> | Sample B and `JCZ15.cor` |
| LightBurn forum 70225, <https://forum.lightburnsoftware.com/t/galvo-issue-you-have-no-layers-in-your-project-set-to-output/70225>. File: <https://forum.lightburnsoftware.com/uploads/short-url/1neoeer0OfE1k5zlMh5HwUENLr3.txt> | Sample E; the 10 × 10 mm field |
| LightBurn forum 140045, <https://forum.lightburnsoftware.com/t/commarker-b4-20w-initial-setup-issues/140045> | B4: `FIELDSIZE` 125, `jcz11.cor`, two settings screenshots |
| LightBurn forum 121006, <https://forum.lightburnsoftware.com/t/commarker-b4-20w-import-find-my-laser/121006> | B4: full settings screenshot, the galvo fix, ComMarker's 27 to 60 kHz |
| LightBurn forum 143748, <https://forum.lightburnsoftware.com/t/markcfg7-cor-error-on-commarkerb4-install/143748> | B4 200 mm: import preview, dead COR path, 230 mm |
| LightBurn forum 70681, 72956, 80753, <https://forum.lightburnsoftware.com/t/correction-file-does-not-work/70681>, <https://forum.lightburnsoftware.com/t/ezcad2-cor-file-not-accepted-corfile2-file-needed/72956>, <https://forum.lightburnsoftware.com/t/25-point-calibration-corfile-corrupt/80753> | Staff statements on COR support |
| LightBurn forum 97785, 127956, 147258, <https://forum.lightburnsoftware.com/t/what-is-markparam-lib/97785>, <https://forum.lightburnsoftware.com/t/file-needed-raycus-rfl-p30qs-shipped-with-incorrect-markcfg7-file/127956>, <https://forum.lightburnsoftware.com/t/help-with-markcfg7-markcfg0/147258> | `MarkParam.lib` is text; files are per lens |
| LightBurn docs, <https://docs.lightburnsoftware.com/2.1/GetStarted/AddGalvo/>, <https://docs.lightburnsoftware.com/2.1/Reference/DeviceSettings/GalvoBasicSettings/>, <https://docs.lightburnsoftware.com/2.1/Reference/DeviceSettings/GalvoPorts/>, <https://docs.lightburnsoftware.com/galvo/ConfigureGalvoSettings.html> | The import step, COR loading, setting meanings |
| EzCad2UNI User's Manual (JCZ), <https://cdn.shopify.com/s/files/1/0514/1099/3312/files/Manual_EZCAD2.pdf>, sections 10.2 and 10.4 | F3 dialog and pen parameter meanings |
| JCZ MarkEzd.dll SDK manual, third-party copy, <https://www.scribd.com/document/219503961/Dynamic-Link-Library-for-developing-software-pdf> | Pen parameter units. Seen only as a search excerpt |
| ComMarker support, <https://support.commarker.com/hc/en-us/articles/49951193314457> | The "IN2" pedal note. Seen only as a search excerpt |
| Local code and data | GP, MK and BALOR, at the lines given in the text |
