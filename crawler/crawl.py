import base64
import io
import json
import os
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
WEBHOOK_URL = os.environ.get("ALERT_WEBHOOK_URL", "").strip()

HEADERS = {"User-Agent": "TokyoOpenNYBot/1.0 (Personal travel schedule checker)"}
JST = timezone(timedelta(hours=9))


def call_gemini(prompt: str, image_bytes: bytes | None = None, mime_type: str = "image/jpeg") -> dict | None:
    if not GEMINI_API_KEY:
        return None
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    parts = [{"text": prompt}]
    if image_bytes:
        parts.append({"inline_data": {"mime_type": mime_type, "data": base64.b64encode(image_bytes).decode("utf-8")}})
    try:
        r = requests.post(url, json={"contents": [{"parts": parts}], "generationConfig": {"responseMimeType": "application/json"}}, timeout=35)
        r.raise_for_status()
        return json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])
    except Exception as e:
        print(f"[Gemini error] {e}")
        return None


def fetch_target_content(url: str) -> tuple[str, bytes | None, str]:
    r = requests.get(url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    ctype = (r.headers.get("Content-Type") or "").lower()
    if ctype.startswith("image/") or url.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
        return "", r.content, ctype.split(";")[0] or "image/jpeg"
    if "application/pdf" in ctype or url.lower().endswith(".pdf"):
        reader = PdfReader(io.BytesIO(r.content))
        return "\n".join(p.extract_text() or "" for p in reader.pages[:8])[:12000], None, ""
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    raw = re.sub(r"\s+", " ", soup.get_text(" ")).strip()
    keywords = r"(年末年始|大晦日|元日|元旦|初売り|12/30|12/31|1/1|1/2|12月30日|12月31日|1月1日|1月2日|New Year|Dec 30|Dec 31|Jan 1|Jan 2|満席|予約可|休業)"
    hits = [raw[max(0, m.start() - 180): m.end() + 260] for m in re.finditer(keywords, raw, re.IGNORECASE)]
    return (" ... ".join(hits[:12]) if hits else raw[:6000])[:12000], None, ""


def crawl_venues(targets: list[dict], previous_by_id: dict) -> tuple[list[dict], list[str]]:
    results, alerts = [], []
    for item in targets:
        vid = item["id"]
        urls = item.get("urls") or []
        extracted, source_url = None, (urls[0] if urls else "")

        for u in urls:
            try:
                text, img_bytes, mime = fetch_target_content(u)
                prompt = f"""
Extract Tokyo New Year operating hours for Dec 30, Dec 31, Jan 1, and Jan 2 for: {item['name']}.
Note: '満席' (Full) or '予約可' (Available) proves it is OPEN.
Return ONLY valid JSON:
{{
  "found_official_ny_notice": boolean,
  "confidence": integer 0-100,
  "dec30": {{"closed": boolean, "open": number, "close": number, "label": "string"}},
  "dec31": {{"closed": boolean, "open": number, "close": number, "label": "string"}},
  "jan1":  {{"closed": boolean, "open": number, "close": number, "label": "string"}},
  "jan2":  {{"closed": boolean, "open": number, "close": number, "label": "string"}},
  "proof": "1-2 sentence English summary",
  "proofJp": "short Japanese quote if present",
  "gotchas": ["short tags"]
}}
TEXT:
{text}
"""
                parsed = call_gemini(prompt, image_bytes=img_bytes, mime_type=mime)
                if parsed:
                    extracted, source_url = parsed, u
                    break
            except Exception as e:
                print(f"[Crawl skip] {vid} ({u}): {e}")

        if extracted and extracted.get("found_official_ny_notice"):
            rec = {
                "id": vid, "name": item["name"], "area": item.get("area", "Tokyo"),
                "category": item.get("category", "food"), "parent_id": item.get("parent_id"),
                "lat": item["lat"], "lng": item["lng"],
                "warmRefuge": item.get("warmRefuge", False), "hasAtm": item.get("hasAtm", False),
                "confidence": max(75, min(98, int(extracted.get("confidence", 90)))),
                "sourceType": "Official Crawled Notice", "sourceUrl": source_url,
                "proof": extracted.get("proof", "Official holiday schedule crawled."),
                "proofJp": extracted.get("proofJp", ""), "gotchas": extracted.get("gotchas", [])[:4],
                "schedule": {
                    "dec30": extracted.get("dec30", {"open": 10, "close": 21, "label": "Normal hours"}),
                    "dec31": extracted.get("dec31", {"open": 10, "close": 20, "label": "Verify hours"}),
                    "jan1":  extracted.get("jan1",  {"open": 10, "close": 20, "label": "Verify hours"}),
                    "jan2":  extracted.get("jan2",  {"open": 10, "close": 21, "label": "Verify hours"})
                }
            }
            prev = previous_by_id.get(vid)
            if item.get("wishlist") and (not prev or prev.get("schedule") != rec["schedule"]):
                alerts.append(
                    f"⭐ **{rec['name']}** updated NY hours!\n"
                    f"• Dec 30: {rec['schedule']['dec30']['label']}\n"
                    f"• Dec 31: {rec['schedule']['dec31']['label']}\n"
                    f"• Jan 1: {rec['schedule']['jan1']['label']}\n"
                    f"• Jan 2: {rec['schedule']['jan2']['label']}"
                )
            results.append(rec)
        elif vid in previous_by_id:
            results.append(previous_by_id[vid])
        elif item.get("parent_id"):
            results.append({
                "id": vid, "name": item["name"], "area": item.get("area", "Tokyo"),
                "category": item.get("category", "cafe"), "parent_id": item["parent_id"],
                "lat": item["lat"], "lng": item["lng"], "confidence": 70,
                "sourceType": "Inside Complex", "proof": "Follows parent building schedule.",
                "gotchas": ["Inside Larger Building"],
                "schedule": {d: {"open": 10, "close": 20, "label": "Follows building"} for d in ("dec30", "dec31", "jan1", "jan2")}
            })

    # Parent-Building Inheritance across all 4 days
    by_id = {v["id"]: v for v in results}
    for v in results:
        pid = v.get("parent_id")
        if pid and pid in by_id:
            parent = by_id[pid]
            for day in ("dec30", "dec31", "jan1", "jan2"):
                if parent["schedule"].get(day, {}).get("closed"):
                    v["schedule"][day] = {"closed": True, "label": f"CLOSED (Parent: {parent['name']})"}
                    v["confidence"] = 96
                    if "Parent Building Closed" not in v["gotchas"]:
                        v["gotchas"].append("Parent Building Closed")
    return results, alerts


def crawl_reddit_buzz() -> list[dict]:
    items = []
    subs = [
        ("r/JapanTravelTips", "https://www.reddit.com/r/JapanTravelTips/search.json?q=Tokyo+%22Jan+1%22+OR+%22Dec+31%22+open&restrict_sr=1&sort=new&t=month&limit=8"),
        ("r/Tokyo", "https://www.reddit.com/r/Tokyo/search.json?q=open+%22Jan+1%22+OR+%22New+Year%22&restrict_sr=1&sort=new&t=month&limit=8")
    ]
    for label, url in subs:
        try:
            r = requests.get(url, headers=HEADERS, timeout=15)
            r.raise_for_status()
            for child in r.json().get("data", {}).get("children", []):
                p = child.get("data", {})
                items.append({
                    "source": label,
                    "date": datetime.fromtimestamp(p.get("created_utc", 0), JST).strftime("%b %d"),
                    "title": p.get("title", ""),
                    "snippet": (p.get("selftext", "") or "")[:220].replace("\n", " "),
                    "url": f"https://www.reddit.com{p.get('permalink', '')}"
                })
        except Exception as e:
            print(f"[Reddit skip] {label}: {e}")
    return items[:12]


def crawl_trains(train_urls: list[str]) -> dict:
    combined = []
    for u in train_urls:
        try:
            text, _, _ = fetch_target_content(u)
            combined.append(f"SOURCE {u}:\n{text[:4000]}")
        except Exception as e:
            print(f"[Train skip] {u}: {e}")
    parsed = call_gemini(
        "Summarize official Tokyo NYE overnight train service (終夜運転) for Dec 31, 2026 – Jan 1, 2027. "
        "Return JSON: {\"summary\":\"string\",\"lines\":[{\"name\":\"string\",\"status\":\"string\"}]}\n\n" + "\n".join(combined)
    )
    if parsed and parsed.get("summary"):
        return parsed
    return {
        "summary": "Watching JR East & Tokyo Metro for the official NYE overnight train (終夜運転) notice.",
        "lines": [
            {"name": "JR East (Yamanote / Chuo-Sobu)", "status": "Historically limited overnight trains; awaiting official notice"},
            {"name": "Tokyo Metro", "status": "Historically NO all-night service (ends ~00:30)"}
        ]
    }


def send_alerts(alerts: list[str]):
    if alerts and WEBHOOK_URL:
        try:
            requests.post(WEBHOOK_URL, json={"content": "🗼 **Tokyo Open Crawler Update**\n" + "\n\n".join(alerts)}, timeout=10)
        except Exception as e:
            print(f"[Webhook error] {e}")


def main():
    targets_data = json.loads((ROOT / "targets.json").read_text(encoding="utf-8"))
    venues_path = DATA_DIR / "venues.json"
    prev_by_id = {v["id"]: v for v in json.loads(venues_path.read_text(encoding="utf-8")).get("venues", [])} if venues_path.exists() else {}

    venues, alerts = crawl_venues(targets_data.get("venues", []), prev_by_id)
    buzz = crawl_reddit_buzz()
    trains = crawl_trains(targets_data.get("train_urls", []))

    now_jst = datetime.now(JST).strftime("%Y-%m-%d %H:%M JST")
    venues_path.write_text(json.dumps({"updated_at": now_jst, "venues": venues}, ensure_ascii=False, indent=2), encoding="utf-8")
    (DATA_DIR / "buzz.json").write_text(json.dumps({"updated_at": now_jst, "items": buzz}, ensure_ascii=False, indent=2), encoding="utf-8")
    (DATA_DIR / "trains.json").write_text(json.dumps({"updated_at": now_jst, **trains}, ensure_ascii=False, indent=2), encoding="utf-8")
    send_alerts(alerts)
    print(f"Done at {now_jst}: {len(venues)} venues, {len(buzz)} buzz posts.")


if __name__ == "__main__":
    main()
