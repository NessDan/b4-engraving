# Contract: the web page (`laserstation.web`, `webd`, `webdemo`)

## In short

- Runs alongside `stationd` as `laser-web` (`python -m laserstation.webd`), user `laserweb`, on the local network with **no USB or GPIO access**. Its systemd unit (`deploy/laser-web.service`) gives it no devices, hides the station's database from it, and allows only loopback, link-local, RFC1918 private ranges, IPv6 unique-local, and Tailscale (`100.64.0.0/10`).
- Reaches the station only through `spool.py` and read-only status/config files. Only the physical foot pedal at the machine can make the laser emit: nothing the web UI writes or calls can arm, fire, or emit.
- Phones and laptops make a design on the work area in the browser (text, shapes, stamps, drawing, imported SVGs), preview and queue jobs with configurable material presets, multi-pass settings, test grids, and F-theta lens profiles, save/reopen designs, and follow the station live.

## What it reads and writes

| | How | What |
|---|---|---|
| Writes | `Spool.write_job` | A job: id `web-YYYYMMDD-HHMMSS-` + 6 hex, attempt 1 (raised by "engrave again"), kind `order`, order ref `web`, a label of 1 to 80 printable ASCII characters, a material, and a profile file the child process has already passed through `parse_profile_svg` with the station's own face and window |
| | `Spool.write_cancel` | A cancel for one of its own jobs that has not finished |
| | `Spool.write_preview_settings` | Non-emitting live red-preview settings (`spool/state/preview.json`) |
| | `Spool.write_cor_blob` | Content-addressed binary `.cor` lens correction file (`spool/state/cor-<sha256>.cor`) |
| | `Spool.write_lens_settings` | Active lens & galvo field profile override (`spool/state/lens.json`) |
| | `Spool.write_ack` | An acknowledgement, only for events of jobs whose id starts `web-`, and only after the event is in the page's own database |
| Reads | `Spool.read_status` | The station's state in the device API's words, and `have`, every unfinished spool job with its state |
| | `Spool.read_events` | The outbox, 200 events at a time |
| | the inbox | Whether its own job's file is still waiting there (`os.path.lexists`) |
| | `/run/laser-station/status.json` | The station's own status file, which everyone on the Pi may read: the real mode, the full sentence, the problem's detail, progress and time left, the job it shows even when made at the station |
| | `/run/laser-netsetup/status.json` | Optional read-only Wi-Fi / hotspot status file written by `laser-netsetup` (capped at 16 KB, ignored if absent or corrupt): `mode`, `ssid`, `ip4`, `hostname`, `lan_url`, `connection` |
| | `station.toml` | A private copy systemd makes at every start (`LoadCredential`); elsewhere the path in `web.toml`. Read leniently with `tomllib`: materials, the face and window, the field, the plan limits, the commissioning record |

It never deletes anything in the spool, never opens the journal, `/var/lib/laser-station` or the command table, and has no route that could arm or fire (a test reads every route). It needs the spool's top folder to exist; the six folders are the station's (tmpfiles).

## How the page follows a job

| Stage | From |
|---|---|
| sent | The page wrote the file; it is still in the inbox |
| taken | The file is gone; no word yet |
| received, started | The station's events |
| queued, ready, previewing, marking | `have` in the spool's status |
| done, rejected, failed, cancelled, interrupted | The station's event, with its own sentence |
| lost | Taken 120 s ago with no event and no `have`, while the station runs |
| finished | Was in `have`, gone for 60 s without a result |

A result the station gave is never replaced; an inferred one gives way to any later news; after `started` only a result moves the job. The run folder's file wins when fresh, else the spool's.

**Fresh or not.** The station rewrites both status files at least every 5 s. A file counts as fresh only while the page has seen it change (a new file, time or size) within the last 20 s, on the page's own monotonic clock; at first sight, when the page has just started, a file 0 to 20 s old by the wall clock counts as just changed. The Pi has no clock battery, so the wall clock alone could make an old file look new (dated in the future after a power cut, or a clock that stepped back). Neither file fresh: "The station is not running.", and nothing is inferred from what is missing. When following the station itself fails for 10 s, the page says "The page cannot read the station's status right now." instead of showing its last view.

## The page and its API

- Python's `http.server`, HTTP/1.0, at most 32 requests at once, 30 s each. JSON under `/api/v1`; the page is plain HTML, CSS and JavaScript with no build step.
- **Every request:** the Host must be an IP address, `localhost`, a name ending in `.local` or one in `allowed_hosts` (else 421, against DNS rebinding). A POST needs `X-Laserweb: 1` and, when the browser sends one, the page's own Origin (else 403).
- **Studio access (optional password):** `require_password` defaults to `true`, letting the owner choose on first boot (in the browser via `POST /api/v1/password`, via the Wi-Fi setup portal, or over SSH via `webd set-password` / `webd clear-password`) between passwordless LAN access (`auth_mode = "none"`) for trusted home Wi-Fi and a salted scrypt studio password (`auth_mode = "password"`) for shared networks. Until configured, protected routes return 503 and the browser shows the first-boot studio access chooser. Setting `require_password = false` in `web.toml` disables password enforcement and `POST /api/v1/password` (`auth_mode = "config_off"`) on any listen address. Sessions live in memory (a week unused, a month in all, and until restart or password change) in an `HttpOnly; SameSite=Strict` cookie. Password checks run one at a time (each takes 16 MiB of scrypt memory), and five wrong passwords in a minute lock login and password-change verification for a minute, for every device at once. Plain HTTP on the home network; remote use goes through Tailscale, never a port forward.
- **Limits:** uploads and `designs/check` bodies at most 5,000,000 bytes; a body that saves a design at most 1,100,000 bytes; any other JSON at most 64 KB; a design (the editor's JSON, compact) at most 1,000,000 bytes; one conversion at a time; no new job while 20 job files wait in the inbox; the same preview cannot be queued twice within 5 s. The page keeps at most 50 uploads and 100 checked placements, the newest by the order of adding (the SD card is the station journal's too); queued jobs and their artwork are kept, and the editor's design of the newest 200 jobs (an older job stays, without its design, so it can no longer be opened in the editor); at most 100 saved designs, and a new one is refused while 100 are kept ("The page keeps at most 100 designs: delete one first.", 409). The 30 s timeout is per read of a request, not for the whole request.
- **Artwork never runs as script:** the original and the queued artwork are served as SVG under `Content-Security-Policy: sandbox`; the page shows them only through `<img>` and `<image>`, draws the converted shape with DOM calls, and never writes HTML from data (tested).
- **A material must be calibrated to queue** (the station holds spool jobs on an uncalibrated one); checking and the estimate work on any.
- **Static files:** `GET /static/{name}` serves a file directly in `static/` whose name matches `[a-z0-9][a-z0-9-]*\.(html|js|css|json)`, and `GET /static/fonts/{font}` a file in `static/fonts/` (the fonts, each family's licence `OFL-<Family>.txt` (Plex Mono's is `OFL.txt`), `fonts.json`, `samples.json`, `SOURCES.txt` and `line.json`) matching `[A-Za-z0-9][A-Za-z0-9-]*\.(ttf|json|txt)`. The name must also appear, exactly, in that folder's own listing, so Windows' case-insensitive names and device names (`con.js`) are never served. Nothing else, and no path leaves the folder. Types: `text/html`, `text/javascript`, `text/css`, `application/json`, `font/ttf`, `text/plain`. Every file has the page's policy (`img-src 'self' blob: data:`, scripts and styles only from the page itself), `nosniff` and an `ETag` (`If-None-Match` answers 304). `HEAD` works on every `GET` route.

### Every route (`ROUTES` in `server.py`; a test reads it)

Every route passes the Host check; every POST needs `X-Laserweb: 1` and the page's own Origin; every route outside the public auth/static set needs a live session when a studio password is active (or returns 503 before studio access is configured). None starts, arms, or fires the laser.

| Route | What it does |
|---|---|
| `GET /` | The page (`index.html`) |
| `GET /static/{name}` | A script, the stylesheet or a JSON file of the page |
| `GET /static/fonts/{font}` | A font file, its licence or a font list |
| `GET /api/v1/health` | `{ok, version}` |
| `GET /api/v1/session` | Studio access mode (`auth_mode`), whether login is needed, configured, password set, and session valid |
| `POST /api/v1/login` | Checks the password, sets the session cookie |
| `POST /api/v1/logout` | Ends the session |
| `POST /api/v1/password` | Configures first-boot studio access (`"none"` or `"password"`), or updates/disables the password (requires a valid session and `current_password` whenever a password is active) |
| `GET /api/v1/status` | The station's view, the materials, the face, and the newest 100 jobs (each with `has_design`, never the design) |
| `GET /api/v1/setup` | The station's settings, web access settings (`web.auth_mode`), and optional live network status (`network`), read-only |
| `GET /api/v1/lenses` | Built-in and custom F-theta lens & galvo profiles, active lens id, and `.cor` status |
| `POST /api/v1/lenses/select` | Activates a lens profile after 3-step confirmation (`confirmed_steps == 3` and `typed_width`) |
| `POST /api/v1/lenses` | Creates a custom lens profile |
| `POST /api/v1/lenses/{lens}` | Updates a lens profile (requires 3-step confirmation if it is the active lens) |
| `POST /api/v1/lenses/{lens}/reset` | Resets an edited built-in lens profile back to defaults (requires 3-step confirmation if active) |
| `POST /api/v1/lenses/{lens}/delete` | Deletes an inactive custom lens profile |
| `POST /api/v1/lenses/{lens}/cor` | Uploads and validates a binary `.cor` correction file into `spool/state/cor-<sha256>.cor` |
| `POST /api/v1/uploads` | Keeps an SVG (body up to 5,000,000 bytes) after the child inspected it: its size and colours |
| `GET /api/v1/uploads/{upload}/original.svg` | The upload as sent, sandboxed |
| `POST /api/v1/uploads/{upload}/check` | Converts an upload at a placement (the old form's route; the page no longer uses it) |
| `POST /api/v1/designs/check` | Converts the editor's composed SVG; keeps it as an upload and a check, with the design when one is sent |
| `GET /api/v1/designs` | Saved designs, newest first: `{designs: [{id, name, bytes}]}`, without bodies |
| `POST /api/v1/designs` | Saves `{name, design}`: `{id}` |
| `GET /api/v1/designs/{design}` | `{id, name, design}` |
| `POST /api/v1/designs/{design}` | Renames (`name`), overwrites (`design`) or both |
| `POST /api/v1/designs/{design}/delete` | Deletes a saved design |
| `POST /api/v1/jobs` | Queues a checked preview: writes the job file to the spool |
| `POST /api/v1/jobs/{job}/{attempt}/cancel` | Writes a cancel for a job that has not finished |
| `GET /api/v1/jobs/{job}/{attempt}/design` | `{design}` kept with a job, or 404 "No design is kept with this job." |
| `POST /api/v1/jobs/{job}/again` | Queues a finished job again as the next attempt, with the same artwork and design |
| `GET /api/v1/artwork/{sha256}.svg` | A queued job's artwork, sandboxed |

- **`POST /api/v1/designs/check`** takes `{svg, name, material, colours, design?}` (a body up to 5,000,000 bytes) and converts the SVG once at the face's own size, centred, unturned. Not refused: the SVG is kept as an upload and the result as a check, and the answer carries `sha256` (what `POST /api/v1/jobs` takes), `upload_id`, `paths`, `ignored`, `bounds_mm`, `estimate_s`. Refused: `sha256` is null and `refusal` is the converter's sentence. `design` is the editor's JSON. A good one (an object with an `objects` list, at most 1,000,000 bytes as compact JSON, no NaN, valid Unicode) is kept inside the check's placement under `design`. `queue()` takes it out of the check and keeps it with the job in its own table, `job_designs` (one row per job and attempt), never in the job's placement; "engrave again" copies it to the new attempt. A larger or malformed one is not an error: the check goes on and the design is not kept. The design never reaches the spool: the job file holds the converted artwork only (tested).

## The editor

The Design section is the editor (`editor.js`, with `font.js`, `stamps.js`, `pattern.js`, `starters.js`; how it was designed and built: `../2026-11-22-web-station-editor-design.md`).

- **What it makes:** text (in eleven open-licence families: Cantarell and Varela Round (sans), Bebas Neue and Stardos Stencil (display), Crimson Text, Cinzel and Arvo (serif), Pinyon Script, Kaushan Script and Patrick Hand (script), and IBM Plex Mono, bold where the family has it; or Line, the station's own single-stroke letters; with a curve, letter spacing and alignment), eight shapes, 32 stamps in three groups, a stamp pattern, freehand drawing, and imported SVGs. Four starters (Text, Title and subtitle, Monogram, Border) fill an empty work area in one tap.
- **Handling** (round I): a small thing gets a roomier selection box (never under 56 px across), whose corner handles are hit outwards from the box, so a drag that starts on the thing always moves it. Exact has a Turn stepper (whole 15° steps), Flip horizontally and vertically (`flipX`, `flipY` on the object), Align to the engrave area (left, centre, right, top, middle, bottom) and a 5 mm grid; with the grid on, a drag puts the centre on whole millimetres unless a guide snaps. The grid is kept in this browser (`laserweb-grid`), never in the design.
- **Zoom** from 1x to 6x: the + button, Ctrl and the wheel, or two fingers on the empty work area (also while drawing, which then draws nothing). Zoomed, a drag on the empty work area or the arrow keys (nothing selected) pan; Fit goes back to 1x, and so does opening a design. Handles, the knob, guides and snapping keep their size on screen. Zoom is a view: not in the design, Undo or storage.
- **A rough time** "≈ N s" beside the primary button, from a picture of the design and the material's passes (`GET /api/v1/setup`, read when the materials change); nothing is asked of the server while editing. It shows nothing for what it cannot judge, for nothing drawn and for anything outside the engrave area, and warns over `plan_limits.max_seconds`. Preview's figure is the station planner's.
- **Fonts** are given up after 12 s for all the files together; the page then says the lettering did not load and offers Retry.
- **Text becomes outlines in the browser** (`font.js` reads the TrueType files; Line text becomes round-capped strokes). No `<text>` ever reaches the server.
- **One SVG, converted once.** The page composes the whole design into one SVG at the face's size (`LaserEditor.compose`) and sends it to `designs/check`; the server converts it once, in the child, exactly as an upload. An imported SVG is uploaded first, so the server's refusals show when it is added; it is nested in the composed file as it is.
- **The preview is the converted shape:** the paths the converter returned, drawn on the work area. They are what the station would mark. Queue sends that check's `sha256`; any edit, or a change of material, needs a new preview.
- The design in progress is kept in the browser's `localStorage`; a reload keeps it. An import whose upload the Pi no longer keeps is taken off the work area with a toast. A browser that cannot keep it (private window, full storage) says so once.
- **A design from anywhere is untrusted** (this browser's storage, a saved design, a job's design): `LaserEditor.validate` (Node-tested) leaves out and counts any object whose type or shape kind is unknown, whose text or file is not a string, or whose `upload_id` is not `u` + 16 hex digits (the only form ever put into a URL); a stamp the page no longer offers is left out and counted apart, and a text naming a font the station does not have is kept in Plex Mono and counted; the page says each in one sentence; numbers are bounded (positions within ±1,000 mm, sizes up to 1,000 mm, text up to 200 characters, a drawing up to 10,000 points); ids are kept when plain and unique. A damaged one loads nothing and the page says so; a saved or job design that cannot be read leaves the work area as it was.
- **Limits in the page:** at most 300 things on the work area (a pattern is at most 150; one that would pass 300 is refused with a sentence); the designs/check body is measured before sending and a design over the server's 5,000,000 bytes is refused with a sentence; Undo keeps 100 steps and about 20 million characters at most. Every request gives up with "The page cannot reach the Pi." (the status after 10 s, uploads and checks after 120 s, the rest after 30 s), so no busy state waits for ever.
- **The label** sent with a job is the label field, or the first text, made plain ASCII by `LaserEditor.asciiLabel`: accents come off ("José ★" gives "Jose"), ß, æ, ø, œ and ł are spelt out, anything else is dropped, at most 80 characters; "design" when nothing is left.

## Saved designs and reopening a job

- **Saved designs** are kept by the page's own database (`web.db`, table `designs`: id `d` + 16 hex, name, the design's JSON, in the order of adding; made with `CREATE TABLE IF NOT EXISTS`, so an older database gains it on open; pruning never touches it). A name is 1 to 80 printable characters (accents allowed; trimmed). The Designs button in the Design card opens a sheet: save the design under a name filled from the label, and every saved design as a row with a small picture (composed in the browser, shown through a `blob:` URL that is let go when the sheet closes), its name, and Open, Rename, Delete. The queued card offers "Save this design" too. They are kept on the Pi, so every phone and laptop sees the same list.
- **Reopening a job:** a job queued from the editor keeps its design; History and Waiting cards of such jobs offer "Open in editor".
- **Replacing** a design that is on the work area asks first, in a small confirm sheet ("Replace the design on the work area?" Replace / Keep); Delete asks in the same sheet. Never `window.confirm`. Opening a design clears Undo.
- The job list in the status leaves the design out: it reads only the jobs' plain columns, and `has_design` is whether `job_designs` has a row for the job, so the 1.5 s poll never reads a design. Only the newest 200 jobs keep their design. A database from before 2026-11-22 kept the design inside the job's placement; opening the store moves it into `job_designs` (tested).

## Converting an upload

In a child process (`web.child`), one at a time, 60 s at most, its address space capped at 800 MB on Linux (not measured on the Pi):
1. **Inspect:** the natural size at 96 px to the inch (`width`/`height`, else the `viewBox` as px; percent refused) and every paint colour. The colours are found by converting a copy with a 1 mm black square drawn first, then reading `normalize`'s report (owed: a public colour scan in `normalize`).
2. **Place:** the upload's own root becomes a nested `<svg>` of the chosen size, centred and turned on the face (spike and tests: 0°, 90° and 30° land where asked).
3. **Convert** with `normalize_svg` in the chosen colours (default: every colour but those with all channels at or above `0xe6`; white drawn over engraved paint cuts it out, as a browser shows), **check** with `parse_profile_svg`, **estimate** with `make_plan`. Every refusal is that code's own sentence.

## The demo

`python -m laserstation.webdemo` runs the real `stationd` in simulated mode (USB forbidden, a temporary folder, gold and black marked calibrated, a 10 s warm-up) beside `webd` on 127.0.0.1 without a password. Its terminal is the machine: `on`, `off`, `tap`, `hold`, `render`, `status`, `quit` become `laserctl sim` commands (the simulated pedal stays in the terminal). When standard input ends it prints the `laserctl` commands and runs until Ctrl-C or TERM; it always stops both children.

## Known notes

- Progress while engraving updates every 5 s (the station's status-file cadence), and the planner's rough time estimate excludes controller delays.
- Times on the page come from the Pi's clock; ordering never relies on wall clock time.
- Line lettering has capitals only (single-stroke vector font).
- The page's Check runs the planner, not the station's compiler; compiler-only refusals (such as a design too small for the red box) return as a job failure with the station's message.

## Tests

Quick run: `pytest tests/web -m "not slow"`. Covers the process/import boundary (`test_web_isolation.py`), `web.toml` and lenient `station.toml` loading, spool tracker, converter child, auth, HTTP/JSON routes, lens profiles, saved designs, and Node checks on the browser scripts (`test_web_js.py`).
