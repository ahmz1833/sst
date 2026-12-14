# Live Webinar Captioner

Local Python CLI that captures the webinar speech mix via `sounddevice`, streams audio to Deepgram Nova-3 (`en`, `linear16`), and updates an OBS Text source over OBS WebSocket v5 (`SetInputSettings` with `overlay=True`).

## Quickstart

1. Install dependencies using `uv` (requires Python 3.11–3.13 and PortAudio):

```bash
uv sync
```

2. Set credentials in a local `.env` file (auto-loaded from the current directory, without overwriting exported shell vars; see [`.env.example`](.env.example)) or export them in your shell (never commit real secrets):

```bash
export DEEPGRAM_API_KEY="your_deepgram_api_key_here"
export OBS_WEBSOCKET_PASSWORD="your_obs_websocket_password_here"
```

3. List audio inputs, speaker output monitors, and active application streams (no credentials needed):

```bash
uv run python -m captioner devices
```

You can pass a hardware input ID (e.g. `19`), an output speaker monitor (`monitor:@DEFAULT_MONITOR@`), or an application-only source such as Google Chrome / Meet (`app:chrome`).

4. Validate audio device, OBS authentication, and the `Live Captions` Text source (no Deepgram call):

```bash
uv run python -m captioner check --device <ID_OR_NAME>
```

5. Start live captioning (with optional Nova-3 keyterms file):

```bash
uv run python -m captioner run --device <ID_OR_NAME> --keyterms-file keyterms.example.txt
```

6. Optional: show **both English and Persian captions simultaneously** via OpenRouter (defaults to `google/gemini-2.5-flash-lite`, reading `OPENROUTER_API_KEY` from `.env`, `api`, or environment):

```bash
uv run python -m captioner run --device <ID_OR_NAME> --translate
```

For clean HTML subtitles in OBS Studio (alongside your `Live Captions` Text source), add an **OBS Browser Source** pointing to:
- `http://127.0.0.1:8765/en` — English-only HTML overlay (styles via `--browser-en-style`: `combined`, `broadcast`, `word-reveal`, `utterance`)
- `http://127.0.0.1:8765/fa` — Persian RTL overlay (`Vazirmatn`, while English stays in your `Live Captions` Text source)
- `http://127.0.0.1:8765/` — Dual English + Persian overlay in one Browser Source

To change the translation model later or select a layout mode (`auto`, `browser`, `separate`, `combined`):

```bash
uv run python -m captioner run --device <ID_OR_NAME> --translate \
  --translate-model google/gemini-2.5-flash-lite \
  --translate-mode browser
```

7. Optional: route Deepgram and/or OpenRouter API calls through an HTTP, HTTPS, or SOCKS5 proxy (via `--proxy`, `--proxy-apis`, `--deepgram-proxy`, `--openrouter-proxy`, or `.env` variables `PROXY_URL`, `PROXY_APIS`, `DEEPGRAM_PROXY`, `OPENROUTER_PROXY`):

```bash
# Route only Deepgram through SOCKS5 while keeping OpenRouter direct:
uv run python -m captioner run --device <ID_OR_NAME> --translate \
  --proxy socks5://127.0.0.1:1080 --proxy-apis deepgram

# Or use separate proxies per API:
uv run python -m captioner run --device <ID_OR_NAME> --translate \
  --deepgram-proxy socks5://127.0.0.1:1080 \
  --openrouter-proxy http://127.0.0.1:7890
```

Type `c` + Enter to clear visible captions, or press `Ctrl+C` for a bounded final clear and clean shutdown.

## Desktop GUI

Launch the Tkinter control room alongside the CLI (supports device selection, private level meter + OBS check, live English + Persian previews, OpenRouter model switching, clear, and stop):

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
