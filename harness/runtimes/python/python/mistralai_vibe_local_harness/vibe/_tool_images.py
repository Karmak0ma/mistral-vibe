"""Shrink the images of a tool result before the result is saved.

Core shrinks an image when history takes it, which is after the step of its call. Until
then the saved Session holds the result in the call's own Action, in the request and the
result of its post-tool Hook and in Core's checkpoint. A few screenshots read in one step
passed the cap of one stored document that way, and the Session took no more input.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from dataclasses import dataclass
from typing import Literal

from mistralai_vibe_local_harness._native import shrink_image
from mistralai_vibe_local_harness.protocol import (
    RustBlobResourceContents,
    RustContentBlock,
    RustEmbeddedResourceContentBlock,
    RustEvent,
    RustHookCompletedEvent,
    RustImageContentBlock,
    RustPostToolCallHookResult,
    RustToolSucceededEvent,
    RustToolSuccessResult,
)
from mistralai_vibe_local_harness.vibe._file_images import is_image_media_type

type ToolImageFormat = Literal["auto", "keep"]

MAX_TOOL_IMAGE_SIDE = 1540
"""The longest side, in pixels, that Core keeps in history (``MAX_IMAGE_SIDE_PX``)."""


@dataclass(frozen=True, slots=True)
class ToolImageLimits:
    max_side: int = MAX_TOOL_IMAGE_SIDE
    format: ToolImageFormat = "auto"
    """``auto`` takes the smaller of PNG and JPEG, ``keep`` a PNG for a PNG."""


async def with_shrunk_images(event: RustEvent, limits: ToolImageLimits) -> RustEvent:
    """``event`` with the images of its tool result within ``limits``.

    An image that cannot be shrunk stays: Core puts a note in its place.
    """
    result = _tool_result(event)
    if result is None or not any(_image_data(block) for block in result.content):
        return event
    # Decoding a screenshot takes tens of milliseconds, without the GIL.
    content = await asyncio.to_thread(
        lambda: [_shrunk(block, limits) for block in result.content]
    )
    if all(new is old for new, old in zip(content, result.content, strict=True)):
        return event
    shrunk = result.model_copy(update={"content": content})
    if isinstance(event, RustToolSucceededEvent):
        return event.model_copy(update={"result": shrunk})
    assert isinstance(event, RustHookCompletedEvent)
    output = event.result.output.model_copy(update={"tool_result": shrunk})
    return event.model_copy(
        update={"result": event.result.model_copy(update={"output": output})}
    )


def _tool_result(event: RustEvent) -> RustToolSuccessResult | None:
    if isinstance(event, RustToolSucceededEvent):
        return event.result
    # A Hook can add an image or put back a large one.
    if isinstance(event, RustHookCompletedEvent) and isinstance(
        event.result, RustPostToolCallHookResult
    ):
        result = event.result.output.tool_result
        return result if isinstance(result, RustToolSuccessResult) else None
    return None


def _image_data(block: RustContentBlock) -> str | None:
    if isinstance(block, RustImageContentBlock):
        return block.data or None
    if (
        isinstance(block, RustEmbeddedResourceContentBlock)
        and isinstance(block.resource, RustBlobResourceContents)
        and is_image_media_type(block.resource.mime_type)
    ):
        return block.resource.blob or None
    return None


def _shrunk(block: RustContentBlock, limits: ToolImageLimits) -> RustContentBlock:
    data = _image_data(block)
    if data is None:
        return block
    try:
        raw = base64.b64decode(data, validate=True)
    except binascii.Error:
        return block
    shrunk = shrink_image(
        raw, max_side=limits.max_side, smallest=limits.format == "auto"
    )
    if shrunk is None:
        return block
    encoded, mime_type = base64.b64encode(shrunk[0]).decode("ascii"), shrunk[1]
    if isinstance(block, RustEmbeddedResourceContentBlock):
        resource = block.resource.model_copy(
            update={"blob": encoded, "mime_type": mime_type}
        )
        return block.model_copy(update={"resource": resource})
    return block.model_copy(update={"data": encoded, "mime_type": mime_type})


__all__ = [
    "MAX_TOOL_IMAGE_SIDE",
    "ToolImageFormat",
    "ToolImageLimits",
    "with_shrunk_images",
]
