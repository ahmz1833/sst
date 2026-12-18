# Setup Guide — Live English & Persian Webinar Captioner

> **Persian version / نسخه فارسی:** [راهنمای نصب و راه‌اندازی (فارسی)](setup-fa.md)

This guide walks through installing the tool, configuring the HTML subtitle overlay (works with any browser, OBS, vMix, Streamlabs, or screen capture), setting up audio routing (including Chrome/Google Meet or speaker output), adding API credentials, customizing subtitle colors, and running your first live captioning session.

---

## 1. Prerequisites

| Component | Requirement | Notes |
| --- | --- | --- |
| **Python** | `3.11` – `3.14` | On Linux, use a Python build with Xft/Fontconfig Tk support (system Python `3.14` is configured in `.python-version`) so Persian renders cleanly in the GUI. |
| **`uv`** | Latest (`0.13+`) | Manages virtual environments and pinned dependencies (`uv.lock`). |
| **Display / Broadcast tool** | Any modern browser or Browser Source (OBS, vMix, Streamlabs, Wirecast, etc.) | OBS Studio is **not required** by default. Optional legacy OBS WebSocket v5 Text source support can be enabled via `OBS_LEGACY_SUPPORT=true`. |
| **Audio drivers** | Linux: `libportaudio2` + PipeWire/PulseAudio (`pactl`, `parec`)<br>Windows: PortAudio (bundled in wheel) + VB-Cable / Stereo Mix<br>macOS: PortAudio + virtual loopback (e.g., BlackHole) | `pactl` + `parec` enable Linux output-monitor (`monitor:...`) and Chrome-only (`app:chrome`) capture. |
| **Persian font** | `Vazirmatn` (recommended) or `Noto Sans Arabic` | Used by the HTML subtitle overlay and Tkinter GUI preview. |

---

## 2. Install Dependencies

From the repository root:

```bash
uv sync
```

This creates `.venv/` and installs all pinned dependencies (`deepgram-sdk==7.21.0`, `obsws-python==1.8.1`, `sounddevice==0.5.6`, `httpx==0.29.0`, `arabic-reshaper==3.1.0`, `python-bidi==0.6.12`, and `pytest==9.2.0`).

---

## 3. Configure Credentials

Copy `.env.example` to `.env` (`.env` and `api` are already in `.gitignore` and must never be committed):

```bash
cp .env.example .env
```

Edit `.env` with your keys:

```dotenv
DEEPGRAM_API_KEY=your_deepgram_api_key
OPENROUTER_API_KEY=your_openrouter_api_key
```

Notes:
- `OPENROUTER_API_KEY` is only needed when enabling Persian translation (`--translate`).
- `OBS_WEBSOCKET_PASSWORD` is **not needed** unless you opt into legacy OBS WebSocket Text sources with `OBS_LEGACY_SUPPORT=true`.
- The CLI and GUI automatically load `.env` (and also accept `OPENROUTER_API_KEY` from a local `api` file) without overwriting variables already exported in your shell.
- Optional HTML subtitle color overrides in `.env`: `SUBTITLE_PRESET`, `SUBTITLE_PAGE_BG`, `SUBTITLE_CARD_BG`, `SUBTITLE_CARD_BORDER`, `SUBTITLE_EN_COLOR`, `SUBTITLE_EN_INTERIM_COLOR`, `SUBTITLE_EN_ACTIVE_COLOR`, `SUBTITLE_FA_COLOR`, `SUBTITLE_SHADOW_COLOR`.

---

## 4. HTML Subtitle Overlay & Colors (Default, OBS-Agnostic)

The captioner runs a local HTTP + SSE overlay server (default port `8765`) with three views:
- **`http://127.0.0.1:8765/`** — Bilingual overlay showing **both** English (top, LTR) and Persian (bottom, RTL).
- **`http://127.0.0.1:8765/en`** — English-only HTML overlay.
- **`http://127.0.0.1:8765/fa`** — Persian-only RTL overlay (`Vazirmatn`).

Open any URL in a regular browser window, a Browser Source (OBS, vMix, Streamlabs, Wirecast — e.g. Width `1600`, Height `260`), or a window capture with a chroma-key background (`--subtitle-preset chroma-green` or `SUBTITLE_PAGE_BG=#00b140`).

You can configure colors via:
1. **GUI:** Use the **HTML Subtitle Colors** card (presets + live color pickers updated over SSE without reloading).
2. **CLI / `.env`:** `--subtitle-preset` (`dark`, `light`, `high-contrast`, `transparent`, `chroma-green`) or individual `--subtitle-*` / `SUBTITLE_*` options (`page-bg`, `card-bg`, `card-border`, `en-color`, `en-interim-color`, `en-active-color`, `fa-color`, `shadow-color`).
3. **URL query parameters:** e.g. `http://127.0.0.1:8765/?page_bg=00b140&en_color=ffffff&fa_color=ffd700&card_bg=rgba(0,0,0,0.8)`.

### Optional: Legacy OBS WebSocket v5 Text Sources (`OBS_LEGACY_SUPPORT=true`)
If you specifically want to push text directly into OBS Text sources over OBS WebSocket v5:
1. Set `OBS_LEGACY_SUPPORT=true` and `OBS_WEBSOCKET_PASSWORD=...` in `.env` (or pass `--obs-legacy-support`).
2. In OBS Studio 28+, enable **Tools → WebSocket Server Settings** (port `4455`, with authentication).
3. Create a Text source named **`Live Captions`** (and optionally **`Live Captions FA`** for `--translate-mode separate`) with **`Read from file` unchecked**.

---

## 5. Audio Routing & Preflight Check

List all available microphones, speaker output monitors, and active application streams (no credentials required):

```bash
uv run python -m captioner devices
```

Pick the source matching your setup:
- **Google Meet in Chrome only (Linux):** `--device app:chrome`
  - Captures Chrome's playback stream (remote speakers in Google Meet) and ignores system notification sounds or other apps. Automatically attaches when Chrome starts playing audio and re-attaches if streams restart.
- **Speaker / headphone output (Linux):** `--device monitor:@DEFAULT_MONITOR@` (or a specific `monitor:<sink>.monitor`).
- **Combined host + panelist speech mix (recommended for full webinar):** `--device <ID_OR_NAME>` pointing to your post-mute mixer bus or virtual loopback cable (on Windows, route Chrome/Meet through **VB-Cable** or **Stereo Mix** and select that input ID).

Run a private preflight check and audio meter **without** calling Deepgram or OpenRouter:

```bash
uv run python -m captioner check --device app:chrome --translate
```

Speak or play test audio and verify the level meter moves cleanly (`-30` to `-6` dBFS) and drops near `-96` dBFS when muted.

---

## 6. Run Live Captions (GUI or CLI)

### Option A: Desktop GUI Control Room
```bash
uv run python -m captioner gui
```
1. Select your **Device** (or type `app:chrome` / `monitor:@DEFAULT_MONITOR@`).
2. Optionally browse for a **Keyterms** file (`keyterms.example.txt`) containing webinar names, acronyms, and jargon.
3. Check **Enable simultaneous English → Persian captions** if translating, and pick or type any OpenRouter model (default: `google/gemini-2.5-flash-lite`). You can choose **Flow**: `stream` (YouTube-style upward sliding animation, default) or `sentence` (one sentence at a time).
4. Click **Check Device & OBS (Private Meter)** to verify OBS + audio before going live.
5. Click **▶ Start Live**. Use **✕ Clear** to wipe visible captions anytime and **■ Stop** when done.

### Option B: CLI
```bash
uv run python -m captioner run \
  --device app:chrome \
  --keyterms-file keyterms.example.txt \
  --translate \
  --translate-model google/gemini-2.5-flash-lite
```

- Press **`c` + Enter** (Linux/macOS terminal) to clear visible captions immediately.
- Press **`Ctrl+C`** for clean shutdown (stops capture, sends `CloseStream` to Deepgram, stops the browser overlay, and clears OBS text within 1.5 s).

---

## 7. Troubleshooting

- **Persian letters show as rectangles (`□□□`) in OBS Text source:** You are using a Latin-only font in OBS `Text (FreeType 2)`. Switch to the **Browser Source** (`http://127.0.0.1:8765/fa`) or set the OBS Text source font to `Vazirmatn` / `Noto Sans Arabic`.
- **Persian letters look separated or slightly off in OBS Text source:** Use the **Browser Source** (`--translate-mode browser` or `auto` without `Live Captions FA`) so Chromium's native HarfBuzz/RTL engine renders `Vazirmatn`.
- **`OpenRouter credits exhausted (402)` or `401`:** Translation disables cleanly without interrupting live English captions. Top up OpenRouter credits or update `OPENROUTER_API_KEY`.
- **OBS WebSocket disconnects mid-webinar:** Recognition continues and OBS auto-reconnects; while disconnected, hide the `Live Captions` eye icon in OBS if stale text needs to be hidden manually.
- **Further operational details:** See [Operator Guide](operator-guide.md).
