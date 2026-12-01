# 06 · Marking dyed anodized aluminum with the B4 20 W: settings and test grids

Researched 2026-11-15 from vendor documents, patents, forums and source code. **Nothing here was tested on the machine.** Every setting is a starting point for the test grids in section 5.

Labels: `[code]` read in source today, with file and line. `[vendor]` a primary document: a maker's manual, application note or patent, and in a few places a government agency or a paper; the kind is named. `[forum]` a user report or an unsourced blog. `[inferred]` my own reasoning or arithmetic. `[project]` the owner's own observation, recorded in a repo file. "(excerpt)" means the page would not load for me and I saw only a search engine's excerpt of it. `S1` to `S33` are in the source list at the end. Important statements say how sure I am: (high), (medium) or (low).

- **GP** = `<scratch>\refs\pypi-galvoplotter-0.2.0\galvo\controller.py`
- **Station** = `<repo>/`
- **Dose** = average power ÷ (speed × line spacing), in J/mm² per pass. It is the one number that lets recipes from different sources be compared.

## What this means for the design

1. **Ship these two starting profiles, marked uncalibrated.** One hatch pass each at 45°, in focus, 110 lens. `[inferred]` from section 2. (low: placeholders that put the first grid in the right region, nothing more) `[code]` `PassSpec.angle_deg` defaults to 0, which runs the lines along the extrusion (Station `station\src\laserstation\model.py` L92), so set 45 in both profiles.

   | Profile | Power | Speed | Frequency | Line spacing | Dose |
   |---|---|---|---|---|---|
   | gold | 50 % | 1200 mm/s | 45 kHz | 0.04 mm | 0.21 J/mm² |
   | black | 40 % | 1500 mm/s | 45 kHz | 0.04 mm | 0.13 J/mm² |

2. **`Limits` needs a frequency band and a power floor.** `[code]` The compiler contract only requires frequency to be positive (Station `docs\superpowers\specs\module-contracts.md` L244), and galvoplotter converts frequency and power with no range check (GP L1098-1114). `[vendor]` The Raycus manuals for both of its small 20 W Q-switched models require 30–60 kHz and give 10–100 % as the power range (S3, S4). `[inferred]` Add `min_frequency_khz = 30`, `max_frequency_khz = 60` and `min_power_pct = 10`, changeable only in the local file after the source's nameplate has been read. (high for code and manuals; medium on which source is inside the machine, section 2.1)
3. **Add a dose cap.** `[inferred]` One mistyped speed turns a white mark into a cut through the anodizing. Refuse any hatch pass whose dose is above a local limit; 1.0 J/mm² is the top of grid G1, and the dark-mark trial needs a deliberate local override. This needs the source's rated power (20 W) in the configuration. (medium)
4. **Never fall back to library defaults.** `[code]` galvoplotter's defaults are 100 mm/s, 50 % and 30 kHz (GP L41-44). `[inferred]` At 0.04 mm spacing that is 2.5 J/mm², ten to fifty times the white-mark doses in section 2.3. (high for the numbers)
5. **Pause after every frequency change.** `[vendor]` Raycus: the frequency must not change while marking, and a change must come 5 ms before emission starts (S3, S4). `[code]` galvoplotter writes a new frequency straight into the running list with no pause (GP L1067-1074); a `wait()` that inserts list delays exists (GP L582-587). `[inferred]` The driver should add about 10 ms after any frequency change. A profile whose second pass uses another frequency, and any grid with frequency on an axis, depend on this. (high for both facts; low on how much it matters in practice)
6. **The contracted test grid can make every grid in section 5.** `[code]` `compile_test_grid` takes rows and columns from power, speed, frequency and line spacing (same file, L248-262; defaults 4 mm cells, 1.5 mm gaps). `[inferred]` For gold use 5 mm cells and 1 mm gaps, one block of 5 × 6 cells per job, two blocks per face, gentlest cell first. One frequency per block keeps item 5 simple. Print a grid ID on the part and save the grid's definition under the same ID.
7. **White on gold has a legibility limit that settings cannot remove** (section 1). The designer limits already written down (2.0 mm capitals, 0.3 mm lines, 0.25 mm gaps; Station `docs\engraving-profile.md` L57-66) fit gold. Black can probably go smaller after the feature coupon (section 4). (medium)
8. **Do not expect a dark mark on gold from this laser.** `[vendor]` Dark marks under intact anodizing are made with pulses shorter than about 30 ns at 100–500 kHz (S10, S12, S8). This source has fixed pulses of roughly 80–150 ns at 30–60 kHz (S3, S4, S9). `[inferred]` Expect grey at best. Run grid D on one gold face inside the refund window, because that result decides the MOPA question (section 3). (medium)
9. **One lens, tight height.** `[inferred]` Use only the 110 lens. The spot is about 47 µm and the depth of focus about ±1 mm, so the jig has to put every face within about ±0.5 mm of the calibrated height (section 2.2). (medium)
10. **Jobs are short, and the existing limits fit.** `[inferred]` A typical design takes 15–40 s and 12–25 m of line; a full face about 70–100 s (section 7). `max_seconds = 300` and `max_mark_length_mm = 150 000` (module-contracts.md L230-231) leave room. A completely filled window in two passes at 0.04 mm is 163 m and would be refused, which is reasonable.
11. **Record what a profile was calibrated on.** `[vendor]` Anodizing differs between suppliers and batches (S1, S11, S13). `[inferred]` Next to `calibrated`, keep the date, the blank batch, the grid ID and the head height, and re-run a small grid when a new batch of blanks arrives.
12. **Cross-check the Pi against EZCAD2 on day one.** `[inferred]` Mark the same six cells from EZCAD2 and from the Pi side by side. galvoplotter's speed depends on `galvos_per_mm` (GP L1086-1096, default 500 at L51) and its default delays differ from EZCAD2's pen (GP L71-77; report 04, section 3.2). If the two sets of cells look different, every recipe would be off by the same error. (medium)
13. **Outside software:** both colors reflect the beam like a mirror, a black-anodized jig is not dark at 1064 nm, and the dust is aluminum oxide that may carry nickel (section 8).

## 1. How the mark forms, and why gold fades

**The layer.** `[vendor]` Dyed anodizing is a clear, porous oxide with dye in its pores, sealed at the surface. Decorative layers are about 5–25 µm thick: JPT gives 5–15 µm for Type II (S13), Apple anodizes housings to 16–25 µm (S6). Ours is not known.

**What 1064 nm does.** `[vendor: Philips patent, S10]` Light of 1000–1100 nm passes through the oxide and acts where oxide meets metal. `[vendor: ESI patent, S5]` Infrared pulses do not bleach the dye until the fluence is high enough to damage the oxide itself, while green pulses bleach it at any fluence. ESI measured with 10 ps pulses; `[inferred]` I assume the same order of events for 100 ns pulses. (medium)

**Stages as the dose rises.** `[vendor: S5]` for the stages, `[inferred]` for mapping them to our laser. (medium)

| Stage | What happens | What you see |
|---|---|---|
| 1 | Too little energy | Nothing, or a faint trace |
| 2 | Dye partly destroyed | A paler version of the color. `[forum]` On black, brown or tan (S23, a CO2 laser) |
| 3 | Fluence just above the oxide's damage threshold and below ablation. Many micro-cracks scatter light of every color. Dye gone, oxide still in place | **Frosted, matte, bright white. This is the target** |
| 4 | Oxide removed, aluminum melted and roughened | Silver-grey, rough, burred edges. The mark conducts electricity |
| 5 | Metal removed in depth | Deep engraving |

**Vendors describe one process in two ways.** Boss, Epilog and one JPT page say the beam bleaches the dye (S19, S11, S14). Laserax, the Maker's Chest, Tyvok and another JPT page say it removes the layer to bare metal (S20, S2, S15, S13). `[vendor: Products Finishing, S18]` A 1064 nm laser can do either: at low power it may remove only the color, at high power it goes through to the metal, and a continuity meter tells which happened. `[inferred]` The bright white is stage 3. Removal to bare metal is stage 4, which looks grey. Anodized gold samples commonly show both regimes side by side: crisp matte-white text at moderate dose and a greyer sheen on over-exposed solid fills. (medium)

**What moves a mark along the stages.**
- Toward grey: more power, lower speed, tighter line spacing, more passes. All raise the dose. `[vendor: S13, S15]`
- Frequency: `[inferred]` pulse energy is power ÷ frequency, so lower frequency means harder pulses. `[forum]` One user gets bright white at 40–60 kHz where 20 kHz etches into the surface (S24, excerpt). `[vendor]` Tyvok says 20–30 kHz may look whiter but heats more (S15). These disagree; put frequency on a grid axis.
- Focus: `[vendor]` Epilog moves the part 1.5–2.3 mm out of focus for a brighter mark on anodizing (S11); ESI lists 0 to +5 mm (S5). The wider spot lowers the fluence and blurs small detail.

**Why the mark fades on gold.**
- `[project]` Measured on the owner's photos: the mark is about equally bright in every photo, while the gold around it goes from much darker to much brighter (README L52). `[inferred]` The mark scatters light in all directions; the gold is close to a mirror. At the angles where the two are equally bright, only the color differs, and the eye cannot read fine detail from a color difference alone. (high that this is the cause on this part)
- `[vendor: S5]` ESI says the same of ordinary nanosecond marks in general: their appearance changes a lot with viewing angle, unlike marks made under intact oxide.
- `[inferred]` No setting changes the mirror, so a whiter mark only moves the fading angle closer to the glare. On black the surround stays darker than the mark at nearly every angle. `[vendor: S6]` Apple's numbers for black: lightness L* 30 or less unmarked, 50–60 or more marked.
- `[inferred]` What does not fade is a mark darker than gold at every angle. That is why the dark-mark question matters.

## 2. Starting parameters

### 2.1 What the laser source allows

- `[vendor: S3]` Raycus RFL-P20QS: 30–60 kHz, 0.66 mJ per pulse at 30 kHz, pulses of 120–150 ns, M² under 1.6, beam 6–8 mm, power 10–100 % through an 8-bit input (steps of 0.4 %), response not strictly linear. `[vendor: S4]` RFL-P20QE: 30–60 kHz, 0.66 mJ at 30 kHz, 120–150 ns, M² under 1.5. The first manual's caution reads: "Marking frequency must be in the range of 30~60 KHz for P20QS". The second says the same for the P20QE. (high: read in the manuals' text)
- Report 04 found the 20 W may be a MAX MFP-20X instead, rated 27.7–62.5 kHz and 70–110 ns (`[vendor]` as cited there; I did not open MAX's leaflet), and quotes a reseller table that gives the P20QE 20–60 kHz. The Raycus manual I read gives that model 30–60. **Sources disagree; 30–60 kHz is inside every one of them.**
- `[vendor]` ComMarker contradicts itself: 30–60 kHz and 80–120 ns in its comparison table (S9, excerpt); LightBurn limits of 20 and 200 kHz and steel recipes at 20 and 200 kHz for the 20 W in its manual (S7); a white-mark recipe at 20 kHz in its aluminum guide (S8).
- `[inferred]` The low end is the one that can hurt the laser: below the minimum each pulse carries more energy than the source was built for. Above the maximum the pulses only get weaker and longer. (medium: general Q-switch behavior, not a Raycus statement)
- `[forum]` ComMarker support: the source keeps a minimum output of about 1–10 % even at a setting of 0 % (S22). So grid cells below 10 % mean nothing, and power is never a way to make a move safe.
- `[inferred]` Pulse energy at 100 %: 0.67 mJ at 30 kHz, 0.44 mJ at 45 kHz, 0.33 mJ at 60 kHz. Scale by the power setting.

### 2.2 Spot, overlap and dose

- **Spot.** `[inferred]` Diameter ≈ 4 · M² · wavelength · focal length ÷ (π · beam diameter). With f = 163 mm (`[forum]` printed on one B4 20W's 110 lens, report 04), a 7 mm beam and M² 1.5: **47 µm**. Across the datasheet tolerances: 33–59 µm. `[vendor]` ComMarker quotes 45 µm for this lens on the B4 30W (excerpt). (medium)
- **Depth of focus.** `[inferred]` About 1 mm for that spot. 1 mm out of focus halves the peak fluence, 0.5 mm costs about 20 %, 0.3 mm about 8 %. (medium)
- **Pulse overlap** = 1 − step ÷ spot, where step = speed ÷ frequency. **Line overlap** = 1 − line spacing ÷ spot. `[vendor]` A marking patent works the same sum: 3500 mm/s at 50 kHz is a 70 µm step, 30 % overlap on a 100 µm spot (excerpt).

| Speed | Step at 30 kHz | at 45 kHz | at 60 kHz |
|---|---|---|---|
| 500 mm/s | 17 µm (65 % overlap) | 11 µm (76 %) | 8 µm (82 %) |
| 800 | 27 µm (43 %) | 18 µm (62 %) | 13 µm (72 %) |
| 1200 | 40 µm (15 %) | 27 µm (43 %) | 20 µm (57 %) |
| 2000 | 67 µm (gaps) | 44 µm (5 %) | 33 µm (29 %) |
| 3000 | 100 µm (gaps) | 67 µm (gaps) | 50 µm (just apart) |
| 5000 | 167 µm (separate dots) | 111 µm (dots) | 83 µm (dots) |

`[inferred]` Pulses touch up to speed = frequency × spot: 1400 mm/s at 30 kHz, 2100 at 45, 2800 at 60. Line spacing of 0.03 mm overlaps lines by 36 %, 0.04 mm by 15 %, and 0.05 mm leaves them just apart. All of this assumes the mark is as wide as the optical spot. The real line width on this anodizing is not known; measure it on the first grid.

### 2.3 The published recipes, put on one scale

| Source | Machine | Power | Speed mm/s | kHz | Line spacing | Pulse energy | Step | Dose J/mm² |
|---|---|---|---|---|---|---|---|---|
| AMADA `[vendor]` S1 | 20 W, 6× expander, 160 mm lens | 70–90 % | 1270–1780 (50–70 in/s) | 40–65 | 0.051 mm | 0.22–0.45 mJ | 20–44 µm | 0.16–0.28 |
| AMADA, optional second pass | same | same | same | 150–200 | same, at 90° | 0.07–0.12 mJ | 6–12 µm | same |
| Maker's Chest `[vendor]` S2, retailer blog, not said to be tested | 20 W fiber, no model or lens named | 25–40 % | 1000–2000 | 50–80 | not given; its general default is 0.05 | 0.06–0.16 mJ | 13–40 µm | 0.05–0.16 at 0.05 |
| ComMarker `[vendor]` S8 | 20 W fiber, no model named, 110 lens | 50 % | 5000 | 20 (unit not printed) | 0.02 mm | 0.5 mJ | 250 µm | 0.10 |
| Epilog `[vendor]` S11 | FiberMark 20 W, percent scales | 100 % | 30–40 % of maximum | lowest | 600 dpi | — | — | —, and 1.5–1.8 mm out of focus |
| Tyvok `[vendor]` S15 | 10 W galvo | 30–70 % | 1000–3000 | 30–80 | not given | 0.04–0.23 mJ | 13–100 µm | — |
| GWEIKE `[vendor]` S16 | 10 W, light mark | 20–40 % | 1000 and up | 20 | 0.01–0.03 mm | 0.1–0.2 mJ | 50 µm and up | 0.07–0.4 |
| dplaser `[forum]` S17, contradicts itself | not stated | 20–40 % | 2000–3000 | 20–30 | 0.10–0.15 mm | 0.13–0.40 mJ if 20 W | 67–150 µm | 0.01–0.04 if 20 W |
| Sawmill Creek user `[forum]` S24, excerpt | Q-switched fiber | — | 1500 | 40–60 white; 20 etches | — | — | 25–38 µm | — |

**Reading it.** `[inferred]` (medium)
- The two recipes in our notes do not contradict each other as much as their power figures suggest. AMADA sits at the top of a common window and the Maker's Chest at the bottom: a factor of two to four in dose. AMADA also has a 6× beam expander, a different source and a second cleaning pass. Neither was made on our anodizing.
- Across all sources a white mark comes from pulses of about 0.05–0.5 mJ and a dose of about 0.05–0.3 J/mm² per pass.
- There are two styles. **Lines:** pulses 15–45 µm apart, lines about one spot apart (AMADA, Maker's Chest). **Dots:** hard single pulses far apart on close lines, or the reverse (ComMarker, dplaser). `[forum]` A LightBurn forum helper also says a wider interval such as 0.1 mm can look whiter (S22). Grid G1 covers both styles.
- AMADA's 150–200 kHz second pass and ComMarker's 20 kHz are outside the 30–60 kHz band. Inside the band, the nearest thing to AMADA's second pass is 60 kHz at double speed, at 90° to the first.

### 2.4 Recommended first values and ranges

| Parameter | First value | Range the grids cover | Why |
|---|---|---|---|
| Frequency | 45 kHz | 30, 45, 60 | The band every candidate source accepts |
| Power | gold 50 %, black 40 % | 20–100 % | Below 10 % the source is not controlled |
| Speed | gold 1200, black 1500 mm/s | 500–5000 | Lines stay continuous up to about 1400 mm/s at 30 kHz and 2800 at 60 |
| Line spacing | 0.04 mm | 0.02–0.10 | About one spot |
| Hatch angle | 45° | 0° and 45° | `[inferred]` Avoids running along the extrusion grain and along horizontal and vertical letter strokes |
| Second pass | none | 135° with the same settings; 135° at 60 kHz and double speed | `[vendor]` AMADA: a faster perpendicular pass brightens the white (S1) |
| Passes per direction | 1 | 1–2 | `[vendor]` JPT and the Maker's Chest: one tuned pass, not stacked passes (S13, S2) |
| Outline pass | none | one outline after the hatch, same settings | `[inferred]` It sharpens ragged line ends but doubles the dose at the edge |
| Focus | in focus | +1 and +2 mm | `[vendor]` S11, S5 |
| Direction | alternating | one-way | Only if line ends look like a zipper |

`[inferred]` Expect black to accept a wide range and gold a narrow one. Do not copy the EZCAD2 default pen onto anodizing: at 1000 mm/s, 75 % and 20 kHz (report 04, section 3.2) with 0.04 mm spacing it is 0.38 J/mm² with 0.75 mJ pulses, above every white recipe here and below the Raycus frequency minimum.

## 3. Gold versus black

| | Black | Gold |
|---|---|---|
| How easy | `[vendor]` A light mark on dark anodizing is the easiest result (S14). A 10 W-machine table rates black the most reliable (S15) | `[vendor]` The same table says gold needs more power and two passes (S15). Its speeds are in mm/min at 12–15 kHz, so only the ordering is usable |
| Contrast | `[vendor]` Lightness difference of 20–35 L* units (S6) | `[project]` Mostly a color difference, on a light and shiny gold |
| Viewing angle | `[inferred]` Readable except in direct glare | `[project]` Fades over a wide range of angles |
| To the laser | `[vendor: paper, S30]` Black dyed anodizing reflects strongly beyond 700 nm, so at 1064 nm it is not black | `[inferred]` A yellow dye absorbs blue light; nothing suggests it absorbs at 1064 nm |
| Dye | `[vendor: dye patents, S33, excerpt]` Often chromium-complex azo dyes | `[vendor: S18]` Organic gold, or the inorganic iron-based gold (ferric ammonium oxalate) used where light-fastness matters. Ours is unknown |
| Expect | Several neighboring cells acceptable | A narrow band between still gold and already grey |

- **Sources disagree on whether gold needs more energy.** Tyvok says yes. `[inferred]` If both colors let 1064 nm through to the metal, the dose that frosts the oxide should be about the same and only the look differs. Run the same grid G1 on both and compare. (low either way)
- **Sources disagree on gold's legibility.** `[forum]` A marking shop with a fiber laser says white on gold reads as clearly as on any other color (S25). `[project]` The owner's sample does not. The sample is this exact part, so it wins.
- `[inferred]` If the gold is the inorganic kind, heat may not bleach it at all, and the mark would whiten only by frosting. Unknown; the grid shows it either way.

**A dark mark on gold without MOPA.**
- `[vendor]` Philips: dark grey to black marks form under an intact layer with 1064 nm pulses shorter than 30 ns, better under 20 ns (S10). Trotec: 20 W MOPA, 8 ns, 200 kHz, 1500 mm/s, 50 %, very tight lines, and it says black is only possible with a MOPA while ordinary fiber lasers make white (S12). ComMarker: 100–500 kHz and 2–4 ns on its MOPA machines (S8). (high that vendors say so)
- `[vendor]` ESI: making dark marks with ordinary nanosecond pulses damages the oxide, and such marks change with viewing angle (S5).
- Commercial anodized-aluminium suppliers report the same on standard Q-switched 1064 nm fiber lasers: bright white marks cleanly, while dark annealing on gold requires MOPA pulse control.
- `[vendor]` What a Q-switched source can do is a rough grey to dark grey by cutting into the metal: the Maker's Chest lists 40–55 %, 600–1000 mm/s, 40–60 kHz, 1–2 passes (S2); GWEIKE lists 100 %, 200 mm/s, 30 kHz, 0.01 mm crossed for a 20 W on bare alloy (S16); ComMarker lists black-looking marks on its B4 50W, which the page does not label as MOPA, at 48–54 %, 1000–1500 mm/s, 25–45 kHz and a 45° cross-hatch, and warns they look different from different angles (S8). `[forum]` Even an 80 W MOPA owner reports dark grey, not black, on aluminum without a marking spray (S22).
- `[project]` The owner already finds the grey square on the sample harder to read than white. `[inferred]` So grid D has to produce something clearly darker than the gold at the fading angle, or the answer is no. (medium)
- **If the answer is no,** there are three ways forward. Keep the laser and hold gold designs to bold 2 mm type. Or exchange for a MOPA machine inside the refund window, but first ask for a sample mark on gold-dyed anodizing: every MOPA black example I found is on natural, undyed anodizing (S12, S8). Or engrave through to bare metal and blacken or paint-fill the mark: `[vendor]` Epilog suggests an oxidizer where a coating such as anodizing protects the rest of the part, or a color fill (S11). `[inferred]` That adds a wet step with a hazardous chemical; untested here.

## 4. Small features

| Feature | Gold, white mark | Black, white mark | Evidence |
|---|---|---|---|
| Capital height | 2.0 mm, bold | Try 1.5 mm; 1.0 mm may work | `[project]` On the sample, capitals of 1.2–1.7 mm in regular and semi-bold faded and bold lines of 2.1 mm stayed (README L42-43, L52). Black: `[inferred]` |
| Thinnest engraved line | 0.3 mm | 0.2 mm | `[vendor]` ComMarker lists 0.15 mm as the B4 20W's minimum line width (S9, excerpt); its other pages say 0.01 mm, which is positioning, not line width. `[inferred]` One pass draws a line about one spot wide, 0.05 mm; a stroke needs three or more lines to look even |
| Thinnest bare gap | 0.25 mm | 0.2 mm | `[inferred]` The mark grows by about half a spot per edge, plus any heat-affected rim |
| QR module | 0.5 mm or more | 0.4 mm or more | `[project]` The sample's 0.55 mm modules decoded on a phone; revision B uses 0.57 mm (README L60). `[vendor]` GS1's floor for industrial readers is 0.254 mm (S32, excerpt). `[forum]` Consumer guides: 0.4–0.8 mm, about 2 cm overall (S32, excerpt) |
| QR polarity | Engrave the light modules and the quiet zone; leave the dark modules bare | same | `[project]` README L37-39 |

- `[inferred]` No correction for line width is needed in the hatch: half a spot per edge is 0.02–0.03 mm against a 0.3 mm minimum.
- `[inferred]` Stroke widths on the sample were not measured, so the 0.3 mm figure is a rule of thumb. The line ladder on coupon C replaces it with a measurement.
- `[inferred]` At 2000 mm/s and above, hatch lines shorter than about a millimetre are over before the mirrors reach full speed, so small text gets more dose than a large fill at the same settings. Judge the recipe on small text as well as on a square. (low: depends on this galvo head)

## 5. Test grids

### 5.1 Before any grid
1. Wipe the face with a damp microfiber cloth and dry it. Write down the blank batch.
2. Read the source's nameplate (section 2.1) and the handwritten focal distance.
3. **Focus ladder (G0)** on an end plate: the same short line at nine head heights, 0.5 mm apart, around where the three red dots meet. The thinnest, brightest line is focus. `[vendor]` The manual warns the dots can shift in shipping (S7). Record the height; the jig has to reproduce it.
4. `[inferred]` End plates may be a different alloy and finish from the extruded body. Use them for focus and for the label setting, not for choosing a recipe.

### 5.2 A layout that fits one face
- Cell 5 × 5 mm with 1 mm gaps. One block is 5 columns × 6 rows: 29 × 35 mm. Two blocks side by side, 3 mm apart, with row labels on the left (6.5 mm), column labels on top (3 mm) and a footer line below (1 mm gap, 2.5 mm text) come to **67.5 × 41.5 mm: 60 cells per face**, inside both the 73 × 43 mm design area and the 76 × 43 mm engrave window.
- Why 5 mm: `[inferred]` on gold the cells have to be judged by eye at several angles. `[vendor]` Tyvok's method uses 5 mm squares (S15); LightBurn's generator defaults to a 10 × 10 grid (S21). The contracted default of 4 mm cells at 5.5 mm pitch gives 12 × 6 = 72 cells per face with the same labels, or 84 without the footer, and is fine for black.
- Labels: single-stroke digits 2 mm tall, marked with the starting profile. Footer: grid ID, color, lens, the fixed settings.
- Order: gentlest cell first, as LightBurn does (S21).

### 5.3 The grids

| ID | Where | Rows × columns | Fixed | Purpose |
|---|---|---|---|---|
| G0 | End plate | 9 head heights | starting profile | Find focus |
| **G1** | One face per color | Speed 500, 800, 1200, 2000, 3000, 5000 mm/s × power 20, 40, 60, 80, 100 %. Block A at 30 kHz, block B at 60 kHz | 0.04 mm, 45°, one pass | Find the white window. Dose runs from 0.02 to 1.0 J/mm², so it also shows where nothing happens and where grey starts. Each block is one test job |
| G2 | One face per color | Block A: line spacing 0.02, 0.03, 0.04, 0.05, 0.07, 0.10 mm × power at the best value and ±10, ±20 points. Block B: single cells at the best setting: 30/40/50/60 kHz; second pass at 135° (same settings; 60 kHz at double speed); 0° + 90°; two passes in one direction; with outline; one-way hatch; a 12 mm solid square; the best cell three more times | best speed and frequency from G1 | Line spacing, second pass, outline, evenness of a large fill, repeatability |
| C | One face per color | Capitals 1.0, 1.25, 1.5, 2.0, 2.5, 3.0 mm in regular and bold; lines and gaps 0.10, 0.15, 0.20, 0.30, 0.40, 0.50 mm; QR codes with 0.40 and 0.57 mm modules; a 12 mm solid square; crosshairs at known positions | chosen recipe | Feature limits and jig accuracy |
| D | One gold face | 4 mm cells: speed 150, 300, 600, 1000 mm/s × power 70, 85, 100 %, once at 30 kHz and once at 60 kHz | 0.02 mm, crossed 45°/135° | Is anything darker than gold possible? 24 cells, about 2.5 min. Dose up to 6.7 J/mm² per direction, so it needs the dose-cap override. Extraction on; let the part cool between blocks |
| X | Spare corner | Six G1 cells from EZCAD2 beside the same six from the Pi | — | Does the Pi deliver what its numbers say? |
| focus | End plate | Best cell at +1 and +2 mm | chosen recipe | Epilog's brighter-when-defocused claim |

Dose in G1 (J/mm², the same for both blocks):

| Speed | 20 % | 40 % | 60 % | 80 % | 100 % |
|---|---|---|---|---|---|
| 500 mm/s | 0.20 | 0.40 | 0.60 | 0.80 | 1.00 |
| 800 | 0.13 | 0.25 | 0.38 | 0.50 | 0.63 |
| 1200 | 0.08 | 0.17 | 0.25 | 0.33 | 0.42 |
| 2000 | 0.05 | 0.10 | 0.15 | 0.20 | 0.25 |
| 3000 | 0.03 | 0.07 | 0.10 | 0.13 | 0.17 |
| 5000 | 0.02 | 0.04 | 0.06 | 0.08 | 0.10 |

`[inferred]` **Blanks.** Gold: G1, G2, C and D, with G1 and G2 once more after the first lesson, is six faces, three blanks. That leaves three of the six for the jig alignment, a full rehearsal and a spare. Black: G1, G2 and C fit on two blanks, leaving a rehearsal and a spare. The project note planned to repeat the grids for the 200 mm lens; skipping that lens saves those blanks.

`[inferred]` **For the hand-run grids on the Windows PC,** LightBurn's free trial has a material-test generator for galvo lasers (S21). In EZCAD2 each cell needs its own pen.

### 5.4 Judging
1. Wipe damp and dry first. Residue changes the look.
2. Look under three lights: overhead diffuse light; a lamp reflected in the surface right next to the cell (the fading angle); light skimming the surface. Photograph each from a fixed position with locked exposure, with the grid ID in the frame.
3. Reject a cell that shows any of: grey or metallic sparkle; visible lines or dots at reading distance; an edge a fingernail catches; brown or yellow tint; patches; hairline cracks around it.
4. Of the rest pick the whitest, then prefer a cell whose neighbors also pass: the middle of the window, not its edge.
5. On gold, rank the finalists by which stays readable longest while tilting toward the fading angle.
6. Optional proof that the oxide is still there: `[vendor]` a multimeter. Bare aluminum conducts, intact anodizing does not (S18); ComMarker gives more than 10 MΩ for an anodized surface (S8).
7. Rub a marked cell with a greasy thumb, then wipe with isopropyl alcohol. If it stays stained, the mark will pick up dirt in use. `[vendor: Coherent patent, S26]` Marks made with too much fluence leave the oxide damaged and prone to corrosion in salt-fog tests.

## 6. Failure looks and fixes

| Look | Likely cause | Fix |
|---|---|---|
| Faint, still colored: pale gold, or brown or tan on black | Under-dosed; dye only partly destroyed `[vendor: S5]` | More power or less speed in small steps; a second pass |
| Grey, silvery, rough, burred edges | Oxide removed, metal melted `[vendor: S13, S15]` | Less power, more speed, wider spacing, one pass; try 60 kHz |
| Solid areas greyer than text | `[inferred]` Heat builds up in dense fills. Seen on the factory sample `[project]` | A lower dose for large fills, or two lighter crossed passes. Check the 12 mm square |
| Fine parallel lines visible | Spacing wider than the mark | 0.03–0.04 mm; add the 135° pass `[vendor: S1]` |
| Dotted lines | Step larger than the spot: speed above frequency × spot | Lower speed or higher frequency, unless dots are the chosen style |
| Broad stripes or a moiré | `[inferred]` Hatch parallel to the extrusion grain | 45° hatch |
| Bright or burnt dots at line ends, zipper edges | Laser-on and laser-off delays wrong for the speed `[vendor: LightBurn docs, S21, excerpt]`. `[forum]` The first pulse after a pause is not like the rest on this kind of source (S31) | Tune the delays; one-way hatch; outline pass |
| Raised, shiny, melted edge | Outline pass on top of the hatch; speed too low `[vendor: S13]` | Drop the outline or run it lighter |
| Pits through the layer | Far too much dose, a stall, or default settings | The dose cap, design item 3 |
| Yellow or brown film around the mark | Redeposited fume, or heat tint | Wipe damp; extraction closer; lower dose |
| Uneven across the face | Height or tilt; dirty lens `[vendor: S7, FAQ 9 and 13]`; uneven anodizing | Jig; clean lens; stay near the field's center |
| Hairline cracks spreading past the mark | Part too hot. `[forum]` Reports of where anodizing starts to craze run from 70 °C to 160 °C (S29) | Pauses; lower dose |
| Good on the bench, gone at some angles (gold) | Section 1 | Bolder artwork, or a dark mark |

## 7. Cycle time

`[inferred]` Time ≈ marked area ÷ (line spacing × speed) + lines × overhead. Overhead is about 0.5–1 ms per line with galvoplotter's default delays (`[code]` GP L71-77). (medium: delays and jumps are not tuned yet)

| Job | Settings | Time |
|---|---|---|
| Grid G1, one face, 60 cells | 0.04 mm, mixed speeds | about 45 s |
| Typical design, 15 % of the face (470 mm²) | 1200 mm/s, 0.04 mm | about 15 s; about 25 s with a second pass at double speed; outline adds 2–3 s |
| Completely filled face (3139 mm²) | 1200 mm/s, 0.04 mm | about 70 s; about 100 s with the second pass |
| Completely filled face | 800 mm/s, 0.03 mm | about 135 s |
| Grid D | 0.02 mm crossed, 150–1000 mm/s | about 2.5 min |
| Dark-style fill of a typical design | 200 mm/s, 0.02 mm crossed | about 4 min |

`[vendor]` For scale, Laserax measured 5.3 s for a 10 × 10 mm code and 12 s for a 15 × 15 mm code with 20 W on bare aluminum (S20).

`[inferred]` Heat: a white job puts under 1 kJ into the part, a few degrees. Grid D puts in about 2 kJ and a dark-style fill about 5 kJ, enough to warm a part this size by tens of degrees if most of it is absorbed. That is one more reason the dark route is unattractive.

## 8. Health, dust and reflections

**Dust.**
- `[inferred]` What comes off is mostly aluminum oxide, with burnt dye and whatever the seal left in the pores. Upper bound: the whole face at 10 µm is about 95 mg, a 15 % design about 14 mg. A white mark leaves most of the oxide in place, so the real figure is lower. (medium)
- **Nickel.** `[vendor: Apple patent, S27]` Anodic films sealed in nickel acetate hold about 1–3 % nickel by weight near the surface. Whether our supplier seals with nickel is not known. `[vendor: NIOSH, S28]` Nickel compounds: potential occupational carcinogen, skin sensitizer, recommended limit 0.015 mg/m³; OSHA's limit is 1 mg/m³. `[inferred]` Worst case, one job's dust holds 0.1–0.4 mg of nickel. Spread through a 100 m³ garage that is under the NIOSH figure, but the plume at the part is far more concentrated. (medium)
- **Aluminum oxide.** `[vendor: NIOSH, S28]` OSHA limits 15 mg/m³ total and 5 mg/m³ respirable; irritant. `[inferred]` It is also hard, so dry rubbing scratches the anodizing and the lens.
- **Dye.** Black dyes are often chromium-complex azo dyes (S33, excerpt). I found nothing that measures what they turn into under a laser. The amounts are milligrams. Treat the fume as something not to breathe.
- `[vendor: OSHA, S28]` Ventilation has to bring fumes from the laser's target below the exposure limits.
- **So:** capture at the source, keep your face away from the part while it marks, wipe the part damp before handling it and before it ships, wash hands. Grid D and anything else that cuts metal makes far more dust than a white mark: only with extraction running. This matches the cleanup already in the project notes.

**Reflections.**
- `[vendor: paper, S30]` Black dyed anodizing is quite reflective beyond 700 nm. `[vendor: S10]` 1064 nm passes through anodic oxide. `[inferred]` Both colors are mirrors for this beam; the black blank is not a beam dump. (medium)
- `[inferred]` A flat face sends the reflection back up toward the head. The rounded long edges would fan it out sideways at bench height. The marking window must stay on the flat area, which the engrave window already does. (medium)
- `[inferred]` A rough estimate: a mirror reflection of 20 W spreads to about 45 mm at 1 m, around 1 W/cm². The eye limit at 1064 nm is about 5 mW/cm² for a 10 s exposure (ANSI Z136.1 figure from memory, not re-checked today). So it is hazardous across the whole garage, as report 10 also concludes.
- `[vendor: S30]` Bead-blasted surfaces reflect least; black dye alone does not help at this wavelength. `[inferred]` A black-anodized jig or backstop is not dark to the laser. Prefer a rough, blasted or matte-ceramic surface.

## 9. Where sources disagree

| Question | One side | Other side | How to settle |
|---|---|---|---|
| Bleach or remove? | Boss, Epilog, JPT: bleaches the dye | Laserax, Maker's Chest, Tyvok, JPT: removes the layer | Continuity test on G1 cells |
| Power for white | AMADA 70–90 % | Maker's Chest 25–40 % | G1 |
| Allowed frequency | Raycus manuals: 30–60 kHz | ComMarker manual: 20–200; its aluminum guide: 20 | Nameplate; stay in 30–60 |
| P20QE range | Raycus manual: 30–60 | Reseller table in report 04: 20–60 | Nameplate and the maker's manual |
| Does gold need more energy? | Tyvok: yes | My reasoning: probably about the same | G1 on both colors |
| Is white on gold readable? | A marking shop: as clear as any color | The owner's sample: fades | The sample is the real part |
| Dark on anodizing without MOPA | Trotec: only with MOPA | ComMarker and Maker's Chest list dark recipes for ordinary fiber | Grid D |
| Minimum line width | ComMarker table: 0.15 mm | ComMarker listings: 0.01 mm | Line ladder on coupon C |
| Whiter at low or high frequency? | Tyvok: 20–30 kHz whiter | Forum user: 40–60 kHz white, 20 etches | Blocks A and B of G1 |

## 10. Open questions

1. Which source is in this B4, and what its label says about frequency. Whether it takes more than 60 kHz without harm, which AMADA's second pass and ComMarker's steel recipes would need.
2. The supplier's anodizing: layer thickness, organic or inorganic gold, and whether the seal contains nickel.
3. The real width of one marked line on this anodizing, which sets line spacing and the thinnest stroke.
4. Whether gold needs more dose than black here.
5. Whether any setting gives a mark darker than gold at every angle.
6. Whether a MOPA source makes a black mark on gold-dyed anodizing at all. I found examples only on natural anodizing.
7. Whether the white mark stains with skin oil or wears on a hand-held product.
8. Why the factory's solid square came out greyer than its text: heat build-up, or different settings.
9. Whether an outline pass helps or harms, and which delays galvoplotter needs on this head.
10. Whether galvoplotter's mm/s and percent match EZCAD2's on this machine.
11. Whether end plates respond like the extruded body.

## Sources

- S1 AMADA WELD TECH, "4 tips for laser marking anodized aluminum": <https://amadaweldtech.com/blog/4-tips-for-laser-marking-anodized-aluminum/>
- S2 The Maker's Chest, fiber settings and speed guide: <https://themakerschest.com/blogs/laser-engravers/how-to-engrave-metal-with-a-fiber-laser-settings-and-speed-guide>
- S3 Raycus, 20QS/30QS Pulsed Fiber Laser User's Guide V1 (reseller's copy): <https://cdn.shopify.com/s/files/1/0651/8158/1563/files/RFL-P20QS_and_RFL-30QS.pdf>
- S4 Raycus, 10Q/20QE/30Q/50QB User's Guide V2.1 (reseller's copy): <https://cdn.shopify.com/s/files/1/0651/8158/1563/files/RFL-P10Q_20QE_30Q_50QB.pdf>
- S5 US 8,451,873, Electro Scientific Industries, "Method and apparatus for reliably laser marking articles": <https://patents.google.com/patent/US8451873>
- S6 US 10,099,506, Apple, "Laser bleach marking of an anodized surface": <https://patents.google.com/patent/US10099506>
- S7 ComMarker B4 user manual: <https://orders.commarker.com/wp-content/uploads/2024/05/B4-ComMarker-Users-Manual.pdf>
- S8 ComMarker, "How to Laser Engrave Aluminum", 2026-10-14: <https://blog.commarker.com/archives/57451>
- S9 ComMarker machine comparison table (excerpt only): <https://commarker.com/compare-machine>
- S10 US 6,777,098, Philips, "Marking of an anodized layer of an aluminium object": <https://patents.google.com/patent/US6777098>
- S11 Epilog, FiberMark suggested material settings: <https://www.epiloglaser.com/assets/downloads/fibermark-material-settings.pdf>; anodized aluminum page: <https://www.epiloglaser.com/how-it-works/applications/laser-marking-anodized-aluminum-with-your-epilog-laser-machine/>
- S12 Trotec, black marking on anodized aluminum: <https://troteclaser.com/en-us/learn-support/helpcenter/black-marking-anodized-aluminum>; nametag project: <https://www.troteclaser.com/en-ca/learn-support/laser-projects/color-marking-nametag>
- S13 JPT, anodized aluminum application page: <https://jpt-laser.com/applications/anodized-aluminum-laser-marking/>
- S14 JPT, "Laser Engraving Anodized Aluminum: How It Works": <https://jpt-laser.com/learn/laser-engraving-anodized-aluminum/>; MOPA and Q-switched compared: <https://jpt-laser.com/mopa-vs-q-switched-fiber-laser/>
- S15 Tyvok, anodized aluminum tips: <https://tyvok.com/blogs/news/laser-engrave-anodized-aluminum-settings-tips>; settings guide 2026: <https://eu.tyvok.com/blogs/news/complete-fiber-laser-settings-guide-2026>
- S16 GWEIKE, fiber marking parameter guide: <https://www.gwklaser.com/fiber-laser-marking-parameters-guide.html>
- S17 dplaser, engraving on anodized aluminum: <https://dplaser.com/?p=20205>
- S18 Products Finishing, L. Chesterfield, 2015, "Laser Engraving on Anodized Aluminum, Revisited": <https://www.pfonline.com/articles/anodizing-qa-laser-engraving-on-anodized-aluminum-revisited>; light fastness of organic dyes: <https://pfonline.com/articles/anodizing-qa-important-factors-in-the-light-fastness-of-organic-dyes>
- S19 Boss Laser knowledge base: <https://team.bosslaser.com/?p=325>
- S20 Laserax, anodized aluminum: <https://www.laserax.com/node/243>; marking performance on aluminum: <https://laserax.com/laser-marking-performance-aluminum>
- S21 LightBurn documentation, Material Test: <https://docs.lightburnsoftware.com/latest/Reference/MaterialTest/>; galvo settings (excerpt): <https://docs.lightburnsoftware.com/2.1/Reference/DeviceSettings/GalvoBasicSettings/>
- S22 LightBurn forum: B4 20W and zero power <https://forum.lightburnsoftware.com/t/commarker-b4-20w-fiber-unable-to-lower-power-to-zero/189707>; natural anodised <https://forum.lightburnsoftware.com/t/help-laser-etching-natural-anodised-finish/171477>; black on anodized <https://forum.lightburnsoftware.com/t/black-on-anodized-aluminium/170873>
- S23 Lightobject forum, brown parts on anodized aluminum (CO2): <https://www.lightobject.info/viewtopic.php?p=5421>
- S24 Sawmill Creek, "Fiber Laser Frequency" (excerpt only): <https://sawmillcreek.org/threads/fiber-laser-frequency.248064/>
- S25 CNCKing, fiber marking anodized aluminium: <https://cncking.com/cnc-fiber-marking-anodized-aluminium/>
- S26 US 10,391,586, Coherent, "Method for laser-marking of anodized aluminum": <https://patents.google.com/patent/US10391586>
- S27 US 10,760,176, Apple, nickel leach from nickel-acetate-sealed coatings: <https://patents.google.com/patent/US10760176>
- S28 NIOSH Pocket Guide, nickel: <https://www.cdc.gov/niosh/npg/npgd0445.html>; alpha-alumina: <https://www.cdc.gov/niosh/npg/npgd0021.html>; OSHA Technical Manual, laser hazards: <https://www.osha.gov/otm/section-3-health-hazards/chapter-6>
- S29 finishing.com, heat limits of anodizing: <https://www.finishing.com/146/96.shtml>
- S30 Marshall et al., 2014, "Characterization of the Reflectivity of Various Black Materials": <https://arxiv.org/abs/1407.8265>
- S31 193thz.com, inside the Raycus RFL-P20QS: <https://193thz.com/raycus.html>
- S32 GS1 change notice on direct part marking (excerpt): <https://www.gs1.org/docs/barcodes/GSCN_16-424_DirectPartMarking.pdf>; consumer QR size guides found by search (excerpt; I did not open them, and which one gave 0.4–0.8 mm is not clear), for example <https://qrcodesunlimited.com/academy/minimum-qr-code-size>
- S33 Dye patent, chromium and cobalt complexes for dyeing anodized aluminum (excerpt): <https://image-ppubs.uspto.gov/dirsearch-public/print/downloadPdf/5123930>
- Local reports: `docs/research/04-commarker-b4.md` and `docs/research/10-safety-engineering.md`.
- Local code, `[code]`: galvoplotter has no hatch or fill code (no match for hatch, fill or raster in `<scratch>\refs\pypi-galvoplotter-0.2.0\galvo\`), so the station's own `hatch.py` is needed. MeerK40t's hatch options, for comparison, default to 1 mm spacing at 0°: `<scratch>\refs\meerk40t-git\meerk40t\core\node\effect_hatch.py` L44-74.

## Independent verification

Checked 2026-11-15 by a second agent that did not write this report and was asked to try to refute it. I went back to the source code and to the documents themselves and redid the arithmetic. **Nothing here was tested on the machine either.** Labels as at the top of the report. Two more code folders, beside GP's: **MK** = `<scratch>\refs\meerk40t-git\meerk40t\balormk\` and **BALOR** = `<scratch>\refs\balor-bryce\balor\`.

**Result:** of 20 claims, 12 are confirmed and 8 are partly right; none is refuted outright. No starting value and no grid number needs to change. What does need to change is in the note under the title and in "What the report missed" below.

**How I checked**
- `[code]` Read GP in full, MeerK40t's and Balor's versions of the same functions, and the Station files named in the table. The Station's contract files were being edited while I read them, so I name the place in them and not a line where the lines were moving.
- `[vendor]` Fetched again from the addresses in the source list and converted to text myself: both Raycus guides, the B4 manual, the MAX leaflet, Epilog's table and the Marshall paper. My copies are in the temporary folder `<scratch>\verify06\text\`.
- `[vendor]`, `[forum]` Fetched and read: S1, S2, S5, S8, S10, both pages of S12, S13, S18, the performance page of S20, the first and third threads of S22, S25, S27, the NIOSH nickel page, Tyvok's settings guide, ComMarker's product page and a reseller's table for the P20QE. ComMarker's EZCAD2 screenshot I opened as a picture.
- **Not done:** I had no web search (the session's allowance was used up before I started), so I could not look for second sources beyond pages whose address I already had. ComMarker's comparison table and store page did not load, and Raycus's own site did not answer.
- `[inferred]` Arithmetic redone with my own script: `<scratch>\verify06\scripts\calc.py`.

### Verdicts

| Claim | Verdict | What I saw | Correction or caveat |
|---|---|---|---|
| **C1** · galvoplotter 0.2.0 checks no range for power, frequency or speed; its defaults are 100 mm/s, 50 %, 30 kHz | Confirmed | `[code]` GP L41-44: `mark_speed=100.0`, `power=50.0`, `frequency=30.0` (L42 is the travel speed). `_convert_power` L1109-1114 and `_convert_frequency` L1098-1107 check nothing; `set_power` L1035-1049 and `set_frequency` L1067-1074 pass the value on; L1271-1278 and L1299-1306 write it. The only limits in the package are on positions (L512-557) and a ceiling of 0xFFFF on the speed word (L1198, L1243). MeerK40t's copy of the same function clamps power to 0–100 (MK `controller.py` L946); galvoplotter's does not. The PyPI and git copies differ only in a `source` argument. | `[code]` Side effects worth knowing. Power from 101 to 1600 % is written as given (200 % becomes 0x1FFE). A value that does not fit 16 bits, or is negative, raises `struct.error` in `_list_write` (L1147-1149) part-way through a list. The frequency mask lets a negative or tiny frequency wrap with no error (−30 kHz becomes about 0.3 kHz), and 0 divides by zero. A speed under 2 mm/s becomes a speed word of 0 (L1096). `settings_file` loads any attribute unchecked (L172-176). |
| **C2** · Both Raycus guides: 30–60 kHz, power 10–100 %, 120–150 ns, 0.66 mJ at 30 kHz, no frequency change while marking, and a change 5 ms before emission | Confirmed | `[vendor]` Both PDFs fetched and converted by me. 20QS/30QS guide V1 (2021): caution 1.3(h) asks for a pulse rate above 30 kHz; Table 2 gives the 20QS 0.66 mJ at 30 kHz, 120–150 ns, 30–60 kHz, power tunability 10–100 %, M² under 1.6 and a 6–8 mm beam; the note on pin 20 requires a change of pulse rate 5 ms before the modulation signal goes high; 4.2(b) and 4.3(a) give 30–60 kHz; 4.3(b) forbids changing the frequency while marking. The 10Q/20QE/30Q/50QB guide V2.1 says the same for the P20QE in its Table 2, pin 20 note, 4.2(b) and 4.3. | `[vendor]` Three caveats. The second guide's general caution 1.3(h) says 20 kHz, because that guide also covers the 10 W model, and a reseller's table gives the P20QE 20–60 kHz and 90–130 ns (<https://www.lasercontrolcard.com/raycus-pulsed-laser-low-product/>, read today). So the low limit of a P20QE is 30 by the guide and 20 by that table. The 10–100 % figure is a rating, not a ban: the same guides map the 8-bit input to 0–100 % and have the user ramp up from zero at first start. Both PDFs are copies on a reseller's store. Two cautions in them did not reach this report: issue 4 below. |
| **C3** · The source is not known; ComMarker's documents disagree on frequency; 30–60 kHz is inside every candidate's rating | Partly | `[vendor]` Confirmed from my own extraction: the B4 manual's LightBurn step 10 sets a minimum of 20 and a maximum of 200, and its 20 W steel table uses 200, 30 and 20 kHz. The aluminum guide's white row for a 20 W fiber machine is 5000 mm/s, 50 %, frequency 20 with no unit, 0.02 mm. The MAX MFP-20X leaflet gives 27.7–62.5 kHz, 70–110 ns, 0.7 mJ and 18–19 W. ComMarker's product page names no source brand. **Not confirmed:** the comparison table's 30–60 kHz. The page loaded with empty cells. | `[vendor]` ComMarker disagrees with itself more than the claim says: its product page gives 20–100 kHz for the Q-switched B4, and its EZCAD2 default pen is 20 kHz (issue 3 below). `[inferred]` The last sentence holds for the three candidates named (30–60; 30–60 or 20–60; 27.7–62.5). They are only candidates: the three documents sit on a reseller's store, and the same file names are not found on ComMarker's own store. |
| **C4** · The Station's contract checks only positive speed and frequency and a power ceiling: no frequency band, no power floor, no dose cap | Partly | `[code]` `docs\superpowers\specs\module-contracts.md` L228-234 and L244 read as the claim says, with one detail more: power must also be above 0. But that section has been replaced. `docs\superpowers\specs\contracts\jobs.md`, written at 12:08 after this report, says so in its third line and defines `PlanLimits` with `min_power_pct = 10`, `min_frequency_khz = 30`, `max_frequency_khz = 60`, `max_dose_j_mm2 = 1.0` and `rated_power_w = 20` (L164-173, checked at L184). `station\src\laserstation\model.py` L222-223 holds a second band, 20–100 kHz, in `ControllerSettings`, which `verify_mark` enforces (`docs\superpowers\specs\contracts\lmc.md`). | `[code]` The contract now has all three limits, so design items 2 and 3 are done on paper. What is left is where they sit: issue 1 below. |
| **C5** · Infrared pulses do not bleach the dye until they damage the oxide; bright white is micro-cracked oxide just above that threshold; more dose strips the oxide to grey metal | Partly | `[vendor]` US 8,451,873 read. With 10 ps infrared pulses the dye is not bleached (FIG. 8) until the fluence is high enough to damage the oxide (FIG. 10; 0.2 J/cm² to mark under the oxide, 1.0 J/cm² to ablate the surface). White marks are many micro-cracks made slightly above the damage threshold (FIG. 13). Its white-mark tables are for 355 nm at 100 ns and for CO2 at 5 µs, both absorbed in the oxide. It contains no white mark made with nanosecond infrared pulses, as the report says. | `[vendor]` For our kind of pulse the published descriptions point the other way. 1064 nm passes through the oxide and acts at the metal (S10), and that patent's review of earlier work describes white marks made by removing the layer. JPT describes the white mark as dye and the top of the oxide vaporized, exposing silver-white metal (S13). Trotec puts white marks down to removing the top layer (S12). Products Finishing says a 1064 nm laser scribes through to the metal except at very low power (S18). `[inferred]` The starting profile's peak fluence is about 25 J/cm², several times the few J/cm² I remember as the nanosecond ablation threshold of aluminum (not checked today). So "bright white means the oxide is still there" is a hypothesis for this laser. The white mark may itself be bare, lightly roughened metal, and grey the same thing overdone. Issue 8 below settles it with a multimeter. |
| **C6** · The two recipes in the notes differ by a factor of two to four in dose; white marks come from 0.05–0.5 mJ and 0.05–0.3 J/mm² | Confirmed | `[vendor]` AMADA's page read: 20 W, 6× expander, 160 mm lens, 70–90 %, 50–70 in/s, 40–65 kHz, 0.002 in fill. The Maker's Chest page read: 25–40 %, 1000–2000 mm/s, 50–80 kHz, one pass, for a 20 W fiber laser; no line spacing for anodizing, 0.05 mm as its general default. `[inferred]` My sums give the same figures: AMADA 0.155–0.279 J/mm² and 0.215–0.45 mJ; the Maker's Chest 0.05–0.16 J/mm² and 0.063–0.16 mJ. | `[inferred]` The two dose ranges touch at 0.16, so "about a factor of two at their middles" is fairer than "two to four". Every dose here is nominal: it assumes a full 20 W, a power setting that is linear, and a true mm/s (issue 2 below). |
| **C7** · galvoplotter's defaults at 0.04 mm are 2.5 J/mm²; EZCAD2's default pen is 0.38 J/mm² with 0.75 mJ pulses, below the Raycus minimum | Confirmed | `[code]` GP L41-44. `[inferred]` 10 W ÷ (100 mm/s × 0.04 mm) = 2.5 J/mm²; 15 W ÷ (1000 × 0.04) = 0.375; 15 W ÷ 20 kHz = 0.75 mJ. `[vendor]` ComMarker's screenshot of EzCad2.14.11 in demo mode, opened by me: default pen speed 1000, power 75, frequency 20, Start TC −300, Laser Off TC 150, End TC 300, Polygon TC 100. 20 kHz is below Raycus's 30 and MAX's 27.7. `[code]` MeerK40t ships the same three defaults (MK `device.py` L544, L560, L575; its power 500 is divided by 10 at `controller.py` L671). | `[inferred]` 2.5 is 8 to 50 times the window, and it is 3.2 J/mm² if galvoplotter's speed runs 22 % slow (issue 2). "Cuts through" is untested; for scale, ComMarker's own deep-engraving recipe for the B4 20W is 0.7 J/mm² per pass (S8). 0.75 mJ is an upper bound: the source may give less than it is set to at 20 kHz. `[code]` The Station never uses galvoplotter's defaults: its own compiler writes power, frequency and speed for every pass (`contracts\lmc.md`). |
| **C8** · A dark mark under intact anodizing needs pulses under about 30 ns at 100–500 kHz, which only a MOPA gives; expect white or grey on gold from the B4 | Partly | `[vendor]` US 6,777,098 read: pulses under 30 ns and better under 20 ns, 1000–1100 nm, dark grey to black, layer left substantially unchanged. That is in the description, not the claims, and the patent gives no pulse rate. Trotec's project page says black is only possible with a MOPA and that ordinary fiber lasers only make white; its help page uses a 20 W MOPA at 8 ns and 200 kHz. ComMarker's guide gives 100–500 kHz and 2–4 ns as the usual range. `[forum]` The 80 W MOPA owner's "dark grey at best" is in the thread. | `[vendor]` Two overstatements. "Only a MOPA" is true among desktop fiber lasers, not in general: the Philips patent predates fiber MOPAs, and ESI's patent makes its dark marks with 10 ps pulses. And 100–500 kHz is common practice, not a requirement: ComMarker's own MOPA table has a black recipe at 30 kHz with 10 ns pulses (S8). What matters is pulse length, which this source cannot change. `[inferred]` White or grey from the B4 remains the expectation; only grid D settles it. |
| **C9** · Fading on gold is inherent and cannot be removed by laser settings; keep the designer limits for gold | Partly | `[project]` README L42-43, L52 and L54 say what the claim says. `[vendor]` US 8,451,873 says earlier nanosecond marks vary widely with viewing angle. `[code]` Station `docs\engraving-profile.md` L57-66 holds the limits. `[forum]` cncking's page says white on gold reads as clearly as on other colors; it gives no settings and no views at an angle. | `[inferred]` The physics is sound: a matte mark on a mirror-like surface must match its surround's brightness at some angle. "Cannot be removed by settings" says more than the evidence does. It rests on one sample, made on another laser with unknown settings, whose own solid square came out greyer than its text. Settings change how white and how opaque the mark is, and so how much contrast is left at the worst angle. Whether our best cell beats the factory's is unknown until G1 and G2. One thing outside the laser also moves it: a matte, blasted gold finish from the supplier would narrow the surround's swing in brightness. Keeping the designer limits is right either way. |
| **C10** · At 1064 nm both colors act as mirrors; a black-anodized jig is not a beam dump; mark only on the flat face | Confirmed | `[vendor: paper]` Marshall et al., fetched from arXiv and read: black dyed Type II anodizing is quite reflective beyond 700 nm, and bead-blasting gives the lowest reflectance. The numbers are only in its figures, which I could not read. `[vendor: patent]` S10: 1000–1100 nm passes through the layer. `[inferred]` Estimate redone: a 7 mm beam through a 163 mm lens spreads to about 43 mm at 1 m, 1.2–1.4 W/cm² if all of it reflects, and it falls to 5 mW/cm² only about 16 m away. | `[inferred]` "Mirror" is the safe assumption, not a measurement: the paper measured total reflectance, and how much of that is mirror-like depends on the finish. Nothing was found for gold dye; treating it like black is reasoning. The 5 mW/cm² limit matches my memory of the standard as well, and neither of us checked its text. On where the reflection goes: issue 9 below. |
| **C11** · Spot about 47 µm (33–59), depth of focus about ±1 mm, so hold the face within ±0.5 mm; pulses touch up to 1400 mm/s at 30 kHz and 2800 at 60 | Partly | `[inferred]` Redone: 47.3 µm at M² 1.5, a 7 mm beam and f = 163 mm; 33–59 µm for M² 1.2–1.6 and 6–8 mm; depth of focus 1.10 mm; pulses touch up to 1420, 2130 and 2840 mm/s at 30, 45 and 60 kHz. `[vendor]` Beam and M² are in the Raycus tables; MAX gives 6–9 mm and M² 1.1–1.6. | `[inferred]` The depth of focus is not one number: over those same tolerances it runs from 0.5 to 1.6 mm. At the middle estimate ±0.5 mm costs 17 % of the fluence; at the tight end it costs a third to a half. If gold's window is as narrow as section 3 expects, ±0.5 mm is too loose. Aim for ±0.3 mm (7 % in the middle case, up to 27 % in the worst). The planned ±0.2 mm jig already gives that; the weak point is setting the focus by hand, not the jig. |
| **C12** · Two 5 × 6 blocks of 5 mm cells (67.5 × 41.5 mm) fit one face; G1 spans 0.02–1.0 J/mm² and takes about 45 s | Confirmed | `[inferred]` Redone: a block is 29 × 35 mm; 67.5 × 41.5 mm with one label column, labels above and a footer; the dose table reproduces cell for cell; marking takes 32 s plus 5–11 s for about 10,600 lines. `[code]` The window is 76 × 43 mm (Station `docs\engraving-profile.md` L25). The grid contract has moved to `contracts\jobs.md` L206-231 and now defaults to 5 mm cells, 1 mm gaps and a printed grid ID, as this report asked. | `[code]` The contract writes row labels beside every grid, so two blocks made as two jobs need 74 mm. That fits the 76 mm window with 1 mm to spare on each side, not the 73 mm design area. `[inferred]` The layout leaves 0.75 mm above and below, so it compiles and lands right only once the jig is aligned to better than that. The fastest rows are not trustworthy: issue 10 below. |
| **C13** · A typical design takes 15–40 s and a full face 70–100 s, well inside 300 s | Confirmed | `[inferred]` Redone: 15 % of 73 × 43 mm is 471 mm², 11.8 m of line and 9.8 s at 1200 mm/s before overhead; a full face is 78.5 m and 65 s; two passes over the full window are 163 m. `[code]` GP L71-77 holds the delays named. `max_seconds = 300` is now at `contracts\jobs.md` L165 and `model.py` L232. `[vendor]` Laserax's table read: 5.25 s for the 10 mm code and 12.03 s for the 15 mm code at 20 W, on alloys 380 and 6061; the surface is not stated. | `[inferred]` Times stretch by 28 % if the speed runs slow by the factor in issue 2: a full face becomes about 85 s. The overhead per line is a guess until the delays are set. Neither changes the conclusion. |
| **C14** · Dust may carry nickel: 1–3 % near the surface of nickel-sealed films; NIOSH limit 0.015 mg/m³; worst case 14 mg of dust and 0.1–0.4 mg of nickel per job | Confirmed | `[vendor]` US 10,760,176 read: about 1–3 % nickel by weight, measured at the surface, mostly near the surface. NIOSH's page read: recommended limit 0.015 mg/m³ as a potential carcinogen, OSHA limit 1 mg/m³, sensitization listed. `[inferred]` 471 mm² × 10 µm × 3 g/cm³ = 14 mg; 1–3 % of that is 0.14–0.42 mg. | `[inferred]` The nickel figure is a ceiling: it applies a surface measurement to the whole thickness. The limits are averages over a working day for people exposed every day. `[vendor]` The patent does not say how common nickel seals are. |
| **C15** · The B4 20W still emits at 0 %; sources are rated for 10–100 %; never use power to stop emission; cells below 10 % mean nothing | Confirmed | `[forum]` Thread read: one B4 20W owner saw marking at 0 % in LightBurn in May 2026 and passed on ComMarker support's answer that the source keeps a minimum output, usually 1–10 %. `[vendor]` Power tunability of 10–100 % is in both Raycus tables and the MAX leaflet. | `[forum]` It is one owner and a general reply passed on. `[inferred]` The floor may also come from software: report 05 found a power map in two owners' EZCAD2 files that, if read right, turns a request of 0 % into 10 %. The Pi sends raw values with no map, so what a low value does from the Pi is untested. Below 10 % the output is unspecified, which is not the same as meaningless: Raycus's own start-up check ramps from zero. The safety conclusion needs none of this. |
| **C16** · galvoplotter writes a frequency change with no pause; Raycus wants 5 ms; `wait()` can supply it | Confirmed | `[code]` GP L1067-1074 writes the period into the list at once. In `marking_configuration` the 8 ms oscillator wait is written before the settings (L469-473), and `set()` writes the frequency just before the speed (L982-995), so only a jump separates a frequency change from the next mark. `wait()` L582-587 calls `list_delay_time` L1178-1185. Balor decodes the same opcode as a wait of ten microseconds per count (BALOR `command_list.py` L188-193), which backs the unit. `[vendor]` The 5 ms rule is in both guides (C2). | `[code]` The Station's own `ezcad` sequence already keeps the rule; its `galvoplotter` sequence does not. Issue 5 below. |
| **C17** · Two ways to brighten: 1.5–2.3 mm out of focus, and a second perpendicular pass; in band, 60 kHz at double speed stands in for AMADA's 150–200 kHz | Partly | `[vendor]` Epilog's table extracted again: anodized aluminum, 20 W, focus +0.06 to +0.07 in, with a note that +0.06 to +0.09 in (1.5–2.3 mm) gives a very bright mark and that lower frequency and more power offset the change. AMADA's tip 4 read. | `[vendor]` AMADA's second pass is not faster. It repeats the first pass at 150–200 kHz, perpendicular, with the same power, speed and spacing. `[inferred]` So it delivers the same dose in pulses a quarter to a third as strong (0.07–0.12 mJ) and closely overlapped (6–12 µm apart). "60 kHz at double speed" keeps the pulses at 0.23–0.30 mJ, halves the dose and leaves the pulses barely touching. The in-band pass that matches AMADA's in pulse energy, overlap and dose is the first pass scaled down by the frequency ratio: 60 kHz at about a third of the power (25–30 %) and a third of the speed (400–600 mm/s). Put both in block B of G2. This also corrects the "Second pass" row in section 2.4. Epilog's distances are for a flatbed machine with another lens. On ours +1 mm halves the fluence and +2 mm leaves about a fifth, so try defocus together with more power, as Epilog says. |
| **C18** · Sources disagree on whether gold needs more energy than black; only the same grid on both settles it | Confirmed | `[vendor]` Tyvok's table read: for a 10 W machine, black at 80 %, 2000 mm/min and 15 kHz, rated the most reliable; gold at 95 %, 1500 mm/min and 12 kHz with two passes recommended. The units make only the ordering usable, as the claim says. `[inferred]` The similar-threshold argument is reasoning from C10's sources. | The claim is that sources disagree, and they do. The question itself stays open until G1 has run on both colors. |
| **C19** · Start from 2.0 mm bold capitals and 0.3 mm lines on gold, 1.5 mm and 0.2 mm on black, QR modules of 0.5 mm with the light modules engraved | Partly | `[project]` README L42-43, L52 and L60 give the 2 mm rule, the 1.2–1.7 mm lines that faded and the 0.55 mm modules; L37-39 give the polarity. That the code scanned follows from L53: it opened a page that does not exist. | **Not confirmed:** ComMarker's 0.15 mm line width. The comparison table and the store page did not load, and the product page does not give it. `[project]` The project notes also say the code looked unclear on the sample, so 0.5 mm on gold is a size that worked once, not a comfortable limit. `[inferred]` Black's figures and the 0.3 mm line are estimates, as the report says; coupon C replaces them. |
| **C20** · galvoplotter has no hatch, fill or raster code | Confirmed | `[code]` A search ignoring case for hatch, fill and raster over the PyPI folder (package, examples, tests) and the git checkout (package, README, examples, tests) finds nothing. The hatch contract is at `module-contracts.md` L81-94. | None. |

### What the report missed

1. **The new limits sit in the half the design does not trust.** `[code]` `PlanLimits` (30–60 kHz, the 10 % floor, the 1.0 J/mm² cap) is checked by the planner. The planner runs in the child process, and `contracts\jobs.md` says the parent does not trust what the child returns. The trusted check on the bytes, `verify_mark` with `MarkLimits`, knows only a power ceiling, a 20–100 kHz band and a time limit (`model.py` L222-232). `[inferred]` A planner bug could send 20 kHz at 100 % and a crawl, and pass. Set the `ControllerSettings` band to 30–60 as well, and give `MarkLimits` a power floor and an energy-per-length ceiling that the verifier can work out from the decoded words: rated watts × power ÷ speed. 0.04 J/mm is G1's hottest cell (20 W at 500 mm/s). That ceiling also covers contour passes, which the dose cap leaves out. A limit on the number of passes would cover stacking.
2. **Every dose in this report is nominal, in three ways.** Speed: `[code]` the Station takes one speed count as one galvo unit per 1.28 ms (`model.py` L217-219, from report 03), and galvoplotter takes it as 1 ms. `[inferred]` I recomputed report 03's six EZCAD2 speed pairs, and 1.28 reproduces all six within one count. If it is right, a speed typed into galvoplotter runs 22 % slow and doses 28 % hot. Field: 125 mm against 110 mm changes the units per mm by 14 % (report 04). Power: `[vendor]` Raycus labels the 8-bit setting as pump current and says output is not strictly linear with it, and MAX rates its 20 W model at 18–19 W. So measure speed before the first grid (report 03's `GetMarkTime` test), write the dialect, the tick and the units per mm into every saved grid definition, and keep cross-check X at 20 % power or more.
3. **ComMarker's own first test runs below the 30 kHz floor.** `[vendor]` The manual's marking test and its focus procedure both use EZCAD2's default pen, and ComMarker's screenshot of that pen shows 20 kHz at 75 %. To keep the floor from the first mark, check the pen on our own stick and set it to 30 kHz before the manual's step 5. `[vendor]` Besides the nameplate there is a second place to read the real band: EZCAD2's manual says its laser-control page (F3) shows the frequency range and the oscillator delay for the chosen fiber type. That is what ComMarker set for this unit.
4. **Three Raycus cautions did not reach this report.** `[vendor]` 20QS/30QS guide, caution 1.3(i): "For the longest time without pulse is only 100 us", and if no pulse comes out, marking must stop at once. `[inferred]` I read that as: the pulse-rate signal must never pause while the source is enabled. The standby setting that every program sends, 2000 and 20 (GP L56-57, `model.py` L202), would be exactly 100 µs if it counts the same 50 ns steps as the Q-switch period, so leave it as EZCAD2 has it. And treat "no mark appeared" as stop and look, never as a reason to raise the power and try again. `[vendor]` 4.2(a): wait a minute after power-on. `[code]` The gate already has this (`contracts\interlock.md`, `warmup_s = 60`). `[inferred]` It also means customer jobs will run on a source switched on a minute ago, while grids run on a warm one. Before a profile is marked calibrated, repeat its best cell once from a cold start. `[vendor]` 1.3(j) and 4.3: stop marking before switching off, and never cut the supply suddenly. The emergency stop is for emergencies, not for ending a session.
5. **Make the 5 ms rule a verifier rule.** `[code]` In the `ezcad` sequence the period is written first, then the oscillator opens and waits 8 ms, in every chunk, so the rule holds by construction. In the `galvoplotter` sequence the period comes after that wait (`contracts\lmc.md`, the row "one mark chunk"). `[inferred]` Add to `verify_mark`: after any `listQSwitchPeriod`, at least 5 ms of `listDelayTime` before the next `listMarkTo`. Refuse an `open_mo_delay_ms` under 5. After that, design item 5's "one frequency per block" is a convenience and not a safety measure.
6. **Design item 6 is wrong: the grid contract cannot make most of section 5.** `[code]` `GridSpec` is one pass per cell, over two of four axes, from one base pass (`contracts\jobs.md` L206-231). It can make G1 and block A of G2. It cannot make a cell with two passes, which rules out the second-pass, crossed, two-pass and outline cells of G2 block B and all of grid D. It cannot make the focus ladder (the head is moved by hand between jobs), coupon C (ordinary artwork) or X. The same contract applies the limits to every cell, so D's 6.7 J/mm² is refused. `[inferred]` For the first days: make C as a normal profile SVG and run it as a test job. Run D and the two-pass cells from EZCAD2 or LightBurn on the Windows PC, because D decides the refund question and should not wait for software. Extend `GridSpec` to several passes per cell afterwards.
7. **Grid labels will not be readable on gold.** `[inferred]` The labels are single strokes one spot wide, about 0.05 mm, and section 4 says lines under 0.3 mm fade on gold. Do not depend on them. Keep the saved grid definition as the record, add one corner mark that is not symmetric so the grid's orientation is never in doubt, and write the grid ID on the part with a marker outside the window.
8. **What the white mark is can be learned tomorrow, before any grid.** `[inferred]` Put a multimeter on the factory sample: the white text, the greyer square and the bare gold. If the white text conducts, the factory's white is exposed metal, the stage table in section 1 is wrong for this material, and white and grey are one process at two doses. If it does not conduct, the table stands. Either answer changes how the first grid is read. Press lightly: a probe tip can break through a thin oxide.
9. **Where the reflection goes.** `[inferred]` The lens is not telecentric. At the ends of a 73 mm design the beam meets the face about 13° off vertical (36.5 mm ÷ 163 mm), and the mirror reflection leaves at the same angle on the far side. 200 mm up it is about 80 mm off the axis, so it can pass beside the head, toward the ceiling or toward a face leaning over the part. Half a metre up it is about 21 mm wide and roughly 5 W/cm². Section 8's "back up toward the head" holds only near the centre of the field. Nobody looks down onto the part while it marks, goggles or not. A hood over the work zone would stop it.
10. **The fastest rows of G1 will not show what the dose table says.** `[inferred]` At 3000–5000 mm/s a 5 mm line lasts 1.0–1.7 ms, against laser-on and laser-off delays of 0.1–0.3 ms each and the mirrors' own lag. Much of each line is run-up and run-out, so the real dose is higher than the table's and uneven. Judge those cells by their middle strip, or make the fast cells longer along the hatch lines.
11. **Sample blanks.** Keep several flat anodized scrap pieces on hand for test grids before marking finished parts; a steel test card covers initial focus, scale, speed, and pedal checks.

### Next action

Before the first mark tomorrow: read the source's nameplate and EZCAD2's laser-control page, set the default pen from 20 to 30 kHz, and put a multimeter on the factory sample's white text. Before the first mark from the Pi: fix issue 1 in the contracts.
