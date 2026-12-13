import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from http import HTTPStatus
from urllib.parse import parse_qs, urlsplit

from canary.config import CprConfig
from canary.cpr import CprClient, CprError


def response(data, status=HTTPStatus.OK):
    body = json.dumps({"code": status, "data": data}).encode()
    return (
        f"HTTP/1.1 {status} {status.phrase}\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode() + body


class CprRequestsTest(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def client(self, *replies, max_retries=2):
        requests = []
        replies = iter(replies)

        async def handle(reader, writer):
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                request_line, *lines = head.decode("ascii").strip().split("\r\n")
                method, target, _ = request_line.split()
                headers = dict(line.lower().split(":", 1) for line in lines)
                body = await reader.readexactly(int(headers.get("content-length", 0)))
                requests.append((method, target, json.loads(body) if body else None))

                reply = next(replies, None)
                if reply is None:
                    # Leave the socket open until the client times out and disconnects.
                    await reader.read()
                else:
                    writer.write(reply)
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        config = CprConfig(
            base_url=f"http://127.0.0.1:{port}", admin_api_key="test-admin",
            probe_prefix="Canary", target_group_name="Target",
            timeout_seconds=0.2, max_retries=max_retries, retry_delay_seconds=0,
        )
        async with server, CprClient(config) as client, asyncio.timeout(3):
            yield client, requests

    async def test_read_timeouts_stop_at_the_configured_attempt_count(self):
        for retries, attempts in ((0, 1), (2, 3)):
            with self.subTest(retries=retries):
                async with self.client(max_retries=retries) as (client, requests):
                    with self.assertRaisesRegex(CprError, "ReadTimeout"):
                        await client.members("target")
                self.assertEqual(len(requests), attempts)

    async def test_setting_account_groups_retries_after_disconnection(self):
        async with self.client(
            response({"account": {"id": "account", "groups": [{"id": "source"}]}}),
            b"",
            response({"accountIds": ["account"]}),
        ) as (client, requests):
            await client.move("account", "source", "destination")

        posts = [(target, body) for method, target, body in requests if method == "POST"]
        self.assertEqual(posts, [
            ("/api/admin/accounts/batch-update", {"accountIds": ["account"], "groupIds": ["destination"]}),
        ] * 2)

    async def test_gateway_failure_recovers_and_authentication_errors_are_final(self):
        page = {"items": [], "page": {"page": 1, "totalPages": 1}}
        async with self.client(response({}, HTTPStatus.GATEWAY_TIMEOUT), response(page)) as (client, requests):
            self.assertEqual(await client.members("target"), [])
            self.assertEqual(len(requests), 2)

        for status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
            with self.subTest(status=status):
                async with self.client(response({}, status)) as (client, requests):
                    with self.assertRaisesRegex(CprError, f"HTTP {status}"):
                        await client.members("target")
                self.assertEqual(len(requests), 1)

    async def test_create_read_timeouts_confirm_resources_by_name(self):
        page = {"page": 1, "totalPages": 1}
        probe_group = {"id": "probe", "name": "Canary:1", "enabled": True}
        probe_key = {"id": "key", "name": "Canary:1", "enabled": True, "groups": [{"id": "probe"}]}

        async with self.client(
            response({"items": [{"id": "target", "name": "Target"}], "page": page}),
            None,
            response({"items": [probe_group], "page": page}),
            response({"items": [], "page": page}),
            response({"items": []}),
            None,
            response({"items": [probe_key]}),
            response({"id": "key", "plaintextKey": "probe-secret"}),
        ) as (client, requests):
            [route] = await client.prepare()

        self.assertEqual(route.probe_group_id, "probe")
        self.assertEqual(route.probe_api_key, "probe-secret")
        posts = [(target, body["name"]) for method, target, body in requests if method == "POST"]
        self.assertEqual(posts, [
            ("/api/admin/account-groups/create", "Canary:1"),
            ("/api/admin/client-keys/create", "Canary:1"),
        ])
        searches = [urlsplit(target) for method, target, _ in requests if method == "GET"]
        self.assertEqual([request.path for request in searches if parse_qs(request.query).get("search") == ["Canary:1"]], [
            "/api/admin/account-groups/options",
            "/api/admin/client-keys",
            "/api/admin/client-keys",
        ])
