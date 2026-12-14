#!/usr/bin/env python3
"""
Zero-touch YouTube Shorts pipeline for GitHub Actions.

topic discovery -> Gemini script/title/description -> edge-tts voiceover
-> Pexels vertical footage -> FFmpeg (1080x1920 + burned captions) -> YouTube upload

Env vars
  Required : GEMINI_API_KEY, PEXELS_API_KEY, YOUTUBE_TOKEN_JSON
  Optional : PRIVACY_STATUS (public|unlisted|private, default public)
             TTS_VOICE      (default en-US-ChristopherNeural)
             TTS_RATE       (default +5%)
             GEMINI_MODEL   (default gemini-3.5-flash-lite)
             CUSTOM_SCRIPT  (your own narration; skips AI scriptwriting)
             CUSTOM_TITLE   (optional title for your script)
             DRY_RUN        (1 = build the video but skip the upload)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import requests
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(message)s")
log = logging.getLogger("shorts")

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "").strip() or "gemini-3.5-flash-lite"
GEMINI_FALLBACK_MODELS = ["gemini-3.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-flash"]
VOICES = [
    "en-US-ChristopherNeural", "en-US-GuyNeural", "en-US-AriaNeural", "en-US-JennyNeural",
    "en-IN-PrabhatNeural", "en-IN-NeerjaNeural", "en-GB-RyanNeural",
]
_voice = os.getenv("TTS_VOICE", "").strip() or "en-US-ChristopherNeural"
# TTS_VOICE=random picks a different voice every run
TTS_VOICE = random.choice(VOICES) if _voice.lower() == "random" else _voice
TTS_RATE = os.getenv("TTS_RATE", "+5%")
PRIVACY = (os.getenv("PRIVACY_STATUS", "").strip() or "public").lower()
DRY_RUN = os.getenv("DRY_RUN", "").strip().lower() in {"1", "true", "yes"}

WORK = Path(os.getenv("WORK_DIR", "work")).resolve()
FINAL = Path("final_short.mp4").resolve()
W, H, FPS = 1080, 1920, 30
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
UA = {"User-Agent": "Mozilla/5.0 (compatible; ShortsAutomation/1.0; +https://github.com)"}

FALLBACK_TOPICS = [
    "Octopuses have three hearts and blue blood",
    "A day on Venus is longer than a year on Venus",
    "Bananas are slightly radioactive",
    "The Eiffel Tower grows taller in summer because of heat expansion",
    "Wombats produce cube-shaped poop",
    "There are more possible chess games than atoms in the observable universe",
    "Sharks existed before trees did",
    "Your stomach gets a new lining every few days to avoid digesting itself",
    "Lightning strikes the same place more often than people think - the Empire State Building gets hit ~25 times a year",
    "Crows can recognize human faces and hold grudges",
    "Antarctica is technically the largest desert on Earth",
    "A teaspoon of neutron star material would weigh billions of tons",
    "Tardigrades can survive in the vacuum of space",
    "The human brain uses about 20 percent of the body's energy",
    "Scotland's national animal is the unicorn",
    "Sloths can hold their breath longer than dolphins",
    "The inventor of the Pringles can was buried in one",
    "Russia has a larger surface area than Pluto",
    "Butterflies taste with their feet",
    "Mount Everest grows a few millimeters taller every year",
]

BLOCKLIST = re.compile(
    r"\b(suicide|murder|rape|porn|sex|nude|terror|massacre|genocide|nazi|hitler|"
    r"shooting|kill(?:ed|ing)?|dead|death|died|abuse|molest|drug|cocaine|heroin)\b",
    re.I,
)

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def run(cmd: list[str], cwd: Path | None = None) -> str:
    log.info("$ %s", " ".join(str(c) for c in cmd))
    p = subprocess.run([str(c) for c in cmd], cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"Command failed ({p.returncode}): {cmd[0]}\n{p.stderr[-2500:]}")
    return p.stdout


def probe_duration(path: Path) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "default=nw=1:nk=1", path])
    return float(out.strip())


def need_env(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        raise SystemExit(f"Missing required environment variable / secret: {name}")
    return val


# --------------------------------------------------------------------------- #
# 1. Topic discovery
# --------------------------------------------------------------------------- #
def topics_reddit() -> list[str]:
    r = requests.get("https://www.reddit.com/r/todayilearned/top.json?t=day&limit=30",
                     headers=UA, timeout=15)
    r.raise_for_status()
    out = []
    for child in r.json()["data"]["children"]:
        d = child["data"]
        if d.get("over_18") or d.get("stickied"):
            continue
        t = re.sub(r"^\s*TIL(\s+(that|of|about))?[\s:,\-]*", "", d.get("title", ""), flags=re.I).strip()
        if 25 <= len(t) <= 300:
            out.append(t)
    return out


def topics_wikipedia() -> list[str]:
    now = datetime.now(timezone.utc)
    url = f"https://en.wikipedia.org/api/rest_v1/feed/featured/{now:%Y/%m/%d}"
    r = requests.get(url, headers=UA, timeout=15)
    r.raise_for_status()
    out = []
    for ev in r.json().get("onthisday", []):
        text = ev.get("text", "").strip()
        if text:
            out.append(f"On this day in {ev.get('year', '')}: {text}")
    return out


def topics_google_trends() -> list[str]:
    r = requests.get("https://trends.google.com/trending/rss?geo=US", headers=UA, timeout=15)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    return [t.text.strip() for t in root.iter("title") if t.text and t.text.strip().lower() != "daily search trends"]


# High-retention, fast-view niches. No history. Edit this list to change what the channel makes.
NICHES = [
    "psychology tricks that explain how people think and behave",
    "dark psychology and body language facts",
    "money and personal-finance facts most people get wrong",
    "weird human body facts",
    "mind-blowing space and universe facts",
    "scary-but-true ocean and deep sea facts",
    "unbelievable animal abilities",
    "technology and AI facts that sound fake but are real",
    "brain facts and simple habits that change how you think",
    "food and health myths people still believe",
    "optical illusions and why your brain gets fooled",
    "survival and life-hack facts everyone should know",
    "sleep and dream science",
    "luxury, billionaire lifestyle and business facts",
    "future technology and science breakthroughs",
]
AVOID = "history, wars, ancient civilizations, historical figures, politics, religion, tragedies, celebrities"


def viral_shorts_titles(niche: str) -> list[str]:
    """Titles of the most-viewed recent Shorts in a niche. Needs YOUTUBE_API_KEY (free, public data only)."""
    key = os.getenv("YOUTUBE_API_KEY", "").strip()
    if not key:
        return []
    from datetime import timedelta
    after = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
    q = " ".join(niche.split()[:4]) + " shorts"
    try:
        r = requests.get("https://www.googleapis.com/youtube/v3/search", timeout=20, params={
            "key": key, "part": "snippet", "type": "video", "videoDuration": "short", "order": "viewCount",
            "q": q, "publishedAfter": after, "maxResults": 12, "regionCode": "US", "relevanceLanguage": "en",
            "safeSearch": "strict"})
        r.raise_for_status()
        titles = [i["snippet"]["title"] for i in r.json().get("items", [])]
        titles = [re.sub(r"#\w+", "", t).strip() for t in titles if not BLOCKLIST.search(t)]
        log.info("Viral Shorts research: %d titles for '%s'", len(titles), q)
        out = [t for t in titles if 10 < len(t) < 100][:8]
        # Also YouTube's own "trending" chart (science/tech + education categories), 1 quota unit each
        for cat in ("28", "27"):
            try:
                tr = requests.get("https://www.googleapis.com/youtube/v3/videos", timeout=20, params={
                    "key": key, "part": "snippet", "chart": "mostPopular", "regionCode": "US",
                    "videoCategoryId": cat, "maxResults": 6})
                if tr.ok:
                    out += [re.sub(r"#\w+", "", i["snippet"]["title"]).strip() for i in tr.json().get("items", [])
                            if not BLOCKLIST.search(i["snippet"]["title"])][:4]
            except Exception:
                pass
        return out[:14]
    except Exception as e:
        log.warning("Viral research failed (continuing without it): %s", e)
        return []


def pick_topic() -> str:
    """Pick a random viral niche; Gemini invents the specific angle. Optionally mix in Google Trends."""
    if os.getenv("USE_TRENDS", "").strip().lower() in {"1", "true", "yes"}:
        try:
            items = [t for t in topics_google_trends() if not BLOCKLIST.search(t)]
            if items and random.random() < 0.3:
                topic = random.choice(items[:10])
                log.info("Chosen topic (google_trends): %s", topic)
                return f"trending now: {topic}"
        except Exception as e:
            log.warning("Google Trends failed: %s", e)

    niche = random.choice(NICHES)
    seed = random.choice(FALLBACK_TOPICS) if random.random() < 0.2 else ""
    topic = f"Niche: {niche}." + (f" Inspiration (optional): {seed}" if seed else "")
    viral_titles = viral_shorts_titles(niche)
    if viral_titles:
        topic += (" Recent top-performing Shorts in this niche (study WHAT makes them click: the angle, the number, "
                  "the curiosity gap. Do NOT copy any title, wording or script; write a completely ORIGINAL, "
                  "factually true Short on a fresh subject in the same style): " + " | ".join(viral_titles))
    log.info("Chosen topic: %s", topic)
    return topic


# --------------------------------------------------------------------------- #
# 2. Gemini: script + title + description
# --------------------------------------------------------------------------- #
class ShortPlan(BaseModel):
    script: str
    title: str
    description_hook: str
    engagement_question: str
    hashtags: list[str]
    tags: list[str]
    search_keyword: str
    image_prompts: list[str]


PROMPT = """You are a top YouTube Shorts scriptwriter and growth strategist.

TOPIC / SEED: {topic}

Write ONE vertical Short about this seed.
You choose the single most shocking, shareable, specific fact inside the niche (not a generic one).
NEVER write about: {avoid}.
Prefer facts that make people say \"wait, what?\" and want to comment or share.
If the seed is a news keyword or a person, pick a timeless, well-established, verifiable
fact about it. Never invent statistics, quotes or events. If unsure, choose a safer fact.

Return JSON with exactly these fields:
- script: the spoken narration ONLY, 85-110 words (30-40 seconds).
  * Sentence 1 is a pattern-interrupt hook of 12 words or fewer that lands in the first 2 seconds
    (a bold claim, surprising number, or direct question). No greetings, no "welcome", no "hey guys".
  * Short punchy sentences. One idea per sentence. Build curiosity, deliver the payoff late.
  * The LAST sentence must loop back to the hook so the Short replays seamlessly
    (e.g. end on a line that flows naturally into the first sentence).
  * Plain text only: no emojis, no hashtags, no stage directions, no "like and subscribe".
- title: curiosity-gap, high-CTR, UNDER 45 characters, no clickbait lies, do NOT include #Shorts.
  Style examples: "Why Nobody Talks About This...", "The Dark Truth Behind Honey", "99% Of People Don't Know This".
- description_hook: ONE punchy sentence summarising the mystery or value, to drive watch time.
- engagement_question: ONE question asking viewers for their opinion, to boost comment velocity.
- hashtags: 4 to 5 high-volume SEO hashtags relevant to the video, including #Shorts.
- tags: 8 to 12 plain-keyword tags (no # symbol) for YouTube search.
- image_prompts: 5 vivid scene descriptions (8-16 words each) for AI-generated vertical background art that
  matches the script in order (hook scene first). Cinematic, dramatic lighting, no text, no logos,
  no real people or celebrities, no brand names.
- search_keyword: exactly 2 English words describing generic, filmable, vertical stock footage
  (concrete visuals like "ocean waves", "city night", "ancient ruins" - never names or abstract ideas).
{feedback}"""


def clean_script(text: str) -> str:
    text = re.sub(r"[\[\(][^\]\)]{0,80}[\]\)]", " ", text)          # stage directions
    text = re.sub(r"[\U00010000-\U0010ffff☀-➿]", "", text)  # emojis
    text = text.replace("*", "").replace("#", "").replace("_", " ")
    return re.sub(r"\s+", " ", text).strip()


def build_title(raw: str) -> str:
    base = re.sub(r"\s*#shorts\b", "", raw, flags=re.I).strip().strip('"\'')
    limit = 55 - len(" #Shorts")
    if len(base) > limit:
        base = base[:limit].rsplit(" ", 1)[0].rstrip(",;:-")
    return f"{base} #Shorts"


def build_hashtags(raw: list[str]) -> list[str]:
    tags = ["#Shorts"]
    for h in raw:
        h = "#" + re.sub(r"[^A-Za-z0-9_]", "", h.lstrip("#"))
        if len(h) > 1 and h.lower() not in {t.lower() for t in tags}:
            tags.append(h)
    for d in ["#Facts", "#DidYouKnow", "#Trending", "#MindBlown"]:
        if len(tags) >= 4:
            break
        if d.lower() not in {t.lower() for t in tags}:
            tags.append(d)
    return tags[:5]


def validate_plan(data: dict) -> dict:
    plan = ShortPlan(**data)
    script = clean_script(plan.script)
    n = len(script.split())
    if not 65 <= n <= 130:
        raise ValueError(f"script has {n} words; need roughly 85-110")

    keyword = " ".join(re.sub(r"[^A-Za-z ]", " ", plan.search_keyword).split()[:2]) or "city night"
    hashtags = build_hashtags(plan.hashtags)

    description = (
        f"{plan.description_hook.strip()}\n\n"
        f"{plan.engagement_question.strip()}\n\n"
        f"{' '.join(hashtags)}"
    )

    tags, seen, total = [], set(), 0
    for t in plan.tags + [h.lstrip("#") for h in hashtags]:
        t = re.sub(r"[^A-Za-z0-9 ]", "", t).strip()
        if t and t.lower() not in seen and total + len(t) + 1 < 450:
            tags.append(t)
            seen.add(t.lower())
            total += len(t) + 1

    return {
        "script": script,
        "title": build_title(plan.title),
        "description": description,
        "tags": tags,
        "search_keyword": keyword,
        "image_prompts": [re.sub(r"\s+", " ", p).strip() for p in plan.image_prompts if p.strip()][:6],
    }


def generate_plan(topic: str) -> dict:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=need_env("GEMINI_API_KEY"))
    # Google retires models for new users over time; fall through the list on 404.
    models = [GEMINI_MODEL] + [m for m in GEMINI_FALLBACK_MODELS if m != GEMINI_MODEL]
    m_idx = 0
    use_schema = True
    feedback = ""
    last_err: Exception | None = None
    for attempt in range(1, 9):
        model = models[m_idx]
        try:
            cfg = dict(response_mime_type="application/json", temperature=0.9)
            if use_schema:
                cfg["response_schema"] = ShortPlan
            resp = client.models.generate_content(
                model=model,
                contents=PROMPT.format(topic=topic, feedback=feedback, avoid=AVOID),
                config=types.GenerateContentConfig(**cfg),
            )
            plan = validate_plan(json.loads(resp.text))
            log.info("Model: %s", model)
            log.info("Title: %s", plan["title"])
            log.info("Keyword: %s | words: %d", plan["search_keyword"], len(plan["script"].split()))
            return plan
        except Exception as e:
            last_err = e
            msg = str(e)
            log.warning("Gemini attempt %d (%s) failed: %s", attempt, model, msg[:300])
            if "NOT_FOUND" in msg or "404" in msg:
                if m_idx + 1 < len(models):
                    m_idx += 1
                    log.info("Switching to model %s", models[m_idx])
                    continue
            elif "INVALID_ARGUMENT" in msg and use_schema:
                use_schema = False  # retry with JSON mime type only
                continue
            elif isinstance(e, ValueError):
                feedback = f"\nYour previous answer was rejected: {e}. Fix that.\n"
            time.sleep(4 * min(attempt, 4))
    raise RuntimeError(f"Gemini failed after retries: {last_err}")


# --------------------------------------------------------------------------- #
# 3. Voiceover (edge-tts, gTTS fallback) + word timings
# --------------------------------------------------------------------------- #
async def _edge_tts(text: str, mp3: Path) -> list[tuple[float, float, str]]:
    import edge_tts

    try:
        comm = edge_tts.Communicate(text, TTS_VOICE, rate=TTS_RATE, boundary="WordBoundary")
    except TypeError:  # older edge-tts without the boundary argument
        comm = edge_tts.Communicate(text, TTS_VOICE, rate=TTS_RATE)

    words: list[tuple[float, float, str]] = []
    with open(mp3, "wb") as f:
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start = chunk["offset"] / 1e7
                words.append((start, start + chunk["duration"] / 1e7, chunk["text"]))
    return words


def even_timings(text: str, duration: float) -> list[tuple[float, float, str]]:
    toks = text.split()
    weights = [max(1, len(t)) for t in toks]
    total, t, out = sum(weights), 0.0, []
    usable = max(0.5, duration - 0.15)
    for tok, w in zip(toks, weights):
        d = usable * w / total
        out.append((t, t + d, tok))
        t += d
    return out


def synthesize(script: str, mp3: Path) -> list[tuple[float, float, str]]:
    words: list[tuple[float, float, str]] = []
    ok = False
    for attempt in range(1, 4):
        try:
            words = asyncio.run(_edge_tts(script, mp3))
            ok = mp3.exists() and mp3.stat().st_size > 2000
            if ok:
                break
        except Exception as e:
            log.warning("edge-tts attempt %d failed: %s", attempt, e)
        time.sleep(3 * attempt)

    if not ok:
        log.warning("Falling back to gTTS (no word timings)")
        from gtts import gTTS
        gTTS(script, lang="en", tld="com").save(str(mp3))
        words = []

    # Prefer the script's own tokens (they carry punctuation) when counts line up.
    toks = script.split()
    if words and len(words) == len(toks):
        words = [(s, e, tok) for (s, e, _), tok in zip(words, toks)]
    return words


# --------------------------------------------------------------------------- #
# 4. Captions (ASS) - bold, centered, uppercase, 2-3 words at a time
# --------------------------------------------------------------------------- #
def ass_time(t: float) -> str:
    cs = int(round(max(0.0, t) * 100))
    return f"{cs // 360000}:{cs % 360000 // 6000:02d}:{cs % 6000 // 100:02d}.{cs % 100:02d}"


def build_ass(words: list[tuple[float, float, str]], total: float) -> str:
    groups, cur = [], []
    for w in words:
        cur.append(w)
        if len(cur) >= 3 or re.search(r"[.!?,;:]$", w[2]):
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)

    header = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {W}\nPlayResY: {H}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,DejaVu Sans,84,&H0000F0FF,&H000000FF,&H00000000,&H64000000,"
        "-1,0,0,0,100,100,0,0,1,8,3,5,70,70,0,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = []
    for i, g in enumerate(groups):
        start = g[0][0]
        nxt = groups[i + 1][0][0] if i + 1 < len(groups) else total
        end = min(nxt, g[-1][1] + 0.6, total)
        if end <= start:
            end = start + 0.3
        text = " ".join(w[2] for w in g).upper().replace("{", "(").replace("}", ")")
        lines.append(f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Default,,0,0,0,,{text}")
    return header + "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# 5. Pexels footage + FFmpeg
# --------------------------------------------------------------------------- #
def pexels_search(query: str) -> list[dict]:
    r = requests.get(
        "https://api.pexels.com/videos/search",
        params={"query": query, "orientation": "portrait", "size": "medium", "per_page": 20},
        headers={"Authorization": need_env("PEXELS_API_KEY")},
        timeout=20,
    )
    r.raise_for_status()
    return [v for v in r.json().get("videos", []) if v.get("duration", 0) >= 5]


def search_clips(query: str) -> list[dict]:
    """Return [{'id','duration','link'}]. Uses Pixabay if PIXABAY_API_KEY is set, else Pexels."""
    pix = os.getenv("PIXABAY_API_KEY", "").strip()
    out: list[dict] = []
    if pix:
        r = requests.get("https://pixabay.com/api/videos/",
                         params={"key": pix, "q": query, "per_page": 20, "safesearch": "true"},
                         timeout=20)
        r.raise_for_status()
        for h in r.json().get("hits", []):
            if h.get("duration", 0) < 5:
                continue
            for size in ("large", "medium", "small"):
                url = (h.get("videos", {}).get(size) or {}).get("url")
                if url:
                    out.append({"id": h["id"], "duration": h["duration"], "link": url})
                    break
        return out
    for v in pexels_search(query):
        f = pick_file(v)
        if f:
            out.append({"id": v["id"], "duration": v["duration"], "link": f["link"]})
    return out


def pick_file(video: dict) -> dict | None:
    files = [f for f in video.get("video_files", [])
             if f.get("file_type") == "video/mp4" and f.get("width") and f.get("height")
             and f["height"] > f["width"]]
    if not files:
        return None
    hd = [f for f in files if f["height"] >= 1920]
    return min(hd, key=lambda f: f["height"]) if hd else max(files, key=lambda f: f["height"])


def download(url: str, dest: Path) -> None:
    with requests.get(url, stream=True, timeout=90) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)


def generate_background(need_seconds: float) -> Path:
    """No API key needed: FFmpeg draws a slowly moving vertical gradient."""
    palettes = [
        ("0x0f2027", "0x2c5364", "0x6a11cb"),
        ("0x1a2a6c", "0xb21f1f", "0xfdbb2d"),
        ("0x141e30", "0x243b55", "0x00c6ff"),
        ("0x42275a", "0x734b6d", "0xee9ca7"),
        ("0x0f0c29", "0x302b63", "0x24243e"),
    ]
    c0, c1, c2 = random.choice(palettes)
    dur = f"{need_seconds + 2:.1f}"
    bg = WORK / "bg.mp4"
    enc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-t", dur, str(bg)]
    try:
        run(["ffmpeg", "-y", "-f", "lavfi", "-i",
             f"gradients=s={W}x{H}:r={FPS}:c0={c0}:c1={c1}:c2={c2}:n=4:speed=0.12:d={dur},hue=h=t*25:s=1.4"] + enc)
    except Exception as e:
        log.warning("gradients source failed (%s); using plain color", e)
        run(["ffmpeg", "-y", "-f", "lavfi", "-i", f"color=c={c0}:s={W}x{H}:r={FPS}:d={dur}"] + enc)
    return bg


def generate_ai_images(prompts: list[str]) -> list[Path]:
    """Free, keyless AI images (Pollinations). Returns downloaded image paths (may be fewer than asked)."""
    from urllib.parse import quote
    paths: list[Path] = []
    style = ", cinematic, dramatic lighting, ultra detailed, vertical composition, no text"
    for i, p in enumerate(prompts[:6]):
        url = (f"https://image.pollinations.ai/prompt/{quote(p + style)}"
               f"?width=1080&height=1920&nologo=true&model=flux&seed={random.randint(1, 10**6)}")
        dest = WORK / f"ai_{i}.jpg"
        for attempt in range(3):
            try:
                r = requests.get(url, headers=UA, timeout=90)
                if r.status_code == 200 and len(r.content) > 15000 and r.content[:2] == b"\xff\xd8":
                    dest.write_bytes(r.content)
                    paths.append(dest)
                    break
                log.warning("AI image %d attempt %d: HTTP %s, %d bytes", i, attempt + 1, r.status_code, len(r.content))
            except Exception as e:
                log.warning("AI image %d attempt %d failed: %s", i, attempt + 1, e)
            time.sleep(4)
    return paths


def build_motion_slideshow(images: list[Path], need_seconds: float) -> Path:
    """Each image gets a slow zoom/pan (Ken Burns), clips are joined into bg.mp4."""
    per = max(3.0, need_seconds / len(images))
    frames = int(per * FPS) + 5
    segs: list[Path] = []
    motions = [
        "z='min(zoom+0.0009,1.25)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'",                 # zoom in
        "z='if(eq(on,0),1.25,max(zoom-0.0009,1.0))':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'",  # zoom out
        "z='1.2':x='(iw-iw/zoom)*on/{f}':y='ih/2-(ih/zoom/2)'",                                  # pan right
        "z='1.2':x='(iw-iw/zoom)*(1-on/{f})':y='ih/2-(ih/zoom/2)'",                              # pan left
    ]
    for i, img in enumerate(images):
        seg = WORK / f"kb_{i}.mp4"
        m = motions[i % len(motions)].replace("{f}", str(frames))
        run(["ffmpeg", "-y", "-loop", "1", "-i", img, "-t", f"{per + 0.2:.2f}",
             "-vf", f"scale=2160:3840:force_original_aspect_ratio=increase,crop=2160:3840,"
                    f"zoompan={m}:d={frames}:s={W}x{H}:fps={FPS},setsar=1,format=yuv420p",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", seg])
        segs.append(seg)
    (WORK / "concat.txt").write_text("".join(f"file '{p.name}'\n" for p in segs))
    bg = WORK / "bg.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "concat.txt", "-c", "copy", "bg.mp4"], cwd=WORK)
    return bg


def fetch_background(keyword: str, need_seconds: float, image_prompts: list[str] | None = None) -> Path:
    if not (os.getenv("PIXABAY_API_KEY", "").strip() or os.getenv("PEXELS_API_KEY", "").strip()):
        if image_prompts:
            try:
                imgs = generate_ai_images(image_prompts)
                if imgs:
                    log.info("Using %d AI images with motion", len(imgs))
                    return build_motion_slideshow(imgs, need_seconds)
            except Exception as e:
                log.warning("AI image background failed: %s", e)
        log.info("No stock-footage key / AI images; generating animated background")
        return generate_background(need_seconds)
    first = keyword.split()[0] if keyword else "nature"
    queries = [keyword, first, "abstract background", "city night", "nature landscape"]
    segments: list[Path] = []
    got = 0.0
    seen: set[int] = set()

    for q in queries:
        try:
            vids = search_clips(q)
        except Exception as e:
            log.warning("Stock footage search '%s' failed: %s", q, e)
            continue
        random.shuffle(vids)
        for v in vids:
            if v["id"] in seen or len(segments) >= 4 or got >= need_seconds:
                continue
            seen.add(v["id"])
            raw, seg = WORK / f"raw_{len(segments)}.mp4", WORK / f"seg_{len(segments)}.mp4"
            try:
                download(v["link"], raw)
                run(["ffmpeg", "-y", "-i", raw, "-an", "-t", "10",
                     "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,"
                            f"crop={W}:{H},fps={FPS},setsar=1",
                     "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                     "-pix_fmt", "yuv420p", seg])
                segments.append(seg)
                got += min(10.0, float(v["duration"]))
            except Exception as e:
                log.warning("Clip %s skipped: %s", v["id"], e)
        if segments and got >= need_seconds:
            break
        if segments:  # have something; stop searching, FFmpeg will loop it
            break

    if not segments:
        log.warning("No usable stock footage; generating gradient background instead")
        return generate_background(need_seconds)

    listing = WORK / "concat.txt"
    listing.write_text("".join(f"file '{s.name}'\n" for s in segments))
    bg = WORK / "bg.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "concat.txt", "-c", "copy", "bg.mp4"], cwd=WORK)
    return bg


def render(bg: Path, mp3: Path, ass: Path, duration: float) -> None:
    run(["ffmpeg", "-y",
         "-stream_loop", "-1", "-i", "bg.mp4",
         "-i", "voice.mp3",
         "-vf", "ass=subs.ass",
         "-map", "0:v:0", "-map", "1:a:0",
         "-t", f"{duration + 0.3:.2f}",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
         "-r", str(FPS), "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
         "-movflags", "+faststart", str(FINAL)], cwd=WORK)


# --------------------------------------------------------------------------- #
# 6. YouTube upload
# --------------------------------------------------------------------------- #
def upload(video: Path, title: str, description: str, tags: list[str]) -> str:
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    info = json.loads(need_env("YOUTUBE_TOKEN_JSON"))
    creds = Credentials.from_authorized_user_info(info, info.get("scopes") or SCOPES)
    try:
        creds.refresh(Request())
    except RefreshError as e:
        raise RuntimeError(
            "YouTube refresh token rejected (invalid_grant). Most common cause: the OAuth consent "
            "screen is still in 'Testing' mode, where refresh tokens expire after 7 days. Publish the "
            "app ('In production') and regenerate the token. Details: " + str(e)
        )

    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    privacy = PRIVACY if PRIVACY in {"private", "unlisted", "public"} else "public"
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": "27",  # Education
            "defaultLanguage": "en",
            "defaultAudioLanguage": "en",
        },
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(str(video), mimetype="video/mp4", chunksize=4 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response, retries = None, 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                log.info("Upload %d%%", int(status.progress() * 100))
        except HttpError as e:
            if e.resp.status in (500, 502, 503, 504) and retries < 6:
                retries += 1
                time.sleep(2 ** retries)
                continue
            raise
    vid = response["id"]
    log.info("Uploaded (%s): https://youtube.com/shorts/%s", privacy, vid)
    return vid


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def write_summary(lines: list[str]) -> None:
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def main() -> int:
    need_env("GEMINI_API_KEY")
    if not DRY_RUN:
        need_env("YOUTUBE_TOKEN_JSON")

    WORK.mkdir(parents=True, exist_ok=True)

    custom = clean_script(os.getenv("CUSTOM_SCRIPT", ""))
    if custom:
        log.info("Using YOUR script (%d words)", len(custom.split()))
        # Gemini only writes the title/description/tags/image ideas for your script.
        plan = generate_plan("Write the title, description, tags and visuals for a Short with exactly this narration: " + custom)
        plan["script"] = custom
        topic = "custom script"
        if os.getenv("CUSTOM_TITLE", "").strip():
            plan["title"] = build_title(os.getenv("CUSTOM_TITLE", ""))
    else:
        topic = pick_topic()
        plan = generate_plan(topic)

    mp3 = WORK / "voice.mp3"
    words = synthesize(plan["script"], mp3)
    duration = probe_duration(mp3)
    log.info("Voiceover: %.1fs", duration)
    if duration > 58:
        log.warning("Voiceover is %.1fs; Short will be long. Consider a faster TTS_RATE.", duration)
    if not words:
        words = even_timings(plan["script"], duration)

    (WORK / "subs.ass").write_text(build_ass(words, duration), encoding="utf-8")
    bg = fetch_background(plan["search_keyword"], duration + 1, plan.get("image_prompts"))
    render(bg, mp3, WORK / "subs.ass", duration)
    log.info("Rendered %s (%.1f MB)", FINAL, FINAL.stat().st_size / 1e6)

    summary = [f"### {plan['title']}", f"Topic: {topic}", f"Keyword: `{plan['search_keyword']}`"]
    if DRY_RUN:
        log.info("DRY_RUN set - skipping upload")
        write_summary(summary + ["_Dry run: not uploaded._"])
        return 0

    vid = upload(FINAL, plan["title"], plan["description"], plan["tags"])
    write_summary(summary + [f"Uploaded: https://youtube.com/shorts/{vid} ({PRIVACY})"])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:
        log.exception("Pipeline failed: %s", exc)
        sys.exit(1)
