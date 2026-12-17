import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any

import httpx
from loguru import logger

from .config import CprConfig


MISSING_ACCOUNT_EMAIL = "邮箱未提供"
_TRANSIENT_HTTP_STATUSES = (502, 503, 504)


class CprError(RuntimeError):
    """A CPR admin failure suitable for logging."""


class _UnconfirmedWrite(CprError):
    """The server may have applied the write before its response was lost."""


@dataclass(frozen=True)
class CprAccount:
    id: str
    email: str | None
    status: str

    @property
    def display_email(self) -> str:
        return self.email or MISSING_ACCOUNT_EMAIL


@dataclass(frozen=True)
class CprRound:
    config: CprConfig
    probe_group_id: str
    target_group_id: str
    probe_api_key: str = field(repr=False)
    drift_group_id: str | None
    probe_name: str
    recovery_group_id: str | None = None


def _find_name(records: list[dict[str, Any]], name: str, kind: str) -> dict[str, Any] | None:
    matches = [record for record in records if record.get("name") == name]
    if not matches:
        return None
    if len(matches) > 1:
        raise CprError(f"CPR 有多个同名{kind} {name!r}")
    record = matches[0]
    if not isinstance(record.get("id"), str) or not record["id"]:
        raise CprError(f"CPR {kind} {name!r} 缺少有效 ID")
    return record


def resolve_name(records: list[dict[str, Any]], name: str, kind: str) -> dict[str, Any]:
    record = _find_name(records, name, kind)
    if record is None:
        raise CprError(f"CPR 找不到{kind} {name!r}")
    return record


def _items(data: dict[str, Any]) -> list[dict[str, Any]]:
    items = data.get("items")
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise CprError("CPR 返回了无效的列表")
    return items


def _group_ids(record: dict[str, Any]) -> list[str]:
    groups = record.get("groups")
    if not isinstance(groups, list) or any(
        not isinstance(group, dict) or not isinstance(group.get("id"), str) for group in groups
    ):
        raise CprError("CPR 返回了无效的分组关系")
    return [group["id"] for group in groups]


def transferred_group_ids(groups: list[str], source: str, destination: str) -> list[str]:
    if source not in groups:
        raise CprError("CPR 账号已离开源分组")
    updated = [group for group in groups if group != source]
    if destination not in updated:
        updated.append(destination)
    return updated


class CprClient:
    """Manage each Canary worker's dedicated probe group and client key."""

    def __init__(self, config: CprConfig):
        self.config = config
        self._http = httpx.AsyncClient(
            base_url=config.base_url,
            headers={"x-api-key": config.admin_api_key},
            timeout=config.timeout_seconds,
            follow_redirects=False,
        )

    async def __aenter__(self) -> CprClient:
        await self._http.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._http.__aexit__(exc_type, exc, traceback)

    async def _request(
        self,
        method: str,
        route: str,
        *,
        params: dict[str, str | int] | None = None,
        json: dict[str, Any] | None = None,
        repeatable: bool = False,
    ) -> dict[str, Any]:
        action = f"CPR {method} /api/admin/{route}"
        can_replay = method == "GET" or repeatable
        for attempt in range(self.config.max_retries + 1):
            try:
                response = await self._http.request(method, f"api/admin/{route}", params=params, json=json)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as error:
                reason = type(error).__name__
                message = f"{action} 请求失败（{reason}: {error}）"
                unsent = isinstance(error, (httpx.ConnectTimeout, httpx.ConnectError, httpx.PoolTimeout))
                if not (can_replay or unsent):
                    raise _UnconfirmedWrite(message) from error
                if attempt == self.config.max_retries:
                    raise CprError(message) from error
            except (httpx.HTTPError, httpx.InvalidURL) as error:
                raise CprError(f"{action} 请求失败（{type(error).__name__}: {error}）") from error
            else:
                if (response.status_code not in _TRANSIENT_HTTP_STATUSES or not can_replay
                        or attempt == self.config.max_retries):
                    break
                reason = f"HTTP {response.status_code}"
            logger.warning("{} 遇到 {} · {} 秒后重试 {}/{}", action, reason, self.config.retry_delay_seconds,
                           attempt + 1, self.config.max_retries)
            await asyncio.sleep(self.config.retry_delay_seconds)
        try:
            envelope = response.json()
        except (ValueError, RecursionError) as error:
            if response.is_success:
                raise CprError(f"{action} 返回了无效的 JSON（{error}）") from error
            envelope = None
        if not response.is_success:
            detail = response.text.strip()
            if isinstance(envelope, dict) and envelope.get("message"):
                detail = str(envelope["message"])
                if "code" in envelope:
                    detail = f"{envelope['code']} {detail}"
            reason = f" · {detail}" if detail else ""
            message = f"{action} 返回 HTTP {response.status_code}{reason}"
            if not can_replay and response.status_code in _TRANSIENT_HTTP_STATUSES:
                raise _UnconfirmedWrite(message)
            raise CprError(message)
        if isinstance(envelope, dict) and envelope.get("code") == 200 and isinstance(envelope.get("data"), dict):
            return envelope["data"]
        raise CprError(f"{action} 返回了无效的响应")

    async def _page_items(self, route: str, **filters: str) -> AsyncIterator[dict[str, Any]]:
        page = 1
        while True:
            data = await self._request("GET", route, params={**filters, "page": page, "pageSize": 100})
            pagination = data.get("page")
            total_pages = pagination.get("totalPages") if isinstance(pagination, dict) else None
            if type(total_pages) is not int or total_pages < 0 or pagination.get("page") != page:
                raise CprError(f"CPR {route} 返回了无效的分页信息")
            for item in _items(data):
                yield item
            if page >= total_pages:
                return
            page += 1

    async def _find_probe_key(self, name: str) -> dict[str, Any] | None:
        params: dict[str, str | int] = {"limit": 100, "search": name}
        records = []
        cursors = set()
        while True:
            data = await self._request("GET", "client-keys", params=params)
            records.extend(_items(data))
            cursor = data.get("nextCursor")
            if cursor is None:
                return _find_name(records, name, "客户端密钥")
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise CprError("CPR client-keys 返回了无效的分页游标")
            cursors.add(cursor)
            params["cursor"] = cursor

    async def _prepare_probe_group(self, groups: list[dict[str, Any]], name: str) -> str:
        group = _find_name(groups, name, "分组")
        if group is None:
            try:
                created = await self._request(
                    "POST", "account-groups/create", json={"name": name, "color": "#808080FF"},
                )
            except _UnconfirmedWrite:
                logger.warning("创建 CPR 探针组 {!r} 的结果待确认，按名称查询", name)
                current = [g async for g in self._page_items("account-groups/options", search=name)]
                group = _find_name(current, name, "分组")
                if group is None:
                    raise
            else:
                if not isinstance(created.get("id"), str) or not created["id"]:
                    raise CprError("CPR 未返回新建探针组的 ID")
                group = {"id": created["id"], "enabled": True}
        probe_id = group["id"]

        # A stale account can belong to several probe groups. Clear them serially
        # before workers start updating account memberships.
        try:
            await self.clear(probe_id)
        except CprError as error:
            raise CprError(f"清理 CPR 探针组 {name!r} 失败 · {error}") from error

        if group.get("enabled") is not True:
            result = await self._request("POST", "account-groups/enable", json={"id": probe_id}, repeatable=True)
            if result.get("id") != probe_id:
                raise CprError("CPR 未确认探针组已启用")
        return probe_id

    async def _prepare_probe_key(self, name: str, probe_id: str) -> str:
        key = await self._find_probe_key(name)
        if key is None:
            try:
                secret = await self._request(
                    "POST", "client-keys/create",
                    json={"name": name, "groupIds": [probe_id], "maxConcurrency": 0, "requestsPerMinute": 0},
                )
            except _UnconfirmedWrite:
                logger.warning("创建 CPR 探针密钥 {!r} 的结果待确认，按名称查询", name)
                key = await self._find_probe_key(name)
                if key is None:
                    raise
            else:
                if not isinstance(secret.get("id"), str) or not secret["id"]:
                    raise CprError("CPR 未返回新建探针密钥的 ID")
        if key is not None:
            key_id = key["id"]
            key_groups = _group_ids(key)
            if key.get("enabled") is not True or key_groups != [probe_id]:
                result = await self._request(
                    "POST", "client-keys/batch-update",
                    json={"ids": [key_id], "enabled": True, "groupIds": [probe_id]},
                    repeatable=True,
                )
                if result.get("updated") != 1:
                    raise CprError("CPR 未确认探针密钥已更新")
            secret = await self._request("GET", "client-keys/reveal", params={"id": key_id})
            if secret.get("id") != key_id:
                raise CprError("CPR 返回了其他密钥的凭证")

        plaintext = secret.get("plaintextKey")
        if not isinstance(plaintext, str) or not plaintext.strip():
            raise CprError("CPR 未返回所选探针密钥的凭证")
        return plaintext

    async def _configured_groups(self) -> tuple[list[dict[str, Any]], str, str | None, str | None]:
        groups = [group async for group in self._page_items("account-groups/options")]
        target_id = resolve_name(groups, self.config.target_group_name, "分组")["id"]
        drift_id = None
        if self.config.drift_group_name is not None:
            drift_id = resolve_name(groups, self.config.drift_group_name, "分组")["id"]
        recovery_id = None
        if self.config.recovery_group_name is not None:
            recovery_id = resolve_name(groups, self.config.recovery_group_name, "分组")["id"]
        return groups, target_id, drift_id, recovery_id

    async def _prepare_route(
        self, groups: list[dict[str, Any]], name: str, target_id: str, drift_id: str | None, recovery_id: str | None,
    ) -> CprRound:
        probe_id = await self._prepare_probe_group(groups, name)
        plaintext = await self._prepare_probe_key(name, probe_id)
        return CprRound(self.config, probe_id, target_id, plaintext, drift_id, name, recovery_id)

    async def prepare(self) -> list[CprRound]:
        groups, target_id, drift_id, recovery_id = await self._configured_groups()
        return [
            await self._prepare_route(groups, self.config.probe_name(worker), target_id, drift_id, recovery_id)
            for worker in range(1, self.config.workers + 1)
        ]

    async def prepare_account(self, email: str) -> tuple[CprRound, str, CprAccount]:
        """Locate a single managed account before preparing a dedicated manual probe."""
        email = email.strip()
        if not email or not email.isprintable():
            raise CprError("请提供账号邮箱")
        name = f"{self.config.probe_prefix}:manual"
        groups, target_id, drift_id, recovery_id = await self._configured_groups()
        matches: dict[str, tuple[str, CprAccount]] = {}
        for source_id in (target_id, recovery_id, drift_id):
            if source_id is None:
                continue
            for account in await self.members(source_id, search=email):
                if account.email is not None and account.email.casefold() == email.casefold():
                    matches.setdefault(account.id, (source_id, account))
        if not matches:
            raise CprError(f"CPR 巡检分组中找不到邮箱 {email!r}")
        if len(matches) > 1:
            raise CprError(f"CPR 巡检分组中有多个账号使用邮箱 {email!r}")
        source_id, account = next(iter(matches.values()))
        if account.status != "normal":
            raise CprError(f"CPR 账号 {account.display_email} 当前状态为 {account.status}")
        route = await self._prepare_route(groups, name, target_id, drift_id, recovery_id)
        return route, source_id, account

    async def members(self, group_id: str, *, search: str | None = None) -> list[CprAccount]:
        accounts = []
        filters = {"groupId": group_id}
        if search is not None:
            filters["search"] = search
        async for item in self._page_items("accounts", **filters):
            account_id = item.get("id")
            email = item.get("email")
            status = item.get("status")
            if (
                not isinstance(account_id, str)
                or not account_id
                or not isinstance(status, str)
                or not status
                or (email is not None and not isinstance(email, str))
            ):
                raise CprError("CPR 返回了无效的账号")
            if email is not None:
                email = email.strip() or None
            accounts.append(CprAccount(account_id, email, status))
        return accounts

    async def _account(self, account_id: str) -> dict[str, Any]:
        data = await self._request("GET", "accounts/detail", params={"accountId": account_id})
        record = data.get("account")
        if not isinstance(record, dict) or record.get("id") != account_id:
            raise CprError("CPR 返回了无效的账号详情")
        return record

    async def _set_account_groups(self, account_id: str, group_ids: list[str]) -> None:
        result = await self._request(
            "POST", "accounts/batch-update", json={"accountIds": [account_id], "groupIds": group_ids},
            repeatable=True,
        )
        if result.get("accountIds") != [account_id]:
            raise CprError("CPR 未确认账号分组已更新")

    async def move(self, account_id: str, source_group_id: str, destination_group_id: str) -> None:
        groups = _group_ids(await self._account(account_id))
        await self._set_account_groups(account_id, transferred_group_ids(groups, source_group_id, destination_group_id))

    async def clear(self, probe_group: str) -> None:
        members = await self.members(probe_group)
        for account in members:
            groups = _group_ids(await self._account(account.id))
            if probe_group in groups:
                await self._set_account_groups(account.id, [group for group in groups if group != probe_group])
        if members and await self.members(probe_group):
            raise CprError("CPR 探针组仍有残留账号")

    async def select(self, account_id: str, route: CprRound, source_group_id: str) -> bool:
        """Return False if the queued account is no longer normal."""
        probe = route.probe_group_id
        await self.clear(probe)
        account = await self._account(account_id)
        if account.get("status") != "normal":
            return False
        groups = _group_ids(account)
        if source_group_id not in groups:
            raise CprError("CPR 账号已离开源分组")
        if probe not in groups:
            await self._set_account_groups(account_id, [*groups, probe])

        members = await self.members(probe)
        if [account.id for account in members] != [account_id]:
            raise CprError("CPR 账号的探针组隔离验证失败")
        return True
