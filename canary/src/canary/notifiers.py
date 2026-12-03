import asyncio
import base64
import hmac
import json
import time
from dataclasses import dataclass
from typing import Protocol

import httpx
from loguru import logger

from .config import BarkConfig, FeishuConfig
from .events import CheckEvent, format_message


class Notifier(Protocol):
    async def send(self, event: CheckEvent) -> None: ...


class DeliveryError(Exception):
    """A diagnostic suitable for logging without webhook URLs or credentials."""


def verify_receipt(body: bytes | bytearray, success_code: int) -> None:
    """Check the provider's application-level acknowledgement."""
    try:
        receipt = json.loads(body)
    except (ValueError, RecursionError):
        raise DeliveryError("JSON 响应解析失败") from None
    code = receipt.get("code") if isinstance(receipt, dict) else None
    if type(code) is not int:
        raise DeliveryError("响应缺少数值状态码")
    if code != success_code:
        raise DeliveryError(f"服务返回错误码 {code}")


async def _post(url: str, payload: dict, success_code: int) -> None:
    async with asyncio.timeout(10), httpx.AsyncClient(follow_redirects=False) as client:
        async with client.stream("POST", url, json=payload) as response:
            if not response.is_success:
                raise DeliveryError(f"HTTP {response.status_code}")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 65536:
                    raise DeliveryError("响应超过 64 KiB")
                body.extend(chunk)
    verify_receipt(body, success_code)


@dataclass(frozen=True)
class BarkNotifier:
    config: BarkConfig

    async def send(self, event: CheckEvent) -> None:
        title, body = format_message(event)
        await _post(
            self.config.server.rstrip("/") + "/push",
            {"device_key": self.config.device_key, "title": title, "body": body, "group": "Canary"},
            success_code=200,
        )


@dataclass(frozen=True)
class FeishuNotifier:
    config: FeishuConfig

    async def send(self, event: CheckEvent) -> None:
        title, body = format_message(event)
        payload = {"msg_type": "text", "content": {"text": f"{title}\n{body}"}}
        if self.config.secret is not None:
            timestamp = str(int(time.time()))
            key = f"{timestamp}\n{self.config.secret}".encode()
            payload["timestamp"] = timestamp
            payload["sign"] = base64.b64encode(hmac.digest(key, b"", "sha256")).decode("ascii")
        await _post(self.config.webhook, payload, success_code=0)


async def notify(channels: tuple[BarkConfig | FeishuConfig, ...], event: CheckEvent) -> None:
    async def deliver(index: int, channel: BarkConfig | FeishuConfig) -> None:
        notifier: Notifier
        if isinstance(channel, BarkConfig):
            name, notifier = "bark", BarkNotifier(channel)
        else:
            name, notifier = "feishu", FeishuNotifier(channel)
        try:
            await notifier.send(event)
        except Exception as exc:
            # HTTP client exceptions may embed URLs, including the bot token.
            detail = str(exc) if isinstance(exc, DeliveryError) else type(exc).__name__
            records = f"#{event.first_id}"
            if event.repeat_id is not None:
                records += f", #{event.repeat_id}"
            logger.warning("通知投递失败 · {}[{}] · {} · {} · {}", name, index, event.kind, records, detail)

    await asyncio.gather(*(
        deliver(index, channel) for index, channel in enumerate(channels, start=1) if event.kind in channel.events
    ))
