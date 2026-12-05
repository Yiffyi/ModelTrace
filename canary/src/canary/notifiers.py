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
from .events import CheckEvent, NotificationEvent, format_message


class Notifier(Protocol):
    async def send(self, event: NotificationEvent) -> None: ...


class DeliveryError(Exception):
    """The notification service returned an unsuccessful or invalid response."""


def verify_receipt(body: bytes | bytearray, success_code: int) -> None:
    """Check the provider's application-level acknowledgement."""
    try:
        receipt = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise DeliveryError(f"JSON 响应解析失败 · {exc}") from exc
    code = receipt.get("code") if isinstance(receipt, dict) else None
    if type(code) is not int:
        raise DeliveryError("响应缺少数值状态码")
    if code != success_code:
        message = receipt.get("msg") or receipt.get("message")
        detail = f" · {message}" if isinstance(message, str) and message else ""
        raise DeliveryError(f"服务返回错误码 {code}{detail}")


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

    async def send(self, event: NotificationEvent) -> None:
        title, markdown = format_message(event)
        await _post(
            self.config.server.rstrip("/") + "/push",
            {"device_key": self.config.device_key, "title": title, "markdown": markdown, "group": "Canary"},
            success_code=200,
        )


@dataclass(frozen=True)
class FeishuNotifier:
    config: FeishuConfig

    async def send(self, event: NotificationEvent) -> None:
        title, markdown = format_message(event)
        payload = {
            "msg_type": "interactive",
            "card": {
                "schema": "2.0",
                "header": {"title": {"tag": "plain_text", "content": title}},
                "body": {"elements": [{"tag": "markdown", "content": markdown}]},
            },
        }
        if self.config.secret is not None:
            timestamp = str(int(time.time()))
            key = f"{timestamp}\n{self.config.secret}".encode()
            payload["timestamp"] = timestamp
            payload["sign"] = base64.b64encode(hmac.digest(key, b"", "sha256")).decode("ascii")
        await _post(self.config.webhook, payload, success_code=0)


async def notify(channels: tuple[BarkConfig | FeishuConfig, ...], event: NotificationEvent) -> None:
    async def deliver(index: int, channel: BarkConfig | FeishuConfig) -> None:
        notifier: Notifier
        if isinstance(channel, BarkConfig):
            name, notifier = "bark", BarkNotifier(channel)
        else:
            name, notifier = "feishu", FeishuNotifier(channel)
        try:
            await notifier.send(event)
        except Exception as exc:
            detail = str(exc) or type(exc).__name__
            subject = f"{event.kind} · #{event.batch.id}" if isinstance(event, CheckEvent) else event.kind
            logger.warning("通知投递失败 · {}[{}] · {} · {}", name, index, subject, detail)

    await asyncio.gather(*(
        deliver(index, channel) for index, channel in enumerate(channels, start=1) if event.kind in channel.events
    ))
