from __future__ import annotations

import argparse
import concurrent.futures
import configparser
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


VERSION = "1.6.1"
UPDATE_REPO = "fuazki/Asset-Reuploader"
UPDATE_BRANCH = "main"

COOKIE_FILE = "cookie.dat"
KEY_FILE = "api-key.dat"
PLAIN_FILES = {COOKIE_FILE: "cookie.txt", KEY_FILE: "api-key.txt"}
CONFIG_FILE = "config.ini"

DEFAULT_CONFIG = {
    "port": "38073",
    "api_key": "",
    "fast": "0",
    "remember": "1",
}

config_data: Dict[str, str] = {}


def locate_root() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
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
        if "DEFAULT" in parser and parser["DEFAULT"].get("port"):
            config_data["port"] = parser["DEFAULT"]["port"]
        if "DEFAULT" in parser and parser["DEFAULT"].get("fast"):
            config_data["fast"] = parser["DEFAULT"]["fast"]
        if "DEFAULT" in parser and parser["DEFAULT"].get("remember"):
            config_data["remember"] = parser["DEFAULT"]["remember"]
    except Exception:
        pass

    config_data["api_key"] = load_secret(KEY_FILE)


def save_config():
    parser = configparser.ConfigParser()
    parser["DEFAULT"] = {
        "port": config_data.get("port", DEFAULT_CONFIG["port"]),
        "fast": config_data.get("fast", "0"),
        "remember": config_data.get("remember", "1"),
    }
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
        self.response_history: List[Dict[str, int]] = []
        self.export_history: List[Dict[str, int]] = []
        self.lock = threading.Lock()
        self.listener: Callable[[str, Any], None] = lambda kind, value: None

    def add_item(self, old_id: int, new_id: int):
        with self.lock:
            item = {"oldId": old_id, "newId": new_id}
            self.response_history.append(item)
            self.export_history.append(item)
            if self.export_json and self.exported_json_name:
                try:
                    with open(self.exported_json_name, "w", encoding="utf-8") as f:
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
                group_id = creator_id if is_group else 0

                if asset_type == "Image":
                    texture_id = decal_texture_id(asset_bytes)
                    if texture_id:
                        asset_bytes, _ = download_asset_bytes(
                            client, texture_id, search_places, preferred_place_id=accepted_place_id
                        )
                elif asset_type == "Mesh":
                    record(f"mesh file starts with {asset_bytes[:12]!r}, {len(asset_bytes)} bytes")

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
PLUGIN_NAME = "AssetReuploader.rbxmx"
SCRIPT_NAME = "Reuploader.py"
SCRIPT_PATH = os.path.join(STUFF_DIR, SCRIPT_NAME)
BUILD_DIR = os.path.join(STUFF_DIR, "build")
LOG_FILE = os.path.join(DATA_DIR, "setup.log")
RAW_URL = "https://raw.githubusercontent.com/{repo}/{branch}/{name}"
PACKAGES = ["requests==2.32.3", "pyinstaller==6.11.1", "pillow==11.0.0"]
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
                journal.on_fraction((number + done / total) / 2)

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
    return None


def pip_reports_progress() -> bool:
    try:
        from importlib.metadata import version
        return parse_version(version("pip"))[:2] >= (24, 1)
    except Exception:
        return False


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
    for attempt in (1, 2, 3):
        try:
            journal.on_activity("Checking what is needed")
            run(journal, command, pip_watcher(journal))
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


def swap_in(built: str, target: str):
    deadline = time.time() + 120
    while True:
        try:
            os.replace(built, target)
            return
        except PermissionError:
            if time.time() > deadline:
                raise StepFailed("The old version is still open. Close it and run Setup again.")
            time.sleep(1)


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
    ("Building EXE", 0.9, "Writing the app"),
]


def build_app(journal: Journal) -> Optional[str]:
    dist = os.path.join(BUILD_DIR, "dist")
    shutil.rmtree(dist, ignore_errors=True)
    icon = make_icon(journal)
    command = [
        interpreter(), "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--noconsole",
        *(["--icon", icon] if icon else []),
        "--name", APP_NAME,
        "--distpath", dist,
        "--workpath", os.path.join(BUILD_DIR, "work"),
        "--specpath", BUILD_DIR,
        SCRIPT_PATH,
    ]
    def watch(line: str):
        for marker, fraction, text in BUILD_PHASES:
            if marker in line:
                journal.on_activity(text)
                journal.on_fraction(fraction)

    try:
        journal.on_activity("Starting the compiler")
        run(journal, command, watch)
        built = os.path.join(dist, EXE_NAME)
        if not os.path.exists(built):
            raise StepFailed("The build did not produce an app.")
        swap_in(built, os.path.join(ROOT_DIR, EXE_NAME))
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
    if os.path.exists(os.path.join(ROOT_DIR, EXE_NAME)):
        try:
            os.remove(os.path.join(ROOT_DIR, SETUP_NAME))
        except OSError:
            pass
    return None


def launch_app():
    exe = os.path.join(ROOT_DIR, EXE_NAME)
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


BG = "#14161a"
PANEL = "#1b1e24"
LINE = "#2a2e37"
TEXT = "#e8eaee"
MUTED = "#8a909c"
ACCENT = "#4f8cff"
ACCENT_HOVER = "#6b9dff"
GOOD = "#46b27a"
WARN = "#e0a64a"
HANDLE = "#3a3f4a"
BAD = "#e26d6d"
FONT = "Segoe UI"


def rounded(w: int, h: int, r: int) -> List[int]:
    return [
        r, 0, w - r, 0, w, 0, w, r, w, h - r, w, h,
        w - r, h, r, h, 0, h, 0, h - r, 0, r, 0, 0,
    ]


def text_label(parent, text: str, size: int = 10, color: str = TEXT, weight: str = "normal", **options):
    return tk.Label(
        parent,
        text=text,
        bg=parent.cget("bg"),
        fg=color,
        font=(FONT, size, weight),
        anchor="w",
        justify="left",
        **options,
    )


class Button(tk.Canvas):
    def __init__(self, parent, text: str, command, primary: bool = True, width: int = 120, height: int = 38):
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
        self.enabled = True
        self.hovered = False
        self.bind("<Enter>", lambda e: self.set_hover(True))
        self.bind("<Leave>", lambda e: self.set_hover(False))
        self.bind("<ButtonRelease-1>", self.on_release)
        self.render()

    def set_hover(self, hovered: bool):
        self.hovered = hovered
        self.render()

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
            fill, ink = (ACCENT_HOVER if self.hovered else ACCENT), "#ffffff"
        else:
            fill, ink = (LINE if self.hovered else PANEL), TEXT
        self.configure(cursor="hand2" if self.enabled else "arrow")
        self.delete("all")
        self.create_polygon(rounded(w, h, 8), smooth=True, fill=fill, outline=fill)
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


def draw_spinner(canvas: tk.Canvas, x: float, y: float, back: str, alpha: float = 1.0, color: str = ACCENT):
    box = (x - 8, y - 8, x + 8, y + 8)
    canvas.create_oval(*box, outline=mix(back, LINE, alpha), width=3)
    canvas.create_arc(
        *box, start=90 - (time.time() * 360) % 360, extent=-100,
        style="arc", outline=mix(back, color, alpha), width=3,
    )


ROW_HEIGHT = 33


class AssetList(tk.Canvas):
    def __init__(self, parent):
        super().__init__(parent, bg=PANEL, highlightthickness=1, highlightbackground=LINE, height=100)
        self.rows: List[Dict[str, Any]] = []
        self.index: Dict[int, int] = {}
        self.offset = 0.0
        self.scroll = 0
        self.dirty = True
        self.limited_until = 0.0
        self.bind("<Button-1>", self.click)
        self.bind("<Motion>", self.hover)
        self.bind("<MouseWheel>", lambda e: self.wheel(-1 if e.delta > 0 else 1))
        self.bind("<Button-4>", lambda e: self.wheel(-1))
        self.bind("<Button-5>", lambda e: self.wheel(1))
        self.bind("<Configure>", lambda e: self.redraw())
        self.tick()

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

    def lowest_offset(self) -> float:
        return max(0, len(self.rows) * ROW_HEIGHT + 8 - self.winfo_height())

    def wheel(self, direction: int):
        limit = int(self.lowest_offset() // ROW_HEIGHT) + 1
        self.scroll = max(0, min(limit, self.scroll - direction))
        self.dirty = True

    def row_at(self, y: int) -> Optional[Dict[str, Any]]:
        number = int((y - 4 + self.offset) // ROW_HEIGHT)
        return self.rows[number] if 0 <= number < len(self.rows) else None

    def click(self, event):
        row = self.row_at(event.y)
        if row and row["status"] == "failed":
            open_file(row["path"])

    def hover(self, event):
        row = self.row_at(event.y)
        self.configure(cursor="hand2" if row and row["status"] == "failed" else "arrow")

    def redraw(self):
        self.delete("all")
        width, height = self.winfo_width(), self.winfo_height()
        now = time.time()
        first = max(0, int(self.offset // ROW_HEIGHT) - 1)
        for number in range(first, min(len(self.rows), first + height // ROW_HEIGHT + 3)):
            row = self.rows[number]
            born = min(1.0, (now - row["born"]) / 0.3)
            eased = 1 - (1 - born) ** 3
            y = 4 + number * ROW_HEIGHT + ROW_HEIGHT / 2 - self.offset + 24 * (1 - eased)
            top_fade = (y + 2) / 20 if self.offset > 1 else 1
            alpha = min(eased, top_fade, (height + 8 - y) / 18)
            if alpha <= 0:
                continue
            asset_id, status = row["id"], row["status"]
            text, color = {
                "busy": (f"Fetching {asset_id}...", TEXT),
                "ok": (f"Fetched {asset_id}", GOOD),
                "failed": (f"Couldn't fetch {asset_id}", WARN),
            }[status]
            self.create_text(20, y, text=text, anchor="w", fill=mix(PANEL, color, alpha), font=(FONT, 11))
            x = width - 26
            if status == "busy":
                draw_spinner(self, x, y, PANEL, alpha, WARN if now < self.limited_until else ACCENT)
                continue
            fill = mix(PANEL, color, alpha)
            self.create_oval(x - 9, y - 9, x + 9, y + 9, fill=fill, outline=fill)
            ink = mix(PANEL, BG, alpha)
            if status == "ok":
                self.create_line(x - 5, y, x - 1, y + 4, x + 5, y - 4, fill=ink, width=2)
            else:
                self.create_line(x, y - 5, x, y + 1, fill=ink, width=3)
                self.create_line(x, y + 4, x, y + 6, fill=ink, width=3)

    def tick(self):
        target = max(0, self.lowest_offset() - self.scroll * ROW_HEIGHT)
        moving = abs(target - self.offset) > 0.5
        self.offset = self.offset + (target - self.offset) * 0.3 if moving else target
        now = time.time()
        animating = any(r["status"] == "busy" or now - r["born"] < 0.35 for r in self.rows[-60:])
        if self.dirty or moving or animating:
            self.redraw()
            self.dirty = False
        self.after(33, self.tick)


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


class Field(tk.Frame):
    def __init__(self, parent, variable: tk.StringVar):
        super().__init__(parent, bg=LINE, padx=1, pady=1)
        self.hidden = True
        inner = tk.Frame(self, bg=PANEL)
        inner.pack(fill="x")
        self.entry = tk.Entry(
            inner,
            textvariable=variable,
            show="\u2022",
            bg=PANEL,
            fg=TEXT,
            insertbackground=TEXT,
            selectbackground=ACCENT,
            relief="flat",
            highlightthickness=0,
            font=(FONT, 10),
        )
        self.entry.pack(side="left", fill="x", expand=True, padx=(12, 6), ipady=10)
        self.toggle = tk.Label(inner, text="Show", bg=PANEL, fg=MUTED, font=(FONT, 9), cursor="hand2")
        self.toggle.pack(side="right", padx=(0, 12))
        self.toggle.bind("<Button-1>", self.flip)
        self.entry.bind("<FocusIn>", lambda e: self.configure(bg=ACCENT))
        self.entry.bind("<FocusOut>", lambda e: self.configure(bg=LINE))

    def flip(self, event=None):
        self.hidden = not self.hidden
        self.entry.configure(show="\u2022" if self.hidden else "")
        self.toggle.configure(text="Show" if self.hidden else "Hide")

    def focus(self):
        self.entry.focus_set()
        self.entry.icursor("end")


class Choice(tk.Frame):
    def __init__(self, parent, value: str, title: str, detail: str, variable: tk.StringVar):
        super().__init__(parent, bg=LINE, padx=1, pady=1, cursor="hand2")
        self.value = value
        self.variable = variable
        body = tk.Frame(self, bg=PANEL, padx=16, pady=12)
        body.pack(fill="x")
        heading = text_label(body, title, 10, weight="bold")
        heading.pack(fill="x")
        caption = text_label(body, detail, 9, MUTED, wraplength=CONTENT_WIDTH - 40)
        caption.pack(fill="x", pady=(2, 0))
        for widget in (self, body, heading, caption):
            widget.bind("<Button-1>", self.select)
        variable.trace_add("write", self.refresh)
        self.refresh()

    def select(self, event=None):
        self.variable.set(self.value)

    def refresh(self, *args):
        self.configure(bg=ACCENT if self.variable.get() == self.value else LINE)


class Stepper(tk.Canvas):
    def __init__(self, parent, count: int):
        super().__init__(parent, width=CONTENT_WIDTH, height=4, bg=BG, highlightthickness=0)
        self.count = count

    def set(self, index: int):
        gap = 6
        span = (CONTENT_WIDTH - gap * (self.count - 1)) / self.count
        self.delete("all")
        for i in range(self.count):
            x = i * (span + gap)
            self.create_rectangle(x, 0, x + span, 4, fill=ACCENT if i <= index else LINE, outline="")


class Prompt(tk.Toplevel):
    def __init__(self, parent: tk.Tk, message: str, detail: str, buttons: List[Tuple[str, bool, Optional[Callable[[], None]]]]):
        super().__init__(parent, bg=BG)
        self.title("Asset Reuploader")
        self.resizable(False, False)
        self.transient(parent)
        self.dismiss = buttons[0][2] if buttons else None

        frame = tk.Frame(self, bg=BG, padx=28, pady=26)
        frame.pack(fill="both", expand=True)
        text_label(frame, message, 11, weight="bold", wraplength=380).pack(fill="x")
        if detail:
            text_label(frame, detail, 9, MUTED, wraplength=380).pack(fill="x", pady=(8, 0))

        row = tk.Frame(frame, bg=BG, height=1)
        row.pack(fill="x", pady=(24, 0))
        for label, primary, callback in reversed(buttons):
            Button(row, label, lambda cb=callback: self.choose(cb), primary=primary, width=92, height=36).pack(
                side="right", padx=(8, 0)
            )

        if buttons:
            self.protocol("WM_DELETE_WINDOW", lambda: self.choose(self.dismiss))
        else:
            self.protocol("WM_DELETE_WINDOW", lambda: None)
        self.update_idletasks()
        x = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_reqwidth()) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_reqheight()) // 3
        self.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        self.grab_set()
        self.focus_set()

    def choose(self, callback: Optional[Callable[[], None]]):
        self.grab_release()
        self.destroy()
        if callback:
            callback()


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


class ScrollMark(tk.Canvas):
    def __init__(self, parent):
        super().__init__(parent, width=10, bg=PANEL, highlightthickness=0)
        self.span = (0.0, 1.0)
        self.bind("<Configure>", lambda e: self.draw())

    def set(self, first, last):
        self.span = (float(first), float(last))
        self.draw()

    def draw(self):
        self.delete("all")
        first, last = self.span
        if last - first >= 1:
            return
        height = self.winfo_height()
        self.create_rectangle(3, first * height + 2, 7, last * height - 2, fill=HANDLE, outline="")


class Guide(tk.Toplevel):
    def __init__(self, parent: tk.Tk, guide: Dict[str, Any]):
        super().__init__(parent, bg=BG)
        self.title(guide["title"])
        self.resizable(False, False)
        self.transient(parent)

        frame = tk.Frame(self, bg=BG, padx=28, pady=24)
        frame.pack(fill="both", expand=True)
        text_label(frame, guide["title"], 16, weight="bold").pack(fill="x")
        text_label(frame, guide["intro"], 10, MUTED, wraplength=480).pack(fill="x", pady=(6, 14))

        border = tk.Frame(frame, bg=LINE, padx=1, pady=1)
        border.pack(fill="both", expand=True)
        inner = tk.Frame(border, bg=PANEL)
        inner.pack(fill="both", expand=True)
        self.mark = ScrollMark(inner)
        self.mark.pack(side="right", fill="y")
        self.text = tk.Text(
            inner,
            width=60,
            height=22 if self.winfo_screenheight() < 900 else 34,
            wrap="word",
            bg=PANEL,
            fg=TEXT,
            relief="flat",
            highlightthickness=0,
            font=(FONT, 10),
            padx=16,
            pady=10,
            cursor="arrow",
            selectbackground=LINE,
            yscrollcommand=self.mark.set,
        )
        self.text.pack(side="left", fill="both", expand=True)
        self.fill(guide)

        row = tk.Frame(frame, bg=BG)
        row.pack(fill="x", pady=(18, 0))
        Button(row, "Close", self.destroy, width=92, height=36).pack(side="right")
        label, url = guide["link"]
        Button(row, label, lambda: webbrowser.open(url), primary=False, width=190, height=36).pack(side="left")

        self.update_idletasks()
        x = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_reqwidth()) // 2
        y = parent.winfo_rooty() - 20
        self.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        self.focus_set()

    def fill(self, guide: Dict[str, Any]):
        text = self.text
        text.tag_configure("step", foreground=TEXT, font=(FONT, 10, "bold"), lmargin1=0, lmargin2=28, tabs=("28",), spacing1=14)
        text.tag_configure("number", foreground=ACCENT)
        text.tag_configure("detail", foreground=MUTED, lmargin1=28, lmargin2=28, spacing1=3)
        text.tag_configure("heading", foreground=TEXT, font=(FONT, 10, "bold"), spacing1=26)
        text.tag_configure("tip", foreground=MUTED, lmargin1=0, lmargin2=16, tabs=("16",), spacing1=8)

        for number, (step, detail) in enumerate(guide["steps"], start=1):
            text.insert("end", f"{number}\t", ("step", "number"))
            text.insert("end", step, "step")
            if detail:
                text.insert("end", "\n" + detail, "detail")
            text.insert("end", "\n")
        text.insert("end", "Good to know\n", "heading")
        for tip in guide["tips"]:
            text.insert("end", "\u2022\t" + tip + "\n", "tip")
        text.configure(state="disabled")


class Tray:
    def __init__(self, on_open: Callable[[], None], on_exit: Callable[[], None]):
        self.on_open = on_open
        self.on_exit = on_exit
        self.ok = False
        self.window = None
        self.ready = threading.Event()
        threading.Thread(target=self.run, daemon=True).start()
        self.ready.wait(3)

    def remove(self):
        if self.window:
            self.post(self.window, 0x0010, 0, 0)

    def run(self):
        try:
            self.loop()
        except Exception:
            log_error(f"tray failed\n{traceback.format_exc()}")
        finally:
            self.ready.set()

    def loop(self):
        import ctypes
        from ctypes import wintypes as w

        user32 = ctypes.WinDLL("user32")
        shell32 = ctypes.WinDLL("shell32")
        kernel32 = ctypes.WinDLL("kernel32")
        procedure_type = ctypes.WINFUNCTYPE(w.LPARAM, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

        class WindowClass(ctypes.Structure):
            _fields_ = [
                ("style", w.UINT), ("procedure", procedure_type), ("class_extra", ctypes.c_int),
                ("window_extra", ctypes.c_int), ("instance", w.HINSTANCE), ("icon", w.HICON),
                ("cursor", w.HANDLE), ("background", w.HBRUSH), ("menu", w.LPCWSTR), ("name", w.LPCWSTR),
            ]

        class IconData(ctypes.Structure):
            _fields_ = [
                ("size", w.DWORD), ("window", w.HWND), ("id", w.UINT), ("flags", w.UINT),
                ("message", w.UINT), ("icon", w.HICON), ("tip", w.WCHAR * 128), ("state", w.DWORD),
                ("state_mask", w.DWORD), ("info", w.WCHAR * 256), ("version", w.UINT),
                ("info_title", w.WCHAR * 64), ("info_flags", w.DWORD), ("guid", ctypes.c_byte * 16),
                ("balloon_icon", w.HICON),
            ]

        def declare(function, result, *arguments):
            function.restype = result
            function.argtypes = arguments
            return function

        default = declare(user32.DefWindowProcW, w.LPARAM, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        module = declare(kernel32.GetModuleHandleW, w.HMODULE, w.LPCWSTR)(None)
        register = declare(user32.RegisterClassW, w.ATOM, ctypes.POINTER(WindowClass))
        create = declare(
            user32.CreateWindowExW, w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID,
        )
        notify_icon = declare(shell32.Shell_NotifyIconW, w.BOOL, w.DWORD, ctypes.POINTER(IconData))
        extract = declare(shell32.ExtractIconW, w.HICON, w.HINSTANCE, w.LPCWSTR, w.UINT)
        load = declare(user32.LoadIconW, w.HICON, w.HINSTANCE, w.LPVOID)
        new_menu = declare(user32.CreatePopupMenu, w.HMENU)
        add_item = declare(user32.AppendMenuW, w.BOOL, w.HMENU, w.UINT, ctypes.c_size_t, w.LPCWSTR)
        track = declare(
            user32.TrackPopupMenu, ctypes.c_int, w.HMENU, w.UINT, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, w.HWND, w.LPVOID,
        )
        destroy_menu = declare(user32.DestroyMenu, w.BOOL, w.HMENU)
        cursor = declare(user32.GetCursorPos, w.BOOL, ctypes.POINTER(w.POINT))
        foreground = declare(user32.SetForegroundWindow, w.BOOL, w.HWND)
        destroy = declare(user32.DestroyWindow, w.BOOL, w.HWND)
        quit_loop = declare(user32.PostQuitMessage, None, ctypes.c_int)
        get = declare(user32.GetMessageW, w.BOOL, ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
        dispatch = declare(user32.DispatchMessageW, w.LPARAM, ctypes.POINTER(w.MSG))
        self.post = declare(user32.PostMessageW, w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        data = IconData()

        def show_menu(window):
            menu = new_menu()
            add_item(menu, 0, 1, "Open")
            add_item(menu, 0, 2, "Exit")
            point = w.POINT()
            cursor(ctypes.byref(point))
            foreground(window)
            choice = track(menu, 0x0100 | 0x0002, point.x, point.y, 0, window, None)
            destroy_menu(menu)
            if choice == 1:
                self.on_open()
            elif choice == 2:
                self.on_exit()

        def handle(window, message, wparam, lparam):
            if message == 0x0401:
                if lparam in (0x0202, 0x0203):
                    self.on_open()
                elif lparam == 0x0205:
                    show_menu(window)
                return 0
            if message == 0x0010:
                notify_icon(2, ctypes.byref(data))
                destroy(window)
                return 0
            if message == 0x0002:
                quit_loop(0)
                return 0
            return default(window, message, wparam, lparam)

        window_class = WindowClass()
        window_class.procedure = procedure_type(handle)
        window_class.instance = module
        window_class.name = f"AssetReuploaderTray{id(self)}"
        register(ctypes.byref(window_class))
        self.window = create(0, window_class.name, "", 0, 0, 0, 0, 0, None, None, module, None)

        icon = extract(module, sys.executable, 0)
        data.size = ctypes.sizeof(IconData)
        data.window = self.window
        data.id = 1
        data.flags = 1 | 2 | 4
        data.message = 0x0401
        data.icon = icon if icon and icon > 1 else load(None, 32512)
        data.tip = "Asset Reuploader"
        self.ok = bool(self.window and notify_icon(0, ctypes.byref(data)))
        self.ready.set()
        if not self.ok:
            return

        message = w.MSG()
        while get(ctypes.byref(message), None, 0, 0) > 0:
            dispatch(ctypes.byref(message))


def check_box(parent, text: str, variable: tk.BooleanVar, command: Optional[Callable[[], None]] = None):
    return tk.Checkbutton(
        parent,
        text=text,
        variable=variable,
        command=command,
        bg=BG,
        fg=TEXT,
        activebackground=BG,
        activeforeground=TEXT,
        selectcolor=PANEL,
        highlightthickness=0,
        bd=0,
        font=(FONT, 10, "bold"),
        cursor="hand2",
    )


class SetupWindow:
    STATUS = {
        "idle": ("Not running", MUTED),
        "checking": ("Checking", WARN),
        "starting": ("Starting", WARN),
        "running": ("Running", GOOD),
    }

    def __init__(self, root: tk.Tk):
        self.root = root
        self.events: "queue.Queue[Tuple[str, str]]" = queue.Queue()
        self.client: Optional[RobloxClient] = None
        self.server: Optional[HTTPServer] = None
        self.phase = "idle"
        self.index = 0

        load_config()
        self.port = int(config_data.get("port", "38073"))
        sys.stdout = sys.stderr = LogRelay(record)
        self.total = self.done = self.failed = 0
        self.batch_started = 0.0
        self.batch_running = False
        self.quota_note = ""
        self.tray: Optional[Tray] = None
        self.reasons: List[str] = []

        self.cookie = tk.StringVar(value=load_secret(COOKIE_FILE))
        self.api_key = tk.StringVar(value=config_data.get("api_key", ""))
        self.mode = tk.StringVar(value="smart")
        self.fast = tk.BooleanVar(value=config_data.get("fast") == "1")
        self.remember = tk.BooleanVar(value=config_data.get("remember") != "0")

        root.title("Asset Reuploader")
        root.configure(bg=BG)
        root.resizable(False, False)
        apply_icon(root)
        root.protocol("WM_DELETE_WINDOW", self.close)
        place_window(root, 560, 540)

        self.stepper = Stepper(root, 4)
        self.stepper.pack(anchor="w", padx=32, pady=(28, 0))
        self.footer = tk.Frame(root, bg=BG, height=38)
        self.footer.pack_propagate(False)
        self.footer.pack(side="bottom", fill="x", padx=32, pady=(0, 26))
        self.body = tk.Frame(root, bg=BG)
        self.body.pack(fill="both", expand=True, padx=32, pady=(26, 14))

        self.back = Button(self.footer, "Back", self.go_back, primary=False, width=88)
        self.forward = Button(self.footer, "Continue", self.go_forward)
        self.forward.pack(side="right")
        text_label(self.footer, f"v{cached_version()}", 9, MUTED).place(relx=0.5, rely=0.5, anchor="center")

        self.pages = [self.cookie_page(), self.key_page(), self.mode_page(), self.run_page()]
        self.show(0)
        state.listener = lambda kind, value: self.events.put((kind, value))
        self.poll()
        threading.Thread(target=self.look_for_update, daemon=True).start()

    def cookie_page(self) -> tk.Frame:
        page = tk.Frame(self.body, bg=BG)
        page_heading(
            page,
            "Roblox account",
            "Paste your .ROBLOSECURITY cookie. It is only ever sent to Roblox.",
        )
        self.cookie_field = Field(page, self.cookie)
        self.cookie_field.pack(fill="x", pady=(24, 0))
        row = tk.Frame(page, bg=BG)
        row.pack(fill="x", pady=(10, 0))
        Button(row, "Tutorial", lambda: Guide(self.root, COOKIE_GUIDE), primary=False, width=92, height=32).pack(side="right")
        self.cookie_note = text_label(row, "", 9, BAD, wraplength=CONTENT_WIDTH - 110)
        self.cookie_note.pack(side="left", fill="x", expand=True)
        self.remember_box(page)
        return page

    def key_page(self) -> tk.Frame:
        page = tk.Frame(self.body, bg=BG)
        page_heading(
            page,
            "Open Cloud API key",
            "Create a key that has Assets read and write permission, then paste it below.",
        )
        link = text_label(page, "Open the credentials page", 9, ACCENT, cursor="hand2")
        link.pack(fill="x", pady=(10, 0))
        link.bind("<Button-1>", lambda e: webbrowser.open(CREDENTIALS_URL))
        self.key_field = Field(page, self.api_key)
        self.key_field.pack(fill="x", pady=(14, 0))
        row = tk.Frame(page, bg=BG)
        row.pack(fill="x", pady=(10, 0))
        Button(row, "Tutorial", lambda: Guide(self.root, API_GUIDE), primary=False, width=92, height=32).pack(side="right")
        self.key_note = text_label(row, "", 9, BAD, wraplength=CONTENT_WIDTH - 110)
        self.key_note.pack(side="left", fill="x", expand=True)
        self.remember_box(page)
        return page

    def remember_box(self, page: tk.Frame):
        check_box(page, "Remember my information", self.remember, self.remember_changed).pack(
            anchor="w", pady=(16, 0)
        )

    def remember_changed(self):
        config_data["remember"] = "1" if self.remember.get() else "0"
        if not self.remember.get():
            forget_secrets()
        save_config()

    def mode_page(self) -> tk.Frame:
        page = tk.Frame(self.body, bg=BG)
        page_heading(
            page,
            "Search mode",
            "Some assets only download from the game they belong to. "
            "Pick how places are tried.",
        )
        for value, title, detail in SEARCH_CHOICES:
            Choice(page, value, title, detail, self.mode).pack(fill="x", pady=(14, 0))
        check_box(page, f"Fast mode: reupload {FAST_WORKERS} assets at the same time", self.fast).pack(
            anchor="w", pady=(18, 0)
        )
        text_label(
            page,
            "Much quicker for large batches. Roblox may rate limit it, then it waits and retries.",
            9,
            MUTED,
            wraplength=CONTENT_WIDTH,
        ).pack(fill="x", pady=(4, 0))
        return page

    def run_page(self) -> tk.Frame:
        page = tk.Frame(self.body, bg=BG)
        row = tk.Frame(page, bg=BG)
        row.pack(fill="x")
        self.dot = tk.Canvas(row, width=10, height=10, bg=BG, highlightthickness=0)
        self.dot.pack(side="left", pady=(4, 0))
        self.status = text_label(row, "", 13, weight="bold")
        self.status.pack(side="left", padx=(10, 0))
        self.address = text_label(page, "", 9, MUTED)
        self.address.pack(fill="x", pady=(4, 8))
        self.headline = text_label(page, "Waiting for Roblox Studio", 18, weight="bold")
        self.headline.pack(fill="x")
        under = tk.Frame(page, bg=BG)
        under.pack(fill="x", pady=(2, 8))
        self.summary = text_label(under, "Press Reupload in the plugin.", 10, MUTED)
        self.summary.pack(side="left")
        self.log_link = text_label(under, "Open error log", 9, ACCENT, cursor="hand2")
        self.log_link.bind("<Button-1>", lambda e: open_file(ERROR_LOG))
        self.assets = AssetList(page)
        self.assets.pack(fill="both", expand=True)
        return page

    def show(self, index: int):
        self.index = index
        for page in self.pages:
            page.pack_forget()
        self.pages[index].pack(fill="both", expand=True)
        self.stepper.set(index)
        self.refresh()
        if index == 0:
            self.cookie_field.focus()
        elif index == 1:
            self.key_field.focus()

    def refresh(self):
        busy = self.phase in ("checking", "starting")
        label = "Start" if self.index >= 2 else "Continue"
        self.forward.update_state(label, not busy)
        if self.index == 3 and self.phase != "idle":
            self.forward.pack_forget()
        elif not self.forward.winfo_manager():
            self.forward.pack(side="right")

        wants_back = self.index in (1, 2) or (self.index == 3 and self.phase == "idle")
        if wants_back and not self.back.winfo_manager():
            self.back.pack(side="left")
        elif not wants_back and self.back.winfo_manager():
            self.back.pack_forget()
        self.back.update_state(enabled=not busy)

        text, color = self.STATUS[self.phase]
        self.status.configure(text=text)
        self.dot.delete("all")
        self.dot.create_oval(1, 1, 9, 9, fill=color, outline=color)
        self.address.configure(text=f"localhost:{self.port}" if self.phase == "running" else "")

    def set_phase(self, phase: str):
        self.phase = phase
        self.refresh()

    def go_back(self):
        self.show(self.index - 1)

    def go_forward(self):
        if self.index == 0:
            if not self.cookie.get().strip():
                self.cookie_note.configure(text="Enter your cookie to continue.")
                return
            self.cookie_note.configure(text="")
            self.show(1)
        elif self.index == 1:
            if not self.api_key.get().strip():
                self.key_note.configure(text="Enter your API key to continue.")
                return
            self.key_note.configure(text="")
            self.check_credentials()
        elif self.index == 2:
            self.start_server()
        else:
            self.start_server()

    def check_credentials(self):
        self.set_phase("checking")
        self.forward.update_state("Checking...", False)
        threading.Thread(
            target=self.check_worker,
            args=(self.cookie.get().strip(), self.api_key.get().strip(), self.remember.get()),
            daemon=True,
        ).start()

    def check_worker(self, cookie: str, key: str, remember: bool):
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
        if remember:
            store_secret(COOKIE_FILE, cookie)
            store_secret(KEY_FILE, key)
        else:
            forget_secrets()
        save_config()
        self.events.put(("accepted", ""))

    def start_server(self):
        global SEARCH_MODE, FAST_MODE
        SEARCH_MODE = self.mode.get()
        FAST_MODE = self.fast.get()
        config_data["fast"] = "1" if FAST_MODE else "0"
        save_config()
        self.set_phase("starting")
        self.show(3)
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

    def offer_update(self, version: str):
        Prompt(
            self.root,
            "This plugin is not up to date. Do you want to update it?",
            f"Installed {cached_version()}, available {version}.",
            [("No", False, None), ("Yes", True, self.start_update)],
        )

    def start_update(self):
        if state.busy:
            Prompt(self.root, "A reupload is still running.", "Update once it finishes.", [("OK", True, None)])
            return
        try:
            updater = launch_updater()
        except Exception as e:
            self.update_failed(str(e))
            return
        waiting = Prompt(
            self.root,
            "Updating...",
            "Opening the update window. This program will close by itself.",
            [],
        )
        self.await_updater(updater, waiting, time.time() + 30)

    def await_updater(self, updater: subprocess.Popen, waiting: tk.Toplevel, deadline: float):
        code = updater.poll()
        if os.path.exists(READY_FILE):
            self.root.destroy()
        elif code is not None:
            waiting.destroy()
            self.update_failed(
                f"The updater closed right away (code {code}). "
                f"Details: {data_path('crash.log')}"
            )
        elif time.time() > deadline:
            self.root.destroy()
        else:
            self.root.after(200, self.await_updater, updater, waiting, deadline)

    def update_failed(self, detail: str):
        Prompt(self.root, "The update could not start.", detail, [("OK", True, None)])

    def batch_event(self, kind: str, value: Any):
        if kind == "rate_limited":
            self.assets.limited_until = max(self.assets.limited_until, value)
            return
        if kind == "quota":
            left, over = value
            self.quota_note = f"{left} audio uploads left" + (f", {over} won't fit" if over else "")
            self.show_counter(False, "")
            return
        if kind == "batch_start":
            self.batch_running = True
            self.quota_note = ""
            self.assets.limited_until = 0.0
            self.total, self.done, self.failed = value, 0, 0
            self.batch_started = time.time()
            self.reasons = []
            self.assets.clear()
            self.log_link.pack_forget()
        elif kind == "asset_start":
            self.assets.start(value)
        elif kind == "asset_done":
            asset_id, ok, reason, path = value
            self.assets.finish(asset_id, ok, path)
            self.done += 1
            if not ok:
                self.failed += 1
                self.reasons.append(reason)
        if kind == "batch_end":
            self.batch_running = False
            self.assets.limited_until = 0.0
        self.show_counter(kind == "batch_end", value if kind == "batch_end" else "")

    def show_wait(self):
        if not self.batch_running or not self.assets.limited_until:
            return
        left = self.assets.limited_until - time.time()
        if left > 0:
            self.summary.configure(
                text=f"Roblox is limiting requests  \u00b7  retrying in {math.ceil(left)} s", fg=WARN
            )
        else:
            self.assets.limited_until = 0.0
            self.assets.dirty = True
            self.show_counter(False, "")

    def show_counter(self, ended: bool, stopped: str):
        uploaded = self.done - self.failed
        if not ended:
            headline = f"{self.done} / {self.total}"
            parts = [f"{self.failed} failed"] if self.failed else []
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
            summary = stopped or (failures if self.failed else "All done")
        else:
            headline = "Nothing was uploaded"
            common = max(set(self.reasons), key=self.reasons.count) if self.reasons else ""
            summary = stopped or common
        self.headline.configure(text=headline)
        self.summary.configure(text=summary, fg=MUTED)
        if ended and (self.failed or stopped):
            self.log_link.pack(side="right")
        if ended and time.time() - self.batch_started > NOTIFY_AFTER:
            notify(headline, summary)

    def poll(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind in ("batch_start", "asset_start", "asset_done", "batch_end", "rate_limited", "quota"):
                    self.batch_event(kind, value)
                elif kind == "tray_open":
                    self.restore()
                elif kind == "tray_exit":
                    self.restore()
                    self.quit_app()
                elif kind == "accepted":
                    self.set_phase("idle")
                    self.show(2)
                elif kind == "rejected":
                    self.set_phase("idle")
                    self.cookie_note.configure(text=value)
                    self.show(0)
                elif kind == "running":
                    self.set_phase("running")
                elif kind == "stopped":
                    self.server = None
                    self.set_phase("idle")
                    self.headline.configure(text="Could not start")
                    self.summary.configure(text=value)
                elif kind == "update_found":
                    self.offer_update(value)
        except queue.Empty:
            pass
        self.show_wait()
        self.root.after(100, self.poll)

    def close(self):
        if self.phase == "running" and os.name == "nt":
            tray = Tray(lambda: self.events.put(("tray_open", "")), lambda: self.events.put(("tray_exit", "")))
            if tray.ok:
                self.tray = tray
                self.root.withdraw()
                notify("Asset Reuploader", "Still running in the system tray.")
                return
        self.quit_app()

    def restore(self):
        if self.tray:
            self.tray.remove()
            self.tray = None
        self.root.deiconify()
        self.root.lift()

    def quit_app(self):
        if not state.busy:
            self.root.destroy()
            return
        Prompt(
            self.root,
            "A reupload is still running.",
            "Closing now stops it.",
            [("Keep going", True, None), ("Close", False, lambda: os._exit(0))],
        )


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
            color = MUTED if done else TEXT if active else "#5b606b"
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
        place_window(root, 520, 470)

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
        self.counter = text_label(frame, "", 9, MUTED)
        self.counter.pack(fill="x", pady=(10, 0))
        self.activity = text_label(frame, "", 9, TEXT, wraplength=PROGRESS_WIDTH)
        self.activity.pack(fill="x", pady=(8, 0))
        self.note = text_label(frame, "", 9, MUTED, wraplength=PROGRESS_WIDTH)
        self.note.pack(fill="x", pady=(10, 0))

        self.action = Button(frame, "Working", self.on_action, width=200)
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


def run_installer(mode: str):
    root = tk.Tk()
    InstallWindow(root, mode, plan(mode))
    if mode == "update":
        bring_to_front(root)
        root.update()
        with open(data_path(os.path.basename(READY_FILE)), "w", encoding="utf-8") as f:
            f.write("ready\n")
    root.mainloop()


def run_app():
    root = tk.Tk()
    SetupWindow(root)
    root.mainloop()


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
    options = parser.parse_args()
    try:
        if options.mode:
            run_installer(options.mode)
        else:
            run_app()
    except Exception:
        report_crash()


if __name__ == "__main__":
    main()
