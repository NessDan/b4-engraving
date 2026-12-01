# 04 · ComMarker B4 20W: source, lenses, vendor settings, ports, Linux reports

> CORRECTION (independent check, 2026-11-15): no claim was refuted, but three critical ones need a caveat. The pedal may not be purely software-polled in EZCAD2 (C4). A failed USB read looks like a pedal press (C13). ComMarker's own pictures contradict each other on field size and axis, so they prove nothing for our unit (C5, C7). Details are in [Independent verification](#independent-verification) at the end.

Researched 2026-11-15 from vendor documents, forums and source code. **Nothing here was tested on the machine.**
Labels: `[code]` read in source, with file and line. `[vendor]` vendor or official documentation. `[forum]` user report. `[inferred]` my own reasoning. Each important statement also says how sure I am: (high), (medium) or (low).

Code folders are under `<scratch>\refs\`:
**GP** = `pypi-galvoplotter-0.2.0\galvo\`, **MK** = `meerk40t-git\meerk40t\balormk\`, **BALOR** = `balor-bryce\balor\`, **LOADER** = `lmcv2u-loader\`.

How the vendor pages were read, so someone else can repeat it: `support.commarker.com` answers 403 to scripted page fetches, but its public help-centre data is readable at `https://support.commarker.com/api/v2/help_center/en-us/articles/<id>.json`. Most of the settings are only in screenshots (`https://support.commarker.com/hc/article_attachments/<id>`), which I opened and read myself. The PDFs (B4 manual, BJJCZ board manuals, EZCAD2 manual, MAX leaflet) were converted with `pdftotext` and read as text.

## What this means for the design

1. **The pedal bit is not known, and the libraries' default is probably wrong for this machine.** `[vendor]` ComMarker's own LightBurn screenshot, published in a B4 article but taken from a B6 MOPA profile, shows Start Marking on port **14** and Door Protect on port **15**. `[code]` galvoplotter and MeerK40t both default the pedal to bit **15** (GP `controller.py` L50, MK `device.py` L332-334). `[inferred]` Make the pedal bit and its pressed level local settings with no default, refuse to arm until both are set, and ship a small "show me the input bits" command for tomorrow. (high that the two sources disagree; medium that the B4 is 14)
2. **In the vendor's software the pedal is an input the PC reads; it does not fire the laser by itself.** `[vendor]` EZCAD2 manual: "In idle state, the software will start mark if detect the high level voltage from the appointed port." `[inferred]` So "only the pedal starts emission" is a rule our service enforces, not something the hardware gives us. One exception to rule out tomorrow: the BJJCZ board has a hardware **ReMark** pin that repeats whatever list is in its memory (section 4). (high for EZCAD2 and LightBurn; medium that the B4 has no hardware path)
3. **Use 125 mm, not 110 mm, as the first guess for the field with the 110 lens.** `[vendor]` ComMarker's LightBurn screenshot for the B4 shows Width and Height 125.0 mm with `jcz11.cor` loaded. `[forum]` A B4 20W owner found `FIELDSIZE 1.250000e+002` in his `markcfg7`, and forcing 110 made everything too large. `[inferred]` That is about 524.3 galvo units per mm (65536 / 125), not galvoplotter's default 500 and not the 595.8 that a 110 mm field would give. Read `FIELDSIZE` in our own `markcfg7` and then measure a marked square. (medium: one vendor EZCAD2 screenshot shows 110.00, section 3)
4. **The axes are swapped.** `[vendor]` Both EZCAD2 ("Galvo2=X") and LightBurn ("Galvo 2 is X axis") are set that way for the B4, with no reversal on either galvo. `[forum]` Without it, a B4's output came out upside down and mirrored. `[inferred]` Our transform needs swap, flip-X and flip-Y as settings, and the first red-light test must be a shape with no symmetry, such as a letter F. (high for the vendor setting; low for the exact flips in our own code)
5. **Zero power is not off.** `[forum]` A B4 20W marked at 0 %, and ComMarker support answered that the source has a minimum output of about 1–10 %. `[vendor]` Both candidate 20 W sources list a power range of 10–100 %. `[inferred]` Never use power to make a move safe. Only jump moves with the laser gate closed are safe. (high)
6. **Local laser settings need limits.** `[vendor]` ComMarker sets frequency 20–200 kHz for the non-MOPA B4. The 20 W sources are rated about 20–60 kHz. `[inferred]` Validate frequency to 20–200 kHz and prefer 30–60, power to 10–100 %, and reject pulse-width settings: this source has none. (medium)
7. **Stay on the 110 lens.** `[vendor]` Only the 110 lens has factory red-dot alignment; the 200 lens means refocusing and its own correction file. `[inferred]` Our 73 × 43 mm area fits the 110 lens with room to spare, and the smaller field gives the smaller spot. (high)
8. **The emergency stop removes the USB device.** `[vendor]` The manual lists "emergency button not pressed" as a condition for the PC to see the machine. `[forum]` On a B4 the device was missing from `lsusb` until the stop was released. `[inferred]` The service must treat "USB device gone" as a normal state, mark any job in progress as failed, and run the whole init again (correction table included) when the device returns. (high)
9. **Expect `9588:9899` and no firmware step.** `[forum]` A ComMarker B4 30W MOPA showed `ID 9588:9899 BJJCZ USBLMCV4` on Linux Mint and worked once a udev rule was added. `[code]` That is the ID GP and MK look for (`usb_connection.py` L13-14 in both). If `lsusb` shows `9588:9980` instead, MK carries a loader that needs no Windows file (section 6). (medium for our 20W unit: same family, different source)
10. **Door Protect = 15 is real ComMarker guidance, but it is a LightBurn setting for a door sensor we don't have.** With no enclosure it should be None. It doesn't apply to the Pi. Details and a correction to our project note in section 3.4. (high)
11. **Copy three things from the USB stick before the Pi work:** `110mm\jcz11.cor`, `110mm\plug\markcfg7`, and the Windows driver folder (for `Lmcv2u.sys`, needed only in the `9588:9980` case). `[forum]` `markcfg7` is readable text. `[inferred]` It should hold the true field size, the galvo swap, the port numbers and the laser limits. (medium)
12. **Put goggles on before switching the laser on, not after.** `[vendor]` BJJCZ's board manual warns of "uncontrolled deflection of the laser beam" if the laser is powered before the control board and scan head. The B4 has one power switch, so we can't sequence it. (medium that it matters on this machine; it costs nothing)

## 1. The laser source

- `[vendor]` The B4 20W is Q-switched, not MOPA. ComMarker's B4 product page FAQ says the standard B4 uses Q-switch, "frequency ranges from 20kHz to 100kHz" and "Pulse width is non-adjustable." <https://orders.commarker.com/product/b4-laser-engraver/> (high)
- **Brand: MAX Photonics or Raycus, depending on the batch. Sources disagree.** (medium)
  - `[forum]` An Amazon listing quoted in December 2023: "Laser source: 30W 50W 60W Raycus/ 20W Max", frequency "20-60kHz". <https://forum.lightburnsoftware.com/t/commarker-b4-20w-import-find-my-laser/121006>
  - `[vendor]` ComMarker's blog says the 20W prototype used a "Q-switched Max Photonics Source". <https://blog.commarker.com/archives/22595>
  - `[forum]` A B4 20W owner in March 2026: "It's not JPT it is a RAYCUS." <https://forum.lightburnsoftware.com/t/selling-commarker-b4-after-a-year-of-no-useage-help-needed-connecting-to-lightburn/188398>
  - `[inferred]` The nameplate on the source, or the test certificate in the box, settles it. It changes nothing in our software: both use the same interface, which LightBurn calls fibre type `IPG_YLP` in ComMarker's own screenshot.
- Datasheet figures for the two candidates:

| | MAX MFP-20X `[vendor]` | Raycus RFL-P20QE `[vendor, reseller page]` |
|---|---|---|
| Power | 18–19 W nominal | 20 W |
| Repetition rate | 27.7–62.5 kHz | 20–60 kHz |
| Pulse width | 70–110 ns | 90–130 ns |
| Pulse energy | 0.7 mJ | 1 mJ max |
| Power range | 10–100 % | 10–100 % |
| Supply, cooling | 24 VDC, air | 24 VDC, air |
| Source | <https://cdn.shopify.com/s/files/1/0651/8158/1563/files/20X_Q-SWITCH_PULSED_FIBER_LASER-Leaflet.pdf> | <https://www.lasercontrolcard.com/raycus-pulsed-laser-low-product/> |

  `[inferred]` I don't know that the B4 uses exactly these models; they are the current 20 W Q-switched parts from each maker. (low for the exact model, medium for the ranges)
- **Frequency: ComMarker's own numbers disagree.** `[vendor]` 20–100 kHz (product FAQ), 20–200 kHz (the LightBurn limits in the manual: "Min 20", "Max 200"), and its stainless-steel table uses 200 kHz at 100 % power for black. A search snippet of ComMarker's comparison table gave 30–60 kHz for the 20W; I could not open that page. `[inferred]` 30–60 kHz is the range every source accepts. Above it the pulses get weaker and longer, which is how a Q-switched source makes dark marks on steel, so the gold dark-mark test may want it. (medium)
- **What limits settings:** `[forum]` minimum power, item 5 above: <https://forum.lightburnsoftware.com/t/commarker-b4-20w-fiber-unable-to-lower-power-to-zero/189707>. `[vendor]` No pulse-width control. `[code]` GP converts power as `percent × 0xFFF / 100` with no floor (GP `controller.py` L1109-1114) and frequency as a period of `20000 / kHz` (L1067-1072, L1098-1107), so the limits have to be ours.
- `[vendor]` Other B4 20W figures: 1064 nm, air cooled, 110–130 V or 200–240 V, 56 × 38 × 27 cm, 11 kg, marking speed "0-15000mm/s", "Accuracy 0.01mm", and Class IV ("The machines use Class IV lasers"). Manual and <https://support.commarker.com/hc/en-us/articles/49729400070681>. (high that the vendor says so; the speed and accuracy are sales figures)

## 2. Lenses, field and focus

- `[vendor]` Two lenses ship: 110 × 110 mm and 200 × 200 mm. Optional: 150, 300, 400 mm. (high)
- `[forum]` The 110 lens on a B4 20W is an F-theta lens marked f=163, 1064 nm, field 110 × 110. <https://forum.lightburnsoftware.com/t/commarker-b4-20w-initial-setup-issues/140045> (medium: one owner's label)
- **Spot size: ComMarker publishes none.** `[vendor, other makers]` Comparable f=160–163 lenses list about 30–32 µm (OMTech, Monport). `[inferred]` Expect a real line of roughly 0.04–0.05 mm on anodizing; measure it on the first grid, because it sets the hatch spacing. (low)
- **Field size in software is larger than the lens name.** With `jcz11.cor` the B4's field is 125 mm (item 3 above). `[forum]` The 200 lens config imported as field size 230 mm with `jcz20.cor`. <https://forum.lightburnsoftware.com/t/markcfg7-cor-error-on-commarkerb4-install/143748> (medium)
- **Focus has no sensor.** `[vendor]` "Press up or down button to lift or lower the laser head until the three red light point overlap, which is the best focal point." The three dots are the guide dot through the lens plus two "auxiliary red light" pointers beside the lens, which have their own switch on the head. (high)
- `[vendor]` The focal distance is handwritten per machine: "The measuring focal length of this machine is ___ mm (110x110) and ___ mm (200x200)", measured "from the bottom line of the laser head to the surface of the engraving material". The picture shows a ruler from the head's lower edge to the work, captioned "From the edge to marking surface". (high)
- `[forum]` One B4 20W: 205 mm stated by the factory, 204–204.5 mm found by test. Same thread. (medium)
- **The dots can lie after shipping.** `[vendor]` "due to transportation reasons, the focus point of the red lights you received may shift". The manual's fix: put the steel test plate down, set the head to the handwritten number, mark continuously while moving the head up and down, stop where the mark is strongest, then loosen the two auxiliary pointers and re-aim them to overlap there. `[forum]` Owners judge "strongest" by the brightest and loudest mark. (high)
- `[vendor]` Changing to the 200 lens: refocus, then the manual walks through building a correction file with `CorFile2` from nine measured points, although owners' sticks also carry a `200mm\jcz20.cor`. Support will send one by serial number. The manual says the factory red-dot alignment was done "for 110mm lens". Manual, and <https://support.commarker.com/hc/en-us/articles/50094574604697> (high)
- `[inferred]` Focus on the top face of an enclosure sitting in the jig, not on the bed. The enclosure is 13 mm tall, far more than the fraction of a millimetre the owners above were chasing. The auxiliary dots are switched by hand on the head, so the Pi can't run this step. (medium)

## 3. Settings ComMarker ships or recommends

### 3.1 LightBurn, from ComMarker's B4 article and its screenshots

`[vendor]` <https://support.commarker.com/hc/en-us/articles/49745336602265> ("Operating B4 with Lightburn", updated 2025-10-15), the same steps as the manual. Screenshot: `article_attachments/49745336588313`. (high that this is what ComMarker shows)

| Setting | Value | Note |
|---|---|---|
| Device type | JCZFiber, "Create Manually", then Import EZCAD Config | |
| Config file | `EZCAD for ComMarker B4\110mm\plug\markcfg7` | |
| Wizard X and Y axis length | 110 and 110 | Then shown as 125.0 mm after the import |
| Field width, height, angle | 125.0 mm, 125.0 mm, 0.000° | Greyed out, set by the import |
| COR file | `...\110mm\jcz11.cor` | Loaded by hand in Basic Settings |
| Galvo 1 | "Galvo 1 is X axis" off, Reverse off, scale 100 %, bulge, skew, trapezoid 1.0000 | |
| Galvo 2 | **"Galvo 2 is X axis" on**, Reverse off | The manual's "Switch on Galvo 2" |
| Frame speed | 3000 mm/s | Red-dot speed |
| Laser type, fibre type | Fiber, IPG_YLP | |
| Q-pulse width setting | off | MOPA only |
| Open MO delay | 8.000 ms | |
| Frequency | Min 20 kHz, Max 200 kHz | MOPA: 1 to 4000 |

Not documented anywhere I could find for the B4: jump speed, jump delays, and LightBurn's laser-on, laser-off, end and polygon delays. They come in with `markcfg7` and ComMarker never prints them. (high that they are missing)

### 3.2 EZCAD2, from ComMarker's screenshots

`[vendor]` <https://support.commarker.com/hc/en-us/articles/49729657457817> ("Operating B4 with EzCAD"). The screenshots were taken in demo mode with no machine attached, so they show the shipped configuration, not a live board. (medium)

| Where | Value |
|---|---|
| F3, Field | Field size 110.00 mm (greyed), offsets 0, angle 0, **Galvo2=X**, Negate off on both, scales 100 and 1.0000, "Use the correction file" → `jcz11.cor` (`article_attachments/49743538827673`) |
| Pen "Default", EzCad2.14.11 for ComMarker | Speed 1000 mm/s, power 75 %, frequency 20 kHz, **Start TC −300 µs, Laser Off TC 150 µs, End TC 300 µs, Polygon TC 100 µs** (`article_attachments/49743538869273`) |
| Pen in the older EzCad2.9.4 screenshot | Speed 1000, power 75, 20 kHz, Start TC 300, Laser Off TC 100, End TC 300, Polygon TC 100 (`article_attachments/49744866697881`) |
| F3, Other, Red light pointer | Light speed 3000 mm/s, "Show contour" on. This screenshot is from a generic EzCad-Lite config, not the B4's (`article_attachments/49746262391193`) |

- `[code]` For comparison, galvoplotter's defaults are laser-on 100, laser-off 100, polygon 100, end 300, open MO 8 ms (GP `controller.py` L71-77), and MeerK40t's are the same (MK `device.py` L653-755). Open MO delay and the red-dot speed (MK `device.py` L453-455) already match ComMarker. The laser-on delay does not. (high)
- `[vendor]` EZCAD2 manual: Start TC is the wait before the laser turns on so the mirrors are already moving; "Also negative value is supported"; Laser Off TC "cannot be negative". `[code]` galvoplotter can send a negative laser-on delay (GP `controller.py` L1202-1208). `[inferred]` The two ComMarker screenshots disagree on the sign, so take the pen values from our own stick. For 0.3 mm of travel at 1000 mm/s the sign decides whether line starts are clipped or over-burned; tune it on the test grid. (medium)

### 3.3 Ports

- `[vendor]` The only ComMarker port values I found are in the screenshot of the article "B4 Safety Door Activated" (`article_attachments/50096431483545`): **Start Marking 14, High. Door Protect 15, Low.** Ready Light, Busy Light, Red Dot, Start Framing, Stop Marking, Done Marking: None. Open MO delay 8 ms. The window title reads "Device settings for b6 mopa 60w - LightBurn 1.7.08", so ComMarker reused a B6 MOPA screenshot in the B4 article. (high that the picture says this; medium that the B4 20W is wired the same)
- `[vendor]` The board maker's manual for the LMCV4-FIBER-M explains those two numbers: the board has general inputs "XORG0(IN14), IN15" on its CON4 connector, both wired as a switch to ground. "In software In14 represents this pin." <https://cdn.shopify.com/s/files/1/2222/7859/files/LMCV4-FIBER-M_1.pdf> (high for that board; I don't know which board is in the B4)
- `[forum]` Two owners of other BJJCZ machines have the foot switch on port 14; one found it by watching LightBurn's port indicators while pressing. <https://forum.lightburnsoftware.com/t/cloudray-enclosure-interlock-unsafe/178336>, <https://forum.lightburnsoftware.com/t/galvo-foot-pedal-enabling/71734>
- `[code]` Against that: GP `controller.py` L50 `foot_pin=15`, MK `device.py` L332-334 default 15, and Bryce's machine had it on bit 15 (BALOR `sender.py` L379: `port[0] & 0x8000`). So it varies by machine builder. All three read the input bits from the same place, the second 16-bit word of the 8-byte reply (GP L594-601, MK `driver.py` L917, BALOR `sender.py` L981-987).
- **Pressed level is also unsettled.** `[vendor]` LightBurn: "Most boards use a High signal to indicate that a port is active", and ComMarker's screenshot has Start Marking on High. `[code]` Bryce treats bit set as pressed; MeerK40t's default is pressed = low (MK `device.py` L386-388). `[inferred]` Take the level seen at start-up with the pedal untouched as "released". (medium)
- **Red light:** `[vendor]` BJJCZ's DIGIT-M manual names the guide-laser output "RedPt / OUT8"; the FIBER-M manual calls the same signal RedPt. `[code]` Both libraries drive bit 8 (GP L49, MK `device.py` L345-347, BALOR `sender.py` L371-375). (high for the bit)
- `[vendor]` ComMarker's blog describes the 20W's red pointer as external to the source, and the manual's Q11 has the owner adjusting "the red light source" inside the head. `[inferred]` It may simply be on whenever the machine is on. The outline trace works either way, but don't use "red light off" as a signal to the owner until we've seen it switch. (low)

### 3.4 What Door Protect is, and the correction to our note

- `[vendor]` LightBurn: Door Protect is the input port "to look for a signal from an enclosure's safety interlock to prevent unprotected laser firing." <https://docs.lightburnsoftware.com/2.0/Reference/DeviceSettings/GalvoPorts/>
- `[vendor]` ComMarker, "B4 Safety Door Activated" (updated 2025-08-25), the whole article: go to Device Setting → Ports and Laser Settings; set Door Protect to None to turn the safety-door function off, or to 15 to turn it on. <https://support.commarker.com/hc/en-us/articles/50096431491481> The B6 and Omni X articles say the same.
- So our note is **right about the number and wrong about what it gives us.** `[inferred]` The B4 is an open frame with no door. The setting only does something when a door sensor is wired to input 15, which is what ComMarker's Safety Enclosure Pro adds (its manual has "Fix the sensor to the door", but doesn't say where it plugs in). On our bare B4 the correct LightBurn value is None, and 15 could block marking if that input reads active. (high)
- **It is not a hardware interlock even with a door.** `[forum]` On a Cloudray machine with Door Protect 15 Low, "the laser finishes whatever vector it is burning before it shuts off"; the vendor blamed LightBurn. Another owner reported that the door switch "only stops galvo movement" and not the emission (unresolved). <https://forum.lightburnsoftware.com/t/cloudray-enclosure-interlock-unsafe/178336>, <https://forum.lightburnsoftware.com/t/door-protection-and-pause-only-stops-galvo-movement-and-not-laser/180579> (medium: different vendor, same board family)
- `[inferred]` For the Pi: nothing reads input 15 unless we do. If an enclosure with a sensor is ever added, we can poll it and refuse to arm, but it would be a convenience, not a safety device.

## 4. How the foot pedal behaves

- `[vendor]` The pedal ships in the box ("Foot switch") and plugs into the rear "Pedal port". Both names appear only in pictures. The B4 manual's text and the eight B4 support articles say nothing else about it: no setup step, no port number, no mode. A help-centre search for "pedal" returns four articles, none for the B4. (high)
- `[vendor]` EZCAD2 (JCZ's manual, section 10.4.3): "Start Mark IO: In idle state, the software will start mark if detect the high level voltage from the appointed port." "Pulse Mode: Checking this option means the soft receive the start signal as pulse mode, otherwise it is as level mode." So it needs a port chosen in F3 → Port, and it has a pulse or a level mode. <https://cdn.shopify.com/s/files/1/0514/1099/3312/files/Manual_EZCAD2.pdf> (high)
- `[vendor]` EZCAD2's "Continuous" box is separate from the pedal: "mark the objects recently until user stop the mark" (sic; it means repeatedly). ComMarker's test step says: Do not tick "Continuous Part". Its focus procedure ticks it on purpose. (high)
- `[vendor]` LightBurn: Start Marking is "typically a foot switch"; "If not using a foot switch, it's best to set this to None to prevent accidental firing." "Require 'Full Pulse' to Start" makes it wait for press and release. (high)
- `[forum]` In LightBurn each pedal press starts the whole job again, and owners asked for a way to stop that after a count. <https://forum.lightburnsoftware.com/t/disable-foot-pedal-signal/141328> (medium)
- `[inferred]` Whether our B4's shipped `markcfg7` has the pedal enabled in EZCAD2 is unknown; ComMarker's LightBurn screenshot has it on (port 14). Tomorrow in EZCAD2: F3 → Port shows it.
- `[code]` galvoplotter has no working pedal code. `footpedal_pin` is stored and never used (GP `controller.py` L95), and `wait_for_input` calls `self.connection.read_port()` (L600), a method neither connection class has; `read_port` exists only on the controller (L1528-1529). We poll `controller.read_port()` ourselves. (high)
- **Things on the machine that might also start or repeat a mark:**
  - `[vendor]` The head has a button labelled **"Mark"** next to the "Auxiliary red light switch" (product diagram, `article_attachments/49729606815897`). No document says what it is wired to. `[inferred]` Most likely the same input as the pedal, for handheld use. (low)
  - `[vendor]` The LMCV4-FIBER-M has a **ReMark** pin: "When it is activated the control will mark the content in the cache." That is a repeat with no computer involved. `[inferred]` ComMarker's Start Marking = 14 says the pedal is on the ordinary input, not on ReMark, but nothing proves it for our unit. (low that it is wired; high that the pin exists on that board)

## 5. The USB stick

`[vendor]` From the manual, the support articles and their screenshots: (high)

- Top folder "EZCAD for ComMarker B4" (the manual also writes "EZCAD for ComMarker"). `[forum]` Error messages show it as `E:\jczEZCAD for ComMarker B4\110mm\jcz11.cor`.
- One sub-folder per lens, `110mm` and `200mm`. Each is a complete EZCAD2: the program, `CorFile2`, and folders `LANG`, `other lang`, `PARAM`, `plug`, `res`.
- `110mm\jcz11.cor`, the lens correction file. `[forum]` The 200 folder has `jcz20.cor`; a B4 MOPA owner's was `jcz110.cor`.
- `plug\markcfg7`, EZCAD2's machine configuration, beside `markcfg0` and several `.plg` files. LightBurn's wizard says: "It is typically markcfg7".
- A Windows driver folder ("Find the corresponding file with window system in the USB drive"). The device is "USBLMCV2", "USBLMCV4" or "Unknown Device" before the driver and "BJJCZ Device" after.
- A folder "Software for engraving photos".
- `[vendor]` If the stick is dead: <https://commarker.com/download-center> has `EZCAD_Windows.zip` and `EZCAD_Windows_Driver.zip` for the B4, and support will send a correction file for a serial number.

What owners did with the files: (all `[forum]`, medium)

- Imported `markcfg7` into LightBurn. It set the field to 125 mm and pointed at the `.cor` file on drive `F:`, the factory PC's letter, so LightBurn said "Unable to locate specified COR file" and they loaded `jcz11.cor` by hand. <https://forum.lightburnsoftware.com/t/commarker-b4-20w-initial-setup-issues/140045>, <https://forum.lightburnsoftware.com/t/framing-using-a-galvo-laser-is-larger-than-the-size-of-the-image/123294>
- Kept the 125 mm field. LightBurn staff: don't change it to 110, and a lens calibration isn't needed when the `.cor` file is loaded. One owner ran a few hundred business cards that way and called the results spot-on.
- Opened `markcfg7` in a text editor and read `FIELDSIZE` from it. So it is plain text.
- Got replacement `.cor` files from ComMarker for both lenses, matched to the machine's serial number. That owner's 100 mm square still framed at 116 mm afterwards, unresolved.

For us: `[code]` galvoplotter loads a `.cor` file and uploads its 65 × 65 table at every init (GP `controller.py` L789, L853-927). It has a helper that reads the scale stored in the file (L864-873), but nothing calls it. Neither library reads `markcfg7`. (high)

## 6. Linux

- **ID seen on a ComMarker.** `[forum]` B4 30W MOPA, Linux Mint 21.3, kernel 5.15: "Bus 003 Device 045: ID 9588:9899 BJJCZ USBLMCV4". <https://forum.lightburnsoftware.com/t/linux-commarker-b4-setup-in-lightburn/132122> (high for that unit, medium for ours)
- `[forum]` Kernel log of another BJJCZ board: "idVendor=9588, idProduct=9899, bcdDevice= 0.05", "Product: USBLMCV4", "Manufacturer: BJJCZ". <https://forum.lightburnsoftware.com/t/ubuntu-can-see-bjjcz-usblmcv4-connection-lightburn-has-auto-and-port-9/90236>
- **udev.** `[forum]` The same B4 owner, a month later: "It is not sufficient to have the LightBurn user be a member of the plugdev, tty, or dialout groups." His rule, which is the one already in our Pi guide:
  `SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="9588", ATTR{idProduct}=="9899", MODE="0666"`
  Before the rule it only worked as root. `[vendor]` LightBurn's own page gives the blunter `SUBSYSTEM=="usb", MODE="0666"` and says to reload the rules and replug. <https://docs.lightburnsoftware.com/2.1/Troubleshooting/GalvoTroubleshooting/> (high)
- `[forum]` Rules take effect only after a reload and a replug. Two threads were "fixed" by replugging. `brltty` was suspected in one thread and never confirmed as the cause.
- **Firmware loading.** No ComMarker report of it. (medium)
  - `[code]` Boards that need it show another product ID until loaded. LOADER `README.md` L3 says `9588:9880`, but its code uses `0x9980` (`load.py` L6-7), and so does MeerK40t (MK `clone_loader.py` L16-17). Treat 9880 as a typo. Our Pi guide lists both; 9980 is the one to expect.
  - `[code]` LOADER needs the Windows `Lmcv2u.sys` with one exact MD5 (`load.py` L8, L18-24). MeerK40t's loader has the data built in and needs no file (MK `clone_loader.py` L22 onward, `load_chunks` L433-454).
  - `[inferred]` The manual's "Unknown Device" wording is the only hint that some units might arrive unloaded. `lsusb` on the Pi answers it in a second.
- **MeerK40t or galvoplotter with a ComMarker: no report found, either way.** (high that I found none)
  - `[forum]` MeerK40t's issue search for "commarker": 0 results. <https://github.com/meerk40t/meerk40t/issues?q=commarker>
  - `[forum]` galvoplotter has one issue ever: a 2025 JCZ board, FBLI-B-LV7, with the "same vid/pid", was refused on Windows until the driver was swapped with Zadig. After that the reporter said communication worked and the mirrors moved. <https://github.com/meerk40t/galvoplotter/issues/6>. So the library does talk to a current JCZ board; the Zadig step is Windows-only.
  - `[forum]` MeerK40t supports only BJJCZ boards. A machine showing `04b4:1004` (a BSL or SEA board) was a dead end. <https://forum.makerforums.info/t/help-using-new-fiber-galvo-laser/94576>
  - Nobody was found driving any BJJCZ laser from a Raspberry Pi.
- `[vendor]` "LightBurn version 1.7 is the last version compatible with Linux." Same LightBurn page.

## 7. First-day problems and fixes

| Symptom | Cause and fix | Source |
|---|---|---|
| PC or Pi can't see the machine | Emergency stop pressed, machine off, or cable. "Keep the emergency button not pressed". ComMarker suggests a rear USB port and a shielded cable; the supplied cable has a ferrite | `[vendor]` manual Q1, Q5 |
| Upside down and mirrored | Set "Galvo 2 is X axis" | `[forum]` 121006, `[vendor]` |
| Wrong size | Field forced to 110 instead of the imported 125, or the wrong lens folder. Keep the imported value, keep the `.cor` loaded | `[forum]` 140045, `[vendor]` Q7 |
| Curved lines, pincushion | No correction file loaded. Curved lines are normal for uncorrected output | `[forum]` LightBurn staff, 140045 |
| Still not square after that | Ask ComMarker for a `.cor` by serial number, or run a 9-point correction, then check with a 100 mm square | `[vendor]` 50094574604697 |
| Red frame and mark don't line up | EZCAD2 F3 → Other → Red light pointer → Offset X, Y. LightBurn: Red Dot offset and scale | `[vendor]` Q7 |
| Mark rotated or shifted against the jig | EZCAD2 F3 → Field → Offset X, Offset Y, Angle: "important when you want to use a placing helper" | `[vendor]` Q8 |
| Red frame shows, no mark or a faint one | Focus. Redo the focus procedure | `[vendor]` Q4 |
| Clear in places, faint in others | Dirty lens, or the head not level: retighten the column and table screws | `[vendor]` Q9 |
| Getting weaker over time | Lens cap left on while marking, or a dirty lens | `[vendor]` Q13 |
| One dot only, no movement | Galvo cable (DB15 or DB25) loose inside | `[vendor]` Q10 |
| Marks at 0 % power | Normal, see item 5 at the top | `[forum]` 189707 |
| Moves but doesn't burn | Seen with LightBurn's fibre type set to JPT on a Raycus unit. The thread doesn't confirm the fix | `[forum]` 188398 |
| EZCAD2 says "Cannot find dongle", runs as demo | Machine off or unplugged. Or LightBurn's driver replaced EZCAD2's: uninstall it and delete the driver | `[vendor]` Q5, Q2 |

`[inferred]` The last row matters for tomorrow's plan: on Windows, EZCAD2 and LightBurn use different drivers for this board. Do the EZCAD2 work first and don't install LightBurn's galvo driver on the same PC until the test grids are done.

**Emergency stop and key switch.** (medium)
- `[vendor]` The B4's controls are "Switch" (presumably power), "Up", "Down" and an "Emergency stop switch" on the base, plus "Mark" and "Auxiliary red light switch" on the head. **No key switch appears** in the diagram or anywhere in the manual.
- `[forum]` With the stop pressed the controller is off the USB bus "even though the laser is turned on", so the stop removes power from at least the control board. A long-time owner: "Most e-stop switches kill the power to the whole machine". Nobody has documented exactly what the B4's stop cuts.
- `[inferred]` Tomorrow: press it during a red-light trace and note what goes dark (fan, red dot, lift) and what `lsusb` shows.

## 8. ComMarker's settings for anodized aluminum

- **For the B4 20W on anodized aluminum, ComMarker publishes nothing specific.** Its B4 material-library article has no values, and the download centre has no B4 library file. (high)
- `[vendor]` The closest is ComMarker's aluminum guide dated 14/10/2026. I extracted its tables twice with the fetch tool and got the same numbers both times: <https://blog.commarker.com/archives/57451> (medium)

| Effect | Machine in the guide | Speed | Power | Frequency | Line spacing | Other |
|---|---|---|---|---|---|---|
| White mark on dark anodized | "20W fiber", 110 lens | 5000 mm/s | 50 % | 20 kHz | 0.02 mm | passes not given |
| Black mark on natural anodized | B4 50W, 110 lens | 1000 mm/s | 48 % | 25 kHz | 0.025 mm | crosshatch 45°, 5 passes |
| Black mark on natural anodized | B4 50W, 110 lens | 1500 mm/s | 54 % | 45 kHz | 0.02 mm | crosshatch 45°, 1 pass |
| Deep engraving, bare aluminum | B4 20W, 110 lens | 800 mm/s | 70 % | 43 kHz | 0.025 mm | about 3 mm after 256 passes, 5.5 hours |

- `[inferred]` The white-mark row puts pulses 0.25 mm apart (5000 mm/s ÷ 20 kHz), far more than the spot size, so it is a dotted frosting rather than solid lines. Treat it as one corner of the grid, not a recipe.
- `[vendor]` The guide says nothing about gold. It notes that black marks "may appear different when viewed from different angles", which matches what the factory's gold sample showed us.
- `[vendor]` The manual's only table is for stainless steel on a 20W (speed mm/s, power %, kHz, line mm): light grey 4000, 10, 200, 0.05; white 1000, 10, 30, 0.06; grey 1000, 40, 30, 0.06; black 400, 100, 200, 0.05; dark yellow 1000, 100, 20, 0.05. `[inferred]` Useful only as proof that ComMarker runs this source at 200 kHz and at 10 % power.

## Where sources disagree

| Question | One side | Other side | How to settle |
|---|---|---|---|
| Pedal input | 14: ComMarker screenshot, BJJCZ manual, two forum owners | 15: galvoplotter, MeerK40t, Balor | Watch the bits while pressing |
| Pressed level | High: ComMarker screenshot, LightBurn docs, Balor | Low: MeerK40t default | Same test |
| Field with the 110 lens | 125 mm: ComMarker LightBurn screenshot, owner's `markcfg7` | 110 mm: ComMarker EZCAD2 screenshot, LightBurn wizard step | `FIELDSIZE` in our `markcfg7`, then a measured square |
| 20W source brand | MAX: Amazon listing, ComMarker blog | Raycus: an owner in 2026 | Nameplate |
| Frequency range | 20–200 kHz: ComMarker's LightBurn limits and steel table | 20–100: product FAQ. 20–60 or 28–62: source datasheets | Stay in 30–60 unless a test needs more |
| Laser-on delay | −300 µs: EzCad2.14.11 screenshot | +300 µs: EzCad2.9.4 screenshot. 100: library defaults | Pen values on our stick, then the test grid |
| Focus measured from | Bottom edge of the head: B4 manual and picture | "the middle line of the Galvo": B4 MOPA article | The handwritten card with our unit |
| Number of red dots | Three: B4 manual | Two: lens-change article | Look |
| Loader product ID | `9980`: both loaders' code | `9880`: LOADER readme | Code wins |

## Checks for tomorrow, in order

1. With the machine off: read the source's nameplate and the handwritten focal distance. Copy the whole stick. Open `110mm\plug\markcfg7` in a text editor and note `FIELDSIZE` and anything about ports, galvo and frequency.
2. Windows, EZCAD2 only: F3 → Hardware info (board type, version, serial). F3 → Port (start mark port, pulse mode, stop port, red light output). F3 → Field (field size, Galvo2=X). The default pen's four TC values and the Advance dialog's jump speed and delays. Photograph each.
3. Pi, laser on, goggles on: `lsusb`. Then connect and print the board version and serial (GP `controller.py` L1446-1450).
4. Print the four reply words of `read_port()` in a loop while pressing, in turn, the pedal, the head's "Mark" button, and the emergency stop. This gives the pedal bit, its level, whether "Mark" is the same input, and what the stop does.
5. Red light only: trace a letter F about 40 mm tall, to settle swap and flips. Then a 50.00 mm square, measured with calipers, to settle scale.
6. After one real mark, with our service idle: press the pedal and the "Mark" button. Nothing must happen. If the laser repeats the job, the ReMark pin is wired, and the service must overwrite the board's list after every job.

## Sources and how far to trust them

| Source | Kind | Trust |
|---|---|---|
| B4 manual, current: <https://commarker.com/dist/js/uploads/Machines/BSeries/B4/Manual/B4UserManual.pdf>; May 2024 copy: <https://orders.commarker.com/wp-content/uploads/2024/05/B4-ComMarker-Users-Manual.pdf> | Vendor | High for what it says; it is thin, and silent on pedal, ports and source brand |
| ComMarker support articles 49745336602265, 49729657457817, 49729588720921, 49729400070681, 50096431491481, 50094574604697, 49744866703897, 49946720710937 and their screenshots | Vendor | High. Some screenshots are from other models or demo mode, noted where it matters |
| ComMarker product page, download centre and blog | Vendor, sales | Medium. Numbers differ from page to page |
| BJJCZ LMCV4-FIBER-M and DIGIT-M manuals (2015), hosted by a reseller | Board maker | High for those boards. Which board the B4 has is unknown |
| EzCad2UNI user manual, hosted by a reseller | Software maker | High |
| LightBurn documentation | Software maker | High |
| LightBurn forum threads on the B4 (140045, 132122, 121006, 189707, 143748, 123294, 188398) | Owners, some staff replies | Medium. Single units, but several agree on 125 mm, `9588:9899` and the galvo swap |
| LightBurn forum threads on other machines (178336, 180579, 71734, 141328, 90236, 70191) | Owners | Medium to low for the B4 |
| MAX leaflet, Raycus reseller table | Source makers | Medium. Not proven to be the B4's exact models |
| GitHub issues: galvoplotter 6, MeerK40t search | Users and maintainers | Medium |
| GP, MK, BALOR, LOADER code | Source code | High for what the code does |

Not reached: ComMarker's store page (rate limited), its comparison table (server error), and the Amazon listing copies. No teardown of a B4 20W was found.

## Independent verification

Checked 2026-11-15 by a second agent whose job was to refute this report. I went back to the sources myself: opened each ComMarker picture in a browser and read it, read the help-centre articles as raw JSON, read the forum threads as raw text (`https://forum.lightburnsoftware.com/raw/<topic id>`), fetched the four PDFs again (B4 manual, board manual, EZCAD2 manual, MAX leaflet) and converted them with `pdftotext`, and opened every cited code line with the code around it and its callers. **Nothing was tested on the machine.**

Limits: the shared web-search allowance was used up before my first search, so I found no new pages by searching. Every web check below is a page this report cites or one linked from it. "Via fetch summary" means I saw the page only through the fetch tool's summary, not as raw text.

Result: 17 claims confirmed, 3 confirmed in part (C4, C9, C19), none refuted. Several confirmed claims still need a correction, given in the last column.

| Claim | Verdict | What I saw | Correction or caveat |
|---|---|---|---|
| C1 | confirmed | `[vendor]` Opened attachment 50096431483545, a 677 × 565 photo of a monitor, and the article's JSON (dated 2025-08-25, this one picture). Title bar: "Device settings for b6 mopa 60w - LightBurn 1.7.08" (a drawn arrow covers part of the last digits). Start Marking 14, High. Door Protect 15, Low. Fibre type JPT, max frequency 4000 kHz. | "Require 'full pulse' to start" looks switched on in that picture, so ComMarker's profile starts on press and release. The B4 MOPA door article uses the same photo (attachment 50096387411225). It is a B6 MOPA profile: a hint for our B4 20W, not a fact. (high for the picture, low for our unit) |
| C2 | confirmed | `[code]` GP `controller.py` L49-50 and L94-95. MK `device.py` L331-356 (defaults 15 and 8), MK `controller.py` L258-259 and L298-300. BALOR `sender.py` L371-375 (bit 8) and L377-384 (`port[0] & 0x8000`); L967-989 shows `port[0]` is reply bytes 2-3, the same word GP and MK read as index 1. | None. These are library defaults, not findings about any ComMarker. |
| C3 | confirmed | `[vendor]` Fetched the PDF and converted it myself. Section 1.2: "6 general input signals(TTL campatible): In0-In3, XORG0(IN14), IN15." Section 2.1.4: pin 1 XORG0, "connect it and GND to a switch. In software In14 represents this pin"; pin 2 GIN15, "General input in15, using GND as a reference ground"; pin 8 ReMark, "connect a switch between this pin and GND. When it is activated the control will mark the content in the cache." | "Switch to ground" is spelled out for XORG0 and ReMark; for GIN15 the manual only says it is referenced to ground. I checked this one hosted copy only. The B4's board is still unknown. ComMarker's download centre lists the B4 under EZCAD2 (via fetch summary) and one B4 names itself "BJJCZ USBLMCV4" `[forum]`, so it is this family, not necessarily this 2015 board. |
| C4 | partly | `[vendor]` The quote is in my own conversion of the manual, section 10.4.3, followed by "Pulse Mode: Checking this option means the soft receive the start signal as pulse mode, otherwise it is as level mode." LightBurn's sentence confirmed (via fetch summary). `[forum]` Thread 141328: an owner writes "the software on PC handles what to do about the signal", and LightBurn's developer answers "I've actually added code to handle this." | "Not a hardware trigger" is not proven. ComMarker's own EZCAD2 picture of F3 → Other (attachment 49746262391193, a generic EzCad-Lite config) shows two boxes the manual doesn't describe, both unticked there: "Enable use hard input signal" and "Enable marking pause mode". And the board family has ReMark. Photograph that tab tomorrow and keep test 6. (high for the wording; medium that our unit has no hardware path) |
| C5 | confirmed | `[vendor]` Read attachment 49745336588313 (426 × 358, macOS, "Device settings for ComMarker B4"): Width and Height 125.0mm greyed, `…ComMarker B4/110mm/jcz11.cor`, "Galvo 1 is X axis" off, "Galvo 2 is X axis" on, both Reverse off, Frame Speed 3000, Fiber, IPG_YLP, Open MO Delay 8.000, Max Freq 200.000, Min Freq 20.000. The manual sentence is in my conversion too. | The same article contradicts itself, and the report doesn't say so. Step 7's picture (attachment 49745336577305) shows the import summary as "Field Size: 100 mm", "Galvo 1 is X: Yes", "Min Freq: 1 kHz", "Max Freq: 20 kHz". Step 11's picture shows 125.0mm with "Galvo 1 is X axis" still on. So these are stock pictures from more than one config. Better evidence: `[forum]` a B4 owner's import summary for the 200 mm folder lists IPG_YLP, "Min Freq: 20 kHz", "Max Freq: 200 kHz" and "Galvo 1 is X: No" (thread 143748), so the swap and the limits do come from `markcfg7`. The B4 MOPA article reuses the same picture with 1 and 4000. |
| C6 | confirmed | `[forum]` Read the raw thread. Post 1: with ComMarker's 110 "the framing is WAAAAAY to big"; left at 125 "it's really really close to the sizing". Post 5: "The FIELDSIZE is set to 1.250000e+002". Post 6: "the 125x125 is right for the config file included". Post 10, JTR: keep the cor file and "*not* manually adjust field size to 110 x 110". JTR's forum profile shows the group LightBurn_Staff. | Nobody in the thread measured a mark. "Close" was judged by eye against business cards. |
| C7 | confirmed | `[vendor]` Read attachment 49743538827673: Field size 110.00 greyed, Galvo2=X, both Negate boxes empty, "Use the correction file" ticked, a file dialog still open on `jcz11.cor`, and "Demo version-only for evaluation" on the canvas. | Weak evidence against 125: the box is greyed whenever a correction file is in use, the picture was taken before the file choice was confirmed, and no board was attached. This can be settled with the laser off. `[code]` The `.cor` header stores galvo units per mm, and MK sets the lens size to 65536 / scale (MK `gui\balorconfig.py` L212-223, MK `controller.py` L1070-1083; GP has the same reader at L864-873). 524.29 means 125 mm; 595.78 means 110 mm. Reports 01 and 05 say the same. |
| C8 | confirmed | `[forum]` Read the raw thread, whose title names the B4 20W. Post 1: "a test burn at zero percent power and the laser still burned the material". Post 16 quotes support: a "minimum output power" protection "(usually 1%–10%)". `[vendor]` MAX leaflet fetched and converted: "Power Tunability 10 to 100%", 18~19W, 27.7~62.5 kHz, 70~110 ns, 0.7 mJ. Raycus RFL-P20QE on the reseller page (via fetch summary): 10–100 %, 20–60 kHz, 90–130 ns. | None. The owner's test ran through LightBurn, so it shows the source's floor, not what galvoplotter's power word does. |
| C9 | partly | `[vendor]` Product FAQ (via fetch summary): "Pulse width is non-adjustable, frequency ranges from 20kHz to 100kHz". Blog 22595, read raw: "A laser engraving machine featuring a Q-switched Max Photonics Source", about the 20W prototype. `[forum]` 121006 post 9 quotes the Amazon table: "30W 50W 60W Raycus/ 20W Max". | Raycus in a 20W rests on one sentence, and it may not be about the hardware. In thread 188398 the owner is choosing LightBurn's laser type: "I swear it used to be a JPT laser and not a UV/YAG", then "It's not JPT it is a RAYCUS." That reads like the software setting. So Q-switched and MAX are documented for the 20W; Raycus is unproven. The nameplate still settles it. |
| C10 | confirmed | `[forum]` Read the raw thread. Posts 7, 11 and 15 are the B4 owner's own `lsusb` lines ("ID 9588:9899 BJJCZ USBLMCV4"), with his groups listed in post 7. Post 26 has the rule and "It is **not** sufficient to have the LightBurn user be a member of the plugdev, tty, or dialout groups", on a fresh Ubuntu 22.04, after a reboot. `[code]` GP and MK `usb_connection.py` L13-14. | None. The same line in post 2 belongs to another person's machine, not a ComMarker. |
| C11 | confirmed | `[vendor]` Manual, driver section: "1) The machine is on; 2) Keep the emergency button not pressed; 3) Data cable connected", repeated in FAQ Q1. `[forum]` 132122 post 3, quoted correctly, a B4 30W MOPA. | Addition: `[vendor]` ComMarker's assembly articles for the COX, Omni X and Omni XE say "press the emergency stop switch immediately to power off the machine" and to rotate it to reset. So expect the board to come back as from a cold start. (high that it leaves the bus; medium for what else the stop cuts on a B4) |
| C12 | confirmed | `[code]` LOADER `load.py` L6-8, L18-24, L39-40 and `README.md` L3. MK `clone_loader.py` L16-17, data from L22, `load_chunks` L433-454. MK runs it unasked: `clone_init` defaults to the built-in data (`galvo_commands.py` L1196-1215) and is called once when the first connection attempt fails (MK `controller.py` L385-387). | MK's built-in data is one firmware image, and its table of known driver files has six entries, one named "LMCV4" (`clone_loader.py` L368-381). Whether it suits a given board is untested. Not needed if `lsusb` shows 9899. |
| C13 | confirmed | `[code]` GP L589-617. The loop condition at L598 already fails: `self.connection.is_shutdown` and `self._aborting` don't exist in galvoplotter. The function was copied from MK `driver.py` L352-377, where they do. L600 is never reached. `footpedal_pin` is set at L95 and read nowhere; no example or test touches the pedal. `read_port` is L1528-1529. | Missing here, though reports 01, 03 and 10 have it: a failed read returns `(-1, -1, -1, -1)` (L383-396), and −1 has every bit set. With "pressed = high", one USB glitch reads as a press, and a glitch followed by a good read looks like press and release. Reject any reply with a word outside 0–0xFFFF, and disarm on it. |
| C14 | confirmed | `[vendor]` Read both pictures. 49743538869273, "EzCad2.14.11 for ComMarker", "Use default param" ticked: 1000, 75, 20, Start TC −300, Laser Off TC 150, End TC 300, Polygon TC 100. 49744866697881, "EzCad2.9.4 for ComMarker", "Use default param" not ticked, a photo job: 1000, 75, 20, 300, 100, 300, 100. `[code]` GP L71-74 and L1202-1208. | The two are not like for like: one is the default pen, the other a pen set by hand for photos. A third ComMarker picture supports −300: a LightBurn profile "Commaker B6 60W 150x150" inside the B4 lens-change article (attachment 50094542770969) shows Laser On TC −300, Laser Off TC 100, End TC 300, Polygon TC 100. `[code]` GP's `delay_end` is used only by `dwell()` (L573-580), so ordinary marks get no end delay unless we add one. |
| C15 | confirmed | `[vendor]` The whole article: go to Device Setting → Ports and Laser Settings; Door Protect None to "shut the safety door function off", 15 to "activate the safety door function". LightBurn's sentence confirmed (via fetch summary). `[forum]` 178336 posts 1 and 12, and 180579, quoted correctly. | The same text is published for the B4 MOPA, B6, B6 MOPA, Titan 1, Omni 1 and Omni X. The Omni XE version says what it is for: "If your machine displays a Safety Door Not Closed message but your model does not have a safety door". That supports the report's reading. |
| C16 | confirmed | `[vendor]` Manual, "4. Adjust the focus", in my conversion: the quoted passages are there, with "(for 110mm lens)". Picture 49743538840473 shows a ruler from the head's lower edge to the table, captioned "From the edge to marking surface". | None. |
| C17 | confirmed | `[vendor]` Read attachment 49729606815897. Head: "Auxiliary red light switch", "Mark". Base: "Switch", "Up", "Down", "Emergency stop switch". Rear: "Pedal port", "Rotary device port", "Power port", "Data cable port". No key switch. The manual text never mentions the Mark button, and a help-centre search for "mark button" returns 0 articles. | I could not search the wider web today, so "not documented anywhere" holds for ComMarker's own documents only. |
| C18 | confirmed | `[vendor]` Manual and article steps; the step 6 picture shows `markcfg0` and `markcfg7` among `.plg` files. `[forum]` 140045 post 5 (opened in an editor), 143748 post 1 (`F:\jczEZCAD for ComMarker B4\200mm\jcz20.cor`, "Field Size: 230 mm"). `[code]` No "markcfg" in any Python file of GP, MK, BALOR or LOADER (searched); GP L853-927, MK `controller.py` L1056-1141. | MK does use one thing GP ignores: the scale in the `.cor` header (see C7). |
| C19 | partly | `[forum]` GitHub's API: 0 issues or pull requests in meerk40t/meerk40t match "commarker"; its Discussions search: none (both via fetch summary). galvoplotter has one issue, #6, and six pull requests. #6 read in full: FBLI-B-LV7, Zadig, then "communication seems to work and mirrors wobble". | Not re-checked: the web searches, because the search allowance was gone. And the Pi is less exotic than this claim suggests: `[code]` MeerK40t lists the Raspberry Pi as a platform (`README.md` L11), has a small UI for "a 5in rPi touch screen" (`gui\simpleui.py` L3) and Pi GPIO commands (`extra\outerworld.py` L225-268). I saw no report of a galvo on one either. |
| C20 | confirmed | `[vendor]` A third extraction of blog 57451 gave the same rows (via fetch summary). Article 49946720710937 is two steps with no values. The download centre lists only EZCAD2 and its driver for the B4 (via fetch summary). | None. |

### What the report missed

1. **The `.cor` file answers the field-size question with the laser off.** See C7. On the PC, run `GalvoController.get_scale_from_correction_file()` on our `110mm\jcz11.cor` and print 65536 / scale. (high that the reader exists; medium that the stored scale is the true one, hence the measured square)
2. **ComMarker's pictures can't settle anything for our unit.** In the B4 articles alone there is a B6 MOPA profile (door), a B6 60W profile (lens change), a generic EzCad-Lite config (FAQ) and an import summary that contradicts the next picture (LightBurn). Field size appears as 100, 110, 125 and 150 mm. Take values only from our stick and our own measurements. (high)
3. **Jump speed and jump delay do have ComMarker values, and they differ from galvoplotter's.** `[vendor]` The B6 60W profile picture (attachment 50094542770969) shows jump speed 4000 mm/s, min and max jump delay 500 µs, frame speed 3000. `[code]` GP defaults to 2000 mm/s (L42) and sends jump delay 8 on every `goto()` unless a distance limit is passed (L517-533). Report 02 notes that the wire unit is unknown. `[inferred]` If line starts after a jump look hooked or misplaced on the first grid, raise the jump delay first. (medium)
4. **A guess for the idle input levels, to test tomorrow.** `[vendor]` ComMarker tells owners whose machine has no door but shows "Safety Door Not Closed" to set Door Protect to None, and its picture has that trigger at Low. `[forum]` On a Cloudray machine with the trigger moved to High, "the laser only runs with the door open" (178336 post 4). `[inferred]` So an input with nothing wired reads Low, 0, and a closed switch reads High, 1. Expect bits 14 and 15 both 0 at rest and bit 14 going to 1 on the pedal. If bit 15 moves instead, or the head's "Mark" button moves either bit, write it down. (low: other models, other boards)
5. **Wait for the pedal with the oscillator closed, and never pause.** `[code]` GP opens the oscillator (MO) the moment it enters marking (L441-473) and closes it on leaving (L433-434). `[forum]` On an LMCV4-FIBER-M, an open oscillator with the gate off may still leak light (thread 100915). `[forum]` On a Cloudray machine, pause stopped the mirrors and left the laser firing (thread 180579). `[code]` GP's `pause()` is `StopList` (L770-772). So arm and wait in the idle state, enter marking only after the second press, and stop only with `abort()` (L750-768). Reports 03 and 10 agree; this report cites both threads without drawing that conclusion.
6. **The red pointer may be always on.** `[vendor]` The blog passage cited in section 3.3 comes from a review of the B4 60W MOPA, not the 20W: "the B4 employs an external additional laser diode and a dichroic beam combiner", "the red pointer remains on continuously", and the reviewer "couldn't disable" it. `[inferred]` If our 20W is built the same way, output bit 8 does nothing and the dot is on whenever the machine has power. The trace still works. The dot then says nothing about what the Pi is doing, so the LED has to carry that. (medium)
7. **The first contact is not read-only.** `[code]` Any galvoplotter command, even `get_version()` or `read_port()`, first runs `init_laser()` (L337-381, L780-830): reset, correction table, `EnableLaser`, modes, oscillator closed, an analog output written. So steps 3 and 4 of tomorrow's list need goggles on and a clear bed from the first command, and should be given the real `.cor` file. (high for what is sent; nobody knows what the B4 does with it yet)
8. **ComMarker now sells a way to run your own software, and it is a different board.** `[vendor]` "ComMarker SDK Integration Services FAQ", created 2026-10-09: US$1,000 per machine, "up to one month", a "BSL DBK21B motherboard" fitted for you, and "B4 Series: All original functions remain available." `[inferred]` That is the vendor-supported fallback if galvoplotter fails on the stock board, but our code would not carry over, because GP and MK talk only to BJJCZ boards. It also suggests the stock board is not a BSL one. (medium)
9. **A vendor precedent for two presses.** `[vendor]` ComMarker Studio, the software for the Omni X, Omni XE and COX, has a foot-switch option called "Single Key Operation of Preview and Marking". It doesn't apply to the B4, and the article doesn't say how it behaves, but the name matches the flow we planned. (low)

**Next action:** tomorrow, before the laser is switched on, copy the stick, run the scale reader on `110mm\jcz11.cor`, and open `110mm\plug\markcfg7` for `FIELDSIZE` and the galvo setting (report 05 names that key `GALVOX`; I didn't check it). If both files say 125 mm, set 524.29 units per mm and go on to the red-light square.
