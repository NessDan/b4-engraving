# Contract: `laserstation.ui`

> Written 2026-11-15 by Claude, after the design review. This replaces the `laserstation.ui` section of `../module-contracts.md`. What the owner sees in the garage: lamps, a buzzer, a screen later, and a printed card. The conventions at the top of `../module-contracts.md` apply.

> **Amended 2026-11-16 to match the code as built**, after the builder, a lamp-logic verifier, the fixer and a confirmation. Where the code chose differently, this file says what it does, with the reason in one sentence. Two choices wait for the owner and are marked **the owner to confirm**. Promises nobody built are kept and marked **Not as built**.

> **Amended 2026-11-17 for the owner's decision of 2026-11-16: the laser fires on the release after a completed two-second hold.** A new situation, "Hold done: lift your foot" (`RELEASING`), on the lamps, the buzzer, both screens and the card. Drawn and tested on the Windows PC; **nobody has seen or heard it on the real panel, or through goggles. the owner to confirm the new signals.**

> **Amended again 2026-11-18, after an independent review of commit ee4369d:** the screen drew the supervisor's status, which a pass waiting on the journal could hold at HOLDING for 2.97 s while the gate was RELEASING. The gesture's pages now come from the laser loop's own snapshot (`stationd.screen_page`, "The gesture's pages come from the gate"), with a WAIT page when the screen cannot say what a lift would do; a dead or dark screen arms nothing (`station-addendum.md` section 3); `laserctl rehearse` runs only while systemd says the service is stopped, and the panel drives its backlight again every second. Tested on the Windows PC only.

> **Amended 2026-11-18 (late), after a review of commit 1289113 (its finding M1):** a screen whose feeder thread stalled or kept failing during a hold left HOLD lit for up to 15 s while the hold completed and a lift fired (the review's probe engraved under a frozen HOLD). Now the laser starts on a lift only if the screen confirms that LIFT was on the glass for this hold when the foot came up ("The lift fires only under LIFT", below: the laser loop asks, and refuses the start otherwise); a hold that begins while the screen is not working is answered "no" (`station-addendum.md` section 3); while the pedal is live the feeder sends its page again at least every 0.25 s and the Mini PiTFT goes dark after 1 s without one; and a step of the feeder that raises shows the fault frame. Tested on the Windows PC only.

> **Amended 2026-11-18 for the owner's decision of 2026-11-18: no lamps and no buzzer; the Mini PiTFT and its two buttons are the station's only indicators.** The small screen's "now" page was redrawn so each situation is one or two big words on a layout of its own (`Look`), told apart in grey and at a glance, since goggles tint colours; the hold no longer flashes but counts down and fills a row of cells; the lift lights the whole screen; the backlight never dims while the pedal is live, the hold runs or the laser fires; the fault page no longer sends him to the lamps; and `laserctl rehearse` shows every page Part C meets, with the laser off. Drawn and tested on the Windows PC only; **nobody has seen the pages on the real panel or through goggles** (commissioning step C0 is that look). The lamp table, `frame_for` and the indicators below stay as built: the configured indicator (on the Pi the onboard green lamp) still follows them, and the station still arms nothing while it is unhealthy; no lamp or buzzer is wired.

**May import:** `model`, `errors`, `PIL`, `gpiozero` (inside the GPIO classes only, imported lazily); since 2026-11-16 also `numpy` (inside `rgb565`) and `spidev` (inside `St7789Display`, from Debian's `python3-spidev`), both imported lazily.

## Principles

The owner uses this a few times a year, alone, in laser goggles that tint what he sees. So:

- **Meaning is carried by position, a printed label and rhythm. Color is a bonus.** Every signal must be readable on a one-color lamp.
- **Dark never means "fine".** A live station blinks its OK lamp. No light at all means the Pi is off or the service has died.
- **Few signals.** Each lamp is off, on, blinking slowly, or blinking fast. Nothing else.
- **A state that asks him to act blinks.** A frozen lamp left by a crash must not look like an instruction.
- **Problems are a short fixed list**, each with one sentence, one count of flashes and one cure. Only one of them needs the PC.

## The lamps

Four small lamps behind a printed label strip, one GPIO pin each, plus an optional buzzer:

| Lamp | Label | Color (a bonus) |
|---|---|---|
| `gold` | GOLD | amber |
| `black` | BLACK | white |
| `laser` | LASER | red |
| `ok` | OK | green |

"The job's lamp" below is `gold` or `black`, from the material profile's `lamp`.

| Situation (`StationStatus`) | Job's lamp | LASER | OK | Buzzer |
|---|---|---|---|---|
| Starting | off | off | fast blink | |
| Nothing to do (LASER_OFF or NOT_ARMED, no job) | off | off | one short flash every 4 s | |
| A job is waiting, laser off (LASER_OFF with a job) | **on** | off | flash every 4 s | |
| Laser on, pedal dead, a job is waiting (NOT_ARMED with a job, no outcome) | on | off | slow blink: "switch the laser off and on" | |
| Armed: the pedal is live (ARMED) | slow blink | off | off | one short beep on entering |
| Red dot tracing (PREVIEW) | fast blink | off | off | |
| Hold in progress (HOLDING); nothing fires yet | on | **fast blink** | off | ticking |
| As built 2026-11-17: hold done, lift your foot to engrave (RELEASING) | on | fast blink | **fast blink** | fast beeping ("lift") |
| Engraving (MARKING) | on | **on** | off | |
| Finished well (NOT_ARMED, outcome DONE) | off | off | **on** (as built: **slow blink**) | two beeps |
| Stopped with the pedal (NOT_ARMED, outcome STOPPED) | off | slow blink | on | one long beep |
| A problem (`status.problem` set) | off | N flashes, a pause, repeat | off | one long beep on entering |
| As built: a problem while armed or red dot (ARMED or PREVIEW, `status.problem` set) | its slow or fast blink, unchanged | N flashes, a pause, repeat | off | one long beep |
| Backend not reached for 10 minutes (any calm state) | as above | as above | two flashes every 4 s instead of one | |

While `warming_up` is true in ARMED or PREVIEW, nothing changes on the lamps: the preview works, and a hold that comes too early is simply not accepted (the gate reports why).

As built:
- **Finished well blinks OK slowly** (LAMP-6). This file contradicted itself: the table said steady, and the principles say a state that asks him to act blinks. Slow OK then always means "go to the laser switch", and a frozen steady OK matches no row. **the owner to confirm.**
- **A live pedal or a firing laser beats a problem** (ARMED, PREVIEW, HOLDING, RELEASING, MARKING). If the problem row won, the lamps would say "pedal dead" while the pedal is live, or replace the steady LASER lamp while the beam is on. In ARMED and PREVIEW the problem's count flashes on LASER beside the job lamp's rhythm (`LampRow.live_problem_count`); in HOLDING, RELEASING and MARKING the lamps are unchanged and the problem shows on the screen only. Otherwise a problem beats the mode. **the owner to confirm.**
- **"Hold done: lift your foot" (RELEASING, added 2026-11-17)** is told from holding and from engraving by position and rhythm, not colour: OK, dark in both, blinks fast beside LASER; LASER blinks where engraving holds it on; and the buzzer beeps fast (`"lift"`: 120 ms on, 80 ms off, five times a second, repeating while it stays) where the hold ticks twice a second. **the owner to confirm.**
- **Not as built (v2-D2, second part):** the laser thread does not drive the LASER lamp from the gate's state. The supervisor shows the hold before it answers the journal, but if one of its passes blocks for 2 to 3 s, the words can still say "Keep holding" or "Lift your foot" while the laser already engraves; the LASER lamp is already blinking then, so nothing is marked under a dark lamp.
- With no `status.problem` set, FAULT mode shows as `STATION_ERROR` (6), NOT_COMMISSIONED mode as `NOT_COMMISSIONED` (5) and an INTERRUPTED outcome as `JOB_INTERRUPTED` (3), so none of them can look like all is well.
- If the job's blank cannot be told (unknown material, a lamp other than gold or black, no job in a live mode), both job lamps show the row's rhythm; the card calls it "GOLD + BLACK".

**Not as built:** the "Backend not reached for 10 minutes" row is never used. The station has no channel from the fetcher, so `backend_ok` and `backend_silent` are never set.

### Problems

| `Problem` | Flashes | One sentence | What he does | What clears it |
|---|---|---|---|---|
| `PEDAL` | 1 | The pedal reads held down or unsteady. | Take everything off the pedal and check its plug. | The pedal being up for 5 s |
| `LASER_LINK` | 2 | The station lost contact with the laser. | Switch the laser off. Check the USB cable and the emergency stop. Switch it on again. | The laser coming back |
| `JOB_INTERRUPTED` | 3 | An engraving did not finish. | Switch the laser off and look at the blank. On the admin page choose Queue again or Cancel. | Switching the laser off |
| `NEEDS_CALIBRATION` | 4 | A job is waiting for a color whose settings have not been tried yet. | Run a test grid for that color (at the PC). | The profile being marked calibrated |
| `NOT_COMMISSIONED` | 5 | The station has not been set up for this laser yet. | Do the commissioning steps (at the PC). | Commissioning |
| `STATION_ERROR` | 6 | Something is wrong inside the station. | Ask at the PC: "check the laser station". | A restart that works |

As built: while `JOB_INTERRUPTED` is shown, including one a restart found, nothing arms (no power-on offer and no `laserctl arm`); switching the laser off clears it and the next fresh power-on arms. `NEEDS_CALIBRATION` applies to every job from the backend, whatever kind it calls itself; local test jobs run on an uncalibrated color.

`laserstation/ui/problems.py` holds this table as data (`PROBLEMS: dict[Problem, ProblemText]` with `flashes`, `sentence`, `action`, `clears`), and everything that shows a problem (lamps, screen, card, `laserctl status`, the message sent to the backend) reads it from there.

## `indicator.py`

```python
class Blink(str, Enum):
    OFF = "off"; ON = "on"; SLOW = "slow"; FAST = "fast"
    HEARTBEAT = "heartbeat"      # one short flash every 4 s
    HEARTBEAT2 = "heartbeat2"    # two short flashes every 4 s
    # counted flashes are expressed with LampFrame.count

@dataclass(frozen=True)
class LampFrame:
    gold: Blink = Blink.OFF
    black: Blink = Blink.OFF
    laser: Blink = Blink.OFF
    ok: Blink = Blink.OFF
    laser_count: int = 0         # when > 0: the LASER lamp flashes this many times, pauses, repeats
    beep: str = ""               # "", "short", "double", "long", "tick", and since 2026-11-17 "lift"

def frame_for(status: StationStatus, materials: Mapping[str, MaterialProfile],
              backend_silent: bool = False) -> LampFrame                      # pure: the table above
def lamp_is_lit(blink: Blink, t: float, count: int = 0) -> bool               # pure: the rhythm

class Indicator(Protocol):
    def show(self, frame: LampFrame) -> None
    def close(self) -> None

class NullIndicator: ...
class RecordingIndicator: ...                 # keeps every frame; for tests
class FourLampIndicator:                      # four GPIO pins and an optional buzzer pin, gpiozero
    def __init__(self, *, gold_pin: int, black_pin: int, laser_pin: int, ok_pin: int,
                 buzzer_pin: int | None = None, active_high: bool = True, pin_factory: Any = None) -> None
class RgbLampIndicator:                       # one RGB lamp: shows the frame by color plus rhythm
    def __init__(self, *, red_pin: int, green_pin: int, blue_pin: int, common_anode: bool = False,
                 buzzer_pin: int | None = None, pin_factory: Any = None) -> None
class OnboardLampIndicator:                   # the Pi's own green ACT lamp through /sys/class/leds: no wiring at all
    def __init__(self, *, led_dir: str = "/sys/class/leds/ACT",
                 keep_in: str | PathLike | None = None) -> None   # as built 2026-11-17: the run folder, see below

# as built 2026-11-17
HELD_TOO_LONG_NOTICE = "Held too long: lift, then hold again."
REPEATING_BEEPS = frozenset({"tick", "lift"})
ONBOARD_TRIGGER_RECORD = "onboard-lamp-trigger"
def give_back_onboard_lamp(led_dir, run_dir) -> bool
# laserstation.ui.lampback (new module): python -m laserstation.ui.lampback --config PATH
```

- `frame_for` is the only place the lamp table lives. Rhythms: SLOW is 1 Hz, FAST is 4 Hz, a heartbeat flash is 80 ms, counted flashes are 250 ms on and 250 ms off followed by 1.5 s dark.
- The real indicators run a small thread that calls `lamp_is_lit` about 25 times a second. `show` only swaps the current frame and never blocks. A beep is played once when a frame with a new `beep` value arrives; "tick" repeats twice a second while it stays. As built, a one-shot beep (short, double, long) also replays whenever the frame changes, so a problem right after a pedal stop beeps; beeps are short 100 ms, double 2 × 100 ms, long 800 ms, tick 50 ms every 500 ms, and since 2026-11-17 lift 120 ms every 200 ms (it repeats while it stays, like tick), and the buzzer is always driven active-high.
- `RgbLampIndicator` shows one thing at a time, by priority: LASER (red), then the job's lamp (amber or white), then OK (green), each with its rhythm.
- `OnboardLampIndicator` has one lamp and no color, so it shows by priority and rhythm only: LASER states first, then the job's lamp (a job waiting is ON; armed is SLOW; preview is FAST), then OK. It writes `none` to the lamp's `trigger` file on start and puts the original trigger back on `close`. As built (LAMP-5), on one lamp SLOW and FAST mean only "pedal live" (armed SLOW, red dot FAST) or "about to fire / firing" (FAST); every pedal-dead state is steady or a heartbeat, so "stopped with the pedal" and "starting" are steady ON. A live job lamp's rhythm hides a problem count on one lamp, and PREVIEW, HOLDING and MARKING look alike (fast); the RGB lamp shows the same rhythms. As built 2026-11-17 (`single_lamp` rule 0): LASER fast together with OK fast, which only RELEASING shows, is ("laser", SLOW). On one lamp "lift your foot" is therefore the one laser state that is slow, the same rhythm as armed: the moment to lift is the change from fast to slow. **the owner to confirm.**
- As built 2026-11-17, `OnboardLampIndicator(keep_in=run_dir)` writes the lamp's original trigger to `run_dir/onboard-lamp-trigger` before it takes the lamp, and removes the file once the trigger is given back. "none" is never taken for the original, and a start prefers the kept trigger to the one it finds. After any stop, systemd runs `laserstation.ui.lampback` (it reads only `run_dir` and `[indicator.onboard] led_dir`, leniently, and always exits 0), which calls `give_back_onboard_lamp`. Both `stationd.build_indicator(settings, run_dir)` and `tools/doctor.py` (fixed 2026-11-29) pass the run folder. Never run on the Pi.
- An indicator never raises into its caller and never blocks: a hardware error is logged once and the indicator goes quiet. On `close` every pin is switched off and released, so a stopped service does not leave a lamp lit.

  As built (LAMP-1 to LAMP-3), "goes quiet" is replaced, because dark lamps read "Pi off", or "pedal dead" while armed: every output is retried on every update and a failure is logged once; a frame the thread cannot draw turns the lamps dark, never frozen; when the ACT lamp cannot be written its original trigger is given back at once. The three real indicators have a read-only **`healthy: bool`**, False after a failed lamp write, a write that hangs more than 1 s, an undrawable frame, a given-back ACT lamp, or `close`; the buzzer never counts. It is not in the `Indicator` protocol (read it with `getattr(indicator, "healthy", True)`), and the station arms nothing while it is False (`station-addendum.md` section 3). `close` returns within about 1 s even if a write hangs. The indicators take a keyword-only `clock=` for tests.
- Pins come from the configuration. Suggested: OK on GPIO16, LASER on GPIO20, GOLD on GPIO21, BLACK on GPIO26, buzzer on GPIO19, ground on pin 34 or 39. Each lamp needs its own resistor (330 Ω is a safe start for any color at 3.3 V).

## `display.py`

```python
def render_frame(status: StationStatus, *, size: tuple[int, int] = (480, 320),
                 thumbnail: "PIL.Image.Image | None" = None,
                 materials: Mapping[str, MaterialProfile], blink_on: bool = True) -> "PIL.Image.Image"   # pure, RGB
def render_operator_card(materials: Mapping[str, MaterialProfile], *,
                         size: tuple[int, int] = (1240, 1754)) -> "PIL.Image.Image"                     # A5 at 210 dpi

class Display(Protocol):
    def show(self, frame: "PIL.Image.Image") -> None
    def close(self) -> None

class NullDisplay: ...
class PngFileDisplay:                               # writes the latest frame atomically; used until a screen exists
    def __init__(self, path: str) -> None
class FramebufferDisplay:                           # /dev/fbN; reads its geometry from sysfs
    def __init__(self, device: str = "/dev/fb0") -> None
```

- `render_frame` draws, large enough to read from two metres through goggles and with strong contrast (white or yellow on black; no meaning carried by red-versus-green alone): the instruction in a few words, taken from `status.message` ("LOAD GOLD BLANK", "SWITCH LASER ON", "TAP: RED DOT", "HOLD 2 s, LIFT: ENGRAVE", "KEEP HOLDING", "LIFT YOUR FOOT TO ENGRAVE", "ENGRAVING", "DONE. SWITCH LASER OFF", "PROBLEM 3"; the three in the middle as built 2026-11-17); the job's label and order reference; a picture of the engraving on the blank when a thumbnail is given; a countdown bar for timeouts and for the hold; a progress bar while engraving; and a small strip with queue length, laser and backend state. For a problem it shows the number, the sentence and the action from `problems.py`.
- `render_operator_card` draws the card that is printed and kept at the machine: the lamp legend (the table above, from `frame_for`'s own data, so it cannot drift from the code); the ordinary job in seven lines, as built 2026-11-17 (blank in with the laser off; goggles; laser on; tap for the red outline; hold the pedal two seconds, until it says lift; lift your foot: it engraves; laser off, part out; it was six lines with "hold two seconds to engrave"); "any press while engraving stops it"; the problems with their flash counts and cures; and the pre-flight checks (lens marked 110, red dots overlap on the blank, emergency stop out, pedal plugged in, fan on, door shut).
- Fonts come from files bundled in the package (`ui/fonts/`, SIL OFL, with the licence beside them), never from the system. DejaVu Sans Mono / Liberation Sans (SIL OFL / compatible license) are bundled directly under `ui/fonts/`.
- `FramebufferDisplay` supports 16-bit RGB565 and 32-bit XRGB8888 and scales the frame to the panel. A wrong or missing device raises `ConfigError` at construction and nothing later.

As built:
- Under the instruction the screen shows a fixed line from the mode ("PEDAL LIVE", "LASER ABOUT TO FIRE", "LASER FIRING", "PEDAL DEAD"), so it tells the truth about the pedal and the beam even if `status.message` is wrong. For a problem the instruction is always "PROBLEM N" from `PROBLEMS`. The status strip says "LASER USB YES/NO", because LASER_OFF means "no board on USB", not "no power".
- `PngFileDisplay.close()` deletes the PNG and `FramebufferDisplay.close()` blanks the panel, so a stopped service leaves no stale "ENGRAVING". `FramebufferDisplay` takes `sysfs_root=` and exposes `.size`.
- The bundled fonts are IBM Plex Mono Regular and Bold, converted from the `.woff` files by `tools/woff_to_ttf.py`, with `OFL.txt` beside them; characters outside Latin-1 are drawn as "?".
- The card's default size, 1240 × 1754, is A5 at about 213 dpi, not 210; it prints about 1 % oversize unless printed "fit to page".
- The countdown bar for timeouts other than the hold has no known total, so it is full until the last 60 s.
- As built 2026-11-17, RELEASING: the instruction band is black on yellow and steady (only HOLDING's flashes), with a solid up arrow at each end of it (`LIFT_ARROWS`), the text between; the state line says "THE LASER FIRES WHEN YOU LIFT" (HOLDING keeps "LASER ABOUT TO FIRE"); the countdown bar is yellow with a full scale of 3 s (`RELEASE_SECONDS`, the default `release_window_s`; a station set shorter starts part empty).
- As built 2026-11-17, every font is made with Pillow's basic layout engine (`ImageFont.Layout.BASIC`), so the dev PC and the Pi (whose Debian Pillow has raqm) draw text the same; the snapshots still match, and the two tests that were skipped where raqm is present run everywhere.

**Not as built:** `FramebufferDisplay` has not run on the Pi, takes `virtual_size` as the panel size and has no rotation option for portrait panels. A countdown for `min_preview_s` (when a hold may begin) is not shown. Nobody has looked at the lamps or the screen through laser goggles.

## The Mini PiTFT (added 2026-11-16)

The station supports an Adafruit Mini PiTFT 1.14" (135 × 240 IPS, ST7789 on SPI0 CE0, data/command GPIO25, backlight GPIO22, no reset; buttons on GPIO23 and GPIO24, low when pressed, with 10 kΩ pull-ups on the board). Decided with him: driven from user space over `/dev/spidev0.0` (`python3-spidev`) and gpiozero, landscape 240 × 135, rotation a setting.

```python
# display.py
PAGES = ("now", "job", "how", "wifi", "about")
def render_small_frame(status, page="now", *, size=(240, 135), materials, blink_on=True,
                       thumbnail=None, about: AboutStation | None = None,
                       network: NetworkInfo | None = None,
                       hold_s=2.0, release_s=3.0, warmup_s=15.0) -> Image                # pure
def render_engraving_picture(plan: CompiledPlan, jig: JigCalibration, *, lamp, size) -> Image  # pure
def render_test_pattern(size, *, rotation: int | None = 90, pressed=()) -> Image          # pure
def render_screen_fault(size=(240, 135)) -> Image                                        # pure
def about_lines(status, about: AboutStation | None) -> list[str]                          # pure
class St7789Display:   # Display; also .size, .rotation, .healthy, .wake(), .go_dark(),
                       # and since 2026-11-18 .stay_lit(lit: bool)
    def __init__(self, *, spi_bus=0, spi_device=0, dc_pin=25, backlight_pin=22, reset_pin=None,
                 rotation=90, speed_hz=16_000_000, backlight_timeout_s=300.0, backlight_idle=0.2,
                 stale_after_s=None, stale_live_s=None,   # stale_live_s: M1, 2026-11-18
                 spi=None, open_spi=None, pin_factory=None, clock=None,
                 sleep=None, max_transfer=None)
# added 2026-11-18
class Look(str, Enum): CALM, BLANK, DEAD, LIVE, RED_BOX, HOLD, LIFT, FIRING, DONE, STOPPED, PROBLEM
SMALL_LOOK: dict[Situation, Look]
def small_look(status) -> Look                                                            # pure
def small_instruction(status, materials) -> str        # the headline                     # pure
def small_status_line(status) -> list[str]             # the lines under it               # pure
HOLD_CELLS = 8
def hold_count(status, hold_s=2.0) -> int                                                 # pure
def hold_cells(status, hold_s=2.0) -> int              # 0 .. HOLD_CELLS - 1, never all   # pure
def render_rehearsal_card(name, where, number, total, size=(240, 135)) -> Image           # pure
def render_wait_frame(size=(240, 135)) -> Image          # after review, 2026-11-18      # pure
# St7789Display, after review: .showing (bool), REASSERT_S = 1.0
# St7789Display, M1 (2026-11-18): stale_live_s=None; .on_glass -> the frame the panel shows, lit, or None
# stationd.py, after review 2026-11-18
@dataclass(frozen=True) class Live: status; snapshot; answer: HoldAnswer | None; latest_request; now
def screen_page(live: Live, *, late_s: float) -> StationStatus | "wait" | "behind" | None   # pure
def lift_fires(live: Live) -> bool                                                         # pure
WAIT = "wait"; BEHIND = "behind"; CATCH_UP_S = 0.5; FEEDER_ALIVE_S = 1.0
class StationView:  # attach(station, *, requests=None, clock=None); status(); plan(); live(status); page(status, late_s=)
                    # M1: decide(status, late_s=) -> Decision; now() -> the loop's clock
class ScreenFeeder: # ...; decide=None, wait=...; .healthy; M1: loop_clock=None, .beat, shows_lift(since, lifted_at) -> bool, turn()
class ScreenThread: # ...; healthy() -> bool, for Station(screen_healthy=); M1: shows_lift(since, lifted_at) -> bool, for LaserLoop(screen_shows_lift=)
# stationd.py, M1 (2026-11-18, after a review of 1289113)
SCREEN_BEAT_S = 0.25; STALE_LIVE_S = 1.0; SCREEN_CONFIRM_S = 0.5
@dataclass(frozen=True) class Decision: page; seen: float | None      # seen: the snapshot's heartbeat
@dataclass(frozen=True) class ScreenBeat: page: StationMode | "wait"; seen: float | None; at: float; shown_since: float | None
                                        # at: the feeder's clock; shown_since: the loop's clock
# buttons.py
class Pages:      # pure: press(button, now, status, *, hotspot_active=False), page(status, now, *, hotspot_active=False)
def takes_over(status) -> bool
class TwoButtons: # gpiozero; poll() -> ["a", "b", ...] never blocks; close()
class NoButtons
# qr.py (pure Python stdlib + PIL; ISO/IEC 18004 Byte-mode Versions 1-6, ECC L & M)
def encode_qr(text: str, *, level: Literal["L", "M"] = "M") -> tuple[tuple[bool, ...], ...]
def render_qr_image(text: str, *, max_px: int, quiet_modules: int = 2,
                    dark=(0, 0, 0), light=(255, 255, 255)) -> Image
def wifi_qr_payload(ssid: str, password: str = "") -> str
# network.py (read-only reader for /run/laser-netsetup/status.json; stdlib only)
DEFAULT_NETSETUP_STATUS = Path("/run/laser-netsetup/status.json")
@dataclass(frozen=True) class NetworkInfo: mode; ssid; hotspot_password; portal_ip; wifi_qr; hostname; lan_url; ip4; connection
def read_network_info(path=DEFAULT_NETSETUP_STATUS) -> NetworkInfo | None
class NetworkStatusReader: # caches (mtime_ns, size), <= 16 KiB, never raises
# stationd.py Wi-Fi screen integration
NETWORK_POLL_S = 2.0
# ScreenFeeder(..., network_reader=None); screen_feeder(..., netsetup_status=DEFAULT_NETSETUP_STATUS)
# rehearsal.py (added 2026-11-18), for `laserctl rehearse` only
def scenes(materials, *, hold_s, release_s) -> list[Scene]   # Scene(name, where, shots)
def rehearse(display, materials, *, hold_s, release_s, page_s=4.0, out, clock, sleep,
             between=lambda: None) -> int   # between: before each page; may raise to stop
```

**The "now" page, as built 2026-11-18** (when the screen became the only indicator). Each situation is one or two big words, the headline (`small_instruction`), on a layout of its own (`small_look`), with a line or two under it (`small_status_line`). The layout follows the mode, never the words, so a live pedal always looks live. Colour is a bonus: pages that follow each other differ in grey and at a glance (a test compares them in 10-pixel blocks, 1 mm on the panel: at least 60 grey levels apart on average between the hold, the lift and the engraving, at least 20 elsewhere; the pages of 2026-11-17 were 24 apart between holding and lifting).

| Situation | Headline | Layout (`Look`) | Line under it |
|---|---|---|---|
| Starting | STARTING (STOPPING while the service stops) | words only (CALM) | LASER ON USB or LASER NOT ON USB |
| Nothing to do, laser off | NO JOB | words only (CALM) | LASER NOT ON USB |
| Nothing to do, laser on | NO JOB | a dashed frame and a slashed circle (DEAD) | SWITCH LASER OFF |
| A job waits, laser off | LOAD GOLD, LOAD BLACK (LOAD BLANK when the blank is unknown); PREPARING, words only, while it is prepared | a tile in the blank's own colour, round the headline (BLANK) | BLANK, THEN LASER ON |
| Laser on, pedal dead, a job waits | PEDAL DEAD (PREPARING while it is prepared) | a dashed frame and a slashed circle (DEAD) | LASER OFF AND ON (PEDAL DEAD while prepared) |
| Armed | PEDAL LIVE | a thick orange bar down each side (LIVE) | TAP: RED BOX; WARM-UP; the time left |
| Red box tracing | RED BOX ON | the side bars and a dashed red square (RED_BOX) | HOLD, THEN LIFT; WARM-UP; the time left |
| Holding | HOLD, and the whole seconds left as one large figure (`hold_count`: 2, then 1) | the side bars and a row of `HOLD_CELLS` cells, one more filled each eighth of `hold_s`, never all (`hold_cells`) (HOLD) | none |
| Hold done, lift (RELEASING) | LIFT, an up arrow at each end, capitals of 40 px or more | the whole screen yellow, everything on it black (LIFT) | TO ENGRAVE; a bar running down over `release_s` |
| Engraving | ENGRAVING | hazard stripes along the top and the bottom (FIRING) | LASER FIRING; the progress, the time left; a progress bar |
| Finished well | DONE | a dashed frame and a tick (DONE) | LASER OFF, PART OUT |
| Stopped with the pedal | STOPPED | a dashed frame and a solid square (STOPPED) | LASER OFF · BLANK IS SCRAP |
| A problem | PROBLEM N | a yellow frame (PROBLEM) | the problem's sentence |
| The screen cannot say what a lift would do (added 2026-11-18, after review; below) | WAIT | an hourglass in a thick white frame (`render_wait_frame`, not a `Look`) | DON'T MOVE FOOT, LASER OFF FIRST |

- While armed or showing the red box, what keeps the pedal from doing what it normally does is the headline, as before (SCR-4, SCR-8): "LASER OFF AND ON" with "PEDAL IGNORED · FOOT OFF" or "PEDAL READ SLOWLY" as the lines (never "PEDAL LIVE" or "TAP" then), and for the station's 5 s "NOT ENGRAVED" or "HELD TOO LONG" with the mode's own words, "PEDAL LIVE" or "RED BOX ON", as the line. A problem shown while the pedal is live or the laser fires is a line ("PROBLEM N"). The sign beside a headline (the red square, the circle, the tick, the square) gives way where the headline's capitals would otherwise be under 24 px.
- **Nothing on the small screen flashes**; `blink_on` is not used there. The hold's band used to flash, and in its lit half it was the lift page without the arrows. The hold's rhythm is its figure and its cells, at the 4 frames a second the feeder draws a live pedal; its last cell never fills, so the moment to lift is the change to the lift page, not a bar reaching its end.
- `render_small_frame`'s `hold_s` and `release_s` are the full scale of the hold's cells and figure and of the lift's bar; the station passes its pedal's `hold_s` and its gate's `release_window_s`.
- "RED BOX", as commissioning calls it, replaced "RED DOT" on the small screen, the "how" page included: the pointer is always on (B9), so the box is what goes on and off.

- **Pages.** "now": the headline in capitals, as large as fits in two lines (landscape: capitals at least 24 px, 2.5 mm), from the situation, not the station's sentence, on its layout, with the lines under it (the table above; replaced on 2026-11-18 the instruction "LOAD GOLD BLANK", "TAP FOR RED DOT", "HOLD TO ENGRAVE", "KEEP HOLDING", "LIFT TO ENGRAVE" with an orange frame, a yellow band and a flashing hold). Up to two status lines in landscape, four in portrait; a test checks that every combination of what must show fits at both sizes. A problem shows its number and sentence. "job": the engraving on the blank's face (the plan carried back through the jig; gold or dark grey face), the label, the order and the blank's name; at most `MAX_PICTURE_POINTS` (20,000) points are drawn, from an even sample of the paths and of the points along them. "how": `GESTURES`, the pedal gestures from the operator card's own data (`JOB_STEPS`, `STOP_RULE`); as built 2026-11-17 these are four lines, "TAP: RED BOX" ("TAP: RED DOT" until 2026-11-18), "HOLD 2 SEC", "LIFT: ENGRAVE", "ANY PRESS: STOP" ("LASER ON: PEDAL LIVE" was dropped to keep four), and every line is drawn in its own colour, so none can be dropped silently. "wifi": read-only Wi-Fi / LAN info from `/run/laser-netsetup/status.json` (`ui/network.py`, polled by `ScreenFeeder` at most every `NETWORK_POLL_S` = 2 s on the screen thread only, so `laser-station` stays completely network-free). In hotspot mode (`SETUP`) it draws a crisp pure-Python ISO/IEC 18004 Wi-Fi QR code (`ui/qr.py`) beside/above `SCAN WIFI`, the SSID, and the hotspot password or portal IP; in connected mode (`ONLINE`) it draws a URL QR code (`http://<ip4>` or `lan_url`) beside/above `<hostname>.local`, the IPv4 address (or `NO IP`), and the Wi-Fi SSID / `ETHERNET` / `ONLINE`; when no status file is present (`None` or unknown) it shows `LASER-PI.LOCAL` and `NO WIFI STATUS`. "about" (`about_lines`): station id, mode, laser on USB, release, and the backend only when the status says something about it. Nothing smaller than 18 px (capitals 12.6 px). Meaning never rests on colour alone.
- **The buttons only change the page** (the owner's decision, 2026-11-16: the red dot stays on a pedal tap, not a button). A: next page; B: the main page; any press wakes the backlight. `takes_over`: ARMED, PREVIEW, HOLDING, RELEASING (since 2026-11-17), MARKING or any shown problem shows "now" whatever was chosen, and presses change nothing while it lasts; back to "now" after 20 s without a press. When `hotspot_active` is True and the station is completely idle (`LASER_OFF` with no job) and no button has been pressed within 20 s, `Pages.page` auto-shows `"wifi"` so first-time setup QR is immediately visible; pressing A steps cleanly from auto-shown `"wifi"` to `"about"`, pressing B shows `"now"` for 20 s, and any waiting job, live laser mode, `WAIT`, or `Problem` immediately shows `"now"` (`takes_over` always wins). A press counts after 50 ms without any change on its button (contact chatter on the way down and up is one press). `buttons.py` imports nothing that could reach the laser (a test checks its imports).
- **`St7789Display`.** `show` swaps in the newest frame and returns; a daemon thread starts the panel (SWRESET, SLPOUT, COLMOD 0x55, MADCTL, INVON, NORON, memory cleared to black, DISPON) and writes each frame that differs from the last as one window write in transfers no larger than spidev's `bufsiz` (4096 unless the system says more). RGB565, high byte first, converted with numpy. Rotation as Adafruit counts it (counter-clockwise from the panel's portrait; 90 is their landscape), each with its MADCTL and window offsets (`ST7789_ROTATIONS`: 0 → 0xC0, 53, 40; 90 → 0x60, 40, 53; 180 → 0x00, 52, 40; 270 → 0xA0, 40, 52). The backlight comes on with the first frame, dims to `backlight_idle` after `backlight_timeout_s` without a change, and comes back on any change or `wake`. Since 2026-11-18, while `stay_lit(True)` holds it never dims for want of a change; only that idle timeout is suspended, every rule under "Never an old picture lit" still darkens it. A transfer failure is logged once; the panel is started again every 5 s, and the frame waiting since the failure is drawn as soon as it is. `healthy` is False after a failure, during a transfer hanging over 2 s, and after `close`. `close` blanks the panel, DISPOFF, SLPIN, backlight off, releases the pins and the SPI device, and returns within about 1 s. A missing device or pin is `ConfigError` at construction with everything freed; with `LASERSTATION_FORBID_SPI=1` (the tests) no real SPI device is ever opened. Changed 2026-11-18, after review: **a screen that is not working gates arming**, as lamps that may lie do (`station-addendum.md` section 3), because it is the only indicator. For that `healthy` is also False after `go_dark`, and `showing` (new) says whether a picture is up and lit or will be at the next change: a first frame came, the last one could be converted, a new one came within `stale_after_s`, and `go_dark` was not called; a backlight dimmed for want of a change still counts as showing. The backlight's level is driven again every `REASSERT_S` (1 s), only the level the thread has just decided, so a pin pulled low from outside (`screenoff` after a failed start of the service while `laserctl rehearse` holds the screen) is lit again within a second while a stale picture, a bad frame and `go_dark` still win (tested against gpiozero's mock pins only, not against `pinctrl`). Since 2026-11-18 (M1, after a review of 1289113): given `stale_live_s` (the station passes `STALE_LIVE_S`, 1 s; `laserctl rehearse` does not), a picture is stale after that long without a new frame while `stay_lit(True)` holds, counted from the later of the last frame and the moment `stay_lit` turned on, so the page about to be drawn at arming is never darkened. `on_glass` (new) is the frame the panel shows, lit, as far as its driver can tell: the last frame it wrote, or found already there, while the panel is started, no transfer has hung past `HANG_S`, the backlight is on and nothing has darkened it (a frame that cannot be converted, a stale picture, `go_dark`, `close`); None otherwise. While a new frame is being written it is still the old one.
- **Never an old picture lit** (2026-11-16, SCR-1, SCR-2, SCR-7). The backlight is off while a frame cannot be converted (until a good one comes), while a transfer hangs over 2 s (found by the caller's next `show` or `wake`), when no new frame has come for `stale_after_s` (the station passes `STALE_AFTER_S`, 15 s: three of the feeder's 5 s refreshes) or, since 2026-11-18 (M1), while it is told to stay lit, for `stale_live_s` (the station passes `STALE_LIVE_S`, 1 s: four of the feeder's beats), and for good after `go_dark` (any thread, no SPI; the watchdog calls it before `os._exit`). After every stop of the service `laserstation.screenoff` drives the backlight pin low with `pinctrl`. Every `REFRESH_S` (60 s) the panel's settings and its frame are sent again, without a reset, so a panel that lost them is right within a minute.
- **Fed from its own thread** (`stationd.ScreenThread`, which builds the display and buttons there, after the laser loop has started, then runs `stationd.ScreenFeeder`), never from the supervisor's pass: at most 2 frames a second when calm, 4 while the pedal is live, the laser fires or a time runs down, at once for a new mode, problem, page or press. It sees the station only through `StationView`: the status and the prepared plan, and since 2026-11-18 (after review) the laser loop's own snapshot (`Station.loop_snapshot`), the supervisor's last answer to a hold's journal request (`Station.hold_answer`) and the number of the latest request (`JournalRequests.latest`), read on the laser loop's clock; each is a frozen object or a number, and a test checks the view touches nothing else. A display that could not be started gets no feeder at all. The job's picture is drawn only while the "job" page shows. A page that cannot be drawn shows `render_screen_fault`, never the previous picture: "SCREEN FAULT: LASER OFF FIRST" since 2026-11-18 (it said "SEE THE LAMPS"; without the screen the act that is safe whatever the station was doing is the calm stop's for a hold that may be done: the laser's switch first, the foot after). Since 2026-11-18 the feeder tells the display `stay_lit(True)` while the page it shows is a live pedal, the hold, the lift, the engraving or WAIT (after review: decided from the gate, below) and `stay_lit(False)` otherwise, each time that changes, and passes the station's `hold_s` and `release_window_s` to `render_small_frame`. Since 2026-11-18 (M1), while it has told the display to stay lit it sends the frame shown again at least every `SCREEN_BEAT_S` (0.25 s), the same frame when nothing has changed (a frame kept for BEHIND included), so a silence of `STALE_LIVE_S` means it has stopped. A step that raises (`turn`, the step as the thread runs it) shows the fault frame, never the page left up, and the next step that works draws afresh. `laserctl screen-test [--seconds N]` (the `screen_test` command) shows `render_test_pattern` for N seconds; a state that takes over takes the screen back from it for good. While the screen is still starting the command says so.
- **The gesture's pages come from the gate, not the supervisor** (amended 2026-11-18, after review). The screen drew the supervisor's status, which is refreshed only at the end of a pass and when a hold's record is answered; a pass may wait up to 3 s on the journal (`JOURNAL_WAIT_S`) while the gate enters RELEASING by itself. Measured by the review: the status said HOLDING for 2.97 s while the gate was RELEASING, so a lift meant to back out fired under HOLD. Now one pure function, `stationd.screen_page(Live, late_s)`, decides every page, and the feeder and the guard tests both call it:
  - A snapshot no older than `late_s`, twice the station's `controller.stall_limit_s` (while the loop is not stalled it polls the board that often, or the link stops the red box or the engraving), whose gate is ARMED, PREVIEW, HOLDING, RELEASING, STARTING or ENGRAVING picks the page: PEDAL LIVE, RED BOX ON, HOLD, LIFT, ENGRAVING. The time left, the warm-up and the pedal's state come from the snapshot; the job, a problem and the notice of a hold that did not engrave from the supervisor. **HOLD only while a fresh snapshot says HOLDING.**
  - **LIFT only while lifting starts the laser, as far as the station can tell** (`lift_fires`): the gate in RELEASING, its window open, the hold's record answered yes for the latest journal request, and taken by the loop (the snapshot comes from a turn that began after the answer was handed over). Otherwise RELEASING shows WAIT: lifting would engrave nothing.
  - **WAIT** (`render_wait_frame`: "WAIT", "DON'T MOVE FOOT", "LASER OFF FIRST"; an hourglass in a thick white frame) while the pedal is live or a hold is on and the snapshot is late; in RELEASING without a taken record; and when the supervisor still says HOLDING or RELEASING after the gate has left the hold for a state where the pedal is dead. It takes the main page and keeps the backlight lit. Its words fit the back-out rule whether the foot is up or down and never say "lift". It never shows in a job that goes as it should (a test).
  - **The supervisor's status never picks a gesture page.** While it still says ARMED, PREVIEW or MARKING after the gate has left them (it trails the gate by milliseconds at the end of every job), the feeder keeps the frame the gate drew for up to `CATCH_UP_S` (0.5 s), then shows WAIT; after a HOLD or a LIFT, WAIT at once.
  - Otherwise, with the gate's pedal dead and the supervisor agreeing, the supervisor's status, as before. A view with no laser loop (the journal failed at start) shows the status as it is.
  - A decision that raises shows WAIT, never the page left up, and the feeder is unhealthy until one succeeds; a step that raises makes it unhealthy too. `StationView.attach` takes `requests` and the loop's `clock` as required keywords, and a test drives the service's own `screen_thread` to the WAIT page, so the wiring cannot be dropped quietly.
  - **The lift fires only under LIFT** (added 2026-11-18, after a review of 1289113, its M1: a feeder that stopped 1.9 s into a hold left HOLD lit, and the lift still fired, 186 mark records). After each step the feeder publishes one frozen `ScreenBeat`, replaced whole: the page it decided (a mode, or WAIT), the heartbeat of the laser loop's snapshot it decided from (`Decision.seen`), the step's time on the feeder's own clock, and since when that page has been confirmed at every step without a break (`shown_since`, on the laser loop's clock, read after the glass so never earlier than the truth). It publishes it only when the frame on the glass shows that same page: by `display.on_glass` where the display has it (the Mini PiTFT: written and lit), otherwise the last frame `show` took. After any other step (another page still on the glass, a page that is not the main one, the test pattern, the fault frame, a frame kept for BEHIND, a decision, draw, show or step that fails) there is no beat. `shows_lift(since, lifted_at)` is True only while the beat is LIFT, decided from a snapshot at or after `since`, shown without a break since no later than `lifted_at`, and no older than `SCREEN_CONFIRM_S` (0.5 s, half the shortest hold the pedal allows) by the clock that stamped it. The laser loop asks it when the gate issues the start, with `since` the start of the loop's turn in which the gate entered RELEASING and `lifted_at` the release's own time, the permit's `issued_at` (the first reading of the pedal up, before its debounce) (`station.md`, laser loop step 4), and refuses the start when the answer is not True or the question raises: `EngraveRefused` before the link is asked, so nothing is sent; the gate's row 24 takes it to ARMED with `StopLink` and "start_refused", and the permit is dropped. The station's notice is then "The screen was not showing LIFT when your foot came up, so nothing was engraved: tap, then hold again." So a lift while HOLD, WAIT, the fault frame, a frozen picture or a panel the driver has darkened shows engraves nothing, and so does a foot that came up before LIFT reached the glass, even if LIFT is there by the time the debounce has passed. Not covered: a panel dark for a reason the driver cannot see (a dead backlight LED, a loose ribbon) still counts as showing what it was sent; commissioning step C0 is that check. A screen that never started (no feeder) never confirms; with no screen configured (`[display] kind = "none"`) the loop asks nothing (whether hardware mode may run so is the owner's call, `station-addendum.md` section 3).
  - **What is left of the lag:** the decision is exact when it is made; the frame reaches the glass up to about 0.1 to 0.2 s later on the Pi by estimate (measured on the PC with the simulated laser, 6 jobs in the service: the page reached `show` at most 0.065 s after the gate changed, median 0.03 s, and WAIT never showed; drawing 2.6 ms median, 7 ms at most; then about 35 ms of SPI and up to 17 ms of panel refresh). Until 2026-11-18 (M1) the glass could still say HOLD in that moment while lifting fired. Now a lift in that moment, before LIFT has reached the glass, is refused and costs a retry, as LIFT just after the window has ended does. None of these times has been measured on the Pi, where each frame also loads its fonts again.
  - **Not as built:** the gate's last condition for a start, a fresh report from the red box (`_preview_seen`), is not in the snapshot, so LIFT can show while a stalling link would refuse the start; the gate then leaves RELEASING within `max_tick_gap_s`. A field in `LoopSnapshot` saying whether a clean lift now would start (computed by the gate on the laser thread) would close this and replace the inference from the journal answer; `laserloop.py` was another agent's on 2026-11-18. The green LED (`OnboardLampIndicator`) and `status.json` still follow the supervisor's status and lag as before.
  - A slow journal now costs the hold: when the record comes after the two seconds, WAIT shows instead of LIFT until it is taken.
- **`laserctl rehearse [--seconds N]`** (added 2026-11-18, `ui/rehearsal.py`): every page commissioning Part C meets, in its order, each after a card that names it (`render_rehearsal_card`: a solid grey band across the top, which no page has, with "REHEARSAL" and the count; the name; where Part C meets it), N seconds each (1 to 30, default 4); the hold and the lift at the configured `hold_s` and `release_window_s`; then the gesture twice at real speed, lifted in time and held too long. It draws made-up statuses with `render_small_frame` and nothing else: the module imports only the standard library, PIL, `model` and `ui` (a test checks it), nothing in the station imports it, and only `laserctl`'s command loads it. `laserctl` refuses it when `[display] kind` is "none", while the station service holds its lock, and since 2026-11-18 (after review) unless systemd says the service is "inactive" or "failed" (`systemctl show --property=ActiveState`; not "activating", which is also the 3 s gap before an automatic restart, not "deactivating", before `screenoff` has run, and not a state it cannot read; no systemctl, as on the dev PC, leaves the lock as the guard). It asks again before each page and stops if that changes. It holds the lock itself while the pages show (so the service cannot start meanwhile), builds the configured display alone (no buttons, no lamps; `stale_after_s` 15 s), asks it to stay lit, and closes it in a `finally`: done, Ctrl-C, SIGTERM or SIGHUP (a closed ssh session) all leave the screen blank and dark. `kill -9` does not: the last page stays lit until the station's next start or `screenoff`.

**Not as built (screen):** that the buttons sit at the left end in Adafruit's landscape is read from its pictures, not its text; the test pattern shows it. Nobody has looked at the panel through laser goggles, nor at the pages of 2026-11-18 on the panel at all; `laserctl rehearse` has not run on the Pi (whether the station's user may open the panel outside the service, through the `gpio` and `spi` groups `bootstrap.sh` gives it, is untested). The "about" page cannot say when the backend was last reached: the fetcher passes the station no word of its syncs (the same gap as `backend_ok` above), so the line is left out until such a channel exists, which would widen what crosses from the networked fetcher to the laser station (the owner to decide). The job's picture is still drawn in the station's own process (capped, and only on the "job" page); drawing it in the worker's child during preparation would cost the station nothing at all.

## Tests

- `frame_for`: one test per row of the lamp table and per problem, plus: no status at all maps to "all dark"; every status that asks the operator to act has at least one blinking lamp; the LASER lamp is lit or blinking in HOLDING, RELEASING and MARKING and in no calm state; the heartbeat shows in every calm state.
- `lamp_is_lit`: each rhythm sampled over time, including counted flashes.
- Indicators against gpiozero's mock pin factory: pins follow the frame; `close` releases everything; a pin that raises is logged once and does not break `show`; the onboard indicator against a temporary folder standing in for `/sys/class/leds/ACT`, including restoring the trigger.
- `render_frame`: a frame for every situation in the table and every problem, saved under `station/tests/ui/snapshots/` and compared on later runs with a small tolerance; each frame's main instruction text must have a contrast ratio of at least 7 against its background; nothing drawn outside the canvas; long labels are shortened, not overflowed.
- `render_operator_card`: renders; contains every problem's sentence; and its lamp legend is generated from `frame_for`.
- The framebuffer writer against a temporary file with fake sysfs geometry files, in both pixel formats.
- `ui/qr.py` and `ui/network.py` (`test_ui_qr.py`): independent ISO/IEC 18004 verifier checking finder/separator/timing/alignment/dark-module patterns, BCH(15, 5) format bits, zigzag extraction, block de-interleaving, GF(256) Reed-Solomon syndromes == 0, and UTF-8 Byte-mode round-trip across Versions 1–6 (L and M), `wifi_qr_payload` escaping, `render_qr_image` sizing/scale selection, and `NetworkStatusReader` contract/cache/error handling.
- Mini PiTFT `"wifi"` page (`test_ui_small_screen.py`) and `ScreenFeeder` hotspot auto-display / connected transition / safety takeover (`test_station_screen_wifi.py`).
