from __future__ import annotations

import argparse
import concurrent.futures
import configparser
import hashlib
import importlib
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
import urllib.parse
import urllib.request
import webbrowser
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import requests
except ImportError:
    requests = None

REQUEST_DELAY = 0.3
RATE_LIMIT_RETRIES = 8
RATE_LIMIT_BACKOFF = 2.0
RESET_RETRIES = 5
RESET_BACKOFF = 1.0

FAST_MODE = False
FAST_WORKERS = 8
FAST_REQ_DELAY = 0.05


def request_pause():
    time.sleep(FAST_REQ_DELAY if FAST_MODE else REQUEST_DELAY)


VERSION = "3.0.4"
UPDATE_REPO = "fuazki/Asset-Reuploader"
UPDATE_BRANCH = "main"

COOKIE_FILE = "cookie.dat"
KEY_FILE = "api-key.dat"
WEBHOOK_FILE = "webhook.dat"
PLAIN_FILES = {COOKIE_FILE: "cookie.txt", KEY_FILE: "api-key.txt", WEBHOOK_FILE: "webhook.txt"}
CONFIG_FILE = "config.ini"
THEMES_FILE = "themes.json"

DEFAULT_CONFIG = {
    "port": "38073",
    "api_key": "",
    "webhook": "",
    "fast": "0",
    "remember": "1",
    "mode": "smart",
    "theme": "Dark",
    "notify": "windows",
    "notify_after": "20",
    "webhook_every": "1",
    "webhook_attach": "1",
    "tray": "1",
    "backup": "1",
    "widget": "1",
    "widget_box": "",
}
SAVED_KEYS = [key for key in DEFAULT_CONFIG if key not in ("api_key", "webhook")]

config_data: Dict[str, str] = {}


def locate_root() -> str:
    if getattr(sys, "frozen", False):
        here = os.path.dirname(sys.executable)
        if os.path.basename(here) == "app" and os.path.basename(os.path.dirname(here)) == "otherstuff":
            return os.path.dirname(os.path.dirname(here))
        return here
    here = os.path.dirname(os.path.abspath(__file__))
    if os.path.basename(here) == "otherstuff":
        return os.path.dirname(here)
    return here


ROOT_DIR = locate_root()
STUFF_DIR = os.path.join(ROOT_DIR, "otherstuff")
DATA_DIR = os.path.join(STUFF_DIR, "data")
EXPORT_DIR = os.path.join(ROOT_DIR, "Exports")


def data_path(name: str) -> str:
    os.makedirs(DATA_DIR, exist_ok=True)
    return os.path.join(DATA_DIR, name)


def user_dir() -> str:
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser(r"~\AppData\Roaming")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "AssetReuploader")


def backup_dir() -> str:
    return os.path.join(user_dir(), "Backups")


CACHE_FILE = "upload_cache.json"
CACHE_LIMIT = 50000


class UploadCache:
    def __init__(self):
        self.lock = threading.Lock()
        self.items: Optional[Dict[str, List[float]]] = None
        self.unsaved = 0

    def path(self) -> str:
        return os.path.join(user_dir(), CACHE_FILE)

    def load(self) -> Dict[str, List[float]]:
        if self.items is None:
            try:
                with open(self.path(), "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.items = {k: v for k, v in data.items() if isinstance(v, list) and len(v) == 2}
            except (OSError, ValueError, AttributeError):
                self.items = {}
        return self.items

    def get(self, key: str) -> int:
        with self.lock:
            entry = self.load().get(key)
            return int(entry[0]) if entry else 0

    def put(self, key: str, new_id: int):
        with self.lock:
            items = self.load()
            items[key] = [new_id, time.time()]
            self.unsaved += 1
            if len(items) > CACHE_LIMIT:
                for old in sorted(items, key=lambda k: items[k][1])[: len(items) - CACHE_LIMIT]:
                    del items[old]
            if self.unsaved >= 25:
                self.write()

    def write(self):
        self.unsaved = 0
        try:
            os.makedirs(user_dir(), exist_ok=True)
            with open(self.path() + ".new", "w", encoding="utf-8") as f:
                json.dump(self.items, f)
            os.replace(self.path() + ".new", self.path())
        except OSError as e:
            print(f"cache write failed: {e}")

    def flush(self):
        with self.lock:
            if self.items is not None and self.unsaved:
                self.write()

    def clear(self):
        with self.lock:
            self.items = {}
            self.unsaved = 0
            remove_file(self.path())

    def count(self) -> int:
        with self.lock:
            return len(self.load()) // 2


upload_cache = UploadCache()


def cache_enabled() -> bool:
    return config_data.get("cache", "1") == "1"


def cache_scope(client: "RobloxClient", asset_type: str, group_id: int) -> str:
    owner = f"g{group_id}" if group_id else f"u{getattr(client, 'user_id', 0)}"
    return f"{asset_type}|{owner}"


def skip_own_enabled() -> bool:
    return config_data.get("skip_own", "1") == "1"


def owned_by_target(client: "RobloxClient", owner_id: Any, owner_type: Any, creator_id: int, is_group: bool) -> bool:
    kind = str(owner_type).lower()
    if is_group:
        return kind in ("group", "2") and int(owner_id or 0) == int(creator_id or 0) > 0
    return kind in ("user", "1") and int(owner_id or 0) == int(getattr(client, "user_id", 0) or 0) > 0


def cache_summary() -> str:
    count = upload_cache.count()
    if not count:
        return "Nothing remembered yet"
    return f"{count} file{'s' if count != 1 else ''} remembered"


def backup_summary() -> str:
    try:
        names = [n for n in os.listdir(backup_dir()) if n.endswith(".json")]
        size = sum(os.path.getsize(os.path.join(backup_dir(), n)) for n in names)
    except OSError:
        return "No backups yet"
    if not names:
        return "No backups yet"
    return f"{len(names)} file{'s' if len(names) != 1 else ''}, {max(1, size // 1024)} KB"


def user_path(name: str) -> str:
    folder = user_dir()
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    old = os.path.join(DATA_DIR, name)
    if not os.path.exists(path) and os.path.exists(old):
        try:
            shutil.move(old, path)
        except OSError:
            return old
    return path


ERROR_LOG = os.path.join(STUFF_DIR, "errors.log")
ERROR_DIR = os.path.join(STUFF_DIR, "errors")
ERROR_LOCK = threading.Lock()
TRACE = threading.local()


def record(line: str):
    lines = getattr(TRACE, "lines", None)
    if lines is not None:
        lines.append(f"{time.strftime('%H:%M:%S')}   {line}")


def log_error(text: str):
    with ERROR_LOCK:
        try:
            os.makedirs(STUFF_DIR, exist_ok=True)
            with open(ERROR_LOG, "a", encoding="utf-8") as f:
                f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")
        except OSError:
            pass


def save_asset_errors(asset_id: int, lines: List[str]) -> str:
    text = f"Asset {asset_id}\n\n" + "\n".join(lines) + "\n"
    log_error(text)
    path = os.path.join(ERROR_DIR, f"{asset_id}.txt")
    try:
        os.makedirs(ERROR_DIR, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        return ERROR_LOG
    return path


def open_file(path: str):
    if os.name == "nt":
        os.startfile(path)
    else:
        webbrowser.open("file://" + path)


def friendly_reason(error: str) -> str:
    text = error.lower()
    if "is a place" in text:
        return "Some of these IDs are places, not assets"
    if "not an image" in text or "invalidimage" in text or "asset content is invalid" in text:
        return "Roblox does not accept this file"
    if "moderation" in text:
        return "Roblox moderation rejected the upload"
    if "http 401" in text or "invalid api key" in text:
        return "Roblox rejected your cookie or API key"
    if "upload failed: http 403" in text or "operation check failed: http 403" in text:
        return "Your API key is not allowed to upload (403)"
    if "http 429" in text:
        return "Roblox is rate limiting, try again in a few minutes"
    if "http 403" in text:
        return "Roblox refused access to these assets (403)"
    if "connectionerror" in text or "timeout" in text:
        return "Could not reach Roblox, check your connection"
    return "Open the error log to see why"


def read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def is_connection_reset(error: BaseException) -> bool:
    message = str(error)
    return (
        getattr(error, "errno", None) == 104
        or "ECONNRESET" in message
        or "Connection reset" in message
    )


def load_config():
    global config_data
    config_data = DEFAULT_CONFIG.copy()

    parser = configparser.ConfigParser()
    try:
        parser.read(user_path(CONFIG_FILE), encoding="utf-8")
        for key in SAVED_KEYS:
            if "DEFAULT" in parser and parser["DEFAULT"].get(key):
                config_data[key] = parser["DEFAULT"][key]
    except Exception:
        pass

    config_data["api_key"] = load_secret(KEY_FILE)
    config_data["webhook"] = load_secret(WEBHOOK_FILE)


def save_config():
    parser = configparser.ConfigParser()
    parser["DEFAULT"] = {key: config_data.get(key, DEFAULT_CONFIG[key]) for key in SAVED_KEYS}
    with open(user_path(CONFIG_FILE), "w", encoding="utf-8") as f:
        parser.write(f)


def dpapi(data: bytes, encrypt: bool) -> Optional[bytes]:
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes as w

    class Blob(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("data", ctypes.c_void_p)]

    buffer = ctypes.create_string_buffer(data, len(data))
    source = Blob(len(data), ctypes.cast(buffer, ctypes.c_void_p))
    result = Blob()
    crypt32 = ctypes.WinDLL("crypt32")
    function = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    function.restype = w.BOOL
    function.argtypes = [
        ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, w.DWORD, ctypes.POINTER(Blob),
    ]
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        return None
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes = [ctypes.c_void_p]
        free(result.data)


def remove_file(path: str):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        log_error(f"could not delete {path}: {e}")


def plain_paths(name: str) -> List[str]:
    return [os.path.join(folder, PLAIN_FILES[name]) for folder in (user_dir(), DATA_DIR)]


def read_secret(name: str) -> str:
    try:
        with open(os.path.join(user_dir(), name), "rb") as f:
            data = dpapi(f.read(), False)
        return data.decode("utf-8") if data else ""
    except (OSError, UnicodeDecodeError):
        return ""


def store_secret(name: str, value: str) -> bool:
    value = value.strip()
    try:
        data = dpapi(value.encode("utf-8"), True)
        if not data:
            return False
        os.makedirs(user_dir(), exist_ok=True)
        with open(os.path.join(user_dir(), name), "wb") as f:
            f.write(data)
    except OSError as e:
        log_error(f"could not save {name}: {e}")
        return False
    if read_secret(name) != value:
        return False
    for path in plain_paths(name):
        remove_file(path)
    return True


def save_secret(name: str, value: str) -> bool:
    if value.strip():
        return store_secret(name, value)
    remove_file(os.path.join(user_dir(), name))
    return True


def forget_secrets():
    for name in PLAIN_FILES:
        for path in [os.path.join(user_dir(), name), *plain_paths(name)]:
            remove_file(path)


def load_secret(name: str) -> str:
    if config_data.get("remember") == "0":
        forget_secrets()
        return ""
    plain = next((text for text in map(read_text, plain_paths(name)) if text), "")
    saved = read_secret(name)
    if saved:
        for path in plain_paths(name):
            remove_file(path)
        return saved
    if plain:
        store_secret(name, plain)
    return plain


def check_api_key(key: str) -> str:
    try:
        res = requests.post("https://apis.roblox.com/api-keys/v1/introspect", json={"apiKey": key}, timeout=20)
        if res.status_code != 200:
            return ""
        info = res.json()
        if info.get("expired"):
            return "This API key has expired."
        if info.get("enabled") is False:
            return "This API key is disabled."
        granted = {
            operation
            for scope in info["scopes"] if scope.get("name") in ("asset", "assets")
            for operation in scope.get("operations", [])
        }
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
        return ""
    missing = [name for name in ("read", "write") if name not in granted]
    return f"This API key is missing Assets {' and '.join(missing)} permission." if missing else ""


def audio_uploads_left(client: "RobloxClient") -> Optional[int]:
    try:
        res = client.request(
            "GET", "https://publish.roblox.com/v1/asset-quotas?resourceType=RateLimitUpload&assetType=Audio"
        )
        if res.status_code != 200:
            return None
        return min(max(0, q["capacity"] - q["usage"]) for q in res.json()["quotas"])
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None


class RobloxClient:
    def __init__(self, cookie: str, api_key: str = ""):
        self.cookie = cookie.strip()
        self.api_key = api_key.strip()
        if not self.cookie:
            raise ValueError("ROBLOSECURITY cookie is required.")
        if not self.api_key:
            raise ValueError("Open Cloud API key is required.")
        self.csrf_token = ""
        self.user_id = 0
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Roblox/WinInet"
        })

        self._quiesce_until = 0.0
        self._quiesce_lock = threading.Lock()

        if self.cookie:
            self.authenticate()

    def set_quiesce(self, seconds: float):
        with self._quiesce_lock:
            target = time.time() + max(1.0, seconds)
            if target > self._quiesce_until:
                self._quiesce_until = target

    def wait_quiesce(self):
        with self._quiesce_lock:
            until = self._quiesce_until
        now = time.time()
        if now < until:
            time.sleep(until - now)

    def set_cookie(self, new_cookie: str):
        self.cookie = new_cookie.strip()
        self.authenticate()

    def authenticate(self):
        self.session.cookies.set(".ROBLOSECURITY", self.cookie, domain=".roblox.com")
        res = self.request("GET", "https://users.roblox.com/v1/users/authenticated")
        if res.status_code == 200:
            self.user_id = res.json().get("id", 0)
            print("authenticated")
        else:
            raise Exception(f"Invalid or expired cookie. HTTP {res.status_code}")

    def request(self, method: str, url: str, **kwargs) -> requests.Response:
        max_retries = max(
            RATE_LIMIT_RETRIES, RESET_RETRIES
        )
        base_headers = dict(kwargs.pop("headers", {}))

        for attempt in range(1, max_retries + 1):
            self.wait_quiesce()

            headers = dict(base_headers)
            if self.csrf_token:
                headers["X-CSRF-TOKEN"] = self.csrf_token
            if (
                "Content-Type" not in headers
                and method.upper() in ["POST", "PATCH", "PUT"]
                and "json" in kwargs
                and "files" not in kwargs
            ):
                headers["Content-Type"] = "application/json"

            try:
                res = self.session.request(method, url, headers=headers, **kwargs)

                if res.status_code == 403 and "X-CSRF-TOKEN" in res.headers:
                    self.csrf_token = res.headers["X-CSRF-TOKEN"]
                    headers["X-CSRF-TOKEN"] = self.csrf_token
                    res = self.session.request(method, url, headers=headers, **kwargs)

                if res.status_code == 429:
                    retry_after = res.headers.get("Retry-After")
                    if attempt < RATE_LIMIT_RETRIES:
                        try:
                            wait_time = float(retry_after) + 1.0
                        except (TypeError, ValueError):
                            wait_time = min(
                                30.0, RATE_LIMIT_BACKOFF * (2 ** (attempt - 1))
                            )

                        self.set_quiesce(wait_time)
                        print(f"rate limited, retrying in {wait_time:.0f}s")
                        state.listener("rate_limited", time.time() + wait_time)
                        time.sleep(wait_time)
                        continue

                return res

            except requests.RequestException as e:
                if attempt == max_retries:
                    raise e
                if is_connection_reset(e):
                    time.sleep(RESET_BACKOFF * attempt)
                else:
                    time.sleep(1.0 * attempt)

        raise Exception(f"Request failed after retries: {url}")

    def request_with_roproxy_fallback(self, method: str, url: str, **kwargs) -> requests.Response:

        if ".roblox.com" not in url:
            return self.request(method, url, **kwargs)

        proxy_url = url.replace(".roblox.com", ".roproxy.com", 1)
        proxy_kwargs = dict(kwargs)
        proxy_kwargs.pop("headers", None)
        proxy_kwargs.setdefault("allow_redirects", True)
        proxy_kwargs.setdefault("timeout", 90)

        try:

            request_pause()
            proxy_res = requests.request(
                method,
                proxy_url,
                headers={"User-Agent": "Roblox/WinInet"},
                **proxy_kwargs,
            )
            if proxy_res.status_code < 400:
                return proxy_res
        except requests.RequestException:
            pass

        original_kwargs = dict(kwargs)
        original_headers = dict(original_kwargs.pop("headers", {}))
        original_headers.setdefault("User-Agent", "Roblox/WinInet")
        original_headers["Cookie"] = f".ROBLOSECURITY={self.cookie}"
        original_kwargs["headers"] = original_headers

        request_pause()
        return self.request(method, url, **original_kwargs)


PLACE_ID_CACHE: Dict[str, List[int]] = {}
PLACE_VISITS_CACHE: Dict[int, int] = {}
SEARCH_MODE = "smart"
SMART_PLACE_ID = 0
SMART_PLACE_LOCK = threading.Lock()
CREATOR_LOCKS: Dict[str, threading.Lock] = {}
CREATOR_LOCKS_GUARD = threading.Lock()


def remember_place_popularity(place_ids: List[int], visits: int):
    safe_visits = max(0, int(visits or 0))
    for place_id in place_ids:
        if place_id > 0 and safe_visits > PLACE_VISITS_CACHE.get(place_id, -1):
            PLACE_VISITS_CACHE[place_id] = safe_visits


def sort_places_by_popularity(place_ids: List[int]) -> List[int]:
    unique_places = []
    seen = set()
    for place_id in place_ids:
        if place_id > 0 and place_id not in seen:
            seen.add(place_id)
            unique_places.append(place_id)
    return sorted(
        unique_places,
        key=lambda place_id: PLACE_VISITS_CACHE.get(place_id, -1),
        reverse=True,
    )


def get_universe_id_from_place(client: RobloxClient, place_id: int) -> int:
    res = client.request_with_roproxy_fallback(
        "GET",
        f"https://games.roblox.com/v1/games/multiget-place-details?placeIds={place_id}",
    )
    if res.status_code == 200 and len(res.json()) > 0:
        return res.json()[0]["universeId"]
    raise Exception("Failed to fetch Universe ID R.I.P")


def get_universe_sub_places(client: RobloxClient, universe_id: int) -> List[int]:
    sub_places = []
    try:
        cursor = ""
        for _ in range(20):
            url = (
                f"https://develop.roblox.com/v2/universes/{universe_id}/places"
                f"?limit=100"
            )
            if cursor:
                url += f"&cursor={requests.utils.quote(cursor, safe='')}"

            res = client.request_with_roproxy_fallback("GET", url)
            if res.status_code != 200:
                break

            payload = res.json()
            for place_info in payload.get("data", []):
                p_id = place_info.get("id")
                if p_id and p_id not in sub_places:
                    sub_places.append(p_id)

            cursor = payload.get("nextPageCursor") or ""
            if not cursor:
                break
    except Exception:
        pass
    return sub_places


def get_creator_places(client: RobloxClient, creator_id: int, is_group: bool, default_place_ids: List[int]) -> List[int]:
    key = f"{'Group' if is_group else 'User'}:{creator_id}"
    with CREATOR_LOCKS_GUARD:
        lock = CREATOR_LOCKS.setdefault(key, threading.Lock())
    with lock:
        return _scan_creator_places(client, creator_id, is_group, default_place_ids)


def _scan_creator_places(client: RobloxClient, creator_id: int, is_group: bool, default_place_ids: List[int]) -> List[int]:
    if not creator_id:
        return list(default_place_ids)

    cache_key = f"{'Group' if is_group else 'User'}:{creator_id}"
    if cache_key in PLACE_ID_CACHE:
        places = list(PLACE_ID_CACHE[cache_key])
        for dp in default_place_ids:
            if dp not in places:
                places.append(dp)
        return places

    places = list(default_place_ids)

    try:
        cursor = ""
        for _ in range(20):
            url = (
                f"https://games.roblox.com/v2/"
                f"{'groups' if is_group else 'users'}/{creator_id}/games"
                f"?accessFilter=2&limit=50&sortOrder=Asc"
            )
            if cursor:
                url += f"&cursor={requests.utils.quote(cursor, safe='')}"

            res = client.request_with_roproxy_fallback("GET", url)
            if res.status_code != 200:
                break

            payload = res.json()
            for game in payload.get("data", []):
                root_place = game.get("rootPlace", {})
                root_id = root_place.get("id") or game.get("rootPlaceId")
                universe_id = game.get("id")
                visits = game.get("visits")
                if universe_id and (not root_id or visits is None):
                    try:
                        info_res = client.request_with_roproxy_fallback(
                            "GET",
                            f"https://games.roblox.com/v1/games?universeIds={universe_id}",
                        )
                        if info_res.status_code == 200:
                            universe_info = info_res.json().get("data", [{}])[0]
                            root_id = root_id or universe_info.get("rootPlaceId")
                            visits = visits if visits is not None else universe_info.get("visits", 0)
                    except Exception:
                        pass
                if root_id and root_id not in places:
                    places.append(root_id)

                if root_id:
                    remember_place_popularity([root_id], visits or 0)

                if universe_id:
                    sub_places = get_universe_sub_places(client, universe_id)
                    remember_place_popularity(sub_places, visits or 0)
                    for sp_id in sub_places:
                        if sp_id not in places:
                            places.append(sp_id)

            cursor = payload.get("nextPageCursor") or ""
            if not cursor:
                break
    except Exception:
        pass

    PLACE_ID_CACHE[cache_key] = list(places)
    return places


def get_all_creator_place_ids(
    client: RobloxClient,
    creator_id: int,
    creator_type: Optional[str],
    default_place_ids: List[int],
    asset_id: int = 0,
) -> List[int]:

    if not creator_id:
        return list(default_place_ids)

    if creator_type in ("Group", 2, "2"):
        types = [True]
    elif creator_type in ("User", 1, "1"):
        types = [False]
    else:

        types = [False, True]

    places = list(default_place_ids)
    for is_group in types:
        try:
            for place_id in get_creator_places(
                client, creator_id, is_group, default_place_ids
            ):
                if place_id not in places:
                    places.append(place_id)
        except Exception as exc:
            print(
                f"creator place lookup failed for creator={creator_id}, "
                f"type={'Group' if is_group else 'User'}, asset={asset_id}: "
                f"{type(exc).__name__}: {exc}"
            )
    return places


def get_creator_friends(client: RobloxClient, user_id: int) -> List[int]:

    try:
        res = client.request_with_roproxy_fallback(
            "GET",
            f"https://friends.roblox.com/v1/users/{user_id}/friends",
        )
        if res.status_code == 200:
            friends = [
                item.get("id")
                for item in res.json().get("data", [])
                if item.get("id")
            ]
            print(f"found {len(friends)} friends for creator {user_id}")
            return friends
    except Exception as exc:
        print(
            f"creator friends lookup failed for user={user_id}: "
            f"{type(exc).__name__}: {exc}"
        )
    return []


def get_asset_creator_info(client: RobloxClient, asset_id: int) -> Tuple[int, bool]:
    try:
        res = client.request_with_roproxy_fallback(
            "GET",
            f"https://economy.roblox.com/v2/assets/{asset_id}/details",
        )
        if res.status_code == 200:
            data = res.json()
            creator = data.get("Creator", {})
            c_id = creator.get("CreatorTargetId") or creator.get("Id", 0)
            c_type = creator.get("CreatorType", "User")
            if c_id > 0:
                return c_id, (c_type == "Group")
    except Exception:
        pass

    try:
        res = client.request_with_roproxy_fallback(
            "GET",
            f"https://apis.roblox.com/toolbox-service/v1/items/details?assetIds={asset_id}",
        )
        if res.status_code == 200:
            data = res.json()
            items = data.get("data", [])
            if items:
                creator = items[0].get("asset", {}).get("creator", {})
                c_id = creator.get("id", 0)
                c_type = creator.get("type", "User")
                if c_id > 0:
                    return c_id, (c_type == "Group" or c_type == 2)
    except Exception:
        pass

    return 0, False


class ReuploadState:
    def __init__(self):
        self.busy = False
        self.finished = True
        self.export_json = False
        self.exported_json_name = ""
        self.backup_name = ""
        self.response_history: List[Dict[str, int]] = []
        self.export_history: List[Dict[str, int]] = []
        self.lock = threading.Lock()
        self.asset_type = ""
        self.reused = 0
        self.owned = 0
        self.listener: Callable[[str, Any], None] = lambda kind, value: None

    def add_item(self, old_id: int, new_id: int, reused: bool = False, owned: bool = False):
        with self.lock:
            if reused:
                self.reused += 1
            if owned:
                self.owned += 1
            item = {"oldId": old_id, "newId": new_id}
            self.response_history.append(item)
            self.export_history.append(item)
            targets = [self.backup_name, self.exported_json_name if self.export_json else ""]
            for target in filter(None, targets):
                try:
                    with open(target, "w", encoding="utf-8") as f:
                        json.dump(self.export_history, f, indent=4)
                except Exception as e:
                    print(f"history JSON write failed: {type(e).__name__}: {e}")

    def clear(self):
        with self.lock:
            self.response_history = []

    def drain(self) -> List[Dict[str, int]]:
        with self.lock:
            items, self.response_history = self.response_history, []
            return items


state = ReuploadState()


def fetch_asset_info(client: RobloxClient, asset_ids: List[int]) -> List[Dict[str, Any]]:
    if not asset_ids:
        return []

    ids_str = ",".join(map(str, asset_ids))
    res = client.request_with_roproxy_fallback(
        "GET",
        f"https://develop.roblox.com/v1/assets?assetIds={ids_str}",
    )
    if res.status_code == 200:
        return res.json().get("data", [])
    return []


def get_asset_details(client: RobloxClient, asset_id: int) -> Dict[str, Any]:

    res = client.request_with_roproxy_fallback(
        "GET",
        f"https://economy.roblox.com/v2/assets/{asset_id}/details",
    )
    if res.status_code != 200:
        raise Exception(
            f"asset details failed: HTTP {res.status_code} | "
            f"{res.text.strip()[:300]}"
        )
    return res.json()


def _asset_delivery_request(
    client: RobloxClient,
    asset_id: int,
    place_id: int,
) -> requests.Response:
    headers = {}
    if place_id > 0:
        headers["Roblox-Place-Id"] = str(place_id)

    return client.request_with_roproxy_fallback(
        "GET",
        f"https://assetdelivery.roblox.com/v1/asset/?id={asset_id}",
        headers=headers,
        allow_redirects=True,
        timeout=90,
    )


def download_asset_bytes(
    client: RobloxClient,
    asset_id: int,
    place_ids: List[int],
    deep_search: bool = False,
    creator_id: int = 0,
    creator_type: Optional[str] = None,
    preferred_place_id: int = 0,
) -> Tuple[bytes, int]:

    candidates = [0]
    if preferred_place_id > 0:
        candidates.append(preferred_place_id)
    candidates.extend(p for p in place_ids if p > 0 and p not in candidates)
    errors = []

    def try_places(
        candidate_places: List[int],
        label: str = "",
    ) -> Optional[Tuple[bytes, int]]:
        for place_id in candidate_places:
            try:
                response = _asset_delivery_request(client, asset_id, place_id)
                if response.status_code == 200 and response.content:
                    suffix = f" via {label}" if label else ""
                    print(
                        f"asset {asset_id} downloaded with placeId={place_id}"
                        f"{suffix}"
                    )
                    return response.content, place_id

                detail = response.text.strip()[:200]
                errors.append(
                    f"{label}placeId={place_id} -> HTTP "
                    f"{response.status_code}: {detail}"
                )
                if response.status_code == 403:
                    via = f" via {label}" if label else ""
                    print(
                        f"asset {asset_id} 403 with placeId={place_id}{via}, "
                        "trying next..."
                    )
                    continue

                raise Exception(
                    f"Asset Delivery HTTP {response.status_code}: {detail}"
                )
            except requests.RequestException as exc:
                errors.append(f"{label}placeId={place_id} -> {exc}")
                raise
        return None

    downloaded = try_places(candidates)
    if downloaded is not None:
        return downloaded

    creator_is_group = creator_type in ("Group", 2, "2")
    if deep_search and creator_id and not creator_is_group:
        print(
            f"asset {asset_id}: all place IDs returned 403; "
            f"scanning friends of creator {creator_id}..."
        )
        for friend_id in get_creator_friends(client, creator_id):
            friend_places = get_all_creator_place_ids(
                client,
                friend_id,
                "User",
                [],
                asset_id,
            )
            downloaded = try_places(friend_places, f"friend {friend_id}")
            if downloaded is not None:
                return downloaded

    raise Exception(
        f"no downloadable response found for asset {asset_id}. "
        + "\n".join(errors)
    )


def get_image_file_info(data: bytes) -> Optional[Tuple[str, str]]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image.png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image.jpeg", "image/jpeg"
    if data.startswith(b"BM"):
        return "image.bmp", "image/bmp"
    if len(data) > 18 and data[1] in (0, 1) and data[2] in (1, 2, 3, 9, 10, 11) and data[16] in (8, 24, 32):
        return "image.tga", "image/tga"
    return None


def decal_texture_id(data: bytes) -> int:
    if not data.startswith(b"<roblox "):
        return 0
    match = re.search(rb'name="Texture".*?(?:\?id=|rbxassetid://)(\d+)', data, re.DOTALL)
    return int(match.group(1)) if match else 0


def upload_image(client: RobloxClient, name: str, data: bytes, group_id: int) -> int:
    info = get_image_file_info(data)
    if info is None:
        raise Exception(f"Downloaded file is not an image Roblox accepts: {data[:16].hex() or 'empty file'}")
    file_name, content_type = info
    return upload_open_cloud_asset(
        client=client,
        name=name,
        data=data,
        asset_type="Decal",
        group_id=group_id,
        file_name=file_name,
        content_type=content_type,
    )


def upload_open_cloud_asset(
    client: RobloxClient,
    name: str,
    data: bytes,
    asset_type: str,
    group_id: int,
    file_name: str,
    content_type: str,
) -> int:
    if not client.api_key:
        raise Exception(
            "Asset upload requires an Open Cloud API key with Assets Read "
            "and Write permissions."
        )
    if len(data) > 20 * 1024 * 1024:
        raise Exception(
            f"{asset_type} file is too large for Open Cloud Assets API: "
            f"{len(data) / 1024 / 1024:.2f} MB (maximum is 20 MB)"
        )

    creator = (
        {"groupId": str(group_id)}
        if group_id > 0
        else {"userId": str(client.user_id)}
    )
    request_payload = {
        "assetType": asset_type,
        "displayName": name,
        "description": f"Original ID: {TRACE.asset_id}" if getattr(TRACE, "asset_id", 0) else "",
        "creationContext": {"creator": creator},
    }
    files = {
        "request": (
            None,
            json.dumps(request_payload),
            "application/json",
        ),
        "fileContent": (file_name, data, content_type),
    }

    create_url = "https://apis.roblox.com/assets/v1/assets"
    res = client.request(
        "POST",
        create_url,
        files=files,
        headers={
            "x-api-key": client.api_key,
            "Accept": "application/json",
        },
    )
    if res.status_code != 200:
        raise Exception(
            f"{asset_type} upload failed: HTTP {res.status_code} | "
            f"{res.text.strip()}"
        )

    operation = res.json()
    operation_path = operation.get("path", "")
    if not operation_path:
        raise Exception(
            f"{asset_type} upload returned no operation path: "
            f"{json.dumps(operation)}"
        )

    operation_url = (
        "https://apis.roblox.com/assets/v1/"
        + operation_path.lstrip("/")
    )

    delays = iter((0.5, 0.5, 1.0, 1.0) if FAST_MODE else ())
    deadline = time.time() + 120
    while time.time() < deadline:
        time.sleep(next(delays, 2.0))
        status_res = client.request(
            "GET",
            operation_url,
            headers={
                "x-api-key": client.api_key,
                "Accept": "application/json",
            },
        )
        if status_res.status_code != 200:
            raise Exception(
                f"{asset_type} operation check failed: HTTP "
                f"{status_res.status_code} | {status_res.text.strip()}"
            )

        status = status_res.json()
        if not status.get("done"):
            continue

        if status.get("error") or status.get("status"):
            error = status.get("error") or status.get("status")
            raise Exception(
                f"{asset_type} moderation/upload failed: "
                f"{json.dumps(error)}"
            )

        response = status.get("response") or {}
        asset_id = response.get("assetId")
        if not asset_id:
            asset_path = response.get("path", "")
            asset_id = asset_path.rsplit("/", 1)[-1] if asset_path else ""
        if str(asset_id).isdigit():
            return int(asset_id)

        raise Exception(
            f"{asset_type} operation finished without an asset ID: "
            f"{json.dumps(status)}"
        )

    raise Exception(f"{asset_type} upload timed out while waiting for Roblox.")


def upload_animation(client: RobloxClient, name: str, data: bytes, group_id: int) -> int:
    return upload_open_cloud_asset(
        client=client,
        name=name,
        data=data,
        asset_type="Animation",
        group_id=group_id,
        file_name="animation.rbxm",
        content_type="model/x-rbxm",
    )


def upload_mesh(client: RobloxClient, name: str, data: bytes, group_id: int) -> int:
    return upload_open_cloud_asset(
        client=client,
        name=name,
        data=data,
        asset_type="Mesh",
        group_id=group_id,
        file_name="mesh.mesh",
        content_type="model/x-file-mesh-data",
    )


def get_audio_file_info(data: bytes) -> Tuple[str, str]:

    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise Exception(
            "Asset content is PNG/Image, but the selected reupload type is "
            "Sound. Select Image for this asset ID."
        )
    if data.startswith(b"OggS"):
        return "audio.ogg", "audio/ogg"
    if data.startswith(b"fLaC"):
        return "audio.flac", "audio/flac"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio.wav", "audio/wav"
    if data.startswith(b"ID3") or (
        len(data) >= 2
        and data[0] == 0xFF
        and (data[1] & 0xE0) == 0xE0
    ):
        return "audio.mp3", "audio/mpeg"
    raise Exception(
        "Downloaded audio has an unsupported signature: "
        f"{data[:16].hex() or 'empty file'}"
    )


def upload_sound(client: RobloxClient, name: str, data: bytes, group_id: int, universe_id: int) -> int:
    file_name, content_type = get_audio_file_info(data)
    new_id = upload_open_cloud_asset(
        client=client,
        name=name,
        data=data,
        asset_type="Audio",
        group_id=group_id,
        file_name=file_name,
        content_type=content_type,
    )

    if universe_id > 0:
        grant_url = f"https://assetpermissions.roblox.com/v1/assets/{new_id}/permissions"
        perm_payload = {
            "requests": [{
                "subjectType": "Universe",
                "subjectId": str(universe_id),
                "action": "Use"
            }]
        }
        try:
            client.request("PATCH", grant_url, json=perm_payload)
        except requests.RequestException as exc:
            log_error(f"sound {new_id}: could not grant universe permission: {exc}")

    return new_id


def process_reupload_task(req: Dict[str, Any], client: RobloxClient):
    global SMART_PLACE_ID
    asset_type = req.get("assetType")
    place_id = req.get("placeId", 0)
    creator_id = req.get("creatorId", 0)
    is_group = req.get("isGroup", False)
    ids = req.get("ids", [])
    default_place_ids = req.get("defaultPlaceIds", [])
    deep_search = bool(req.get("deepSearch", req.get("deep_search", False)))
    with SMART_PLACE_LOCK:
        SMART_PLACE_ID = 0

    print("processing assets")
    start_time = time.time()
    stopped = ""
    state.asset_type = asset_type
    state.reused = 0
    state.owned = 0
    state.listener("batch_start", len(ids))
    if asset_type == "Sound":
        left = audio_uploads_left(client)
        if left is not None:
            state.listener("quota", (left, max(0, len(ids) - left)))

    try:
        universe_id = 0
        if place_id > 0:
            try:
                universe_id = get_universe_id_from_place(client, place_id)
            except Exception:
                pass

        all_places = get_creator_places(
            client, creator_id, bool(is_group), default_place_ids
        )
        if place_id > 0 and place_id not in all_places:
            all_places.append(place_id)
        if SEARCH_MODE == "popular":
            all_places = sort_places_by_popularity(all_places)

        def reupload_one(asset_id: int, info_map: Dict[int, Dict[str, Any]]):
            TRACE.lines = []
            TRACE.asset_id = asset_id
            state.listener("asset_start", asset_id)
            try:
                error = attempt(asset_id, info_map)
                if error:
                    record(error)
                    path = save_asset_errors(asset_id, TRACE.lines)
                    state.listener("asset_done", (asset_id, False, friendly_reason("\n".join(TRACE.lines)), path))
                else:
                    state.listener("asset_done", (asset_id, True, "", ""))
            finally:
                TRACE.lines = None
                TRACE.asset_id = 0

        def attempt(asset_id: int, info_map: Dict[int, Dict[str, Any]]) -> str:
            global SMART_PLACE_ID
            info = info_map.get(asset_id, {})
            asset_name = info.get("name", f"Asset_{asset_id}")

            print(f"fetching asset: {asset_id}")
            group_id = creator_id if is_group else 0
            scope = cache_scope(client, asset_type, group_id)

            if cache_enabled():
                earlier = upload_cache.get(f"{scope}|id:{asset_id}")
                if earlier:
                    print(f"reusing {earlier} for {asset_id}")
                    state.add_item(asset_id, earlier, reused=True)
                    return ""

            try:
                details = get_asset_details(client, asset_id)
                asset_name = details.get("Name") or asset_name

                if details.get("AssetTypeId") == 9:
                    return f"asset {asset_id} failed: this ID is a place (AssetTypeId=9)"

                asset_creator = details.get("Creator") or {}
                asset_creator_id = (
                    asset_creator.get("CreatorTargetId")
                    or asset_creator.get("Id")
                    or 0
                )
                asset_creator_type = asset_creator.get("CreatorType")

                if skip_own_enabled() and owned_by_target(client, asset_creator_id, asset_creator_type, creator_id, bool(is_group)):
                    print(f"asset {asset_id} already belongs to the target creator")
                    state.add_item(asset_id, asset_id, owned=True)
                    return ""

                creator_places = get_all_creator_place_ids(
                    client,
                    asset_creator_id,
                    asset_creator_type,
                    default_place_ids,
                    asset_id,
                )
                search_places = list(all_places)
                for candidate in creator_places:
                    if candidate not in search_places:
                        search_places.append(candidate)
                if SEARCH_MODE == "popular":
                    search_places = sort_places_by_popularity(search_places)

                with SMART_PLACE_LOCK:
                    preferred_place_id = SMART_PLACE_ID

                asset_bytes, accepted_place_id = download_asset_bytes(
                    client,
                    asset_id,
                    search_places,
                    deep_search=deep_search,
                    creator_id=asset_creator_id,
                    creator_type=asset_creator_type,
                    preferred_place_id=preferred_place_id,
                )
                if SEARCH_MODE == "smart" and accepted_place_id > 0:
                    with SMART_PLACE_LOCK:
                        if SMART_PLACE_ID == 0:
                            SMART_PLACE_ID = accepted_place_id
                            print(
                                f"smart mode learned placeId={accepted_place_id}"
                            )

                if asset_type == "Image":
                    texture_id = decal_texture_id(asset_bytes)
                    if texture_id:
                        asset_bytes, _ = download_asset_bytes(
                            client, texture_id, search_places, preferred_place_id=accepted_place_id
                        )
                elif asset_type == "Mesh":
                    record(f"mesh file starts with {asset_bytes[:12]!r}, {len(asset_bytes)} bytes")

                content_key = f"{scope}|sha:{hashlib.sha256(asset_bytes).hexdigest()}"
                if cache_enabled():
                    earlier = upload_cache.get(content_key)
                    if earlier:
                        print(f"reusing {earlier} for {asset_id}, same file")
                        upload_cache.put(f"{scope}|id:{asset_id}", earlier)
                        state.add_item(asset_id, earlier, reused=True)
                        return ""

                new_id = 0
                if asset_type == "Image":
                    new_id = upload_image(client, asset_name, asset_bytes, group_id)
                elif asset_type == "Animation":
                    new_id = upload_animation(client, asset_name, asset_bytes, group_id)
                elif asset_type == "Mesh":
                    new_id = upload_mesh(client, asset_name, asset_bytes, group_id)
                elif asset_type == "Sound":
                    new_id = upload_sound(client, asset_name, asset_bytes, group_id, universe_id)

                if new_id > 0:
                    print(f"successful {asset_id}")
                    if cache_enabled():
                        upload_cache.put(content_key, new_id)
                        upload_cache.put(f"{scope}|id:{asset_id}", new_id)
                    state.add_item(asset_id, new_id)
                    return ""
                return f"asset {asset_id} failed: uploader returned no asset ID"
            except Exception as err:
                return f"asset {asset_id} failed during download/upload: {type(err).__name__}: {err}"

        pool = None
        if FAST_MODE:
            print(f"fast mode: {FAST_WORKERS} assets at a time")
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=FAST_WORKERS)

        try:
            chunk_size = 50
            for i in range(0, len(ids), chunk_size):
                chunk = ids[i:i + chunk_size]
                assets_info = fetch_asset_info(client, chunk)
                info_map = {item["id"]: item for item in assets_info}

                if pool:
                    list(pool.map(lambda asset_id: reupload_one(asset_id, info_map), chunk))
                else:
                    for asset_id in chunk:
                        reupload_one(asset_id, info_map)
        finally:
            if pool:
                pool.shutdown()

    except Exception as e:
        log_error(f"reupload task failed\n{traceback.format_exc()}")
        stopped = friendly_reason(f"{type(e).__name__}: {e}")

    print(f"finished in {int(time.time() - start_time)}s")

    upload_cache.flush()
    state.busy = False
    state.finished = False
    state.listener("batch_end", stopped)


class ReuploaderRequestHandler(BaseHTTPRequestHandler):
    client: Optional[RobloxClient] = None

    def do_GET(self):
        if self.path == "/" or self.path.startswith("/?"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()

            busy = state.busy
            history = state.drain()
            if len(history) == 0 and not busy:
                if not state.finished:
                    state.finished = True
                    state.busy = False
                    state.export_json = False
                    state.clear()
                    self.wfile.write(b"done")
                    print("finished")
                    return

            self.wfile.write(json.dumps(history).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == "/reupload":
            if state.busy or not state.finished:
                self.send_response(503)
                self.end_headers()
                return

            content_length = int(self.headers.get("Content-Length", 0))
            body_bytes = self.rfile.read(content_length)

            try:
                req = json.loads(body_bytes.decode("utf-8"))
            except Exception:
                self.send_response(400)
                self.end_headers()
                return

            asset_type = req.get("assetType")
            if asset_type not in ["Animation", "Mesh", "Sound", "Image"]:
                self.send_response(404)
                self.end_headers()
                return

            state.export_json = bool(req.get("exportJson", req.get("exportJSON", False)))
            state.export_history = []
            if state.export_json:
                t_str = time.strftime("%Y-%m-%d_%H-%M-%S")
                os.makedirs(EXPORT_DIR, exist_ok=True)
                state.exported_json_name = os.path.join(EXPORT_DIR, f"Output_{asset_type}_{t_str}.json")

            state.backup_name = ""
            if config_data.get("backup", "1") == "1":
                try:
                    os.makedirs(backup_dir(), exist_ok=True)
                    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
                    state.backup_name = os.path.join(backup_dir(), f"Backup_{asset_type}_{stamp}.json")
                except OSError:
                    pass

            state.busy = True
            state.finished = False

            t = threading.Thread(target=process_reupload_task, args=(req, self.client))
            t.daemon = True
            t.start()

            self.send_response(200)
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        return


APP_NAME = "AssetReuploader"
EXE_NAME = APP_NAME + (".exe" if os.name == "nt" else "")
SHORTCUT_NAME = APP_NAME + ".lnk"
PLUGIN_NAME = "AssetReuploader.rbxmx"
SCRIPT_NAME = "Reuploader.py"
SCRIPT_PATH = os.path.join(STUFF_DIR, SCRIPT_NAME)
BUILD_DIR = os.path.join(STUFF_DIR, "build")
APP_DIR = os.path.join(STUFF_DIR, "app")
LOG_FILE = os.path.join(DATA_DIR, "setup.log")
RAW_URL = "https://raw.githubusercontent.com/{repo}/{branch}/{name}"
PACKAGES = ["requests==2.32.3", "pyinstaller==6.11.1", "pillow==11.0.0", "PySide6-Essentials==6.8.1"]
ICON_NAME = "icon.png"
SETUP_NAME = "Setup.bat"
VERSION_FILE = os.path.join(DATA_DIR, "version.txt")
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class StepFailed(Exception):
    pass


class Journal:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.file = open(path, "w", encoding="utf-8")
        self.on_activity: Callable[[str], None] = lambda text: None
        self.on_fraction: Callable[[float], None] = lambda value: None

    def write(self, text: str):
        self.file.write(text)
        self.file.flush()


def interpreter() -> str:
    folder, name = os.path.split(sys.executable)
    if name.lower() == "pythonw.exe":
        return os.path.join(folder, "python.exe")
    return sys.executable


def windowed_interpreter() -> str:
    folder, name = os.path.split(sys.executable)
    if name.lower() == "python.exe":
        return os.path.join(folder, "pythonw.exe")
    return sys.executable


TCL_VARIABLES = ("TCL_LIBRARY", "TK_LIBRARY", "TIX_LIBRARY", "TCLLIBPATH")
READY_FILE = os.path.join(DATA_DIR, "updater.ready")


def clean_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("_MEI", "_PYI"))}
    bundle = getattr(sys, "_MEIPASS", "")
    if bundle:
        # Tcl/Tk paths point into the temp folder that dies with this process
        for name in TCL_VARIABLES:
            env.pop(name, None)
        if "PATH" in env:
            env["PATH"] = os.pathsep.join(
                p for p in env["PATH"].split(os.pathsep)
                if not os.path.normcase(p).startswith(os.path.normcase(bundle))
            )
        original = env.pop("LD_LIBRARY_PATH_ORIG", None)
        env.pop("LD_LIBRARY_PATH", None)
        if original is not None:
            env["LD_LIBRARY_PATH"] = original
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def scrub_inherited_env():
    if getattr(sys, "frozen", False):
        return
    for name in TCL_VARIABLES:
        if "_MEI" in os.environ.get(name, ""):
            del os.environ[name]


def run(journal: Journal, args: List[str], on_line: Optional[Callable[[str], None]] = None):
    journal.write("$ " + " ".join(args) + "\n")
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        creationflags=HIDDEN,
        env={**clean_env(), "PYTHONUNBUFFERED": "1"},
    )
    for line in proc.stdout:
        line = line.rstrip()
        if not line.startswith("Progress "):
            journal.write(line + "\n")
        if on_line:
            on_line(line)
    if proc.wait() != 0:
        raise StepFailed(f"{os.path.basename(args[0])} exited with code {proc.returncode}")


def megabytes(done: int, total: int = 0) -> str:
    if total:
        return f"{done / 1048576:.1f} of {total / 1048576:.1f} MB"
    return f"{done / 1048576:.1f} MB"


def fetch(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> bytes:
    for attempt in (1, 2, 3):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": APP_NAME, **(headers or {})})
            with urllib.request.urlopen(request, timeout=60) as response:
                total = int(response.headers.get("Content-Length") or 0)
                data = bytearray()
                while True:
                    chunk = response.read1(16384)
                    if not chunk:
                        break
                    data += chunk
                    if on_progress:
                        on_progress(len(data), total)
                if total and len(data) < total:
                    raise OSError("the connection closed early")
                return bytes(data)
        except OSError:
            if attempt == 3:
                raise
            time.sleep(2 * attempt)
    raise StepFailed("download failed")


def parse_version(tag: str) -> Tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", tag))


def script_version(text: str) -> str:
    match = re.search(r'^VERSION = "([0-9.]+)"', text, re.MULTILINE)
    return match.group(1) if match else ""


def cached_version() -> str:
    return read_text(VERSION_FILE) or VERSION


def available_update() -> Optional[str]:
    if not UPDATE_REPO:
        return None
    url = RAW_URL.format(repo=UPDATE_REPO, branch=UPDATE_BRANCH, name=SCRIPT_NAME)
    text = fetch(url, {"Range": "bytes=0-4095"}).decode("utf-8", errors="replace")
    remote = script_version(text)
    if remote and parse_version(remote) > parse_version(cached_version()):
        return remote
    return None


def launch_updater() -> subprocess.Popen:
    python = read_text(os.path.join(DATA_DIR, "python.txt"))
    if not python or not os.path.exists(python) or not os.path.exists(SCRIPT_PATH):
        raise Exception("Setup files are missing. Run Setup.bat again.")
    folder, name = os.path.split(python)
    windowless = os.path.join(folder, "pythonw.exe")
    if name.lower() == "python.exe" and os.path.exists(windowless):
        python = windowless
    try:
        os.remove(READY_FILE)
    except OSError:
        pass
    return subprocess.Popen(
        [python, SCRIPT_PATH, "--mode", "update"],
        cwd=ROOT_DIR,
        env=clean_env(),
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        close_fds=True,
    )


def pull_source(journal: Journal) -> Optional[str]:
    staged: Dict[str, bytes] = {}
    for number, name in enumerate((SCRIPT_NAME, PLUGIN_NAME)):
        def show(done: int, total: int, name=name, number=number):
            journal.on_activity(f"Downloading {name}: {megabytes(done, total)}")
            if total:
                journal.on_fraction((number + done / total) / 2 * 0.95)

        journal.on_activity(f"Connecting to GitHub for {name}")
        url = RAW_URL.format(repo=UPDATE_REPO, branch=UPDATE_BRANCH, name=name)
        journal.write(f"downloading {url}\n")
        try:
            staged[name] = fetch(url, on_progress=show)
        except OSError as e:
            raise StepFailed(f"Could not reach GitHub ({e}).")
    if b'VERSION = "' not in staged[SCRIPT_NAME]:
        raise StepFailed("The downloaded script is not valid.")
    try:
        icon = fetch(RAW_URL.format(repo=UPDATE_REPO, branch=UPDATE_BRANCH, name=ICON_NAME))
        if icon.startswith(b"\x89PNG"):
            staged[ICON_NAME] = icon
    except OSError:
        journal.write("icon is not available\n")
    for name, data in staged.items():
        path = os.path.join(STUFF_DIR, name)
        with open(path + ".new", "wb") as f:
            f.write(data)
        os.replace(path + ".new", path)
    journal.on_fraction(1.0)
    return None


def pip_reports_progress() -> bool:
    try:
        from importlib.metadata import version
        return parse_version(version("pip"))[:2] >= (24, 1)
    except Exception:
        return False


def plan_downloads(journal: Journal) -> Dict[str, int]:
    report = os.path.join(STUFF_DIR, "pip_report.json")
    command = [interpreter(), "-m", "pip", "install", "--dry-run", "--quiet", "--no-input",
               "--disable-pip-version-check", "--report", report, *PACKAGES]
    try:
        run(journal, command)
        with open(report, "r", encoding="utf-8") as f:
            items = json.load(f).get("install", [])
        urls = [item["download_info"]["url"] for item in items if item.get("download_info", {}).get("url", "").startswith("http")]

        def size_of(url: str) -> int:
            request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": APP_NAME})
            with urllib.request.urlopen(request, timeout=20) as reply:
                return int(reply.headers.get("Content-Length", 0))

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            sizes = list(pool.map(size_of, urls))
        if not all(sizes):
            return {}
        return {urllib.parse.unquote(url.rsplit("/", 1)[1]): size for url, size in zip(urls, sizes)}
    except (StepFailed, OSError, ValueError, KeyError, TypeError) as e:
        journal.write(f"download sizes unknown: {e}\n")
        return {}
    finally:
        remove_file(report)


def sized_watcher(journal: Journal, sizes: Dict[str, int]) -> Callable[[str], None]:
    total = sum(sizes.values())
    state_ = {"finished": 0, "file": "", "partial": 0}

    def move():
        done = state_["finished"] + state_["partial"]
        journal.on_fraction(0.04 + 0.88 * min(1.0, done / total if total else 1.0))

    def watch(line: str):
        text = line.strip()
        progress = re.match(r"Progress (\d+) of (\d+)", text)
        if progress and state_["file"]:
            state_["partial"] = min(int(progress.group(1)), sizes[state_["file"]])
            journal.on_activity(f"Downloading {state_['file'].split('-')[0]}: {megabytes(int(progress.group(1)), int(progress.group(2)))}")
            move()
            return
        if text.startswith(("Downloading ", "Using cached ")) and ".metadata" not in text:
            name = next((n for n in sizes if n in urllib.parse.unquote(text)), "")
            if name and name != state_["file"]:
                if state_["file"]:
                    state_["finished"] += sizes[state_["file"]]
                state_["file"], state_["partial"] = name, 0
                journal.on_activity(("Downloading " if text.startswith("Downloading") else "Found ") + name.split("-")[0])
                move()
        elif text.startswith("Installing collected"):
            state_["finished"], state_["partial"], state_["file"] = total, 0, ""
            journal.on_activity("Installing the downloaded packages")
            journal.on_fraction(0.93)

    return watch


def pip_watcher(journal: Journal) -> Callable[[str], None]:
    current = ["packages"]
    seen: List[str] = []

    def watch(line: str):
        text = line.strip()
        progress = re.match(r"Progress (\d+) of (\d+)", text)
        if progress:
            done, total = int(progress.group(1)), int(progress.group(2))
            journal.on_activity(f"Downloading {current[0]}: {megabytes(done, total)}")
        elif text.startswith("Collecting "):
            current[0] = re.split(r"[=<>!~;\[ ]", text[len("Collecting "):])[0]
            seen.append(current[0])
            journal.on_activity(f"Looking for {current[0]}")
            journal.on_fraction(min(0.85, len(seen) / 12))
        elif text.startswith("Downloading "):
            size = re.search(r"\(([\d.]+ ?[kMG]B)\)$", text)
            journal.on_activity(f"Downloading {current[0]}" + (f" ({size.group(1)})" if size else ""))
        elif text.startswith("Installing collected"):
            journal.on_activity("Installing the downloaded packages")
            journal.on_fraction(0.9)

    return watch


def install_packages(journal: Journal) -> Optional[str]:
    command = [interpreter(), "-m", "pip", "install", "--disable-pip-version-check", "--no-input"]
    if pip_reports_progress():
        command += ["--progress-bar", "raw"]
    command += PACKAGES
    journal.on_activity("Checking what is needed")
    sizes = plan_downloads(journal)
    journal.on_fraction(0.04)
    for attempt in (1, 2, 3):
        try:
            journal.on_activity("Checking what is needed")
            run(journal, command, sized_watcher(journal, sizes) if sizes else pip_watcher(journal))
            journal.on_fraction(1.0)
            return None
        except StepFailed:
            if attempt == 3:
                raise StepFailed("Could not download the required packages. Check your connection and try again.")
            journal.on_activity(f"The download failed, trying again ({attempt + 1} of 3)")
            time.sleep(3)
    return None


def install_plugin(journal: Journal) -> Optional[str]:
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        journal.write("LOCALAPPDATA is not set, skipping the plugin\n")
        return None
    folder = os.path.join(local, "Roblox", "Plugins")
    os.makedirs(folder, exist_ok=True)
    shutil.copyfile(os.path.join(STUFF_DIR, PLUGIN_NAME), os.path.join(folder, PLUGIN_NAME))
    journal.write(f"plugin copied to {folder}\n")
    return None


def swap_app(built: str, target: str):
    deadline = time.time() + 120
    parked = target + ".old"
    shutil.rmtree(parked, ignore_errors=True)
    while os.path.exists(target):
        try:
            os.rename(target, parked)
            break
        except OSError:
            if time.time() > deadline:
                raise StepFailed("The old version is still open. Close it and run Setup again.")
            time.sleep(1)
    try:
        os.rename(built, target)
    except OSError:
        if os.path.exists(parked) and not os.path.exists(target):
            os.rename(parked, target)
        raise StepFailed("The new version could not be put in place.")
    shutil.rmtree(parked, ignore_errors=True)


def write_shortcut(journal: Journal, exe: str):
    if os.name != "nt":
        return
    link = os.path.join(ROOT_DIR, SHORTCUT_NAME)
    script = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($args[0]);"
        "$s.TargetPath = $args[1]; $s.WorkingDirectory = $args[2]; $s.IconLocation = $args[1]; $s.Save()"
    )
    run(journal, ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script, link, exe, ROOT_DIR])
    legacy = os.path.join(ROOT_DIR, EXE_NAME)
    if os.path.exists(legacy):
        try:
            os.remove(legacy)
        except OSError:
            journal.write("the old single-file app is still open and was left in place\n")


def app_exe() -> str:
    packed = os.path.join(APP_DIR, EXE_NAME)
    return packed if os.path.exists(packed) else os.path.join(ROOT_DIR, EXE_NAME)


def write_launcher(journal: Journal):
    if os.name != "nt":
        return
    script = os.path.join(ROOT_DIR, APP_NAME + ".vbs")
    lines = [
        'Set shell = CreateObject("WScript.Shell")',
        f'shell.Run """{windowed_interpreter()}"" ""{SCRIPT_PATH}""", 0',
    ]
    with open(script, "w", encoding="utf-8") as f:
        f.write("\r\n".join(lines) + "\r\n")
    journal.write(f"wrote {script}\n")


def make_icon(journal: Journal) -> Optional[str]:
    source = os.path.join(STUFF_DIR, ICON_NAME)
    if not os.path.exists(source):
        return None
    try:
        importlib.invalidate_caches()
        from PIL import Image
        picture = Image.open(source).convert("RGBA")
        side = max(picture.size)
        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        canvas.paste(picture, ((side - picture.width) // 2, (side - picture.height) // 2))
        os.makedirs(BUILD_DIR, exist_ok=True)
        target = os.path.join(BUILD_DIR, "icon.ico")
        canvas.save(target, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
        return target
    except Exception as e:
        journal.write(f"icon skipped: {e}\n")
        return None


BUILD_PHASES = [
    ("Building Analysis", 0.1, "Reading the program"),
    ("Looking for dynamic libraries", 0.4, "Collecting libraries"),
    ("Building PYZ", 0.55, "Packing the program"),
    ("Building PKG", 0.65, "Compressing"),
    ("Building EXE", 0.85, "Writing the app"),
    ("Building COLLECT", 0.93, "Collecting the files"),
]


def build_app(journal: Journal) -> Optional[str]:
    dist = os.path.join(BUILD_DIR, "dist")
    shutil.rmtree(dist, ignore_errors=True)
    icon = make_icon(journal)
    command = [
        interpreter(), "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onedir", "--noconsole",
        *(["--icon", icon] if icon else []),
        "--name", APP_NAME,
        "--distpath", dist,
        "--workpath", os.path.join(BUILD_DIR, "work"),
        "--specpath", BUILD_DIR,
        SCRIPT_PATH,
    ]
    history = os.path.join(user_dir(), "build_lines")
    try:
        expected = int(read_text(history).strip())
    except ValueError:
        expected = 0
    lines = [0]

    def watch(line: str):
        lines[0] += 1
        for marker, fraction, text in BUILD_PHASES:
            if marker in line:
                journal.on_activity(text)
                if not expected:
                    journal.on_fraction(fraction)
        if expected:
            journal.on_fraction(min(0.95, lines[0] / expected))

    try:
        journal.on_activity("Starting the compiler")
        run(journal, command, watch)
        built = os.path.join(dist, APP_NAME)
        if not os.path.exists(os.path.join(built, EXE_NAME)):
            raise StepFailed("The build did not produce an app.")
        journal.on_fraction(0.96)
        os.makedirs(user_dir(), exist_ok=True)
        with open(history, "w", encoding="utf-8") as f:
            f.write(str(lines[0]))
        swap_app(built, APP_DIR)
        journal.on_fraction(0.98)
        write_shortcut(journal, os.path.join(APP_DIR, EXE_NAME))
        journal.on_fraction(1.0)
    except StepFailed as e:
        journal.write(f"build failed: {e}\n")
        write_launcher(journal)
        return "The app could not be compiled here, so it runs through a launcher instead."
    finally:
        shutil.rmtree(BUILD_DIR, ignore_errors=True)
    return None


def finish(journal: Journal) -> Optional[str]:
    version = script_version(read_text(SCRIPT_PATH))
    if version:
        with open(VERSION_FILE, "w", encoding="utf-8") as f:
            f.write(version + "\n")
    if os.path.exists(os.path.join(APP_DIR, EXE_NAME)):
        for name in os.listdir(ROOT_DIR):
            if "setup" in name.lower() and name.lower().endswith(".bat"):
                try:
                    os.remove(os.path.join(ROOT_DIR, name))
                except OSError:
                    pass
    return None


def launch_app():
    exe = app_exe()
    command = [exe] if os.path.exists(exe) else [windowed_interpreter(), SCRIPT_PATH]
    subprocess.Popen(command, cwd=ROOT_DIR, env=clean_env(), close_fds=True)


Step = Tuple[str, Callable[[Journal], Optional[str]]]


def plan(mode: str) -> List[Step]:
    steps: List[Step] = []
    if mode == "update":
        steps.append(("Downloading the update", pull_source))
    steps.append(("Installing components", install_packages))
    steps.append(("Adding the Roblox Studio plugin", install_plugin))
    steps.append(("Building the app", build_app))
    steps.append(("Finishing up", finish))
    return steps


THEMES: Dict[str, Tuple[str, str, str, str, str, str]] = {
    "Dark": ("#14161a", "#1b1e24", "#2a2e37", "#e8eaee", "#8a909c", "#4f8cff"),
    "Ice": ("#eef3f8", "#ffffff", "#c9d6e3", "#14202e", "#5f7389", "#2a8fd6"),
    "Mars": ("#1c1311", "#281b18", "#3d2a25", "#f1e6e0", "#a58a80", "#e2603a"),
    "Midnight": ("#0b0e1a", "#121728", "#202744", "#e4e8f5", "#7f89ad", "#5b7cff"),
    "Aurora": ("#0d1a1c", "#132629", "#1f3b3f", "#e3f4f1", "#7fa7a3", "#3fd0a4"),
    "Forest": ("#121a14", "#1a251c", "#2a3b2d", "#e5eee6", "#86a08a", "#6dbb5a"),
}
custom_themes: Dict[str, Tuple[str, ...]] = {}

BG, PANEL, LINE, TEXT, MUTED, ACCENT = THEMES["Dark"]
ACCENT_HOVER = "#6b9dff"
GOOD = "#46b27a"
WARN = "#e0a64a"
HANDLE = "#3a3f4a"
BAD = "#e26d6d"
FONT = "Segoe UI"


def all_themes() -> Dict[str, Tuple[str, ...]]:
    return {**THEMES, **custom_themes}


def apply_colors(colors: Tuple[str, ...]):
    global BG, PANEL, LINE, TEXT, MUTED, ACCENT, ACCENT_HOVER, HANDLE
    BG, PANEL, LINE, TEXT, MUTED, ACCENT = colors
    ACCENT_HOVER = mix(ACCENT, "#ffffff", 0.18)
    HANDLE = mix(LINE, TEXT, 0.2)


def readable_on(color: str) -> str:
    red, green, blue = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return "#14161a" if red * 299 + green * 587 + blue * 114 > 160000 else "#ffffff"


def load_custom_themes():
    custom_themes.clear()
    try:
        with open(user_path(THEMES_FILE), encoding="utf-8") as f:
            saved = json.load(f)
        for name, colors in saved.items():
            if len(colors) == 6 and all(re.fullmatch(r"#[0-9a-f]{6}", c) for c in colors):
                custom_themes[name] = tuple(colors)
    except (OSError, ValueError, AttributeError):
        pass


def save_custom_themes():
    try:
        os.makedirs(user_dir(), exist_ok=True)
        with open(user_path(THEMES_FILE), "w", encoding="utf-8") as f:
            json.dump(custom_themes, f, indent=2)
    except OSError as e:
        log_error(f"could not save themes: {e}")


THEME_KEYS = ("ForegroundColor", "BackgroundColor", "BorderColor", "TextColor", "DimmedTextColor", "ToggleBackgroundColor")


def theme_from_file(path: str) -> Tuple[str, Tuple[str, ...]]:
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)

    def color(key: str) -> Optional[str]:
        value = raw.get(key)
        if isinstance(value, list) and len(value) == 3 and all(isinstance(v, (int, float)) for v in value):
            return "#%02x%02x%02x" % tuple(max(0, min(255, int(v))) for v in value)
        return None

    back, panel, line, text, muted, accent = (color(key) for key in THEME_KEYS)
    if not back or not text:
        raise ValueError("The file has no background or text color.")
    colors = (
        back,
        panel or mix(back, text, 0.06),
        line or mix(back, text, 0.16),
        text,
        muted or mix(back, text, 0.5),
        accent or THEMES["Dark"][5],
    )
    name = str(raw.get("Name") or os.path.splitext(os.path.basename(path))[0])[:24]
    return name, colors


def rounded(w: int, h: int, r: int) -> List[int]:
    return [
        r, 0, w - r, 0, w, 0, w, r, w, h - r, w, h,
        w - r, h, r, h, 0, h, 0, h - r, 0, r, 0, 0,
    ]


def text_label(parent, text: str, size: int = 10, color: Optional[str] = None, weight: str = "normal", **options):
    return tk.Label(
        parent,
        text=text,
        bg=parent.cget("bg"),
        fg=color or TEXT,
        font=(FONT, size, weight),
        anchor="w",
        justify="left",
        **options,
    )


class SetupButton(tk.Canvas):
    def __init__(self, parent, text: str, command, primary: bool = True, width: int = 120, height: int = 38, bordered: bool = False):
        super().__init__(
            parent,
            width=width,
            height=height,
            bg=parent.cget("bg"),
            highlightthickness=0,
            bd=0,
        )
        self.size = (width, height)
        self.text = text
        self.command = command
        self.primary = primary
        self.bordered = bordered
        self.enabled = True
        self.hovered = False
        self.level = 0.0
        self.bind("<Enter>", lambda e: self.set_hover(True))
        self.bind("<Leave>", lambda e: self.set_hover(False))
        self.bind("<ButtonRelease-1>", self.on_release)
        self.render()

    def set_hover(self, hovered: bool):
        self.hovered = hovered
        fade(self, 1.0 if hovered else 0.0)

    def on_release(self, event):
        w, h = self.size
        if self.enabled and 0 <= event.x <= w and 0 <= event.y <= h:
            self.command()

    def update_state(self, text: Optional[str] = None, enabled: Optional[bool] = None):
        if text is not None:
            self.text = text
        if enabled is not None:
            self.enabled = enabled
        self.render()

    def render(self):
        w, h = self.size
        if not self.enabled:
            fill, ink = LINE, MUTED
        elif self.primary:
            fill, ink = mix(ACCENT, ACCENT_HOVER, self.level), readable_on(ACCENT)
        elif self.bordered:
            fill, ink = mix(BG, LINE, self.level), TEXT
        else:
            fill, ink = mix(PANEL, LINE, self.level), TEXT
        self.configure(cursor="hand2" if self.enabled else "arrow")
        self.delete("all")
        edge = LINE if self.bordered and self.enabled else fill
        self.create_polygon(rounded(w, h, 8 if not self.bordered else 5), smooth=True, fill=fill, outline=edge)
        self.create_text(w / 2, h / 2, text=self.text, fill=ink, font=(FONT, 10))


def apply_icon(root: tk.Tk):
    try:
        image = tk.PhotoImage(file=os.path.join(STUFF_DIR, ICON_NAME))
    except tk.TclError:
        return
    factor = max(1, image.width() // 128)
    if factor > 1:
        image = image.subsample(factor)
    root.iconphoto(True, image)
    root.icon_image = image


def place_window(root: tk.Tk, width: int, height: int):
    x = (root.winfo_screenwidth() - width) // 2
    y = (root.winfo_screenheight() - height) // 3
    root.geometry(f"{width}x{height}+{x}+{y}")


CONTENT_WIDTH = 496
PROGRESS_WIDTH = 456

SEARCH_CHOICES = [
    (
        "smart",
        "Smart",
        "Tries without a place first, then sticks with the first place that works.",
    ),
    (
        "popular",
        "Popular games first",
        "Orders the creator's places by visits and tries the busiest ones first.",
    ),
]


def page_heading(parent, title: str, subtitle: str):
    text_label(parent, title, 18, weight="bold").pack(fill="x")
    text_label(parent, subtitle, 10, MUTED, wraplength=CONTENT_WIDTH).pack(fill="x", pady=(6, 0))


def mix(back: str, color: str, amount: float) -> str:
    amount = max(0.0, min(1.0, amount))
    a = [int(back[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(color[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(x + (y - x) * amount) for x, y in zip(a, b))


def draw_spinner(canvas: tk.Canvas, x: float, y: float, back: str, alpha: float = 1.0, color: Optional[str] = None):
    color = color or ACCENT
    box = (x - 8, y - 8, x + 8, y + 8)
    canvas.create_oval(*box, outline=mix(back, LINE, alpha), width=3)
    canvas.create_arc(
        *box, start=90 - (time.time() * 360) % 360, extent=-100,
        style="arc", outline=mix(back, color, alpha), width=3,
    )





NOTIFY_AFTER = 20
NOTIFY_ID = "AssetReuploader"
TOAST_SCRIPT = """
$ErrorActionPreference = 'Stop'
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$template = [Windows.UI.Notifications.ToastTemplateType]::ToastText02
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent($template)
$texts = $xml.GetElementsByTagName('text')
$null = $texts.Item(0).AppendChild($xml.CreateTextNode($env:TOAST_TITLE))
$null = $texts.Item(1).AppendChild($xml.CreateTextNode($env:TOAST_BODY))
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:TOAST_ID).Show($toast)
"""


def register_notifications():
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Software\\Classes\\AppUserModelId\\" + NOTIFY_ID) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "Asset Reuploader")
        icon = os.path.join(STUFF_DIR, ICON_NAME)
        if os.path.exists(icon):
            winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, icon)


def send_notification(title: str, body: str):
    try:
        register_notifications()
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", TOAST_SCRIPT],
            env={**clean_env(), "TOAST_TITLE": title, "TOAST_BODY": body, "TOAST_ID": NOTIFY_ID},
            capture_output=True,
            text=True,
            errors="replace",
            creationflags=HIDDEN,
            timeout=30,
        )
        if result.returncode != 0:
            log_error(f"notification failed: {result.stderr.strip()}")
    except (OSError, subprocess.SubprocessError) as e:
        log_error(f"notification failed: {e}")


def notify(title: str, body: str):
    if os.name == "nt":
        threading.Thread(target=send_notification, args=(title, body), daemon=True).start()


WEBHOOK_HOSTS = ("discord.com", "discordapp.com", "canary.discord.com", "ptb.discord.com")


def notify_seconds() -> int:
    try:
        return max(0, int(config_data.get("notify_after", "20")))
    except ValueError:
        return NOTIFY_AFTER


def webhook_valid(url: str) -> bool:
    parts = urllib.parse.urlparse(url)
    return parts.scheme == "https" and parts.hostname in WEBHOOK_HOSTS and parts.path.startswith("/api/webhooks/")


def duration_text(seconds: float) -> str:
    minutes, rest = divmod(int(round(seconds)), 60)
    return f"{minutes} min {rest} s" if minutes else f"{rest} s"


def report_embed(kind: str, uploaded: int, failed: int, seconds: float, reasons: List[str], stopped: str, reused: int = 0, owned: int = 0) -> Dict[str, Any]:
    if stopped:
        note = stopped
    elif failed:
        note = "Some assets could not be reuploaded."
    else:
        note = "Everything was replaced."
    counts: Dict[str, int] = {}
    for reason in reasons:
        if reason:
            counts[reason] = counts.get(reason, 0) + 1
    if counts:
        top = sorted(counts.items(), key=lambda item: -item[1])[:3]
        note += "\nMain reasons: " + ", ".join(f"{reason} ({number})" for reason, number in top)
    if failed and not uploaded:
        color = 0xE26D6D
    elif failed or stopped:
        color = 0xE0A64A
    else:
        color = 0x46B27A
    return {
        "title": f"Reupload finished · {kind}" if kind else "Reupload finished",
        "description": note,
        "color": color,
        "fields": [
            {"name": "Succeeded", "value": str(uploaded), "inline": True},
            {"name": "Failed", "value": str(failed), "inline": True},
            {"name": "Took", "value": duration_text(seconds), "inline": True},
        ] + ([{"name": "Reused", "value": str(reused), "inline": True}] if reused else [])
        + ([{"name": "Already yours", "value": str(owned), "inline": True}] if owned else []),
    }


def test_embed() -> Dict[str, Any]:
    return {"title": "Webhook connected", "description": "Reupload reports will arrive here.", "color": 0x4F8CFF}


def post_webhook(url: str, embed: Dict[str, Any], attachment: Optional[bytes] = None) -> str:
    payload = {"username": "Asset Reuploader", "embeds": [embed]}
    try:
        for attempt in range(2):
            if attachment:
                response = requests.post(
                    url,
                    data={"payload_json": json.dumps(payload)},
                    files={"files[0]": ("errors.txt", attachment, "text/plain")},
                    timeout=30,
                )
            else:
                response = requests.post(url, json=payload, timeout=30)
            if response.status_code == 429 and attempt == 0:
                time.sleep(min(float(response.json().get("retry_after", 1)), 10))
                continue
            break
    except (requests.RequestException, ValueError) as e:
        return f"Could not reach Discord ({type(e).__name__})."
    if response.status_code in (200, 204):
        return ""
    if response.status_code in (401, 404):
        return "Discord says this webhook does not exist anymore."
    return f"Discord answered with status {response.status_code}."


def time_left(seconds: float) -> str:
    if seconds < 60:
        return f"about {max(1, round(seconds))} sec left"
    return f"about {round(seconds / 60)} min left"


class LogRelay:
    def __init__(self, sink):
        self.sink = sink
        self.local = threading.local()

    def write(self, text: str) -> int:
        pending = getattr(self.local, "pending", "") + text
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            if line.strip():
                self.sink(line)
        self.local.pending = pending
        return len(text)

    def flush(self):
        pass






CREDENTIALS_URL = "https://create.roblox.com/dashboard/credentials?activeTab=ApiKeysTab"

COOKIE_GUIDE: Dict[str, Any] = {
    "title": "Getting your cookie",
    "intro": (
        "The cookie lets this program act as your Roblox account when it uploads. "
        "It is saved on this computer only and is sent to Roblox and nowhere else."
    ),
    "link": ("Open roblox.com", "https://www.roblox.com/home"),
    "steps": [
        (
            "Open roblox.com and log in.",
            "Use the account that owns your game. For a group game, use an account that can manage the "
            "group's assets. A private (incognito) window works best, see the tips below.",
        ),
        (
            "Press F12 to open the developer tools.",
            "On some laptops you need Fn + F12. You can also press Ctrl + Shift + I, or right-click the "
            "page and choose Inspect.",
        ),
        (
            "Open the Application tab (Firefox: Storage).",
            "If you cannot see it, click the >> arrows at the top of the panel to show the hidden tabs.",
        ),
        ("Expand Cookies on the left and click https://www.roblox.com.", ""),
        (
            "Find the row named .ROBLOSECURITY.",
            "If the list is long, type ROBLOSECURITY into the filter box above the table.",
        ),
        (
            "Double-click its Value, press Ctrl + A, then Ctrl + C.",
            "The value is long and starts with _|WARNING:-DO-NOT-SHARE-THIS. Copy all of it, including "
            "that warning text.",
        ),
        ("Paste it into the cookie field in this program and press Continue.", ""),
    ],
    "tips": [
        "Do not press Log out in that browser after copying, because logging out makes the cookie stop "
        "working. Simply closing a private window is fine.",
        "Never send your cookie to anyone. Whoever has it can use your account. If you shared it by "
        "mistake, open Settings > Security on roblox.com and sign out of all other sessions.",
        "If the program says the cookie is invalid, it has expired or was cut short. Copy a fresh one.",
    ],
}

API_GUIDE: Dict[str, Any] = {
    "title": "Getting your API key",
    "intro": (
        "The API key lets this program upload assets through Roblox Open Cloud. "
        "You create it once on the Creator Dashboard."
    ),
    "link": ("Open the credentials page", CREDENTIALS_URL),
    "steps": [
        (
            "Open the credentials page and log in.",
            "Use the button below, or go to create.roblox.com/dashboard/credentials.",
        ),
        (
            "Pick who will own the key.",
            "Use the same account as your cookie. For a group game, switch to the group first with the "
            "account switcher at the top left of the dashboard and create the key there.",
        ),
        ("Click Create API Key and give it a name.", "Any name works, for example Reuploader."),
        (
            "Under Access Permissions, choose Assets.",
            "Click Select API System and pick Assets from the list.",
        ),
        (
            "Tick both Read and Write for Assets.",
            "Write is used for uploading and Read for checking the result of the upload.",
        ),
        (
            "Leave the IP list as it is and set the expiration.",
            "The default 0.0.0.0/0 allows every address. Choose No expiration or a far date so the key "
            "does not stop working later.",
        ),
        ("Click Save & Generate Key.", ""),
        (
            "Copy the key and paste it into the API key field in this program.",
            "Roblox shows the key only once. If you lose it, open the key and use Regenerate Key, or "
            "create a new one.",
        ),
    ],
    "tips": [
        "Errors with code 403 while reuploading usually mean the key is missing Assets Read and Write, "
        "or it belongs to a different user or group than the one you upload as.",
        "Treat the key like a password. Anyone who has it can upload assets as you.",
        "Roblox sometimes renames buttons on the dashboard, but the steps stay the same.",
    ],
}






APP_ROOT: Optional[tk.Tk] = None


def ease_out(t: float) -> float:
    return 1 - (1 - t) ** 3


def ease_in_out(t: float) -> float:
    return 2 * t * t if t < 0.5 else 1 - (-2 * t + 2) ** 2 / 2


def tween(widget, seconds: float, apply: Callable[[float], None], done: Optional[Callable[[], None]] = None, ease=ease_out):
    token = object()
    widget.tween_token = token
    started = time.time()

    def frame():
        if not widget.winfo_exists() or widget.tween_token is not token:
            return
        progress = min(1.0, (time.time() - started) / seconds)
        apply(ease(progress))
        if progress < 1.0:
            APP_ROOT.after(16, frame)
        elif done:
            done()

    frame()


def fade(widget, target: float):
    start = widget.level

    def apply(progress: float):
        widget.level = start + (target - start) * progress
        widget.render()

    tween(widget, 0.1, apply, ease=lambda t: t)












STEP_WEIGHTS = {"pull_source": 1.0, "install_packages": 4.0, "install_plugin": 0.3, "build_app": 4.0, "finish": 0.2}
STEP_GAP = 34
PAGE_SIZE = 5


class StepList(tk.Canvas):
    STRIKE = 0.3
    MOVE = 0.22
    FADE = 0.3

    def __init__(self, parent, labels: List[str]):
        super().__init__(parent, width=PROGRESS_WIDTH, height=PAGE_SIZE * STEP_GAP, bg=BG, highlightthickness=0)
        self.labels = labels
        self.target = 0
        self.shown = 0
        self.phase = "work"
        self.since = time.time()
        self.failed = False
        self.tick()

    def advance(self, index: int):
        self.target = max(self.target, index)

    def settled(self) -> bool:
        return self.shown >= len(self.labels)

    def enter(self, phase: str):
        self.phase, self.since = phase, time.time()

    def tick(self):
        spent = time.time() - self.since
        if self.phase == "work" and self.target > self.shown:
            self.enter("strike")
        elif self.phase == "strike" and spent >= self.STRIKE:
            self.shown += 1
            if self.settled():
                self.enter("work")
            elif self.shown % PAGE_SIZE == 0:
                self.enter("fade_out")
            else:
                self.enter("move")
        elif self.phase == "move" and spent >= self.MOVE:
            self.enter("work")
        elif self.phase == "fade_out" and spent >= self.FADE:
            self.enter("fade_in")
        elif self.phase == "fade_in" and spent >= self.FADE:
            self.enter("work")
        self.redraw()
        self.after(33, self.tick)

    def redraw(self):
        self.delete("all")
        spent = time.time() - self.since
        count = len(self.labels)
        current = min(self.shown, count - 1)
        page = current // PAGE_SIZE
        alpha = 1.0
        if self.phase == "fade_out":
            page -= 1
            alpha = 1 - spent / self.FADE
        elif self.phase == "fade_in":
            alpha = spent / self.FADE
        for number in range(page * PAGE_SIZE, min(count, (page + 1) * PAGE_SIZE)):
            y = (number % PAGE_SIZE) * STEP_GAP + STEP_GAP // 2
            done = number < self.shown
            active = number == self.shown
            color = MUTED if done else TEXT if active else mix(BG, MUTED, 0.6)
            item = self.create_text(
                0, y, text=self.labels[number], anchor="w", fill=mix(BG, color, alpha),
                font=(FONT, 11, "bold" if active else "normal"),
            )
            striking = active and self.phase == "strike"
            if done or striking:
                left, _, right, _ = self.bbox(item)
                amount = 1.0 if done else min(1.0, spent / self.STRIKE)
                self.create_line(left, y + 1, left + (right - left) * amount, y + 1, fill=mix(BG, GOOD, alpha), width=2)
            if done:
                x = PROGRESS_WIDTH - 12
                self.create_line(x - 7, y, x - 2, y + 5, x + 8, y - 6, fill=mix(BG, GOOD, alpha), width=3)
        if self.settled() or self.phase in ("fade_out", "fade_in"):
            return
        y = (current % PAGE_SIZE) * STEP_GAP + STEP_GAP // 2
        if self.phase == "move":
            t = min(1.0, spent / self.MOVE)
            y -= STEP_GAP * (1 - t * t * (3 - 2 * t))
        x = PROGRESS_WIDTH - 12
        if self.failed:
            self.create_oval(x - 9, y - 9, x + 9, y + 9, fill=WARN, outline=WARN)
            self.create_line(x, y - 5, x, y + 1, fill=BG, width=3)
            self.create_line(x, y + 4, x, y + 6, fill=BG, width=3)
        else:
            draw_spinner(self, x, y, BG)


class StepBar(tk.Canvas):
    HEIGHT = 6
    GAP = 6

    def __init__(self, parent, count: int):
        super().__init__(parent, width=PROGRESS_WIDTH, height=self.HEIGHT, bg=BG, highlightthickness=0)
        self.count = count
        self.targets = [0.0] * count
        self.shown = [0.0] * count
        self.color = ACCENT
        self.tick()

    def update_to(self, index: int, fraction: float):
        for number in range(self.count):
            wanted = 1.0 if number < index else fraction if number == index else 0.0
            self.targets[number] = max(self.targets[number], wanted)

    def complete(self):
        self.targets = [1.0] * self.count
        self.color = GOOD

    def fail(self):
        self.color = BAD

    def pill(self, left: float, right: float, color: str):
        width = right - left
        radius = min(self.HEIGHT / 2, width / 2)
        points = [left + radius, 0, right - radius, 0, right, 0, right, radius, right, self.HEIGHT - radius,
                  right, self.HEIGHT, right - radius, self.HEIGHT, left + radius, self.HEIGHT, left, self.HEIGHT,
                  left, self.HEIGHT - radius, left, radius, left, 0]
        self.create_polygon(points, smooth=True, fill=color, outline="")

    def tick(self):
        self.delete("all")
        width = (PROGRESS_WIDTH - self.GAP * (self.count - 1)) / self.count
        for number in range(self.count):
            self.shown[number] = max(self.shown[number], self.shown[number] + (self.targets[number] - self.shown[number]) * 0.25)
            if self.targets[number] - self.shown[number] < 0.002:
                self.shown[number] = self.targets[number]
            left = number * (width + self.GAP)
            self.pill(left, left + width, PANEL)
            if self.shown[number] * width >= 1:
                self.pill(left, left + max(self.shown[number] * width, 4), self.color)
        self.after(33, self.tick)


class InstallWindow:
    def __init__(self, root: tk.Tk, mode: str, steps: List[Step]):
        self.root = root
        self.mode = mode
        self.steps = steps
        self.events: "queue.Queue[Tuple[str, str]]" = queue.Queue()
        self.finished = False

        root.title("Updating Asset Reuploader" if mode == "update" else "Asset Reuploader Setup")
        root.configure(bg=BG)
        root.resizable(False, False)
        apply_icon(root)
        place_window(root, 520, 494)

        frame = tk.Frame(root, bg=BG)
        frame.pack(fill="both", expand=True, padx=32, pady=26)

        title = "Updating" if mode == "update" else "Setting up"
        self.heading = text_label(frame, title, 18, weight="bold")
        self.heading.pack(fill="x")

        self.weights = [STEP_WEIGHTS.get(action.__name__, 1.0) for _, action in steps]
        self.index = 0
        self.fraction = 0.0
        self.result: Optional[str] = None
        self.started = self.changed = time.time()
        self.list = StepList(frame, [label for label, _ in steps])
        self.list.pack(pady=(14, 0))
        self.bar = StepBar(frame, len(steps))
        self.bar.pack(pady=(12, 0))
        self.counter = text_label(frame, "", 9, MUTED)
        self.counter.pack(fill="x", pady=(10, 0))
        self.activity = text_label(frame, "", 9, TEXT, wraplength=PROGRESS_WIDTH)
        self.activity.pack(fill="x", pady=(8, 0))
        self.note = text_label(frame, "", 9, MUTED, wraplength=PROGRESS_WIDTH)
        self.note.pack(fill="x", pady=(10, 0))

        self.action = SetupButton(frame, "Working", self.on_action, width=200)
        self.action.update_state(enabled=False)
        self.action.pack(side="bottom", anchor="e")

        threading.Thread(target=self.work, daemon=True).start()
        self.poll()

    def work(self):
        journal = Journal(LOG_FILE)
        notes: List[str] = []
        journal.on_activity = lambda text: self.events.put(("activity", text))
        journal.on_fraction = lambda value: self.events.put(("fraction", str(value)))
        try:
            for index, (label, action) in enumerate(self.steps):
                self.events.put(("step", str(index)))
                result = action(journal)
                if result:
                    notes.append(result)
        except StepFailed as e:
            journal.write(f"failed: {e}\n")
            self.events.put(("failed", str(e)))
        except Exception as e:
            journal.write(traceback.format_exc())
            self.events.put(("failed", f"{type(e).__name__}: {e}"))
        else:
            self.events.put(("done", " ".join(notes)))

    def on_action(self):
        if not self.finished:
            return
        if self.action.text.startswith("Open"):
            launch_app()
        self.root.destroy()

    def poll(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "step":
                    self.index = int(value)
                    self.fraction = 0.0
                    self.changed = time.time()
                    self.list.advance(self.index)
                    self.activity.configure(text="")
                elif kind == "activity":
                    self.changed = time.time()
                    self.activity.configure(text=value)
                elif kind == "fraction":
                    self.fraction = max(self.fraction, min(1.0, float(value)))
                elif kind == "done":
                    self.result = value
                    self.list.advance(len(self.steps))
                else:
                    self.fail(value)
        except queue.Empty:
            pass
        if not self.finished:
            if self.result is not None and self.list.settled():
                self.complete(self.result)
            else:
                self.show_progress()
        self.root.after(100, self.poll)

    def show_progress(self):
        self.bar.update_to(self.index, self.fraction)
        done = sum(self.weights[:self.index]) + self.weights[self.index] * self.fraction
        value = done / sum(self.weights)
        minutes, seconds = divmod(int(time.time() - self.started), 60)
        self.counter.configure(
            text=f"Step {self.index + 1} of {len(self.steps)}  \u00b7  {int(value * 100)}%  \u00b7  {minutes}:{seconds:02d} elapsed"
        )
        if time.time() - self.changed > 10:
            self.note.configure(
                text="Still working. A slow connection can make this take several minutes, "
                "please keep this window open."
            )
        else:
            self.note.configure(text="")

    def complete(self, note: str):
        self.finished = True
        self.bar.complete()
        self.activity.configure(text="")
        self.heading.configure(text="All set", fg=GOOD)
        self.counter.configure(text="")
        hint = "If Roblox Studio is open, restart it to load the plugin."
        self.note.configure(text=f"{note} {hint}".strip())
        if self.mode == "update":
            launch_app()
            self.root.after(1500, self.root.destroy)
            self.action.update_state("Close", True)
        else:
            self.action.update_state("Open Asset Reuploader", True)

    def fail(self, message: str):
        self.finished = True
        self.list.failed = True
        self.bar.fail()
        self.activity.configure(text="")
        self.heading.configure(text="Update could not finish" if self.mode == "update" else "Setup could not finish", fg=BAD)
        self.counter.configure(text="")
        self.note.configure(text=f"{message}\nDetails: {LOG_FILE}", fg=BAD)
        self.action.update_state("Close", True)


def bring_to_front(root: tk.Tk):
    root.lift()
    root.attributes("-topmost", True)
    root.after(800, lambda: root.attributes("-topmost", False))
    root.focus_force()


def apply_saved_theme():
    load_custom_themes()
    parser = configparser.ConfigParser()
    name = "Dark"
    try:
        parser.read(user_path(CONFIG_FILE), encoding="utf-8")
        name = parser["DEFAULT"].get("theme", name)
    except (configparser.Error, KeyError, OSError):
        pass
    apply_colors(all_themes().get(name, THEMES["Dark"]))


def run_installer(mode: str):
    global APP_ROOT
    apply_saved_theme()
    root = tk.Tk()
    APP_ROOT = root
    InstallWindow(root, mode, plan(mode))
    if mode == "update":
        bring_to_front(root)
        root.update()
        with open(data_path(os.path.basename(READY_FILE)), "w", encoding="utf-8") as f:
            f.write("ready\n")
    root.mainloop()



try:
    from PySide6 import QtWidgets as W
    from PySide6.QtCore import (
        QAbstractAnimation, QEasingCurve, QEvent, QPointF, QRectF, Qt, QTimer, QVariantAnimation,
    )
    from PySide6.QtGui import (
        QColor, QFont, QFontMetrics, QIcon, QPainter, QPen,
    )
except ImportError:
    W = None

if W:
    BaseWidget, BaseFrame, BaseWindow, BaseDialog = W.QWidget, W.QFrame, W.QMainWindow, W.QDialog
else:
    BaseWidget = BaseFrame = BaseWindow = BaseDialog = object


def shade(value: str, alpha: float = 1.0) -> "QColor":
    result = QColor(value)
    result.setAlphaF(max(0.0, min(1.0, alpha)))
    return result


def face(size: float, bold: bool = False) -> "QFont":
    result = QFont(FONT)
    result.setPointSizeF(size)
    result.setBold(bold)
    return result


def animate(owner, seconds: float, apply: Callable[[float], None], done: Optional[Callable[[], None]] = None, curve=None):
    motion = QVariantAnimation(owner)
    motion.setDuration(int(seconds * 1000))
    motion.setStartValue(0.0)
    motion.setEndValue(1.0)
    motion.setEasingCurve(curve or QEasingCurve.Type.OutCubic)
    motion.valueChanged.connect(lambda value: apply(float(value)))
    if done:
        motion.finished.connect(done)
    motion.start(QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)
    return motion


def caption(text: str, size: float = 10, color: Optional[str] = None, bold: bool = False, wrap: int = 0, parent=None):
    label = W.QLabel(text, parent)
    label.setFont(face(size, bold))
    label.setStyleSheet(f"color: {color or TEXT}; background: transparent;")
    label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    if wrap:
        label.setWordWrap(True)
        label.setFixedWidth(wrap)
    return label


def recolor(label, color: str):
    label.setStyleSheet(f"color: {color}; background: transparent;")


class Link(W.QLabel if W else object):
    def __init__(self, text: str, command: Callable[[], None], size: float = 9, color: Optional[str] = None):
        super().__init__(text)
        self.command = command
        self.setFont(face(size))
        self.setStyleSheet(f"color: {color or ACCENT}; background: transparent;")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event):
        if self.rect().contains(event.position().toPoint()):
            self.command()


class Hoverable(BaseWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.level = 0.0
        self.fader = None

    def fade(self, target: float):
        if self.fader:
            self.fader.stop()
        start = self.level

        def step(progress: float):
            self.level = start + (target - start) * progress
            self.update()

        self.fader = animate(self, 0.1, step, curve=QEasingCurve.Type.Linear)

    def enterEvent(self, event):
        self.fade(1.0)

    def leaveEvent(self, event):
        self.fade(0.0)


class Button(Hoverable):
    def __init__(self, parent, text: str, command, primary: bool = True, width: int = 120, height: int = 38, bordered: bool = False):
        super().__init__(parent)
        self.text = text
        self.command = command
        self.primary = primary
        self.bordered = bordered
        self.enabled = True
        self.setFixedSize(width, height)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)

    def set_state(self, text: Optional[str] = None, enabled: Optional[bool] = None):
        if text is not None:
            self.text = text
        if enabled is not None:
            self.enabled = enabled
            self.setCursor(Qt.CursorShape.PointingHandCursor if enabled else Qt.CursorShape.ArrowCursor)
        self.update()

    def mouseReleaseEvent(self, event):
        if self.enabled and self.rect().contains(event.position().toPoint()):
            self.command()

    def keyPressEvent(self, event):
        if self.enabled and event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.command()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        if not self.enabled:
            fill, ink = LINE, MUTED
        elif self.primary:
            fill, ink = mix(ACCENT, ACCENT_HOVER, self.level), readable_on(ACCENT)
        elif self.bordered:
            fill, ink = mix(BG, LINE, self.level), TEXT
        else:
            fill, ink = mix(PANEL, LINE, self.level), TEXT
        edge = LINE if self.bordered and self.enabled else fill
        if self.hasFocus() and self.enabled:
            edge = ACCENT if not self.primary else TEXT
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        radius = 5 if self.bordered else 8
        painter.setPen(QPen(shade(edge), 1))
        painter.setBrush(shade(fill))
        painter.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), radius, radius)
        painter.setPen(shade(ink))
        painter.setFont(face(10))
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.text)


class GearButton(Hoverable):
    def __init__(self, parent, command):
        super().__init__(parent)
        self.command = command
        self.setFixedSize(32, 32)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Settings")

    def mouseReleaseEvent(self, event):
        if self.rect().contains(event.position().toPoint()):
            self.command()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(shade(LINE), 1))
        painter.setBrush(shade(mix(PANEL, LINE, self.level)))
        painter.drawRoundedRect(QRectF(0.5, 0.5, 31, 31), 6, 6)
        ink = shade(mix(MUTED, TEXT, self.level))
        pen = QPen(ink, 3)
        pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        painter.setPen(pen)
        for tooth in range(8):
            angle = math.radians(tooth * 45)
            painter.drawLine(
                QPointF(16 + math.cos(angle) * 7.5, 16 + math.sin(angle) * 7.5),
                QPointF(16 + math.cos(angle) * 11, 16 + math.sin(angle) * 11),
            )
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QRectF(10.5, 10.5, 11, 11))


class Toggle(BaseWidget):
    def __init__(self, parent, value: bool, command: Optional[Callable[[bool], None]] = None):
        super().__init__(parent)
        self.value = value
        self.command = command
        self.position = 1.0 if value else 0.0
        self.setFixedSize(38, 20)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)

    def flip(self):
        self.value = not self.value
        start, end = self.position, 1.0 if self.value else 0.0

        def move(progress: float):
            self.position = start + (end - start) * progress
            self.update()

        animate(self, 0.12, move)
        if self.command:
            self.command(self.value)

    def mouseReleaseEvent(self, event):
        if self.rect().contains(event.position().toPoint()):
            self.flip()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return):
            self.flip()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = mix(LINE, ACCENT, self.position)
        edge = TEXT if self.hasFocus() else track
        painter.setPen(QPen(shade(edge), 1))
        painter.setBrush(shade(track))
        painter.drawRoundedRect(QRectF(0.5, 0.5, 37, 19), 9.5, 9.5)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(shade("#ffffff"))
        x = 10 + 18 * self.position
        painter.drawEllipse(QRectF(x - 7, 3, 14, 14))


class Check(BaseWidget):
    def __init__(self, parent, text: str, value: bool, command: Optional[Callable[[bool], None]] = None):
        super().__init__(parent)
        self.text = text
        self.value = value
        self.command = command
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setFixedHeight(24)
        self.setMinimumWidth(QFontMetrics(face(10, True)).horizontalAdvance(text) + 30)

    def sizeHint(self):
        return self.minimumSize()

    def flip(self):
        self.value = not self.value
        self.update()
        if self.command:
            self.command(self.value)

    def mouseReleaseEvent(self, event):
        if self.rect().contains(event.position().toPoint()):
            self.flip()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return):
            self.flip()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = QRectF(1.5, 4.5, 15, 15)
        painter.setPen(QPen(shade(ACCENT if self.value or self.hasFocus() else LINE), 1))
        painter.setBrush(shade(ACCENT if self.value else PANEL))
        painter.drawRoundedRect(box, 3, 3)
        if self.value:
            pen = QPen(shade(readable_on(ACCENT)), 2)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawPolyline([QPointF(5, 12), QPointF(8, 15), QPointF(13.5, 8.5)])
        painter.setPen(shade(TEXT))
        painter.setFont(face(10, True))
        painter.drawText(QRectF(26, 0, self.width() - 26, self.height()), Qt.AlignmentFlag.AlignVCenter, self.text)


class Segmented(BaseWidget):
    HEIGHT = 26

    def __init__(self, parent, options: List[Tuple[str, str]], value: str, command: Callable[[str], None]):
        super().__init__(parent)
        metrics = QFontMetrics(face(9))
        widths = [metrics.horizontalAdvance(label) + 28 for _, label in options]
        self.options = options
        self.command = command
        self.edges = [sum(widths[:i]) for i in range(len(widths) + 1)]
        self.selected = next((i for i, (key, _) in enumerate(options) if key == value), 0)
        self.left, self.right = float(self.edges[self.selected]), float(self.edges[self.selected + 1])
        self.setFixedSize(self.edges[-1] + 1, self.HEIGHT + 1)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event):
        x = event.position().x()
        for index in range(len(self.options)):
            if self.edges[index] <= x < self.edges[index + 1] and index != self.selected:
                self.choose(index)

    def choose(self, index: int):
        self.selected = index
        start = (self.left, self.right)
        end = (float(self.edges[index]), float(self.edges[index + 1]))

        def move(progress: float):
            self.left = start[0] + (end[0] - start[0]) * progress
            self.right = start[1] + (end[1] - start[1]) * progress
            self.update()

        animate(self, 0.14, move, curve=QEasingCurve.Type.InOutCubic)
        self.command(self.options[index][0])

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(QPen(shade(LINE), 1))
        painter.setBrush(shade(BG))
        painter.drawRect(QRectF(0.5, 0.5, self.edges[-1], self.HEIGHT))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(shade(ACCENT))
        painter.drawRect(QRectF(self.left + 0.5, 0.5, self.right - self.left, self.HEIGHT))
        painter.setFont(face(9))
        for index, (_, label) in enumerate(self.options):
            middle = (self.edges[index] + self.edges[index + 1]) / 2
            covered = self.left < middle < self.right
            painter.setPen(shade(readable_on(ACCENT) if covered else MUTED))
            painter.drawText(
                QRectF(self.edges[index], 0, self.edges[index + 1] - self.edges[index], self.HEIGHT + 1),
                Qt.AlignmentFlag.AlignCenter, label,
            )


class Entry(BaseFrame):
    def __init__(self, parent, text: str = "", width: int = 0, small: bool = False, secret: bool = False, reveal: bool = False):
        super().__init__(parent)
        self.small = small
        self.focused = False
        self.reveal = reveal
        self.hidden = secret
        self.fill = BG if small else PANEL
        layout = W.QHBoxLayout(self)
        layout.setContentsMargins(6 if small else 12, 0, 6 if small else 12, 0)
        layout.setSpacing(6)
        self.edit = W.QLineEdit(text)
        self.edit.setFont(face(9 if small else 10))
        self.edit.setFrame(False)
        self.edit.setStyleSheet(
            f"QLineEdit {{ background: transparent; color: {TEXT}; border: none;"
            f" selection-background-color: {ACCENT}; selection-color: {readable_on(ACCENT)}; }}"
        )
        if secret:
            self.edit.setEchoMode(W.QLineEdit.EchoMode.Password)
        self.edit.installEventFilter(self)
        self.on_focus: Optional[Callable[[bool], None]] = None
        layout.addWidget(self.edit)
        self.toggle = None
        if reveal:
            self.toggle = Link("Show", self.flip, 9, MUTED)
            layout.addWidget(self.toggle)
        self.setFixedHeight(26 if small else 42)
        if width:
            self.setFixedWidth(width)
        self.setFocusProxy(self.edit)

    def flip(self):
        self.hidden = not self.hidden
        mode = W.QLineEdit.EchoMode.Password if self.hidden else W.QLineEdit.EchoMode.Normal
        self.edit.setEchoMode(mode)
        self.toggle.setText("Show" if self.hidden else "Hide")

    def eventFilter(self, source, event):
        if source is self.edit and event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            self.focused = event.type() == QEvent.Type.FocusIn
            self.update()
            if self.on_focus:
                self.on_focus(self.focused)
        return False

    def text(self) -> str:
        return self.edit.text()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(QPen(shade(ACCENT if self.focused else LINE), 1))
        painter.setBrush(shade(self.fill))
        painter.drawRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1))


class Stepper(BaseWidget):
    def __init__(self, parent, count: int):
        super().__init__(parent)
        self.count = count
        self.index = 0
        self.setFixedSize(CONTENT_WIDTH, 4)

    def set(self, index: int):
        self.index = index
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(Qt.PenStyle.NoPen)
        gap = 6
        span = (CONTENT_WIDTH - gap * (self.count - 1)) / self.count
        for i in range(self.count):
            painter.setBrush(shade(ACCENT if i <= self.index else LINE))
            painter.drawRect(QRectF(i * (span + gap), 0, span, 4))


class Choice(BaseFrame):
    def __init__(self, parent, value: str, title: str, detail: str, current: str, select: Callable[[str], None]):
        super().__init__(parent)
        self.value = value
        self.select = select
        self.selected = current == value
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(17, 13, 17, 13)
        layout.setSpacing(2)
        layout.addWidget(caption(title, 10, bold=True))
        layout.addWidget(caption(detail, 9, MUTED, wrap=CONTENT_WIDTH - 36))

    def mouseReleaseEvent(self, event):
        if self.rect().contains(event.position().toPoint()):
            self.select(self.value)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(QPen(shade(ACCENT if self.selected else LINE), 1))
        painter.setBrush(shade(PANEL))
        painter.drawRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1))


ROW_HEIGHT = 33

def paint_spinner(painter, x: float, y: float, back: str, alpha: float = 1.0, color: Optional[str] = None):
    box = QRectF(x - 8, y - 8, 16, 16)
    pen = QPen(shade(mix(back, LINE, alpha)), 3)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawEllipse(box)
    pen = QPen(shade(mix(back, color or ACCENT, alpha)), 3)
    pen.setCapStyle(Qt.PenCapStyle.FlatCap)
    painter.setPen(pen)
    painter.drawArc(box, int((90 - (time.time() * 360) % 360) * 16), -100 * 16)


class AssetModel:
    def __init__(self):
        self.rows: List[Dict[str, Any]] = []
        self.index: Dict[int, int] = {}
        self.offset = 0.0
        self.scroll = 0
        self.limited_until = 0.0
        self.dirty = True

    def clear(self):
        self.rows, self.index = [], {}
        self.offset, self.scroll, self.dirty = 0.0, 0, True

    def start(self, asset_id: int):
        self.index[asset_id] = len(self.rows)
        self.rows.append({"id": asset_id, "status": "busy", "path": "", "born": time.time()})
        self.dirty = True

    def finish(self, asset_id: int, ok: bool, path: str):
        if asset_id in self.index:
            self.rows[self.index[asset_id]].update(status="ok" if ok else "failed", path=path)
            self.dirty = True


class AssetList(BaseWidget):
    def __init__(self, parent, model: AssetModel):
        super().__init__(parent)
        self.model = model
        self.setMouseTracking(True)
        self.setMinimumHeight(100)
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.tick)
        self.clock.start(16)

    def lowest_offset(self) -> float:
        return max(0, len(self.model.rows) * ROW_HEIGHT + 8 - self.height())

    def wheelEvent(self, event):
        direction = 1 if event.angleDelta().y() < 0 else -1
        model = self.model
        limit = int(self.lowest_offset() // ROW_HEIGHT) + 1
        model.scroll = max(0, min(limit, model.scroll - direction))
        model.dirty = True

    def row_at(self, y: float) -> Optional[Dict[str, Any]]:
        number = int((y - 4 + self.model.offset) // ROW_HEIGHT)
        return self.model.rows[number] if 0 <= number < len(self.model.rows) else None

    def mouseReleaseEvent(self, event):
        row = self.row_at(event.position().y())
        if row and row["status"] == "failed":
            open_file(row["path"])

    def mouseMoveEvent(self, event):
        row = self.row_at(event.position().y())
        hand = row is not None and row["status"] == "failed"
        self.setCursor(Qt.CursorShape.PointingHandCursor if hand else Qt.CursorShape.ArrowCursor)

    def tick(self):
        model = self.model
        target = max(0, self.lowest_offset() - model.scroll * ROW_HEIGHT)
        moving = abs(target - model.offset) > 0.5
        model.offset = model.offset + (target - model.offset) * 0.3 if moving else target
        now = time.time()
        animating = any(r["status"] == "busy" or now - r["born"] < 0.35 for r in model.rows[-60:])
        if model.dirty or moving or animating:
            self.update()
            model.dirty = False

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), shade(PANEL))
        painter.setPen(QPen(shade(LINE), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1))
        painter.setClipRect(1, 1, self.width() - 2, self.height() - 2)
        model = self.model
        width, height = self.width(), self.height()
        now = time.time()
        first = max(0, int(model.offset // ROW_HEIGHT) - 1)
        painter.setFont(face(11))
        for number in range(first, min(len(model.rows), first + height // ROW_HEIGHT + 3)):
            row = model.rows[number]
            born = min(1.0, (now - row["born"]) / 0.3)
            eased = 1 - (1 - born) ** 3
            y = 4 + number * ROW_HEIGHT + ROW_HEIGHT / 2 - model.offset + 24 * (1 - eased)
            top_fade = (y + 2) / 20 if model.offset > 1 else 1
            alpha = min(eased, top_fade, (height + 8 - y) / 18)
            if alpha <= 0:
                continue
            asset_id, status = row["id"], row["status"]
            text, color = {
                "busy": (f"Fetching {asset_id}...", TEXT),
                "ok": (f"Fetched {asset_id}", GOOD),
                "failed": (f"Couldn't fetch {asset_id}", WARN),
            }[status]
            painter.setPen(shade(mix(PANEL, color, alpha)))
            painter.drawText(QRectF(20, y - 12, width - 70, 24), Qt.AlignmentFlag.AlignVCenter, text)
            x = width - 26
            if status == "busy":
                paint_spinner(painter, x, y, PANEL, alpha, WARN if now < model.limited_until else ACCENT)
                continue
            fill = shade(mix(PANEL, color, alpha))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawEllipse(QRectF(x - 9, y - 9, 18, 18))
            pen = QPen(shade(mix(PANEL, BG, alpha)), 2)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if status == "ok":
                painter.setPen(pen)
                painter.drawPolyline([QPointF(x - 5, y), QPointF(x - 1, y + 4), QPointF(x + 5, y - 4)])
            else:
                pen.setWidth(3)
                painter.setPen(pen)
                painter.drawLine(QPointF(x, y - 5), QPointF(x, y + 1))
                painter.drawPoint(QPointF(x, y + 5))


def left_text(seconds: float) -> str:
    if seconds >= 90:
        return f"~{round(seconds / 60)} min left"
    return f"~{max(1, round(seconds))} s left"


class MiniWidget(BaseWidget):
    DEFAULT = (260, 76)
    SMALLEST = (210, 64)
    LARGEST = (560, 160)

    def __init__(self, app: "SetupWindow"):
        flags = Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint
        super().__init__(None, flags)
        self.app = app
        self.setWindowTitle("Asset Reuploader")
        self.setMinimumSize(*self.SMALLEST)
        self.setMaximumSize(*self.LARGEST)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.summary = ""
        self.hold_until = 0.0
        self.dismissed = False
        self.shown = False
        self.settle = QTimer(self)
        self.settle.setSingleShot(True)
        self.settle.timeout.connect(self.remember)
        self.apply_box()

    def apply_box(self):
        match = re.fullmatch(r"(\d+)x(\d+)([+-]\d+)([+-]\d+)", config_data.get("widget_box", ""))
        screen = W.QApplication.primaryScreen().availableGeometry()
        w, h = self.DEFAULT
        x, y = screen.right() - w - 24, screen.bottom() - h - 24
        if match:
            width = min(max(int(match[1]), self.SMALLEST[0]), self.LARGEST[0])
            height = min(max(int(match[2]), self.SMALLEST[1]), self.LARGEST[1])
            left, top = int(match[3]), int(match[4])
            if screen.left() <= left <= screen.right() - 80 and screen.top() <= top <= screen.bottom() - 80:
                w, h, x, y = width, height, left, top
        self.setGeometry(x, y, w, h)

    def moveEvent(self, event):
        if self.shown:
            self.settle.start(400)

    def resizeEvent(self, event):
        if self.shown:
            self.settle.start(400)

    def remember(self):
        geometry = self.geometry()
        config_data["widget_box"] = f"{geometry.width()}x{geometry.height()}{geometry.x():+d}{geometry.y():+d}"
        save_config()

    def mouseReleaseEvent(self, event):
        self.app.restore()

    def closeEvent(self, event):
        event.ignore()
        self.dismissed = True
        self.hide()
        self.shown = False

    def begin(self):
        self.summary = ""
        self.hold_until = 0.0
        self.dismissed = False

    def finish(self, text: str):
        self.summary = text
        self.hold_until = time.time() + 8

    def app_focused(self) -> bool:
        active = W.QApplication.activeWindow()
        return active is not None and active is not self

    def sync(self):
        active = self.app.batch_running or time.time() < self.hold_until
        want = config_data.get("widget", "1") == "1" and active and not self.dismissed and not self.app_focused()
        if want and not self.shown:
            self.show()
            self.shown = True
        elif not want and self.shown:
            self.hide()
            self.shown = False
        if self.shown:
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), shade(BG))
        w, h = self.width(), self.height()
        app = self.app
        total = max(app.total, 1)
        fraction = min(1.0, app.done / total)
        top = max(8, (h - 54) / 2)
        painter.setPen(shade(TEXT))
        painter.setFont(face(10, True))
        painter.drawText(QRectF(12, top, w - 100, 20), Qt.AlignmentFlag.AlignVCenter, state.asset_type or "Reupload")
        painter.setPen(shade(MUTED))
        painter.setFont(face(9))
        painter.drawText(QRectF(w - 112, top, 100, 20), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, f"{app.done} / {app.total}")
        bar = top + 26
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(shade(LINE))
        painter.drawRect(QRectF(12, bar, w - 24, 4))
        if fraction > 0:
            painter.setBrush(shade(ACCENT))
            painter.drawRect(QRectF(12, bar, (w - 24) * fraction, 4))
        if self.summary:
            line = self.summary
        else:
            elapsed = time.time() - app.batch_started
            eta = left_text(elapsed / app.done * (app.total - app.done)) if app.done and elapsed > 3 else "starting"
            line = f"{int(fraction * 100)}%  \u00b7  {eta}"
            if app.failed:
                line += f"  \u00b7  {app.failed} failed"
        painter.setPen(shade(MUTED))
        painter.drawText(QRectF(12, bar + 8, w - 24, 20), Qt.AlignmentFlag.AlignVCenter, line)

SECTIONS = ["Account", "Upload", "Connection", "Appearance", "General"]
ERROR_RED = "#c42b1c"


def solid(widget, color: str):
    widget.setAutoFillBackground(True)
    palette = widget.palette()
    palette.setColor(widget.backgroundRole(), shade(color))
    widget.setPalette(palette)


def column(parent, margins=(0, 0, 0, 0), spacing: int = 0):
    layout = W.QVBoxLayout(parent)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return layout


def line(parent=None, vertical: bool = False):
    rule = BaseWidget(parent)
    solid(rule, LINE)
    if vertical:
        rule.setFixedWidth(1)
    else:
        rule.setFixedHeight(1)
    return rule


class Tab(BaseWidget):
    def __init__(self, parent, name: str, command: Callable[[str], None]):
        super().__init__(parent)
        self.name = name
        self.command = command
        self.on = False
        self.setFixedHeight(34)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event):
        if self.rect().contains(event.position().toPoint()):
            self.command(self.name)

    def paintEvent(self, event):
        painter = QPainter(self)
        fill = mix(PANEL, ACCENT, 0.14) if self.on else PANEL
        painter.fillRect(self.rect(), shade(fill))
        if self.on:
            painter.fillRect(0, 0, 2, self.height(), shade(ACCENT))
        painter.setPen(shade(TEXT if self.on else MUTED))
        painter.setFont(face(10))
        painter.drawText(QRectF(16, 0, self.width() - 16, self.height()), Qt.AlignmentFlag.AlignVCenter, self.name)


class Row(BaseFrame):
    def __init__(self, parent):
        super().__init__(parent)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), shade(PANEL))
        painter.fillRect(0, self.height() - 1, self.width(), 1, shade(LINE))


class ThemePicker(BaseWidget):
    ROW = 26

    def __init__(self, parent, current: str, choose: Callable[[str], None]):
        super().__init__(parent)
        self.current = current
        self.choose = choose
        self.names = list(all_themes())
        self.total = len(self.names) * self.ROW + 2 + 16
        self.is_open = False
        self.hot: Optional[str] = None
        self.setMouseTracking(True)
        self.setFixedHeight(0)

    def toggle(self):
        self.is_open = not self.is_open
        start = float(self.height())
        end = float(self.total if self.is_open else 0)
        animate(self, 0.16, lambda p: self.setFixedHeight(int(start + (end - start) * p)), curve=QEasingCurve.Type.InOutCubic)

    def name_at(self, y: float) -> Optional[str]:
        number = int((y - 9) // self.ROW)
        return self.names[number] if 0 <= number < len(self.names) else None

    def mouseMoveEvent(self, event):
        hovered = self.name_at(event.position().y())
        if hovered != self.hot:
            self.hot = hovered
            self.setCursor(Qt.CursorShape.PointingHandCursor if hovered else Qt.CursorShape.ArrowCursor)
            self.update()

    def leaveEvent(self, event):
        self.hot = None
        self.update()

    def mouseReleaseEvent(self, event):
        name = self.name_at(event.position().y())
        if name:
            self.choose(name)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), shade(PANEL))
        colors = all_themes().get(self.hot) if self.hot else (BG, PANEL, LINE, TEXT, MUTED, ACCENT)
        back, _, edge, text, _, accent = colors
        count = len(self.names)
        painter.fillRect(10, 8, self.width() - 20, count * self.ROW + 2, shade(edge))
        painter.fillRect(11, 9, self.width() - 22, count * self.ROW, shade(back))
        painter.setFont(face(10))
        for number, name in enumerate(self.names):
            top = 9 + number * self.ROW
            hot = name == self.hot
            if hot:
                painter.fillRect(11, top, self.width() - 22, self.ROW, shade(accent))
            painter.setPen(shade(readable_on(accent) if hot else text))
            painter.drawText(QRectF(19, top, self.width() - 60, self.ROW), Qt.AlignmentFlag.AlignVCenter, name)
            if name == self.current:
                painter.drawText(
                    QRectF(11, top, self.width() - 30, self.ROW),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, "\u2713",
                )


class SettingsPage(BaseWidget):
    SIDE = 140

    def __init__(self, parent, app: "SetupWindow"):
        super().__init__(parent)
        self.app = app
        self.sections: Dict[str, Any] = {}
        self.notes: Dict[str, Any] = {}
        self.active = -1
        solid(self, BG)

        root = column(self)
        bar = BaseWidget(self)
        bar.setFixedHeight(44)
        bar_layout = W.QHBoxLayout(bar)
        bar_layout.setContentsMargins(16, 0, 16, 0)
        bar_layout.setSpacing(12)
        bar_layout.addWidget(Link("\u2039 Back", app.close_settings, 10))
        bar_layout.addWidget(caption("Settings", 11, bold=True))
        bar_layout.addStretch()
        root.addWidget(bar)
        root.addWidget(line(self))

        body = BaseWidget(self)
        body_layout = W.QHBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)
        side = BaseWidget(body)
        side.setFixedWidth(self.SIDE)
        solid(side, PANEL)
        side_layout = column(side, (0, 10, 0, 0))
        self.tabs = [Tab(side, name, self.go) for name in SECTIONS]
        for tab in self.tabs:
            side_layout.addWidget(tab)
        side_layout.addStretch()
        body_layout.addWidget(side)
        body_layout.addWidget(line(body, vertical=True))

        self.scroller = W.QScrollArea(body)
        self.scroller.setWidgetResizable(True)
        self.scroller.setFrameShape(BaseFrame.Shape.NoFrame)
        self.scroller.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroller.verticalScrollBar().setSingleStep(19)
        self.scroller.setStyleSheet(
            f"QScrollArea {{ background: {BG}; border: none; }}"
            f"QScrollBar:vertical {{ background: {BG}; width: 8px; margin: 0; }}"
            f"QScrollBar::handle:vertical {{ background: {HANDLE}; border-radius: 3px; min-height: 30px; margin: 0 1px; }}"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }"
            "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }"
        )
        self.inner = BaseWidget()
        solid(self.inner, BG)
        self.stack = column(self.inner, (16, 0, 16, 0))
        self.scroller.setWidget(self.inner)
        body_layout.addWidget(self.scroller, 1)
        root.addWidget(body, 1)

        root.addWidget(line(self))
        foot = BaseWidget(self)
        foot.setFixedHeight(30)
        foot_layout = W.QHBoxLayout(foot)
        foot_layout.setContentsMargins(0, 0, 0, 0)
        credit = caption(f"Asset Reuploader {cached_version()}  \u00b7  Roblox Plugin by kartfr  \u00b7  Executable by fuazki", 8, MUTED)
        credit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        foot_layout.addWidget(credit)
        root.addWidget(foot)

        self.build_account()
        self.build_upload()
        self.build_connection()
        self.build_appearance()
        self.build_general()
        self.spacer = BaseWidget(self.inner)
        self.stack.addWidget(self.spacer)
        self.scroller.verticalScrollBar().valueChanged.connect(lambda value: self.spy())
        self.highlight(0)

    def showEvent(self, event):
        QTimer.singleShot(0, self.fit)

    def resizeEvent(self, event):
        self.fit()

    def fit(self):
        last = self.sections["General"]
        room = self.scroller.viewport().height() - last.height() - 24
        self.spacer.setFixedHeight(max(1, room))

    def target_of(self, name: str) -> int:
        bar = self.scroller.verticalScrollBar()
        return min(bar.maximum(), max(0, self.sections[name].y() - 6))

    def jump(self, name: str):
        self.fit()
        self.inner.adjustSize()
        self.scroller.verticalScrollBar().setValue(self.target_of(name))

    def go(self, name: str):
        bar = self.scroller.verticalScrollBar()
        start, end = bar.value(), self.target_of(name)
        animate(self, 0.28, lambda p: bar.setValue(int(start + (end - start) * p)), curve=QEasingCurve.Type.InOutCubic)

    def spy(self):
        bar = self.scroller.verticalScrollBar()
        here = bar.value()
        index = 0
        for number, name in enumerate(SECTIONS):
            if self.sections[name].y() <= here + 40:
                index = number
        if bar.maximum() > 0 and here >= bar.maximum() - 2:
            index = len(SECTIONS) - 1
        self.highlight(index)

    def highlight(self, index: int):
        if index == self.active:
            return
        self.active = index
        for number, tab in enumerate(self.tabs):
            tab.on = number == index
            tab.update()

    def section(self, name: str):
        frame = BaseWidget(self.inner)
        layout = column(frame, (0, 0, 0, 0), 5)
        layout.addWidget(caption(name.upper(), 8, MUTED))
        self.stack.addSpacing(16)
        self.stack.addWidget(frame)
        self.sections[name] = frame
        return layout

    def subheading(self, layout, name: str):
        layout.addSpacing(16)
        layout.addWidget(caption(name, 8, MUTED))
        layout.addSpacing(5)

    def row(self, layout, title: str, hint: str = ""):
        box = Row(self.inner)
        outer = W.QHBoxLayout(box)
        outer.setContentsMargins(12, 9, 12, 10)
        left = column(None)
        for text, size, color in ((title, 10, None), (hint, 8, MUTED)):
            if text:
                label = caption(text, size, color)
                label.setWordWrap(True)
                label.setMinimumWidth(0)
                label.setSizePolicy(W.QSizePolicy.Policy.Ignored, W.QSizePolicy.Policy.Minimum)
                left.addWidget(label)
        outer.addLayout(left, 1)
        right = W.QHBoxLayout()
        right.setSpacing(6)
        outer.addLayout(right)
        layout.addWidget(box)
        return right

    def note(self, layout, key: str):
        label = caption("", 8, MUTED)
        label.setWordWrap(True)
        label.setMinimumWidth(0)
        label.setSizePolicy(W.QSizePolicy.Policy.Ignored, W.QSizePolicy.Policy.Minimum)
        label.hide()
        layout.addSpacing(4)
        layout.addWidget(label)
        self.notes[key] = label

    def say(self, key: str, text: str, color: Optional[str] = None):
        label = self.notes.get(key)
        if label:
            label.setText(text)
            recolor(label, color or MUTED)
            label.setVisible(bool(text))
            QTimer.singleShot(0, self.fit)

    def small_button(self, text: str, command, width: int):
        return Button(self.inner, text, command, primary=False, bordered=True, width=width, height=26)

    def build_account(self):
        box = self.section("Account")
        hint = "Saved with Windows DPAPI" if self.app.remember_value else "Asked again every time you open the app"
        for kind, title in (("cookie", "Cookie"), ("key", "API key")):
            right = self.row(box, title, hint)
            right.addWidget(self.small_button("Change", lambda k=kind: self.app.change_credential(k), 76))
        right = self.row(box, "Remember my information")
        right.addWidget(Toggle(self.inner, self.app.remember_value, self.app.remember_changed))

    def build_upload(self):
        box = self.section("Upload")
        right = self.row(box, "Search mode")
        modes = [("normal", "Normal"), ("smart", "Smart"), ("popular", "Popular")]
        right.addWidget(Segmented(self.inner, modes, self.app.mode_value, self.app.mode_changed))
        right = self.row(box, "Fast mode", f"{FAST_WORKERS} assets at a time")
        right.addWidget(Toggle(self.inner, self.app.fast_value, self.app.fast_changed))
        right = self.row(box, "Skip assets you already own", "Assets owned by the account or group you upload to stay as they are")
        right.addWidget(Toggle(self.inner, config_data.get("skip_own", "1") == "1", self.skip_own_changed))
        right = self.row(box, "Reuse earlier uploads", "The same file is not uploaded twice, the earlier ID is used")
        right.addWidget(Toggle(self.inner, config_data.get("cache", "1") == "1", self.cache_changed))
        right = self.row(box, "Upload memory")
        right.addWidget(self.small_button("Clear", self.clear_cache, 64))
        self.note(box, "cache")
        self.say("cache", cache_summary())

    def skip_own_changed(self, value: bool):
        config_data["skip_own"] = "1" if value else "0"
        save_config()

    def cache_changed(self, value: bool):
        config_data["cache"] = "1" if value else "0"
        save_config()

    def clear_cache(self):
        upload_cache.clear()
        self.say("cache", "Upload memory cleared.", GOOD)

    def build_connection(self):
        box = self.section("Connection")
        right = self.row(box, "Port", "Must match the port in the plugin")
        self.port_entry = Entry(self.inner, str(self.app.port), width=76, small=True)
        self.port_entry.edit.editingFinished.connect(self.commit_port)
        right.addWidget(self.port_entry)
        self.note(box, "port")

    def commit_port(self):
        text = self.port_entry.text().strip()
        if text == str(self.app.port):
            return
        if not text.isdigit() or not 1024 <= int(text) <= 49151:
            self.port_entry.edit.setText(str(self.app.port))
            self.say("port", "Use a port between 1024 and 49151.", BAD)
            return
        problem = self.app.change_port(int(text))
        if problem:
            self.port_entry.edit.setText(str(self.app.port))
            self.say("port", problem, BAD)
        else:
            self.say("port", "Saved. Use the same port in the plugin.", GOOD)

    def build_appearance(self):
        box = self.section("Appearance")
        current = config_data.get("theme", "Dark")
        right = self.row(box, "Theme")
        self.picker = ThemePicker(self.inner, current, self.app.set_theme)
        right.addWidget(self.small_button(f"{current} \u25be", self.picker.toggle, 116))
        box.addWidget(self.picker)
        right = self.row(box, "Import theme file")
        right.addWidget(self.small_button("Choose file", self.import_theme, 96))
        self.note(box, "theme")

    def import_theme(self):
        path, _ = W.QFileDialog.getOpenFileName(
            self.app, "Import theme file", "", "Theme file (*.json);;All files (*)"
        )
        if not path:
            return
        try:
            name, colors = theme_from_file(path)
        except (OSError, ValueError, AttributeError) as e:
            self.say("theme", f"That file could not be used. {e}", BAD)
            return
        if name in THEMES:
            name += " (imported)"
        custom_themes[name] = colors
        save_custom_themes()
        self.app.set_theme(name)

    def build_general(self):
        box = self.section("General")
        right = self.row(box, "Notify me with")
        choices = [("windows", "Windows notification"), ("webhook", "Webhook")]
        right.addWidget(Segmented(self.inner, choices, config_data.get("notify", "windows"), self.notify_changed))
        self.alerts = BaseWidget(self.inner)
        self.alerts_layout = column(self.alerts)
        box.addWidget(self.alerts)
        self.fill_alerts()
        right = self.row(box, "Keep running in the tray", "Closing the window leaves it in the system tray")
        right.addWidget(Toggle(self.inner, config_data.get("tray", "1") == "1", self.tray_changed))
        right = self.row(box, "Error logs")
        right.addWidget(self.small_button("Open folder", lambda: open_file(STUFF_DIR), 96))
        right.addWidget(self.small_button("Clear", self.clear_logs, 64))
        self.note(box, "logs")

        self.subheading(box, "BACKUPS")
        right = self.row(box, "Keep a backup of every job", "Old and new IDs saved so the plugin can undo a reupload")
        right.addWidget(Toggle(self.inner, config_data.get("backup", "1") == "1", self.backup_changed))
        right = self.row(box, "Backups")
        right.addWidget(self.small_button("Open folder", self.open_backups, 96))
        right.addWidget(self.small_button("Clear", self.clear_backups, 64))
        self.note(box, "backups")
        self.say("backups", backup_summary())

        self.subheading(box, "WIDGET")
        right = self.row(box, "Show mini widget in the background", "Only while a job runs and this window is not focused")
        right.addWidget(Toggle(self.inner, config_data.get("widget", "1") == "1", self.widget_changed))

    def notify_changed(self, value: str):
        config_data["notify"] = value
        save_config()
        self.fill_alerts()

    def tray_changed(self, value: bool):
        config_data["tray"] = "1" if value else "0"
        save_config()

    def backup_changed(self, value: bool):
        config_data["backup"] = "1" if value else "0"
        save_config()

    def open_backups(self):
        os.makedirs(backup_dir(), exist_ok=True)
        open_file(backup_dir())

    def clear_backups(self):
        shutil.rmtree(backup_dir(), ignore_errors=True)
        self.say("backups", "Backups cleared.", GOOD)

    def widget_changed(self, value: bool):
        config_data["widget"] = "1" if value else "0"
        save_config()

    def clear_logs(self):
        remove_file(ERROR_LOG)
        shutil.rmtree(ERROR_DIR, ignore_errors=True)
        self.say("logs", "Error logs cleared.", GOOD)

    def fill_alerts(self):
        while self.alerts_layout.count():
            item = self.alerts_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        layout = self.alerts_layout
        if config_data.get("notify", "windows") == "windows":
            right = self.row(layout, "Only if the job takes longer than")
            self.seconds_entry = Entry(self.inner, str(notify_seconds()), width=52, small=True)
            self.seconds_entry.edit.editingFinished.connect(self.commit_seconds)
            right.addWidget(self.seconds_entry)
            right.addWidget(caption("s", 10, MUTED))
            QTimer.singleShot(0, self.fit)
            return
        right = self.row(layout, "Webhook URL", "Saved with Windows DPAPI")
        self.webhook_entry = Entry(self.inner, config_data.get("webhook", ""), width=120, small=True, secret=True)
        self.webhook_entry.on_focus = self.peek_webhook
        self.webhook_entry.edit.editingFinished.connect(self.commit_webhook)
        right.addWidget(self.webhook_entry)
        right.addWidget(self.small_button("Test", self.test_webhook, 56))
        self.note(layout, "webhook")
        right = self.row(layout, "Send for every job", "Off: only when something failed")
        right.addWidget(Toggle(self.inner, config_data.get("webhook_every", "1") == "1", self.webhook_every_changed))
        right = self.row(layout, "Attach error log on failures")
        right.addWidget(Toggle(self.inner, config_data.get("webhook_attach", "1") == "1", self.webhook_attach_changed))
        QTimer.singleShot(0, self.fit)

    def peek_webhook(self, focused: bool):
        mode = W.QLineEdit.EchoMode.Normal if focused else W.QLineEdit.EchoMode.Password
        self.webhook_entry.edit.setEchoMode(mode)

    def commit_seconds(self):
        text = self.seconds_entry.text().strip()
        if text.isdigit() and 0 <= int(text) <= 3600:
            config_data["notify_after"] = text
            save_config()
        else:
            self.seconds_entry.edit.setText(str(notify_seconds()))

    def webhook_every_changed(self, value: bool):
        config_data["webhook_every"] = "1" if value else "0"
        save_config()

    def webhook_attach_changed(self, value: bool):
        config_data["webhook_attach"] = "1" if value else "0"
        save_config()

    def commit_webhook(self) -> bool:
        url = self.webhook_entry.text().strip()
        if url == config_data.get("webhook", ""):
            return webhook_valid(url) or not url
        if url and not webhook_valid(url):
            self.say("webhook", "That does not look like a Discord webhook URL.", BAD)
            return False
        config_data["webhook"] = url
        if self.app.remember_value and not save_secret(WEBHOOK_FILE, url):
            self.say("webhook", "Could not save it securely. It works until you close the app.", WARN)
        else:
            self.say("webhook", "Saved." if url else "Removed.", MUTED)
        return True

    def test_webhook(self):
        if not self.commit_webhook() or not config_data.get("webhook"):
            if not config_data.get("webhook"):
                self.say("webhook", "Paste a webhook URL first.", BAD)
            return
        self.say("webhook", "Sending...", MUTED)
        threading.Thread(target=self.send_test, args=(config_data["webhook"],), daemon=True).start()

    def send_test(self, url: str):
        problem = post_webhook(url, test_embed())
        self.app.events.put(("webhook_note", problem))


class CredentialDialog(BaseDialog):
    def __init__(self, app: "SetupWindow", kind: str):
        super().__init__(app)
        self.app = app
        self.kind = kind
        noun = "cookie" if kind == "cookie" else "API key"
        self.setWindowTitle("Asset Reuploader")
        self.setModal(True)
        self.setMinimumWidth(440)
        layout = W.QVBoxLayout(self)
        heading = W.QLabel(f"New {noun}")
        bold = heading.font()
        bold.setBold(True)
        heading.setFont(bold)
        layout.addWidget(heading)
        layout.addWidget(W.QLabel("Roblox checks it first. The old one stays if it does not work."))
        self.field = W.QLineEdit()
        self.field.setEchoMode(W.QLineEdit.EchoMode.Password)
        layout.addWidget(self.field)
        reveal = W.QCheckBox("Show")
        reveal.toggled.connect(
            lambda on: self.field.setEchoMode(W.QLineEdit.EchoMode.Normal if on else W.QLineEdit.EchoMode.Password)
        )
        layout.addWidget(reveal)
        self.note = W.QLabel("")
        self.note.setWordWrap(True)
        self.note.setStyleSheet(f"color: {ERROR_RED};")
        layout.addWidget(self.note)
        self.buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Save | W.QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.save)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.field.returnPressed.connect(self.save)

    def save(self):
        value = self.field.text().strip()
        if not value:
            self.note.setText("Paste the new value first.")
            return
        if state.busy:
            self.note.setText("Wait until the running reupload finishes.")
            return
        self.note.setText("")
        self.save_button().setEnabled(False)
        self.save_button().setText("Checking...")
        self.others = (self.app.cookie_value.strip(), self.app.key_value.strip())
        threading.Thread(target=self.check, args=(value,), daemon=True).start()

    def save_button(self):
        return self.buttons.button(W.QDialogButtonBox.StandardButton.Save)

    def check(self, value: str):
        problem, client = self.app.verify(self.kind, value, self.others)
        self.app.events.put(("credential_checked", (self, problem, client, value)))

    def failed(self, problem: str):
        self.note.setText(problem)
        self.save_button().setEnabled(True)
        self.save_button().setText("Save")


class GuideDialog(BaseDialog):
    def __init__(self, parent, guide: Dict[str, Any]):
        super().__init__(parent)
        self.setWindowTitle(guide["title"])
        self.resize(560, 620)
        layout = W.QVBoxLayout(self)
        page = W.QTextBrowser()
        page.setOpenExternalLinks(True)
        page.setHtml(self.markup(guide))
        layout.addWidget(page)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Close)
        label, url = guide["link"]
        opener = buttons.addButton(label, W.QDialogButtonBox.ButtonRole.ActionRole)
        opener.clicked.connect(lambda: webbrowser.open(url))
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @staticmethod
    def markup(guide: Dict[str, Any]) -> str:
        escape = lambda text: text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        steps = "".join(
            f"<li><b>{escape(step)}</b>" + (f"<br>{escape(detail)}" if detail else "") + "</li>"
            for step, detail in guide["steps"]
        )
        tips = "".join(f"<li>{escape(tip)}</li>" for tip in guide["tips"])
        return (
            f"<h2>{escape(guide['title'])}</h2><p>{escape(guide['intro'])}</p>"
            f"<ol>{steps}</ol><h3>Good to know</h3><ul>{tips}</ul>"
        )

class Dot(BaseWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.color = MUTED
        self.setFixedSize(10, 10)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(shade(self.color))
        painter.drawEllipse(QRectF(0.5, 0.5, 9, 9))


class Footer(BaseWidget):
    def __init__(self, parent, version: str):
        super().__init__(parent)
        self.setFixedHeight(38)
        self.back = None
        self.forward = None
        self.version = caption(version, 9, MUTED, parent=self)
        self.version.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def resizeEvent(self, event):
        self.version.setGeometry(0, 0, self.width(), self.height())
        if self.forward:
            self.forward.move(self.width() - self.forward.width(), (self.height() - self.forward.height()) // 2)
        if self.back:
            self.back.move(0, (self.height() - self.back.height()) // 2)


class SetupWindow(BaseWindow):
    def __init__(self):
        super().__init__()
        self.events: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self.client: Optional[RobloxClient] = None
        self.server: Optional[HTTPServer] = None
        self.phase = "idle"
        self.index = 0
        self.settings: Optional[SettingsPage] = None
        self.tray_icon = None
        self.tray_menu = None

        load_config()
        apply_saved_theme()
        try:
            self.port = int(config_data.get("port", "38073"))
        except ValueError:
            self.port = int(DEFAULT_CONFIG["port"])
        sys.stdout = sys.stderr = LogRelay(record)
        self.total = self.done = self.failed = 0
        self.batch_started = 0.0
        self.batch_running = False
        self.quota_note = ""
        self.reasons: List[str] = []

        self.cookie_value = load_secret(COOKIE_FILE)
        self.key_value = config_data.get("api_key", "")
        self.mode_value = config_data.get("mode", "smart")
        self.fast_value = config_data.get("fast") == "1"
        self.remember_value = config_data.get("remember") != "0"

        self.model = AssetModel()
        self.headline_text = "Waiting for Roblox Studio"
        self.summary_text = "Press Reupload in the plugin."
        self.summary_color: Optional[str] = None
        self.log_visible = False

        self.setWindowTitle("Asset Reuploader")
        icon = os.path.join(STUFF_DIR, ICON_NAME)
        if os.path.exists(icon):
            self.setWindowIcon(QIcon(icon))
        self.setFixedSize(560, 540)
        screen = W.QApplication.primaryScreen().availableGeometry()
        self.move(screen.x() + (screen.width() - 560) // 2, screen.y() + (screen.height() - 540) // 3)

        self.build_ui()
        self.mini = MiniWidget(self)
        state.listener = lambda kind, value: self.events.put((kind, value))
        self.poller = QTimer(self)
        self.poller.timeout.connect(self.poll)
        self.poller.start(100)
        self.watcher = QTimer(self)
        self.watcher.timeout.connect(lambda: self.mini.sync())
        self.watcher.start(400)
        threading.Thread(target=self.look_for_update, daemon=True).start()
        if self.remember_value and self.cookie_value.strip() and self.key_value.strip():
            self.start_saved()
        else:
            self.show_page(0)

    def build_ui(self):
        shell = BaseWidget()
        solid(shell, BG)
        self.setCentralWidget(shell)
        self.shell = shell
        root = column(shell)

        self.stepper_box = BaseWidget(shell)
        stepper_layout = W.QHBoxLayout(self.stepper_box)
        stepper_layout.setContentsMargins(32, 48, 32, 0)
        self.stepper = Stepper(self.stepper_box, 4)
        stepper_layout.addWidget(self.stepper)
        stepper_layout.addStretch()
        root.addWidget(self.stepper_box)

        body = BaseWidget(shell)
        self.body_layout = column(body, (32, 26, 32, 14))
        self.pages = W.QStackedWidget(body)
        self.body_layout.addWidget(self.pages)
        root.addWidget(body, 1)

        foot_box = BaseWidget(shell)
        foot_layout = column(foot_box, (32, 0, 32, 26))
        self.footer = Footer(foot_box, f"v{cached_version()}")
        self.back = Button(self.footer, "Back", self.go_back, primary=False, width=88)
        self.forward = Button(self.footer, "Continue", self.go_forward)
        self.footer.back, self.footer.forward = self.back, self.forward
        foot_layout.addWidget(self.footer)
        root.addWidget(foot_box)

        for page in (self.cookie_page(), self.key_page(), self.mode_page(), self.run_page()):
            self.pages.addWidget(page)
        self.gear = GearButton(shell, self.open_settings)
        self.gear.move(shell.width() - 50, 8)
        self.gear.show()
        self.gear.raise_()
        self.apply_text()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "gear"):
            self.gear.move(self.centralWidget().width() - 50, 8)

    def status_style(self) -> Tuple[str, str]:
        return {
            "idle": ("Not running", MUTED),
            "checking": ("Checking", WARN),
            "starting": ("Starting", WARN),
            "running": ("Running", GOOD),
        }[self.phase]

    def apply_text(self):
        self.headline.setText(self.headline_text)
        self.summary.setText(self.summary_text)
        recolor(self.summary, self.summary_color or MUTED)
        self.log_link.setVisible(self.log_visible)

    def rebuild(self, section: Optional[str] = None):
        self.settings = None
        self.build_ui()
        self.show_page(self.index)
        if section:
            self.open_settings(section, slide=False)

    def open_settings(self, section: Optional[str] = None, slide: bool = True):
        if self.settings:
            return
        width, height = self.shell.width(), self.shell.height()
        page = SettingsPage(self.shell, self)
        self.settings = page
        page.setGeometry(width if slide else 0, 0, width, height)
        page.show()
        page.raise_()
        if section:
            page.jump(section)
            QTimer.singleShot(0, lambda: page.jump(section))
        if slide:
            animate(page, 0.22, lambda p: page.move(int(width * (1 - p)), 0))

    def close_settings(self):
        page = self.settings
        if not page:
            return
        width = self.shell.width()

        def finish():
            page.deleteLater()
            self.settings = None
            self.refresh()

        animate(page, 0.2, lambda p: page.move(int(width * p), 0), finish, QEasingCurve.Type.InOutCubic)

    def set_theme(self, name: str):
        config_data["theme"] = name
        save_config()
        apply_colors(all_themes().get(name, THEMES["Dark"]))
        self.rebuild("Appearance")

    def mode_changed(self, value: str):
        global SEARCH_MODE
        self.mode_value = value
        SEARCH_MODE = value
        config_data["mode"] = value
        save_config()
        for card in self.choices:
            card.selected = card.value == value
            card.update()

    def fast_changed(self, value: bool):
        global FAST_MODE
        self.fast_value = value
        FAST_MODE = value
        config_data["fast"] = "1" if value else "0"
        save_config()
        self.fast_check.value = value
        self.fast_check.update()

    def change_port(self, port: int) -> str:
        if state.busy:
            return "Wait until the running reupload finishes."
        if self.server:
            try:
                fresh = HTTPServer(("127.0.0.1", port), ReuploaderRequestHandler)
            except OSError:
                return f"Port {port} is busy."
            old, self.server = self.server, fresh
            threading.Thread(target=self.swap_server, args=(old, fresh), daemon=True).start()
        self.port = port
        config_data["port"] = str(port)
        save_config()
        self.refresh()
        return ""

    @staticmethod
    def swap_server(old: HTTPServer, fresh: HTTPServer):
        old.shutdown()
        old.server_close()
        fresh.serve_forever()

    def verify(self, kind: str, value: str, current: Tuple[str, str]) -> Tuple[str, Optional[RobloxClient]]:
        cookie = value if kind == "cookie" else current[0]
        key = value if kind == "key" else current[1]
        if kind == "key":
            problem = check_api_key(key)
            if problem:
                return problem, None
        try:
            return "", RobloxClient(cookie, key)
        except Exception as e:
            return str(e), None

    def change_credential(self, kind: str):
        CredentialDialog(self, kind).open()

    def accept_credentials(self, kind: str, value: str, client: RobloxClient):
        if kind == "cookie":
            self.cookie_value = value
        else:
            self.key_value = value
            config_data["api_key"] = value
        self.client = client
        ReuploaderRequestHandler.client = client
        if self.remember_value:
            store_secret(COOKIE_FILE if kind == "cookie" else KEY_FILE, value)

    def start_saved(self):
        self.show_page(3)
        self.set_phase("checking")
        threading.Thread(
            target=self.check_worker, args=(self.cookie_value.strip(), self.key_value.strip(), True, True), daemon=True
        ).start()

    def heading(self, layout, title: str, subtitle: str):
        layout.addWidget(caption(title, 18, bold=True))
        layout.addSpacing(6)
        layout.addWidget(caption(subtitle, 10, MUTED, wrap=CONTENT_WIDTH))

    def credential_row(self, layout, guide: Dict[str, Any]):
        layout.addSpacing(10)
        row = W.QHBoxLayout()
        row.setSpacing(0)
        note = caption("", 9, BAD, wrap=CONTENT_WIDTH - 110)
        row.addWidget(note)
        row.addStretch()
        page = layout.parentWidget()
        row.addWidget(Button(page, "Tutorial", lambda: GuideDialog(self, guide).open(), primary=False, width=92, height=32))
        layout.addLayout(row)
        return note

    def remember_box(self, layout):
        layout.addSpacing(16)
        layout.addWidget(Check(layout.parentWidget(), "Remember my information", self.remember_value, self.remember_changed), 0, Qt.AlignmentFlag.AlignLeft)

    def cookie_page(self):
        page = BaseWidget()
        layout = column(page)
        self.heading(layout, "Roblox account", "Paste your .ROBLOSECURITY cookie. It is only ever sent to Roblox.")
        layout.addSpacing(24)
        self.cookie_field = Entry(page, self.cookie_value, secret=True, reveal=True)
        self.cookie_field.edit.textChanged.connect(lambda text: setattr(self, "cookie_value", text))
        layout.addWidget(self.cookie_field)
        self.cookie_note = self.credential_row(layout, COOKIE_GUIDE)
        self.remember_box(layout)
        layout.addStretch()
        return page

    def key_page(self):
        page = BaseWidget()
        layout = column(page)
        self.heading(layout, "Open Cloud API key", "Create a key that has Assets read and write permission, then paste it below.")
        layout.addSpacing(10)
        layout.addWidget(Link("Open the credentials page", lambda: webbrowser.open(CREDENTIALS_URL)), 0, Qt.AlignmentFlag.AlignLeft)
        layout.addSpacing(14)
        self.key_field = Entry(page, self.key_value, secret=True, reveal=True)
        self.key_field.edit.textChanged.connect(lambda text: setattr(self, "key_value", text))
        layout.addWidget(self.key_field)
        self.key_note = self.credential_row(layout, API_GUIDE)
        self.remember_box(layout)
        layout.addStretch()
        return page

    def remember_changed(self, value: bool):
        self.remember_value = value
        config_data["remember"] = "1" if value else "0"
        if value:
            saved = ((COOKIE_FILE, self.cookie_value), (KEY_FILE, self.key_value), (WEBHOOK_FILE, config_data.get("webhook", "")))
            for name, secret in saved:
                if secret.strip():
                    store_secret(name, secret)
        else:
            forget_secrets()
        save_config()

    def mode_page(self):
        page = BaseWidget()
        layout = column(page)
        self.heading(layout, "Search mode", "Some assets only download from the game they belong to. Pick how places are tried.")
        self.choices = []
        for value, title, detail in SEARCH_CHOICES:
            layout.addSpacing(14)
            card = Choice(page, value, title, detail, self.mode_value, self.mode_changed)
            self.choices.append(card)
            layout.addWidget(card)
        layout.addSpacing(18)
        self.fast_check = Check(page, f"Fast mode: reupload {FAST_WORKERS} assets at the same time", self.fast_value, self.fast_changed)
        layout.addWidget(self.fast_check, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addSpacing(4)
        layout.addWidget(
            caption("Much quicker for large batches. Roblox may rate limit it, then it waits and retries.", 9, MUTED, wrap=CONTENT_WIDTH)
        )
        layout.addStretch()
        return page

    def run_page(self):
        page = BaseWidget()
        layout = column(page)
        row = W.QHBoxLayout()
        row.setSpacing(10)
        self.dot = Dot(page)
        row.addWidget(self.dot)
        self.status = caption("", 13, bold=True)
        row.addWidget(self.status)
        row.addStretch()
        layout.addLayout(row)
        layout.addSpacing(4)
        self.address = caption("", 9, MUTED)
        layout.addWidget(self.address)
        layout.addSpacing(8)
        self.headline = caption("", 18, bold=True)
        layout.addWidget(self.headline)
        layout.addSpacing(2)
        under = W.QHBoxLayout()
        self.summary = caption("", 10, MUTED)
        under.addWidget(self.summary)
        under.addStretch()
        self.log_link = Link("Open error log", lambda: open_file(ERROR_LOG))
        under.addWidget(self.log_link)
        layout.addLayout(under)
        layout.addSpacing(8)
        self.assets = AssetList(page, self.model)
        layout.addWidget(self.assets, 1)
        return page

    def show_page(self, index: int):
        self.index = index
        self.pages.setCurrentIndex(index)
        if index == 3:
            self.stepper_box.hide()
            self.body_layout.setContentsMargins(32, 18, 32, 14)
        else:
            self.stepper_box.show()
            self.body_layout.setContentsMargins(32, 26, 32, 14)
            self.stepper.set(index)
        self.refresh()
        self.gear.raise_()
        if index == 0:
            self.cookie_field.edit.setFocus()
            self.cookie_field.edit.end(False)
        elif index == 1:
            self.key_field.edit.setFocus()
            self.key_field.edit.end(False)

    def refresh(self):
        busy = self.phase in ("checking", "starting")
        label = "Start" if self.index >= 2 else "Continue"
        self.forward.set_state(label, not busy)
        self.forward.setVisible(not (self.index == 3 and self.phase != "idle"))
        wants_back = self.index in (1, 2) or (self.index == 3 and self.phase == "idle")
        self.back.setVisible(wants_back)
        self.back.set_state(enabled=not busy)
        text, color = self.status_style()
        self.status.setText(text)
        self.dot.color = color
        self.dot.update()
        self.address.setText(f"localhost:{self.port}" if self.phase == "running" else "")

    def set_phase(self, phase: str):
        self.phase = phase
        self.refresh()

    def go_back(self):
        self.show_page(self.index - 1)

    def go_forward(self):
        if self.index == 0:
            if not self.cookie_value.strip():
                self.cookie_note.setText("Enter your cookie to continue.")
                return
            self.cookie_note.setText("")
            self.show_page(1)
        elif self.index == 1:
            if not self.key_value.strip():
                self.key_note.setText("Enter your API key to continue.")
                return
            self.key_note.setText("")
            self.check_credentials()
        else:
            self.start_server()

    def check_credentials(self):
        self.set_phase("checking")
        self.forward.set_state("Checking...", False)
        threading.Thread(
            target=self.check_worker,
            args=(self.cookie_value.strip(), self.key_value.strip(), self.remember_value, False),
            daemon=True,
        ).start()

    def check_worker(self, cookie: str, key: str, remember: bool, direct: bool):
        problem = check_api_key(key)
        if problem:
            self.events.put(("rejected", problem))
            return
        try:
            self.client = RobloxClient(cookie, key)
        except Exception as e:
            self.events.put(("rejected", str(e)))
            return
        config_data["api_key"] = key
        if not direct:
            if remember:
                store_secret(COOKIE_FILE, cookie)
                store_secret(KEY_FILE, key)
            else:
                forget_secrets()
            save_config()
        self.events.put(("accepted", "direct" if direct else ""))

    def start_server(self):
        global SEARCH_MODE, FAST_MODE
        SEARCH_MODE = self.mode_value
        FAST_MODE = self.fast_value
        config_data["fast"] = "1" if FAST_MODE else "0"
        config_data["mode"] = SEARCH_MODE
        save_config()
        self.set_phase("starting")
        self.show_page(3)
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        ReuploaderRequestHandler.client = self.client
        try:
            server = HTTPServer(("127.0.0.1", self.port), ReuploaderRequestHandler)
        except OSError as e:
            log_error(f"could not open port {self.port}: {e}")
            self.events.put(("stopped", f"Port {self.port} is busy. Is the program already open?"))
            return
        self.server = server
        self.events.put(("running", ""))
        print(f"ready at localhost:{self.port}")
        server.serve_forever()

    def look_for_update(self):
        try:
            version = available_update()
        except Exception:
            return
        if version:
            self.events.put(("update_found", version))

    def message(self, icon, text: str, detail: str = ""):
        box = W.QMessageBox(icon, "Asset Reuploader", text, W.QMessageBox.StandardButton.NoButton, self)
        if detail:
            box.setInformativeText(detail)
        return box

    def offer_update(self, version: str):
        box = self.message(
            W.QMessageBox.Icon.Question,
            "This plugin is not up to date. Do you want to update it?",
            f"Installed {cached_version()}, available {version}.",
        )
        box.setStandardButtons(W.QMessageBox.StandardButton.Yes | W.QMessageBox.StandardButton.No)
        box.setDefaultButton(W.QMessageBox.StandardButton.Yes)
        if box.exec() == W.QMessageBox.StandardButton.Yes:
            self.start_update()

    def start_update(self):
        if state.busy:
            box = self.message(W.QMessageBox.Icon.Information, "A reupload is still running.", "Update once it finishes.")
            box.exec()
            return
        try:
            updater = launch_updater()
        except Exception as e:
            self.update_failed(str(e))
            return
        waiting = self.message(
            W.QMessageBox.Icon.Information,
            "Updating...",
            "Opening the update window. This program will close by itself.",
        )
        waiting.setStandardButtons(W.QMessageBox.StandardButton.NoButton)
        waiting.setWindowModality(Qt.WindowModality.ApplicationModal)
        waiting.show()
        self.await_updater(updater, waiting, time.time() + 30)

    def await_updater(self, updater: subprocess.Popen, waiting, deadline: float):
        code = updater.poll()
        if os.path.exists(READY_FILE) or time.time() > deadline:
            self.exit_now()
        elif code is not None:
            waiting.close()
            self.update_failed(
                f"The updater closed right away (code {code}). Details: {data_path('crash.log')}"
            )
        else:
            QTimer.singleShot(200, lambda: self.await_updater(updater, waiting, deadline))

    def update_failed(self, detail: str):
        self.message(W.QMessageBox.Icon.Warning, "The update could not start.", detail).exec()

    def batch_event(self, kind: str, value: Any):
        model = self.model
        if kind == "rate_limited":
            model.limited_until = max(model.limited_until, value)
            return
        if kind == "quota":
            left, over = value
            self.quota_note = f"{left} audio uploads left" + (f", {over} won't fit" if over else "")
            self.show_counter(False, "")
            return
        if kind == "batch_start":
            self.batch_running = True
            self.quota_note = ""
            model.limited_until = 0.0
            self.total, self.done, self.failed = value, 0, 0
            self.batch_started = time.time()
            self.reasons = []
            self.mini.begin()
            model.clear()
            self.log_visible = False
            self.log_link.hide()
        elif kind == "asset_start":
            model.start(value)
        elif kind == "asset_done":
            asset_id, ok, reason, path = value
            model.finish(asset_id, ok, path)
            self.done += 1
            if not ok:
                self.failed += 1
                self.reasons.append(reason)
        if kind == "batch_end":
            self.batch_running = False
            self.mini.finish(f"Finished  \u00b7  {self.done - self.failed} done, {self.failed} failed")
            model.limited_until = 0.0
        self.show_counter(kind == "batch_end", value if kind == "batch_end" else "")

    def show_wait(self):
        model = self.model
        if not self.batch_running or not model.limited_until:
            return
        left = model.limited_until - time.time()
        if left > 0:
            self.write_summary(f"Roblox is limiting requests  \u00b7  retrying in {math.ceil(left)} s", WARN)
        else:
            model.limited_until = 0.0
            model.dirty = True
            self.show_counter(False, "")

    def write_summary(self, text: str, color: Optional[str] = None):
        self.summary_text, self.summary_color = text, color
        self.summary.setText(text)
        recolor(self.summary, color or MUTED)

    def write_headline(self, text: str):
        self.headline_text = text
        self.headline.setText(text)

    def announce(self, headline: str, summary: str, stopped: str):
        took = time.time() - self.batch_started
        if config_data.get("notify") == "webhook":
            url = config_data.get("webhook", "")
            if not url or not (self.failed or config_data.get("webhook_every", "1") == "1"):
                return
            report = self.failure_report() if self.failed and config_data.get("webhook_attach", "1") == "1" else None
            embed = report_embed(state.asset_type, self.done - self.failed, self.failed, took, self.reasons, stopped, state.reused, state.owned)
            threading.Thread(target=self.send_report, args=(url, embed, report), daemon=True).start()
        elif took > notify_seconds():
            notify(headline, summary)

    def failure_report(self) -> bytes:
        parts = [read_text(row["path"]) for row in self.model.rows if row["status"] == "failed" and row["path"]]
        return "\n\n".join(parts).encode("utf-8", errors="replace")[:7_000_000]

    @staticmethod
    def send_report(url: str, embed: Dict[str, Any], report: Optional[bytes]):
        problem = post_webhook(url, embed, report)
        if problem:
            log_error(f"webhook: {problem}")

    @staticmethod
    def savings() -> List[str]:
        found = []
        if state.reused:
            found.append(f"{state.reused} reused")
        if state.owned:
            found.append(f"{state.owned} already yours")
        return found

    def show_counter(self, ended: bool, stopped: str):
        uploaded = self.done - self.failed
        if not ended:
            headline = f"{self.done} / {self.total}"
            parts = [f"{self.failed} failed"] if self.failed else []
            parts += self.savings()
            if self.done:
                spent = time.time() - self.batch_started
                parts.append(time_left(spent / self.done * (self.total - self.done)))
            else:
                parts.append("estimating time left")
            if self.quota_note:
                parts.append(self.quota_note)
            summary = "  \u00b7  ".join(parts)
        elif uploaded:
            headline = f"{uploaded} / {self.total} uploaded"
            failures = f"{self.failed} failed"
            limited = sum("rate limiting" in reason for reason in self.reasons)
            if limited:
                failures += " (rate limited)" if limited == self.failed else f", {limited} rate limited"
            summary = "  \u00b7  ".join([stopped or (failures if self.failed else "All done")] + self.savings())
        else:
            headline = "Nothing was uploaded"
            common = max(set(self.reasons), key=self.reasons.count) if self.reasons else ""
            summary = stopped or common
        self.write_headline(headline)
        self.write_summary(summary)
        if ended and (self.failed or stopped):
            self.log_visible = True
            self.log_link.show()
        if ended:
            self.announce(headline, summary, stopped)

    def poll(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                self.handle(kind, value)
        except queue.Empty:
            pass
        self.show_wait()

    def handle(self, kind: str, value: Any):
        if kind in ("batch_start", "asset_start", "asset_done", "batch_end", "rate_limited", "quota"):
            self.batch_event(kind, value)
        elif kind == "accepted":
            if value == "direct":
                self.start_server()
            else:
                self.set_phase("idle")
                self.show_page(2)
        elif kind == "credential_checked":
            dialog, problem, client, text = value
            if dialog.isVisible():
                if problem:
                    dialog.failed(problem)
                else:
                    self.accept_credentials(dialog.kind, text, client)
                    dialog.accept()
                    if self.settings:
                        self.rebuild("Account")
        elif kind == "webhook_note":
            if self.settings:
                self.settings.say("webhook", value or "Sent. Check the channel.", BAD if value else GOOD)
        elif kind == "rejected":
            self.set_phase("idle")
            self.cookie_note.setText(value)
            self.show_page(0)
        elif kind == "running":
            self.set_phase("running")
        elif kind == "stopped":
            self.server = None
            self.set_phase("idle")
            self.write_headline("Could not start")
            self.write_summary(value)
        elif kind == "update_found":
            self.offer_update(value)

    def closeEvent(self, event):
        event.ignore()
        if self.phase == "running" and config_data.get("tray", "1") == "1" and W.QSystemTrayIcon.isSystemTrayAvailable():
            self.enter_tray()
        else:
            self.quit_app()

    def enter_tray(self):
        tray = W.QSystemTrayIcon(self.windowIcon(), self)
        menu = W.QMenu()
        menu.addAction("Open", self.restore)
        menu.addAction("Exit", self.leave_from_tray)
        tray.setContextMenu(menu)
        tray.setToolTip("Asset Reuploader")
        tray.activated.connect(self.tray_clicked)
        tray.show()
        self.tray_icon, self.tray_menu = tray, menu
        self.hide()
        tray.showMessage("Asset Reuploader", "Still running in the system tray.")

    def tray_clicked(self, reason):
        if reason in (W.QSystemTrayIcon.ActivationReason.Trigger, W.QSystemTrayIcon.ActivationReason.DoubleClick):
            self.restore()

    def leave_from_tray(self):
        self.restore()
        self.quit_app()

    def restore(self):
        if self.tray_icon:
            self.tray_icon.hide()
            self.tray_icon.deleteLater()
            self.tray_icon = None
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def quit_app(self):
        if not state.busy:
            self.exit_now()
            return
        box = self.message(W.QMessageBox.Icon.Warning, "A reupload is still running.", "Closing now stops it.")
        keep = box.addButton("Keep going", W.QMessageBox.ButtonRole.AcceptRole)
        leave = box.addButton("Close", W.QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(keep)
        box.exec()
        if box.clickedButton() is leave:
            os._exit(0)

    def exit_now(self):
        if self.tray_icon:
            self.tray_icon.hide()
        self.mini.dismissed = True
        self.mini.hide()
        W.QApplication.quit()


def repair_components():
    try:
        updater = launch_updater()
    except Exception:
        report_crash()
        return
    deadline = time.time() + 30
    while time.time() < deadline and updater.poll() is None and not os.path.exists(READY_FILE):
        time.sleep(0.2)


def run_app():
    if W is None:
        repair_components()
        return
    apply_saved_theme()
    if os.name == "nt":
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AssetReuploader")
    application = W.QApplication(sys.argv)
    application.setApplicationName("Asset Reuploader")
    application.setQuitOnLastWindowClosed(False)
    window = SetupWindow()
    window.show()
    sys.exit(application.exec())


def attach_console():
    if os.name != "nt":
        return
    import ctypes
    if ctypes.windll.kernel32.AttachConsole(-1):
        sys.stdout = sys.stderr = open("CONOUT$", "w", encoding="utf-8")


def run_headless(options) -> int:
    global SEARCH_MODE, FAST_MODE
    attach_console()
    load_config()
    cookie = os.environ.get(options.cookie_env, "") if options.cookie_env else load_secret(COOKIE_FILE)
    key = os.environ.get(options.key_env, "") if options.key_env else config_data.get("api_key", "")
    cookie, key = cookie.strip(), key.strip()
    if not cookie or not key:
        print("No cookie or API key. Open the app once to save them, or use --cookie-env and --key-env.")
        return 2
    problem = check_api_key(key)
    if problem:
        print(problem)
        return 2
    try:
        client = RobloxClient(cookie, key)
    except Exception as e:
        print(e)
        return 2

    port = options.port or int(config_data.get("port", "38073"))
    SEARCH_MODE = options.search or config_data.get("mode", "smart")
    FAST_MODE = options.fast or config_data.get("fast") == "1"
    if options.no_backup:
        config_data["backup"] = "0"
    ReuploaderRequestHandler.client = client
    try:
        server = HTTPServer(("127.0.0.1", port), ReuploaderRequestHandler)
    except OSError:
        print(f"Port {port} is busy.")
        return 3

    totals = {"done": 0, "failed": 0, "jobs": 0}

    def listen(kind: str, value: Any):
        if kind == "batch_start":
            totals["jobs"] += 1
            print(f"{state.asset_type}: {value} assets")
        elif kind == "asset_done":
            asset_id, ok, reason, _ = value
            totals["done"] += 1
            totals["failed"] += 0 if ok else 1
            print(f"{asset_id} {'ok' if ok else 'failed: ' + reason}")
        elif kind == "batch_end":
            extra = (f", {state.reused} reused" if state.reused else "") + (f", {state.owned} already yours" if state.owned else "")
            print(f"Job finished: {totals['done'] - totals['failed']} done, {totals['failed']} failed{extra}")

    state.listener = listen
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"ready at localhost:{port}")
    try:
        while True:
            time.sleep(0.5)
            if options.exit_after_job and totals["jobs"] and not state.busy:
                deadline = time.time() + 60
                while not state.finished and time.time() < deadline:
                    time.sleep(0.5)
                break
    except KeyboardInterrupt:
        pass
    server.shutdown()
    return 1 if totals["failed"] else 0


def report_crash():
    details = traceback.format_exc()
    path = data_path("crash.log")
    with open(path, "w", encoding="utf-8") as f:
        f.write(details)
    try:
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("Asset Reuploader", f"Something went wrong.\n\n{details[-600:]}\nLog: {path}")
    except Exception:
        if os.name == "nt":
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                None, f"Something went wrong.\n\nLog: {path}", "Asset Reuploader", 0x10
            )


def main():
    scrub_inherited_env()
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["install", "update"])
    parser.add_argument("--headless", action="store_true", help="run without a window")
    parser.add_argument("--port", type=int, help="port to listen on")
    parser.add_argument("--search", dest="search", choices=["normal", "smart", "popular"])
    parser.add_argument("--fast", action="store_true")
    parser.add_argument("--no-backup", action="store_true")
    parser.add_argument("--cookie-env", help="environment variable holding the .ROBLOSECURITY cookie")
    parser.add_argument("--key-env", help="environment variable holding the API key")
    parser.add_argument("--exit-after-job", action="store_true", help="exit once the first job is done")
    options = parser.parse_args()
    try:
        if options.headless:
            sys.exit(run_headless(options))
        if options.mode:
            run_installer(options.mode)
        else:
            run_app()
    except Exception:
        report_crash()


if __name__ == "__main__":
    main()
