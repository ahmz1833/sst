"""Local HTTP + SSE server for HTML English, Persian RTL, and Dual live subtitle overlays."""

from __future__ import annotations

import json
import logging
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Sequence

from captioner.config import (
    DEFAULT_SUBTITLE_FA_DUAL_COLOR,
    DEFAULT_SUBTITLE_FA_SOLO_COLOR,
    OVERLAY_COLOR_PRESETS,
    OverlayColors,
    OverlayLayout,
    is_transparent_color,
)


logger = logging.getLogger(__name__)

DEFAULT_BROWSER_HOST = "127.0.0.1"
DEFAULT_BROWSER_PORT = 8765
ENGLISH_OVERLAY_STYLES: tuple[str, ...] = ("combined", "broadcast", "word-reveal", "utterance", "split-guess")
DEFAULT_ENGLISH_STYLE = "combined"
DEFAULT_ENGLISH_MAX_LINES = 2


def _stage_justify_for_box_align(box_align: str) -> str:
    if box_align == "left":
        return "flex-start"
    if box_align == "right":
        return "flex-end"
    return "center"


def _build_overlay_html(
    mode: str,
    colors: OverlayColors | None = None,
    layout: OverlayLayout | None = None,
) -> str:
    """Return self-contained HTML/CSS/JS live subtitle overlay ('both', 'fa', or 'en')."""
    show_en = mode in ("both", "en")
    show_fa = mode in ("both", "fa")
    palette = colors if colors is not None else OverlayColors()
    lay = layout if layout is not None else OverlayLayout()

    card_shadow = "none" if is_transparent_color(palette.card_bg) else "0 8px 28px rgba(0, 0, 0, 0.45)"
    text_shadow = "none" if is_transparent_color(palette.shadow_color) else f"0 2px 6px {palette.shadow_color}"
    fa_default_color = DEFAULT_SUBTITLE_FA_DUAL_COLOR if show_en else DEFAULT_SUBTITLE_FA_SOLO_COLOR
    fa_color_line = f"\n    --fa-color: {palette.fa_color};" if palette.fa_color else ""

    stage_justify = _stage_justify_for_box_align(lay.box_align)
    card_width = "92vw" if lay.box_align == "wide" else "auto"
    en_css_dir = "ltr" if lay.en_dir == "auto" else lay.en_dir
    en_css_bidi = "plaintext" if lay.en_dir == "auto" else "isolate"
    fa_css_dir = "rtl" if lay.fa_dir == "auto" else lay.fa_dir
    fa_css_bidi = "plaintext" if lay.fa_dir == "auto" else "isolate"

    en_block = (
        f'<div id="en-box" class="en-viewport" dir="{lay.en_dir}"><div id="en-track" class="en-track"></div></div>'
        if show_en
        else ""
    )
    fa_block = (
        f'<div id="fa-box" class="fa-stream" dir="{lay.fa_dir}" lang="fa"></div>'
        if show_fa
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Live Captions ({mode})</title>
<style>
  :root {{
    --page-bg: {palette.page_bg};
    --card-bg: {palette.card_bg};
    --card-border: {palette.card_border};
    --card-shadow: {card_shadow};
    --en-color: {palette.en_color};
    --en-interim-color: {palette.en_interim_color};
    --en-active-color: {palette.en_active_color};
    --fa-default-color: {fa_default_color};{fa_color_line}
    --text-shadow: {text_shadow};
    --stage-justify: {stage_justify};
    --card-width: {card_width};
    --en-align: {lay.en_align};
    --en-dir: {en_css_dir};
    --en-bidi: {en_css_bidi};
    --en-font-size: {lay.en_font_size}px;
    --en-guess-font-size: {lay.en_guess_font_size}px;
    --fa-align: {lay.fa_align};
    --fa-dir: {fa_css_dir};
    --fa-bidi: {fa_css_bidi};
  }}
  * {{
    box-sizing: border-box;
  }}
  html, body {{
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    background: var(--page-bg);
    overflow: hidden;
  }}
  .stage {{
    width: 100%;
    height: 100%;
    display: flex;
    align-items: flex-end;
    justify-content: var(--stage-justify);
    padding: 20px 36px 28px 36px;
  }}
  .caption-card {{
    width: var(--card-width);
    max-width: 92vw;
    min-width: 260px;
    padding: 14px 26px;
    border-radius: 14px;
    background: var(--card-bg);
    border: 1px solid var(--card-border);
    box-shadow: var(--card-shadow);
    opacity: 0;
    transform: translateY(8px);
    transition: opacity 180ms ease, transform 220ms cubic-bezier(0.22, 1, 0.36, 1);
    display: flex;
    flex-direction: column;
    gap: 8px;
    overflow: hidden;
  }}
  .caption-card.visible {{
    opacity: 1;
    transform: translateY(0);
  }}
  .en-viewport {{
    width: 100%;
    overflow: hidden;
    position: relative;
  }}
  .en-viewport.empty,
  .fa-stream:empty {{
    display: none;
  }}
  .en-track {{
    position: relative;
    display: flex;
    flex-direction: column;
    font-family: "Noto Sans", "Inter", "Segoe UI", Arial, sans-serif;
    font-size: var(--en-font-size);
    font-weight: 600;
    line-height: 1.38;
    color: var(--en-color);
    text-align: var(--en-align);
    text-align-last: auto;
    direction: var(--en-dir);
    unicode-bidi: var(--en-bidi);
    text-wrap: wrap;
    will-change: transform, opacity;
  }}
  .en-line {{
    width: 100%;
    text-align: var(--en-align);
    text-align-last: auto;
    direction: var(--en-dir);
    unicode-bidi: var(--en-bidi);
    text-wrap: wrap;
    will-change: transform, opacity;
  }}
  .en-line-guess {{
    font-size: var(--en-guess-font-size);
    margin-top: 2px;
  }}
  .en-line:empty {{
    display: none;
  }}
  .en-word {{
    display: inline-block;
    color: var(--en-color);
    opacity: 1;
    text-shadow: var(--text-shadow);
    transition: color 360ms ease, opacity 160ms ease;
    will-change: opacity, transform;
  }}
  .en-provisional {{
    opacity: 0.70;
    color: var(--en-interim-color);
    font-size: var(--en-guess-font-size);
    font-weight: 600;
  }}
  .en-word-active {{
    color: var(--en-active-color);
  }}
  .en-word-soft {{
    animation: enSoftFade 130ms cubic-bezier(0.22, 1, 0.36, 1) both;
  }}
  .en-word-enter {{
    animation: enWordIn 140ms cubic-bezier(0.22, 1, 0.36, 1) both;
  }}
  .en-utterance-enter {{
    animation: enUtteranceIn 200ms cubic-bezier(0.22, 1, 0.36, 1) both;
  }}
  @keyframes enSoftFade {{
    from {{ opacity: 0; transform: translateY(2px); }}
    to {{ opacity: 1; transform: translateY(0); }}
  }}
  @keyframes enWordIn {{
    from {{ opacity: 0; transform: translateY(5px); }}
    to {{ opacity: 1; transform: translateY(0); }}
  }}
  @keyframes enUtteranceIn {{
    from {{ opacity: 0; transform: translateY(8px); }}
    to {{ opacity: 1; transform: translateY(0); }}
  }}
  .fa-stream {{
    display: flex;
    flex-direction: column;
    gap: 4px;
    overflow: hidden;
  }}
  .fa-seg {{
    font-family: "Vazirmatn", "Noto Sans Arabic", "Noto Naskh Arabic", "Tahoma", sans-serif;
    font-size: 32px;
    font-weight: 600;
    line-height: 1.5;
    color: var(--fa-color, var(--fa-default-color));
    text-align: var(--fa-align);
    text-align-last: auto;
    direction: var(--fa-dir);
    unicode-bidi: var(--fa-bidi);
    white-space: pre-wrap;
    word-break: break-word;
    text-shadow: var(--text-shadow);
    will-change: transform, opacity;
  }}
  .fa-seg.old {{
    opacity: 0.74;
    font-weight: 500;
  }}
</style>
</head>
<body>
  <div class="stage">
    <div id="card" class="caption-card">
      {en_block}
      {fa_block}
    </div>
  </div>
  <script>
    const MODE = "{mode}";
    const VALID_STYLES = new Set(["combined", "broadcast", "word-reveal", "utterance", "split-guess"]);
    const params = new URLSearchParams(window.location.search);
    const STYLE_OVERRIDE = VALID_STYLES.has(params.get("style")) ? params.get("style") : null;
    const rawLines = parseInt(params.get("lines") || "0", 10);
    const LINES_OVERRIDE = (rawLines >= 1 && rawLines <= 6) ? rawLines : 0;

    function normalizeCssColor(raw) {{
      if (typeof raw !== "string") return null;
      let val = raw.trim();
      if (!val) return null;
      if (val.toLowerCase() === "none") val = "transparent";
      if (/[;{{}}<>"'\\\\\\r\\n]/.test(val)) return null;
      if (typeof CSS !== "undefined" && CSS.supports && CSS.supports("color", val)) {{
        return val;
      }}
      if (/^(?:[0-9a-fA-F]{{3}}|[0-9a-fA-F]{{4}}|[0-9a-fA-F]{{6}}|[0-9a-fA-F]{{8}})$/.test(val)) {{
        const withHash = "#" + val;
        if (typeof CSS === "undefined" || !CSS.supports || CSS.supports("color", withHash)) {{
          return withHash;
        }}
      }}
      if (typeof CSS === "undefined" || !CSS.supports) {{
        return val;
      }}
      return null;
    }}

    function isTransparentCssColor(val) {{
      if (!val) return false;
      const lower = val.trim().toLowerCase();
      if (lower === "transparent") return true;
      if (/^#[0-9a-f]{{4}}$/.test(lower) && lower[4] === "0") return true;
      if (/^#[0-9a-f]{{8}}$/.test(lower) && lower.slice(7) === "00") return true;
      const alphaMatch = lower.match(/(?:rgba|hsla)\\([^)]*[,/]\\s*([0-9.]+%?)\\s*\\)$/);
      if (alphaMatch) {{
        const n = parseFloat(alphaMatch[1]);
        if (!Number.isNaN(n) && n === 0) return true;
      }}
      return false;
    }}

    const COLOR_OVERRIDES = {{
      page_bg: normalizeCssColor(params.get("page_bg") || params.get("bg")),
      card_bg: normalizeCssColor(params.get("card_bg")),
      card_border: normalizeCssColor(params.get("card_border")),
      en_color: normalizeCssColor(params.get("en_color")),
      en_interim_color: normalizeCssColor(params.get("en_interim_color")),
      en_active_color: normalizeCssColor(params.get("en_active_color")),
      fa_color: normalizeCssColor(params.get("fa_color")),
      shadow_color: normalizeCssColor(params.get("shadow_color")),
    }};

    function applyColors(serverColors) {{
      const rootStyle = document.documentElement.style;
      const src = (serverColors && typeof serverColors === "object") ? serverColors : {{}};
      const pick = (key) => COLOR_OVERRIDES[key] || normalizeCssColor(src[key]);

      const pageBg = pick("page_bg");
      if (pageBg) rootStyle.setProperty("--page-bg", pageBg);

      const cardBg = pick("card_bg");
      if (cardBg) {{
        rootStyle.setProperty("--card-bg", cardBg);
        rootStyle.setProperty(
          "--card-shadow",
          isTransparentCssColor(cardBg) ? "none" : "0 8px 28px rgba(0, 0, 0, 0.45)"
        );
      }}

      const cardBorder = pick("card_border");
      if (cardBorder) rootStyle.setProperty("--card-border", cardBorder);

      const enColor = pick("en_color");
      if (enColor) rootStyle.setProperty("--en-color", enColor);

      const enInterim = pick("en_interim_color");
      if (enInterim) rootStyle.setProperty("--en-interim-color", enInterim);

      const enActive = pick("en_active_color");
      if (enActive) rootStyle.setProperty("--en-active-color", enActive);

      const faColor = pick("fa_color");
      if (faColor) {{
        rootStyle.setProperty("--fa-color", faColor);
      }} else {{
        rootStyle.removeProperty("--fa-color");
      }}

      const shadowColor = pick("shadow_color");
      if (shadowColor) {{
        rootStyle.setProperty(
          "--text-shadow",
          isTransparentCssColor(shadowColor) ? "none" : `0 2px 6px ${{shadowColor}}`
        );
      }}
    }}

    applyColors(null);

    const VALID_ALIGNS = new Set(["left", "center", "right", "justify"]);
    const VALID_DIRS = new Set(["ltr", "rtl", "auto"]);
    const VALID_BOX_ALIGNS = new Set(["center", "left", "right", "wide"]);

    function pickOption(val, validSet) {{
      if (typeof val !== "string") return null;
      const lower = val.trim().toLowerCase();
      return validSet.has(lower) ? lower : null;
    }}

    function pickFontSize(val) {{
      if (val === null || val === undefined || val === "") return null;
      const n = parseInt(String(val), 10);
      return (!Number.isNaN(n) && n >= 12 && n <= 96) ? n : null;
    }}

    const sharedAlignOverride = pickOption(params.get("align"), VALID_ALIGNS);
    const sharedDirOverride = pickOption(params.get("dir"), VALID_DIRS);
    const LAYOUT_OVERRIDES = {{
      en_align: pickOption(params.get("en_align"), VALID_ALIGNS) || sharedAlignOverride,
      en_dir: pickOption(params.get("en_dir"), VALID_DIRS) || sharedDirOverride,
      fa_align: pickOption(params.get("fa_align"), VALID_ALIGNS) || sharedAlignOverride,
      fa_dir: pickOption(params.get("fa_dir"), VALID_DIRS) || sharedDirOverride,
      box_align: pickOption(params.get("box_align"), VALID_BOX_ALIGNS),
      en_font_size: pickFontSize(params.get("en_font_size") || params.get("font_size")),
      en_guess_font_size: pickFontSize(params.get("en_guess_font_size") || params.get("guess_font_size")),
    }};

    const card = document.getElementById("card");
    const enBox = document.getElementById("en-box");
    const enTrack = document.getElementById("en-track");
    const faBox = document.getElementById("fa-box");
    let lastAppliedEnFontSize = null;

    function applyLayout(serverLayout) {{
      const rootStyle = document.documentElement.style;
      const src = (serverLayout && typeof serverLayout === "object") ? serverLayout : {{}};

      const enAlign = LAYOUT_OVERRIDES.en_align || pickOption(src.en_align, VALID_ALIGNS);
      if (enAlign) rootStyle.setProperty("--en-align", enAlign);

      const enDir = LAYOUT_OVERRIDES.en_dir || pickOption(src.en_dir, VALID_DIRS);
      if (enDir) {{
        rootStyle.setProperty("--en-dir", enDir === "auto" ? "ltr" : enDir);
        rootStyle.setProperty("--en-bidi", enDir === "auto" ? "plaintext" : "isolate");
        if (enBox) enBox.setAttribute("dir", enDir);
      }}

      const faAlign = LAYOUT_OVERRIDES.fa_align || pickOption(src.fa_align, VALID_ALIGNS);
      if (faAlign) rootStyle.setProperty("--fa-align", faAlign);

      const faDir = LAYOUT_OVERRIDES.fa_dir || pickOption(src.fa_dir, VALID_DIRS);
      if (faDir) {{
        rootStyle.setProperty("--fa-dir", faDir === "auto" ? "rtl" : faDir);
        rootStyle.setProperty("--fa-bidi", faDir === "auto" ? "plaintext" : "isolate");
        if (faBox) faBox.setAttribute("dir", faDir);
      }}

      const boxAlign = LAYOUT_OVERRIDES.box_align || pickOption(src.box_align, VALID_BOX_ALIGNS);
      if (boxAlign) {{
        const justify = boxAlign === "left" ? "flex-start" : (boxAlign === "right" ? "flex-end" : "center");
        rootStyle.setProperty("--stage-justify", justify);
        rootStyle.setProperty("--card-width", boxAlign === "wide" ? "92vw" : "auto");
      }}

      const enFontSize = LAYOUT_OVERRIDES.en_font_size || pickFontSize(src.en_font_size);
      if (enFontSize) {{
        rootStyle.setProperty("--en-font-size", enFontSize + "px");
        if (lastAppliedEnFontSize !== null && lastAppliedEnFontSize !== enFontSize) {{
          enLockedLines = [];
          enLastLockedWordId = enDropBeforeId;
        }}
        lastAppliedEnFontSize = enFontSize;
      }}

      const enGuessFontSize = LAYOUT_OVERRIDES.en_guess_font_size || pickFontSize(src.en_guess_font_size);
      if (enGuessFontSize) {{
        rootStyle.setProperty("--en-guess-font-size", enGuessFontSize + "px");
      }}
    }}

    applyLayout(null);
    const ANIM = "transform 280ms cubic-bezier(0.22, 1, 0.36, 1), opacity 260ms ease";
    const EN_ROLL_ANIM = "transform 220ms cubic-bezier(0.22, 1, 0.36, 1)";

    let seenCommittedIds = new Set();
    let prevProvisionalCount = 0;
    let enLockedLines = [];
    let enNextLineId = 1;
    let enDropBeforeId = 0;
    let enLastLockedWordId = 0;
    let lastUtteranceKey = null;
    let lastEnStyle = null;
    let lastRenderedState = null;
    let lastHeartbeatAt = Date.now();
    let activeEs = null;
    let reconnectTimer = null;

    function normalizeWordEntries(rawWords, fallbackText) {{
      if (Array.isArray(rawWords) && rawWords.length > 0) {{
        return rawWords;
      }}
      if (fallbackText && (!rawWords || rawWords.length === 0)) {{
        const tokens = fallbackText.trim().split(/\\s+/).filter(Boolean);
        return tokens.map((t, i) => ({{ id: i + 1, text: t }}));
      }}
      return [];
    }}

    function measureRenderedLines(containerEl) {{
      const lines = [];
      for (const child of containerEl.children) {{
        const top = child.offsetTop;
        const last = lines[lines.length - 1];
        if (last && Math.abs(top - last.top) <= 4) {{
          last.els.push(child);
        }} else {{
          lines.push({{ top, els: [child] }});
        }}
      }}
      return lines;
    }}

    function fillLineWithSpans(lineEl, spans) {{
      if (spans.length === 0) {{
        lineEl.replaceChildren();
        return;
      }}
      const spaced = [];
      for (let i = 0; i < spans.length; i += 1) {{
        if (i > 0) spaced.push(document.createTextNode(" "));
        spaced.push(spans[i]);
      }}
      lineEl.replaceChildren(...spaced);
    }}

    function resetEnglishLineState() {{
      seenCommittedIds.clear();
      prevProvisionalCount = 0;
      enLockedLines = [];
      enDropBeforeId = 0;
      enLastLockedWordId = 0;
    }}

    function renderEnglishWords(state) {{
      if (!enBox || !enTrack) return false;
      const style = STYLE_OVERRIDE || (VALID_STYLES.has(state.english_style) ? state.english_style : "combined");
      const maxLines = LINES_OVERRIDE || (state.english_max_lines >= 1 ? state.english_max_lines : 2);
      const provisional = Array.isArray(state.english_provisional) ? state.english_provisional : [];
      const fallbackEn = (state && state.english) ? state.english : "";

      let committed;
      const uttKey = String(state.english_utterance_id || 0);
      if (style === "utterance") {{
        const uttWords = Array.isArray(state.english_utterance_words) ? state.english_utterance_words : null;
        committed = normalizeWordEntries(uttWords, provisional.length === 0 ? fallbackEn : "");
      }} else {{
        const rollingWords = Array.isArray(state.english_words) ? state.english_words : null;
        committed = normalizeWordEntries(rollingWords, provisional.length === 0 ? fallbackEn : "");
      }}

      if (committed.length === 0 && provisional.length === 0) {{
        enTrack.replaceChildren();
        enTrack.style.transition = "none";
        enTrack.style.transform = "translateY(0px)";
        enBox.classList.add("empty");
        resetEnglishLineState();
        lastUtteranceKey = null;
        lastEnStyle = style;
        return false;
      }}

      enBox.classList.remove("empty");
      const styleChanged = lastEnStyle !== null && lastEnStyle !== style;
      const utteranceReset = style === "utterance" && lastUtteranceKey !== null && lastUtteranceKey !== uttKey;
      const maxCommittedId = committed.length > 0 ? Number(committed[committed.length - 1].id || 0) : 0;
      if (styleChanged || utteranceReset || (maxCommittedId > 0 && maxCommittedId < enLastLockedWordId)) {{
        resetEnglishLineState();
      }}
      lastEnStyle = style;
      lastUtteranceKey = uttKey;

      // Snapshot existing line elements, word spans, and visual positions for smooth FLIP upward glide.
      const prevLineEls = new Map();
      const prevLineTops = new Map();
      const prevWordTops = new Map();
      const existingByWid = new Map();
      for (const lineEl of enTrack.children) {{
        const lid = lineEl.dataset.lineId;
        if (lid) {{
          prevLineEls.set(lid, lineEl);
          if (!styleChanged && !utteranceReset) {{
            prevLineTops.set(lid, lineEl.getBoundingClientRect().top);
          }}
        }}
        for (const span of lineEl.children) {{
          const wid = span.dataset.wid;
          if (wid) {{
            existingByWid.set(wid, span);
            if (!styleChanged && !utteranceReset) {{
              prevWordTops.set(wid, span.getBoundingClientRect().top);
            }}
          }}
        }}
      }}

      function getOrCreateCommittedSpan(item) {{
        const wid = String(item.id);
        const isNew = !seenCommittedIds.has(wid);
        let span = existingByWid.get(wid);
        if (!span) {{
          span = document.createElement("span");
          span.dataset.wid = wid;
          existingByWid.set(wid, span);
        }}
        span.textContent = item.text || "";
        if (isNew) {{
          if (style === "word-reveal") {{
            span.className = "en-word en-committed en-word-enter en-word-active";
            const targetSpan = span;
            setTimeout(() => targetSpan.classList.remove("en-word-active"), 380);
          }} else if (style === "combined") {{
            span.className = "en-word en-committed en-word-soft";
          }} else {{
            span.className = "en-word en-committed";
          }}
        }} else {{
          span.className = "en-word en-committed";
        }}
        return span;
      }}

      // Build the active bottom line from committed words newer than the last locked line + provisional tail.
      let tailCommitted = committed.filter((item) => Number(item.id || 0) > enLastLockedWordId);
      if (tailCommitted.length === 0 && enLockedLines.length === 0 && committed.length > 0 && provisional.length === 0) {{
        enDropBeforeId = 0;
        enLastLockedWordId = 0;
        tailCommitted = committed;
      }}

      const isSplitGuess = style === "split-guess";

      let tailCommittedSpans = tailCommitted.map(getOrCreateCommittedSpan);
      const provisionalSpans = provisional.map((word, idx) => {{
        const span = document.createElement("span");
        span.textContent = word;
        const isFreshTail = idx >= prevProvisionalCount;
        if (isFreshTail && (style === "word-reveal" || style === "combined" || isSplitGuess)) {{
          span.className = "en-word en-provisional en-word-soft";
        }} else {{
          span.className = "en-word en-provisional";
        }}
        return span;
      }});

      const activeLineEl = document.createElement("div");
      activeLineEl.className = "en-line en-line-active";
      fillLineWithSpans(
        activeLineEl,
        isSplitGuess ? tailCommittedSpans : [...tailCommittedSpans, ...provisionalSpans]
      );

      let guessLineEl = null;
      if (isSplitGuess && provisionalSpans.length > 0) {{
        guessLineEl = document.createElement("div");
        guessLineEl.className = "en-line en-line-guess";
        fillLineWithSpans(guessLineEl, provisionalSpans);
      }}

      function mountAllLines() {{
        const lineNodes = [];
        for (const locked of enLockedLines) {{
          let lineEl = prevLineEls.get(locked.id);
          if (!lineEl) {{
            lineEl = document.createElement("div");
            lineEl.className = "en-line en-line-locked";
            lineEl.dataset.lineId = locked.id;
            prevLineEls.set(locked.id, lineEl);
          }} else {{
            lineEl.className = "en-line en-line-locked";
          }}
          fillLineWithSpans(lineEl, locked.words.map(getOrCreateCommittedSpan));
          lineNodes.push(lineEl);
        }}
        const hasActiveContent = isSplitGuess
          ? (tailCommittedSpans.length > 0)
          : (tailCommittedSpans.length > 0 || provisionalSpans.length > 0);
        if (hasActiveContent) {{
          lineNodes.push(activeLineEl);
        }}
        if (guessLineEl !== null) {{
          lineNodes.push(guessLineEl);
        }}
        enTrack.replaceChildren(...lineNodes);
        return lineNodes;
      }}

      mountAllLines();

      // Lock completed rendered rows from activeLineEl one full rendered line at a time.
      // Once locked, a line's exact word combination is frozen so rotating old line k -> new line k-1 never reflows.
      let activeRows = measureRenderedLines(activeLineEl);
      let lockGuard = 0;
      while (activeRows.length > 1 && lockGuard < 32) {{
        lockGuard += 1;
        const topRowEls = activeRows[0].els;
        const allCommitted = topRowEls.length > 0 && topRowEls.every((el) => Boolean(el.dataset && el.dataset.wid));
        if (!allCommitted) {{
          break;
        }}
        const lockedWords = topRowEls.map((el) => ({{
          id: Number(el.dataset.wid),
          text: el.textContent || "",
        }}));
        const maxLockedId = lockedWords[lockedWords.length - 1].id;
        enLockedLines.push({{
          id: String(enNextLineId++),
          words: lockedWords,
        }});
        enLastLockedWordId = Math.max(enLastLockedWordId, maxLockedId);
        tailCommitted = tailCommitted.filter((item) => Number(item.id || 0) > enLastLockedWordId);
        tailCommittedSpans = tailCommittedSpans.filter((span) => Number(span.dataset.wid) > enLastLockedWordId);
        fillLineWithSpans(
          activeLineEl,
          isSplitGuess ? tailCommittedSpans : [...tailCommittedSpans, ...provisionalSpans]
        );
        mountAllLines();
        activeRows = measureRenderedLines(activeLineEl);
      }}

      // Cap total visible lines dynamically to maxLines by dropping oldest full locked lines from the top.
      const hasActive = isSplitGuess
        ? (tailCommittedSpans.length > 0)
        : (tailCommittedSpans.length > 0 || provisionalSpans.length > 0);
      const activeRowCount = hasActive ? Math.max(1, activeRows.length) : 0;
      const guessRowCount = guessLineEl !== null ? Math.max(1, measureRenderedLines(guessLineEl).length) : 0;
      while (enLockedLines.length + activeRowCount + guessRowCount > maxLines && enLockedLines.length > 0) {{
        const dropped = enLockedLines.shift();
        if (dropped && dropped.words.length > 0) {{
          enDropBeforeId = Math.max(enDropBeforeId, dropped.words[dropped.words.length - 1].id);
        }}
      }}

      const renderedLineEls = mountAllLines();

      const nextSeenIds = new Set();
      for (const locked of enLockedLines) {{
        for (const w of locked.words) nextSeenIds.add(String(w.id));
      }}
      for (const span of tailCommittedSpans) {{
        if (span.dataset.wid) nextSeenIds.add(span.dataset.wid);
      }}
      seenCommittedIds = nextSeenIds;
      prevProvisionalCount = provisional.length;

      const lh = parseFloat(getComputedStyle(enTrack).lineHeight) || 38.64;
      const guessLh = guessLineEl !== null ? (parseFloat(getComputedStyle(guessLineEl).lineHeight) || lh) : lh;
      const effectiveMaxH = (guessLineEl !== null && guessRowCount > 0)
        ? Math.ceil(lh * Math.max(0, maxLines - guessRowCount) + guessLh * Math.min(maxLines, guessRowCount) + 4)
        : Math.ceil(Math.max(lh, guessLh) * maxLines);
      enBox.style.maxHeight = Math.max(Math.ceil(guessLh), effectiveMaxH) + "px";

      if (utteranceReset) {{
        enTrack.classList.remove("en-utterance-enter");
        void enTrack.offsetHeight;
        enTrack.classList.add("en-utterance-enter");
      }}

      const overflow = Math.max(0, enTrack.scrollHeight - enBox.clientHeight);
      enTrack.style.transition = "none";
      enTrack.style.transform = `translateY(${{-overflow}}px)`;

      // Smooth FLIP upward slide per line so the eye tracks old line k gliding cleanly into new line k-1.
      if (!styleChanged && !utteranceReset) {{
        for (const lineEl of renderedLineEls) {{
          const lid = lineEl.dataset.lineId;
          let oldTop = (lid && prevLineTops.has(lid)) ? prevLineTops.get(lid) : null;
          if (oldTop === null) {{
            for (const span of lineEl.children) {{
              if (span.dataset.wid && prevWordTops.has(span.dataset.wid)) {{
                oldTop = prevWordTops.get(span.dataset.wid);
                break;
              }}
            }}
          }}
          if (oldTop !== null) {{
            const newTop = lineEl.getBoundingClientRect().top;
            const dy = oldTop - newTop;
            if (Math.abs(dy) > 0.5) {{
              lineEl.style.transition = "none";
              lineEl.style.transform = `translateY(${{dy}}px)`;
              void lineEl.offsetHeight;
              lineEl.style.transition = EN_ROLL_ANIM;
              lineEl.style.transform = "translateY(0)";
            }}
          }}
        }}
      }}

      return true;
    }}

    function renderPersianSegments(segments, flow) {{
      if (!faBox) return;
      const list = Array.isArray(segments) ? segments : [];
      if (list.length === 0) {{
        faBox.replaceChildren();
        return;
      }}

      // Measure existing segment positions for YouTube-style FLIP upward slide.
      const prevTops = new Map();
      const prevEls = new Map();
      for (const child of faBox.children) {{
        const id = child.dataset.segId;
        if (id) {{
          prevTops.set(id, child.getBoundingClientRect().top);
          prevEls.set(id, child);
        }}
      }}

      const nextChildren = [];
      const newEls = [];
      const lastIdx = list.length - 1;

      list.forEach((seg, idx) => {{
        const key = String(seg.id);
        let el = prevEls.get(key);
        if (!el) {{
          el = document.createElement("div");
          el.dataset.segId = key;
          newEls.push(el);
        }}
        el.textContent = seg.text || "";
        el.className = (flow === "stream" && idx < lastIdx) ? "fa-seg old" : "fa-seg";
        nextChildren.push(el);
      }});

      faBox.replaceChildren(...nextChildren);

      // Animate existing segments sliding smoothly upward to their new positions.
      for (const el of nextChildren) {{
        const key = el.dataset.segId;
        if (prevTops.has(key)) {{
          const oldTop = prevTops.get(key);
          const newTop = el.getBoundingClientRect().top;
          const dy = oldTop - newTop;
          if (Math.abs(dy) > 0.5) {{
            el.style.transition = "none";
            el.style.transform = `translateY(${{dy}}px)`;
            void el.offsetHeight;
            el.style.transition = ANIM;
            el.style.transform = "translateY(0)";
          }}
        }}
      }}

      // Animate newly arrived segment gliding up from the bottom.
      for (const el of newEls) {{
        el.style.transition = "none";
        el.style.opacity = "0";
        el.style.transform = flow === "sentence" ? "translateY(10px)" : "translateY(22px)";
        void el.offsetHeight;
        el.style.transition = ANIM;
        el.style.opacity = "1";
        el.style.transform = "translateY(0)";
      }}
    }}

    function render(state) {{
      if (!state) return;
      lastRenderedState = state;
      if (state.colors) {{
        applyColors(state.colors);
      }}
      if (state.layout) {{
        applyLayout(state.layout);
      }}
      const hasEn = renderEnglishWords(state);
      const fa = state.persian || "";
      const flow = state.translate_flow || "stream";
      let segments = Array.isArray(state.persian_segments) ? state.persian_segments : null;
      if (!segments) {{
        segments = fa ? [{{ id: state.revision || 1, text: fa }}] : [];
      }}

      renderPersianSegments(segments, flow);

      let hasText = false;
      if (MODE === "en") hasText = hasEn;
      else if (MODE === "fa") hasText = segments.length > 0;
      else hasText = (hasEn || segments.length > 0);

      if (hasText) card.classList.add("visible");
      else card.classList.remove("visible");
    }}

    function syncState() {{
      fetch("/state", {{ cache: "no-store" }})
        .then((r) => r.json())
        .then(render)
        .catch(() => {{}});
    }}

    function connect() {{
      if (reconnectTimer) {{
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }}
      if (activeEs) {{
        try {{ activeEs.close(); }} catch (_err) {{}}
        activeEs = null;
      }}
      const es = new EventSource("/events");
      activeEs = es;
      lastHeartbeatAt = Date.now();
      es.onopen = () => {{
        lastHeartbeatAt = Date.now();
        if (typeof ResizeObserver !== "undefined" && enBox) {{
      let lastObservedWidth = enBox.clientWidth;
      new ResizeObserver(() => {{
        const w = enBox.clientWidth;
        if (Math.abs(w - lastObservedWidth) > 2) {{
          lastObservedWidth = w;
          // Re-lock visible words cleanly for the new viewport width without bringing back dropped history.
          enLockedLines = [];
          enLastLockedWordId = enDropBeforeId;
          if (lastRenderedState) render(lastRenderedState);
        }}
      }}).observe(enBox);
    }}

    syncState();
      }};
      es.addEventListener("ping", () => {{
        lastHeartbeatAt = Date.now();
      }});
      es.onmessage = (ev) => {{
        lastHeartbeatAt = Date.now();
        try {{
          render(JSON.parse(ev.data));
        }} catch (_err) {{}}
      }};
      es.onerror = () => {{
        if (activeEs === es) {{
          es.close();
          activeEs = null;
          if (!reconnectTimer) {{
            reconnectTimer = setTimeout(connect, 1000);
          }}
        }}
      }};
    }}

    // Recover automatically if the overlay tab/view becomes visible again or an SSE TCP socket stalls.
    document.addEventListener("visibilitychange", () => {{
      if (!document.hidden) {{
        if (typeof ResizeObserver !== "undefined" && enBox) {{
      let lastObservedWidth = enBox.clientWidth;
      new ResizeObserver(() => {{
        const w = enBox.clientWidth;
        if (Math.abs(w - lastObservedWidth) > 2) {{
          lastObservedWidth = w;
          // Re-lock visible words cleanly for the new viewport width without bringing back dropped history.
          enLockedLines = [];
          enLastLockedWordId = enDropBeforeId;
          if (lastRenderedState) render(lastRenderedState);
        }}
      }}).observe(enBox);
    }}

    syncState();
        if (!activeEs || activeEs.readyState === EventSource.CLOSED) {{
          connect();
        }}
      }}
    }});

    setInterval(() => {{
      const stale = Date.now() - lastHeartbeatAt > 28000;
      if (!activeEs || activeEs.readyState === EventSource.CLOSED || stale) {{
        connect();
      }}
    }}, 5000);

    if (typeof ResizeObserver !== "undefined" && enBox) {{
      let lastObservedWidth = enBox.clientWidth;
      new ResizeObserver(() => {{
        const w = enBox.clientWidth;
        if (Math.abs(w - lastObservedWidth) > 2) {{
          lastObservedWidth = w;
          // Re-lock visible words cleanly for the new viewport width without bringing back dropped history.
          enLockedLines = [];
          enLastLockedWordId = enDropBeforeId;
          if (lastRenderedState) render(lastRenderedState);
        }}
      }}).observe(enBox);
    }}

    syncState();
    connect();
  </script>
</body>
</html>
"""


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class BrowserOverlayServer:
    """Serves live HTML subtitle overlays and SSE updates to any browser or broadcast tool."""

    def __init__(
        self,
        host: str = DEFAULT_BROWSER_HOST,
        port: int = DEFAULT_BROWSER_PORT,
        *,
        colors: OverlayColors | None = None,
        layout: OverlayLayout | None = None,
    ) -> None:
        self.host = host
        self._requested_port = port
        self._port = port

        self._lock = threading.Lock()
        self._english = ""
        self._english_words: tuple[dict[str, Any], ...] = ()
        self._english_provisional: tuple[str, ...] = ()
        self._english_utterance_id: int = 1
        self._english_utterance_words: tuple[dict[str, Any], ...] = ()
        self._english_style: str = DEFAULT_ENGLISH_STYLE
        self._english_max_lines: int = DEFAULT_ENGLISH_MAX_LINES
        self._colors: OverlayColors = colors if colors is not None else OverlayColors()
        self._layout: OverlayLayout = layout if layout is not None else OverlayLayout()
        self._persian = ""
        self._persian_segments: tuple[dict[str, Any], ...] = ()
        self._translate_flow = "stream"
        self._translate_enabled = False
        self._revision = 0
        self._clients: set[queue.SimpleQueue[str | None]] = set()
        self._stopping = False

        self._server: _QuietThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self._port

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self._port}"

    @property
    def is_running(self) -> bool:
        return self._server is not None

    @property
    def colors(self) -> OverlayColors:
        with self._lock:
            return self._colors

    @property
    def layout(self) -> OverlayLayout:
        with self._lock:
            return self._layout

    def _snapshot_dict_locked(self) -> dict[str, Any]:
        return {
            "english": self._english,
            "english_words": list(self._english_words),
            "english_provisional": list(self._english_provisional),
            "english_utterance_id": self._english_utterance_id,
            "english_utterance_words": list(self._english_utterance_words),
            "english_style": self._english_style,
            "english_max_lines": self._english_max_lines,
            "colors": self._colors.to_dict(),
            "layout": self._layout.to_dict(),
            "persian": self._persian,
            "persian_segments": list(self._persian_segments),
            "translate_flow": self._translate_flow,
            "translate_enabled": self._translate_enabled,
            "revision": self._revision,
        }

    def snapshot_json(self) -> str:
        with self._lock:
            return json.dumps(self._snapshot_dict_locked(), ensure_ascii=False)

    def set_colors(self, colors: OverlayColors) -> None:
        """Update overlay colors and push them immediately to all connected SSE clients."""
        with self._lock:
            if colors == self._colors:
                return
            self._colors = colors
            self._revision += 1
            payload = json.dumps(self._snapshot_dict_locked(), ensure_ascii=False)
            clients = list(self._clients)
        for q in clients:
            q.put(payload)

    def set_layout(self, layout: OverlayLayout) -> None:
        """Update overlay text alignment/direction/box layout and push immediately via SSE."""
        with self._lock:
            if layout == self._layout:
                return
            self._layout = layout
            self._revision += 1
            payload = json.dumps(self._snapshot_dict_locked(), ensure_ascii=False)
            clients = list(self._clients)
        for q in clients:
            q.put(payload)

    def publish(
        self,
        english: str,
        persian: str,
        *,
        translate_enabled: bool,
        persian_segments: Sequence[dict[str, Any]] | None = None,
        translate_flow: str = "stream",
        english_words: Sequence[tuple[int, str] | dict[str, Any]] | None = None,
        english_provisional: Sequence[str] = (),
        english_utterance_id: int = 1,
        english_utterance_words: Sequence[tuple[int, str] | dict[str, Any]] | None = None,
        english_style: str = DEFAULT_ENGLISH_STYLE,
        english_max_lines: int = DEFAULT_ENGLISH_MAX_LINES,
        colors: OverlayColors | None = None,
        layout: OverlayLayout | None = None,
    ) -> None:
        if persian_segments is None:
            seg_tuple: tuple[dict[str, Any], ...] = (
                ({"id": 1, "text": persian},) if persian else ()
            )
        else:
            seg_tuple = tuple({"id": s["id"], "text": s["text"]} for s in persian_segments)

        def _norm_words(raw: Sequence[tuple[int, str] | dict[str, Any]] | None) -> tuple[dict[str, Any], ...]:
            if raw is None:
                return ()
            out: list[dict[str, Any]] = []
            for item in raw:
                if isinstance(item, dict):
                    out.append({"id": item["id"], "text": item["text"]})
                else:
                    out.append({"id": item[0], "text": item[1]})
            return tuple(out)

        if english_words is None:
            en_words_tuple = (
                tuple({"id": idx + 1, "text": tok} for idx, tok in enumerate(english.split()))
                if english
                else ()
            )
        else:
            en_words_tuple = _norm_words(english_words)

        en_prov_tuple = tuple(str(w) for w in english_provisional if str(w))
        if english_utterance_words is None:
            en_utt_tuple = en_words_tuple
        else:
            en_utt_tuple = _norm_words(english_utterance_words)

        style_norm = english_style if english_style in ENGLISH_OVERLAY_STYLES else DEFAULT_ENGLISH_STYLE
        lines_norm = max(1, int(english_max_lines))

        with self._lock:
            next_colors = colors if colors is not None else self._colors
            next_layout = layout if layout is not None else self._layout
            if (
                english == self._english
                and en_words_tuple == self._english_words
                and en_prov_tuple == self._english_provisional
                and english_utterance_id == self._english_utterance_id
                and en_utt_tuple == self._english_utterance_words
                and style_norm == self._english_style
                and lines_norm == self._english_max_lines
                and next_colors == self._colors
                and next_layout == self._layout
                and persian == self._persian
                and seg_tuple == self._persian_segments
                and translate_flow == self._translate_flow
                and translate_enabled == self._translate_enabled
            ):
                return
            self._english = english
            self._english_words = en_words_tuple
            self._english_provisional = en_prov_tuple
            self._english_utterance_id = english_utterance_id
            self._english_utterance_words = en_utt_tuple
            self._english_style = style_norm
            self._english_max_lines = lines_norm
            self._colors = next_colors
            self._layout = next_layout
            self._persian = persian
            self._persian_segments = seg_tuple
            self._translate_flow = translate_flow
            self._translate_enabled = translate_enabled
            self._revision += 1
            payload = json.dumps(self._snapshot_dict_locked(), ensure_ascii=False)
            clients = list(self._clients)
        for q in clients:
            q.put(payload)

    def _register_client(self) -> tuple[queue.SimpleQueue[str | None], str]:
        q: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        with self._lock:
            self._clients.add(q)
            initial = json.dumps(self._snapshot_dict_locked(), ensure_ascii=False)
        return (q, initial)

    def _unregister_client(self, q: queue.SimpleQueue[str | None]) -> None:
        with self._lock:
            self._clients.discard(q)

    def start(self) -> None:
        if self._server is not None:
            return
        overlay = self
        self._stopping = False

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

            def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path in ("/", "/both"):
                    self._send_bytes(
                        200,
                        "text/html; charset=utf-8",
                        _build_overlay_html("both", colors=overlay.colors, layout=overlay.layout).encode("utf-8"),
                    )
                    return
                if path == "/fa":
                    self._send_bytes(
                        200,
                        "text/html; charset=utf-8",
                        _build_overlay_html("fa", colors=overlay.colors, layout=overlay.layout).encode("utf-8"),
                    )
                    return
                if path == "/en":
                    self._send_bytes(
                        200,
                        "text/html; charset=utf-8",
                        _build_overlay_html("en", colors=overlay.colors, layout=overlay.layout).encode("utf-8"),
                    )
                    return
                if path == "/state":
                    self._send_bytes(200, "application/json; charset=utf-8", overlay.snapshot_json().encode("utf-8"))
                    return
                if path == "/events":
                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache, no-store")
                    self.send_header("X-Accel-Buffering", "no")
                    self.send_header("Connection", "close")
                    self.end_headers()

                    client_q, initial = overlay._register_client()
                    try:
                        self.wfile.write(f"data: {initial}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        while not overlay._stopping:
                            try:
                                item = client_q.get(timeout=10.0)
                            except queue.Empty:
                                self.wfile.write(b"event: ping\ndata: {}\n\n")
                                self.wfile.flush()
                                continue
                            if item is None:
                                break
                            self.wfile.write(f"data: {item}\n\n".encode("utf-8"))
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    finally:
                        overlay._unregister_client(client_q)
                    return

                self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")

        self._server = _QuietThreadingHTTPServer((self.host, self._requested_port), Handler)
        self._port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, name="browser-overlay", daemon=True)
        self._thread.start()
        logger.info(
            "HTML subtitle overlay listening at %s/ (dual), %s/en (English), and %s/fa (Persian RTL)",
            self.base_url,
            self.base_url,
            self.base_url,
        )

    def stop(self) -> None:
        self._stopping = True
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            q.put(None)

        server = self._server
        self._server = None
        thread = self._thread
        self._thread = None
        if server is not None:
            try:
                server.shutdown()
            finally:
                server.server_close()
        if thread is not None:
            thread.join(timeout=1.5)
