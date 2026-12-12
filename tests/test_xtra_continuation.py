"""Regression tests for Xtra queue continuation."""

import base64
import json
from unittest.mock import AsyncMock

from aiosxm.stream import SxmStream


def _token(recommendation: str) -> str:
    return base64.b64encode(
        json.dumps({"xtra": {"sourceContextId": "channel#context", "recommendationId": recommendation}}).encode()
    ).decode()


async def test_xtra_peek():
    first, second = _token("first"), _token("second")
    limits = {"limited": {"availableForwardSkips": 2, "availableBackwardSkips": 1}}
    client = AsyncMock()
    client.request.side_effect = [
        {"sequenceToken": first, "streams": [{"id": "one"}], "skipLimits": limits},
        {"sequenceToken": second, "streams": [{"id": "two"}], "skipLimits": limits},
    ]
    stream = SxmStream(client, "channel-xtra", "channel")
    await stream.initialize()
    assert client.request.call_args.kwargs["json"]["trackResumeSupported"] is True
    assert [track.id for track in await stream.next_tracks()] == ["two"]
    request = client.request.call_args.kwargs
    assert request["url"].endswith("/peek")
    assert request["json"]["sequenceToken"] == first
    assert request["json"]["sourceContextId"] == "channel#context"
    assert stream.skip_limits.forward == 2
    assert stream._source["sequenceToken"] == second


async def test_invalid_xtra_token():
    client = AsyncMock()
    client.request.return_value = {"sequenceToken": "invalid!", "streams": []}
    stream = SxmStream(client, "channel-xtra", "channel")
    await stream.initialize()
    assert await stream.next_tracks() == []
    assert client.request.await_count == 1


async def test_artist_continuation_unchanged():
    client = AsyncMock()
    client.request.side_effect = [
        {"sequenceToken": "artist-token", "streams": [{"id": "one"}]},
        {"streams": [{"id": "two"}]},
    ]
    stream = SxmStream(client, "artist-station", "artist")
    await stream.initialize()
    assert "trackResumeSupported" not in client.request.call_args.kwargs["json"]
    assert [track.id for track in await stream.next_tracks()] == ["two"]
    assert client.request.call_args.kwargs["url"].endswith("/tuneSource")
