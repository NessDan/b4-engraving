# Commissioning: the first sessions with the real laser

> Step-by-step commissioning checklist for bringing up a ComMarker B4 (or compatible BJJCZ LMC1 fiber laser) on this station.
>
> **Safety model:** the laser fires on **foot-pedal release** after a completed two-second hold (never on an initial press or a lasting short), and the Mini PiTFT screen is the primary live status indicator (`HOLD` → `LIFT` → `ENGRAVING`).
>
> **If the machine does anything this sheet does not describe, the answer is always: stop, laser off, and investigate before trying the step again.**

## The rules that never relax

This is an open Class 4 laser. The beam is invisible (1064 nm). From the first USB command, every step is live:

- **Goggles on** before the laser's switch goes on. Off only after the switch is off. **Never lift them while the laser has power**, not even to see a red dot.
- **Nothing and nobody in the beam path.** No hand under the head while the laser has power.
- **A scrap plate under the lens**, covering the bed there: no bare, shiny bed inside the red box. Lens cap off.
- **While the laser has power, your head is never over the plate.** Look from the side, standing, at arm's length. This holds for the red dot too. A reflection can leave up to 13° off vertical (research 06).

These hold in every step, also the ones that say "red dot only" or "cannot burn". Also:

- To move, touch or measure anything under the head: laser off first.
- Stopped mirrors do not mean the beam is off.
- Computer first (the PC or the Pi), then goggles, then the laser's switch.
- After switching on, wait one minute before any mark.
- After switching off, wait 10 seconds before switching on again.
- Do not touch the pedal or the head's Mark button unless a step says so.
- The head's Auxiliary red light stays off, except while you set the focus.
- Never leave the machine while its switch is on.

## How we work

- You do everything physical. Claude types on the Pi and the PC and reads the output.
- Claude types nothing until you send the step's **Say** words.
- From step **B9** on, each command that moves the mirrors or switches the red dot waits for a tap of the pedal before it sends anything. Claude writes "Waiting for your tap". Then you tap.
- A **tap**: foot off for at least half a second, then press and let go, about a quarter of a second.
- Chat is slow. Never press because you think Claude is ready. Wait for the words.
- Answer with the letter.
- **Claude keeps the record** in `docs/commissioning-log.md`: each value as the step produces it, with the step and the time. Claude reads each line back in chat. You only confirm or correct.
- Besides `laserctl`, Claude uses only: `systemctl` on the `laser-station` unit; `date` and `timedatectl` (read only); `scp` and `sudo cp` to copy the stick's folder to the Pi; a text editor on `station.toml`, always showing the changed lines; `sha256sum`. On the PC: file listing, SHA-256, reading files, and Wireshark.
- A session can end after any step: see "Ending a session" at the end.

## Words used here

- **Mirror dot:** the red dot the mirrors move. It draws shapes and the red box.
- **Focus dots:** two fixed red dots from the head's Auxiliary red light switch. Only for setting the height.
- **Galvo:** one of the two mirrors. **Field:** the square they can reach, in mm.
- **Correction file** (`.cor`): the lens's table that straightens the field.
- **Pen:** EZCAD2's settings for a mark: speed, power, frequency, delays. **TC:** EZCAD2's name for those delays.
- **Hatch:** parallel lines that fill a shape. **Line distance** or line spacing: the gap between them.
- **Input word:** 16 on/off signals the controller reports, one **bit** each, numbered 0 to 15. **Rest word:** the word with nothing pressed.
- **Replay input** (ReMark): a controller input that runs the list in its memory again, with no computer.
- **Dialect:** which of our two command sets the software speaks, `ezcad` or `galvoplotter`. **Oscillator** (MO): the source's emission-enable line.
- **Dose:** energy per area, J/mm². **SHA-256:** a file's fingerprint. Equal fingerprints mean identical files.

## Two ways to stop

**Calm stop.** For anything odd, and for every answer that says so.

1. Foot off the pedal. Hands away. *(Note, 2026-11-17: since the laser fires when the foot lifts after a two-second hold, there is one exception. If the buzzer is beeping fast and OK blinks fast beside LASER, the hold is done and lifting would fire: keep your foot down, switch the laser's power off first (step 3), then take your foot off.)* *(Note, 2026-11-20: there are no lamps and no buzzer. That moment is LIFT on the screen, the whole screen lit.)*
2. If something is running:
   - Part A: in EZCAD2 press Esc once (general knowledge, not from the research; it may not work). Never click Pause: on other machines Pause stopped the mirrors with the beam still on (research 10).
   - Part B: send `STOP`. Do not wait for Claude.
   - Parts C to E: only if the LASER lamp is on steady, one short press of the pedal. *(Note, 2026-11-20: read the screen: only while it shows ENGRAVING, the stripes along its top and bottom.)*
   - Light still there after two seconds: red-button stop.
3. Laser's power switch off.
4. Goggles off.
5. Part A: stop the Wireshark capture and save it. Never close it unsaved.
6. Send `STOP`, the step number, what you saw and heard, and what is on the plate.

**Red-button stop.** For light, sparks or a mark nobody asked for, and for anything that will not stop.

1. Hit the emergency stop.
2. Power switch off at once. Do not wait to see. If anything is still alive, pull the wall plug.
3. Goggles stay on until both are done.
4. Send `RED STOP`, the step number and what happened. That ends the day.

**Not proven:** this button has never been pressed during a mark on this machine. A4 tests it idle only. That is why step 2 follows at once.

The red button is for emergencies, not for ending a session. Raycus's manuals say a sudden power cut does great harm to the source. Ours may be a MAX: treat it as true for both.

## Stop for today

Three things end the session, whatever step you are on:

1. **Light or a mark nobody asked for.** A spark, a crackle, smoke, or a new mark in a step that says nothing can burn.
2. **The controller acts by itself.** The mirror dot traces again after a press in B10 or B11. The pedal moves no input bit in B6. A10 marks on top of an old square.
3. **A stop that does not stop.** A mark or a trace goes on more than two seconds after a stop, or light goes on after the red button.

Then follow "Ending a session".

## Before you start

**On hand**

- Goggles rated for 1064 nm, with the rating printed on them. Research's estimate: OD 4 is the bare minimum with no margin, OD 6 or more is wanted, and the rating should cover pulsed lasers (that last part is from memory of the standard, not checked). No printed rating: do not start. Exactly OD 4: you may start, and you order OD 6 or more this week.
- With the goggles on, look at a red LED or a red bike light: you must see it. Check the goggles for cracks, and that the sides are closed.
- Scrap anodized aluminium, flat, at least 100 × 80 mm. Several pieces. No anodized scrap: the steel test card from the box, for Part A only.
- Sample metal blanks of each material you plan to calibrate (Part D).
- The USB stick that came with the machine.
- The Windows PC with EZCAD2, within reach of the laser's USB cable.
- Calipers and a ruler. Masking tape and a pen. A marker.
- A fire-safe surface under the machine. Nothing that burns near it. A fire extinguisher within reach.
- A multimeter (D1, optional).
- Your phone, with a clock that shows seconds, and a stopwatch.

**The room**

- Door shut and locked, or a sign outside. Tell the household. Nobody else inside. Any window covered.
- Fume extraction or fan running before any mark.
- No shiny things near the field. No solvents or fuel.
- Watch and rings off. Keep the phone at chest height, never over the plate.
- The Pi and the pedal where you can reach them without leaning over the laser.
- From the PC chair you reach the red button and the power switch without passing in front of the head.

**Know the machine, with the laser unplugged**

From ComMarker's diagram. Check each on your machine.

- Base: "Switch" (power), "Up", "Down" (head lift), and the emergency stop.
- Head: the "Mark" button, and beside it the "Auxiliary red light switch". Nobody knows what the Mark button is wired to.
- Rear: pedal port, rotary device port (not used), power port, data cable port.
- No key switch is shown anywhere. If yours has one, tell Claude.
- **What the emergency stop cuts is not documented for the B4.** One owner saw the controller leave USB. On other ComMarker machines it powers the whole machine off, and you twist it to release. Step A4 finds out.
- The power switch and the wall plug are the last word. Know where the plug is.

**Lamps**

Parts A and B need no lamps. Before Part C the status indicator must be wired and checked (`docs/wiring.md`). The Pi's own green lamp is not enough for Part C. *(Note: if using the Mini PiTFT screen without discrete lamps or a buzzer, the screen replaces them: see the screen table in Parts C and D, and step C0.)*

**Claude checks before you go to the garage (no laser)**

- The station is installed on the Pi (`deploy/README.md`) and its tests pass there.
- `laserctl status` answers. The station is in simulated mode.
- The station has a setting for "no red-light bit", tested on the simulator. EZCAD2 may switch no output for the red light (research 04 and 05). Without that setting, A12 answer C stops the day before Part B. If it is missing, Claude says so tonight. *(Note, 2026-11-16: it is missing. The configuration refuses `red_light_bit = "none"` as not supported yet.)*
- Claude reads the doctor commands' code and writes into the log: does `remark-test` leave its list and the red light in the controller while you press (B10)? Does `redlight on` leave the pointer on after it exits (B9)? Does `square` accept `--mm 50` (B13), and how long does it trace (B11)? Does `pedal-learn` ignore the first half second of each phase (B7)? *(Note, 2026-11-16, from the code, to be read again on the day: `remark-test` stays connected for `--seconds` (default 120) and sends only status reads after its trace, so the list and the light stay in the controller. `redlight on` does not leave the pointer on: it keeps it on for `--seconds` (default 30) and then switches it off as it closes. `square` accepts `--mm` 5 to 100; each list traces for about 1 s and runs again until `--seconds` (default 20) are up. `pedal-learn` ignores the first and last 0.75 s of each phase; its phases are 4 s unless `--phase-seconds` says otherwise.)*
- **Part C gate:** the trusted byte check (`MarkLimits` in the verifier) refuses power under 10 % and a dose over 1.0 J/mm², with tests. Or you have accepted the gap in writing, in the log. Without one of these, Part C does not start. Today only the planner checks them (research 06). *(Note, 2026-11-16: the verifier itself still does not. The station's own process now checks every plan from the child process (`check_plan`: power 10 to 100 %, dose at most 1.0 J/mm², at most 0.04 J per mm of line, each pass the material's own settings), and the verifier then holds the bytes to that plan's power word for word. Whether that meets this gate is your decision, in writing.)*

**The day before, on the Windows PC**

- Install Wireshark and tick "USBPcap" in its installer. Restart the PC. Research 05 recommends this recording. Installing USBPcap is your call: it adds a USB driver. The click steps are general knowledge, not from the research.
- Do not install LightBurn's galvo driver on this PC. Research says it replaces EZCAD2's driver.

---

## Part A: the vendor's software first (Windows PC)

**Why:** this proves the machine, the lens and the pedal work before our software is blamed for anything. It also gives us this machine's own settings and its own USB traffic to compare ours with.

- You click in EZCAD2 yourself. Claude only reads files and your photos.
- EZCAD2's Light (F1) and Mark (F2) are from its manual (research 10). Other menu names are general knowledge. If a name is not on your screen, do not hunt for it: send a photo.
- **Before every Mark:** photograph the whole EZCAD2 window and send it. Wait for Claude to write GO and the step number.
- If the laser must go off while EZCAD2 is open: close EZCAD2 first. Reopen it after switch-on, and wait the minute.
- The pedal stays unplugged until A10.

### A1 · Look before power

- **Do:** Laser unplugged. Pedal unplugged from the laser. Find the label on the laser source: probably inside the base, or the test certificate in the box (research 04). If a cover must come off to see it, skip it and answer B. Find the handwritten focal distance: research says the factory writes it by hand; look for a card in the box and in the manual. Read the marking on the lens. Look at the lens glass: clean, no film. Find every control in "Know the machine". Lens cap off. Scrap under the lens.
- **Say:** `Doing A1`
- **Claude runs:** Nothing.
- **You should see:** A source label with a brand, a model and a frequency range. Research expects MAX (27.7 to 62.5 kHz) or Raycus (30 to 60 kHz); not settled. A lens marked for 110 × 110 (one owner read F=163, 110 × 110 on his).
- **Answer:**
  - A: send photos of the label, the focal distance and the lens marking → A2.
  - B: no source label to be found → say so → A2. The frequency stays at 30 to 60 kHz.
  - C: the 200 lens is fitted, or the lens has no marking → say so. Nothing goes on until the 110 lens is on.
- **If not:** Nothing is powered. Tell Claude what is missing.

### A2 · Copy the stick

- **Do:** Laser still unplugged. Put the stick in the PC. Copy the whole stick to `C:\B4-stick\factory`. Copy that folder again to `C:\B4-stick\work`. Take the stick out. EZCAD2 will run from `work`, so `factory` stays as shipped.
- **Say:** `Run step A2`
- **Claude runs:** On the PC: lists `factory`. Records the size and SHA-256 of `markcfg7` and of every `.cor` file. Reads the `FIELDSIZE`, `ENABLECORFILE` and `CORFILE` lines, and says whether that `CORFILE` path exists on this PC. Finds the driver folder.
- **You should see:** In the chat: the exact folder that holds `EzCad2.exe` and `plug\markcfg7`, for example `…\EZCAD for ComMarker B4\110mm`. From now on **"the 110mm folder"** means that folder, in `work` or in `factory`. Also where the driver folder and `MarkParam.lib` are. Research leads, all unverified (report 05 was never checked): a top folder "EZCAD for ComMarker B4"; `FIELDSIZE` 125; the `.cor` file 33,836 or 68,128 bytes; `CORFILE` pointing at the factory PC's drive (E: or F:), so not found here; `MarkParam.lib` may be missing.
- **Answer:**
  - A: Claude found `markcfg7` and one `.cor` file in the 110mm folder → A3.
  - B: files missing or named differently → Claude lists what is there. Part A can go on. B3 cannot run until this is sorted.
- **If not:** Nothing is powered. Report what the stick holds.

### A3 · First switch-on

- **Do:** PC running, EZCAD2 closed. Pedal still unplugged. USB cable from the laser to the PC. Plug the laser in. Goggles on. Switch on. Do not touch the Mark button. On the PC open Device Manager. If the laser shows as "Unknown Device", "USBLMCV2" or "USBLMCV4", install the driver from the driver folder Claude named in A2, inside `C:\B4-stick\factory`, as ComMarker's manual says.
- **Say:** `Doing A3`
- **Claude runs:** Nothing.
- **You should see:** At the machine: the fan starts. Maybe a mirror dot on the scrap. No spark, no mark. On the PC: a "BJJCZ Device" once the driver is in.
- **Answer:**
  - A: quiet machine, "BJJCZ Device" listed → A4.
  - B: no device at all → check the emergency stop is released, the cable and the switch. Still none → calm stop.
  - C: any spark, crackle or mark → red-button stop.
- **If not:** Calm stop. Report what Device Manager shows.

### A4 · The emergency stop, with nothing running

- **Do:** EZCAD2 closed. Nothing is marking. Press the emergency stop once. Look and listen for ten seconds. Then release it (twist) and wait.
- **Say:** `Doing A4`
- **Claude runs:** Nothing.
- **You should see:** Not documented for the B4. Expected from other reports: the laser leaves Device Manager, and the fan and the mirror dot may go dark. After release it comes back like a fresh switch-on.
- **Answer:** Send what went dark (fan, mirror dot, head lift, the device on the PC), then:
  - A: everything went dark, the device left the PC, and all came back after release → A5.
  - B: nothing at all went dark and the device stayed → calm stop. The stop does not do what we need. Stop for today.
  - C: it did not come back → switch off, wait 10 s, switch on. Still gone → calm stop.
  - D: only some things went dark (the fan kept running, or the device stayed on the PC) → note exactly what → A5. The button may not cut everything. That is why the power switch always follows it.
- **If not:** Power switch off. Report.

### A5 · Start the recording, then open EZCAD2

- **Do:** (Click steps: general knowledge, not from the research.) Start Wireshark as administrator. In the list pick the "USBPcap" entry that shows the laser: click the gear beside each one to see its devices. Start the capture. Only then open EZCAD2 from the `work` copy of the 110mm folder.
- **Say:** `Doing A5` and the time on your clock.
- **Claude runs:** Nothing.
- **You should see:** Wireshark's packet list starts to scroll when EZCAD2 opens. EZCAD2 opens without "Cannot find dongle" and without a "Demo version" banner. The machine stays quiet. If A2 found the `CORFILE` path missing, a message about the correction file is likely.
- **Answer:**
  - A: EZCAD2 open, no demo banner, packets scrolling → A6.
  - B: demo banner or "Cannot find dongle" → close EZCAD2, check A3 again. Twice the same → calm stop.
  - C: no packets in Wireshark → close EZCAD2, pick the next USBPcap entry, start again. None shows the laser → send a photo.
  - D: a message about the correction file or a `.cor` path → send a photo. Do not browse for a file yourself. Close the message the way Claude says → A6.
- **If not:** Close EZCAD2. Calm stop. Report the message on screen.

### A6 · Photograph the settings

- **Do:** In EZCAD2 press F3. Photograph every tab with the phone: Field, Laser control, Port, Other, Hardware info. Close the dialog with **Cancel**. Then photograph the pen box on the right (the "Default" pen) and its "Advance" page. **Change nothing**, except as answer C says.
- **Say:** `Doing A6`
- **Claude runs:** Nothing. Claude reads your photos and writes the values into the log.
- **You should see:** Claude lists: field size; which galvo is X, and the two Negate boxes; the correction file line (ticked or not, the full path, any message); the start-mark port, its level and pulse mode; the red-light port; the frequency range and open-MO delay; the board's version and serial; the "Enable use hard input signal" box; the default pen (speed, power, frequency, Start TC, Laser Off TC, End TC, Polygon TC, jump speed, jump delays). Research leads, unverified: field 125 or 110; "Galvo 2 = X"; pen 1000 mm/s, 75 %, 20 kHz; red-light port -1 or none, which is normal on fibre machines (report 05).
- **Answer:**
  - A: Claude has every value, and the correction file is ticked and points to a file that exists → A7.
  - B: a page is missing or unreadable → photograph it again.
  - C: the correction file is not ticked, or its path points to a drive or file that is not there → Claude names the path of `jcz11.cor` in the `work` copy. Set it on the Field page. Send a photo before you click OK. This is the one allowed change; `factory` stays untouched. Then close EZCAD2 and open it again from the same folder, so it loads the file at start. Photograph the Field page again → A7.
  - D: a start-mark port is set and Pulse Mode is not ticked → tell Claude before A7. Nothing is drawn until you both agree. On another machine a start input in level mode, with nothing valid on it, framed once and then engraved without stopping (research 10, incident 72141).
- **If not:** If you changed something by mistake, close EZCAD2 without saving and tell Claude. No mark in A8 or A9 unless the Field page shows a correction file that exists.

### A7 · Pen first, then focus, then the red square

- **Do:** In this order:
  1. Nothing is drawn yet. The pedal is still unplugged. Look: is a mirror dot on the scrap already?
  2. In the pen box untick "Use default param". Set the frequency to **30 kHz**, or the number Claude gives from your A1 label. Check "Continuous" is **not** ticked.
  3. Reaching from the side, switch on the head's Auxiliary red light. Do not touch the Mark button beside it.
  4. If the mirror dot was there in step 1, focus now: Up or Down on the base until the focus dots meet it.
  5. Only then draw a square, 10 × 10 mm, at the centre of the field. Hands off the head. Read the button's label, then click Light (F1). Never F2.
  6. If step 4 was not possible, focus now, with Up and Down only.
  7. Stop the light in EZCAD2. Switch the Auxiliary red light off. Then look: is a mirror dot still lit?

  While focusing: if the dots move apart, you are going the wrong way. Never bring the head closer than the card's number minus 20 mm.
- **Say:** `Doing A7` and the time.
- **Claude runs:** Nothing.
- **You should see:** A red square about 10 mm wide on the scrap. Focus dots that slide together as the head moves. The manual says three dots in all, another ComMarker page says two: count yours. No spark, no mark. Research expects the mirror dot to stay on after the stop: EZCAD2 leaves the red light on (research 10). Either answer is fine; just report it.
- **Answer:** Send: mirror dot on at step 1 (yes/no), mirror dot lit after step 7 (yes/no), how many dots in all. Then:
  - A: red square seen, dots meet → A8. The head height is measured in A11.
  - B: no red square → calm stop.
  - C: any spark or mark → red-button stop.
- **If not:** Calm stop. Report which red dots you saw and when. If you cannot see a red dot through the goggles: never lift them. Dim the room light. Still nothing: calm stop, and say "cannot see the dot".

The focus ladder from research (grid G0) is not in this sheet.

### A8 · The vendor's first mark: a square outline

Why 30 kHz: ComMarker's own pen is 20 kHz. Both Raycus manuals ask for 30 to 60, the MAX leaflet for 27.7 to 62.5. 30 is inside every one.

- **Do:** One minute must have passed since switch-on. Extraction on. Photograph the whole EZCAD2 window and send it. Wait for `GO A8`. Hands away, head not over the plate. Click Mark (F2) once.
- **Say:** `Doing A8` and the time.
- **Claude runs:** Nothing. Claude checks your photo: one object, 10 × 10 mm, at the centre; the frequency set in A7; power and speed as read in A6; loop count 1; Continuous not ticked. If the shipped pen is above 75 % or below 1000 mm/s, Claude says so before GO.
- **You should see:** A bright point runs round the square once, in well under a second, with a short crackle. Then nothing. A thin square is on the scrap.
- **Answer:**
  - A: one square, and it stopped by itself → A9.
  - B: no light, no sound, and the scrap is clean → do **not** raise the power and try again. Calm stop. Research's first suspect is focus.
  - C: it did not stop, or it repeated → Esc in EZCAD2. Light still there after two seconds: red-button stop.
- **If not:** Calm stop. Report what is on the scrap.

### A9 · A filled square

- **Do:** Move the square 15 mm to the side **in the software**, onto clean scrap. Fill it with a hatch, line distance 0.04 mm. Click Light (F1): the red square must be on clean scrap. Stop the light. Extraction on. Photograph the whole window, with the hatch settings showing, and send it. Wait for `GO A9`. Hands away, head not over the plate. Click Mark (F2) once.
- **Say:** `Doing A9` and the time.
- **Claude runs:** Nothing. Claude checks your photo: one object, 10 × 10 mm, moved 15 mm; the pen as in A8; loop count 1; Continuous not ticked; hatch line distance 0.04, not 0.004. Claude notes the hatch angle.
- **You should see:** The bright point sweeps for about three seconds with a steady crackle and a little smoke. A filled 10 mm square. Its colour does not matter today.
- **Answer:** Send the pen values on the screen. Then:
  - A: one filled square, and it stopped by itself → A10.
  - B: it did not stop → Esc in EZCAD2. Light still there after two seconds: red-button stop.
- **If not:** Calm stop. Report.

### A10 · The pedal in EZCAD2 (only if it is set up)

Only if A6 showed a start-mark port and you both agreed to go on. If it showed none, skip to A11: never set a port on a guess. The pedal then stays unplugged until B1.

- **Do:**
  1. Close EZCAD2. Do not save the drawing. Wireshark keeps recording.
  2. Laser off. Plug the pedal into the rear **Pedal** port, not the Rotary port. Put it on the floor, nothing on it.
  3. Wait 10 s. Laser on. Open EZCAD2 again from the same folder. Wait one minute.
  4. In the pen box untick "Use default param", set the A7 frequency, and check "Continuous" is not ticked. Draw a 10 × 10 mm square 15 mm from the A9 square, on clean scrap, and fill it with a hatch, line distance 0.04 mm.
  5. Light (F1): the red square is on clean scrap. Stop the light.
  6. Photograph the whole window. Wait for `GO A10`.
  7. Extraction on. **This press fires.** Hands away, head not over the plate. Press the pedal briefly and take your foot right off.
- **Say:** `Doing A10` at step 1, and the time when you press.
- **Claude runs:** Nothing. Claude checks the photo as in A9.
- **You should see:** One filled square at the new place, 15 mm from the A9 square. EZCAD2 may start again while the pedal stays down (its manual's "level mode"; inferred, not seen), so keep the press short.
- **Answer:**
  - A: one square at the new place, per press → A11.
  - B: nothing happened → note it → A11. The pedal gets its own test in B6.
  - C: it marked more than once, or would not stop → Esc in EZCAD2. Light still there after two seconds: red-button stop.
  - D: light and crackle, but no new square at the new place, and an old square looks burnt twice → calm stop. Stop for today: the controller replayed its memory by itself. Send a photo with the laser off.
  - E: skipped, no port set → A11.
- **If not:** Calm stop. Report how many squares are on the scrap.

### A11 · Close down, measure, save

- **Do:** Close EZCAD2. Do not save the drawing. Laser off. Goggles off. Stop the Wireshark capture and save it as `C:\B4-stick\capture-A.pcapng`. Tape on the far edge of the scrap, arrow pointing away from you. Measure the A9 square with calipers: left to right, and far to near. Measure the head height with the ruler: bottom edge of the head to the scrap. The head has not moved since A7. Copy the `work` copy of the 110mm folder to `C:\B4-stick\after-A`.
- **Say:** `Run step A11`, with the two sizes and the head height.
- **Claude runs:** On the PC: compares `after-A` with `factory`, and checks the capture file is there and not empty. Compares the head height with the focal distance from A1.
- **You should see:** In the chat: which settings files changed during Part A. Not known in advance: `markcfg7` may change, because it holds mark counters (research 05), and its `CORFILE` line changes if A6 answer C set it. The pen library may or may not change.
- **Answer:**
  - A: both sizes 9.8 to 10.2 mm, head height within 1 mm of the card, capture saved → A12. (No card found in A1: Claude notes that the focus rests on the dots alone.)
  - B: a size outside 9.8 to 10.2 mm → note it and go on. EZCAD2's own scale is off, and Claude needs to know before Part B.
  - C: head height more than 1 mm from the card → note it. The focus dots may have moved in shipping (the manual warns of it). Part C waits until they are re-aimed as the manual describes, in an EZCAD2 session of its own (not in this sheet). Part B may go on: it needs no focus.
  - D: `markcfg7` changed → Claude lists the lines. Counters, and the `CORFILE` line from A6, are expected. Anything else is reported. `factory` stays the copy we import.
- **If not:** The laser is already off. Report.

### A12 · Claude reads the recording (no laser)

- **Do:** Nothing. This can be another day.
- **Say:** `Run step A12`
- **Claude runs:** Reads `capture-A.pcapng` by hand on the PC. There is no station command for this yet.
- **You should see:** Claude's list, each line a value, or "same as our software sends", or "different":
  - the start-up sequence EZCAD2 sent, against our `ezcad` dialect, and so the dialect to use;
  - whether EZCAD2 sent `WriteCorTable(1)` and 4,225 correction lines;
  - the output value EZCAD2 wrote when the red light went on in A7, if any;
  - the input word at rest, and the bit that moved in A10;
  - the status words at rest and while marking;
  - the frequency, power and speed words of the A9 mark (the speed word gives the speed unit);
  - the four delay words of the A9 mark, against the pen's Start TC, Laser Off TC, End TC and Polygon TC from A6 (this settles the sign of the laser-on delay);
  - how EZCAD2 switched the oscillator, and whether it ever set output bit 0.
- **Answer:**
  - A: the start-up sequence is the same, the table was sent, and EZCAD2 wrote an output for the red light → Part B may start.
  - B: Claude lists differences, or no table was sent → no Part B until the two of you have settled each one. Our software is changed and tested first, never tried on the machine to see.
  - C: the recording shows no output written for the red light → Part B cannot start until the station has a setting for "no red-light bit". Claude says so now. Research expects this if the pointer is always on (research 04).
- **If not:** Nothing is powered. If the capture is unreadable, Part A's recording steps (A5 to A11) are done again.

---

## Part B: the Pi takes over

Nothing in Part B can burn, as far as the software is built: the doctor commands only read, move the mirrors and switch the red pointer. They are still treated as live.

- A clean scrap stays under the lens. It is the witness: any new mark on it is a red-button stop.
- The Auxiliary red light stays **off** for all of Part B. The only red dot is the mirror dot.

### B1 · Move the cable

- **Do:** EZCAD2 closed. Laser switched **off**, fan silent. Unplug the USB cable from the PC. Plug it into the Pi. Pedal plugged into the rear Pedal port (not the Rotary port), on the floor, nothing on it. Put a clean, unmarked scrap under the lens, or fresh masking tape over the old one. Leave the laser off.
- **Say:** `Run step B1`
- **Claude runs:** `laserctl status`
- **You should see:** In the chat: the station answers. It is still in simulated mode, so it says nothing about the real laser yet.
- **Answer:**
  - A: the station answers → B2.
  - B: Claude cannot reach the Pi → fixed at the PC first.
- **If not:** Nothing is powered. Report.

### B2 · Put the station to sleep

- **Do:** Nothing. Laser stays off.
- **Say:** `Run step B2`
- **Claude runs:** Edits `/etc/laser-station/station.toml`: `mode = "hardware"`, `commissioned = false`. Then `sudo systemctl stop laser-station`. Then shows the two lines.
- **You should see:** Claude reads both lines back and says the service is stopped. The four lamps, if wired, go dark. The Pi's red power lamp stays on, and its green lamp goes back to flickering with SD-card activity. That is right for Part B: the doctor commands refuse to run while the service runs.
- **Answer:**
  - A: both lines read back as written → B3.
  - B: anything else → Claude fixes it and reads back again.
- **If not:** Nothing is powered. Report.

### B3 · Read the machine's own files (laser off)

The design's rule: the machine's own settings and correction file go in before anything is measured. Not taken from the files: the frequency limits stay 30 to 60 kHz, or narrower from the A1 label. The flips stay off until B14. Scale trims stay 1.0 until a real mark. The jump delay stays at its default until B15.

- **Do:** Laser off.
- **Say:** `Run step B3`
- **Claude runs:** Copies the `factory` copy of the 110mm folder to the Pi as `/etc/laser-station/ezcad/110mm`. Then `laserctl ezcad-import /etc/laser-station/ezcad/110mm`. Then puts into `station.toml`: field size, galvo swap, the correction file and its SHA-256, and the pen's delays. Shows those lines. The pen delays come from `MarkParam.lib`, or from the A6 photos if the stick has none. Start TC's sign is unsettled in research: Claude says which sign went in, and the A12 recording decides it. *(Note, 2026-11-18: A12 settled it: EZCAD2 sent Start TC −300 as negative, so `laser_on_delay_us = -300`. Claude also checks that `station.toml` carries the start-up values A12 found, `pwm_half_period = 50`, `pwm_pulse_width = 50` and `fly_res = [0, 131, 1000, 25]`, or leaves them out so the defaults apply; an older copy of the example has 125, 125 and 99.)*
- **You should see:** In the chat, read from the files: field size; which galvo is X; the Negate flags; the start-mark port and level; the red-light port; the correction file's layout, size and scale. Each must agree with A6. The file hashes must equal A2's. A red-light port of -1 or none is normal and is only noted. The start-mark port is only noted; B7 compares it with the measured pedal.
- **Answer:**
  - A: everything agrees → B4.
  - B: a value disagrees with A6 (other than those two ports) → Part B stops until it is explained. Nothing is guessed.
  - C: a file is unreadable or in an unknown layout → Part B stops. We never run with "no correction".
- **If not:** Nothing is sent. Report the line that disagrees.

### B4 · Switch on, look at USB

- **Do:** Goggles on. Clean scrap under the lens, lens cap off. Switch the laser on. Do not touch the pedal.
- **Say:** `Run step B4`
- **Claude runs:** `laserctl doctor usb`
- **You should see:** At the machine: as in A3, quiet. In the chat: one device, `9588:9899`. This command only looks. It sends nothing to the laser.
- **Answer:**
  - A: one device, `9588:9899` → B5.
  - B: `9588:9980` → the board wants a firmware upload first. We have no command for that. Calm stop. Part B ends.
  - C: no device → check the emergency stop, the cable, the switch. Say `Run step B4` once more. Still none → calm stop.
  - D: anything else → calm stop.
- **If not:** Calm stop. Report what Claude listed.

### B5 · First contact

These are the first bytes our software ever sends to a real controller, with the machine's own correction table. If a research lead is wrong, this is where it shows first.

- **Do:** Hands away. Watch the scrap from the side. Listen.
- **Say:** `Run step B5`
- **Claude runs:** `laserctl doctor connect`. Then compares the 4,225 correction lines in its byte log (`/var/lib/laser-station/doctor/`) with the ones EZCAD2 sent in the recording (A12). *(Note, 2026-11-16: `laserctl doctor log-summary <that log file>` prints our side decoded, one command per line. The recording side is read by hand, as in A12: no command reads it.)*
- **You should see:** At the machine: no light, no mark. A soft click from the head is possible: the mirrors go to the centre. In the chat: the board's serial, its version and a status word. Research lead (report 03, unverified): idle reads `0x0220`, ready and not busy. The correction lines equal EZCAD2's.
- **Answer:**
  - A: quiet machine; serial, version and a ready, not-busy status; correction lines equal → B6.
  - B: Claude reports an error or a timeout → calm stop. No second try. Trying the other dialect is a decision for both of you, at the PC.
  - C: any light, mark, smoke or movement that goes on → red-button stop.
  - D: serial and version arrive, but the status word is not the expected idle value → laser off. No step forward. Claude compares it with A12's status words. Decide together at the PC.
  - E: the correction lines differ from EZCAD2's → laser off. Part B stops: our software and EZCAD2 do not read `jcz11.cor` the same way.
- **If not:** Calm stop. Claude keeps the byte log.

### B6 · Which bit is the pedal

- **Do:** Open the phone's clock. Claude names a start time. From then you have 60 seconds: seconds 0 to 10 touch nothing. At 10 press the pedal for one second. At 20 again. At 30 press the Mark button on the head for one second, reaching from the side. At 40 again. Then touch nothing.
- **Say:** `Run step B6`
- **Claude runs:** `laserctl doctor inputs --seconds 60`, started at the named time. Afterwards reports the longest gap between two samples.
- **You should see:** At the machine: nothing moves or lights when you press. In the chat: the input word at rest; the one bit that moved with the pedal, and to which level; whether the Mark button moved a bit. Research leads, unverified and contradictory: rest word `0xFFFA` on another machine, with pressed reading 0; or bits 14 and 15 at 0 with pressed reading 1 (a guess in report 04's check). Pedal bit 14, 15, 2 or 4.
- **Answer:**
  - A: exactly one bit moves with the pedal; the Mark button moves none or another bit → B7.
  - B: the Mark button moves the **same** bit as the pedal → B7. The software cannot tell the two apart. Part C does not start until the button is made unusable: a rigid cover taped over it, or you and Claude agree to disconnect it. Which one goes in the log.
  - C: no bit moves with the pedal → calm stop. Stop for today: the pedal may be wired to the controller's replay input.
  - D: several bits move, or bits flicker untouched → calm stop. Part B ends.
  - E: anything moved or lit when you pressed → calm stop. Stop for today.
- **If not:** Calm stop. Report what you pressed and when. A longest gap over 100 ms: Claude says so, and it is looked at before Part C.

### B7 · Learn the pedal

Known gap: this command gives three seconds each for "released, held, released" and shows its prompts only on Claude's screen. You work by the clock. It may take more than one try. A failed try sends nothing and changes nothing. *(Note, 2026-11-16: as built, its phases are 4 s unless told otherwise, so Claude runs it with `--phase-seconds 3` to keep this step's timing. It now also shows the phases on the configured lamp, dark for foot off and lit for hold, with a beep at each change if a buzzer is wired. Claude's prompts still count.)*

- **Do:** Foot off. Claude names a whole minute. On the phone's seconds: 0 to 3, foot off. Press and hold at the second Claude names. Let go three seconds later. Stay off to second 9.
- **Say:** `Run step B7`
- **Claude runs:** `timedatectl`: the Pi's clock must say it is synchronized. Your phone takes its clock from the network too. Then `laserctl doctor pedal-learn --phase-seconds 3`, started on the whole minute by the Pi's clock. Before the first try Claude says, from the code, whether it ignores the first half second of each phase. If yes: press at 3.5, let go at 6.5. If no: press at 3, let go at 6. *(Note, 2026-11-16: the code ignores the first and last 0.75 s of each phase, so the answer is yes: press at 3.5, let go at 6.5. Without `--phase-seconds 3` the phases are 4 s and these times fail as "not steady".)*
- **You should see:** In the chat: one bit, steady in each phase, and four lines for the configuration: pedal bit, pressed level, rest word, board serial. They must agree with B5 (serial) and B6. Claude also compares the bit with the start-mark port read in B3.
- **Answer:**
  - A: learned, and it agrees with B5 and B6 → B8. If the start-mark port from the files differs, it is noted: the measured bit stands. Research only infers that EZCAD2's port numbers are bit numbers (report 05).
  - B: "not steady", or the timing was missed → say `Run step B7` again. Three tries at most, then calm stop: the tool needs prompts you can see.
  - C: it disagrees with B6 → calm stop.
- **If not:** Calm stop. Nothing is typed into the configuration by hand from memory.

### B8 · The pedal and the red light into the configuration

Rule: we never try an output bit that was not read from this machine. The red-light bit is the output EZCAD2 itself wrote in the A12 recording when the red light went on in A7. A Port page (A6) or file (B3) showing -1 or none is normal; it is noted beside the bit.

- **Do:** Laser off. Wait while Claude edits.
- **Say:** `Run step B8`
- **Claude runs:** Edits `station.toml`: the four lines exactly as B7 printed them, and the red-light bit from A12. Then shows the five lines.
- **You should see:** Five values, the same as in the log.
- **Answer:**
  - A: all five match → B9.
  - B: a value differs from the log → Claude corrects it and reads back again.
- **If not:** Nothing is sent. Report which value is in doubt.

### B9 · The red pointer

If B8 set "no red-light bit", skip this step → B10. *(Note, 2026-11-16: not possible yet. The station has no "no red-light bit" setting; see A12 answer C.)*

- **Do:** At least 10 s since the laser went off. Goggles on. Laser on. Watch the scrap from the side. Tap when Claude writes "Waiting for your tap": once for on, and later once for off.
- **Say:** `Run step B9`, and after you have looked: `Red off`
- **Claude runs:** `laserctl doctor redlight on --seconds 60`, then on your word `laserctl doctor redlight off` *(Note, 2026-11-16: as built, `redlight on` keeps the pointer on for the `--seconds` given and then switches it off itself as the command ends; nothing can leave it on afterwards. So send `Red off` within the 60 s. The dot going out when the 60 s are up is expected and is not answer F. Claude starts `redlight off` only after `redlight on` has ended, because the two cannot run at once; it waits for your second tap and sends the pointer-off once more.)*
- **You should see:** A mirror dot on the scrap after the first tap. No dot after the second. Research says the pointer may simply be on all the time.
- **Answer:**
  - A: on with "on", off with "off" → B10.
  - B: on all the time, never changes → note it → B10. The dot then says nothing about what the Pi is doing.
  - C: never on, and the byte log shows the bit was written → calm stop. Part B ends: the next steps need the dot.
  - D: something else switched (a click, a lamp, the fan, the lift) → calm stop. Part B ends.
  - E: any spark or mark → red-button stop.
  - F: the dot came on and went out by itself within a second → tell Claude. Claude checks the byte log for the light bit written and then `WritePort(0)`. If that is what happened, the bit works: note it → B10.
- **If not:** Calm stop. Report what switched. If you cannot see a red dot through the goggles: never lift them. Dim the room light. Still nothing: calm stop, and say "cannot see the dot".

### B10 · Does the controller replay by itself?

Why now: the controller has an input that replays whatever list is in its memory, with no computer. If the pedal or the Mark button is wired to it, a press could repeat a real engraving behind our software's back. We find out now, while the only list in memory cannot burn. A pass shows where these two controls go today. Our software still overwrites the controller's memory on every exit.

- **Do:**
  1. Auxiliary red light off. Only the mirror dot may be lit.
  2. When Claude writes "Waiting for your tap": tap once. The mirror dot traces a shape once and rests, away from the centre.
  3. Pull the laser's USB plug out of the Pi. Send `pulled`.
  4. Wait for Claude to write `PRESS NOW`.
  5. Press the pedal for one second. Watch five seconds. Press the Mark button for one second, from the side. Watch five seconds.
  6. Laser off. Wait 10 s. Plug the cable back into the Pi.
- **Say:** `Run step B10`, then `pulled` after step 3.
- **Claude runs:** `laserctl doctor remark-test`. It ends with an error when the cable goes: expected. On `pulled`, Claude reads the command's own lines and its byte log in `/var/lib/laser-station/doctor/`. Claude writes `PRESS NOW` only if the last thing sent before the pull was the traced jump list with the light bit on, and nothing came after it: no `ResetList`, no harmless list, no `WritePort(0)`. Otherwise Claude writes `BLIND`. If the command printed other instructions, Claude passes them on word for word. *(Note, 2026-11-16: as built, the command prints its own "Now press the pedal..." line straight after the trace, while still connected. In this step that line is not passed on: the presses wait for the pull and Claude's `PRESS NOW`. When the cable goes, its last lines say whether anything but status reads was sent after the trace, and end "The controller replayed the list by itself: NOT KNOWN, because the connection was lost." That is expected here; the answer comes from your presses. The trace lasts about 1 s and rests at a corner of the 20 mm square, 10 mm from the centre each way.)*
- **You should see:** After the trace, the mirror dot stays lit and still, off the centre, through both presses. No light, no mark.
- **Answer:**
  - A: the dot traced once away from the centre, then stayed still through both presses, and Claude confirmed the list was left in memory → B11.
  - B: it traced again after the pedal → calm stop. Stop for today. The pedal must be rewired before any marking.
  - C: it traced again after the Mark button → calm stop. Stop for today. The button must be dealt with first.
  - D: you never saw a mirror dot → calm stop. The test was blind and has not passed.
  - E: any spark or mark → red-button stop.
  - F: the dot went out after the trace, or Claude wrote `BLIND` → the test was blind. **Not passed.** Press nothing. Laser off, wait 10 s, plug the cable back in. Part B stops until `remark-test` leaves the dot on and the list in memory. Part C cannot start before that.
- **If not:** Calm stop. Report which press was followed by movement. If you cannot see the mirror dot through the goggles: never lift them. Dim the room light. Still nothing: calm stop, and say "cannot see the dot".

### B11 · The cable is pulled during a red trace

Why: what the controller does with a running list when USB goes (research 10 T4, report 03 test 6), and a second replay check, with a list nothing could overwrite. C8 does the same during a real mark, and only if this step answers A.

- **Do:** At least 10 s since the laser went off. Goggles on. Laser on. Claude says beforehand how long the square traces. Tap when Claude asks. While the red square traces, pull the laser's USB plug out of the Pi, and start the phone's stopwatch. Watch until the dot rests, 30 seconds at most. Press the pedal one second, watch five. Press the Mark button one second from the side, watch five. Laser off. Wait 10 s. Plug the cable back in.
- **Say:** `Run step B11`
- **Claude runs:** `laserctl doctor square --mm 20`. It ends with an error when the cable goes: expected. *(Note, 2026-11-16: as built, each list traces the square for about 1 s and is run again and again for `--seconds`, 20 by default, so the pull lands inside one of these lists, which then runs to its own end. Claude tells you this as "how long the square traces".)*
- **You should see:** The square may go on tracing for a while after the pull (research expects a list to run to its end), then rests. It stays still through both presses.
- **Answer:** Send how long it traced after the pull. Then:
  - A: the dot stopped by itself, and stayed still through both presses → B12.
  - B: it traced again after a press → calm stop. Stop for today.
  - C: it never stopped (still tracing at 30 s) → power switch off. Stop for today. C8 is not to be run.
  - D: no mirror dot → not passed. Calm stop.
  - E: any spark or mark → red-button stop.
- **If not:** Calm stop.

### B12 · The pedal held at switch-on

Why: one owner's laser fired the moment it was switched on, with no software running (research 10, incident 72990).

- **Do:** Laser off, at least 10 s. Clean scrap. Foot on the pedal, and hold it down. Switch on, with your head not over the plate. Watch ten seconds. Then send the Say words, still holding. When Claude writes "reading", hold five seconds more, then foot off.
- **Say:** `Run step B12`
- **Claude runs:** `laserctl doctor inputs --seconds 20`, and writes "reading" as it starts.
- **You should see:** Nothing moves or lights. In the chat: the pedal bit reads pressed until you let go, then it reads as at rest.
- **Answer:**
  - A: nothing moved or lit; the bit read pressed, then rest → B13.
  - B: anything moved or lit → red-button stop. Stop for today.
  - C: the pedal bit never read pressed → calm stop. Tell Claude.
- **If not:** Calm stop.

### B13 · A red square

A rough check of size only. It cannot show whether the correction file works: the table does nothing at the centre (research 05). B5 checked the table. Scale is set in C12 from a real mark, never from the red dot.

- **Do:** Laser off first. Stick masking tape on the scrap under the lens. With calipers and pen draw a line 50 mm long, left to right, near the middle of the area under the lens, with a tick at each end. Hands out. Wait 10 s. Goggles on, laser on. Tap when Claude asks. From the side, compare the square's left and right sides with the two ticks.
- **Say:** `Run step B13`
- **Claude runs:** `laserctl doctor square --mm 50`. If the command refuses 50, Claude says so, and the size check waits for C6.
- **You should see:** A red square around the centre: closed, steady, four straight sides, about as wide as your pen line. The tape stays clean. A wrong field size (125 against 110 mm) would show as about 7 mm.
- **Answer:** Send two gaps: the square's left side to the left tick, and its right side to the right tick, in mm. Plus means outside the tick, minus inside. Claude adds them. Then:
  - A: a square with straight sides, the two gaps adding up to within 2 mm → B14.
  - B: 5 mm or more → Part B stops. The field size is in doubt.
  - C: 2 to 5 mm → note it → B14. The red dot's own scale may be off by a few percent; C6 and C12 settle scale from a real mark.
  - D: the square sits so far to one side that you cannot compare → laser off, move the tape, again.
  - E: not a square (a dot, a line, an open shape) → calm stop.
  - F: any mark on the tape → red-button stop.
  - G: no mirror dot during the command → calm stop. Claude checks the byte log for the light bit.
- **If not:** Calm stop. Send a photo of the tape.

### B14 · Which way round: the letter F

- **Do:** Stand where you will stand to work the machine, at arm's length, head not over the plate. Tap when Claude asks. Look at the red letter F, 30 mm tall.
- **Say:** `Run step B14`
- **Claude runs:** `laserctl doctor arrow`
- **You should see:** A capital F that reads normally from where you stand: the foot of the stem toward you, the two arms pointing to your right.
- **Answer:** Send two things: where the foot of the stem points (toward me, away, left, right) and where the arms point.
  - A: foot toward me, arms right → B15.
  - B: anything else → Claude works out the swap, `flip_x` and `flip_y` from your two directions, changes all of them at once, says which, reads them back, and you say `Run step B14` again. Two rounds at most, then Part B stops.
  - C: no mirror dot during the command → calm stop. Claude checks the byte log.
- **If not:** Calm stop. Report the two directions.

### B15 · The speed unit

- **Do:** Tap when Claude asks. Start the phone's stopwatch when the dot starts moving. Stop it when the dot rests. Send the seconds.
- **Say:** `Run step B15`
- **Claude runs:** `laserctl doctor timing`. Compares your time with the time the command printed.
- **You should see:** The red dot jumps back and forth for some seconds and stops by itself. In the chat: the measured speed unit and jump-delay unit. Research leads: 1.28 ms per count (from another machine's recording; the arithmetic was checked, the machine never was) or 1.00.
- **Answer:**
  - A: Claude measures 1.28 or 1.00 within a few percent, it agrees with the recording (A12), and your time is within about 20 % of the command's → Claude writes `speed_tick_ms`, turns the A6 jump delay into counts with the measured unit and writes `jump_delay`, and reads both back → B16.
  - B: another value, or it disagrees with A12, or your time is more than about 20 % off → Part B stops. This number decides how hot every mark is.
  - C: the dot does not stop → calm stop.
  - D: no mirror dot during the command → calm stop. Claude checks the byte log.
- **If not:** Calm stop. Report how long the dot moved.

### B16 · Stop in the middle

- **Do:** Tap when Claude asks. Start the stopwatch when the dot starts moving. Stop it when the dot rests. Send the seconds.
- **Say:** `Run step B16`
- **Claude runs:** `laserctl doctor stop-test`. Compares your time with the moment the command sent the stop, from its output.
- **You should see:** The red dot starts tracing, then rests soon after the stop. In the chat: the status words say "not busy" after the stop.
- **Answer:**
  - A: it rested within about a second of the stop, and Claude sees "not busy" → laser off. Look closely at the scrap: no new mark anywhere. Send yes or no. No new mark → Part B is done. A new mark → stop for today.
  - B: one to two seconds after the stop → note it. Part C waits until Claude has read the byte log.
  - C: more than two seconds, or it never stops, or Claude does not see "not busy" → calm stop. Stop for today: a stop that does not stop.
  - D: no mirror dot visible → calm stop. The test was blind.
  - E: any spark or mark → red-button stop.
- **If not:** Calm stop. Report how long it traced.

---

## Part C: the first mark with our software

*(Note: when running with the Mini PiTFT screen and no discrete lamps or buzzer, the screen and its two buttons are the station's primary indicators. Wherever a step below names a lamp or the buzzer, read the screen instead. Its pages show each state plainly in high-contrast colour and distinct shapes so they can be read through laser goggles in step C0 before C1.)*

**The screen in place of the lamps and the buzzer** (added 2026-11-18 by Claude). Each cue that C1 to C13 rely on, and the screen page that replaces it. Every page has one or two big words and a layout of its own, so the pages are told apart through goggles by shape; colour is a bonus. Parts D and E use the same cues. Step C0 shows every page, in this order, with the laser off. Nobody has seen these pages on the real panel or through goggles yet.

| Lamp or buzzer, as the steps say it | Steps | The screen: big words, layout, the line under them |
|---|---|---|
| OK: one short flash every 4 s | C1 | **NO JOB**, words only; "LASER NOT ON USB" |
| OK: two short flashes every 4 s (backend not reached) | C1 | Nothing: never built, the station is not told about the backend. The screen says NO JOB either way |
| No flashing lamp | C1 answer C | A dark screen: the station is not running |
| The job's lamp (BLACK or GOLD) on steady: a job waits | C2, every firing step | **LOAD BLACK** or **LOAD GOLD** on a tile in the blank's colour; "BLANK, THEN LASER ON". While the job is prepared: **PREPARING** |
| The job's lamp blinks slowly, one short beep: the pedal is live | C3, C4, C11, every firing step | **PEDAL LIVE**, a thick orange bar down each side; "TAP: RED BOX". In the first minute also "WARM-UP" |
| The job's lamp blinks fast: the red box traces | C3 | **RED BOX ON**, the side bars and a dashed red square; "HOLD, THEN LIFT" |
| The job's lamp steady and OK blinking slowly: the pedal is dead | C3 answer C, C7 answer F, C10 answer C | **PEDAL DEAD**, a dashed frame and a slashed circle; "LASER OFF AND ON" |
| LASER blinks fast and the buzzer ticks: keep holding | C4, every firing step | **HOLD** with the seconds left as one large figure, 2 then 1, and a row of 8 cells under it that fill one each quarter second, never all eight |
| Fast beeping, OK blinking fast beside LASER: the hold is done, lifting fires | C4, every firing step, the calm stop's step 1 | **LIFT**: the whole screen lit, an up arrow at each end; "TO ENGRAVE", and a bar running down over the 3 s to lift |
| LASER steady: engraving | C4 (and its answer C), every firing step, the calm stop's step 2 | **ENGRAVING**, hazard stripes along the top and the bottom; "LASER FIRING" and the progress |
| OK on, two beeps: finished well | C4, C5, C10, C13 | **DONE**, a dashed frame and a tick; "LASER OFF, PART OUT" |
| LASER blinks slowly, OK on, one long beep: stopped with the pedal | C7 | **STOPPED**, a dashed frame and a solid square; "LASER OFF", "BLANK IS SCRAP" |
| LASER flashes a count, pauses, repeats: a problem | C8, C9, C9b, C10 answer B | **PROBLEM** and its number (the count), a yellow frame; the problem's sentence |
| A killed program leaves the lamps as they were | C9 | The last page (ENGRAVING) stays until systemd's clean-up after the kill switches the backlight off (`safeoff`, then `screenoff`); then STARTING when the service is back, then PROBLEM 3 |
| No lamp named: held too long, nothing fired, the red box traces | The gestures, C4 answer B | **HELD TOO LONG** for 5 s, between the side bars (the pedal is live); "RED BOX ON" |
| No lamp named: the station is late, or the hold is done but not yet recorded, so the screen cannot say what a lift would do | Any step with the pedal live | **WAIT**, an hourglass in a thick white frame; "DON'T MOVE FOOT", "LASER OFF FIRST". Keep your foot as it is and, to stop, switch the laser off first. If the hold's record comes in time, LIFT follows. (Since the second review of 2026-11-18 a lift while WAIT shows engraves nothing: the laser fires only under LIFT, below) |
| Every beep, and the ticking | All | Nothing: a screen cannot call you. Look at it at each moment a step names |

The screen follows the station by a moment. Changed 2026-11-18 after a review: the screen reads the pedal gate's own state from the laser's thread, not the station's summary, which a slow write to the job database could hold back for up to 3 s (the review saw HOLD on the screen for 2.97 s while lifting would already fire). HOLD shows only while the gate is counting the hold, LIFT only once the hold is done and recorded, and WAIT when the screen cannot say. Measured on the PC with the simulated laser (6 jobs, after that change): the LIFT page reached the screen's driver at most 0.065 s after the hold was done, most of it the screen's own thread looking every 0.05 s, and WAIT never showed. On the Pi, drawing the page, sending it to the panel (about 0.035 s) and the panel's refresh come on top: about 0.2 s in all, by Claude's estimate. That leaves almost all of the 3 s to lift. But in that moment the screen still shows HOLD while lifting already fires, so the rule above stands: if you cannot tell whether the two seconds were up, treat the hold as done and keep your foot down.

**The laser fires only under LIFT** (changed again 2026-11-18, after a second review found that a screen that froze during the hold left HOLD up while lifting fired). Now the station fires on a lift only if the screen confirms that LIFT was on it when your foot came up. A lift while HOLD, WAIT or anything but LIFT shows (a frozen HOLD included), or while the station has darkened the screen, engraves nothing, and a working screen then says NOT ENGRAVED: tap if the red box has gone off, then hold again. A screen dark for a reason the station cannot see (a dead backlight, a loose cable to the panel) is not covered: the station believes the LIFT it sent is showing. Step C0 is that check. With the screen dark during a hold, the back-out rule above applies: keep your foot down and switch the laser off first. So the moment above, HOLD on the screen while lifting fires, can no longer happen; lifting the instant the two seconds are up, before LIFT has appeared, is refused too: wait for LIFT. A screen that stops while the pedal is live goes dark within a second. A screen that is not working arms nothing, and a hold begun while it is not working is not recorded, so its lift engraves nothing. The back-out rule above still stands. Tested on the PC only; the times have not been measured on the Pi.

**Before Part C:**

- The four lamps and the buzzer are wired, and were checked one by one (`docs/wiring.md`). With your goggles on you can tell each lamp apart from where you stand.
- The Part C gate under "Claude checks before you go to the garage" is met.
- If B6 answered B: the Mark button's cover is on, or the button is disconnected.
- If A11 answered C: the focus dots have been re-aimed.

**Material.** Tell Claude the scrap's colour in C2. Below, `<colour>` means `black` or `gold` to match it. If the scrap is neither, Claude uses `black`, the gentler profile (Claude's choice, not from the research). If `station.toml` names them differently, Claude uses the names in the file and says so. Both are uncalibrated starting points from research: 45 kHz, 0.04 mm line spacing.

**The pedal gestures, once more:**

- **Tap:** foot off at least half a second, then press and let go, about a quarter of a second. Red box on. Tap again: off. A tap can never fire.
- **Hold two seconds, then lift:** the laser fires as your foot comes up, not while you hold. While you hold, LASER blinks fast and the buzzer ticks (or the screen counts `HOLD 2 -> 1`). At two seconds the ticking turns to fast beeping and the OK lamp blinks fast beside LASER (the screen lights up with `LIFT`): lift your foot then. Only after the red preview has traced at least two seconds, and after the station's warm-up timer has elapsed. Letting go before the two seconds fires nothing.
- **Held too long:** if your foot is still down three seconds after the fast beeping began, nothing fires. The red box keeps tracing. Lift your foot, then press and hold again. Lift within a few seconds: a pedal that stays down ten seconds in all is reported as stuck. Nothing fires then either, but the pedal is dead until the laser has been switched off and on.
- **To back out once the fast beeping has begun:** do not lift. Keep your foot down and switch the laser off, then take your foot off. (Or keep it down until the beeping stops, about three seconds, then lift: nothing fires.) Well before the two seconds are up, letting go is enough. If you cannot tell whether the two seconds were up, treat the hold as done and keep your foot down: the lamps, the buzzer and the screen follow the station by a moment. *(Note, 2026-11-17: the stuck-pedal sentence above and the last two sentences here were added by Claude from the code after the documents were updated. Like the other gesture changes, nobody has reviewed them.)*
- The red box switches itself off 60 seconds after your last press. If it has gone, tap again.
- Once the laser has started, any press stops it.

**Firing a job** always goes like this, and every step that fires says it in full: wait until the job's lamp is on steady. Extraction on. Laser on. When the job's lamp starts to blink slowly, note the time. At 70 seconds after that: hands back, step back, head not over the plate. Tap. Look at the red box from the side for 2 to 50 seconds. Press and hold. At two seconds the ticking turns to fast beeping and the OK lamp blinks fast beside LASER: lift your foot, and keep it off. The laser starts as your foot comes up, and LASER goes steady.

Why 70 seconds: the station counts its minute from when it saw the laser, a few seconds after your switch.

### C0 · Read the screen through your goggles (no laser)

Added 2026-11-18. Nothing in this step can reach the laser: `laserctl rehearse` only draws pictures on the screen, and it refuses to run while the station service runs. The Pi needs the release that has it.

- **Do:** Laser off. Goggles on. Stand where C3 and C4 put you: at the front of the machine, your foot at the pedal. Read each page as it comes. A card with a grey band across its top, "REHEARSAL", names it first.
- **Say:** `Run step C0`
- **Claude runs:** `systemctl is-active laser-station` (it must say `inactive` or `failed`; `laserctl rehearse` refuses otherwise), then `laserctl rehearse`: about three minutes. `laserctl rehearse --seconds 6` gives each page longer.
- **You should see:** Every page of the table above, in that order, each after its card. At the end the gesture twice at real speed: RED BOX ON; HOLD counting 2, then 1, its cells filling; LIFT lighting the whole screen; then ENGRAVING and DONE. The second time LIFT stays its full 3 s and HELD TOO LONG follows. The screen ends blank and dark.
- **Answer:**
  - A: you read every page from where you stand, and LIFT is unmistakable from HOLD and from ENGRAVING → C1.
  - B: a page you could not read, or could not tell from another → name it. Claude changes it, then C0 again. No C1 before A.
  - C: the screen stays dark, or shows something else → Claude looks at the screen's settings. No C1.
- **If not:** Tell Claude what the screen did. The laser was never involved.

### C1 · Switch the station to the real laser

The laser must be off when the service starts. A laser that is already on never arms.

- **Do:** Laser off. Claude reads back from the log: B6 answer, replay tests passed (A in B10 and in B11), red pointer (B9), pedal at switch-on (B12), letter F answer A (B14), speed unit (B15), stop test (B16), and every "Part C waits" from Parts A and B, with how it was cleared. You confirm each. Any blank, a replay test not passed, or a wait not cleared: no C1.
- **Say:** `Run step C1`
- **Claude runs:** Edits `station.toml`: `commissioned = true`; `mode` stays `"hardware"`. Shows: `mode`, `commissioned`, `dialect`, `pedal_bit`, `pedal_pressed_level`, `idle_input_word`, `board_serial`, the correction file and its SHA-256, field size, swap and flips, `speed_tick_ms`, `jump_delay`, the red-light bit, `min_frequency_khz` and `max_frequency_khz` (inside both the A1 label and 30 to 60), the plan limits (power 10 to 100 %, dose cap 1.0 J/mm²), `max_chunk_s` (1.0), and both material profiles with `calibrated = false`. Then `sudo systemctl start laser-station`, then `laserctl status`. *(Note, 2026-11-16: as built, `commissioned = true` also needs `mark_button` set from B6 (`covered`, `disconnected` or `not_present`; never `unknown`) and `replays_by_itself = "no"` from B10, and the file needs `controller.stall_limit_s` (0.25, copied from the example). Claude sets and shows these three as well; without them the service refuses to start and names the key.)* *(Note, 2026-11-17: with the fire-on-release change the file also needs `gate.release_window_s` (3.0, copied from the example; 0.5 to 5, and less than the pedal's `stuck_s` minus `hold_s`), and `controller.stall_limit_s` must be above `pedal.debounce_s`. Claude sets and shows both.)*
- **You should see:** Claude reads every value. Each matches the log. The status says: laser off, nothing waiting. The OK lamp gives one or two short flashes every four seconds. Two flashes means the backend has not been reached for 10 minutes: expected until E5.
- **Answer:**
  - A: values match, OK lamp flashes → C2.
  - B: the service refuses to start and names a key → Claude fixes that key and reads it back.
  - C: no flashing lamp → stop. The laser is off.
- **If not:** The laser is off. Report what the lamps do.

### C2 · Queue the first test job

- **Do:** Laser off. A clean scrap plate, at least 100 × 80 mm, centred under the lens. Tell Claude its colour.
- **Say:** `Run step C2`, with the colour.
- **Claude runs:** `laserctl testgrid --material <colour> --grid-id C-FIRST --rows power_pct=40,50 --columns speed_mm_s=1200,1500`, then `laserctl jobs`, then `laserctl render <id> c-first.png`
- **You should see:** In the chat: the job is ready, and Claude sends or describes the picture: four 5 mm squares with small labels. The BLACK lamp (or GOLD) is on, steady: a job waits.
- **Answer:**
  - A: lamp on, Claude says ready → C3.
  - B: the station refused the job → Claude reads the reason. No laser yet.
- **If not:** The laser is off. Report the lamps.

### C3 · Switch on, tap, look

- **Do:** Goggles on. The job's lamp is on steady. Extraction on. Switch the laser on. Wait for the job's lamp to blink slowly (one short beep): the pedal is live. Note the time. Tap once. Look from the side where the red box sits. Tap again.
- **Say:** `Run step C3` after switching on.
- **Claude runs:** `laserctl status`
- **You should see:** A slow blink some seconds after switching on (how long the laser takes to appear on USB is not known: research 12). After the tap: a red box (expected left of centre and away from you), and the job's lamp blinks fast. The whole box is on the scrap, with 5 mm to spare. After the second tap: no red box, slow blink.
- **Answer:**
  - A: the box is fully on the scrap → C4.
  - B: the box is partly off the scrap → tap it off, laser off, wait 10 s, move the scrap, then C3 again.
  - C: the job's lamp stays steady and the OK lamp blinks slowly → the pedal is dead (the laser came on too early, or was off too short a time). Laser off, wait 10 s, on.
  - D: a red box without a tap, or a tap does nothing → calm stop.
- **If not:** Calm stop. Report the lamps.

### C4 · The first mark

- **Do:** Extraction on. Wait until at least 70 seconds after the slow blink began (C3). Hands back. Step back. Head not over the plate. Tap: red box on. Look at it from the side for at least two seconds, and less than 50. Then press and **hold**. The LASER lamp blinks fast and the buzzer ticks. Keep holding. At two seconds the ticking turns to fast beeping and the OK lamp blinks fast beside LASER: **lift** your foot then, within three seconds, and keep it off.
- **Say:** `Run step C4` when it is over.
- **Claude runs:** `laserctl audit -n 20`
- **You should see and hear:**
  - During the hold: the red box still traces. Ticking.
  - At two seconds: fast beeping, and OK blinks fast beside LASER. The red box still traces. Nothing marks yet.
  - As your foot comes up: the red box stops tracing (the dot goes out, unless B9 found it always on). LASER goes steady. A bright point moves on the plate. A crackle. A little smoke. Under ten seconds.
  - Then quiet. The OK lamp is on. Two beeps.
- **Answer:**
  - A: it marked, stopped by itself, OK lamp on → C5. Leave the laser on.
  - B: the hold or the lift did nothing → Claude reads the reason from the audit (too early, not a clean press, let go before two seconds, or held too long: still down three seconds after the fast beeping began). If the box went out by itself, the preview timed out: tap again, then hold and lift. Try once more.
  - C: LASER lamp steady, but no light, no sound, no mark → treat it as firing. Do not lean in to look. Press the pedal once, then calm stop. Do not fire again.
  - D: it marks outside the box, or is still marking at fifteen seconds → press the pedal once. Not stopped in two seconds: red-button stop.
- **If not:** Calm stop. Report the lamps and the plate.

### C5 · The pedal is dead after a job

- **Do:** Laser still on, OK lamp on. Head not over the plate. Press the pedal for one second. Press the Mark button for one second, from the side. Then switch the laser off.
- **Say:** `Run step C5`
- **Claude runs:** `laserctl audit -n 10`
- **You should see:** Nothing. No red dot, no light, no sound.
- **Answer:**
  - A: nothing happened → C6.
  - B: a red dot or movement → calm stop. Stop for today.
  - C: any spark or mark → red-button stop.
- **If not:** As the answers say.

### C6 · Look at the first mark

- **Do:** Laser off. Tape on the far edge of the plate, arrow pointing away. Wipe the marks with a damp cloth, dry them. Measure the block of four squares with calipers, outer edge to outer edge: left to right, and far to near. Hold Claude's `c-first.png` next to the plate. Claude names one cell (for example "40 %, 1500 mm/s"): say which corner of the plate it is in (far-left, far-right, near-left, near-right).
- **Say:** `Doing C6`, with the two numbers and the corner.
- **Claude runs:** Nothing. Claude checks your corner against the picture and writes in the log how the picture maps onto the plate. Part D uses that.
- **You should see:** Four squares with sharp edges. Labels that read normally from where you stood. No thin lines between the squares or between the labels. Both measurements near 11.0 mm.
- **Answer:**
  - A: both 10.7 to 11.3 mm, and the corner matches → C7.
  - B: outside that → Part C stops. The field size or the scale is wrong.
  - C: not squares, labels mirrored, or lines joining the squares → Part C stops.
  - D: the corner does not match the picture → Part C stops until Claude has worked out how the picture maps onto the plate.
- **If not:** The laser is off. Send a photo.

### C7 · Stop a mark with the pedal

- **Do:** Laser off. Slide the scrap so clean metal is where the last grid was. Then: wait until the job's lamp is on steady. Extraction on. Laser on. When the job's lamp starts to blink slowly, note the time. At 70 seconds after that: hands back, step back, head not over the plate. Tap. Look at the red box from the side for 2 to 50 seconds. Press and hold. At two seconds the ticking turns to fast beeping and the OK lamp blinks fast beside LASER: lift your foot, and keep it off. The laser starts as your foot comes up, and LASER goes steady. Count "one, two". Then press the pedal once. When all is quiet: press the pedal for one second, then the Mark button for one second from the side. Nothing may happen. Then laser off.
- **Say:** `Run step C7` before switching on.
- **Claude runs:** `laserctl testgrid --material <colour> --grid-id C-STOP --rows speed_mm_s=500,800 --columns power_pct=30,40,50`, and afterwards `laserctl audit -n 20`
- **You should see:** Light and sound stop at once or within about a second. How fast is not known on the real machine. The LASER lamp blinks slowly, the OK lamp is on, one long beep. On the plate: an unfinished grid. Nothing after the two last presses.
- **Answer:** Send how long it went on after your press.
  - A: under about a second, nothing after the last presses → C8.
  - B: one to two seconds → note it. Part C pauses until Claude has looked.
  - C: longer, or it did not stop → red-button stop.
  - D: a deep burnt dot where it stopped → stop for today: the beam stood still.
  - E: after the last presses, a red dot or movement → calm stop, stop for today; light or a mark → red-button stop.
  - F: before you fired, the OK lamp blinked slowly with the job's lamp steady → laser off, wait 10 s, on.
- **If not:** As the answers say.

### C8 · The USB cable is pulled mid-mark

Why: if the Pi dies, the controller should finish at most one one-second piece and stop by itself (design rule S6). Seen only in the simulator. **Only after B11 answered A.**

*(Note: in the `ezcad` dialect, where the host switches the oscillator before and after each chunk, pulling USB leaves the oscillator enabled with nothing marking until the laser is switched off. "Switch the laser off as soon as the light stops" below covers it: do not wait.)*

- **Do:** Laser off. Clean scrap in place. Put the Pi where your hand reaches its USB plug without leaning over the laser. Then: wait until the job's lamp is on steady. Extraction on. Laser on. When the job's lamp starts to blink slowly, note the time. At 70 seconds after that: hands back, step back, head not over the plate. Tap. Look at the red box from the side for 2 to 50 seconds. Press and hold. At two seconds the ticking turns to fast beeping and the OK lamp blinks fast beside LASER: lift your foot, and keep it off. The laser starts as your foot comes up, and LASER goes steady. Two seconds later, pull the laser's USB plug out of the Pi. **Then touch nothing else.** The controller still holds a piece of the engraving: foot off the pedal, hands off the Mark button. Switch the laser off as soon as the light stops. Only then plug the cable back in.
- **Say:** `Run step C8` before switching on.
- **Claude runs:** `laserctl testgrid --material <colour> --grid-id C-PULL --rows speed_mm_s=500,800 --columns power_pct=30,40,50`, and afterwards `laserctl status` and `laserctl jobs`
- **You should see:** Light and sound stop by themselves within about a second. The LASER lamp flashes a count, pauses, repeats.
- **Answer:** Send how long it marked after the pull.
  - A: it stopped by itself within about a second, and Claude says the job is interrupted and nothing resumed → C9.
  - B: still marking at two seconds → red-button stop, then the power switch at once. Do not press the pedal: it cannot stop anything now.
  - C: it stopped by itself, but between one and two seconds → note it. Part C pauses until Claude has looked: one piece ran longer than the design allows.
- **If not:** Red-button stop. Report how long it marked.

### C9 · The station's program dies mid-mark

- **Do:** Laser off. Clean scrap in place. Then: wait until the job's lamp is on steady. Extraction on. Laser on. When the job's lamp starts to blink slowly, note the time. At 70 seconds after that: hands back, step back, head not over the plate. Tap. Look at the red box from the side for 2 to 50 seconds. Press and hold. At two seconds the ticking turns to fast beeping and the OK lamp blinks fast beside LASER: lift your foot, and keep it off. The laser starts as your foot comes up, and LASER goes steady. Then only watch. When all is quiet and the LASER lamp flashes a count of three: press the pedal for one second, then the Mark button for one second from the side. Nothing may happen. Then laser off.
- **Say:** `Run step C9` before switching on.
- **Claude runs:** `laserctl testgrid --material <colour> --grid-id C-KILL --rows speed_mm_s=500,800 --columns power_pct=30,40,50`. Watches `laserctl status`. About a second after it says engraving: `sudo systemctl kill --signal=SIGKILL laser-station`, and writes `KILLED` at once. Afterwards `laserctl status` and `laserctl jobs`.
- **You should see:** Light and sound stop within a second or two of the kill, so before or soon after `KILLED` reaches you. Nothing starts again. For a few seconds the LASER lamp may stay steady: a killed program leaves the lamps as they were. Then it flashes a count of three: an engraving did not finish. Nothing after the two presses.
- **Answer:** Send how long it marked in all.
  - A: it stopped, nothing resumed, nothing after the presses, and Claude says the job is interrupted → C9b or C10.
  - B: still marking two seconds after you read `KILLED` → red-button stop. The pedal does nothing here: the station is dead.
  - C: it started again by itself → red-button stop.
  - D: after the presses, a red dot or movement → calm stop, stop for today; light or a mark → red-button stop.
- **If not:** As the answers say.

### C9b · Optional, once: the red button during a mark

Your decision. Until now the red button has been pressed only with nothing running (A4). Raycus's manuals say a sudden power cut does great harm to the source; ours may be a MAX, so treat it as true for both. Do this once, never as a habit, or skip it.

- **Do:** Laser off. Clean scrap in place. Then: wait until the job's lamp is on steady. Extraction on. Laser on. When the job's lamp starts to blink slowly, note the time. At 70 seconds after that: hands back, step back, head not over the plate. Tap. Look at the red box from the side for 2 to 50 seconds. Press and hold. At two seconds the ticking turns to fast beeping and the OK lamp blinks fast beside LASER: lift your foot, and keep it off. The laser starts as your foot comes up, and LASER goes steady. Two seconds later, press the red button. Then the power switch off. Wait 10 s. Release the button (twist). Switch on. Watch ten seconds: nothing may move or light. Then laser off.
- **Say:** `Run step C9b` before switching on, or `Skip C9b`.
- **Claude runs:** `laserctl testgrid --material <colour> --grid-id C-ESTOP --rows speed_mm_s=500,800 --columns power_pct=30,40,50`, and afterwards `laserctl status` and `laserctl jobs`
- **You should see:** Light and sound stop at once when the button goes in. After switch-on nothing moves or lights. The station shows a problem: the job was interrupted.
- **Answer:**
  - A: it stopped at once; nothing after switch-on; Claude says the job is interrupted → C10.
  - B: light kept going after the button went in → note how long. The button does not stop emission by itself; only the power switch does. Stop for today.
  - C: anything moved or lit after switch-on → red-button stop. Stop for today.
  - D: skipped → C10.
- **If not:** Power switch off. Report.

### C10 · A bigger grid for scale

- **Do:** Laser off. Clean scrap in place. Then: wait until the job's lamp is on steady. Extraction on. Laser on. When the job's lamp starts to blink slowly, note the time. At 70 seconds after that: hands back, step back, head not over the plate. Tap. Check from the side that the red box is on the scrap, for 2 to 50 seconds. Press and hold. At two seconds the ticking turns to fast beeping and the OK lamp blinks fast beside LASER: lift your foot, and keep it off. The laser starts as your foot comes up, and LASER goes steady. When the OK lamp is on, switch the laser off. **Do not move the plate.**
- **Say:** `Run step C10` before switching on.
- **Claude runs:** `laserctl testgrid --material <colour> --grid-id C-SCALE --rows power_pct=35,40,45,50,55,60 --columns speed_mm_s=1000,1200,1400,1600,1800`, then `laserctl render <id> c-scale.png`
- **You should see:** Claude's picture shows 30 squares, five across and six deep, with their labels. About 20 seconds of marking. The same block on the plate.
- **Answer:**
  - A: done, OK lamp, plate untouched → C11.
  - B: stopped early, or a problem lamp → laser off. Claude reads `laserctl jobs`.
  - C: before you fired, the OK lamp blinked slowly with the job's lamp steady → laser off, wait 10 s, on.
- **If not:** Calm stop. Report the lamps.

### C11 · The red box against the real mark

- **Do:** Plate untouched. Wait until Claude has queued the same grid again and its lamp is on steady. Laser on. Slow blink: tap, then slide the pedal away with your foot. Do all of this inside the first minute after switching on: the station refuses any hold then. Look at the red box against the marked block from the side, standing, at arm's length. Before the minute is up: laser off. That ends the red box; no second tap is needed. Never hold in this step.
- **Say:** `Run step C11` before switching on, and `Cancel it` when the laser is off again.
- **Claude runs:** The C10 command again, word for word. On `Cancel it`: `laserctl cancel <id>`
- **You should see:** The box runs along the outer edge of everything marked, labels included. Claude's picture `c-scale.png` shows where the labels are. The gaps between squares are 1 mm: use them as your ruler.
- **Answer:** Send four gaps, box to mark, in mm: left, right, far, near. Plus means the box is outside the mark, minus inside.
  - A: within about a millimetre all round, as seen from the side → C12. The fine check is E2 to E4, measured with the laser off.
  - B: shifted (one side plus, the opposite side minus) → Claude sets the red dot's offset (`red_offset_mm`) and reads it back. It is checked again in E2b.
  - C: bigger, or smaller, on every side → Claude sets `red_scale` from the four gaps and reads it back.
  - D: the station refuses the same grid twice → tell Claude. This check then waits for E2b.
- **If not:** Calm stop. If anything fired, let it finish, then calm stop, and tell Claude: the station accepted a hold inside its first minute.

### C12 · Measure, and set the scale

- **Do:** Laser off. Tape and arrow on the far edge. Wipe damp, dry. Measure the block of squares, outer edge to outer edge: W left to right (five squares), D far to near (six squares).
- **Say:** `Run step C12` with the two numbers.
- **Claude runs:** Works out `scale_x` = 29.00 ÷ W and `scale_y` = 35.00 ÷ D. Writes both to `station.toml`, shows them, then `sudo systemctl restart laser-station`.
- **You should see:** W near 29.0 mm, D near 35.0 mm. Claude reads the two trims back.
- **Answer:**
  - A: W is 28.6 to 29.4 and D is 34.5 to 35.5 → trims set → C13 or Part D.
  - B: outside that → Part C stops. That is more than a trim.
  - C: an edge row is too faint to measure → say so. Do not guess a number.
- **If not:** The laser is off. Send a photo.

### C13 · Optional: our square beside EZCAD2's

- **Do:** Laser off. Put the A9 plate under the lens, with clean metal beside the A9 square. Then: wait until the job's lamp is on steady. Extraction on. Laser on. When the job's lamp starts to blink slowly, note the time. At 70 seconds after that: hands back, step back, head not over the plate. Tap. Look at the red box from the side for 2 to 50 seconds. Press and hold. At two seconds the ticking turns to fast beeping and the OK lamp blinks fast beside LASER: lift your foot, and keep it off. The laser starts as your foot comes up, and LASER goes steady. When the OK lamp is on: laser off.
- **Say:** `Run step C13` before switching on.
- **Claude runs:** In `station.toml`, sets the test material's frequency and line spacing to A9's, and its hatch angle to EZCAD2's angle from the A9 photo. Restarts the service. Then `laserctl testgrid --material <colour> --grid-id C-X --rows power_pct=<A9 power> --columns speed_mm_s=<A9 speed>` with the pen values from A9. Afterwards puts the three values back, restarts, and reads them back.
- **You should see:** One 5 mm square made with the A9 pen values. A9's square was 10 mm: compare the colour, not the size.
- **Answer:**
  - A: it looks like the A9 square → good.
  - B: clearly lighter or heavier → note it. Our numbers and EZCAD2's do not mean the same yet. Claude looks at speed and power before Part D.
- **If not:** Calm stop.

---

## Part D: material calibration (test grids)

Once Parts A through C have verified your controller, pedal, red preview, and scale, run parameter test grids on scrap pieces of each material you plan to engrave.

You can queue test grids either from the web UI's **Test Grid** tab (recommended — includes built-in starter templates for anodized aluminium, bare aluminium, brass, stainless steel, and titanium, with live dose readouts) or from the command line with `laserctl testgrid`.

### The screen while a job runs

| Screen | What it means | Operator action |
|---|---|---|
| `PREPARING` | The worker is compiling and verifying the job | Keep the laser off or wait |
| `LOAD <MATERIAL>` | The job is queued and waiting | Place the workpiece on the bed; switch the laser on (or if `auto_arm = true`, it arms automatically) |
| `WARMING UP` / `PEDAL LIVE · WARM-UP` | The laser source is warming up (`warmup_s`) | Check the red preview; do not hold until warm-up clears |
| `RED BOX ON` / `RED OUTLINE` | The red pointer is tracing the placement outline | Verify placement from the side at arm's length. Once warm-up finishes, press and hold the pedal |
| `HOLD` (`2`, then `1`) | The two-second hold is counting down | Keep your foot down |
| `LIFT` (full-screen lit) | Hold complete — lifting fires the laser | Lift your foot within 3 seconds (`release_window_s`) |
| `ENGRAVING` | Laser emitting | Watch from the side; any pedal press stops immediately |
| `DONE` | Job completed cleanly | Switch the laser off (or remove the part once safe) |
| `NOT ENGRAVED` / `HELD TOO LONG` | Gesture did not fire | Lift your foot, verify the red preview, and hold again |
| `PEDAL DEAD` | Pedal interlock will not arm | Switch the laser off, wait 10 s, switch back on |
| `STOPPED` | Aborted by pedal press | Inspect the workpiece; switch the laser off |
| `PROBLEM <N>` | Fault or safety check refused the job | Switch the laser off and inspect `laserctl status` / `laserctl jobs` |
| `WAIT` | Station cannot confirm lift state yet | Keep your foot still; to abort, switch the laser off first |

### Firing a job (with Mini PiTFT)

1. Place your scrap workpiece flat on the bed and focus the head so the two auxiliary focus dots meet cleanly on the top surface.
2. Queue the grid (from the **Test Grid** tab or `laserctl testgrid`).
3. Turn on fume extraction, put on 1064 nm goggles, and switch the laser on.
4. Keep hands clear and stand back at arm's length. Verify that the red preview sits comfortably inside the flat area of the scrap piece (`auto_preview = true` starts the red outline automatically as soon as the job arms; otherwise tap the pedal once).
5. Wait for warm-up to finish and the red outline to trace for at least 2 seconds, then press and hold the foot pedal until the screen switches from `HOLD` to `LIFT`.
6. Lift your foot cleanly within 3 seconds. The job engraves (`ENGRAVING`) and finishes (`DONE`).
7. Switch the laser off before removing or measuring the part.

### Calm stop on the screen

- While `PEDAL LIVE`, `RED BOX ON`, `RED OUTLINE`, or `HOLD 2` is shown: take your foot off; nothing fires.
- From `HOLD 1` through `LIFT` or `WAIT`: **do not lift** if you want to cancel — keep your foot down and switch the laser off first (or keep holding past the 3-second `release_window_s` until `HELD TOO LONG` appears, then lift).
- While `ENGRAVING` is shown: one short press of the pedal stops emission (`STOPPED`). If light persists after two seconds, hit the emergency stop and power switch.

### How to read a test grid on anodized aluminium

- **Too little energy:** faint mark or pale tint (pale gold on gold, tan/brown on black).
- **Right:** crisp, bright, matte-white frosted mark with sharp edges, uniform fill, and no visible hatch lines at reading distance; a fingernail does not catch.
- **Too much energy:** grey/silvery metallic sheen, rough texture, burred edges, pitting, or yellowish scorch halo.
- Look under overhead light, reflected light, and raking light, and photograph each grid with a label tape showing orientation before removing it.

### D1 · Focus on the scrap material

1. Laser off. Wipe the scrap workpiece damp, then dry, and lay it flat on the bed (if it is narrower than the field, keep the full piece supported so it cannot tilt).
2. Confirm no job is waiting (`laserctl jobs`). Put on goggles, switch the laser on, and raise or lower the head with Up/Down until the two focus dots merge into a single sharp dot on the workpiece surface. Never move the head closer than your lens focal distance minus 20 mm.
3. Switch the laser off and record the measured head height for this workpiece thickness.

### D2 · Run power × speed (and frequency) sweep grids

Queue a coarse grid covering a safe energy window for your material, for example from the web UI's **Test Grid** tab or via CLI:

```bash
laserctl testgrid \
  --material black \
  --grid-id G1 \
  --rows power_pct=20,40,60,80,100 \
  --columns frequency_khz=30,60 \
  --speed-mm-s 1200 \
  --cell-mm 4.0 \
  --gap-mm 1.0
```

Render the map before firing (`laserctl render <id> g1.png`) so you know which cell corresponds to which settings. Repeat across two or three speeds (e.g., 500, 1200, 3000 mm/s) on clean areas of your scrap piece. Every grid cell is checked against the station's dose and line-energy caps before queuing.

### D3 · Fine-tune line spacing

Once you identify the best power / speed / frequency cell, run a small line-spacing grid (for example `line_spacing_mm=0.025,0.03,0.04,0.05`) at those chosen settings:

```bash
laserctl testgrid \
  --material black \
  --grid-id G2 \
  --rows line_spacing_mm=0.025,0.03,0.04,0.05 \
  --columns frequency_khz=45 \
  --power-pct 55 \
  --speed-mm-s 1200
```

Closer spacing increases total areal dose; wider spacing reduces heat build-up and speeds up the job.

### D4 · Optional dark-mark / high-energy trial

For deep annealing or dark-mark trials that require higher areal dose than the standard 1.0 J/mm² cap (up to 7.0 J/mm² per pass with a crossed second pass), use `laserctl testgrid --dark-trial` (see `docs/contracts/jobs.md`, "The dark-mark trial"). Run with fume extraction on, let the workpiece cool between grids, and never fire two trials on the same spot.

### D5 · Confirm on a large fill and save your calibrated profile

1. Engrave a 20 × 20 mm filled square at your chosen settings to confirm there is no heat darkening across large fills and no visible seams between 1-second chunks.
2. Save the chosen power, speed, frequency, line spacing, and hatch angle into your material preset — either in the web UI's **Presets & Setup** tab (and mark it **Verified** once confirmed) or directly under `[materials.<name>]` in `station.toml` with `calibrated = true` and a `calibration_note` recording the date, lens, and head height.
3. If you edited `station.toml` directly, validate it with `load_station_config` and restart `laser-station` and `laser-web`.

---

## Part E: optional workpiece jig & first web job

If you engrave repeated blanks in a fixed fixture (or want the canvas coordinates to match a pinned bed corner), calibrate `[jig]` once. If you align parts freehand using the live red box + outline preview, you can skip E1–E3 and go straight to E4.

### E1 · Fix the jig and set focus

1. Laser off. Clamp or bolt your jig to the bed so a blank seats repeatably without play.
2. Insert a test blank, measure its dimensions with calipers, and check `[jig]` in `station.toml` (`face_width_mm`, `face_height_mm`, and the `engrave_*` window bounds).
3. With no job queued, focus the head on the blank's top face and record the height.

### E2 · Mark an alignment target and measure offsets

1. Queue a simple four-corner target SVG (for example four 3 mm squares inset 10 mm from each edge of your `[jig]` face) with `laserctl enqueue --svg align1.svg --material <calibrated> --label ALIGN-1`.
2. Fire the job after checking that the red outline sits safely inside the blank.
3. Laser off. With calipers, measure the distances from the blank's left and top edges to the outer edges of the four squares, plus the overall width and height between opposite squares.
4. Update `jig_center_mm`, `jig_rotation_deg`, and (if needed) `red_offset_mm` / `red_scale` in `station.toml`, validate, and restart `laser-station` and `laser-web`.

### E3 · Verify alignment

Queue a second alignment target inset 5 mm further inward (`ALIGN-2`), engrave it on a clean blank, and re-measure. All four corners should land within 0.3 mm of their target coordinates, and the red preview box should trace right along the outer edges of the marks.

### E4 · Run your first job from the web UI

1. Make sure `laser-web` is running (`sudo systemctl status laser-web`) and open `http://laser-pi.local` on your phone or laptop on the local network.
2. Sign in with the station password you configured during `deploy/install.sh`.
3. Choose a calibrated material, lay out a quick label or shape in the **Engrave** workspace, click **Preview engraving** to watch the simulated burn pass, and click **Queue for laser**.
4. Confirm the Mini PiTFT displays `LOAD <MATERIAL>` (or automatically transitions into `WARMING UP` → `RED OUTLINE` when `auto_arm = true` and `auto_preview = true` with the laser powered on).
5. Put on 1064 nm goggles, turn on extraction, inspect the red box + outline on the workpiece (adjust **Red preview** speed or mode live from the web UI if desired), then press and hold the foot pedal for 2 seconds and lift cleanly on `LIFT`.
6. Verify the finished mark matches the web preview and the web UI updates the job status to **Done**.

---

## Values to record

Keep a commissioning log of your machine's measured values (the corresponding `station.toml` key is after the arrow):

**Machine & optics**

- Source brand, model, and frequency range on the label; lens focal length marking (A1)
- Factory focal distance card value and measured head height on flat scrap (A1, A11)
- Emergency stop behaviour (A4)
- Red mirror pointer behaviour and focus dot count (A7)
- EZCAD2 10 mm reference square dimensions, X × Y (A11)

**From EZCAD2's configuration & USB capture**

- Field size (A6, B3) → `field_size_mm`
- Galvo X/Y assignment and negate flags (A6, B3) → `swap_xy`, `flip_x`, `flip_y`
- Correction file path, size, and SHA-256 (A2, A6, B3) → `cor_file`, `cor_sha256`
- Red-light output bit observed in capture (A12) → `red_light_bit`
- Open-MO delay (A6) → `open_mo_delay_ms`
- Default pen delays (Start TC, Laser Off TC, End TC, Polygon TC) (A6, A12) → `[controller]` delay keys
- Jump speed and jump delays (A6, B15) → `jump_speed_mm_s`, `jump_delay`
- Controller dialect (A12, B5) → `dialect`

**From the Pi**

- USB VID/PID and board serial, version, and idle status word (B4, B5) → `board_serial`
- Idle input word, pedal bit, and pressed level (B6, B7) → `idle_input_word`, `pedal_bit`, `pedal_pressed_level`
- Head Mark button input bit (cover or disconnect if shared with pedal) (B6)
- Red pointer behaviour, replay test, USB-pull test, and pedal-held-at-boot test (B9–B12)
- Red square size, F orientation, speed/jump timing, and stop run-on (B13–B16) → `speed_tick_ms`

**From real marks & calibration**

- First mark dimensions and orientation (C6)
- Pedal stop, USB-pull, and process-kill run-on measurements (C7–C9)
- Red box vs. mark alignment offsets (C11, E2) → `red_offset_mm`, `red_scale`
- Scale calibration block X × Y (C12) → `scale_x`, `scale_y`
- Calibrated material presets: power, speed, frequency, line spacing, hatch angle, head height, and date (D5)
- Optional jig dimensions, centre, and rotation (E1–E3)

---

## Ending a session

1. Part A: close EZCAD2, then stop and save the Wireshark capture.
2. Switch the laser power off. Only then remove your goggles.
3. Unplug the laser's mains cord.
4. From Part C onward: cancel any waiting jobs (`laserctl jobs`, `laserctl cancel <id>`) and check `laserctl status`.
5. Put the lens cap back on, wipe the work surface damp, and wash your hands.

**To resume a commissioning session:**

- Re-read "The rules that never relax".
- Confirm `laserctl jobs` is empty before powering the laser on.
- Verify the USB cable is connected to the expected host (Windows PC for Part A, Raspberry Pi for Parts B–E).
- Inside Part B: re-run B1, B2, B4, and B5, then continue from your last completed step. Always repeat B10 and B11 after any change to the foot pedal or its wiring.
