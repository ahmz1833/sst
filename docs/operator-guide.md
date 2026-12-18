# Webinar Live Captioning — Operator Guide

This guide covers setup, pre-flight verification, live operation (`start` / `clear` / `stop`), HTML subtitle color customization, and outage recovery for the live captioning CLI and GUI (`python -m captioner`). By default the captioner is OBS-agnostic and serves live HTML/SSE overlays; legacy OBS WebSocket v5 Text source integration is optional via `OBS_LEGACY_SUPPORT=true`.

---

## 1. Prerequisites & Environment

- **Python & `uv`**: Python `3.11`–`3.14` (`requires-python = ">=3.11,<3.15"`). On Linux, prefer system Python (`.python-version` = `3.14`) so Tkinter is built with Xft/Fontconfig for Persian fonts (`Vazirmatn`, `Noto Sans Arabic`) rather than `uv`'s standalone bitmap-only Tk build.
- **Audio driver**:
  - **Linux**: PortAudio (`libportaudio2`) with ALSA/PulseAudio/PipeWire loopback or monitor source.
  - **macOS**: CoreAudio with a virtual loopback device (e.g., BlackHole) for the mixed program bus.
  - **Windows**: WASAPI/MME loopback or virtual audio cable carrying the post-mute program speech mix.
- **OBS Studio**: OBS Studio **28 or later** (built-in OBS WebSocket v5 server).
- **Pinned dependencies** (managed in `pyproject.toml` and `uv.lock`):
  - `deepgram-sdk==7.21.0`
  - `obsws-python==1.8.1`
  - `sounddevice==0.5.6`

Install into a local `.venv` with `uv`:

```bash
uv sync
```

---

## 2. Credentials

Set these in your shell or place them in a local `.env` file in the working directory (copy `.env.example` to `.env` and never commit `.env`). The CLI loads `.env` automatically at startup without overriding already-exported shell variables:

```bash
export DEEPGRAM_API_KEY="<your-deepgram-api-key>"
export OBS_WEBSOCKET_PASSWORD="<your-obs-websocket-password>"
```

- `OPENROUTER_API_KEY` (only needed when using `--translate`): loaded from environment, `.env`, or a local `api` file (`KEY=VALUE` or bare `sk-or-...` key).
- `OBS_LEGACY_SUPPORT` (default `false`): set to `true` (or pass `--obs-legacy-support`) to enable legacy OBS WebSocket v5 Text source integration; `OBS_WEBSOCKET_PASSWORD` is only required when enabled.
- `devices` requires **no** credentials.
- `check` requires no Deepgram key (only `OPENROUTER_API_KEY` if `--translate` is passed, plus `OBS_WEBSOCKET_PASSWORD` if `OBS_LEGACY_SUPPORT=true`).
- `run` requires `DEEPGRAM_API_KEY`, plus `OPENROUTER_API_KEY` (when `--translate` is passed) and `OBS_WEBSOCKET_PASSWORD` (only when `OBS_LEGACY_SUPPORT=true`).

---

## 3. OBS Studio Setup

1. Open **Tools → WebSocket Server Settings** in OBS Studio 28+.
2. Enable **Enable WebSocket server** on port **`4455`** (default) and enable **Enable Authentication**. Copy the server password into `OBS_WEBSOCKET_PASSWORD`.
3. Create **one** standard Text source named **`Live Captions`** (Text GDI+ on Windows, Text FreeType 2 on Linux/macOS):
   - Uncheck **Read from file** (direct text mode is required; `check` and `run` will refuse file-backed sources).
   - Configure font, size, white text with dark outline or background box, alignment, and custom width in OBS.
   - Add that **existing** `Live Captions` source (via *Add Existing*) to every on-air scene so all scenes share one source.
4. Check placement on every scene against slides, speaker faces, and lower thirds, and verify legibility on a phone-sized attendee preview.

---

## 4. Audio Routing (Webinar Machine)

The captioner needs a **dedicated input** carrying **only the on-air speech mix** (host + remote panelists) **after** their production mute controls:

1. Run `uv run python -m captioner devices` to list hardware input IDs, **Output Monitors** (`monitor:@DEFAULT_MONITOR@` and per-speaker `.monitor` sinks), and **Application-Only** streams (`app:chrome`, `stream:<id>`).
2. Choose the source matching your call setup:
   - **Google Meet incoming speech only (Chrome only, ignores system notifications/other apps):** `--device app:chrome` (or select `[app:chrome]` in the GUI Device dropdown; automatically attaches when Chrome plays audio and re-attaches if a stream restarts). Note: `app:chrome` captures Chrome's playback output (remote participants), not your local mic.
   - **All speaker / headphone output:** `--device monitor:@DEFAULT_MONITOR@` (or a specific `monitor:<sink>.monitor`).
   - **Hardware/virtual speech mix bus (host mic + remote panelists):** `--device <ID_OR_NAME>`.
3. **Avoid double capture**: never capture a speaker from both a local mic and the mixed bus at the same time.
4. Keep backstage/off-air channels excluded from the captioner input device.
5. Verify routing privately without sending audio to Deepgram:

```bash
uv run python -m captioner check --device <ID_OR_NAME>
```

Watch the private level meter while speaking on the on-air mic and while muted:
- Speaking unmuted should show clear signal movement (typically `-30` to `-6` dBFS).
- Muting the production channel should drop the meter near `-96` dBFS (silence).

> **Production route note:** *Unverified until executed on the webinar machine.* Record the verified device ID/name and loopback bus name here after completing Section 6 checks on the webinar machine.

---

## 5. Operating Commands (GUI & CLI: Start, Clear, Stop)

### Desktop GUI (`gui`)

For point-and-click operation with live audio metering, English/Persian caption previews, and model selection:

```bash
uv run python -m captioner gui
```

You can also pass initial defaults such as `--device 19 --translate`. Use **Check Device & OBS (Private Meter)** before going live, **Start Live**, **Clear** (clears both English and Persian in OBS), and **Stop**.

### Start live captioning (CLI)

```bash
uv run python -m captioner run --device <ID_OR_NAME> --keyterms-file keyterms.example.txt
```

Useful optional flags:
- `--obs-host 127.0.0.1` / `--obs-port 4455` / `--obs-source "Live Captions"`
- `--line-width 42` (tune against the chosen OBS font and canvas resolution)
- `--hold-seconds 3.0` (caption hold duration after speech ends)
- `--inactivity-seconds 4.0` (fallback hold if no endpoint event arrives)
- `--block-ms 30` (20–40 ms capture block size)
- `--final-only` (disable interim updates and publish finalized segments only)

On startup, `run` completes all local preflight checks (credentials, audio device/format, keyterms file, OBS auth, Text source validation) and clears leftover OBS caption text **before** opening a billable Deepgram stream.

### Live English + Persian dual captions (`--translate`)

To show both English and Persian captions in OBS at the same time:

```bash
uv run python -m captioner run --device <ID_OR_NAME> --translate
```

- **OBS layout (`--translate-mode`)**:
  - `auto` *(default)*: uses `Live Captions FA` (`separate`) if that Text source exists in OBS, otherwise keeps English in `Live Captions` and serves Persian + Dual overlays via the local **OBS Browser Source** (`browser` mode).
  - `browser` *(recommended on Linux for crisp Persian typography)*: keeps English in `Live Captions` and serves live SSE-updated transparent HTML overlays using Chromium's native HarfBuzz + RTL `Vazirmatn` rendering:
    - **`http://127.0.0.1:8765/fa`** — Persian-only RTL overlay (use alongside `Live Captions`).
    - **`http://127.0.0.1:8765/`** — Bilingual stacked English (LTR) + Persian (RTL) overlay in one Browser Source.
    - In OBS Studio: **Sources → + → Browser**, set URL, Width `1600`, Height `260` (transparent background is built in).
  - `separate`: requires both `Live Captions` and `Live Captions FA` Text sources (select **Vazirmatn** or **Noto Sans Arabic** in OBS; `Text (FreeType 2)` is auto-shaped via `--obs-fa-shape auto`).
  - `combined`: always stacks English and Persian inside `--obs-source` (use a font with both Latin and Persian glyphs, such as `Vazirmatn` or `DejaVu Sans`).
- **Subtitle flow (`--translate-flow`)**:
  - `stream` *(default)*: YouTube-style flow—each newly translated sentence slides smoothly up from the bottom while previous complete sentences glide upward and dim slightly (no mid-sentence partial fragments).
  - `sentence`: traditional one-sentence-at-a-time replacement.
- **Model selection (`--translate-model` / `OPENROUTER_MODEL`)**:
  - Defaults to `google/gemini-2.5-flash-lite` (low-cost, fast). Override anytime with e.g. `--translate-model google/gemini-2.5-flash`.
- **Cost & credit behavior**:
  - Only finalized English clauses/utterances are translated (not noisy interim frames), keeping OpenRouter token usage minimal while preserving sentence context for accurate Persian grammar.
  - If OpenRouter returns `402` (credits exhausted) or `401` (invalid key), Persian translation disables cleanly while English captions keep running.

### Clear visible captions immediately

During `run`, type **`c`** (or **`clear`**) and press **Enter** in the operator console:
- Invalidates pending interim/timer updates.
- Sends a priority empty string `""` to OBS immediately.

### Mute for private discussion

Mute the host/panelist channels feeding the captioner's speech bus (or mute at the production mixer before the loopback bus). While muted and open, the client sends Deepgram `KeepAlive` messages automatically so the session stays ready without generating captions.

### Clean shutdown

Press **`Ctrl+C`** in the operator console:
1. Audio capture stops immediately.
2. Pending transcript updates are invalidated.
3. Deepgram receives `CloseStream` and closes cleanly.
4. A bounded final clear (`""`, up to 1.5 s) is sent to OBS before exiting.

---

## 6. Recovery Steps During Outages

### Deepgram connection drop
- **Automatic behavior:** Drops queued outage audio, resets the recognition session, clears any stale on-screen text, ignores late callbacks from the old connection, and reconnects with capped exponential backoff + jitter.
- **Auth errors (401/403):** Reported immediately without retrying. Check `DEEPGRAM_API_KEY` and restart.

### OBS WebSocket disconnect
- **Automatic behavior:** Speech recognition and display expiry timers keep running. The OBS writer reconnects independently, revalidates the `Live Captions` input, and publishes only the **current** display (including `""` if the caption already expired during the outage).
- **Manual operator fallback:** Because a disconnected helper cannot clear text already visible in OBS, click the **eye icon** on the `Live Captions` source in OBS to hide captions until the console logs `OBS reconnected and validated input`.

### Dropped audio / overload warnings
- If the console logs `Dropped ... audio block(s) due to backlog overflow`, audio blocks exceeded the ~500 ms capture backlog cap and the oldest audio was discarded. Reduce system CPU load or check USB/audio driver stability.

---

## 7. Verification Status & Production Rehearsal Checklist

### Verified offline (in this workspace)
- Deterministic caption state machine (`CaptionState`), 2-line wrapping, overlong tokens, duplicate/repeat handling, hold/inactivity expiry, stale timer/session rejection.
- Serialized `OBSWriter` coalescing (250 ms interims, priority finals/clears), stall handling (1 in-flight + 1 pending), reconnect sync, `overlay=True`, and file-backed/non-text rejection.
- Bounded audio queue overflow (`dropped_blocks` counter), device/format error reporting, Deepgram reconnect/keepalive/auth failure handling, preflight gating before Deepgram, and credential redaction in logs.

### Still requires the webinar machine or live rehearsal (Unverified)
1. **Webinar machine audio routing & hardware check:** Run `devices` and `check --device <id>` on the production machine to verify the actual post-mute speech bus, sample rate, and mute isolation.
2. **OBS local recording milestone:** Speak one sentence into the production OBS setup and verify `Live Captions` appears in a local OBS recording with preserved formatting.
3. **10-minute live rehearsal with host & remote panelists:** Test names, acronyms, numbers, slides, long answers, speaker handoffs, mute/unmute, scene changes, and a simulated disconnect.
4. **Attendee feed verification:** Check both the local recording and the attendee stream (especially if OBS Virtual Camera and audio travel separately).
5. **Acceptance targets to measure in rehearsal (all currently unverified):**
   - Timely captions: `<= 2.0 s` from audible onset to first readable words (`>= 95%` of sampled phrases).
   - Accuracy: `<= 5%` WER on clear single-speaker audio; track names/numbers/acronyms separately and tune keyterms file.
   - Readability: legible on a phone-sized attendee view across every scene, no clipped 3rd line or obscured slide footer.
   - Routing & recovery: each voice appears once, muted/backstage voices stay private, captions recover and expired text stays cleared after a disconnect.
