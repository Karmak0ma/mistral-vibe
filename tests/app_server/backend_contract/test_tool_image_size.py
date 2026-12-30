from __future__ import annotations

import base64
from collections import Counter
from collections.abc import Callable, Iterator
import json
from pathlib import Path
import random
import struct
from typing import Any
import zlib

import httpx
import pytest
import respx

from mistralai_vibe_local_harness.vibe import _storage
from vibe.app_server.protocol import SessionOptions
from vibe.app_server.session import AppServerSession

pytestmark = pytest.mark.one_path

_WIDTH, _HEIGHT = 2000, 700


@pytest.fixture
def backend_contract_session_options(tmp_path: Path) -> SessionOptions:
    return SessionOptions(cwd=str(tmp_path))


def _screenshot(seed: int) -> bytes:
    """A PNG of a few MB, for its pixels do not repeat."""
    pixels = random.Random(seed)
    row = _WIDTH * 3
    raw = b"".join(b"\0" + pixels.randbytes(row) for _ in range(_HEIGHT))

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", _WIDTH, _HEIGHT, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 1))
        + chunk(b"IEND", b"")
    )


async def _read_screenshots(
    session: AppServerSession,
    api: respx.Route,
    response: Callable[..., httpx.Response],
    folder: Path,
    count: int,
    **settings: Any,
) -> list[dict[str, Any]]:
    """Have the model read ``count`` screenshots in one step; the requests it got."""
    await session.resources.config.update(
        {
            "models": [
                {
                    "name": "mistral-medium-latest",
                    "provider": "mistral",
                    "alias": "sees",
                    "supports_images": True,
                }
            ],
            "active_model": "sees",
            **settings,
        },
        reload_runtime=True,
    )
    calls = []
    for index in range(count):
        path = folder / f"shot-{index}.png"
        path.write_bytes(_screenshot(index))
        calls.append({
            "id": f"read-{index}",
            "index": index,
            "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": str(path)}),
            },
        })
    requests: list[dict[str, Any]] = []
    replies = iter([
        response("", tool_calls=calls),
        response("seen"),
        response("still here"),
    ])

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return next(replies)

    api.mock(side_effect=respond)
    _ = [event async for event in session.act("look at the screenshots")]
    return requests


def _images(request: dict[str, Any]) -> list[tuple[str, bytes]]:
    urls = [
        block["image_url"]["url"]
        for message in request["messages"]
        if message.get("role") == "tool"
        for block in message["content"]
        if block["type"] == "image_url"
    ]
    parts = [url.removeprefix("data:").split(";base64,") for url in urls]
    return [(mime_type, base64.b64decode(data)) for mime_type, data in parts]


@pytest.mark.asyncio
async def test_large_images_read_in_one_step_do_not_lock_the_session(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """*Prepare*: A session that saves its state before every input, and note each state.
    *Do*: The model reads five screenshots of over 5 MB in one step, then the user
    writes again.
    *Assert*: No saved state comes near the cap or holds an image more than twice, in
    the request and the result of its Hook; the model gets all five images, and the
    second message is answered.
    """
    # Prepare
    sizes: list[int] = []
    copies: list[int] = []
    write = _storage._write_document

    def noted(path: Path, value: Any) -> bytes:
        data = write(path, value)
        if path.name == "runtime-state.json":
            sizes.append(len(data))
            images = Counter(_long_strings(value))
            copies.append(max(images.values(), default=0))
        return data

    monkeypatch.setattr(_storage, "_write_document", noted)
    # Fold before every input, as a long journal does.
    monkeypatch.setattr(
        "mistralai_vibe_local_harness.vibe._runtime._JOURNAL_COMPACTION_HIGH_WATER_BYTES",
        1,
    )

    # Do
    requests = await _read_screenshots(
        backend_contract_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
        tmp_path,
        5,
    )
    _ = [event async for event in backend_contract_session.act("and now?")]

    # Assert
    assert len(requests) == 3
    assert len(_images(requests[1])) == 5
    assert max(sizes) < _storage._MAX_DOCUMENT_BYTES / 2
    assert max(copies) in {1, 2}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "mime_type", "width"),
    [
        ({}, "image/jpeg", 1540),
        ({"tool_image_format": "keep", "tool_image_max_side": 400}, "image/png", 400),
    ],
)
async def test_the_settings_choose_the_size_and_format_of_a_tool_image(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
    tmp_path: Path,
    settings: dict[str, Any],
    mime_type: str,
    width: int,
) -> None:
    """*Prepare*: A session with the settings.
    *Do*: The model reads a large screenshot.
    *Assert*: The next request carries it in that format and at that size.
    """
    requests = await _read_screenshots(
        backend_contract_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
        tmp_path,
        1,
        **settings,
    )

    [(sent_type, data)] = _images(requests[1])
    assert sent_type == mime_type
    assert _width(data) == width


def _long_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        if len(value) > 100_000:
            yield value
    elif isinstance(value, dict | list):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _long_strings(item)


def _width(data: bytes) -> int:
    if data.startswith(b"\x89PNG"):
        return struct.unpack(">I", data[16:20])[0]
    position = 2
    while data[position + 1] not in {0xC0, 0xC1, 0xC2}:
        position += 2 + struct.unpack(">H", data[position + 2 : position + 4])[0]
    return struct.unpack(">H", data[position + 7 : position + 9])[0]
