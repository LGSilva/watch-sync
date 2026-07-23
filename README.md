# pj-watch-sync

A small Docker service that synchronizes watched **and unwatched** state between
one Plex user and one Jellyfin user.

## Synchronization behavior

The service has two phases for each matched movie or episode.

### First synchronization: watched wins

The first time a matched item is seen:

- Plex watched + Jellyfin unwatched → mark Jellyfin watched
- Plex unwatched + Jellyfin watched → mark Plex watched
- Both equal → keep the existing state

An unwatched value therefore never erases an existing watched value during
initialization.

### Later synchronizations: changed side wins

After initialization, the SQLite database stores the last successfully
synchronized state. On later runs:

- state changed only in Plex → copy Plex's watched or unwatched value to Jellyfin
- state changed only in Jellyfin → copy Jellyfin's watched or unwatched value to Plex
- both servers already have the same new value → record it without an API update

This means manually marking an item unwatched is supported after its initial
synchronization. The service detects changes by comparing each polling snapshot
to the last stored state; it does not rely on watch-history timestamps.

The initial policy is applied once per matched item. A newly added item or an
item whose Plex/Jellyfin internal IDs changed is initialized when first matched.

**Preserve `pj-watch-sync.db`.** Deleting it resets all known items, causing the
next run to use initial “watched wins” behavior again.

This release synchronizes the watched flag only. It does not synchronize resume
positions, exact original watch dates, play counts, or full playback-event
history.

## Matching

Movies and episodes are matched with IMDb, TMDb, and TVDb IDs. Episodes can
also match using a series provider ID plus season and episode numbers. An
optional guarded fallback can match movies by title and year, and episodes by
series title, season, and episode.

Ambiguous matches are logged and skipped.

## Persistent host directory

Both the configuration and SQLite database are stored in one host directory:

```text
config/
├── pj-watch-sync.conf
└── pj-watch-sync.db
```

`docker-compose.yml` bind-mounts that directory at `/config` inside the
container. The container root filesystem remains read-only.

Choose the host directory in `.env`:

```ini
SYNC_DATA_DIR=/srv/pj-watch-sync
PUID=1000
PGID=1000
```

You may also replace the `source:` value directly in `docker-compose.yml`.
Ensure the selected PUID/PGID can create and update files in that directory.

## Setup

1. Create the persistent directory and copy the examples:

   ```sh
   cp .env.example .env
   mkdir -p config
   cp pj-watch-sync.conf.example config/pj-watch-sync.conf
   ```

2. Edit `.env` if the host directory or Docker UID/GID should be different.

3. Edit `config/pj-watch-sync.conf` and enter both server URLs, the Plex
   token, Jellyfin API key, and Jellyfin username or user ID.

4. Leave `dry_run = true` initially, then build and start:

   ```sh
   docker compose up -d --build
   docker compose logs -f pj-watch-sync
   ```

   A dry run reads an existing state database read-only. When no database exists,
   it previews initial watched-wins behavior without creating one.

5. After reviewing the matches, set `dry_run = false` and restart:

   ```sh
   docker compose restart pj-watch-sync
   ```

The first real run creates `pj-watch-sync.db` in `SYNC_DATA_DIR`.

## Sync interval

Set the interval in the `.conf` file:

```ini
[sync]
interval_minutes = 5
```

Decimal values are accepted. For example, `0.5` checks every 30 seconds. Set
`interval_minutes = 0` to run one cycle and exit.

## Configuration notes

### Plex token

The Plex token determines whose watched state is read and changed. Use the
token for the Plex owner or managed user corresponding to the configured
Jellyfin user.

### Jellyfin API key and user

Create an API key in Jellyfin's administration dashboard. The `user_id` option
accepts either:

- the exact Jellyfin username, such as `John Doe`; or
- the internal 32-character Jellyfin user ID.

When a username is configured, the service resolves it through Jellyfin's
authenticated `/Users` endpoint at startup and uses the returned ID for all
library and watched-state requests. Existing configurations using a real user
ID continue to work without a lookup.

### Container networking

Both URLs must be reachable from inside the container. Examples:

- LAN Plex: `http://192.168.1.1:32400`
- LAN Jellyfin: `http://192.168.1.2:8096`
- Another Compose service: `http://plex:32400`
- Reverse proxy with base path: `https://media.example.com/jellyfin`

For a private certificate authority, add its CA certificate to the container
trust store rather than disabling TLS verification. `verify_ssl = false` is
available for testing but is not recommended.

## Commands

Run one synchronization and exit:

```sh
docker compose run --rm pj-watch-sync --once
```

Force a dry run without editing the configuration:

```sh
docker compose run --rm pj-watch-sync --once --dry-run
```

Validate the configuration and verify that the database directory is writable:

```sh
docker compose run --rm pj-watch-sync --check-config
```

## Resource and security profile

The image is based on Alpine Linux, runs as an unprivileged user, drops all
Linux capabilities, uses a read-only root filesystem, and writes only to the
bind-mounted `/config` directory. The persistent SQLite journal is small: one
row per matched Plex/Jellyfin item pair.

## Updating dependencies

Dependencies are pinned in `requirements.txt`. Rebuild after changing them:

```sh
docker compose build --pull --no-cache
docker compose up -d
```
