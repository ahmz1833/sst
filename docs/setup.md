# Setup Guide — Live English & Persian Webinar Captioner

> **Persian version / نسخه فارسی:** [راهنمای نصب و راه‌اندازی (فارسی)](setup-fa.md)

This guide walks through installing the tool, configuring OBS Studio, setting up audio routing (including Chrome/Google Meet or speaker output), adding API credentials, and running your first live captioning session.

---

## 1. Prerequisites

| Component | Requirement | Notes |
| --- | --- | --- |
| **Python** | `3.11` – `3.14` | On Linux, use a Python build with Xft/Fontconfig Tk support (system Python `3.14` is configured in `.python-version`) so Persian renders cleanly in the GUI. |
| **`uv`** | Latest (`0.13+`) | Manages virtual environments and pinned dependencies (`uv.lock`). |
| **OBS Studio** | **28 or later** | Built-in OBS WebSocket v5 server is required. |
| **Audio drivers** | Linux: `libportaudio2` + PipeWire/PulseAudio (`pactl`, `parec`)<br>Windows: PortAudio (bundled in wheel) + VB-Cable / Stereo Mix<br>macOS: PortAudio + virtual loopback (e.g., BlackHole) | `pactl` + `parec` enable Linux output-monitor (`monitor:...`) and Chrome-only (`app:chrome`) capture. |
| **Persian font** | `Vazirmatn` (recommended) or `Noto Sans Arabic` | Used by the OBS Browser Source and Tkinter GUI preview. |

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
OBS_WEBSOCKET_PASSWORD=your_obs_websocket_password
OPENROUTER_API_KEY=your_openrouter_api_key
```

Notes:
- `OPENROUTER_API_KEY` is only needed when enabling Persian translation (`--translate`).
- The CLI and GUI automatically load `.env` (and also accept `OPENROUTER_API_KEY` from a local `api` file) without overwriting variables already exported in your shell.
- Optional defaults you can also set in `.env`: `OBS_WEBSOCKET_HOST=127.0.0.1`, `OBS_WEBSOCKET_PORT=4455`, `OBS_CAPTION_SOURCE=Live Captions`, `OBS_TRANSLATION_SOURCE=Live Captions FA`, `OPENROUTER_MODEL=google/gemini-2.5-flash-lite`.

---

## 4. Configure OBS Studio

### A. Enable OBS WebSocket v5
1. In OBS Studio 28+, open **Tools → WebSocket Server Settings**.
2. Check **Enable WebSocket server** (default port `4455`).
3. Check **Enable Authentication** and set the password matching `OBS_WEBSOCKET_PASSWORD`.

### B. English Text Source (`Live Captions`)
1. In OBS **Sources**, click **+** → **Text (FreeType 2)** on Linux/macOS (or **Text (GDI+)** on Windows) and name it **`Live Captions`**.
2. **Uncheck `Read from file`** (direct text mode is required; preflight rejects file-backed sources).
3. Style it in OBS (recommended: white text, dark background/outline, lower-third placement, custom width).
4. On any additional on-air scenes, choose **Add Existing → Live Captions** so every scene shares the same source.

### C. Persian / Bilingual Browser Source (Recommended on Linux)
OBS Studio's Linux `Text (FreeType 2)` plugin lacks full HarfBuzz/RTL shaping. For crisp Persian (`Vazirmatn`) captions:

1. In OBS **Sources**, click **+** → **Browser**.
2. Set the URL to one of:
   - **`http://127.0.0.1:8765/fa`** — Persian-only RTL overlay (use alongside your `Live Captions` English Text source).
   - **`http://127.0.0.1:8765/`** — Bilingual overlay showing **both** English (top, LTR) and Persian (bottom, RTL) together.
3. Set **Width** to `1600` and **Height** to `260` (transparent background is built in).
4. Add this existing Browser source to each on-air scene.

*(Alternative if you prefer two OBS Text sources instead of a Browser source: create a second Text source named `Live Captions FA`, uncheck `Read from file`, set its font to **`Vazirmatn`** or **`Noto Sans Arabic`**, and run with `--translate-mode separate`.)*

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
