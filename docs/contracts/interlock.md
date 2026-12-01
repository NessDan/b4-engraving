# Contract: `laserstation.interlock`

> Written 2026-11-15 by Claude, second version, after the design review (`../reviews/`). The pedal logic and the state machine that decides when the laser may emit. Evidence: `docs/research/10-safety-engineering.md` (hazards H3 to H8, H10, H14; rules R11 to R21), `03-lmc-protocol.md` section 3, `04-commarker-b4.md` sections 3 and 4. The conventions at the top of `../module-contracts.md` apply.

> **Amended 2026-11-16 to match the code as built**, after the builder, a pedal adversary, a model check, a fixer and a confirmation, then the late pedal-gate safety review, its fixes and the stall-guard round. Where the code chose differently, this file says what it does, with the reason in one sentence. Where the code does less than this file promised, the words are kept and marked **Not as built**.

> **Amended 2026-11-17 for the owner's decision of 2026-11-16: the laser fires on the release after a completed two-second hold, not on the hold.** The gate gained the state RELEASING and the setting `release_window_s`; the monitor gained SLOW, HOLD_LOST and a stricter clean release; the gate stops a job whose pedal cannot be read (row 31b, built on Claude's recommendation and **waiting for the owner's confirmation**), and a stall anywhere from the press to the first list refuses the start. Built, attacked by two verifiers, fixed and confirmed on the Windows PC only (whole suite 9,729 passed, 13 skipped). Never run on the Pi or against the laser.

**May import:** `model`, `errors`, standard library. **No I/O of any kind, no clock, no threads, no randomness except the permit nonce.** Time always arrives as an argument. That is what lets this package be tested exhaustively.

## What the operator does

| Gesture | When | Effect |
|---|---|---|
| **Tap** (press and let go, under 0.7 s) | A job is armed | Red-dot preview on. Tap again: off. A tap can never fire the laser |
| **Press and hold for 2 s** | The preview has been running for at least 2 s | The light warns for the whole hold. Nothing fires. At 2 s the lamps, buzzer and screen say "lift your foot to engrave". Letting go before 2 s fires nothing and the preview carries on |
| **Lift the foot** | Within `release_window_s` (3 s) of the completed hold | The laser engraves. Kept down longer, nothing fires ("held too long"): the preview carries on, and he lifts and may hold again |
| **Any press** | While starting or engraving | Stops the laser |

The pedal becomes live only by a physical act at the machine: **switching the laser on with a job already waiting.** One job per power-on. After a job ends, for any reason, the pedal is dead until the laser has been switched off and on again. (On test days a local command can arm the next test job instead.)

As built, the red dot comes on 0.3 s after the foot lifts from the tap (the TAP is reported only once the pedal has stayed quietly up that long), and the 2 s of preview count from then, so a hold can begin about 2.3 s after the tap is released. A second tap within 0.3 s counts as nothing. The release is reported once the contact has stayed open for `debounce_s` (40 ms), so first light comes a little after the foot lifts. Since the laser starts only once the foot is up, a foot kept down no longer ends a running job as a stuck pedal (review finding D9 is closed): kept down past the window, nothing fires, and at `stuck_s` (10 s) the pedal faults as stuck with nothing running.

The package's promise: an engrave action comes out of it only at the end of this path, and nothing else in the program can create a permit.

**Why the release (the owner, 2026-11-16).** The late safety review (finding D2) showed that one failing part could supply both gestures: a clean brief contact is a TAP, and a contact that then closes for good read as a clean 2 s HOLD, which fired with nobody at the pedal. A lasting short never releases, so it can no longer fire: `test_a_brief_contact_then_a_lasting_one_never_fires_at_any_length_up_to_ten_minutes`.

**Residual, as built (the owner's to accept).** A part that by itself makes three clean movements still fires: a brief contact (60 to 700 ms, a TAP), then, after the red dot and the warm-up, a contact of about 2.0 to 5.0 s that opens again inside the window and stays open for `debounce_s`. Pinned by `test_residual_risk_a_brief_contact_then_one_of_2_to_5_s_fires_and_what_bounds_it`. Measured on a model of the monitor and gate only (not the link's own pedal reads), with nobody at the pedal and contact on and off times log-uniform from 10 ms to 30 s, over 6,000 simulated hours: 1.16 fires per armed hour (95 % 1.12 to 1.20), the earliest 62 s after power-on; about 98 % of such sessions end in a stuck-pedal FAULT first. That rate is a property of the timing model, not of a real cable. A pedal rewired to its normally-closed contact, with a foot resting on it at arming, fires when the foot comes back after a 2 to 5 s lift (20 of 20 runs). What bounds it: only a job waiting when the laser was switched on arms; nothing fires in the first 60 s; the red dot goes off after 60 s and the job after 10 minutes without pedal activity; the lamps warn through the hold and the window; the link reads the pedal itself and refuses unless it reads released. Run `doctor pedal-learn` again after any change to the pedal, its plug or its cable.

```
laser switched on with a job waiting ─▶ ARMED ─tap─▶ PREVIEW ─clean press─▶ HOLDING ─HOLD (2 s)─▶ RELEASING
    ─clean release within release_window_s─▶ STARTING ─▶ ENGRAVING ─▶ SPENT
```

## `pedal.py`

```python
class Level(str, Enum):
    UP = "up"; DOWN = "down"; UNKNOWN = "unknown"

@dataclass(frozen=True)
class PedalConfig:
    bit: int                         # which input bit, 0..15
    pressed_level: int               # 0 or 1
    idle_word: int                   # the whole input word at rest, from commissioning
    check_mask: int = 0xFFF0         # other bits that must equal idle_word for a reading to be believed
    debounce_s: float = 0.04         # a level counts once it has been steady this long
    max_sample_gap_s: float = 0.1    # a longer silence between samples makes the state UNKNOWN
    up_before_s: float = 0.5         # the pedal must have been up this long for a press to be "clean"
    tap_min_s: float = 0.06
    tap_max_s: float = 0.7
    hold_s: float = 2.0
    stuck_s: float = 10.0
    max_glitches_per_minute: int = 10

def level_of(word: int, cfg: PedalConfig) -> Level

class PedalEventKind(str, Enum):
    DOWN = "down"            # debounced: the pedal has just gone down. `clean` says whether it was up for up_before_s first
    UP = "up"                # debounced: the pedal has just come up. `held_s` is how long it was down
    TAP = "tap"              # a clean press released after tap_min_s..tap_max_s. Reported with the UP, after it
    HOLD = "hold"            # a clean press has now lasted hold_s without a break. Reported once per press
    STUCK = "stuck"          # down for stuck_s without a break. Reported once per press
    UNSTABLE = "unstable"    # more glitches than a foot makes
    LOST = "lost"            # the state became UNKNOWN (a gap, or an UNKNOWN reading)
    HOLD_LOST = "hold_lost"  # as built 2026-11-17 (rule 11): a clean press under way can no longer become a HOLD
    SLOW = "slow"            # as built 2026-11-17 (rule 9): the readings fail to cover the pedal

@dataclass(frozen=True)
class PedalEvent:
    kind: PedalEventKind
    at: float
    clean: bool = False
    held_s: float = 0.0

class PedalMonitor:
    def __init__(self, cfg: PedalConfig) -> None
    def reset(self, now: float) -> None
    def sample(self, level: Level, now: float) -> tuple[PedalEvent, ...]
    @property
    def level(self) -> Level              # the debounced level
    @property
    def trusted(self) -> bool | None      # as built: False when the pedal read pressed as the monitor started
    @property
    def slow(self) -> bool                # as built 2026-11-17: rule 9 as a level, at the last reading
```

Constants as built: `TAP_QUIET_S = 0.3`, `GLITCH_BURST = 3`, `CHECKED_BITS = 0xFFF0`, `MAX_DEBOUNCE_S = 0.1`, `MAX_STUCK_S = 30.0`, and since 2026-11-17 `SLOW_READINGS_S = 0.5` and `SLOW_SILENCES = 3` (both exported from `laserstation.interlock`).

- `level_of`: UNKNOWN unless `(word ^ idle_word) & check_mask & ~(1 << bit) == 0`. Otherwise DOWN when the pedal bit equals `pressed_level`, else UP. A reply swapped with another command's, or a word of all ones after a USB failure, must not read as a press. (The low four bits are the laser source's status lines and are left out of the default mask.)
- **Debounce is by time.** The debounced level changes when the raw level has differed from it for `debounce_s` without interruption, measured on the samples' own timestamps. A shorter excursion is a glitch. The time of a DOWN or UP is the time of the first sample of the run that produced it.
- A press is **clean** when the debounced level had been UP for at least `up_before_s` before it, with no LOST in between.
- TAP: a clean press whose UP comes `tap_min_s`..`tap_max_s` after its DOWN. A clean press released later than `tap_max_s` and before `hold_s` produces only its UP: it is neither a tap nor a hold.
- HOLD: a clean press that has stayed DOWN for `hold_s`. A level alone never produces a TAP or a HOLD: a pedal that is down at start-up, stuck, shorted or read with the wrong polarity produces neither, because no clean press ever begins.
- DOWN and UP are reported for every debounced edge, clean or not, so that "any press stops the laser" works even straight after a gap.
- A gap longer than `max_sample_gap_s` between samples, or an UNKNOWN reading, produces LOST and forgets the press in progress. Afterwards the pedal must be seen UP for `up_before_s` again before a press is clean.
- More than `max_glitches_per_minute` glitches produces UNSTABLE.
- Time never goes backwards; a `now` earlier than the last one raises `ValueError`.

**As built (the fixer's rules, each test-first; `pedal.py`'s docstring states them in order).** Every one costs missed gestures, never false ones:
- **Seen whole.** A silence of more than `debounce_s` between two readings could hide a whole press or release. After one, the rest before a press starts again, and a press under way can no longer become a TAP or a HOLD; DOWN and UP are still reported.
- **Clean** means a quiet rest: every reading UP, no glitch and no silence over `debounce_s`, for `up_before_s`, ending no more than `debounce_s` before the press's first DOWN reading.
- **HOLD** needs every reading DOWN from the first DOWN reading to `hold_s` later. One UP reading inside the press (a loose cable, hum on a floating input) means no HOLD; that press still gives DOWN and UP, so it still stops the laser. The first version let glitches through inside a press, and hum then gave a clean HOLD.
- **TAP** is reported only after the pedal has stayed quietly up for `TAP_QUIET_S` (0.3 s, or `up_before_s` if shorter), carrying the UP's time; a second press or a glitch in that time cancels it. Without the wait, flicker gave TAPs.
- **A pedal that reads pressed when the monitor starts** is not believed (`trusted` is False) until the next `reset`: no press is clean.
- **STUCK** counts from the first DOWN reading and survives LOST if the first level after it is DOWN again; it is reported once each time the pedal goes down.
- **UNSTABLE** also comes on more than `GLITCH_BURST` (3) disturbances in one second; glitches within `debounce_s` of a disturbance's first count once. LOST is reported once, when a known level becomes UNKNOWN.
- `level_of`: a word of all ones is always UNKNOWN, whatever the mask.
- On the station's 10 ms loop taps from 80 ms and holds are recognised nearly every time. Measured on the fixed tree (2026-11-17): single sessions miss 6 of 20,000 tap-ons, all with 19 to 20 ms of press bounce; busy sessions miss 16 of 50,158 tap-ons, 4 of 30,158 tap-offs and 1 of 20,005 early lets-go, and one busy session ended in an UNSTABLE fault at a release. Every miss is safe. On a loop as slow as 35 ms a tap needs about 120 ms. **On a loop that often leaves more than 40 ms between readings no gesture is recognised at all**: safe, but it looks like a broken pedal, so the monitor reports SLOW (rule 9) and the laser loop also counts slow readings and says the pedal cannot be read reliably.

**As built 2026-11-17** (rules 9 to 11 of `pedal.py`'s docstring, each test-first):
- **9. SLOW**, for ruling 9 (built on Claude's recommendation, waiting for the owner): the readings fail to cover the pedal. In the last `SLOW_READINGS_S` (0.5 s) there were `SLOW_SILENCES` (3) or more silences of more than `debounce_s` between two readings, or such silences covered more than half of it, whatever short gaps lie between. Reported when it begins and again every 0.5 s while it lasts; `slow` holds it as a level; a `reset` clears it. When one reading shows both, SLOW is reported before LOST. This is broader than the ruling's words ("readings more than the debounce time apart for over half a second"): the first version, every reading late for 0.5 s and once a stretch, never fired, because the laser loop reads the pedal twice a turn while a job runs.
- **10. The release of a completed hold** is clean only if nothing disturbed the contact between the HOLD and the release: no silence over `debounce_s`, no reclosing for `debounce_s` or more after an opening (chatter), and a first glitch at most 2 × `debounce_s` before the UP's first reading (the switch's own bounce as it opens). Otherwise the UP's `clean` is False and the gate cancels (row 22b). A contact that shorts cleanly for two seconds and then chatters before it opens is the failing cable the decision targets.
- **11. HOLD_LOST:** a clean press under way, before its HOLD, that a silence over `debounce_s` or a glitch has broken can never become a HOLD. It is reported once, at the first DOWN reading more than `debounce_s` after the break, so the gate ends the hold at once (row 20b). A break followed within `debounce_s` by the release is the release's own bounce: that press simply comes up ("released early").
- The UP after a completed hold is reported once (rule 1): only once the contact has stayed open for `debounce_s` after its last bounce. A bounce at the release shorter than `debounce_s` gives neither a second DOWN nor a second UP, so it cannot be read as a stop press (tested at 20 ms, with `debounce_s` 0.04 and 0.02).

**Not as built:** "a pedal ... shorted or read with the wrong polarity produces neither" above is not wholly true. A brief clean contact followed by a lasting one gives a TAP and then a HOLD; since 2026-11-17 that no longer fires, because the HOLD only opens the release window and a lasting contact never releases. Wrong polarity is refused in the configuration when the resting word contradicts it, and a pedal that reads pressed at start is distrusted; the residual is a pedal rewired normally closed after commissioning with a foot on it at arming, which fires when the foot comes back after a 2 to 5 s lift (see "What the operator does").

## `machine.py`

One pure state machine. The laser thread feeds it events and carries out the actions it returns, in order.

```python
class GateState(str, Enum):
    OFFLINE = "offline"        # no controller on USB
    IDLE = "idle"              # just switched on; an offer may still arm it
    ARMED = "armed"            # a verified job is loaded; a tap starts the preview
    PREVIEW = "preview"        # red dot tracing
    HOLDING = "holding"        # the pedal is being held; counting to hold_s; the light warns
    RELEASING = "releasing"    # as built 2026-11-17: the hold has completed; lifting the foot within release_window_s engraves
    STARTING = "starting"      # the permit is out; the link is starting the laser
    ENGRAVING = "engraving"
    SPENT = "spent"            # nothing more can happen until the laser is switched off and on
    FAULT = "fault"

@dataclass(frozen=True)
class GateConfig:
    arm_window_s: float = 30.0       # after power-on, how long an offer may still arm
    arm_timeout_s: float = 600.0     # armed with no pedal activity this long: spent
    warmup_s: float = 60.0           # no engraving this soon after the controller appears
    min_preview_s: float = 2.0       # the hold may begin only this long after the preview started
    preview_timeout_s: float = 60.0
    preview_status_max_age_s: float = 0.3
    permit_ttl_s: float = 1.0
    local_rearm_s: float = 5.0       # a local arm command is refused this soon after a job ended
    max_tick_gap_s: float = 0.5
    pedal_fault_clear_s: float = 5.0
    release_window_s: float = 3.0    # as built 2026-11-17: after the hold completes, how long a release still engraves

# events in
@dataclass(frozen=True) class Attached:        at: float; fresh: bool      # fresh: the controller had been absent at least 5 s, and the service was already running
@dataclass(frozen=True) class Detached:        at: float
@dataclass(frozen=True) class LinkFault:       at: float; detail: str
@dataclass(frozen=True) class Tick:            at: float; stalled: bool = False   # as built 2026-11-17: the link caught a stall by its own guard
@dataclass(frozen=True) class Pedal:           event: PedalEvent
@dataclass(frozen=True) class Offer:           at: float; job_digest: str; origin: Literal["power_on", "local"]
@dataclass(frozen=True) class Withdraw:        at: float; reason: str
@dataclass(frozen=True) class PreviewStatus:   at: float; loops: int       # sent every tick while the link is previewing
@dataclass(frozen=True) class JournalReady:    at: float; job_digest: str
@dataclass(frozen=True) class JournalFailed:   at: float
@dataclass(frozen=True) class EngraveStarted:  at: float
@dataclass(frozen=True) class EngraveRefused:  at: float; detail: str      # nothing was sent that could emit
@dataclass(frozen=True) class EngraveFinished: at: float
@dataclass(frozen=True) class Shutdown:        at: float

# actions out
@dataclass(frozen=True) class StartPreview:    job_digest: str
@dataclass(frozen=True) class StopLink:        reason: str                 # run the exit sequence
@dataclass(frozen=True) class RequestJournal:  job_digest: str             # ask the supervisor to record, durably, that this job may now be marked
@dataclass(frozen=True) class StartEngrave:    permit: Permit
@dataclass(frozen=True) class Report:          kind: str; detail: str = "" # for the supervisor, the audit log and the indicator

def check_hardware_limits(cfg: GateConfig) -> None   # as built; ConfigError, applied by config.py in hardware mode
def check_release_window(cfg: GateConfig, *, hold_s: float, stuck_s: float) -> None   # as built 2026-11-17; ConfigError unless release_window_s < stuck_s - hold_s

class Gate:
    def __init__(self, cfg: GateConfig, *, hold_s: float = 2.0, stuck_s: float = 10.0) -> None
        # as built: PedalConfig's hold_s (for deadline()) and, since 2026-11-17, stuck_s; both go to check_release_window
    @property
    def state(self) -> GateState
    @property
    def job_digest(self) -> str | None
    @property
    def fault_kind(self) -> Literal["pedal", "link"] | None
    def handle(self, event: Event) -> tuple[Action, ...]
    def redeem(self, permit: Permit, job_digest: str, now: float) -> bool
    def deadline(self) -> float | None        # when the current state times out or completes, for the display; in RELEASING the end of the window
```

Report details as built (exported from `laserstation.interlock`): `LIFT_TO_ENGRAVE` = "Lift your foot to engrave."; `HELD_TOO_LONG` = "The pedal was held too long, so nothing was engraved: lift your foot, then hold it again."; `STALLED_DURING_HOLD` = "The station stalled during the hold, so nothing was engraved: tap, then hold again."; `PEDAL_UNREADABLE` = "The pedal could not be read while engraving."; `HOLD_BROKEN` = "The pedal reading broke during the hold, so nothing was engraved: lift your foot, then hold again."; `PEDAL_SLOW_IN_HOLD` = "The pedal could not be read reliably during the hold, so nothing was engraved: tap, then hold again."; `STALLED_WHILE_ENGRAVING` = "The station stalled while engraving.". Also in `machine.py`: "The press was not a clean one." (`NOT_CLEAN`) and "The station stalled." (`STALLED`, in PREVIEW).

### Transitions

Anything not listed leaves the state unchanged and returns no action. `Report` kinds are in quotes. "Emitting" means the state is STARTING or ENGRAVING.

| State | Event | Condition | New state | Actions |
|---|---|---|---|---|
| any | `Detached` | | OFFLINE | `Report("detached")`; if emitting also `Report("interrupted", "The laser lost power or USB while engraving.")` |
| any but OFFLINE | `LinkFault` | | FAULT (link) | `StopLink`; `Report("fault", detail)`; if emitting also `Report("interrupted", …)` |
| any | `Shutdown` | | unchanged | `StopLink`; if emitting also `Report("interrupted", …)` |
| OFFLINE | `Attached` | `fresh` | IDLE | `Report("attached")` |
| OFFLINE | `Attached` | not `fresh` | SPENT | `Report("attached", "Switch the laser off and on to arm a job.")` |
| IDLE | `Offer(origin="power_on")` | within `arm_window_s` of `Attached` | ARMED | `Report("armed")` |
| IDLE | `Tick` | `arm_window_s` has passed | SPENT | `Report("arm_window_closed")` |
| IDLE, SPENT | `Offer(origin="local")` | in SPENT: at least `local_rearm_s` since the last job ended | ARMED | `Report("armed", "local")` |
| SPENT | `Offer(origin="power_on")` | | SPENT | `Report("offer_refused", "Switch the laser off and on to arm this job.")` |
| ARMED | `Pedal(TAP)` | | PREVIEW | `StartPreview(job_digest)`; `Report("preview_on")` |
| ARMED | `Tick` | no pedal event for `arm_timeout_s` | SPENT | `Report("arm_expired")` |
| PREVIEW | `PreviewStatus` | | PREVIEW | none; remember its time and loop count |
| PREVIEW | `Pedal(TAP)` | | ARMED | `StopLink("preview off")`; `Report("preview_off")` |
| PREVIEW | `Pedal(DOWN, clean)` | all of: at least `min_preview_s` since the preview started; a `PreviewStatus` no older than `preview_status_max_age_s` with `loops >= 1` (the red dot has been once round the outline: in the two-list preview one list has ended; in the streamed preview of 2026-11-20 the lead-in's first loop is over by the link's clock, `lmc.md`, "The streamed preview", point 5; `loops` never goes down while one preview runs); at least `warmup_s` since `Attached` | HOLDING | `RequestJournal(job_digest)`; `Report("hold_started")` |
| PREVIEW | `Pedal(DOWN, clean)` | otherwise | PREVIEW | `Report("hold_ignored", why)` |
| PREVIEW | `Tick` | `preview_timeout_s` since the last pedal event | ARMED | `StopLink`; `Report("preview_off", "timed out")` |
| HOLDING, RELEASING | `JournalReady` | its digest is the job's | unchanged | none; remember it (the answer is judged at the release, so it may come after the hold completed) |
| HOLDING, RELEASING | `JournalFailed` | | PREVIEW | `Report("hold_cancelled", "The job could not be recorded.")` |
| HOLDING, RELEASING | `PreviewStatus` | | unchanged | none; remember it |
| HOLDING | `Pedal(UP)` | | PREVIEW | `Report("hold_cancelled", "released early")` |
| HOLDING | `Pedal(HOLD_LOST)` | as built (row 20b) | PREVIEW | `Report("hold_cancelled", HOLD_BROKEN)` |
| HOLDING | `Pedal(HOLD)` | as built since 2026-11-16 (row 21): clean | RELEASING | `Report("hold_completed", "Lift your foot to engrave.")`. **No permit.** The window counts from here |
| HOLDING | `Pedal(HOLD)` | otherwise (row 22) | PREVIEW | `Report("hold_cancelled", "The press was not a clean one.")` |
| RELEASING | `Pedal(UP)` | as built (row 22d, checked first): more than `max_tick_gap_s` since the previous `Tick`, or no `Tick` | ARMED | `StopLink("stalled")`; `Report("preview_off", STALLED_DURING_HOLD)` |
| RELEASING | `Pedal(UP)` | as built (row 22a): clean; less than `release_window_s` since the hold completed; the journal is ready; a `PreviewStatus` no older than `preview_status_max_age_s` | STARTING | `StartEngrave(permit)`; `Report("permit_issued")`. **The only row that can lead to the laser firing** |
| RELEASING | `Pedal(UP)` | as built (row 22b): otherwise | PREVIEW | `Report("hold_cancelled", why)`: "The press was not a clean one.", `HELD_TOO_LONG` (the window had ended), "The job was not recorded in time." or "The preview stopped." |
| STARTING | `EngraveStarted` | as built: the link redeemed the permit | ENGRAVING | `Report("engrave_started")` |
| STARTING | `EngraveStarted` | as built (row 23b): otherwise | FAULT (link) | `StopLink("started without a permit")`; `Report("fault", …)`; `Report("interrupted", "The laser link said it had started without a permit from the pedal.")` |
| STARTING | `EngraveRefused` | | ARMED | `StopLink`; `Report("start_refused", detail)` |
| STARTING | `Pedal(UP)` | | STARTING | none; remember that the pedal came up |
| ENGRAVING | `Pedal(UP)` | | ENGRAVING | none; remember that the pedal came up |
| ENGRAVING, and as built STARTING (row 25b) | `Pedal(DOWN)`, clean or not | the pedal came up since the permit; since 2026-11-16 the release that issued the permit is that coming up, so every DOWN counts | SPENT | `StopLink("pedal")`; `Report("interrupted", "Stopped with the pedal.")` |
| ENGRAVING, and as built STARTING (row 28b) | `Pedal(STUCK)`, `Pedal(UNSTABLE)` | | FAULT (pedal) | `StopLink`; `Report("interrupted", "The pedal is stuck down or unstable.")`; `Report("fault", …)` |
| STARTING, ENGRAVING | `Pedal(LOST)`, `Pedal(SLOW)` | as built 2026-11-17 (row 31b, ruling 9, on Claude's recommendation, **the owner to confirm**) | SPENT | `StopLink("pedal unreadable")`; `Report("interrupted", "The pedal could not be read while engraving.")`; or, when more than `max_tick_gap_s` has passed since the last `Tick` (the silence was the station's), `StopLink("stalled")`; `Report("interrupted", "The station stalled while engraving.")` |
| ENGRAVING | `EngraveFinished` | | SPENT | `Report("done")` |
| ARMED | `Pedal(LOST)` | | ARMED | none |
| PREVIEW, HOLDING, RELEASING | `Pedal(LOST)` | | ARMED | `StopLink`; `Report("preview_off", "The pedal reading was lost.")` |
| HOLDING, RELEASING | `Pedal(SLOW)` | as built (row 31c) | ARMED | `StopLink("pedal read slowly")`; `Report("preview_off", PEDAL_SLOW_IN_HOLD)` |
| ARMED, PREVIEW, HOLDING, RELEASING | `Pedal(STUCK)`, `Pedal(UNSTABLE)` | | FAULT (pedal) | `StopLink` if it was PREVIEW, HOLDING or RELEASING; `Report("fault", …)` |
| PREVIEW | `Tick` | a stall: more than `max_tick_gap_s` since the previous `Tick`, or as built a `Tick` with `stalled=True` | ARMED | `StopLink("stalled")`; `Report("preview_off", "The station stalled.")` |
| HOLDING, RELEASING | `Tick` | as built (row 33, ruling 7): a stall, as above | ARMED | `StopLink("stalled")`; `Report("preview_off", STALLED_DURING_HOLD)` |
| RELEASING | `Tick` | as built (row 22c, after row 33): `release_window_s` has passed since the hold completed | PREVIEW | `Report("hold_cancelled", HELD_TOO_LONG)`. The red outline carries on; the foot is still down, so the next hold needs a lift and a clean press |
| ENGRAVING, and STARTING once the permit is redeemed | `Tick` | as built (row 33b, ruling 1): a stall, as above, or no previous `Tick` | SPENT | `StopLink("stalled")`; `Report("interrupted", "The station stalled while engraving.")` |
| STARTING, the permit not redeemed | `Tick` | as built (row 33c): the same | STARTING | none; the outstanding permit is spent, so the link's redeem fails, it refuses the start, and row 24 returns the gate to ARMED |
| ARMED, PREVIEW, HOLDING, RELEASING | `Withdraw` | | SPENT | `StopLink` if it was PREVIEW, HOLDING or RELEASING; `Report("withdrawn", reason)` |
| STARTING | `Withdraw` | as built (extra row B), whether or not the permit has been redeemed | SPENT | `StopLink("withdrawn")`; `Report("withdrawn", reason)` |
| IDLE, SPENT | `Pedal(STUCK)`, `Pedal(UNSTABLE)` | as built (extra row A) | FAULT (pedal) | `Report("fault", …)` |
| FAULT (pedal) | `Tick` | the pedal has been UP for `pedal_fault_clear_s` | SPENT | `Report("fault_cleared")` |
| FAULT (link) | `Detached` | | OFFLINE | as the first row. A link fault clears only by the laser being switched off and on |

Why the rows marked "as built" were added, one sentence each:
- **23 and 23b:** the gate cannot otherwise tell a real start from a misreported one; a start it never permitted is a link fault.
- **25b and 28b:** a stop press, or a stuck or unstable pedal, during STARTING was ignored, which broke "any press while engraving stops" (ruling 2).
- **33b and 33c:** a laser thread that stalled mid-engraving resumed the job by itself when it woke, and a stop press made during the stall was lost (interlock D1, critical). The laser loop now gives the gate its Tick before it pumps the link. When the link itself catches a stall (longer than its `stall_limit_s`, shorter than `max_tick_gap_s`), the loop now sends at once a `Tick` with `stalled=True`, which these rows treat as a stall whatever its time (changed 2026-11-17; the Tick used to be held back until the gate saw the gap itself, and meanwhile a lost pedal reading would have ended the job as an unreadable pedal). A `LinkFault` was rejected for this because it needs a power cycle and calls a stall a link failure.
- **21, 22a, 22b, 22c (the owner, 2026-11-16):** the laser fires on the release after a completed hold. The completed hold only opens a window of `release_window_s`; the journal and the red outline's freshness are judged at the release; a window that ends with the foot down, or a release after it, fires nothing.
- **22d (verifiers' defect D3, 2026-11-17):** ruling 7 (a stall from the press that began the hold to the first list refuses the start) held only because of the laser loop's order of events; now the gate holds it itself at the release.
- **20b (start attack D6):** a hold whose press a silence or a glitch had broken stayed in HOLDING, counting down, until the pedal faulted as stuck.
- **31b (ruling 9, Claude's recommendation; the owner has not confirmed it in so many words):** a job that cannot be stopped by the pedal must not keep running. It was "LOST changes nothing by itself": with every turn slowed past `max_sample_gap_s`, a stop press was never seen and the job ran to its end. The price: a pause of the Pi long enough for the monitor to call the pedal LOST or SLOW scraps the blank. On the PC the stall review measured pauses of about 150 ms from a full garbage collection or a held lock; such pauses now end a job. Not measured on the Pi.
- **31c (defect D2):** SLOW was dropped in a hold and said once a stretch, so a slow stretch that began after the hold ran on through the release and the whole engraving.
- **Extra row A:** the monitor says STUCK once per press, so without it a pedal that reads held down before arming (a wrong polarity looks like this) would be ignored and the job armed afterwards.
- **Extra row B:** a withdrawal ignored in STARTING would be forgotten, and if the link then refused the start, row 24 would arm the withdrawn job again. It does not add `"interrupted"` even after a redeem; in the station's loop a withdrawal cannot arrive in STARTING.

Other choices as built: **Shutdown** leaves the state alone but closes the gate: afterwards only `Detached` (to OFFLINE) and another `Shutdown` (`StopLink`) do anything, and `redeem` returns False. Deadlines reached count as expired; "at least" conditions are inclusive; a tick gap must be strictly more than `max_tick_gap_s`. "No pedal event" counts DOWN, UP, TAP and HOLD (also in HOLDING, RELEASING and STARTING), never LOST, SLOW, HOLD_LOST, STUCK or UNSTABLE. The gate keeps the latest event time it has seen as its clock, because a pedal event carries the time its press began, up to 0.3 s earlier. An Offer no row takes returns `Report("offer_refused", why)`.

- **Arming needs a physical act.** `Offer(origin="power_on")` arms only from IDLE, and IDLE exists only for `arm_window_s` after the controller appears fresh. The supervisor sends that offer only for a job that was already waiting when the controller appeared. A job that arrives later, a job after another job, and a service that restarts with the laser on all land in SPENT.
- **A tap can never fire.** Only a clean `Pedal(UP)` in RELEASING, inside the window, produces `StartEngrave`; RELEASING is entered only by a clean `Pedal(HOLD)` in HOLDING, HOLDING only by a clean DOWN in PREVIEW, and PREVIEW only by a TAP in ARMED. **A pedal that never comes up never fires.**
- **The gate never moves toward emission on an event from outside the laser thread.** `Offer` and `Withdraw` are the only events the supervisor can cause, apart from `JournalReady`, which is necessary and never sufficient.
- In STARTING and ENGRAVING a press stops only after the pedal has come up; since 2026-11-16 the release that issued the permit is that coming up, so every press stops. A bounce at the release cannot be read as one: the monitor reports the UP only once the contact has stayed open for `debounce_s`.
- As built 2026-11-17 (row 31b, ruling 9, **waiting for the owner's confirmation**): LOST or SLOW during STARTING or ENGRAVING stops the job, because a job that cannot be stopped by the pedal must not keep running. It replaces "LOST during ENGRAVING changes nothing by itself", and closes the stall confirmation's open item (every turn slowed by 0.1 to 0.24 s ran the job to its end with no stop press seen).
- As built 2026-11-17, the laser loop no longer holds a `Tick` back after the link reports `Stalled`: it sends a `Tick` with `stalled=True` at once, and rows 33, 33b and 33c end the work.
- **Not as built (wording only):** a 0.1 to 0.25 s pause inside the hold ends in ARMED with "The pedal reading was lost." (row 31), not the "tap, then hold again" sentence of a stall. A backend cancel arriving in HOLDING or RELEASING is kept, and the release still engraves the job (`station.md`, supervisor step 3).

### Permits

- A `Permit` is created in exactly one place: the RELEASING row that returns `StartEngrave` (row 22a; the HOLDING row until 2026-11-16). Its nonce is 32 hex characters from `secrets.token_hex`; `issued_at` is the release's own time (the `Pedal(UP)` event's), so the permit's age counts from the moment the foot came up. The gate remembers the one outstanding permit.
- `redeem(permit, job_digest, now)` returns True at most once per permit, and only if: it is the outstanding permit (same nonce), it has not been redeemed, `job_digest` equals both the permit's and the gate's current job, the state is STARTING, and `now - issued_at <= permit_ttl_s`. In every other case it returns False; a failed attempt that names the outstanding nonce spends that permit.
- The link redeems the permit itself, as the last check before it sends. On success the caller sends `EngraveStarted`; on any failure `EngraveRefused`. As built 2026-11-18 (M1; `station.md`, laser loop step 4): the laser loop may also answer `EngraveRefused` itself, before the link is asked, when the screen does not confirm that LIFT was on the glass when the foot came up. Nothing was sent, the permit is never redeemed, and row 24 drops it on the way to ARMED. No row was added or changed.

### Configuration floors

`GateConfig` and `PedalConfig` are checked when constructed and raise `ConfigError` below these floors, which no file can lower: `hold_s` at least 1.0; `tap_max_s` at most `hold_s − 0.5`; `tap_min_s` at least 0.03; `debounce_s` at least 0.02; `up_before_s` at least 0.2; `stuck_s` at least `hold_s + 2`; `min_preview_s` at least 1.0; `preview_timeout_s` at most 300; `permit_ttl_s` at most 3.0; `arm_window_s` at most 120; `arm_timeout_s` at most 3600; `max_sample_gap_s` at most 0.25.

As built, also:
- `PedalConfig` refuses: `debounce_s` above 0.1 or above `tap_min_s`; `stuck_s` above 30; a `check_mask` that leaves out any bit of `0xFFF0` but the pedal's own; an `idle_word` that shows the pedal bit at `pressed_level` (the polarity is wrong); an `idle_word` of all ones; and any value that is not a positive finite number (interlock D8: no file may switch a rule off).
- The gate limits `warmup_s` at least 60, `local_rearm_s` at least 5, `max_tick_gap_s` at most 0.5 and `preview_status_max_age_s` at most 0.5 are **not** `GateConfig` floors: they are `check_hardware_limits`, which `config.py` applies in hardware mode only, because the exhaustive searches and the simulator's tests run the gate on deadlines of a second or two. A `GateConfig` built in code (tests, `laserctl render`'s simulator with `warmup_s = 0`) is not held to them; a future hardware path that builds one without the file loader must call `check_hardware_limits` itself.
- With the same mask given to `SafeLink` (`pedal_check_mask`), a laser status line outside the mask does not block a start.
- As built 2026-11-17: `GateConfig` refuses `release_window_s` outside 0.5 to 5.0 s ("The gate settings are not allowed: release_window_s must be from 0.5 to 5.0."), and `check_release_window` refuses one not less than the pedal's `stuck_s` minus `hold_s` (more than 5 s at the defaults; the shipped 10 s is fine), so the window always ends before a foot kept down could read as stuck. `Gate` applies it with the times it is given, and `config.py` applies it when the file is loaded, in every mode.

## Tests this package must have

1. **Pedal monitor, example cases:** a tap; presses of 59 ms and of 0.8 s (neither tap nor hold); a 2.5 s hold (HOLD at 2.0 s, then UP with `held_s` about 2.5); bounce on both edges; a press with less than 0.5 s of UP before it (DOWN not clean, no TAP, no HOLD); a pedal down at start-up and released later; a pedal down for 12 s (HOLD only if clean, then STUCK); inverted polarity (no TAP or HOLD ever); a wrong bit that never changes (nothing ever); a noisy line (UNSTABLE); a 150 ms gap in the middle of a hold (LOST, no HOLD); an all-ones word and a word with other bits changed (UNKNOWN).
2. **Pedal monitor, properties (Hypothesis):** for any sequence of levels and times, a TAP or HOLD is reported only if the raw samples contain a clean press of that kind; at most one TAP and one HOLD per physical press; neither within `up_before_s` after `reset` or LOST; a constant level never yields TAP or HOLD; every debounced edge yields exactly one DOWN or UP.
3. **Pedal monitor, a real foot on a real loop:** taps of 80 to 600 ms and holds of 2.2 to 4 s, with 3 to 8 ms of bounce on each edge, sampled with a period drawn per sample from 8 to 35 ms: every tap and every hold is recognised exactly once, in thousands of seeded runs. As built: taps from 120 ms on the 8 to 35 ms loop, and from 80 ms on an 8 to 12 ms loop. Why: on a 35 ms loop an 80 ms tap can show as two readings 8 ms apart, which is also what a 10 ms spike shows, so the first wording cannot coexist with refusing spikes (measured: 80 ms taps 88.3 % recognised on 8 to 35 ms, 100 % on 8 to 12 ms). As built 2026-11-17, "every" does not hold with heavy bounce: on the 10 ms loop, single sessions miss 6 of 20,000 tap-ons, all with 19 to 20 ms of press bounce (see `pedal.py` above); every miss is safe. Widening the clean-press rule to catch them is the owner's call, and the real pedal's bounce must be measured at commissioning first.
4. **Gate, the table:** one test per row, plus every (state, event) pair not in the table doing nothing.
5. **Gate, exhaustive search** from the real `Gate.handle`, with time advanced in steps that straddle every deadline. In every reachable configuration:
   - `StartEngrave` is returned only for a clean `Pedal(UP)` in RELEASING inside the window (as built 2026-11-16; it was `Pedal(HOLD)` in HOLDING); RELEASING is entered only by a clean HOLD in HOLDING; HOLDING only by a clean DOWN in PREVIEW; PREVIEW only by a TAP in ARMED; ARMED only by an `Offer` in IDLE, or a local `Offer`;
   - no sequence without a TAP followed by a HOLD and then an UP reaches STARTING, whatever else it contains; as built, a release after the window yields nothing (P14), and a pedal that never comes up never fires (P15). Both searches (the gate test's and the model check's) include `Tick(stalled=True)` and `Pedal(SLOW)` in their alphabet, plus restricted alphabets (no UP after a HOLD, taps only, no tap), each of which yields no permit. **Not as built:** the chatter case of rule 10 (verifiers' v2-D5) is tested in `test_interlock_pedal.py` only, not in the pedal adversary or the gate search;
   - no sequence of events that the pedal did not cause reaches PREVIEW, HOLDING, STARTING or ENGRAVING from ARMED;
   - the job digest never changes between ARMED and SPENT;
   - after ENGRAVING or STARTING the gate reaches ARMED again only through `Detached` then a fresh `Attached` then an `Offer`, or through a local `Offer` (as built, also through `EngraveRefused` by row 24, which this line overlooked; the search allows that one way back);
   - as built (P13): after a Tick gap longer than `max_tick_gap_s` in STARTING or ENGRAVING, the gate never reaches ENGRAVING and no permit is redeemed until a new permit is issued; where the link may be sending, the stall also returns `StopLink` and SPENT; and ENGRAVING is entered only after a successful redeem;
   - every way out of PREVIEW, HOLDING, RELEASING, STARTING and ENGRAVING other than `EngraveStarted`, `EngraveFinished` and `Detached` returns `StopLink`, except the cancelled-hold rows (`hold_cancelled`, back to PREVIEW), which leave the preview running;
   - at most one permit is outstanding, and `redeem` succeeds at most once for it;
   - no engraving within `warmup_s` of `Attached`;
   - there is no dead end: from every state some sequence leads back to OFFLINE.
6. **Permits:** wrong digest, stale, replayed, forged nonce, redeemed in the wrong state, redeemed after a `Withdraw`, two permits from two runs.
7. **Configuration floors:** each one.
8. **A static check:** in the whole `laserstation` package, `Permit(` is constructed only inside `interlock/machine.py`.
