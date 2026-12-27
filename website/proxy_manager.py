# -*- coding: utf-8 -*-
"""
⚡ Smart Proxy Rotator, Public Proxy Harvester & Rate-Limit Shield
- Zero-cost fast public proxy harvesting (HTTP + SOCKS5) verified directly against the portal.
- Automatic eviction & instant hot-swap of dead, slow, or cookie-stripping proxies.
- Static proxies.txt / PROXIES env overrides remain supported when configured.
"""

from concurrent.futures import ThreadPoolExecutor
import os
import gc
import random
import re
import threading
import time
import logging
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger("ProxyManager")

# Pool of modern desktop browser User-Agents
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
]

PUBLIC_PROXY_SOURCES = [
    ("http", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=2500&country=all&ssl=all&anonymity=all"),
    ("socks5", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=socks5&timeout=2500&country=all"),
    ("http", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt"),
    ("socks5", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt"),
    ("http", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt"),
]


class ProxyManager:
    def __init__(self, proxy_file="proxies.txt"):
        self.proxy_file = proxy_file
        self.proxies = []
        self.has_static_proxies = False
        self.public_backup_pool = []
        self.proxy_cooldowns = {}  # proxy -> cooldown timestamp
        self.bad_proxies = {}      # proxy -> ban expiry timestamp
        self.active_proxy_idx = 0
        self._lock = threading.Lock()
        self._harvest_running = False
        self.load_proxies()

    def load_proxies(self):
        """Loads static proxies from environment variable, file, or config."""
        loaded = []
        env_proxies = os.environ.get("PROXIES", "")
        if env_proxies:
            for p in env_proxies.replace(",", "\n").splitlines():
                p = p.strip()
                if p and not p.startswith("#"):
                    loaded.append(self._format_proxy(p))

        proxy_url = os.environ.get("PROXY_URL", "").strip()
        if proxy_url:
            try:
                r = requests.get(proxy_url, timeout=5.0)
                if r.status_code == 200:
                    for line in r.text.splitlines():
                        p = line.strip()
                        if p and not p.startswith("#"):
                            loaded.append(self._format_proxy(p))
            except Exception as pe:
                logger.warning(f"Could not fetch proxies from PROXY_URL: {pe}")

        search_paths = [
            self.proxy_file,
            os.path.join(os.path.dirname(__file__), "proxies.txt"),
            os.path.join(os.path.dirname(os.path.dirname(__file__)), "proxies.txt"),
        ]
        for path in search_paths:
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        for line in f:
                            p = line.strip()
                            if p and not p.startswith("#"):
                                loaded.append(self._format_proxy(p))
                except Exception as e:
                    logger.warning(f"Could not read proxy file {path}: {e}")

        clean_list = []
        for p in loaded:
            if p not in clean_list:
                clean_list.append(p)

        self.has_static_proxies = len(clean_list) > 0
        if clean_list:
            self.proxies = clean_list
        if self.proxies and self.has_static_proxies:
            logger.info(f"Loaded {len(self.proxies)} static rotating proxy servers.")
        elif not self.proxies:
            logger.info("No paid static proxies configured. Hybrid Direct + Auto-Harvested Public Proxy mode enabled.")

    def _format_proxy(self, proxy_str):
        if not proxy_str.startswith(("http://", "https://", "socks5://", "socks4://")):
            return f"http://{proxy_str}"
        return proxy_str

    def _probe_public_proxy_stage1(self, proxy_url, portal_base="http://168.119.13.175/ints"):
        """Stage 1: Fast connectivity + session cookie header check (<2s)."""
        now = time.time()
        if self.bad_proxies.get(proxy_url, 0) > now:
            return None
        s = requests.Session()
        s.proxies = {"http": proxy_url, "https": proxy_url}
        s.headers.update({"User-Agent": random.choice(USER_AGENTS)})
        login_url = f"{portal_base.rstrip('/')}/login"
        try:
            t0 = time.time()
            r1 = s.get(login_url, timeout=(2.5, 2.8))
            dt = time.time() - t0
            if r1.status_code != 200 or "Flex SMS" not in r1.text:
                return None
            return (round(dt, 3), proxy_url)
        except Exception:
            return None
        finally:
            try:
                s.close()
            except Exception:
                pass

    def _probe_public_proxy_stage2(self, proxy_url, portal_base, test_account=None):
        """Stage 2: Confirms the proxy keeps PHP cookies & passes full portal login + ajax URL."""
        s = requests.Session()
        s.proxies = {"http": proxy_url, "https": proxy_url}
        s.headers.update({"User-Agent": random.choice(USER_AGENTS)})
        base = portal_base.rstrip("/")
        try:
            t0 = time.time()
            r1 = s.get(f"{base}/login", timeout=(3.0, 5.0))
            if r1.status_code != 200 or "Flex SMS" not in r1.text:
                return None
            if test_account:
                m_c = re.search(r'(\d+)\s*([+\-*])\s*(\d+)\s*=\s*\?', r1.text)
                if not m_c:
                    return None
                n1, op, n2 = int(m_c.group(1)), m_c.group(2), int(m_c.group(3))
                ans = n1 + n2 if op == "+" else (n1 - n2 if op == "-" else n1 * n2)
                r2 = s.post(
                    f"{base}/signin",
                    data={"username": test_account["username"], "password": test_account["password"], "capt": ans},
                    timeout=(3.0, 5.0),
                    allow_redirects=True,
                )
                if r2.status_code != 200:
                    return None
                r3 = s.get(f"{base}/agent/FailedSMSReports", timeout=(3.0, 5.0))
                if r3.status_code != 200 or 'sAjaxSource' not in r3.text:
                    return None
            else:
                r2 = s.get(f"{base}/login", timeout=(2.2, 2.5))
                if r2.status_code != 200 or "Flex SMS" not in r2.text:
                    return None
            return (round(time.time() - t0, 3), proxy_url)
        except Exception:
            return None
        finally:
            try:
                s.close()
            except Exception:
                pass

    def harvest_public_proxies(self, target_count=9, portal_base=None, test_accounts=None):
        """Fetches & 2-stage benchmarks free HTTP/SOCKS5 proxies against the portal."""
        if self.has_static_proxies:
            return self.proxies

        if not portal_base:
            portal_base = os.environ.get("PORTAL_BASE_URL", "http://168.119.13.175/ints").rstrip("/")

        use_public = os.environ.get("USE_PUBLIC_PROXIES", "true").lower() in ("true", "1", "yes")
        if not use_public:
            return []

        with self._lock:
            if self._harvest_running:
                return self.proxies
            self._harvest_running = True
            self._last_test_accounts = test_accounts or getattr(self, "_last_test_accounts", None)

        try:
            candidates = []
            for proto, url in PUBLIC_PROXY_SOURCES:
                try:
                    r = requests.get(url, timeout=6.0)
                    if r.ok:
                        cnt = 0
                        for line in r.text.splitlines():
                            line = line.strip()
                            if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}:\d{2,5}$", line):
                                px = f"{proto}://{line}"
                                if px not in candidates:
                                    candidates.append(px)
                                    cnt += 1
                                    if cnt >= 45:
                                        break
                except Exception as fe:
                    logger.debug(f"Public proxy feed error ({url}): {fe}")

            random.shuffle(candidates)
            candidates = candidates[:200]
            if not candidates:
                logger.warning("Could not fetch public proxy lists; running Direct mode.")
                return self.proxies

            stage1_ok = []
            with ThreadPoolExecutor(max_workers=30) as ex:
                for res in ex.map(lambda px: self._probe_public_proxy_stage1(px, portal_base), candidates):
                    if res and res[0] <= 2.6:
                        stage1_ok.append(res)

            stage1_ok.sort(key=lambda x: x[0])
            top_stage1 = [px for _, px in stage1_ok[:50]]
            accts = test_accounts or getattr(self, "_last_test_accounts", None) or [None]

            verified = []
            with ThreadPoolExecutor(max_workers=15) as ex:
                futs = [
                    ex.submit(self._probe_public_proxy_stage2, px, portal_base, accts[i % len(accts)])
                    for i, px in enumerate(top_stage1)
                ]
                for f in futs:
                    res = f.result()
                    if res:
                        verified.append(res)

            verified.sort(key=lambda x: x[0])
            fast_list = [px for _, px in verified]

            now_prune = time.time()
            with self._lock:
                self.bad_proxies = {k: v for k, v in self.bad_proxies.items() if v > now_prune}
                self.proxy_cooldowns = {k: v for k, v in self.proxy_cooldowns.items() if v > now_prune}
                if fast_list:
                    if not self.proxies:
                        self.proxies = fast_list[:target_count]
                        self.public_backup_pool = fast_list[target_count:30]
                    else:
                        active_set = set(self.proxies)
                        self.public_backup_pool = [p for p in fast_list if p not in active_set][:25]
                    logger.info(
                        f"🌐 Harvested {len(fast_list)} login-verified public proxies "
                        f"(active={len(self.proxies)}, backups={len(self.public_backup_pool)}, top_login={verified[0][0]:.2f}s)."
                    )
                else:
                    logger.warning("⚠️ No fast login-verified public proxies passed probe; relying on Direct anchor.")
            return self.proxies
        finally:
            with self._lock:
                self._harvest_running = False
            gc.collect()

    def mark_bad_proxy(self, proxy, ban_seconds=1800.0):
        """Permanently removes a broken/slow proxy from active rotation for ban_seconds."""
        if not proxy:
            return
        with self._lock:
            self.bad_proxies[proxy] = time.time() + ban_seconds
            if proxy in self.public_backup_pool:
                self.public_backup_pool.remove(proxy)
            if proxy in self.proxies and not self.has_static_proxies:
                self.proxies = [p for p in self.proxies if p != proxy]

    def get_replacement_proxy(self, bad_proxy=None, exclude=None, mark_bad=True):
        """Swaps out a broken/rate-limited proxy for the fastest available verified backup."""
        if mark_bad and bad_proxy:
            self.mark_bad_proxy(bad_proxy)
        elif bad_proxy:
            self.report_rate_limit(bad_proxy)

        excluded = set(exclude or [])
        if bad_proxy:
            excluded.add(bad_proxy)
        now = time.time()

        with self._lock:
            active_set = set(self.proxies)
            for candidate in list(self.public_backup_pool):
                if candidate in excluded or candidate in active_set:
                    continue
                if self.bad_proxies.get(candidate, 0) > now:
                    continue
                if self.proxy_cooldowns.get(candidate, 0) > now:
                    continue
                self.public_backup_pool.remove(candidate)
                if not self.has_static_proxies:
                    self.proxies.append(candidate)
                return candidate

            if self.has_static_proxies:
                available = [
                    p for p in self.proxies
                    if p not in excluded and self.bad_proxies.get(p, 0) <= now and self.proxy_cooldowns.get(p, 0) <= now
                ]
                if available:
                    return random.choice(available)

        # Trigger background replenish if backup pool is depleted
        if not self.has_static_proxies and not self._harvest_running:
            threading.Thread(target=self.harvest_public_proxies, kwargs={"target_count": 9}, daemon=True).start()
        return None

    def get_next_proxy(self):
        """Returns the next healthy proxy from the pool, skipping cooled-down or bad ones."""
        if not self.proxies:
            return None

        now = time.time()
        available = [
            p for p in self.proxies
            if self.proxy_cooldowns.get(p, 0) < now and self.bad_proxies.get(p, 0) < now
        ]
        if not available:
            replacement = self.get_replacement_proxy(mark_bad=False)
            if replacement:
                return replacement
            logger.warning("All proxies currently cooling down, resetting oldest cooldown.")
            return min(self.proxies, key=lambda p: self.proxy_cooldowns.get(p, 0))

        self.active_proxy_idx = (self.active_proxy_idx + 1) % len(available)
        return available[self.active_proxy_idx]

    def report_rate_limit(self, proxy, cooldown_seconds=30.0):
        """Puts a rate-limited proxy on cooldown and logs the switch."""
        if proxy:
            self.proxy_cooldowns[proxy] = time.time() + cooldown_seconds
            logger.warning(f"⚠️ Proxy {proxy} rate-limited! Cooling down for {cooldown_seconds}s. Switching proxy...")

    def create_session(self, current_proxy=None):
        """Creates a high-performance Session with connection pooling and optimal headers."""
        s = requests.Session()
        retries = Retry(total=0, connect=0, read=0, redirect=0, status=0)
        adapter = HTTPAdapter(pool_connections=5, pool_maxsize=5, max_retries=retries)
        s.mount("http://", adapter)
        s.mount("https://", adapter)

        ua = random.choice(USER_AGENTS)
        s.headers.update({
            'User-Agent': ua,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Connection': 'keep-alive',
        })

        if current_proxy:
            s.proxies = {
                "http": current_proxy,
                "https": current_proxy
            }

        return s


# Global proxy manager instance
proxy_mgr = ProxyManager()
