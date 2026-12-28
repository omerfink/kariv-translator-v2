import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from google import genai
from google.genai import types

# --- Configuration ---
X_USERNAME = "KarivGilad"
FACEBOOK_PAGE_URL = "https://www.facebook.com/RabbiGiladKariv/"
FACEBOOK_CHECK_INTERVAL_MINUTES = 15  # Uses onlyNew=True so quiet checks cost $0
IG_USERNAME = "gilad.kariv"
IG_ACTOR_ID = "laptime~instagram-post-scraper"
IG_MONITOR_NAME = "kariv-instagram"
TT_USERNAME = "gilad_kariv"
TT_ACTOR_ID = "laptime~tiktok-profile-scraper"
TT_MONITOR_NAME = "kariv-tiktok"
ACTIVE_HOUR_START = 7   # 07:00 Israel time
ACTIVE_HOUR_END = 24    # 00:00 (midnight) Israel time
LOCAL_TZ = ZoneInfo("Asia/Jerusalem")
DEDUP_WINDOW_HOURS = 72
MAX_RECENT_POSTS = 60

STATE_FILE = Path("state.json")
TELEGRAM_CAPTION_LIMIT = 1024
GEMINI_MODEL = "gemini-3.8-flash"

# --- Secrets (loaded from GitHub Actions Secrets / environment variables) ---
X_BEARER_TOKEN = os.environ["X_BEARER_TOKEN"]
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "").strip()

EN_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
EN_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

AR_BOT_TOKEN = os.environ.get("AR_TELEGRAM_BOT_TOKEN", "").strip()
AR_CHAT_ID = os.environ.get("AR_TELEGRAM_CHAT_ID", "").strip()

SYSTEM_PROMPT = os.environ.get("SYSTEM_PROMPT", "").strip()


# --- State Management ---
def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


# --- Cross-Platform Deduplication ---
def normalize_text(text: str) -> str:
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[#@]\S+", "", text)
    text = re.sub(r"[^\w\u0590-\u05FF\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def prune_recent_posts(recent_posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=DEDUP_WINDOW_HOURS)
    kept = []
    for entry in recent_posts:
        try:
            ts = datetime.fromisoformat(entry["timestamp"])
            if ts >= cutoff:
                kept.append(entry)
        except (KeyError, ValueError):
            continue
    return kept[-MAX_RECENT_POSTS:]


def is_duplicate_post(new_text: str, recent_posts: list[dict[str, Any]]) -> bool:
    norm_new = normalize_text(new_text)
    if len(norm_new) < 20:
        return False

    new_words = set(norm_new.split())
cutoff = datetime.now(timezone.utc) - timedelta(hours=DEDUP_WINDOW_HOURS)
