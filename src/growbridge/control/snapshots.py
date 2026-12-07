"""Device-test snapshots: the content digest of a channel's saved block, and the check that a
whole-block restore request still matches the snapshot it was taken from."""

from collections.abc import Mapping
from typing import Any

from growbridge.archive.ids import content_digest
from growbridge.archive.models import Channel
from growbridge.control import refusals
from growbridge.ports import ActionRequest, ChannelSnapshot


def snapshot_digest(
    channel: Channel, block: Mapping[str, Any], power_block: Mapping[str, Any] | None = None
) -> str:
    """A snapshot's content digest; the power block counts only when there is one, so a
    snapshot without it keeps the digest it always had."""
    content: dict[str, Any] = {"channel": channel.value, "block": dict(block)}
    if power_block is not None:
        content["power_block"] = dict(power_block)
    return content_digest(content)


def check_snapshot(request: ActionRequest, snapshot: ChannelSnapshot) -> None:
    """Refuse a restore whose snapshot was altered or whose request does not match it."""
    expected = snapshot_digest(snapshot.channel, snapshot.block, snapshot.power_block)
    if snapshot.block_digest != expected:
        raise refusals.restore_invalid("the snapshot was changed")
    if request.channel is not snapshot.channel or request.level != (snapshot.level or 0):
        raise refusals.restore_invalid("the request does not match the snapshot")
