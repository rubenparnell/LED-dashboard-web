"""
Centralized, deduplicated data providers running on the VPS.

Multiple boards sharing the same Metro station/platform, weather coordinates,
Jam Jar Cinema schedule, or custom JSON API URL share a single cached upstream
request instead of each Raspberry Pi making its own request.
"""

import ipaddress
import json
import os
import socket
import threading
import time
from datetime import datetime
from io import BytesIO
from urllib.parse import urlparse
from zoneinfo import ZoneInfo
import requests
from bs4 import BeautifulSoup
from PIL import Image

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEATHER_ICONS_FILE = os.path.join(BASE_DIR, "weather_icons.json")

TOKEN_URL = "https://ken.nebulalabs.cc/realtime/token/"
TOKEN_TTL = 240
NEXUS_BASE = "https://metro-rti.nexus.org.uk"

STATIONS_FALLBACK = {
    'APT': 'Airport', 'BDE': 'Bede', 'BFT': 'Bank Foot', 'BTN': 'Benton', 'BYK': 'Byker',
    'BYW': 'Brockley Whins', 'CAL': 'Callerton Parkway', 'CEN': 'Central Station',
    'CHI': 'Chichester', 'CRD': 'Chillingham Road', 'CUL': 'Cullercoats', 'EBO': 'East Boldon',
    'FAW': 'Fawdon', 'FEL': 'Felling', 'FGT': 'Fellgate', 'FLE': 'Four Lane Ends',
    'GHD': 'Gateshead', 'GST': 'Gateshead Stadium', 'HAY': 'Haymarket', 'HDR': 'Hadrian Road',
    'HEB': 'Hebburn', 'HOW': 'Howdon', 'HTH': 'Heworth', 'ILF': 'Ilford Road', 'JAR': 'Jarrow',
    'JES': 'Jesmond', 'KSP': 'Kingston Park', 'LBN': 'Longbenton', 'MAN': 'Manors',
    'MLF': 'Millfield', 'MSN': 'Monkseaton', 'MSP': "St Peter's", 'MTS': 'Monument N-S',
    'MTW': 'Monument W-E', 'MWL': 'Meadow Well', 'NPK': 'Northumberland Park',
    'NSH': 'North Shields', 'PAL': 'Pallion', 'PCM': 'Percy Main', 'PLI': 'Park Lane',
    'PLW': 'Pelaw', 'PMV': 'Palmersville', 'RGC': 'Regent Centre', 'SBN': 'Seaburn',
    'SFC': 'Stadium of Light', 'SGF': 'South Gosforth', 'SHL': 'South Hylton', 'SJM': 'St James',
    'SMD': 'Simonside', 'SMR': 'Shiremoor', 'SSS': 'South Shields', 'SUN': 'Sunderland',
    'TDK': 'Tyne Dock', 'TYN': 'Tynemouth', 'UNI': 'University', 'WBR': 'Wansbeck Road',
    'WJS': 'West Jesmond', 'WKG': 'Walkergate', 'WMN': 'West Monkseaton', 'WSD': 'Wallsend',
    'WTL': 'Whitley Bay',
}


class CentralMetroService:
    def __init__(self, cache_ttl: int = 25, timeout: int = 5):
        self._cache_ttl = cache_ttl
        self._timeout = timeout
        self._lock = threading.Lock()
        self._token = None
        self._token_ts = 0.0
        self._trains_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}

    def _get_token(self):
        now = time.time()
        with self._lock:
            if self._token and (now - self._token_ts) < TOKEN_TTL:
                return self._token

        try:
            res = requests.get(TOKEN_URL, timeout=self._timeout)
            res.raise_for_status()
            try:
                token = res.json().get("token")
            except Exception:
                token = res.text.strip()
            if token:
                with self._lock:
                    self._token = token
                    self._token_ts = now
                return token
        except Exception as exc:
            print(f"[Metro] Token fetch failed: {exc}")
        with self._lock:
            return self._token

    def station_name(self, code: str) -> str:
        return STATIONS_FALLBACK.get(code, code or "Unknown")

    def get_trains(self, station: str, platform: str) -> list[dict]:
        key = (str(station), str(platform))
        now = time.time()
        with self._lock:
            cached = self._trains_cache.get(key)
            if cached and (now - cached[0]) < self._cache_ttl:
                return list(cached[1])

        token = self._get_token()
        if not token:
            return list(cached[1]) if cached else []

        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Origin": NEXUS_BASE,
            "Referer": f"{NEXUS_BASE}/",
        }
        try:
            res = requests.get(
                f"{NEXUS_BASE}/api/times/{station}/{platform}",
                headers=headers,
                timeout=self._timeout,
            )
            res.raise_for_status()
            data = res.json()
            trains = data[:2] if isinstance(data, list) else []
            with self._lock:
                self._trains_cache[key] = (now, trains)
            return list(trains)
        except Exception as exc:
            print(f"[Metro] API failed for {station}/{platform}: {exc}")
            return list(cached[1]) if cached else []


class CentralWeatherService:
    def __init__(self, cache_ttl: int = 600, timeout: int = 5):
        self._cache_ttl = cache_ttl
        self._timeout = timeout
        self._lock = threading.Lock()
        self._forecast_cache: dict[tuple[float, float], tuple[float, dict]] = {}
        self._tz_cache: dict[tuple[float, float], str] = {}
        self._icon_cache: dict[tuple[str, str, tuple[int, int]], Image.Image] = {}
        with open(WEATHER_ICONS_FILE, "r", encoding="utf-8") as f:
            self._icons_map = json.load(f)

    def get_timezone_name(self, lat: float, lon: float) -> str:
        key = (round(float(lat), 3), round(float(lon), 3))
        with self._lock:
            tz = self._tz_cache.get(key)
        return tz or os.getenv("DEFAULT_TIMEZONE", "Europe/London")

    def get_icon(self, code, is_daytime: bool, icon_size: tuple[int, int]):
        tod = "day" if is_daytime else "night"
        key = (str(code), tod, icon_size)
        with self._lock:
            if key in self._icon_cache:
                return self._icon_cache[key]

        icon_url = self._icons_map.get(str(code), {}).get(tod, {}).get("image")
        if not icon_url:
            return None
        try:
            res = requests.get(icon_url, timeout=self._timeout)
            res.raise_for_status()
            icon = Image.open(BytesIO(res.content)).convert("RGBA").resize(icon_size)
            with self._lock:
                self._icon_cache[key] = icon
            return icon
        except Exception as exc:
            print(f"[Weather] Icon fetch failed ({icon_url}): {exc}")
            return None

    def get_forecast(self, lat: float, lon: float):
        # Round to ~110m so nearby boards share 1 cached forecast
        key = (round(float(lat), 3), round(float(lon), 3))
        now = time.time()
        with self._lock:
            cached = self._forecast_cache.get(key)
            if cached and (now - cached[0]) < self._cache_ttl:
                return cached[1]

        # Request past_days=1 & forecast_days=2 with timezone=auto so all 24 hours
        # of the board location's own local calendar day are always present regardless
        # of the VPS server's system timezone.
        url = (
            "https://api.open-meteo.com/v1/forecast?"
            f"latitude={key[0]}&longitude={key[1]}"
            "&hourly=temperature_2m,precipitation_probability,weathercode,uv_index,is_day"
            "&past_days=1&forecast_days=2"
            "&timezone=auto"
        )
        try:
            res = requests.get(url, timeout=self._timeout)
            res.raise_for_status()
            data = res.json()
            with self._lock:
                self._forecast_cache[key] = (now, data)
                if isinstance(data, dict) and data.get("timezone"):
                    self._tz_cache[key] = str(data["timezone"])
            return data
        except Exception as exc:
            print(f"[Weather] Forecast failed ({key[0]}, {key[1]}): {exc}")
            return cached[1] if cached else None


def _to_24h(time_str: str) -> str:
    cleaned = time_str.strip().upper()
    if "PM" in cleaned:
        parts = cleaned.replace("PM", "").strip().split(":")
        if len(parts) == 2 and parts[0].isdigit():
            hour = int(parts[0])
            hour = 12 if hour == 12 else hour + 12
            return f"{hour:02d}:{parts[1].strip()}"
    elif "AM" in cleaned:
        parts = cleaned.replace("AM", "").strip().split(":")
        if len(parts) == 2 and parts[0].isdigit():
            hour = int(parts[0])
            hour = 0 if hour == 12 else hour
            return f"{hour:02d}:{parts[1].strip()}"
    return time_str.strip()


class CentralFilmsService:
    def __init__(self, timeout: int = 10):
        self._timeout = timeout
        self._lock = threading.Lock()
        self._cache_date = None
        self._cache_data: dict[str, list[str]] | None = None
        self._last_attempt = 0.0

    def get_films(self) -> dict[str, list[str]]:
        today = datetime.now(ZoneInfo("Europe/London")).date()
        now = time.time()
        with self._lock:
            if self._cache_date == today and self._cache_data is not None:
                return dict(self._cache_data)
            if (now - self._last_attempt) < 120 and self._cache_data is not None:
                return dict(self._cache_data)
            self._last_attempt = now

        url = "https://www.jamjarcinema.com/now-playing"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
            )
        }
        try:
            res = requests.get(url, headers=headers, timeout=self._timeout)
            res.raise_for_status()
            soup = BeautifulSoup(res.text, "html.parser")
            app_container = soup.find("div", id="q-app")
            if not app_container:
                return {}
            links = app_container.find_all("a")
            movie_data: dict[str, list[str]] = {}
            i = 0
            while i < len(links) - 1:
                url1 = links[i].get("href") or ""
                url2 = links[i + 1].get("href") or ""
                if "/movie/" in url1 and "/checkout/" in url2:
                    title = links[i].get_text(strip=True)
                    movie_data.setdefault(title, [])
                    while i + 1 < len(links):
                        next_href = links[i + 1].get("href") or ""
                        if "/checkout" not in next_href:
                            break
                        movie_data[title].append(_to_24h(links[i + 1].get_text(strip=True)))
                        i += 1
                else:
                    i += 1

            with self._lock:
                self._cache_date = today
                self._cache_data = movie_data
            return dict(movie_data)
        except Exception as exc:
            print(f"[Films] Scrape failed: {exc}")
            with self._lock:
                return dict(self._cache_data or {})


def validate_public_http_url(url: str) -> str | None:
    """Return None if url points to a safe public HTTP/HTTPS host, else an error message."""
    if not url:
        return "Enter a Data Source URL first."
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "URL must start with http:// or https://"
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        infos = socket.getaddrinfo(parsed.hostname, port)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global:
                return "Data Source URL must point to a public internet host."
    except socket.gaierror:
        return f"Could not resolve hostname {parsed.hostname!r}."
    return None


class CentralJsonSourceService:
    def __init__(self, timeout: int = 5):
        self._timeout = timeout
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, tuple], tuple[float, object]] = {}

    def fetch(self, url: str, ttl: int = 300, headers: dict | None = None):
        err = validate_public_http_url(url)
        if err:
            print(f"[CustomSource] Blocked non-public URL ({url}): {err}")
            return None

        clean_headers = {}
        if isinstance(headers, dict):
            for hk, hv in headers.items():
                k_s, v_s = str(hk).strip(), str(hv).strip()
                if k_s and v_s and "\n" not in k_s and "\r" not in k_s and "\n" not in v_s and "\r" not in v_s:
                    clean_headers[k_s] = v_s

        cache_key = (url, tuple(sorted(clean_headers.items())))
        now = time.time()
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached and (now - cached[0]) < max(10, ttl):
                return cached[1]
        try:
            res = requests.get(url, headers=clean_headers or None, timeout=self._timeout, allow_redirects=False)
            res.raise_for_status()
            payload = res.json()
            with self._lock:
                self._cache[cache_key] = (now, payload)
            return payload
        except Exception as exc:
            print(f"[CustomSource] Fetch failed ({url}): {exc}")
            return cached[1] if cached else None


metro_service = CentralMetroService()
weather_service = CentralWeatherService()
films_service = CentralFilmsService()
json_source_service = CentralJsonSourceService()
