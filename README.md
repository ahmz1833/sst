# Live Webinar Captioner

Local Python CLI and Tkinter desktop control room that captures live speech via `sounddevice` or PulseAudio/PipeWire, streams audio to Deepgram Nova-3 (`en`, `linear16`), optionally translates to Persian via OpenRouter, and serves an **OBS-agnostic HTML/SSE live subtitle overlay** usable in any browser window, browser source (OBS, vMix, Streamlabs, Wirecast), or screen/chroma-key capture.

Optional legacy OBS WebSocket v5 Text source support can still be enabled via `OBS_LEGACY_SUPPORT=true` (disabled by default).

## Quickstart

1. Install dependencies using `uv` (requires Python 3.11–3.14 and PortAudio):

```bash
uv sync
```

2. Set credentials in a local `.env` file (auto-loaded from the current directory, without overwriting exported shell vars; see [`.env.example`](.env.example)) or export them in your shell (never commit real secrets):

```bash
export DEEPGRAM_API_KEY="your_deepgram_api_key_here"
# Optional: only needed when using --translate
export OPENROUTER_API_KEY="your_openrouter_api_key_here"
```

3. List audio inputs, speaker output monitors, and active application streams (no credentials needed):

```bash
uv run python -m captioner devices
```

You can pass a hardware input ID (e.g. `19`), an output speaker monitor (`monitor:@DEFAULT_MONITOR@`), or an application-only source such as Google Chrome / Meet (`app:chrome`).

4. Validate audio device and configuration privately (no Deepgram or OBS required):

```bash
uv run python -m captioner check --device <ID_OR_NAME>
```

5. Start live captioning (with optional Nova-3 keyterms file):

```bash
uv run python -m captioner run --device <ID_OR_NAME> --keyterms-file keyterms.example.txt
```

6. Open the live HTML subtitle overlay in any browser or streaming tool's Browser Source:
- `http://127.0.0.1:8765/` — Dual English + Persian overlay
- `http://127.0.0.1:8765/en` — English-only HTML overlay (styles via `--browser-en-style`: `combined`, `broadcast`, `word-reveal`, `utterance`)
- `http://127.0.0.1:8765/fa` — Persian RTL overlay (`Vazirmatn`)

7. Optional: show **both English and Persian captions simultaneously** via OpenRouter (defaults to `google/gemini-2.5-flash-lite`, reading `OPENROUTER_API_KEY` from `.env`, `api`, or environment):

```bash
uv run python -m captioner run --device <ID_OR_NAME> --translate \
  --translate-model google/gemini-2.5-flash-lite
```

8. **Customize HTML subtitle colors** (via CLI flags, `.env` `SUBTITLE_*` variables, GUI color pickers/presets, or per-view URL query parameters):

```bash
# Built-in presets: dark (default), light, high-contrast, transparent, chroma-green
uv run python -m captioner run --device <ID_OR_NAME> --translate \
  --subtitle-preset chroma-green

# Custom CSS colors (hex, rgb/rgba, hsl/hsla, named CSS colors, or transparent)
uv run python -m captioner run --device <ID_OR_NAME> --translate \
  --subtitle-page-bg transparent \
  --subtitle-card-bg "rgba(10, 14, 24, 0.9)" \
  --subtitle-card-border "rgba(255, 255, 255, 0.2)" \
  --subtitle-en-color "#ffffff" \
  --subtitle-en-interim-color "#cbd5e1" \
  --subtitle-en-active-color "#38bdf8" \
  --subtitle-fa-color "#fde047" \
  --subtitle-shadow-color "rgba(0, 0, 0, 0.85)"
```

Per-view URL overrides also work directly in the browser address bar (no `#` encoding needed for hex):
```text
http://127.0.0.1:8765/?page_bg=00b140&en_color=ffffff&fa_color=ffd700&card_bg=rgba(0,0,0,0.8)
```

You can also adjust **text justification, direction, and box placement** live in the GUI (**HTML Subtitle Text Layout** card), via CLI flags (`--subtitle-en-align`, `--subtitle-en-dir`, `--subtitle-fa-align`, `--subtitle-fa-dir`, `--subtitle-box-align`), via `.env` (`SUBTITLE_EN_ALIGN`, `SUBTITLE_EN_DIR`, `SUBTITLE_FA_ALIGN`, `SUBTITLE_FA_DIR`, `SUBTITLE_BOX_ALIGN`), or via URL params (`?en_align=left&fa_align=right&fa_dir=rtl&box_align=wide`).

9. Optional: route Deepgram and/or OpenRouter API calls through an HTTP, HTTPS, or SOCKS5 proxy (via `--proxy`, `--proxy-apis`, `--deepgram-proxy`, `--openrouter-proxy`, or `.env` variables `PROXY_URL`, `PROXY_APIS`, `DEEPGRAM_PROXY`, `OPENROUTER_PROXY`):

```bash
# Route only Deepgram through SOCKS5 while keeping OpenRouter direct:
uv run python -m captioner run --device <ID_OR_NAME> --translate \
  --proxy socks5://127.0.0.1:1080 --proxy-apis deepgram

# Or use separate proxies per API:
uv run python -m captioner run --device <ID_OR_NAME> --translate \
  --deepgram-proxy socks5://127.0.0.1:1080 \
  --openrouter-proxy http://127.0.0.1:7890
```

10. Optional: **Legacy OBS WebSocket v5 Text source support** (disabled by default):
Set `OBS_LEGACY_SUPPORT=true` (and `OBS_WEBSOCKET_PASSWORD=...`) in `.env` or pass `--obs-legacy-support` to push captions directly into OBS Text sources (`--obs-source`, `--translate-mode separate|combined`, `--translate-obs-source`).

Type `c` + Enter to clear visible captions, or press `Ctrl+C` for a clean shutdown.

## Desktop GUI

Launch the Tkinter control room alongside the CLI (supports device selection, private level meter, live English + Persian previews, live HTML subtitle color pickers & presets, OpenRouter model switching, clear, and stop):

```bash
uv run python -m captioner gui
```

Or with `captioner-gui` inside the `.venv`.

## Documentation & Tests

- **Setup Guide (English):** [`docs/setup.md`](docs/setup.md)
- **راهنمای نصب و راه‌اندازی (فارسی):** [`docs/setup-fa.md`](docs/setup-fa.md)
- **Operator Runbook & Verification Status:** [`docs/operator-guide.md`](docs/operator-guide.md)
- Run offline automated tests (no credentials or hardware required):

```bash
uv run pytest -v
```
