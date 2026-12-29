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
FACEBOOK_CHECK_INTERVAL_MINUTES = 4  # Uses onlyNew=True so quiet checks cost $0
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

    for entry in recent_posts:
        try:
            ts = datetime.fromisoformat(entry["timestamp"])
            if ts < cutoff:
                continue
        except (KeyError, ValueError):
            continue

        norm_old = entry.get("normalized", "")
        if not norm_old:
            continue

        # 1. Overall similarity (catches near-identical cross-posts)
        if SequenceMatcher(None, norm_new, norm_old).ratio() >= 0.80:
            return True

        # 2. Subset word overlap (catches short X post vs. longer Facebook post)
        old_words = set(norm_old.split())
        smaller = min(len(new_words), len(old_words))
        if smaller >= 5 and len(new_words & old_words) / smaller >= 0.80:
            return True

    return False


def record_sent_post(state: dict[str, Any], platform: str, post_id: str, text: str) -> None:
    recent = prune_recent_posts(state.get("recent_posts", []))
    recent.append({
        "platform": platform,
        "id": post_id,
        "normalized": normalize_text(text),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })
    state["recent_posts"] = recent[-MAX_RECENT_POSTS:]


# --- X API v2 Fetcher ---
def x_get(url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {X_BEARER_TOKEN}"}
    resp = requests.get(url, headers=headers, params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def get_x_user_id(username: str) -> str:
    data = x_get(f"https://api.x.com/2/users/by/username/{username}")
    return data["data"]["id"]


def fetch_x_posts(state: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    user_id = state.get("x_user_id")
    if not user_id:
        user_id = get_x_user_id(X_USERNAME)
        state["x_user_id"] = user_id
        save_state(state)

    since_id = state.get("x_last_seen_id")
    params: dict[str, Any] = {
        "max_results": 10 if since_id else 5,
        "expansions": "attachments.media_keys,referenced_tweets.id,referenced_tweets.id.author_id",
        "tweet.fields": "created_at,note_tweet,referenced_tweets,attachments,author_id",
        "media.fields": "url,preview_image_url,type",
        "user.fields": "username",
    }
    if since_id:
        params["since_id"] = since_id

    payload = x_get(f"https://api.x.com/2/users/{user_id}/tweets", params=params)
    raw_posts = payload.get("data", [])
    if not raw_posts:
        return [], False

    includes = payload.get("includes", {})
    media_map = {m["media_key"]: m for m in includes.get("media", [])}
    ref_map = {t["id"]: t for t in includes.get("tweets", [])}
    user_map = {u["id"]: u["username"] for u in includes.get("users", []) if "id" in u and "username" in u}

    is_first_run = since_id is None
    if is_first_run:
        raw_posts = [raw_posts[0]]

    # Oldest -> newest so messages arrive in order
    raw_posts.sort(key=lambda p: int(p["id"]))

    items = []
    for post in raw_posts:
        post_id = post["id"]
        raw_text = post.get("text", "")
        text = post.get("note_tweet", {}).get("text") or raw_text
        rt_match = re.match(r"^RT\s+@(\w+):", raw_text)
        is_retweet = False
        rt_handle = f"@{rt_match.group(1)}" if rt_match else ""
        media_source = post

        for ref in post.get("referenced_tweets", []):
            if ref.get("type") == "retweeted":
                is_retweet = True
                if ref["id"] in ref_map:
                    rt = ref_map[ref["id"]]
                    text = rt.get("note_tweet", {}).get("text") or rt.get("text", "")
                    rt_username = user_map.get(rt.get("author_id", ""), "")
                    if rt_username:
                        rt_handle = f"@{rt_username}"
                    if rt.get("attachments", {}).get("media_keys") and not post.get("attachments", {}).get("media_keys"):
                        media_source = rt
                break

        quoted_parts = []
        for ref in post.get("referenced_tweets", []):
            if ref.get("type") == "quoted" and ref["id"] in ref_map:
                qt = ref_map[ref["id"]]
                qt_text = qt.get("note_tweet", {}).get("text") or qt.get("text", "")
                quoted_parts.append(qt_text)
        if quoted_parts:
            text += "\n\nQuoted post:\n" + "\n".join(quoted_parts)

        image_urls = []
        has_video = False
        for key in media_source.get("attachments", {}).get("media_keys", []):
            media = media_map.get(key)
            if not media:
                continue
            m_type = media.get("type")
            if m_type == "photo" and media.get("url"):
                image_urls.append(media["url"])
            elif m_type in ("video", "animated_gif"):
                has_video = True
                if media.get("preview_image_url"):
                    image_urls.append(media["preview_image_url"])

        items.append({
            "platform": "X",
            "id": post_id,
            "url": f"https://x.com/{X_USERNAME}/status/{post_id}",
            "text": text,
            "images": image_urls[:10],
            "has_video": has_video,
            "is_retweet": is_retweet,
            "rt_handle": rt_handle,
        })

    return items, is_first_run


# --- Facebook Fetcher (via Apify Free Plan) ---
def should_check_facebook(state: dict[str, Any]) -> bool:
    if not APIFY_TOKEN:
        return False
    last_checked = state.get("fb_last_checked")
    if not last_checked:
        return True
    try:
        dt = datetime.fromisoformat(last_checked)
    except ValueError:
        return True
    return datetime.now(timezone.utc) - dt >= timedelta(minutes=FACEBOOK_CHECK_INTERVAL_MINUTES)


def extract_fb_media(post: dict[str, Any]) -> tuple[list[str], bool]:
    images: list[str] = []
    has_video = bool(post.get("isVideo") or post.get("videoUrl"))

    for media in post.get("media", []) or []:
        if not isinstance(media, dict):
            continue
        typename = str(media.get("__typename", "")).lower()
        if "video" in typename or media.get("playable_url") or media.get("is_playable"):
            has_video = True
        url = (
            (media.get("photo_image") or {}).get("uri")
            or (media.get("image") or {}).get("uri")
            or media.get("thumbnail")
            or media.get("url")
        )
        if url and url.startswith("http") and url not in images:
            images.append(url)

    if not images:
        for key in ("thumbnail", "image", "full_picture"):
            val = post.get(key)
            if isinstance(val, str) and val.startswith("http"):
                images.append(val)
                break

    return images[:10], has_video


def fetch_facebook_posts(state: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    if not should_check_facebook(state):
        return [], False

    endpoint = (
        "https://api.apify.com/v2/actors/laptime~facebook-posts-scraper/"
        f"run-sync-get-dataset-items?token={APIFY_TOKEN}"
    )
    body = {
        "startUrls": [FACEBOOK_PAGE_URL],
        "maxPostsPerPage": 3,
        "onlyNew": True,
        "monitorName": "kariv-facebook",
    }
    resp = requests.post(endpoint, json=body, timeout=120)
    resp.raise_for_status()
    raw_posts = resp.json()

    # Record check time right away so we don't overspend Apify credits
    state["fb_last_checked"] = datetime.now(timezone.utc).isoformat()
    save_state(state)

    if not isinstance(raw_posts, list) or not raw_posts:
        return [], False

    seen_ids = set(state.get("fb_seen_ids", []))
    is_first_run = "fb_seen_ids" not in state

    normalized_items = []
    for post in raw_posts:
        post_id = str(post.get("postId") or post.get("id") or post.get("url") or "")
        if not post_id:
            continue
        post_url = post.get("url") or post.get("topLevelUrl") or FACEBOOK_PAGE_URL
        text = post.get("text") or post.get("message") or post.get("caption") or ""
        images, has_video = extract_fb_media(post)
        time_str = post.get("time") or post.get("timestamp") or ""
        normalized_items.append({
            "platform": "Facebook",
            "id": post_id,
            "url": post_url,
            "text": text,
            "images": images,
            "has_video": has_video,
            "time_str": str(time_str),
        })

    if not normalized_items:
        return [], is_first_run

    normalized_items.sort(key=lambda item: item["time_str"])

    if is_first_run:
        # Mark older posts as seen, but leave the newest post to be recorded only after sending
        state["fb_seen_ids"] = [i["id"] for i in normalized_items[:-1]][-50:]
        save_state(state)
        return [normalized_items[-1]], True

    unseen = [i for i in normalized_items if i["id"] not in seen_ids]
    return unseen, False


def fetch_instagram_posts(seen_ids: list[str]) -> list[dict[str, Any]]:
    if not APIFY_TOKEN:
        print("APIFY_TOKEN not set. Skipping Instagram check.")
        return []
    url = f"https://api.apify.com/v2/acts/{IG_ACTOR_ID}/run-sync-get-dataset-items"
    headers = {"Authorization": f"Bearer {APIFY_TOKEN}"}
    payload = {
        "username": [IG_USERNAME],
        "resultsLimit": 3,
        "skipPinnedPosts": True,
        "onlyNew": True,
        "monitorName": IG_MONITOR_NAME,
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=180)
    resp.raise_for_status()
    raw_items = resp.json()
    if not isinstance(raw_items, list):
        return []
    posts = []
    for item in raw_items:
        post_id = str(item.get("id") or item.get("shortCode") or "")
        if not post_id or post_id in seen_ids:
            continue
        caption = (item.get("caption") or "").strip()
        post_url = item.get("url") or f"https://www.instagram.com/p/{item.get('shortCode', '')}/"
        is_video = (item.get("type") or "").lower() == "video"
        images: list[str] = []
        child_posts = item.get("childPosts") or []
        if child_posts:
            for cp in child_posts:
                if isinstance(cp, dict) and cp.get("displayUrl"):
                    images.append(cp["displayUrl"])
        elif item.get("images"):
            images = [img for img in item["images"] if isinstance(img, str) and img]
        elif item.get("displayUrl"):
            images = [item["displayUrl"]]
        posts.append({
            "platform": "Instagram",
            "id": post_id,
            "url": post_url,
            "text": caption,
            "images": images[:10],
            "has_video": is_video,
            "time_str": str(item.get("timestamp") or ""),
        })
    return list(reversed(posts))


def fetch_tiktok_posts(seen_ids: list[str]) -> list[dict[str, Any]]:
    if not APIFY_TOKEN:
        print("APIFY_TOKEN not set. Skipping TikTok check.")
        return []
    url = f"https://api.apify.com/v2/acts/{TT_ACTOR_ID}/run-sync-get-dataset-items"
    headers = {"Authorization": f"Bearer {APIFY_TOKEN}"}
    payload = {
        "profiles": [TT_USERNAME],
        "resultsPerPage": 3,
        "excludePinnedPosts": True,
        "onlyNew": True,
        "monitorName": TT_MONITOR_NAME,
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=180)
    resp.raise_for_status()
    raw_items = resp.json()
    if not isinstance(raw_items, list):
        return []
    posts = []
    for item in raw_items:
        raw_id = item.get("id")
        if not raw_id:
            continue
        post_id = str(raw_id)
        if post_id in seen_ids:
            continue
        caption = (item.get("text") or "").strip()
        post_url = item.get("webVideoUrl") or f"https://www.tiktok.com/@{TT_USERNAME}/video/{post_id}"
        is_slideshow = bool(item.get("isSlideshow"))
        is_video = not is_slideshow
        images: list[str] = []
        if is_slideshow and item.get("slideshowImageUrls"):
            images = [img for img in item["slideshowImageUrls"] if isinstance(img, str) and img]
        else:
            video_meta = item.get("videoMeta") or {}
            cover_url = video_meta.get("coverUrl") or video_meta.get("originalCoverUrl")
            if cover_url:
                images = [cover_url]
        posts.append({
            "platform": "TikTok",
            "id": post_id,
            "url": post_url,
            "text": caption,
            "images": images[:10],
            "has_video": is_video,
            "time_str": str(item.get("createTimeISO") or item.get("createTime") or ""),
        })
    return list(reversed(posts))


# --- Translation (Gemini API: English + Arabic in 1 call) ---
def translate_post(client: genai.Client, text: str) -> dict[str, str]:
    if not text.strip():
        return {
            "english": "(Photo/media post with no text caption)",
            "arabic": "(منشور صورة/وسائط بدون نص)",
        }

    last_exc = None
    result = {"english": "", "arabic": ""}
    for attempt in range(3):
        try:
            response = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=text,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    temperature=0.2,
                ),
            )
            raw = (response.text or "").strip()
            data = json.loads(raw)
            result = {
                "english": str(data.get("english", "")).strip(),
                "arabic": str(data.get("arabic", "")).strip(),
            }
            if result["english"] and result["arabic"]:
                return result
            if attempt < 2:
                print(
                    f"Gemini returned empty translation field "
                    f"(en={bool(result['english'])}, ar={bool(result['arabic'])}); retrying..."
                )
                time.sleep(2)
        except Exception as exc:
            last_exc = exc
            if attempt < 2 and ("503" in str(exc) or "UNAVAILABLE" in str(exc) or "429" in str(exc)):
                wait = 5 * (attempt + 1)
                print(f"Gemini busy ({exc}); retrying in {wait}s...")
                time.sleep(wait)
            else:
                raise last_exc
    if last_exc and not (result["english"] or result["arabic"]):
        raise last_exc
    return result


# --- Telegram Sender ---
def tg_call(bot_token: str, method: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    resp = requests.post(url, json=payload, timeout=30)
    resp.raise_for_status()
    return resp.json()


def send_to_telegram(
    bot_token: str,
    chat_id: str,
    message: str,
    image_urls: list[str],
    caption_placeholder: str,
) -> None:
    if not image_urls:
        tg_call(bot_token, "sendMessage", {
            "chat_id": chat_id,
            "text": message,
        })
        return

    fits_caption = len(message) <= TELEGRAM_CAPTION_LIMIT
    caption = message if fits_caption else caption_placeholder

    try:
        if len(image_urls) == 1:
            res = tg_call(bot_token, "sendPhoto", {
                "chat_id": chat_id,
                "photo": image_urls[0],
                "caption": caption,
            })
            reply_id = res["result"]["message_id"]
        else:
            media_group = []
            for idx, img_url in enumerate(image_urls):
                item = {"type": "photo", "media": img_url}
                if idx == 0:
                    item["caption"] = caption
                media_group.append(item)
            res = tg_call(bot_token, "sendMediaGroup", {
                "chat_id": chat_id,
                "media": media_group,
            })
            reply_id = res["result"][0]["message_id"]
    except requests.RequestException as exc:
        print(f"Image send failed ({exc}); falling back to text message.")
        tg_call(bot_token, "sendMessage", {
            "chat_id": chat_id,
            "text": message,
        })
        return

    if not fits_caption:
        tg_call(bot_token, "sendMessage", {
            "chat_id": chat_id,
            "text": message,
            "reply_to_message_id": reply_id,
        })


# --- Main Loop ---
def process_items(
    client: genai.Client,
    state: dict[str, Any],
    items: list[dict[str, Any]],
    platform_key: str,
) -> None:
    for item in items:
        post_id = item["id"]
        text = item["text"]
        platform = item["platform"]

        if is_duplicate_post(text, state.get("recent_posts", [])):
            print(f"Skipping duplicate {platform} post {post_id}")
        else:
            translations = translate_post(client, text)

            # 1. Send English version to English bot
            en_footer = (
                f"\n\nVideo/GIF — watch on {platform}: {item['url']}"
                if item["has_video"]
                else f"\n\nOriginal on {platform}: {item['url']}"
            )
            if item.get("is_retweet"):
                en_header = (
                    f"Retweet of {item['rt_handle']}:\n\n"
                    if item.get("rt_handle")
                    else "Retweet:\n\n"
                )
            else:
                en_header = ""
            en_message = f"{en_header}{translations['english']}{en_footer}"
            send_to_telegram(
                EN_BOT_TOKEN,
                EN_CHAT_ID,
                en_message,
                item["images"],
                "Translated post below ↓",
            )

            # 2. Send Arabic version to Arabic bot (if configured)
            if AR_BOT_TOKEN and AR_CHAT_ID and translations["arabic"]:
                ar_footer = (
                    f"\n\nفيديو/GIF — شاهد على {platform}: {item['url']}"
                    if item["has_video"]
                    else f"\n\nالمنشور الأصلي على {platform}: {item['url']}"
                )
                if item.get("is_retweet"):
                    ar_header = (
                        f"إعادة نشر لـ {item['rt_handle']}:\n\n"
                        if item.get("rt_handle")
                        else "إعادة نشر:\n\n"
                    )
                else:
                    ar_header = ""
                ar_message = f"{ar_header}{translations['arabic']}{ar_footer}"
                send_to_telegram(
                    AR_BOT_TOKEN,
                    AR_CHAT_ID,
                    ar_message,
                    item["images"],
                    "الترجمة أدناه ↓",
                )
            elif AR_BOT_TOKEN and AR_CHAT_ID and not translations["arabic"]:
                print(f"WARNING: Empty Arabic translation for {platform} post {post_id}; skipped Arabic channel.")

            record_sent_post(state, platform, post_id, text)
            print(f"Sent {platform} post {post_id}")

        # Persist progress after every processed item
        if platform_key == "x":
            state["x_last_seen_id"] = post_id
        elif platform_key == "instagram":
            seen = state.get("ig_seen_ids", [])
            if post_id not in seen:
                seen.append(post_id)
            state["ig_seen_ids"] = seen[-50:]
        elif platform_key == "tiktok":
            seen = state.get("tt_seen_ids", [])
            if post_id not in seen:
                seen.append(post_id)
            state["tt_seen_ids"] = seen[-50:]
        else:
            seen = state.get("fb_seen_ids", [])
            if post_id not in seen:
                seen.append(post_id)
            state["fb_seen_ids"] = seen[-50:]
        save_state(state)


def main() -> None:
    local_now = datetime.now(LOCAL_TZ)
    if not (ACTIVE_HOUR_START <= local_now.hour < ACTIVE_HOUR_END):
        print(f"Outside active hours ({local_now.strftime('%H:%M')} Israel time). Skipping scan.")
        return

    state = load_state()
    state["recent_posts"] = prune_recent_posts(state.get("recent_posts", []))
    client = genai.Client()  # Reads GEMINI_API_KEY automatically

    # 1. Check X (@KarivGilad)
    try:
        x_items, _ = fetch_x_posts(state)
        if x_items:
            process_items(client, state, x_items, "x")
        else:
            print("No new X posts.")
    except Exception as exc:
        print(f"X check failed: {exc}")

    # 2. Check Facebook, Instagram, and TikTok every 5 minutes
    try:
        if should_check_facebook(state):
            fb_items, _ = fetch_facebook_posts(state)
            if fb_items:
                process_items(client, state, fb_items, "facebook")
            else:
                print("No new Facebook posts.")
            try:
                ig_seen_ids = state.setdefault("ig_seen_ids", [])
                ig_items = fetch_instagram_posts(ig_seen_ids)
                if ig_items:
                    process_items(client, state, ig_items, "instagram")
                else:
                    print("No new Instagram posts.")
            except Exception as exc:
                print(f"Instagram check failed: {exc}")
            try:
                tt_seen_ids = state.setdefault("tt_seen_ids", [])
                tt_items = fetch_tiktok_posts(tt_seen_ids)
                if tt_items:
                    process_items(client, state, tt_items, "tiktok")
                else:
                    print("No new TikTok posts.")
            except Exception as exc:
                print(f"TikTok check failed: {exc}")
        else:
            print("Skipping Facebook check (interval not reached yet).")
    except Exception as exc:
        print(f"Facebook check failed: {exc}")


if __name__ == "__main__":
    main()
