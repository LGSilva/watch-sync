#!/usr/bin/env python3
"""Synchronize watched and unwatched state between Plex and Jellyfin.

The first time a matched item is synchronized, watched wins so an existing
watched state is never lost. After that initialization, a small SQLite journal
records the last successfully synchronized state. Whichever server changes from
that stored state becomes authoritative for the next synchronization, allowing
both watched and unwatched changes to propagate.
"""

from __future__ import annotations

import argparse
import configparser
import logging
import os
import re
import signal
import sqlite3
import sys
import time
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Protocol

import requests
from requests.adapters import HTTPAdapter
from urllib.parse import quote

from urllib3.util.retry import Retry

APP_NAME = "pj-watch-sync"
APP_VERSION = "1.3.0"
DEFAULT_CONFIG_PATH = "/config/pj-watch-sync.conf"
DEFAULT_DATABASE_PATH = "/config/pj-watch-sync.db"
LOG = logging.getLogger(APP_NAME)
STOP_REQUESTED = False


class ConfigError(ValueError):
    """Raised when the configuration is invalid."""


@dataclass(frozen=True)
class ServerSettings:
    url: str
    token: str
    verify_ssl: bool = True
    timeout_seconds: float = 30.0


@dataclass(frozen=True)
class PlexSettings(ServerSettings):
    libraries: tuple[str, ...] = ()


@dataclass(frozen=True)
class JellyfinSettings(ServerSettings):
    user_id: str = ""


@dataclass(frozen=True)
class SyncSettings:
    interval_minutes: float = 15.0
    dry_run: bool = False
    sync_movies: bool = True
    sync_episodes: bool = True
    allow_title_fallback: bool = False
    log_level: str = "INFO"


@dataclass(frozen=True)
class StorageSettings:
    database_path: str = DEFAULT_DATABASE_PATH


@dataclass(frozen=True)
class AppConfig:
    plex: PlexSettings
    jellyfin: JellyfinSettings
    sync: SyncSettings
    storage: StorageSettings


@dataclass
class MediaItem:
    source: str
    item_id: str
    media_type: str
    title: str
    year: int | None
    watched: bool
    provider_ids: dict[str, str] = field(default_factory=dict)
    season_number: int | None = None
    episode_number: int | None = None
    series_title: str | None = None
    series_provider_ids: dict[str, str] = field(default_factory=dict)
    native: Any = None

    @property
    def display_name(self) -> str:
        if self.media_type == "episode":
            season = self.season_number if self.season_number is not None else 0
            episode = self.episode_number if self.episode_number is not None else 0
            series = self.series_title or "Unknown series"
            return f"{series} S{season:02d}E{episode:02d} - {self.title}"
        suffix = f" ({self.year})" if self.year else ""
        return f"{self.title}{suffix}"


@dataclass(frozen=True)
class StateRecord:
    pair_key: str
    plex_watched: bool
    jellyfin_watched: bool


@dataclass
class SyncResult:
    plex_items: int = 0
    jellyfin_items: int = 0
    matched: int = 0
    initialized: int = 0
    updated_plex_watched: int = 0
    updated_plex_unwatched: int = 0
    updated_jellyfin_watched: int = 0
    updated_jellyfin_unwatched: int = 0
    already_equal: int = 0
    unmatched_plex: int = 0
    ambiguous: int = 0
    conflicts: int = 0
    errors: int = 0

    @property
    def updated_plex(self) -> int:
        return self.updated_plex_watched + self.updated_plex_unwatched

    @property
    def updated_jellyfin(self) -> int:
        return self.updated_jellyfin_watched + self.updated_jellyfin_unwatched


class MediaClient(Protocol):
    def list_items(self, sync_movies: bool, sync_episodes: bool) -> list[MediaItem]: ...

    def set_watched(self, item: MediaItem, watched: bool) -> None: ...


class StateStoreProtocol(Protocol):
    def get(self, pair_key: str) -> StateRecord | None: ...

    def save(
        self,
        pair_key: str,
        plex_item: MediaItem,
        jellyfin_item: MediaItem,
        plex_watched: bool,
        jellyfin_watched: bool,
    ) -> None: ...


class MemoryStateStore:
    """In-memory journal used by tests and callers that do not pass SQLite."""

    def __init__(self) -> None:
        self.records: dict[str, StateRecord] = {}

    def get(self, pair_key: str) -> StateRecord | None:
        return self.records.get(pair_key)

    def save(
        self,
        pair_key: str,
        plex_item: MediaItem,
        jellyfin_item: MediaItem,
        plex_watched: bool,
        jellyfin_watched: bool,
    ) -> None:
        del plex_item, jellyfin_item
        self.records[pair_key] = StateRecord(
            pair_key=pair_key,
            plex_watched=plex_watched,
            jellyfin_watched=jellyfin_watched,
        )


class SQLiteStateStore:
    """Persistent synchronization journal stored outside the container."""

    def __init__(self, database_path: str | Path, read_only: bool = False):
        self.path = Path(database_path)
        self.read_only = read_only
        try:
            if read_only:
                if not self.path.is_file():
                    raise FileNotFoundError(self.path)
                database_uri = f"file:{quote(str(self.path.resolve()), safe='/:')}?mode=ro"
                self.connection = sqlite3.connect(database_uri, uri=True, timeout=30)
                self.connection.execute("PRAGMA query_only = ON")
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.connection = sqlite3.connect(self.path, timeout=30)
                self.connection.execute("PRAGMA busy_timeout = 30000")
                self.connection.execute("PRAGMA journal_mode = DELETE")
                self.connection.execute("PRAGMA synchronous = NORMAL")
                self._create_schema()
        except (OSError, sqlite3.Error) as exc:
            raise RuntimeError(
                f"Unable to open state database {self.path}: {exc}"
            ) from exc

    def _create_schema(self) -> None:
        with self.connection:
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS sync_state (
                    pair_key TEXT PRIMARY KEY,
                    media_type TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    plex_item_id TEXT NOT NULL,
                    jellyfin_item_id TEXT NOT NULL,
                    plex_watched INTEGER NOT NULL CHECK (plex_watched IN (0, 1)),
                    jellyfin_watched INTEGER NOT NULL CHECK (jellyfin_watched IN (0, 1)),
                    updated_at TEXT NOT NULL
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS app_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            self.connection.execute(
                """
                INSERT INTO app_metadata(key, value)
                VALUES('schema_version', '1')
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """
            )

    def get(self, pair_key: str) -> StateRecord | None:
        row = self.connection.execute(
            """
            SELECT pair_key, plex_watched, jellyfin_watched
            FROM sync_state
            WHERE pair_key = ?
            """,
            (pair_key,),
        ).fetchone()
        if row is None:
            return None
        return StateRecord(
            pair_key=str(row[0]),
            plex_watched=bool(row[1]),
            jellyfin_watched=bool(row[2]),
        )

    def save(
        self,
        pair_key: str,
        plex_item: MediaItem,
        jellyfin_item: MediaItem,
        plex_watched: bool,
        jellyfin_watched: bool,
    ) -> None:
        if self.read_only:
            raise RuntimeError("Cannot save to a read-only synchronization database")
        now = datetime.now(UTC).isoformat()
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO sync_state(
                    pair_key,
                    media_type,
                    display_name,
                    plex_item_id,
                    jellyfin_item_id,
                    plex_watched,
                    jellyfin_watched,
                    updated_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pair_key) DO UPDATE SET
                    media_type=excluded.media_type,
                    display_name=excluded.display_name,
                    plex_item_id=excluded.plex_item_id,
                    jellyfin_item_id=excluded.jellyfin_item_id,
                    plex_watched=excluded.plex_watched,
                    jellyfin_watched=excluded.jellyfin_watched,
                    updated_at=excluded.updated_at
                """,
                (
                    pair_key,
                    plex_item.media_type,
                    plex_item.display_name,
                    plex_item.item_id,
                    jellyfin_item.item_id,
                    int(plex_watched),
                    int(jellyfin_watched),
                    now,
                ),
            )

    def close(self) -> None:
        self.connection.close()


def parse_bool(value: str, name: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be true or false, got {value!r}")


def required(parser: configparser.ConfigParser, section: str, option: str) -> str:
    if not parser.has_section(section):
        raise ConfigError(f"Missing [{section}] section")
    value = parser.get(section, option, fallback="").strip()
    if not value:
        raise ConfigError(f"Missing required setting [{section}] {option}")
    return value


def load_config(path: str | Path) -> AppConfig:
    config_path = Path(path)
    if not config_path.is_file():
        raise ConfigError(f"Configuration file not found: {config_path}")

    parser = configparser.ConfigParser(interpolation=None)
    try:
        with config_path.open("r", encoding="utf-8") as handle:
            parser.read_file(handle)
    except (OSError, configparser.Error) as exc:
        raise ConfigError(f"Unable to read {config_path}: {exc}") from exc

    plex_libraries = tuple(
        name.strip()
        for name in parser.get("plex", "libraries", fallback="").split(",")
        if name.strip()
    )

    try:
        plex = PlexSettings(
            url=required(parser, "plex", "url").rstrip("/"),
            token=required(parser, "plex", "token"),
            libraries=plex_libraries,
            verify_ssl=parse_bool(
                parser.get("plex", "verify_ssl", fallback="true"),
                "[plex] verify_ssl",
            ),
            timeout_seconds=parser.getfloat("plex", "timeout_seconds", fallback=30.0),
        )
        jellyfin = JellyfinSettings(
            url=required(parser, "jellyfin", "url").rstrip("/"),
            token=required(parser, "jellyfin", "api_key"),
            user_id=required(parser, "jellyfin", "user_id"),
            verify_ssl=parse_bool(
                parser.get("jellyfin", "verify_ssl", fallback="true"),
                "[jellyfin] verify_ssl",
            ),
            timeout_seconds=parser.getfloat("jellyfin", "timeout_seconds", fallback=30.0),
        )
        sync = SyncSettings(
            interval_minutes=parser.getfloat("sync", "interval_minutes", fallback=15.0),
            dry_run=parse_bool(
                parser.get("sync", "dry_run", fallback="false"),
                "[sync] dry_run",
            ),
            sync_movies=parse_bool(
                parser.get("sync", "sync_movies", fallback="true"),
                "[sync] sync_movies",
            ),
            sync_episodes=parse_bool(
                parser.get("sync", "sync_episodes", fallback="true"),
                "[sync] sync_episodes",
            ),
            allow_title_fallback=parse_bool(
                parser.get("sync", "allow_title_fallback", fallback="false"),
                "[sync] allow_title_fallback",
            ),
            log_level=parser.get("sync", "log_level", fallback="INFO").strip().upper(),
        )
        database_path = os.environ.get(
            "DATABASE_PATH",
            parser.get(
                "storage",
                "database_path",
                fallback=DEFAULT_DATABASE_PATH,
            ),
        ).strip()
        storage = StorageSettings(database_path=database_path)
    except (ValueError, configparser.Error) as exc:
        if isinstance(exc, ConfigError):
            raise
        raise ConfigError(f"Invalid configuration value: {exc}") from exc

    if plex.timeout_seconds <= 0 or jellyfin.timeout_seconds <= 0:
        raise ConfigError("timeout_seconds must be greater than zero")
    if sync.interval_minutes < 0:
        raise ConfigError("interval_minutes cannot be negative")
    if not sync.sync_movies and not sync.sync_episodes:
        raise ConfigError("At least one of sync_movies or sync_episodes must be true")
    if sync.log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ConfigError(f"Unsupported log_level: {sync.log_level}")
    if not storage.database_path:
        raise ConfigError("[storage] database_path cannot be empty")

    return AppConfig(plex=plex, jellyfin=jellyfin, sync=sync, storage=storage)


def normalize_provider_ids(values: dict[str, Any] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    if not values:
        return result
    aliases = {
        "imdb": "imdb",
        "tmdb": "tmdb",
        "themoviedb": "tmdb",
        "tvdb": "tvdb",
        "thetvdb": "tvdb",
    }
    for raw_key, raw_value in values.items():
        if raw_value is None:
            continue
        key = aliases.get(str(raw_key).strip().lower())
        value = str(raw_value).strip().lower()
        if key and value:
            result[key] = value
    return result


def plex_provider_ids(item: Any) -> dict[str, str]:
    values: dict[str, str] = {}
    for guid in getattr(item, "guids", []) or []:
        raw = str(getattr(guid, "id", guid)).strip()
        match = re.match(r"^(imdb|tmdb|tvdb)://(.+)$", raw, flags=re.IGNORECASE)
        if match:
            values[match.group(1).lower()] = match.group(2).lower()
    return values


def normalize_title(value: str | None) -> str:
    text = unicodedata.normalize("NFKD", value or "")
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    return re.sub(r"\s+", " ", text)


def item_match_keys(item: MediaItem, allow_title_fallback: bool) -> list[str]:
    keys: list[str] = []
    for provider in ("imdb", "tmdb", "tvdb"):
        value = item.provider_ids.get(provider)
        if value:
            keys.append(f"{item.media_type}:id:{provider}:{value}")

    if (
        item.media_type == "episode"
        and item.season_number is not None
        and item.episode_number is not None
    ):
        for provider in ("tvdb", "tmdb", "imdb"):
            value = item.series_provider_ids.get(provider)
            if value:
                keys.append(
                    f"episode:series:{provider}:{value}:"
                    f"s{item.season_number}:e{item.episode_number}"
                )
        if allow_title_fallback and item.series_title:
            normalized = normalize_title(item.series_title)
            if normalized:
                keys.append(
                    f"episode:series-title:{normalized}:"
                    f"s{item.season_number}:e{item.episode_number}"
                )

    if item.media_type == "movie" and allow_title_fallback:
        normalized = normalize_title(item.title)
        if normalized and item.year:
            keys.append(f"movie:title:{normalized}:year:{item.year}")

    return keys


def pair_key(plex_item: MediaItem, jellyfin_item: MediaItem) -> str:
    """Return a stable key for this exact Plex/Jellyfin item pairing."""
    return (
        f"{plex_item.media_type}:"
        f"plex:{plex_item.item_id}:"
        f"jellyfin:{jellyfin_item.item_id}"
    )


class PlexClient:
    def __init__(self, settings: PlexSettings):
        try:
            from plexapi.server import PlexServer
        except ImportError as exc:
            raise RuntimeError("PlexAPI is not installed") from exc

        self.settings = settings
        session = requests.Session()
        session.verify = settings.verify_ssl
        retry = Retry(
            total=3,
            connect=3,
            read=3,
            status=3,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "PUT"}),
        )
        session.mount("http://", HTTPAdapter(max_retries=retry))
        session.mount("https://", HTTPAdapter(max_retries=retry))
        self.server = PlexServer(
            settings.url,
            settings.token,
            session=session,
            timeout=settings.timeout_seconds,
        )

    def _selected_sections(self) -> list[Any]:
        sections = self.server.library.sections()
        allowed_types = {"movie", "show"}
        sections = [section for section in sections if section.type in allowed_types]
        if self.settings.libraries:
            requested = set(self.settings.libraries)
            found = {section.title for section in sections}
            missing = sorted(requested - found)
            if missing:
                raise RuntimeError(f"Plex libraries not found: {', '.join(missing)}")
            sections = [section for section in sections if section.title in requested]
        return sections

    def list_items(self, sync_movies: bool, sync_episodes: bool) -> list[MediaItem]:
        result: list[MediaItem] = []
        for section in self._selected_sections():
            LOG.info("Reading Plex library: %s", section.title)
            if section.type == "movie" and sync_movies:
                for movie in section.all():
                    result.append(
                        MediaItem(
                            source="plex",
                            item_id=str(movie.ratingKey),
                            media_type="movie",
                            title=str(movie.title),
                            year=getattr(movie, "year", None),
                            watched=bool(
                                getattr(movie, "isPlayed", False)
                                or (getattr(movie, "viewCount", 0) or 0) > 0
                            ),
                            provider_ids=plex_provider_ids(movie),
                            native=movie,
                        )
                    )

            if section.type == "show" and sync_episodes:
                shows = section.search(libtype="show")
                show_data: dict[str, tuple[str, dict[str, str]]] = {
                    str(show.ratingKey): (str(show.title), plex_provider_ids(show))
                    for show in shows
                }
                episodes = section.search(libtype="episode")
                for episode in episodes:
                    show_title, show_ids = show_data.get(
                        str(getattr(episode, "grandparentRatingKey", "")),
                        (str(getattr(episode, "grandparentTitle", "")), {}),
                    )
                    result.append(
                        MediaItem(
                            source="plex",
                            item_id=str(episode.ratingKey),
                            media_type="episode",
                            title=str(episode.title),
                            year=getattr(episode, "year", None),
                            watched=bool(
                                getattr(episode, "isPlayed", False)
                                or (getattr(episode, "viewCount", 0) or 0) > 0
                            ),
                            provider_ids=plex_provider_ids(episode),
                            season_number=getattr(episode, "parentIndex", None),
                            episode_number=getattr(episode, "index", None),
                            series_title=show_title,
                            series_provider_ids=show_ids,
                            native=episode,
                        )
                    )
        return result

    def set_watched(self, item: MediaItem, watched: bool) -> None:
        if watched:
            item.native.markPlayed()
        else:
            item.native.markUnplayed()


class JellyfinClient:
    def __init__(self, settings: JellyfinSettings):
        self.settings = settings
        self.session = requests.Session()
        self.session.verify = settings.verify_ssl
        self.session.headers.update(
            {
                "Accept": "application/json",
                "X-Emby-Token": settings.token,
                "User-Agent": f"{APP_NAME}/{APP_VERSION}",
            }
        )
        retry = Retry(
            total=3,
            connect=3,
            read=3,
            status=3,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "POST", "DELETE"}),
        )
        self.session.mount("http://", HTTPAdapter(max_retries=retry))
        self.session.mount("https://", HTTPAdapter(max_retries=retry))
        self.user_id = self._resolve_user_id(settings.user_id)

    def _url(self, path: str) -> str:
        return f"{self.settings.url}/{path.lstrip('/')}"

    @staticmethod
    def _looks_like_user_id(value: str) -> bool:
        compact = value.replace("-", "")
        return len(compact) == 32 and all(char in "0123456789abcdefABCDEF" for char in compact)

    @staticmethod
    def _response_detail(response: requests.Response) -> str:
        try:
            payload = response.json()
            if isinstance(payload, dict):
                for key in ("Message", "message", "Error", "error", "Title", "title"):
                    value = payload.get(key)
                    if value:
                        return str(value)
                if payload:
                    return str(payload)
            elif payload:
                return str(payload)
        except (ValueError, requests.exceptions.JSONDecodeError):
            pass
        text = (response.text or "").strip()
        return text[:1000] if text else "no response body"

    def _raise_for_status(self, response: requests.Response, operation: str) -> None:
        if response.ok:
            return
        detail = self._response_detail(response)
        raise RuntimeError(
            f"Jellyfin API failed while {operation}: HTTP {response.status_code} "
            f"for {response.request.method} {response.url}: {detail}"
        )

    def _resolve_user_id(self, configured_user: str) -> str:
        configured_user = configured_user.strip()
        if self._looks_like_user_id(configured_user):
            return configured_user

        response = self.session.get(
            self._url("Users"),
            timeout=self.settings.timeout_seconds,
        )
        self._raise_for_status(response, f"resolving username {configured_user!r}")
        users = response.json()
        if not isinstance(users, list):
            raise RuntimeError("Jellyfin /Users returned an unexpected response")

        exact = [user for user in users if str(user.get("Name") or "") == configured_user]
        matches = exact or [
            user
            for user in users
            if str(user.get("Name") or "").casefold() == configured_user.casefold()
        ]
        if len(matches) != 1:
            available = ", ".join(
                sorted(str(user.get("Name")) for user in users if user.get("Name"))
            )
            if not matches:
                suffix = f" Available users: {available}" if available else ""
                raise RuntimeError(
                    f"Jellyfin username {configured_user!r} was not found.{suffix}"
                )
            raise RuntimeError(
                f"Jellyfin username {configured_user!r} matched more than one user"
            )

        resolved = str(matches[0].get("Id") or "").strip()
        if not self._looks_like_user_id(resolved):
            raise RuntimeError(
                f"Jellyfin returned an invalid user ID for {configured_user!r}: {resolved!r}"
            )
        LOG.info("Resolved Jellyfin username %r to user ID %s", configured_user, resolved)
        return resolved

    def _get_items_page(
        self, start_index: int, limit: int, include_item_types: str
    ) -> dict[str, Any]:
        # /Items with userId is the current API shape. A legacy fallback is kept
        # for older Jellyfin releases that only expose /Users/{userId}/Items.
        common_params = {
            "Recursive": "true",
            "IncludeItemTypes": include_item_types,
            "Fields": "ProviderIds",
            "EnableUserData": "true",
            "EnableTotalRecordCount": "true",
            "StartIndex": start_index,
            "Limit": limit,
        }
        response = self.session.get(
            self._url("Items"),
            params={"UserId": self.user_id, **common_params},
            timeout=self.settings.timeout_seconds,
        )
        if response.status_code in {404, 405}:
            response = self.session.get(
                self._url(f"Users/{self.user_id}/Items"),
                params=common_params,
                timeout=self.settings.timeout_seconds,
            )
        self._raise_for_status(response, "reading the media library")
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("Jellyfin items endpoint returned an unexpected response")
        return payload

    def list_items(self, sync_movies: bool, sync_episodes: bool) -> list[MediaItem]:
        raw_items: list[dict[str, Any]] = []
        include_types: list[str] = []
        if sync_movies:
            include_types.append("Movie")
        if sync_episodes:
            include_types.extend(("Episode", "Series"))
        include_item_types = ",".join(include_types)

        start = 0
        limit = 1000
        while True:
            page = self._get_items_page(start, limit, include_item_types)
            batch = page.get("Items", [])
            raw_items.extend(batch)
            start += len(batch)
            total = int(page.get("TotalRecordCount", len(raw_items)))
            if not batch or start >= total:
                break

        series_by_id: dict[str, tuple[str, dict[str, str]]] = {}
        for raw in raw_items:
            if raw.get("Type") == "Series":
                series_by_id[str(raw.get("Id"))] = (
                    str(raw.get("Name") or ""),
                    normalize_provider_ids(raw.get("ProviderIds")),
                )

        result: list[MediaItem] = []
        for raw in raw_items:
            media_type = str(raw.get("Type", "")).lower()
            if media_type == "movie" and not sync_movies:
                continue
            if media_type == "episode" and not sync_episodes:
                continue
            if media_type not in {"movie", "episode"}:
                continue

            series_title = str(raw.get("SeriesName") or "") or None
            series_ids: dict[str, str] = {}
            if media_type == "episode":
                stored_title, stored_ids = series_by_id.get(
                    str(raw.get("SeriesId") or ""), ("", {})
                )
                series_title = series_title or stored_title or None
                series_ids = stored_ids

            user_data = raw.get("UserData") or {}
            result.append(
                MediaItem(
                    source="jellyfin",
                    item_id=str(raw.get("Id")),
                    media_type=media_type,
                    title=str(raw.get("Name") or ""),
                    year=raw.get("ProductionYear"),
                    watched=bool(user_data.get("Played", False)),
                    provider_ids=normalize_provider_ids(raw.get("ProviderIds")),
                    season_number=raw.get("ParentIndexNumber"),
                    episode_number=raw.get("IndexNumber"),
                    series_title=series_title,
                    series_provider_ids=series_ids,
                    native=raw,
                )
            )
        return result

    def set_watched(self, item: MediaItem, watched: bool) -> None:
        method = self.session.post if watched else self.session.delete
        response = method(
            self._url(f"UserPlayedItems/{item.item_id}"),
            params={"userId": self.user_id},
            timeout=self.settings.timeout_seconds,
        )
        if response.status_code in {404, 405}:
            response = method(
                self._url(f"Users/{self.user_id}/PlayedItems/{item.item_id}"),
                timeout=self.settings.timeout_seconds,
            )
        self._raise_for_status(response, f"marking {item.display_name} {'watched' if watched else 'unwatched'}")


def build_index(
    items: Iterable[MediaItem], allow_title_fallback: bool
) -> dict[str, list[MediaItem]]:
    index: dict[str, list[MediaItem]] = {}
    for item in items:
        for key in item_match_keys(item, allow_title_fallback):
            index.setdefault(key, []).append(item)
    return index


def find_match(
    source: MediaItem,
    destination_index: dict[str, list[MediaItem]],
    allow_title_fallback: bool,
) -> tuple[MediaItem | None, bool]:
    keys = item_match_keys(source, allow_title_fallback)
    strong_keys = [
        key
        for key in keys
        if ":title:" not in key and ":series-title:" not in key
    ]
    fallback_keys = [key for key in keys if key not in strong_keys]

    for key_group in (strong_keys, fallback_keys):
        candidates: dict[str, MediaItem] = {}
        for key in key_group:
            for candidate in destination_index.get(key, []):
                candidates[candidate.item_id] = candidate
        if len(candidates) == 1:
            return next(iter(candidates.values())), False
        if len(candidates) > 1:
            return None, True
    return None, False


def _record_update(result: SyncResult, destination: str, watched: bool) -> None:
    attribute = f"updated_{destination}_{'watched' if watched else 'unwatched'}"
    setattr(result, attribute, getattr(result, attribute) + 1)


def _apply_state(
    client: MediaClient,
    item: MediaItem,
    watched: bool,
    settings: SyncSettings,
    result: SyncResult,
) -> bool:
    action = "watched" if watched else "unwatched"
    LOG.info("Mark %s %s: %s", item.source.capitalize(), action, item.display_name)
    if settings.dry_run:
        _record_update(result, item.source, watched)
        return True
    try:
        client.set_watched(item, watched)
        item.watched = watched
        _record_update(result, item.source, watched)
        return True
    except Exception:
        result.errors += 1
        LOG.exception("Unable to mark %s %s: %s", item.source, action, item.display_name)
        return False


def sync_once(
    plex_client: MediaClient,
    jellyfin_client: MediaClient,
    settings: SyncSettings,
    state_store: StateStoreProtocol | None = None,
) -> SyncResult:
    """Run one synchronization cycle.

    New pairs use initial watched-wins behavior. Existing pairs use the journal
    to detect which side changed from the last successfully synchronized state.
    """
    result = SyncResult()
    store = state_store or MemoryStateStore()
    plex_items = plex_client.list_items(settings.sync_movies, settings.sync_episodes)
    jellyfin_items = jellyfin_client.list_items(settings.sync_movies, settings.sync_episodes)
    result.plex_items = len(plex_items)
    result.jellyfin_items = len(jellyfin_items)

    LOG.info("Loaded %d Plex items and %d Jellyfin items", len(plex_items), len(jellyfin_items))
    jellyfin_index = build_index(jellyfin_items, settings.allow_title_fallback)

    matched_jellyfin_ids: set[str] = set()
    for plex_item in plex_items:
        jellyfin_item, ambiguous = find_match(
            plex_item, jellyfin_index, settings.allow_title_fallback
        )
        if ambiguous:
            result.ambiguous += 1
            LOG.warning("Ambiguous match; skipped: %s", plex_item.display_name)
            continue
        if jellyfin_item is None:
            result.unmatched_plex += 1
            LOG.debug("No Jellyfin match: %s", plex_item.display_name)
            continue
        if jellyfin_item.item_id in matched_jellyfin_ids:
            result.ambiguous += 1
            LOG.warning(
                "Jellyfin item matched more than once; skipped duplicate Plex item: %s",
                plex_item.display_name,
            )
            continue

        matched_jellyfin_ids.add(jellyfin_item.item_id)
        result.matched += 1
        key = pair_key(plex_item, jellyfin_item)
        previous = store.get(key)

        if previous is None:
            result.initialized += 1
            initially_equal = plex_item.watched == jellyfin_item.watched
            target = plex_item.watched or jellyfin_item.watched
            LOG.debug("Initializing state journal: %s", plex_item.display_name)

            plex_ok = True
            jellyfin_ok = True
            if plex_item.watched != target:
                plex_ok = _apply_state(
                    plex_client, plex_item, target, settings, result
                )
            if jellyfin_item.watched != target:
                jellyfin_ok = _apply_state(
                    jellyfin_client, jellyfin_item, target, settings, result
                )

            if initially_equal:
                result.already_equal += 1

            if not settings.dry_run and plex_ok and jellyfin_ok:
                store.save(key, plex_item, jellyfin_item, target, target)
            continue

        if plex_item.watched == jellyfin_item.watched:
            result.already_equal += 1
            if not settings.dry_run:
                store.save(
                    key,
                    plex_item,
                    jellyfin_item,
                    plex_item.watched,
                    jellyfin_item.watched,
                )
            continue

        plex_changed = plex_item.watched != previous.plex_watched
        jellyfin_changed = jellyfin_item.watched != previous.jellyfin_watched

        if plex_changed and not jellyfin_changed:
            target = plex_item.watched
            LOG.info("Plex changed first; applying to Jellyfin: %s", plex_item.display_name)
            updated = _apply_state(
                jellyfin_client, jellyfin_item, target, settings, result
            )
            if not settings.dry_run and updated:
                store.save(key, plex_item, jellyfin_item, target, target)
            continue

        if jellyfin_changed and not plex_changed:
            target = jellyfin_item.watched
            LOG.info("Jellyfin changed first; applying to Plex: %s", plex_item.display_name)
            updated = _apply_state(plex_client, plex_item, target, settings, result)
            if not settings.dry_run and updated:
                store.save(key, plex_item, jellyfin_item, target, target)
            continue

        # With a previously equal binary state, both sides changing normally
        # results in the same current state and is handled above. A remaining
        # mismatch means the journal is inconsistent or both sides changed in
        # a sequence that cannot be ordered from periodic snapshots. Skipping
        # is safer than guessing and destroying a deliberate user change.
        result.conflicts += 1
        LOG.warning(
            "Unable to determine authoritative side; skipped conflict: %s "
            "(stored Plex=%s Jellyfin=%s, current Plex=%s Jellyfin=%s)",
            plex_item.display_name,
            previous.plex_watched,
            previous.jellyfin_watched,
            plex_item.watched,
            jellyfin_item.watched,
        )

    unmatched_jellyfin = len(jellyfin_items) - len(matched_jellyfin_ids)
    if unmatched_jellyfin:
        LOG.debug("Jellyfin items without a Plex match: %d", unmatched_jellyfin)

    return result


def log_result(result: SyncResult, dry_run: bool) -> None:
    prefix = "DRY RUN - " if dry_run else ""
    LOG.info(
        "%sSync complete: matched=%d, initialized=%d, updated_plex=%d "
        "(watched=%d unwatched=%d), updated_jellyfin=%d "
        "(watched=%d unwatched=%d), already_equal=%d, unmatched_plex=%d, "
        "ambiguous=%d, conflicts=%d, errors=%d",
        prefix,
        result.matched,
        result.initialized,
        result.updated_plex,
        result.updated_plex_watched,
        result.updated_plex_unwatched,
        result.updated_jellyfin,
        result.updated_jellyfin_watched,
        result.updated_jellyfin_unwatched,
        result.already_equal,
        result.unmatched_plex,
        result.ambiguous,
        result.conflicts,
        result.errors,
    )


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def request_stop(signum: int, _frame: Any) -> None:
    global STOP_REQUESTED
    STOP_REQUESTED = True
    LOG.info("Received signal %s; stopping after the current operation", signum)


def sleep_interruptibly(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not STOP_REQUESTED:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 1.0))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        default=os.environ.get("CONFIG_PATH", DEFAULT_CONFIG_PATH),
        help=f"configuration path (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="run one synchronization and exit",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="validate the configuration and database path, then exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="override the configuration and make no server or database changes",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    configure_logging(config.sync.log_level)

    settings = config.sync
    if args.dry_run and not settings.dry_run:
        settings = replace(settings, dry_run=True)

    state_store: StateStoreProtocol | None = None
    sqlite_store: SQLiteStateStore | None = None
    try:
        if args.check_config:
            # A configuration check verifies that the external state directory
            # is writable and SQLite can initialize correctly.
            sqlite_store = SQLiteStateStore(config.storage.database_path)
            LOG.info("Configuration is valid: %s", args.config)
            LOG.info("State database is available: %s", config.storage.database_path)
            sqlite_store.close()
            sqlite_store = None
            return 0

        if settings.dry_run:
            if Path(config.storage.database_path).is_file():
                sqlite_store = SQLiteStateStore(
                    config.storage.database_path, read_only=True
                )
                state_store = sqlite_store
            else:
                LOG.warning(
                    "State database does not exist; dry run will preview initial "
                    "watched-wins behavior without creating it"
                )
                state_store = MemoryStateStore()
        else:
            sqlite_store = SQLiteStateStore(config.storage.database_path)
            state_store = sqlite_store

        plex_client = PlexClient(config.plex)
        jellyfin_client = JellyfinClient(config.jellyfin)
    except Exception:
        if sqlite_store is not None:
            sqlite_store.close()
        LOG.exception("Unable to initialize state database or server clients")
        return 1

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    try:
        while not STOP_REQUESTED:
            try:
                result = sync_once(
                    plex_client,
                    jellyfin_client,
                    settings,
                    state_store=state_store,
                )
                log_result(result, settings.dry_run)
            except Exception:
                LOG.exception("Synchronization run failed")
                if args.once:
                    return 1

            if args.once or settings.interval_minutes == 0:
                break
            sleep_interruptibly(settings.interval_minutes * 60)
    finally:
        if sqlite_store is not None:
            sqlite_store.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
