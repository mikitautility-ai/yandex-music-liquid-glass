# -*- coding: utf-8 -*-
"""
Yandex Music API client (stdlib-only urllib) for:
- Real liked-tracks library sync (fixes SMTC like state mismatch)
- Idempotent Like / Unlike & Dislike actions
- Synchronized LRC lyrics fetching (/tracks/{id}/lyrics with HMAC-SHA256 sign)
- User playlists list & quick "Add current track to playlist"
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Optional

from PyQt6.QtCore import QObject, pyqtSignal

YM_API_BASE = "https://api.music.yandex.net"
YM_OAUTH_URL = (
    "https://oauth.yandex.ru/authorize?"
    "response_type=token&client_id=23cabbbdc6cd418abb4b39c32c41195d"
)
# Official Yandex Music client HMAC signing key for /tracks/{id}/lyrics
_LYRICS_SIGN_KEY = b"p93jhgh689SBReK6ghtw62"


def norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def extract_token_from_input(raw: str) -> str:
    """Accept either a bare OAuth token or the full redirect URL containing access_token=..."""
    text = (raw or "").strip()
    m = re.search(r"access_token=([^&\s#]+)", text)
    if m:
        return m.group(1).strip()
    return text


def parse_lrc(lrc_text: str) -> list[tuple[float, str]]:
    """Parse LRC timestamped lyrics '[mm:ss.xx] line' into sorted (seconds, text) tuples."""
    lines: list[tuple[float, str]] = []
    ts_re = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]")
    for raw_line in (lrc_text or "").splitlines():
        tags = ts_re.findall(raw_line)
        if not tags:
            continue
        lyric = ts_re.sub("", raw_line).strip()
        for mins_s, secs_s in tags:
            sec = int(mins_s) * 60.0 + float(secs_s)
            lines.append((sec, lyric))
    lines.sort(key=lambda item: item[0])
    return lines


class YandexMusicApiClient(QObject):
    """Thread-safe Yandex Music API client for likes, dislikes, synced lyrics, and playlists."""

    synced = pyqtSignal(str)
    likes_updated = pyqtSignal()             # lightweight incremental likes refresh
    lyrics_ready = pyqtSignal(str, object)   # (track_key, list[(sec, line)])
    toast_message = pyqtSignal(str)          # brief user feedback (e.g. "Добавлено в плейлист")

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._token: str = ""
        self._uid: Optional[int] = None
        self._login: str = ""
        self._connected: bool = False
        self._status_text: str = "не подключена"
        self._likes_revision: Optional[int] = None
        self._poll_inflight: bool = False

        # Track-ID index: tid -> (tid, aid, exact_keys, loose_keys)
        self._liked_by_id: dict[str, tuple[str, str, list[tuple[str, str]], list[tuple[str, str]]]] = {}
        # Maps: (norm_artist, norm_title) -> (track_id, album_id)
        self._liked_exact: dict[tuple[str, str], tuple[str, str]] = {}
        self._liked_loose: dict[tuple[str, str], tuple[str, str]] = {}
        self._track_cache: dict[tuple[str, str], tuple[str, str]] = {}
        self._lyrics_cache: dict[str, list[tuple[float, str]]] = {}
        self._lyrics_inflight: set[str] = set()
        # User playlists: list[(kind, title)]
        self._playlists: list[tuple[int, str]] = []

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    @property
    def status_text(self) -> str:
        with self._lock:
            return self._status_text

    def get_playlists(self) -> list[tuple[int, str]]:
        with self._lock:
            return list(self._playlists)

    def set_token_and_sync(self, token: str) -> None:
        clean = extract_token_from_input(token)
        with self._lock:
            self._token = clean
            if not clean:
                self._connected = False
                self._uid = None
                self._login = ""
                self._likes_revision = None
                self._liked_by_id.clear()
                self._liked_exact.clear()
                self._liked_loose.clear()
                self._playlists.clear()
                self._status_text = "не подключена"
                self.synced.emit(self._status_text)
                return
            self._status_text = "синхронизация..."
        threading.Thread(target=self._sync_worker, args=(clean,), daemon=True).start()

    @staticmethod
    def _index_track_entry(
        tr: dict,
    ) -> Optional[tuple[str, str, list[tuple[str, str]], list[tuple[str, str]]]]:
        tid = str(tr.get("id") or "")
        title = norm_text(tr.get("title") or "")
        if not title or not tid:
            return None
        albums = tr.get("albums") or []
        aid = str(albums[0].get("id") or "") if albums else ""
        version = norm_text(tr.get("version") or "")
        full_title = f"{title} ({version})" if version else title
        artists_list = [
            norm_text(a.get("name") or "")
            for a in (tr.get("artists") or [])
            if a.get("name")
        ]
        artists_joined = ", ".join(artists_list)
        first_artist = artists_list[0] if artists_list else ""
        exact_keys: list[tuple[str, str]] = []
        loose_keys: list[tuple[str, str]] = []
        for t_var in {title, full_title}:
            exact_keys.append((artists_joined, t_var))
            if first_artist:
                loose_keys.append((first_artist, t_var))
        return (tid, aid, exact_keys, loose_keys)

    def _rebuild_liked_maps_locked(self) -> None:
        exact: dict[tuple[str, str], tuple[str, str]] = {}
        loose: dict[tuple[str, str], tuple[str, str]] = {}
        for tid, aid, exact_keys, loose_keys in self._liked_by_id.values():
            pair = (tid, aid)
            for k in exact_keys:
                exact[k] = pair
            for k in loose_keys:
                loose[k] = pair
        self._liked_exact = exact
        self._liked_loose = loose

    def _api_request(
        self, path: str, token: str, post_data: Optional[dict] = None, timeout: int = 12
    ) -> dict:
        url = f"{YM_API_BASE}{path}"
        headers = {
            "Authorization": f"OAuth {token}",
            "Accept": "application/json",
            "User-Agent": "Yandex-Music-API",
            "X-Yandex-Music-Client": "YandexMusicAndroid/24023621",
        }
        data_bytes = None
        if post_data is not None:
            data_bytes = urllib.parse.urlencode(post_data).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=data_bytes, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _sync_worker(self, token: str) -> None:
        try:
            status = self._api_request("/account/status", token)
            account = (status.get("result") or {}).get("account") or {}
            uid = account.get("uid")
            login = account.get("login") or str(uid or "")
            if not uid:
                raise ValueError("Токен недействителен")

            # 1. Fetch all liked track IDs
            likes_resp = self._api_request(f"/users/{uid}/likes/tracks", token)
            library = (likes_resp.get("result") or {}).get("library") or {}
            rev = library.get("revision")
            track_refs = library.get("tracks") or []
            ids = [str(t["id"]) for t in track_refs if t.get("id")]

            liked_by_id: dict[str, tuple[str, str, list[tuple[str, str]], list[tuple[str, str]]]] = {}

            for i in range(0, len(ids), 400):
                chunk = ids[i : i + 400]
                tr_resp = self._api_request("/tracks", token, {"track-ids": ",".join(chunk)})
                for tr in tr_resp.get("result") or []:
                    entry = self._index_track_entry(tr)
                    if entry:
                        liked_by_id[entry[0]] = entry

            # 2. Fetch user's custom playlists
            playlists: list[tuple[int, str]] = []
            try:
                pl_resp = self._api_request(f"/users/{uid}/playlists/list", token)
                for pl in pl_resp.get("result") or []:
                    kind = pl.get("kind")
                    ptitle = (pl.get("title") or "").strip()
                    if isinstance(kind, int) and ptitle:
                        playlists.append((kind, ptitle))
            except Exception:
                pass

            with self._lock:
                if self._token != token:
                    return
                self._uid = int(uid)
                self._login = login
                self._connected = True
                self._likes_revision = rev if isinstance(rev, int) else None
                self._liked_by_id = liked_by_id
                self._rebuild_liked_maps_locked()
                self._playlists = playlists
                self._status_text = f"подключена ({login}, {len(ids)} ♥)"
                msg = self._status_text
            self.synced.emit(msg)
        except Exception as exc:
            with self._lock:
                self._connected = False
                self._status_text = f"ошибка: {exc}"
                msg = self._status_text
            self.synced.emit(msg)

    def poll_likes_async(self) -> None:
        """Lightweight incremental poll for likes changed in Yandex Music desktop/mobile."""
        with self._lock:
            if not self._connected or not self._uid or not self._token or self._poll_inflight:
                return
            self._poll_inflight = True
            uid, token = self._uid, self._token
        threading.Thread(target=self._poll_likes_worker, args=(uid, token), daemon=True).start()

    def _poll_likes_worker(self, uid: int, token: str) -> None:
        changed = False
        try:
            likes_resp = self._api_request(f"/users/{uid}/likes/tracks", token, timeout=6)
            library = (likes_resp.get("result") or {}).get("library") or {}
            rev = library.get("revision")
            track_refs = library.get("tracks") or []
            current_ids = {str(t["id"]) for t in track_refs if t.get("id")}

            with self._lock:
                if self._token != token:
                    return
                known_ids = set(self._liked_by_id.keys())
                if (
                    isinstance(rev, int)
                    and rev == self._likes_revision
                    and current_ids == known_ids
                ):
                    return
                removed_ids = known_ids - current_ids
                added_ids = list(current_ids - known_ids)

            new_entries: list[tuple[str, str, list[tuple[str, str]], list[tuple[str, str]]]] = []
            for i in range(0, len(added_ids), 400):
                chunk = added_ids[i : i + 400]
                tr_resp = self._api_request("/tracks", token, {"track-ids": ",".join(chunk)}, timeout=8)
                for tr in tr_resp.get("result") or []:
                    entry = self._index_track_entry(tr)
                    if entry:
                        new_entries.append(entry)

            with self._lock:
                if self._token != token:
                    return
                for rid in removed_ids:
                    self._liked_by_id.pop(rid, None)
                for entry in new_entries:
                    self._liked_by_id[entry[0]] = entry
                if removed_ids or new_entries:
                    self._rebuild_liked_maps_locked()
                    changed = True
                if isinstance(rev, int):
                    self._likes_revision = rev
                self._status_text = f"подключена ({self._login}, {len(current_ids)} ♥)"
        except Exception:
            pass
        finally:
            with self._lock:
                self._poll_inflight = False
        if changed:
            self.likes_updated.emit()

    def _lookup_liked_pair(self, artist: str, title: str) -> Optional[tuple[str, str]]:
        na = norm_text(artist)
        nt = norm_text(title)
        if not nt:
            return None
        first_a = na.split(",")[0].strip() if na else ""
        with self._lock:
            if not self._connected:
                return None
            pair = self._liked_exact.get((na, nt))
            if pair:
                return pair
            if first_a:
                pair = self._liked_loose.get((first_a, nt))
                if pair:
                    return pair
            nt_base = re.sub(r"\s*\([^)]*\)\s*$", "", nt).strip()
            if nt_base and first_a:
                pair = self._liked_loose.get((first_a, nt_base))
                if pair:
                    return pair
            return None

    def is_track_liked(self, artist: str, title: str) -> Optional[bool]:
        with self._lock:
            if not self._connected:
                return None
        return self._lookup_liked_pair(artist, title) is not None

    def _resolve_track_pair(self, artist: str, title: str, token: str) -> Optional[tuple[str, str]]:
        pair = self._lookup_liked_pair(artist, title)
        if pair and pair[0] != "local":
            return pair
        key = (norm_text(artist), norm_text(title))
        with self._lock:
            cached = self._track_cache.get(key)
        if cached:
            return cached

        q = urllib.parse.quote(f"{artist} {title}".strip())
        sr = self._api_request(f"/search?type=track&page=0&text={q}", token)
        results = (((sr.get("result") or {}).get("tracks") or {}).get("results")) or []
        if not results:
            return None
        best = results[0]
        tid = str(best.get("id") or "")
        albums = best.get("albums") or []
        aid = str(albums[0].get("id") or "") if albums else ""
        if not tid:
            return None
        with self._lock:
            self._track_cache[key] = (tid, aid)
        return (tid, aid)

    def _set_liked_local(
        self,
        artist: str,
        title: str,
        liked: bool,
        pair: tuple[str, str],
        revision: Optional[int] = None,
    ) -> None:
        na = norm_text(artist)
        nt = norm_text(title)
        first_a = na.split(",")[0].strip() if na else ""
        tid, aid = pair
        with self._lock:
            if liked:
                exact_keys = [(na, nt)]
                loose_keys = [(first_a, nt)] if first_a else []
                nt_base = re.sub(r"\s*\([^)]*\)\s*$", "", nt).strip()
                if nt_base and nt_base != nt:
                    exact_keys.append((na, nt_base))
                    if first_a:
                        loose_keys.append((first_a, nt_base))
                self._liked_by_id[tid] = (tid, aid, exact_keys, loose_keys)
            else:
                self._liked_by_id.pop(tid, None)
            self._rebuild_liked_maps_locked()
            if isinstance(revision, int):
                self._likes_revision = revision
            self._status_text = f"подключена ({self._login}, {len(self._liked_by_id)} ♥)"

    def set_like(self, artist: str, title: str, want_liked: bool) -> bool:
        with self._lock:
            if not self._connected or not self._uid or not self._token:
                return False
            token, uid = self._token, self._uid
        try:
            pair = self._resolve_track_pair(artist, title, token)
            if not pair:
                return False
            tid = pair[0]
            if want_liked:
                resp = self._api_request(f"/users/{uid}/likes/tracks/add-multiple", token, {"track-ids": tid})
            else:
                resp = self._api_request(f"/users/{uid}/likes/tracks/remove", token, {"track-ids": tid})
            rev = (resp.get("result") or {}).get("revision") if isinstance(resp, dict) else None
            self._set_liked_local(artist, title, want_liked, pair, rev if isinstance(rev, int) else None)
            return True
        except Exception:
            return False

    def dislike_track(self, artist: str, title: str) -> bool:
        with self._lock:
            if not self._connected or not self._uid or not self._token:
                return False
            token, uid = self._token, self._uid
        try:
            pair = self._resolve_track_pair(artist, title, token)
            if not pair:
                return False
            self._api_request(f"/users/{uid}/dislikes/tracks/add-multiple", token, {"track-ids": pair[0]})
            self._set_liked_local(artist, title, False, pair)
            return True
        except Exception:
            return False

    def add_track_to_playlist_async(self, kind: int, playlist_title: str, artist: str, title: str) -> None:
        threading.Thread(
            target=self._add_to_playlist_worker,
            args=(kind, playlist_title, artist, title),
            daemon=True,
        ).start()

    def _add_to_playlist_worker(self, kind: int, playlist_title: str, artist: str, title: str) -> None:
        with self._lock:
            if not self._connected or not self._uid or not self._token:
                return
            token, uid = self._token, self._uid
        try:
            pair = self._resolve_track_pair(artist, title, token)
            if not pair or not pair[0]:
                self.toast_message.emit("Трек не найден в каталоге")
                return
            tid, aid = pair
            pl_info = self._api_request(f"/users/{uid}/playlists/{kind}", token)
            rev = (pl_info.get("result") or {}).get("revision", 1)
            track_obj = {"id": tid}
            if aid:
                track_obj["albumId"] = aid
            diff = json.dumps([{"op": "insert", "at": 0, "tracks": [track_obj]}])
            self._api_request(
                f"/users/{uid}/playlists/{kind}/change",
                token,
                {"diff": diff, "revision": str(rev)},
            )
            self.toast_message.emit(f"Добавлено в «{playlist_title}»")
        except Exception:
            self.toast_message.emit("Не удалось добавить в плейлист")

    def request_lyrics_async(self, track_key: str, artist: str, title: str) -> None:
        if not track_key or not title:
            return
        with self._lock:
            if track_key in self._lyrics_cache:
                cached = self._lyrics_cache[track_key]
                self.lyrics_ready.emit(track_key, cached)
                return
            if not self._connected or not self._token or track_key in self._lyrics_inflight:
                return
            self._lyrics_inflight.add(track_key)
            token = self._token

        threading.Thread(
            target=self._fetch_lyrics_worker,
            args=(track_key, artist, title, token),
            daemon=True,
        ).start()

    def _fetch_lyrics_worker(self, track_key: str, artist: str, title: str, token: str) -> None:
        lines: list[tuple[float, str]] = []
        try:
            pair = self._resolve_track_pair(artist, title, token)
            if pair and pair[0]:
                tid = pair[0]
                ts = str(int(time.time()))
                digest = hmac.new(_LYRICS_SIGN_KEY, f"{tid}{ts}".encode("utf-8"), hashlib.sha256).digest()
                sign = urllib.parse.quote(base64.b64encode(digest).decode("ascii"), safe="")
                resp = self._api_request(
                    f"/tracks/{tid}/lyrics?format=LRC&timeStamp={ts}&sign={sign}",
                    token,
                )
                dl_url = (resp.get("result") or {}).get("downloadUrl")
                if dl_url:
                    req = urllib.request.Request(dl_url, headers={"User-Agent": "Yandex-Music-API"})
                    with urllib.request.urlopen(req, timeout=10) as r:
                        lrc_raw = r.read().decode("utf-8", errors="replace")
                    lines = parse_lrc(lrc_raw)
        except Exception:
            lines = []
        finally:
            with self._lock:
                self._lyrics_inflight.discard(track_key)
                self._lyrics_cache[track_key] = lines
            self.lyrics_ready.emit(track_key, lines)
