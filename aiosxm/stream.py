"""Support for streaming audio from SiriusXM."""

import asyncio
import base64
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin

from aiosxm.const import API_BASE, BITRATE_256, BITRATES, STREAM_EXPIRY_MARGIN
from aiosxm.exceptions import SkipNotAllowedError
from aiosxm.models import SkipLimits, Track

if TYPE_CHECKING:
    from aiosxm.client import SxmClient

# Linear channels use a fixed all-zero key id; on-demand content is keyed per stream.
LINEAR_KEY_ID = "00000000-0000-0000-0000-000000000000"

# Entity types that hand back a queue of discrete tracks rather than one
# continuous stream. Each entry in `streams` is a separate song.
TRACK_CACHE_SIZE = 256
TRACK_CACHE_TTL = 3600

TRACK_QUEUE_TYPES = frozenset({"artist-station", "channel-xtra"})

_KEY_URI_RE = re.compile(r'(#EXT-X-KEY:[^\n]*?URI=")([^"]+)(")')

# CDN paths embed their signed validity window as _<start>-<end>_.
_SIGNED_WINDOW_RE = re.compile(r"_(\d{10})-(\d{10})_")

# A bitrate label between path or underscore delimiters: _256k_ or enc/128k/.
_BITRATE_RE = re.compile(r"(?<![^/_])(\d+k)(?=[/_])")


def _bitrate_in(path: str) -> str | None:
    """Return the bitrate label nearest the end of a path, if it has one."""
    labels = _BITRATE_RE.findall(path.split("?", 1)[0])
    return labels[-1] if labels else None


def _by_rate(bitrates: list[str]) -> list[str]:
    """Sort bitrate labels, highest first."""
    return sorted(bitrates, key=lambda b: int(b[:-1]), reverse=True)


_LOGGER = logging.getLogger(__name__)


def trim_to_live_window(playlist: str, segments: int) -> str:
    """Keep only the last `segments` media segments of a live playlist.

    `EXT-X-MEDIA-SEQUENCE` is advanced to match, so a player still computes the
    right AES-128 IV for each segment — the IV defaults to the sequence number,
    so getting this wrong produces noise instead of audio.
    """
    lines = playlist.splitlines()
    # A segment is a non-comment line; its preceding #EXT* tags belong with it.
    indices = [i for i, line in enumerate(lines) if line.strip() and not line.startswith("#")]
    if len(indices) <= segments:
        return playlist

    keep_from = indices[-segments]
    # Walk back over the tags attached to that segment (#EXTINF, #EXT-X-KEY, ...).
    start = keep_from
    while (
        start > 0
        and lines[start - 1].startswith("#EXT")
        and not lines[start - 1].startswith(
            ("#EXTM3U", "#EXT-X-VERSION", "#EXT-X-TARGETDURATION", "#EXT-X-MEDIA-SEQUENCE")
        )
    ):
        start -= 1

    header = []
    active_key = None
    dropped = len(indices) - segments
    for line in lines[:start]:
        if not line.startswith("#"):
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            first = int(line.split(":", 1)[1])
            header.append(f"#EXT-X-MEDIA-SEQUENCE:{first + dropped}")
        elif line.startswith("#EXT-X-KEY"):
            # Keys apply to every following segment, so the one in force at the
            # cut point has to be carried over or nothing decrypts.
            active_key = line
        elif line.startswith(
            ("#EXTM3U", "#EXT-X-VERSION", "#EXT-X-TARGETDURATION", "#EXT-X-ALLOW-CACHE", "#EXT-X-PLAYLIST-TYPE")
        ):
            header.append(line)

    if active_key and not any(ln.startswith("#EXT-X-KEY") for ln in lines[start:]):
        header.append(active_key)

    return "\n".join([*header, *lines[start:]]) + "\n"


class SxmStream:
    """A stream from SiriusXM."""

    def __init__(self, client: "SxmClient", entity_type: str, entity_id: str) -> None:
        """Initialize the object."""
        self._client: SxmClient = client
        self.entity_type: str = entity_type
        self.entity_id: str = entity_id
        self.initialized: bool = False
        self._queue_lock = asyncio.Lock()
        self._track_cache: OrderedDict[str, tuple[float, Track]] = OrderedDict()
        self._tune_source: dict | None = None
        self._streams_by_bitrate: dict[str, str | None] = {}
        self._variants: list[str] = []
        # Resolved variant playlists per queued track, keyed (track_id, bitrate).
        self._track_variants: dict[tuple[str, str], str] = {}

    async def initialize(self) -> None:
        """Initialize the stream."""
        await self._tune()

        if self.is_track_queue or self.is_progressive:
            # Artist stations hand back a queue of discrete tracks, and on-demand
            # episodes a single file. Neither has a master playlist to walk.
            self.initialized = True
            return

        master_playlist = await self._client.request(method="GET", url=self.master_playlist_url)
        self._streams_by_bitrate = self._parse_master_playlist(master_playlist)
        self.initialized = True

    async def _tune(self, sequence_token: str | None = None) -> dict:
        """Ask the API for playback sources, optionally continuing a queue."""
        payload: dict[str, Any] = {
            "id": self.entity_id,
            "type": self.entity_type,
            "hlsVersion": "V3",
            "manifestVariant": "FULL",
            "mtcVersion": "V2",
        }
        if self.entity_type == "channel-xtra" and not sequence_token:
            payload["trackResumeSupported"] = True
        if sequence_token:
            payload["sequenceToken"] = sequence_token
        self._tune_source = await self._client.request(
            method="POST",
            url=f"{API_BASE}/playback/play/v1/tuneSource",
            json=payload,
        )
        if self.is_track_queue:
            self._remember_tracks()
        return self._tune_source

    async def _peek(self, token: str) -> list[Track]:
        """Advance an Xtra queue without spending a skip."""
        try:
            decoded = json.loads(base64.b64decode(token + "=" * (-len(token) % 4), validate=True))
            context = decoded["xtra"]["sourceContextId"]
        except (ValueError, TypeError, KeyError):
            _LOGGER.warning("Invalid Xtra sequence token")
            return []
        if not isinstance(context, str) or not context:
            return []
        source = await self._client.request(
            method="POST",
            url=f"{API_BASE}/playback/play/v1/peek",
            json={
                "id": self.entity_id,
                "type": self.entity_type,
                "hlsVersion": "V3",
                "mtcVersion": "V2",
                "sequenceToken": token,
                "sourceContextId": context,
            },
        )
        if not isinstance(source, dict) or not isinstance(source.get("streams"), list):
            return []
        if source.get("sequenceToken") == token:
            return []
        previous = {track.id for track in self.tracks}
        self._tune_source = {**self._source, **source, "sequenceToken": source.get("sequenceToken")}
        self._remember_tracks()
        tracks = []
        for track in self.tracks:
            if track.id and track.id not in previous:
                tracks.append(track)
                previous.add(track.id)
        return tracks

    async def next_tracks(self) -> list[Track]:
        """Fetch the next batch of tracks, continuing the queue.

        Xtra channels use peek, which may return only one track. Artist
        stations continue using tuneSource. Neither consumes a user skip.
        """
        if not self.is_track_queue:
            return []
        async with self._queue_lock:
            token = self._source.get("sequenceToken")
            if not isinstance(token, str) or not token:
                return []
            if self.entity_type == "channel-xtra":
                return await self._peek(token)
            await self._tune(token)
            return self.tracks

    async def iter_tracks(self, limit: int | None = None) -> AsyncIterator[Track]:
        """Yield tracks continuously, refilling the queue as it drains.

        Stops after `limit` tracks, or when the API stops handing back new ones.
        Tracks are de-duplicated, so a station that starts looping ends the
        iteration rather than repeating forever.
        """
        seen: set[str] = set()
        yielded = 0
        batch = self.tracks
        while batch:
            for track in batch:
                if track.id in seen:
                    continue
                seen.add(track.id)
                yield track
                yielded += 1
                if limit is not None and yielded >= limit:
                    return
            batch = [t for t in await self.next_tracks() if t.id not in seen]

    @property
    def is_track_queue(self) -> bool:
        """Whether this is a queue of discrete tracks rather than one stream.

        Both artist stations and Xtra channels return one stream per upcoming
        track, each a separate media file with its own metadata and encryption
        key. Neither is a continuous broadcast, so a caller has to play the
        queue itself and refill it as it drains.
        """
        return self.entity_type in TRACK_QUEUE_TYPES

    @property
    def tracks(self) -> list[Track]:
        """The queued tracks, for an artist station or Xtra channel.

        Empty for anything that isn't a track queue.
        """
        if not self.is_track_queue:
            return []
        tracks: list[Track] = []
        for stream in self._source.get("streams", []):
            # The per-track payload hangs off a key named for the source:
            # `artist` for artist stations, `xtra` for Xtra channels.
            metadata = stream.get("metadata") or {}
            source_meta = metadata.get("artist") or metadata.get("xtra") or {}
            items = source_meta.get("items") or []
            item = items[0] if items else {}
            url = next(
                (u.get("url") for u in stream.get("urls", []) if u.get("isPrimary")),
                next((u.get("url") for u in stream.get("urls", [])), None),
            )
            # Track art nests as images[name][aspect_WxH][preferredImage|defaultImage],
            # which is a third spelling again — channels use [aspect][preferred]
            # and artist stations use [aspect] directly.
            image_key = None
            for variants in (item.get("images") or {}).values():
                if not isinstance(variants, dict):
                    continue
                for aspect in variants.values():
                    if not isinstance(aspect, dict):
                        continue
                    image = aspect.get("preferredImage") or aspect.get("defaultImage")
                    if isinstance(image, dict) and image.get("url"):
                        image_key = image["url"]
                        break
                if image_key:
                    break
            key_id = next(
                (u.get("encryptionKeyId") for u in stream.get("urls", []) if u.get("encryptionKeyId")),
                None,
            )
            tracks.append(
                Track(
                    id=stream.get("id") or item.get("id") or "",
                    title=item.get("name") or "",
                    artist=item.get("artistName"),
                    album=item.get("albumName"),
                    duration_ms=item.get("duration"),
                    url=url,
                    image_key=image_key,
                    # Only the in-progress track carries an offset; queued
                    # tracks start at zero.
                    start_offset_ms=source_meta.get("startOffset") or 0,
                    encryption_key_id=key_id,
                ),
            )
        return tracks

    def _remember_tracks(self) -> None:
        """Retain recently issued track metadata independently of the cursor."""
        now = time.monotonic()
        for track in self.tracks:
            if track.id:
                self._track_cache[track.id] = (now, track)
                self._track_cache.move_to_end(track.id)
        while len(self._track_cache) > TRACK_CACHE_SIZE:
            self._track_cache.popitem(last=False)

    def find_track(self, track_id: str) -> Track | None:
        """Look up an issued track without advancing the queue."""
        entry = self._track_cache.get(track_id)
        if entry is None:
            return None
        created, track = entry
        if time.monotonic() - created >= TRACK_CACHE_TTL:
            del self._track_cache[track_id]
            return None
        if track.url and (match := _SIGNED_WINDOW_RE.search(track.url)):
            if time.time() >= float(match.group(2)):
                del self._track_cache[track_id]
                return None
        return track

    @property
    def skip_limits(self) -> SkipLimits:
        """How many skips remain on this stream, as of the last tune."""
        return SkipLimits.from_payload((self._tune_source or {}).get("skipLimits"))

    async def skip(self, *, forward: bool = True) -> SkipLimits:
        """Register a user skip and return the updated allowance.

        This spends one of the account's rationed skips; it does not by itself
        change the track. Advance the queue with `next_tracks`/`iter_tracks`.

        Raises `SkipNotAllowedError` when the allowance is exhausted, so a
        caller can show `more_skips_at` instead of silently doing nothing.
        """
        limits = self.skip_limits
        allowed = limits.can_skip_forward if forward else limits.can_skip_backward
        if not allowed:
            direction = "forward" if forward else "backward"
            message = f"No {direction} skips remaining"
            raise SkipNotAllowedError(message, more_skips_at=limits.more_skips_at)
        resp = await self._client.request(
            method="POST",
            url=f"{API_BASE}/playback/play/v1/skip",
            json={
                "id": self.entity_id,
                "type": self.entity_type,
                "sequenceToken": self._source.get("sequenceToken"),
                "direction": "forward" if forward else "backward",
            },
        )
        updated = SkipLimits.from_payload(resp)
        # Keep the cached tune payload in step so skip_limits stays accurate
        # without forcing a re-tune.
        if self._tune_source is None:
            self._tune_source = {}
        self._tune_source["skipLimits"] = {
            "limited": {
                "availableForwardSkips": updated.forward,
                "availableBackwardSkips": updated.backward,
                "moreSkipsAvailableTime": updated.more_skips_at,
            },
        }
        if not resp.get("skipAllowed", True):
            message = "SiriusXM refused the skip"
            raise SkipNotAllowedError(message, more_skips_at=updated.more_skips_at)
        return updated

    @property
    def is_progressive(self) -> bool:
        """Whether this is a single downloadable file rather than an HLS stream.

        Live channels are HLS; on-demand episodes are a plain MP3. The two need
        completely different playback handling, so callers have to branch on it.
        """
        if self.is_track_queue:
            return False
        return self.master_playlist_url.split("?")[0].rsplit(".", 1)[-1].lower() in {
            "mp3",
            "m4a",
            "aac",
        }

    @property
    def content_url(self) -> str:
        """The direct media URL for a progressive (non-HLS) stream."""
        if not self.is_progressive:
            message = f"{self.entity_type}/{self.entity_id} is an HLS stream; use get_playlist() instead"
            raise ValueError(message)
        return self.master_playlist_url

    def _parse_master_playlist(self, playlist: str) -> dict[str, str | None]:
        """Map each bitrate the master lists to its variant playlist URL.

        Audio variants are named by bitrate (`..._256k_...` or `enc/256k/...`).
        Video variants are named by resolution instead, so no bitrate matches;
        those are collected under :attr:`variants` and reached with
        `playlist_url(None)`.
        """
        variants: dict[str, str | None] = dict.fromkeys(BITRATES)
        base = self.base_url + "/"
        self._variants = []
        for line in playlist.splitlines():
            line = line.strip()  # noqa: PLW2901
            if not line or line.startswith("#"):
                continue
            url = urljoin(base, line)
            self._variants.append(url)
            if bitrate := _bitrate_in(line):
                variants[bitrate] = url
        return variants

    @property
    def variants(self) -> list[str]:
        """Every variant playlist URL, in the order the master listed them.

        Useful for streams whose variants aren't labelled by audio bitrate, such
        as video episodes (which are labelled by resolution).
        """
        return list(self._variants)

    @property
    def _source(self) -> dict:
        """The tuneSource payload, once the stream has been initialized."""
        if self._tune_source is None:
            message = f"Stream {self.entity_type}/{self.entity_id} is not initialized; await initialize() first"
            raise RuntimeError(message)
        return self._tune_source

    @property
    def stream_id(self) -> str:
        """The stream ID."""
        return self._source["streams"][0]["id"]

    @property
    def master_playlist_url(self) -> str:
        """The URL of the master (multi-bitrate) playlist."""
        return self._source["streams"][0]["urls"][0]["url"]

    @property
    def base_url(self) -> str:
        """The base URL for the stream."""
        return self.master_playlist_url.rsplit("/", 1)[0]

    @property
    def available_bitrates(self) -> list[str]:
        """The bitrates this stream actually offers, highest first."""
        return _by_rate([b for b, url in self._streams_by_bitrate.items() if url])

    def playlist_url(self, bitrate: str = BITRATE_256) -> str:
        """Return the variant playlist URL for a bitrate.

        Not every channel offers every bitrate, so an unavailable one falls back
        to the highest that is available.
        """
        if self.is_track_queue:
            message = f"{self.entity_type}/{self.entity_id} is a queue of tracks, not HLS; use tracks instead"
            raise ValueError(message)
        if self.is_progressive:
            message = f"{self.entity_type}/{self.entity_id} is a single media file, not HLS; use content_url instead"
            raise ValueError(message)
        url = self._streams_by_bitrate.get(bitrate)
        if url:
            return url
        for candidate in self.available_bitrates:
            if fallback := self._streams_by_bitrate.get(candidate):
                _LOGGER.debug(
                    "Bitrate %s unavailable for %s; using %s instead",
                    bitrate,
                    self.entity_id,
                    candidate,
                )
                return fallback
        if self._variants:
            # Variants exist but aren't bitrate-labelled (e.g. video, keyed by
            # resolution); the first is the lowest and a reasonable default.
            return self._variants[0]
        message = f"No playlist available for {self.entity_type}/{self.entity_id}"
        raise ValueError(message)

    @property
    def expires_at(self) -> float | None:
        """When this stream's signed URLs stop working, as a unix timestamp.

        The CDN path carries its own validity window; once it passes, every
        playlist and segment request 403s.
        """
        match = _SIGNED_WINDOW_RE.search(self.master_playlist_url)
        return float(match.group(2)) if match else None

    @property
    def is_expiring(self) -> bool:
        """Whether the signed URLs are close enough to expiry to re-tune."""
        expires = self.expires_at
        return expires is not None and time.time() >= (expires - STREAM_EXPIRY_MARGIN)

    async def refresh(self) -> None:
        """Re-tune, replacing signed URLs that are about to expire."""
        _LOGGER.debug("Re-tuning %s/%s before its URLs expire", self.entity_type, self.entity_id)
        await self._tune()
        if not (self.is_track_queue or self.is_progressive):
            master = await self._client.request(method="GET", url=self.master_playlist_url)
            self._streams_by_bitrate = self._parse_master_playlist(master)

    async def _ensure_fresh(self) -> None:
        """Re-tune if the signed URLs are nearly stale.

        Without this a stream cached for hours — a radio player left running —
        starts 403ing with no way back.
        """
        if self.is_expiring:
            await self.refresh()

    async def get_playlist(self, bitrate: str = BITRATE_256) -> str:
        """Get a playlist for a given bitrate."""
        await self._ensure_fresh()
        return await self._client.request(method="GET", url=self.playlist_url(bitrate))

    async def get_proxied_playlist(
        self,
        key_url: str,
        bitrate: str = BITRATE_256,
        *,
        absolute_segments: bool = False,
        window: int | None = None,
    ) -> str:
        """Get a playlist with the decryption key URI rewritten to `key_url`.

        `window` keeps only the last N segments. SiriusXM serves a live playlist
        containing its whole ~5 hour rewind buffer (1845 segments); hls.js aims
        at the live edge, and Safari stalls rather than buffering that far in.
        Trimming to a normal live window fixes it and costs nothing elsewhere.

        By default segment URIs are made relative to the stream's base directory
        (`HLS_chan_256k_v3/chan_256k_..._v3.aac`, `enc/128k/.../5607_071.aac`), so
        they resolve back through whatever proxy is serving the playlist and
        `get_segment` can rebuild the CDN URL from them alone. That is the
        portable choice: browsers are blocked from fetching CDN segments
        directly, because the CDN only sends
        `Access-Control-Allow-Origin: https://www.siriusxm.com`. A segment that
        lives outside the base directory is pointed at the CDN regardless.

        Set `absolute_segments` to point every segment URI straight at the CDN.
        Those URLs carry a signed token and need no auth header, so audio goes
        client-to-CDN without passing through the proxy.
        """
        playlist = await self.get_playlist(bitrate)
        if window:
            playlist = trim_to_live_window(playlist, window)
        variant_url = self.playlist_url(bitrate)
        stream_base = self.base_url + "/"

        lines = []
        for line in playlist.splitlines():
            if line.startswith("#EXT-X-KEY"):
                lines.append(_KEY_URI_RE.sub(rf"\g<1>{key_url}\g<3>", line))
            elif line and not line.startswith("#"):
                segment = urljoin(variant_url, line.strip())
                if absolute_segments or not segment.startswith(stream_base):
                    lines.append(segment)
                else:
                    lines.append(segment.removeprefix(stream_base))
            else:
                lines.append(line)
        return "\n".join(lines) + "\n"

    async def get_track_playlist(self, track: Track, key_url: str, bitrate: str = BITRATE_256) -> str:
        """Get one queued track's media playlist, with the key URI rewritten.

        Queued tracks each carry their own master playlist and encryption key.
        A track cannot be tuned on its own — it only exists inside its parent's
        tune response — so this resolves the variant from the track's own url.

        :param track: A track from this stream's queue.
        :param key_url: The URI to point `EXT-X-KEY` at.
        :param bitrate: Preferred bitrate; the closest available is used.
        """
        variant_url = await self._track_variant_url(track, bitrate)
        playlist = await self._client.request(method="GET", url=variant_url)
        lines = []
        for line in str(playlist).splitlines():
            if line.startswith("#EXT-X-KEY"):
                lines.append(_KEY_URI_RE.sub(rf"\g<1>{key_url}\g<3>", line))
            elif line and not line.startswith("#"):
                lines.append(line.strip().rsplit("/", 1)[-1])
            else:
                lines.append(line)
        return "\n".join(lines) + "\n"

    async def get_track_key(self, track: Track) -> bytes:
        """Get the raw AES-128 key for one queued track."""
        key_id = track.encryption_key_id or track.id
        resp = await self._client.request(
            method="GET",
            url=f"{API_BASE}/playback/key/v1/{key_id}",
        )
        return base64.b64decode(resp["key"])

    async def get_track_segment(self, track: Track, segment_file: str, bitrate: str = BITRATE_256) -> bytes:
        """Get one segment of a queued track.

        Raises `ValueError` for a path that resolves outside the track's variant directory.
        """
        variant_url = await self._track_variant_url(track, bitrate)
        base = variant_url.rsplit("/", 1)[0] + "/"
        url = urljoin(base, segment_file)
        if not url.startswith(base):
            message = f"Segment {segment_file!r} resolves outside the track"
            raise ValueError(message)
        return await self._client.request(method="GET", url=url)

    async def _track_variant_url(self, track: Track, bitrate: str = BITRATE_256) -> str:
        """Resolve a queued track's master playlist to a bitrate variant."""
        if not track.url:
            message = f"Track {track.id} has no playable url"
            raise ValueError(message)
        cached = self._track_variants.get((track.id, bitrate))
        if cached:
            return cached
        master = await self._client.request(method="GET", url=track.url)
        # Resolve against the track's own master playlist, not the stream's:
        # each queued track lives under its own CDN path, so reusing the
        # channel's base would build a url pointing at another track's clip.
        base = track.url.split("?")[0].rsplit("/", 1)[0]
        variants: dict[str, str] = {}
        for raw_line in str(master).splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if label := _bitrate_in(line):
                variants[label] = urljoin(f"{base}/", line)
        chosen = variants.get(bitrate) or next((variants[b] for b in _by_rate(list(variants))), None)
        if not chosen:
            message = f"No playlist available for track {track.id}"
            raise ValueError(message)
        self._track_variants[track.id, bitrate] = chosen
        return chosen

    def bitrate_for_segment(self, segment_file: str, default: str = BITRATE_256) -> str:
        """Work out which bitrate a segment belongs to from its name or path.

        Segments are named like `siriushits1_64k_1_..._v3.aac` or sit under
        `enc/64k/`, and each bitrate lives in its own directory. Players resolve
        segment URIs relative to the playlist and drop any query string, so the
        segment itself is the only clue we get about which variant was requested.
        """
        return _bitrate_in(segment_file) or default

    async def get_segment(self, segment_file: str, bitrate: str | None = None) -> bytes:
        """Get a playlist file segment.

        A path, as `get_proxied_playlist` writes it, is resolved against the
        stream's base directory and may carry a query string. A bare file name is
        resolved against the variant directory for `bitrate`, or for the bitrate
        its name implies.

        Raises `ValueError` for a path that resolves outside that directory.
        """
        await self._ensure_fresh()
        if "/" in segment_file.split("?", 1)[0]:
            base = self.base_url + "/"
        else:
            resolved = bitrate or self.bitrate_for_segment(segment_file)
            base = self.playlist_url(resolved).rsplit("/", 1)[0] + "/"
        url = urljoin(base, segment_file)
        # The request carries the account's bearer token, so a path like
        # //host/x.aac must not be allowed to choose where it goes.
        if not url.startswith(base):
            message = f"Segment {segment_file!r} resolves outside the stream"
            raise ValueError(message)
        return await self._client.request(method="GET", url=url)

    async def get_key(self, bitrate: str = BITRATE_256) -> bytes:
        """Get the raw AES-128 decryption key for this stream.

        The key id is read from the playlist's own `EXT-X-KEY` URI. Deriving it
        instead only works by coincidence: a linear channel's key id is a fixed
        all-zero uuid, but an on-demand episode's differs from its stream id, so
        guessing produces a 404.
        """
        key_url = await self._key_url(bitrate)
        resp = await self._client.request(method="GET", url=key_url)
        return base64.b64decode(resp["key"])

    async def _key_url(self, bitrate: str = BITRATE_256) -> str:
        """Find the decryption key URL for this stream."""
        await self._ensure_fresh()
        playlist = await self.get_playlist(bitrate)
        match = _KEY_URI_RE.search(playlist)
        if match:
            return match.group(2)
        # Nothing in the playlist; fall back to a derivation. Prefer the id the
        # tune response gave us, which is authoritative for per-track keys.
        key_id = next(
            (u.get("encryptionKeyId") for u in self._source.get("urls", []) if u.get("encryptionKeyId")),
            None,
        )
        if not key_id:
            key_id = LINEAR_KEY_ID if self.entity_type == "channel-linear" else self.stream_id
        return f"{API_BASE}/playback/key/v1/{key_id}"
