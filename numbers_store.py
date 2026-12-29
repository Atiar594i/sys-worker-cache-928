# -*- coding: utf-8 -*-
"""
⚡ Centralized Numbers Store
Shared between Scraper Worker (website/worker.py) and Telegram Bot (bot.py).
Strictly enforces:
1. New phone numbers with Telegram OTP are collected only ONCE into the bot's collection.
2. If a number was previously copied & deleted (consumed), it is PERMANENTLY blacklisted and NEVER collected again.
3. Automatically synchronizes across processes via consumed_store.json and config.json.
4. Syncs with GitHub data-store branch when GITHUB_TOKEN is available.
"""

import os
import re
import json
import time
import atexit
import base64
import logging
import threading
import requests

logger = logging.getLogger("NumbersStore")

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
STORE_FILE = os.path.join(ROOT_DIR, "consumed_store.json")
CONFIG_FILE = os.path.join(ROOT_DIR, "config.json")

_lock = threading.Lock()
_disk_io_lock = threading.Lock()
_cloud_sync_lock = threading.Lock()
_last_mtime = 0.0
_last_stat_check = 0.0
_disk_dirty_event = threading.Event()
_disk_writer_started = False
SUPER_ADMIN_ID = 5597944494

_consumed_set = set()
_collected_set = set()
_cloud_sync_thread = None
_last_cloud_sync_time = 0.0
_cloud_loaded = False

def _clean_number(num_str):
    if not num_str:
        return ""
    s = str(num_str).strip()
    if s.isdigit():
        return s
    return re.sub(r'[^0-9]', '', s).strip()

def reload_from_disk(force=False):
    """Reloads consumed and collected numbers from disk (checking both STORE_FILE and CONFIG_FILE)."""
    global _last_mtime, _last_stat_check, _consumed_set, _collected_set
    now = time.time()
    if not force and _consumed_set and (now - _last_stat_check) < 2.0:
        return
    with _disk_io_lock:
        if not force and _consumed_set and (time.time() - _last_stat_check) < 2.0:
            return
        _last_stat_check = time.time()
        files_to_check = [f for f in (STORE_FILE, CONFIG_FILE) if os.path.exists(f)]
        if not files_to_check:
            return

        try:
            max_mtime = max(os.path.getmtime(f) for f in files_to_check)
            if not force and max_mtime <= _last_mtime and _consumed_set:
                return

            new_consumed = set()
            new_collected = set()

            for target_file in files_to_check:
                try:
                    with open(target_file, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    for n in data.get("consumed_numbers", []):
                        cn = _clean_number(n)
                        if cn:
                            new_consumed.add(cn)
                    for n in data.get("collected_numbers", []):
                        cn = _clean_number(n)
                        if cn:
                            new_collected.add(cn)
                except Exception as ef:
                    logger.debug(f"Error reading {target_file}: {ef}")

            # Invariant: collected numbers CANNOT contain any consumed number
            new_collected = new_collected - new_consumed

            with _lock:
                _consumed_set = new_consumed
                _collected_set = new_collected
            _last_mtime = max_mtime
            logger.debug(f"NumbersStore reloaded: {len(_collected_set)} collected, {len(_consumed_set)} consumed.")
        except Exception as e:
            logger.warning(f"Error reading numbers store: {e}")

def _save_to_disk():
    """Atomically saves the in-memory sets to consumed_store.json and config.json without blocking _lock."""
    global _last_mtime, _last_stat_check
    with _lock:
        consumed_list = sorted(list(_consumed_set))
        collected_list = sorted(list(_collected_set - _consumed_set))

    with _disk_io_lock:
        # 1. Update consumed_store.json
        try:
            store_data = {}
            if os.path.exists(STORE_FILE):
                try:
                    with open(STORE_FILE, "r", encoding="utf-8") as f:
                        store_data = json.load(f)
                except Exception:
                    pass
            store_data["consumed_numbers"] = consumed_list
            store_data["collected_numbers"] = collected_list
            store_data["last_updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

            tmp_store = f"{STORE_FILE}.tmp"
            with open(tmp_store, "w", encoding="utf-8") as f:
                json.dump(store_data, f, separators=(",", ":"), ensure_ascii=False)
            os.replace(tmp_store, STORE_FILE)
        except Exception as se:
            logger.warning(f"Error saving {STORE_FILE}: {se}")

        # 2. Update config.json
        try:
            cfg_data = {}
            if os.path.exists(CONFIG_FILE):
                try:
                    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                        cfg_data = json.load(f)
                except Exception:
                    pass
            cfg_data["consumed_numbers"] = consumed_list
            cfg_data["collected_numbers"] = collected_list

            tmp_cfg = f"{CONFIG_FILE}.tmp"
            with open(tmp_cfg, "w", encoding="utf-8") as f:
                json.dump(cfg_data, f, separators=(",", ":"), ensure_ascii=False)
            os.replace(tmp_cfg, CONFIG_FILE)
        except Exception as ce:
            logger.warning(f"Error saving {CONFIG_FILE}: {ce}")

        # Record mtime AFTER both writes so we don't needlessly re-parse our own write
        files_existing = [f for f in (STORE_FILE, CONFIG_FILE) if os.path.exists(f)]
        if files_existing:
            _last_mtime = max(os.path.getmtime(f) for f in files_existing)
        _last_stat_check = time.time()

def _disk_writer_loop():
    """Coalesces rapid collect_number writes off the asyncio event loop thread."""
    while True:
        _disk_dirty_event.wait()
        time.sleep(0.6)
        _disk_dirty_event.clear()
        try:
            _save_to_disk()
        except Exception as e:
            logger.warning(f"Background disk writer error: {e}")

def _ensure_disk_writer():
    global _disk_writer_started
    if not _disk_writer_started:
        _disk_writer_started = True
        threading.Thread(target=_disk_writer_loop, daemon=True).start()

def _schedule_disk_save():
    _ensure_disk_writer()
    _disk_dirty_event.set()

def _flush_on_exit():
    if _disk_dirty_event.is_set():
        _disk_dirty_event.clear()
        try:
            _save_to_disk()
        except Exception:
            pass

atexit.register(_flush_on_exit)

def _get_github_token():
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        try:
            if os.path.exists(CONFIG_FILE):
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    token = json.load(f).get("github_token", "")
        except Exception:
            pass
    return token

def fetch_from_cloud():
    """Fetches and merges consumed_numbers and collected_numbers from GitHub data-store branch."""
    global _cloud_loaded
    token = _get_github_token()
    if not token:
        return False

    repo = "Atiar594i/sys-worker-cache-928"
    url = f"https://api.github.com/repos/{repo}/contents/consumed_store.json?ref=data-store"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json"
    }
    try:
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code == 200:
            content_str = base64.b64decode(res.json().get("content", "")).decode("utf-8")
            data = json.loads(content_str)
            with _lock:
                for n in data.get("consumed_numbers", []):
                    cn = _clean_number(n)
                    if cn:
                        _consumed_set.add(cn)
                for n in data.get("collected_numbers", []):
                    cn = _clean_number(n)
                    if cn and cn not in _consumed_set:
                        _collected_set.add(cn)
                _collected_set.difference_update(_consumed_set)
            _save_to_disk()
            _cloud_loaded = True
            logger.info(f"☁️ Cloud store loaded: {len(_collected_set)} collected, {len(_consumed_set)} consumed.")
            return True
    except Exception as e:
        logger.warning(f"Exception fetching cloud store: {e}")
    return False

def get_snapshot():
    """Returns (consumed_list, collected_list) synced with disk without dropping numbers."""
    reload_from_disk()
    with _lock:
        consumed_list = sorted(list(_consumed_set))
        collected_list = sorted(list(_collected_set - _consumed_set))
    return consumed_list, collected_list

def _read_config_metadata():
    """Reads admins, admins_loaded, accounts, and seen_hashes safely from config.json."""
    if not os.path.exists(CONFIG_FILE):
        return {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _merge_admins(cfg_data, cloud_data):
    """Computes authoritative admin list: honors config.json once admins_loaded is True, else unions cloud + config."""
    admins = []
    seen = set()

    def _add(val):
        try:
            aid = int(val)
            if aid not in seen:
                seen.add(aid)
                admins.append(aid)
        except Exception:
            pass

    if cfg_data.get("admins_loaded") and isinstance(cfg_data.get("admins"), list):
        for a in cfg_data.get("admins", []):
            _add(a)
    else:
        for a in (cloud_data.get("admins", []) if isinstance(cloud_data, dict) else []):
            _add(a)
        for a in (cfg_data.get("admins", []) if isinstance(cfg_data, dict) else []):
            _add(a)

    _add(SUPER_ADMIN_ID)
    return admins

def trigger_cloud_sync():
    """Triggers background sync to GitHub data-store branch without overwriting admins or accounts."""
    token = _get_github_token()
    if not token:
        return

    repo = "Atiar594i/sys-worker-cache-928"

    def _sync_worker():
        global _cloud_loaded
        with _cloud_sync_lock:
            url = f"https://api.github.com/repos/{repo}/contents/consumed_store.json?ref=data-store"
            headers = {
                "Authorization": f"token {token}",
                "Accept": "application/vnd.github.v3+json"
            }
            for attempt in range(2):
                try:
                    res = requests.get(url, headers=headers, timeout=10)
                    sha = None
                    cloud_data = {}
                    if res.status_code == 200:
                        res_json = res.json()
                        sha = res_json.get("sha")
                        try:
                            content_str = base64.b64decode(res_json.get("content", "")).decode("utf-8")
                            cloud_data = json.loads(content_str)
                            with _lock:
                                for n in cloud_data.get("consumed_numbers", []):
                                    cn = _clean_number(n)
                                    if cn:
                                        _consumed_set.add(cn)
                                for n in cloud_data.get("collected_numbers", []):
                                    cn = _clean_number(n)
                                    if cn and cn not in _consumed_set:
                                        _collected_set.add(cn)
                                _collected_set.difference_update(_consumed_set)
                            _cloud_loaded = True
                        except Exception:
                            cloud_data = {}

                    with _lock:
                        consumed_list = sorted(list(_consumed_set))
                        collected_list = sorted(list(_collected_set - _consumed_set))

                    cfg_data = _read_config_metadata()
                    admins_list = _merge_admins(cfg_data, cloud_data)
                    accounts_list = cfg_data.get("accounts") or cloud_data.get("accounts") or []
                    seen_hashes_list = (cloud_data.get("seen_hashes") or cfg_data.get("seen_hashes") or [])[-1000:]

                    store_data = {
                        "admins": admins_list,
                        "accounts": accounts_list,
                        "consumed_numbers": consumed_list,
                        "collected_numbers": collected_list,
                        "seen_hashes": seen_hashes_list,
                        "last_updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    }
                    raw_bytes = json.dumps(store_data, indent=2).encode("utf-8")
                    content_b64 = base64.b64encode(raw_bytes).decode("ascii")

                    payload = {
                        "message": "Sync cloud store (data-store branch)",
                        "content": content_b64,
                        "branch": "data-store"
                    }
                    if sha:
                        payload["sha"] = sha

                    put_res = requests.put(
                        f"https://api.github.com/repos/{repo}/contents/consumed_store.json",
                        headers=headers,
                        json=payload,
                        timeout=10
                    )
                    if put_res.status_code in [200, 201]:
                        logger.info(f"✅ Cloud store synced: {len(collected_list)} collected, {len(consumed_list)} consumed, {len(admins_list)} admins.")
                        break
                    if put_res.status_code == 409 and attempt == 0:
                        time.sleep(0.4)
                        continue
                    logger.warning(f"Cloud store sync returned status {put_res.status_code}")
                    break
                except Exception as e:
                    logger.warning(f"Exception during cloud store sync: {e}")
                    break

    threading.Thread(target=_sync_worker, daemon=True).start()

def collect_number(raw_num, otp=None):
    """
    Collects a new phone number into the bot's collection.
    - If number was previously copied & deleted (consumed), it is NEVER collected.
    - If number is already collected, it is collected only ONCE.
    - Returns True if newly collected, False if skipped.
    """
    clean = _clean_number(raw_num)
    if not clean or len(clean) < 6:
        return False

    reload_from_disk()

    # Rule 1: Check consumed blacklist
    if clean in _consumed_set:
        logger.debug(f"Number +{clean} was previously consumed/deleted. Will NOT collect again.")
        return False

    # Rule 2: Check already collected
    if clean in _collected_set:
        logger.debug(f"Number +{clean} already in active collection.")
        return False

    # Rule 3: Add to collected numbers and flush off the event loop
    with _lock:
        _collected_set.add(clean)
        active_total = len(_collected_set)

    _schedule_disk_save()
    logger.info(f"📥 [Bot Collection] Collected new number: +{clean} (Active Total: {active_total})")

    # Cloud sync debounced (at most once every 10s)
    global _last_cloud_sync_time
    now = time.time()
    if now - _last_cloud_sync_time > 10.0:
        _last_cloud_sync_time = now
        trigger_cloud_sync()

    return True

def consume_numbers(numbers_list):
    """
    Called when the user clicks '✅ কপি করেছি (ডিলিট)' or '📥 ডাউনলোড ও ডিলিট'.
    Moves the given numbers from collected_numbers to consumed_numbers (permanent blacklist).
    """
    reload_from_disk()
    consumed_now = []

    with _lock:
        for n in numbers_list:
            clean = _clean_number(n)
            if clean:
                _consumed_set.add(clean)
                _collected_set.discard(clean)
                consumed_now.append(clean)

    _save_to_disk()
    trigger_cloud_sync()
    logger.info(f"🗑️ [Bot Consume] Marked {len(consumed_now)} numbers as consumed/deleted.")
    return len(consumed_now), consumed_now

def has_number(raw_num):
    """Returns True if the number has ever appeared before (active collected or previously consumed)."""
    clean = _clean_number(raw_num)
    if not clean or len(clean) < 6:
        return False
    reload_from_disk()
    with _lock:
        return (clean in _consumed_set) or (clean in _collected_set)

def get_active_numbers():
    """Returns all active collected numbers that have not been consumed."""
    reload_from_disk()
    with _lock:
        return sorted(list(_collected_set - _consumed_set))

def get_collected_count():
    reload_from_disk()
    with _lock:
        return len(_collected_set - _consumed_set)

def get_consumed_count():
    reload_from_disk()
    with _lock:
        return len(_consumed_set)

# Initial load on import
reload_from_disk(force=True)
