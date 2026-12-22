#!/usr/bin/env python3
"""
Annes IPTV — Auto Emergency Fallback Pool & Silent Broken-Channel Telegram Notifier
Runs via GitHub Actions every 6 hours (or manually).
"""
import concurrent.futures
import datetime
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

OPEN_SOURCES = [
    "https://iptv-org.github.io/iptv/countries/dz.m3u",
    "https://iptv-org.github.io/iptv/countries/ma.m3u",
    "https://iptv-org.github.io/iptv/countries/eg.m3u",
    "https://iptv-org.github.io/iptv/countries/qa.m3u",
    "https://iptv-org.github.io/iptv/countries/sa.m3u",
    "https://iptv-org.github.io/iptv/countries/ae.m3u",
    "https://iptv-org.github.io/iptv/categories/sports.m3u",
    "https://iptv-org.github.io/iptv/categories/news.m3u",
]

FORBIDDEN_DOMAINS = ("elahmad.ru",)
ALERT_THRESHOLD = 3          # Minimum distinct devices before Telegram alert
ALERT_COOLDOWN_MS = 12 * 3600 * 1000  # 12 hours between repeat alerts for same channel


def normalize_key(raw: str) -> str:
    s = raw.lower()
    s = re.sub(r"\[[^\]]*]|\([^)]*\)", " ", s)
    s = re.sub(r"\b(fhd|uhd|hd|sd|4k|hevc|h265|vip|backup|server\s*\d+|live)\b", " ", s)
    s = re.sub(r"[^\w\s]+", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()


def fetch_text(url: str, timeout: int = 10) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "AnnesIPTV-Bot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def parse_m3u(text: str):
    entries = []
    current_name = None
    current_tvg_id = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            m_id = re.search(r'tvg-id="([^"]*)"', line)
            current_tvg_id = m_id.group(1).strip() if m_id else ""
            current_name = line.split(",", 1)[-1].strip() if "," in line else ""
        elif line.startswith("http") and current_name:
            if not any(bad in line.lower() for bad in FORBIDDEN_DOMAINS):
                entries.append((current_name, current_tvg_id, line))
            current_name = None
            current_tvg_id = None
    return entries


def verify_stream(url: str) -> bool:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "VLC/3.0.18"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status != 200:
                return False
            chunk = resp.read(256).decode("utf-8", errors="ignore")
            return "#EXTM3U" in chunk or resp.headers.get("Content-Type", "").startswith("video/")
    except Exception:
        return False


def update_emergency_fallbacks():
    candidates = {}
    for src in OPEN_SOURCES:
        try:
            text = fetch_text(src)
            for name, tvg_id, url in parse_m3u(text):
                key = normalize_key(name)
                if len(key) < 3:
                    continue
                candidates.setdefault(key, [])
                if url not in candidates[key] and len(candidates[key]) < 3:
                    candidates[key].append(url)
                if tvg_id:
                    tid = tvg_id.lower()
                    candidates.setdefault(tid, [])
                    if url not in candidates[tid] and len(candidates[tid]) < 3:
                        candidates[tid].append(url)
        except Exception as e:
            print(f"[warn] source failed {src}: {e}")

    # Verify unique URLs concurrently (capped for fast CI execution)
    unique_urls = list({u for urls in candidates.values() for u in urls})[:400]
    working = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        futures = {pool.submit(verify_stream, u): u for u in unique_urls}
        for fut in concurrent.futures.as_completed(futures):
            u = futures[fut]
            try:
                if fut.result():
                    working.add(u)
            except Exception:
                pass

    verified_channels = {}
    for key, urls in candidates.items():
        ok = [u for u in urls if u in working]
        if ok:
            verified_channels[key] = ok[:2]

    out = {
        "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(verified_channels),
        "channels": verified_channels,
    }
    with open("emergency_fallbacks.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"[ok] emergency_fallbacks.json updated with {len(verified_channels)} verified channel keys")


def process_firebase_and_telegram():
    fb_url = os.environ.get("FIREBASE_DB_URL", "").strip().rstrip("/")
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not fb_url:
        print("[info] FIREBASE_DB_URL not set; skipping broken-channel check")
        return

    try:
        raw = fetch_text(f"{fb_url}/broken_channels.json", timeout=10)
        data = json.loads(raw) if raw and raw != "null" else {}
    except Exception as e:
        print(f"[warn] Could not read Firebase broken_channels: {e}")
        return

    now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - 24 * 3600 * 1000  # Count reports from last 24h
    alerts = []

    for key, entry in data.items():
        if not isinstance(entry, dict):
            continue
        meta = entry.get("meta") or {}
        reports = entry.get("reports") or {}
        recent_devices = [
            dev for dev, rep in reports.items()
            if isinstance(rep, dict) and rep.get("timestamp", 0) >= cutoff_ms
        ]
        last_notified = meta.get("lastNotifiedAt", 0)
        if len(recent_devices) >= ALERT_THRESHOLD and (now_ms - last_notified) >= ALERT_COOLDOWN_MS:
            alerts.append((key, meta.get("channel", key), meta.get("group", ""), len(recent_devices)))

    if not alerts:
        print("[info] No channels crossed the broken-report threshold")
        return

    if tg_token and tg_chat:
        lines = ["🔴 <b>تنبيه قنوات معطلة — Annes IPTV</b>\n"]
        for _, ch_name, grp, cnt in sorted(alerts, key=lambda x: -x[3]):
            grp_txt = f" ({grp})" if grp else ""
            lines.append(f"• <b>{ch_name}</b>{grp_txt} — <code>{cnt}</code> مستخدمين")
        msg = "\n".join(lines)
        payload = urllib.parse.urlencode({
            "chat_id": tg_chat,
            "text": msg,
            "parse_mode": "HTML",
        }).encode("utf-8")
        try:
            req = urllib.request.Request(f"https://api.telegram.org/bot{tg_token}/sendMessage", data=payload)
            urllib.request.urlopen(req, timeout=10).read()
            print(f"[ok] Sent Telegram alert for {len(alerts)} broken channels")
            # Mark lastNotifiedAt in Firebase
            for key, _, _, _ in alerts:
                patch_body = json.dumps({"lastNotifiedAt": now_ms}).encode("utf-8")
                preq = urllib.request.Request(
                    f"{fb_url}/broken_channels/{key}/meta.json",
                    data=patch_body,
                    method="PATCH",
                    headers={"Content-Type": "application/json"},
                )
                urllib.request.urlopen(preq, timeout=6).read()
        except Exception as e:
            print(f"[warn] Telegram send failed: {e}")
    else:
        print(f"[info] {len(alerts)} broken channels ready for alert (set TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID)")


if __name__ == "__main__":
    update_emergency_fallbacks()
    process_firebase_and_telegram()
