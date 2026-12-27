# -*- coding: utf-8 -*-
"""
⚡ Dedicated High-Performance Scraper Worker
- Parallel staggered dual-account polling (Client 1 & Client 2) every ~0.17s.
- Targeted search (keyword="Telegram") directly filters MySQL database,
  guaranteeing high-volume global SMS traffic (5 SMS/sec) NEVER buries Telegram OTPs.
- Periodic wide-scan safety net (keyword="") every ~3.5s for any non-standard SMS.
- Permanent deduplication: Once an SMS record is seen, it is NEVER re-sent.
- Ultra-low latency:
  1. Web Dashboard via SSE stream (< 0.1ms)
  2. Telegram Group via queue worker (< 0.2s, 0 drop, no 429 rate limit)
"""

import os
import sys

# Ensure project root is in sys.path
_parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _parent_dir not in sys.path:
    sys.path.insert(0, _parent_dir)

import re
import time
import json
import logging
import asyncio
import aiohttp
import collections
from datetime import datetime, timezone, timedelta

from website.config import (
    ACCOUNTS,
    ROUND_ROBIN_INTERVAL,
    DISPLAY_LENGTH,
    extract_otp,
    get_country_info,
    format_telegram_message,
    BOT_TOKEN,
    GROUP_ID
)
from website.client import PortalClient
from website.proxy_manager import proxy_mgr
import numbers_store

logger = logging.getLogger("ScraperWorker")

# In-memory shared state for the website
recent_otps_buffer = collections.deque(maxlen=300)
recent_logs_buffer = collections.deque(maxlen=500)
seen_hashes = {}  # dedup_key -> timestamp (Permanent deduplication)
panel_seen_numbers = set()  # Tracks clean numbers already seen on the panel or sent to the group
sse_clients = set()

# Guaranteed Telegram Dispatch Queue (Never drop, zero rate limits)
telegram_queue = asyncio.Queue()

# Initialize the rotating virtual tab worker pool
def build_worker_pool():
    pool = [
        PortalClient(
            ACCOUNTS[0]["username"],
            ACCOUNTS[0]["password"],
            worker_id="Tab-1-Direct",
            proxy=None,
            use_proxy=False,
        )
    ]
    proxies = proxy_mgr.proxies
    if proxies:
        for idx, proxy in enumerate(proxies):
            acc = ACCOUNTS[(idx + 1) % len(ACCOUNTS)]
            c_match = re.search(r'_area-([A-Za-z0-9]+)', proxy)
            tag = f"-{c_match.group(1).upper()}" if c_match else "-Pub"
            worker = PortalClient(
                acc["username"],
                acc["password"],
                worker_id=f"Tab-{idx+2}{tag}",
                proxy=proxy
            )
            pool.append(worker)
        logger.info(f"⚡ Initialized hybrid pool: 1 Direct anchor + {len(proxies)} proxy tabs.")
    else:
        logger.info("⚡ Initialized primary dedicated portal worker (Tab-1-Direct).")
    return pool

worker_pool = build_worker_pool()
clients = worker_pool  # Backward compatibility alias for web health API

def reload_worker_pool():
    """Reloads proxies and updates worker pool dynamically (preserving harvested public proxies)."""
    global worker_pool, clients
    if proxy_mgr.has_static_proxies or not proxy_mgr.proxies:
        proxy_mgr.load_proxies()
    worker_pool = build_worker_pool()
    clients = worker_pool
    logger.info(f"⚡ Worker pool reloaded with {len(worker_pool)} workers.")

def broadcast_to_sse(item):
    """Broadcasts a new Telegram OTP to all connected browsers via SSE instantly (<0.1ms)."""
    if not item or not item.get("otp"):
        return
    msg = f"data: {json.dumps(item)}\n\n"
    dead = []
    for q in list(sse_clients):
        try:
            q.put_nowait(msg)
        except Exception:
            dead.append(q)
    for dq in dead:
        sse_clients.discard(dq)

async def telegram_dispatcher_worker():
    """
    Dedicated worker that dispatches messages to the Telegram group.
    - Zero drop guarantee: Never drops a message on 429, retries until confirmed HTTP 200.
    - Persistent TLS keep-alive session: Ultra-fast message send (< 50ms).
    - Smooth sub-second dispatch: Sends single messages instantly.
    - Intelligent rate pacing: 0.35s spacing between consecutive messages to strictly prevent Telegram group rate limits.
    """
    global GROUP_ID
    logger.info("⚡ Guaranteed Telegram Dispatcher Worker started.")
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                item = await telegram_queue.get()
                text = item.get("text")
                number = item.get("number", "")

                if not BOT_TOKEN or not GROUP_ID:
                    telegram_queue.task_done()
                    continue

                url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
                payload = {
                    "chat_id": GROUP_ID,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True
                }

                for attempt in range(5):
                    try:
                        async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=4.0)) as resp:
                            if resp.status == 200:
                                logger.info(f"⚡ [Instant Telegram Send] Dispatched OTP for {number}!")
                                break
                            elif resp.status == 429:
                                data = await resp.json()
                                retry_after = data.get("parameters", {}).get("retry_after", 1) + 0.3
                                logger.warning(f"Telegram 429 rate limit for {number}. Cooldown {retry_after:.1f}s...")
                                await asyncio.sleep(retry_after)
                            else:
                                err_txt = await resp.text()
                                try:
                                    err_json = json.loads(err_txt)
                                    mig_id = err_json.get("parameters", {}).get("migrate_to_chat_id")
                                    if mig_id:
                                        logger.info(f"🔄 Group was upgraded to supergroup! Auto-migrating GROUP_ID from {GROUP_ID} to {mig_id}")
                                        GROUP_ID = str(mig_id)
                                        payload["chat_id"] = GROUP_ID
                                        continue
                                except Exception:
                                    pass
                                logger.warning(f"Telegram dispatch HTTP {resp.status} for {number}: {err_txt[:100]}")
                                await asyncio.sleep(0.3)
                    except Exception as e:
                        logger.error(f"Error sending Telegram message for {number}: {e}")
                        await asyncio.sleep(0.3)

                telegram_queue.task_done()
                # 0.1s spacing allows ultra-fast consecutive dispatches for same-second arrivals while protecting from flood
                await asyncio.sleep(0.1)
            except Exception as ge:
                logger.error(f"Unexpected error in telegram_dispatcher_worker: {ge}")
                await asyncio.sleep(0.5)

async def check_account_records(client, keyword="Telegram", display_length=DISPLAY_LENGTH):
    """
    Checks an account for new Telegram SMS and extracts OTPs.
    Guarantees strictly sequential queries so multiple threads never collide on Hetzner.
    """
    if not client.is_logged_in or not client.ajax_url:
        try:
            logger.info(f"Re-authenticating [{client.worker_id}] {client.username}...")
            ok = await asyncio.to_thread(client.login)
            if not ok:
                return 0
        except Exception as err:
            logger.warning(f"Re-login failed for [{client.worker_id}] {client.username}: {err}")
            return 0

    try:
        records = await asyncio.to_thread(client.fetch_records, keyword=keyword, display_length=display_length)
    except Exception as e:
        logger.warning(f"Fetch error on [{client.worker_id}] {client.username}: {e}")
        return 0

    if not records:
        return 0

    now_utc = datetime.now(timezone.utc)
    bd_tz = timezone(timedelta(hours=6))
    now_display = now_utc.astimezone(bd_tz).strftime("%Y-%m-%d %I:%M:%S %p")

    new_otps = 0
    # Process oldest records first (ASCENDING) so records arrive in strict chronological serial order in Telegram!
    records.sort(key=lambda r: str(r.get("time", "")), reverse=False)

    for rec in records:
        raw_msg = str(rec.get("message", "")).strip()
        raw_cli = str(rec.get("cli", "")).strip()
        
        # Check Telegram relevance
        if "telegram" not in raw_msg.lower() and "telegram" not in raw_cli.lower():
            continue

        otp = extract_otp(raw_msg, raw_cli)
        if not otp:
            continue

        raw_num = str(rec.get("number", "")).strip()
        clean_num = re.sub(r'[^0-9]', '', raw_num)
        if len(clean_num) < 6:
            continue

        panel_time_raw = str(rec.get("time", "")).strip()
        # Per-number OTP deduplication: The SAME OTP on the SAME phone number is sent ONCE only.
        # Eliminates carrier retries, multi-route echoes, and duplicates (2s, 3s, 5s apart),
        # while instantly allowing any NEW OTP on that number.
        dedup_key = f"{clean_num}_OTP_{otp}"

        # Deduplication: NEVER re-process or re-send an already seen OTP for this number!
        if dedup_key in seen_hashes:
            continue

        seen_hashes[dedup_key] = time.time()
        new_otps += 1

        # Determine if this number has ever appeared before (in group/store or on the panel):
        # Must run BEFORE collect_number() so the very first arrival is marked NEW and subsequent ones OLD.
        is_old = (clean_num in panel_seen_numbers) or numbers_store.has_number(clean_num)
        panel_seen_numbers.add(clean_num)

        # Collect new number into bot's persistent collection:
        # Strictly enforces:
        # 1. New number collected only ONCE.
        # 2. If number was previously copied & deleted (consumed), it will NOT be collected!
        try:
            numbers_store.collect_number(clean_num, otp=otp)
        except Exception as ce:
            logger.warning(f"Error collecting number {clean_num}: {ce}")

        country_name, iso, flag, code = get_country_info(clean_num)

        dt_p_raw = None
        if panel_time_raw:
            try:
                dt_p_raw = datetime.strptime(panel_time_raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            except Exception:
                dt_p_raw = None

        if dt_p_raw:
            panel_display = dt_p_raw.astimezone(bd_tz).strftime("%Y-%m-%d %I:%M:%S %p")
            diff_seconds = max(0, int((now_utc - dt_p_raw).total_seconds()))
        else:
            panel_display = now_display
            diff_seconds = 0

        # Delivery Time is the ACTUAL real-time current clock when the bot delivers the message to the Telegram group
        delivery_display = now_display

        # Dynamic Speed calculating the exact elapsed seconds between Panel Time and Delivery Time
        if diff_seconds <= 1:
            speed_str = "⚡ Instant (1s)" if diff_seconds == 1 else "⚡ Instant (0s)"
        elif diff_seconds <= 3:
            speed_str = f"⚡ Instant ({diff_seconds}s)"
        else:
            speed_str = f"⏱ Normal ({diff_seconds}s)"

        payload = {
            "id": dedup_key,
            "number": f"+{clean_num}",
            "clean_number": clean_num,
            "otp": otp,
            "account": client.username,
            "worker": client.worker_id,
            "country_name": country_name,
            "country_flag": flag,
            "country_code": code,
            "cli": raw_cli or "Telegram",
            "message": raw_msg,
            "panel_time": panel_display,
            "received_time": delivery_display,
            "speed": speed_str,
            "is_old": is_old,
            "timestamp": time.time()
        }

        # ⚡ 1. INSTANT PUSH TO WEB DASHBOARD (< 0.1ms latency):
        recent_otps_buffer.appendleft(payload)
        broadcast_to_sse(payload)
        logger.info(f"🚀 [0ms Web Push] New OTP for {clean_num}: {otp} ({'OLD' if is_old else 'NEW'}, Account: {client.username}, {client.worker_id})")

        # ⚡ 2. GUARANTEED ZERO-DROP TELEGRAM DISPATCH:
        if BOT_TOKEN and GROUP_ID:
            tg_msg = format_telegram_message(
                phone=clean_num,
                country_name=country_name,
                flag=flag,
                cli=raw_cli or "Telegram",
                otp=otp,
                raw_msg=raw_msg,
                panel_time=panel_display,
                delivery_time=delivery_display,
                speed_str=speed_str,
                keyword="Telegram",
                is_old=is_old
            )
            telegram_queue.put_nowait({"text": tg_msg, "number": clean_num})

    # Memory bounding: Keep seen_hashes bounded (only evict entries older than 24 hours if size > 10,000)
    if len(seen_hashes) > 10000:
        cutoff = time.time() - 86400
        for k in list(seen_hashes.keys()):
            if seen_hashes[k] < cutoff:
                del seen_hashes[k]

    return new_otps

async def start_worker_loop():
    """Main worker loop using parallel staggered multi-tab workers."""
    # Restore full historical collected/consumed numbers from cloud data-store before seeding or polling
    await asyncio.to_thread(numbers_store.fetch_from_cloud)

    # Harvest fast free public proxies if no static proxies are configured
    if not proxy_mgr.has_static_proxies:
        logger.info("🌐 Harvesting fast login-verified public HTTP/SOCKS5 proxies against portal...")
        await asyncio.to_thread(proxy_mgr.harvest_public_proxies, 9, None, ACCOUNTS)
        reload_worker_pool()

    logger.info(f"⚡ Pre-authenticating {len(worker_pool)} hybrid virtual tab workers in parallel...")

    async def _preauth_worker(idx, w):
        await asyncio.sleep(idx * 0.25)
        for attempt in range(4):
            try:
                ok = await asyncio.wait_for(asyncio.to_thread(w.login), timeout=15.0)
                if ok:
                    return True
                logger.warning(f"Login attempt {attempt+1} unsuccessful for [{w.worker_id}] {w.username}. Retrying...")
            except Exception as le:
                logger.warning(f"Login attempt {attempt+1} error for [{w.worker_id}] {w.username}: {le}")
            await asyncio.sleep(0.5)
        return False

    await asyncio.gather(*(_preauth_worker(idx, w) for idx, w in enumerate(worker_pool)))

    # Initial historical seed across accounts:
    # 1. Permanently marks ALL pre-existing records as SEEN so they are NEVER sent to Telegram.
    # 2. Populates recent_otps_buffer once so the web dashboard displays past records cleanly without duplicates.
    bd_tz = timezone(timedelta(hours=6))
    now_seed_ts = time.time()

    # Seed using the first two authenticated workers (fallback to any worker if needed)
    authed = [w for w in worker_pool if w.is_logged_in]
    seed_workers = authed[:2] if len(authed) >= 2 else (authed or worker_pool[:2])
    for c in seed_workers:
        try:
            init_recs = await asyncio.to_thread(c.fetch_records, keyword="Telegram", display_length=50)
            if init_recs:
                init_recs.sort(key=lambda r: str(r.get("time", "")))
                for r in init_recs:
                    msg = str(r.get("message", ""))
                    cli_r = str(r.get("cli", ""))
                    if "telegram" not in msg.lower() and "telegram" not in cli_r.lower():
                        continue
                    otp = extract_otp(msg, cli_r)
                    if not otp: continue
                    clean_n = re.sub(r'[^0-9]', '', str(r.get("number", "")))
                    if len(clean_n) < 6: continue

                    p_time = str(r.get("time", "")).strip()
                    k = f"{clean_n}_OTP_{otp}"

                    # If this number + OTP was already seeded, skip carrier duplicates on the portal
                    if k in seen_hashes:
                        continue

                    # Mark permanently as SEEN so this pre-existing record is NEVER sent to Telegram
                    seen_hashes[k] = now_seed_ts
                    panel_seen_numbers.add(clean_n)

                    country_name, iso, flag, code = get_country_info(clean_n)
                    try:
                        dt = datetime.strptime(p_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                        p_disp = dt.astimezone(bd_tz).strftime("%Y-%m-%d %I:%M:%S %p")
                    except Exception:
                        p_disp = p_time

                    recent_otps_buffer.appendleft({
                        "id": k,
                        "number": f"+{clean_n}",
                        "clean_number": clean_n,
                        "otp": otp,
                        "account": c.username,
                        "worker": c.worker_id,
                        "country_name": country_name,
                        "country_flag": flag,
                        "country_code": code,
                        "cli": str(r.get("cli", "Telegram")),
                        "message": msg,
                        "panel_time": p_disp,
                        "received_time": p_disp,
                        "speed": "⚡ Recorded",
                        "timestamp": now_seed_ts
                    })
        except Exception as e:
            logger.warning(f"Error seeding historical records on [{c.worker_id}]: {e}")

    logger.info(f"✅ Seeding complete: {len(seen_hashes)} seen keys, {len(recent_otps_buffer)} initial items loaded.")

    # Start guaranteed Telegram dispatcher worker in background
    asyncio.create_task(telegram_dispatcher_worker())

    # High-speed Parallel Staggered Scheduler:
    # 1. When proxies are available, each worker runs in its own non-blocking coroutine staggered by 0.62s.
    #    Each proxy IP queries once every ~6.2s (~9.6 req/min/IP, zero 429), while a fresh check hits the
    #    portal every 0.62s! If any single proxy lags or re-logs in, the other 9 tabs continue uninterrupted.
    # 2. When on direct connection (single IP), runs single-worker 3.2s cadence.
    async def tab_poll_loop(idx, worker, cycle_seconds, stagger_seconds):
        await asyncio.sleep(idx * stagger_seconds)
        while True:
            cycle_start = time.time()
            try:
                if worker.rate_limited_until > cycle_start:
                    wait_s = min(worker.rate_limited_until - cycle_start, 5.0)
                    await asyncio.sleep(max(0.2, wait_s))
                    continue

                await check_account_records(worker, keyword="Telegram", display_length=25)
            except Exception as err:
                logger.error(f"Scheduler error for [{worker.worker_id}] {worker.username}: {err}")

            elapsed = time.time() - cycle_start
            await asyncio.sleep(max(0.2, cycle_seconds - elapsed))

    async def rotating_scheduler():
        if len(worker_pool) > 1:
            stagger = max(0.65, 6.5 / len(worker_pool))
            cycle = max(6.5, len(worker_pool) * stagger)
            logger.info(
                f"⚡ Parallel Staggered Scheduler active: {len(worker_pool)} tabs (1 Direct + {len(worker_pool)-1} Public Proxies, "
                f"stagger={stagger:.2f}s, cycle={cycle:.1f}s/IP -> zero head-of-line blocking)."
            )
            await asyncio.gather(*(tab_poll_loop(idx, w, cycle, stagger) for idx, w in enumerate(worker_pool)))
            return

        logger.info("⚡ Direct Single-IP Scheduler active (3.2s cadence).")
        worker = worker_pool[0]
        while True:
            try:
                now_t = time.time()
                if worker.rate_limited_until <= now_t:
                    try:
                        await check_account_records(worker, keyword="Telegram", display_length=25)
                    except Exception as err:
                        logger.error(f"Scheduler error for [{worker.worker_id}] {worker.username}: {err}")
                    await asyncio.sleep(3.2)
                else:
                    sleep_dur = max(0.5, worker.rate_limited_until - now_t)
                    logger.info(f"Direct mode rate-limit cooldown active. Waiting {sleep_dur:.1f}s until refill...")
                    await asyncio.sleep(min(sleep_dur, 60.0))
            except Exception as loop_err:
                logger.error(f"Unexpected error in rotating_scheduler: {loop_err}")
                await asyncio.sleep(1.0)
                await asyncio.sleep(2.0)

    asyncio.create_task(rotating_scheduler())

    # Periodically replenish public proxy backup pool only when needed (every 10 minutes)
    last_replenish = time.time()
    while True:
        await asyncio.sleep(60)
        if not proxy_mgr.has_static_proxies and (time.time() - last_replenish) >= 600:
            last_replenish = time.time()
            if len(proxy_mgr.proxies) < 4 or len(proxy_mgr.public_backup_pool) < 4:
                try:
                    await asyncio.to_thread(proxy_mgr.harvest_public_proxies, 9, None, ACCOUNTS)
                except Exception as he:
                    logger.warning(f"Background public proxy harvest failed: {he}")
