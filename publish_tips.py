"""Render 'tips' Shorts: edge-tts voice over a real Pexels video with timed on-screen text.

Test renderer only: writes MP4s to ./out and uploads nothing.
Fails loudly when no Pexels video is found (no plain-colour fallback by design).
"""
import asyncio
import json
import os
import random
import subprocess
import sys
import tempfile
import time

import requests

PEXELS_API_KEY = os.environ.get("PEXELS_API_KEY", "")
VOICE = os.environ.get("TIPS_VOICE", "en-US-GuyNeural")
OUT_DIR = "out"
FONT = next((p for p in (
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
) if os.path.exists(p)), None)


def log(msg):
    print(msg, flush=True)


def tts(text, path):
    import edge_tts
    asyncio.run(edge_tts.Communicate(text, voice=VOICE, rate="+5%").save(path))


def duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True).stdout
    return float(out.strip())


def find_video(queries, min_seconds):
    for q in queries:
        r = requests.get(
            "https://api.pexels.com/videos/search",
            headers={"Authorization": PEXELS_API_KEY},
            params={"query": q, "orientation": "portrait", "per_page": 15, "size": "medium"},
            timeout=30)
        if r.status_code != 200:
            log(f"  Pexels {r.status_code} for '{q}'")
            continue
        vids = [v for v in r.json().get("videos", []) if v.get("duration", 0) >= min_seconds] \
            or r.json().get("videos", [])
        random.shuffle(vids)
        for v in vids[:5]:
            files = sorted((f for f in v.get("video_files", []) if f.get("quality") in ("hd", "sd")),
                           key=lambda f: f.get("width", 0), reverse=True)
            if files:
                log(f"  Pexels '{q}': video {v.get('id')} ({v.get('duration')}s)")
                return files[0]["link"]
    return None


def download(url, path):
    r = requests.get(url, stream=True, timeout=120)
    r.raise_for_status()
    with open(path, "wb") as f:
        for chunk in r.iter_content(65536):
            f.write(chunk)


def render(tip, tmp):
    audio = os.path.join(tmp, "a.mp3")
    tts(tip["voice"], audio)
    dur = duration(audio)
    total = dur + 1.0
    url = find_video(tip["pexels"], total)
    if not url:
        raise RuntimeError(f"No Pexels video for {tip['id']} {tip['pexels']}")
    raw = os.path.join(tmp, "raw.mp4")
    download(url, raw)

    screens = tip["screens"]
    step = dur / len(screens)
    filters = ["scale=1080:1920:force_original_aspect_ratio=increase", "crop=1080:1920",
               "eq=brightness=-0.08"]
    line_h = 152  # one drawtext per line: a newline inside textfile renders a tofu glyph
    for i, text in enumerate(screens):
        start = round(i * step, 2)
        end = round(total if i == len(screens) - 1 else (i + 1) * step, 2)
        lines = text.split("\n")
        for j, line in enumerate(lines):
            tf = os.path.join(tmp, f"t{i}_{j}.txt")
            with open(tf, "w", encoding="utf-8", newline="") as f:
                f.write(line)
            offset = int((j - (len(lines) - 1) / 2) * line_h)
            filters.append(
                f"drawtext=fontfile={FONT}:textfile={tf}:fontcolor=white:fontsize=88"
                f":box=1:boxcolor=black@0.55:boxborderw=32:x=(w-text_w)/2:y=(h-text_h)/2+({offset})"
                f":enable='between(t,{start},{end})'")
    os.makedirs(OUT_DIR, exist_ok=True)
    out = os.path.join(OUT_DIR, f"tip-{tip['id']}-{tip['slug']}.mp4")
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-stream_loop", "-1", "-i", raw, "-i", audio,
        "-vf", ",".join(filters), "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "fast",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-t", f"{total:.2f}", out], check=True)
    log(f"  OK {out} ({dur:.1f}s voice)")
    return out


DONE_FILE = "tips_done.json"
SITE_URL = "https://reviews.thehappy-healthy-life.com"
DISCLAIMER = "Educational only. Not medical advice. Talk to your doctor."


def yt_access_token():
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": os.environ["YT_CLIENT_ID"],
        "client_secret": os.environ["YT_CLIENT_SECRET"],
        "refresh_token": os.environ["YT_REFRESH_TOKEN"],
        "grant_type": "refresh_token",
    }, timeout=30)
    r.raise_for_status()
    return r.json()["access_token"]


def yt_upload(path, tip, token):
    description = (f"{tip['voice']}\n\n{DISCLAIMER}\n\nMore: {SITE_URL}/?utm_source=youtube&utm_medium=shorts"
                   f"&utm_content=tip-{tip['id']}\n\n#shorts #healthtips")
    meta = {
        "snippet": {"title": tip["title"][:100], "description": description,
                    "tags": ["health tips", "wellness", "over 50", "shorts"], "categoryId": "26"},
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
    }
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    r = requests.post("https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
                      json=meta, headers=headers, timeout=30)
    r.raise_for_status()
    with open(path, "rb") as f:
        data = f.read()
    r2 = requests.put(r.headers["Location"], data=data, timeout=300,
                      headers={"Content-Type": "video/mp4", "Content-Length": str(len(data))})
    r2.raise_for_status()
    return r2.json()["id"]


def publish_next(tips):
    """Render + upload the next unpublished tip (or the ids in TIP_IDS) to YouTube, one per run."""
    done = json.load(open(DONE_FILE, encoding="utf-8")) if os.path.exists(DONE_FILE) else {}
    queue = [t for t in tips if t["id"] not in done]
    if not queue:
        log("All tips already published")
        return
    tip = queue[0]
    log(f"Publishing tip {tip['id']} {tip['slug']}")
    with tempfile.TemporaryDirectory() as tmp:
        path = render(tip, tmp)
        video_id = yt_upload(path, tip, yt_access_token())
    done[tip["id"]] = {"video_id": video_id, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    with open(DONE_FILE, "w", encoding="utf-8") as f:
        json.dump(done, f, indent=2)
    log(f"  Uploaded https://youtube.com/shorts/{video_id}")


IG_DONE_FILE = "tips_ig_done.json"
IG_NEXT_FILE = "ig_tip_next.json"
IG_ASSETS_REPO = "dali-aoun/ig-assets"
IG_API = "https://graph.facebook.com/v19.0"


def _load(path):
    return json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}


def ig_render_next(tips):
    """Phase 1: render the next tip not yet on Instagram and describe it in IG_NEXT_FILE."""
    done = _load(IG_DONE_FILE)
    queue = [t for t in tips if t["id"] not in done]
    if not queue:
        log("All tips already on Instagram")
        return
    tip = queue[0]
    log(f"Instagram: rendering tip {tip['id']} {tip['slug']}")
    with tempfile.TemporaryDirectory() as tmp:
        path = render(tip, tmp)
    caption = f"{tip['voice']}\n\n{DISCLAIMER}\n\nMore guides: link in bio.\n\n#healthtips #over50 #wellness #seniorhealth"
    with open(IG_NEXT_FILE, "w", encoding="utf-8") as f:
        json.dump({"id": tip["id"], "file": os.path.basename(path), "caption": caption}, f)


def ig_publish_next():
    """Phase 2 (after the mp4 is pushed to ig-assets): publish it as a Reel and record it."""
    if not os.path.exists(IG_NEXT_FILE):
        log("Nothing to publish on Instagram")
        return
    nxt = json.load(open(IG_NEXT_FILE, encoding="utf-8"))
    url = f"https://raw.githubusercontent.com/{IG_ASSETS_REPO}/master/ig_reels/{nxt['file']}"
    for _ in range(18):
        if requests.head(url, timeout=10).status_code == 200:
            break
        time.sleep(10)
    else:
        sys.exit(f"Video not reachable on CDN: {url}")
    token, uid = os.environ["INSTAGRAM_ACCESS_TOKEN"], os.environ["INSTAGRAM_USER_ID"]
    r = requests.post(f"{IG_API}/{uid}/media", timeout=60, params={
        "media_type": "REELS", "video_url": url, "caption": nxt["caption"], "access_token": token})
    if r.status_code != 200:
        sys.exit(f"Instagram container failed {r.status_code}: {r.text[:300]}")
    container = r.json()["id"]
    for _ in range(30):
        time.sleep(10)
        status = requests.get(f"{IG_API}/{container}", timeout=30,
                              params={"fields": "status_code", "access_token": token}).json().get("status_code")
        log(f"  Reel status: {status}")
        if status == "FINISHED":
            break
        if status == "ERROR":
            sys.exit("Instagram reel processing failed")
    else:
        sys.exit("Instagram reel processing timed out")
    pub = requests.post(f"{IG_API}/{uid}/media_publish", timeout=60,
                        params={"creation_id": container, "access_token": token})
    if pub.status_code != 200:
        sys.exit(f"Instagram publish failed {pub.status_code}: {pub.text[:300]}")
    done = _load(IG_DONE_FILE)
    done[nxt["id"]] = {"media_id": pub.json().get("id"), "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    with open(IG_DONE_FILE, "w", encoding="utf-8") as f:
        json.dump(done, f, indent=2)
    log(f"  Published reel {pub.json().get('id')}")


def main():
    phase = os.environ.get("IG_PHASE")
    if phase == "publish":  # no rendering, no Pexels needed
        return ig_publish_next()
    if not PEXELS_API_KEY:
        sys.exit("PEXELS_API_KEY missing")
    if not FONT:
        sys.exit("No font found")
    wanted = {s for s in os.environ.get("TIP_IDS", "").replace(" ", "").split(",") if s}
    with open("tips.json", encoding="utf-8") as f:
        tips = [t for t in json.load(f) if not wanted or t["id"] in wanted]
    if phase == "render":
        return ig_render_next(tips)
    if os.environ.get("PUBLISH") == "1":
        return publish_next(tips)
    failed = []
    for tip in tips:
        log(f"Tip {tip['id']} {tip['slug']}")
        with tempfile.TemporaryDirectory() as tmp:
            try:
                render(tip, tmp)
            except Exception as e:  # keep rendering the others, report at the end
                log(f"  FAILED: {e}")
                failed.append(tip["id"])
    if failed:
        sys.exit(f"Failed tips: {failed}")


if __name__ == "__main__":
    main()
