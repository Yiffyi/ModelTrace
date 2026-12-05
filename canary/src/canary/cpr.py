from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any

import httpx

from .config import CprConfig


MISSING_ACCOUNT_EMAIL = "邮箱未提供"


class CprError(RuntimeError):
    """A CPR admin failure suitable for logging."""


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


def resolve_name(records: list[dict[str, Any]], name: str, kind: str) -> dict[str, Any]:
    matches = [record for record in records if record.get("name") == name]
    if not matches:
        raise CprError(f"CPR 找不到{kind} {name!r}")
    if len(matches) > 1:
        raise CprError(f"CPR 有多个同名{kind} {name!r}")
    record = matches[0]
    if not isinstance(record.get("id"), str) or not record["id"]:
        raise CprError(f"CPR {kind} {name!r} 缺少有效 ID")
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
    """Manage the dedicated Canary probe group and its client key."""

    def __init__(self, config: CprConfig):
        self.config = config
        self._http = httpx.AsyncClient(
            base_url=config.base_url,
            headers={"x-api-key": config.admin_api_key},
            timeout=10,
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
    ) -> dict[str, Any]:
        action = f"CPR {method} /api/admin/{route}"
        try:
            response = await self._http.request(method, f"api/admin/{route}", params=params, json=json)
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            raise CprError(f"{action} 请求失败（{type(error).__name__}: {error}）") from error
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
            raise CprError(f"{action} 返回 HTTP {response.status_code}{reason}")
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

    async def _probe_key(self, name: str) -> dict[str, Any]:
        params: dict[str, str | int] = {"limit": 100, "search": name}
        records = []
        cursors = set()
        while True:
            data = await self._request("GET", "client-keys", params=params)
            records.extend(_items(data))
            cursor = data.get("nextCursor")
            if cursor is None:
                return resolve_name(records, name, "客户端密钥")
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise CprError("CPR client-keys 返回了无效的分页游标")
            cursors.add(cursor)
            params["cursor"] = cursor

    async def prepare(self) -> CprRound:
        groups = [group async for group in self._page_items("account-groups/options")]
        probe = resolve_name(groups, self.config.probe_group_name, "分组")
        target = resolve_name(groups, self.config.target_group_name, "分组")
        drift_id = None
        if self.config.drift_group_name is not None:
            drift_id = resolve_name(groups, self.config.drift_group_name, "分组")["id"]
        key = await self._probe_key(self.config.probe_key_name)
        key_id = key["id"]
        reveal = await self._request("GET", "client-keys/reveal", params={"id": key_id})
        plaintext = reveal.get("plaintextKey")
        if reveal.get("id") != key_id or not isinstance(plaintext, str) or not plaintext.strip():
            raise CprError("CPR 未返回所选探针密钥的凭证")

        key_groups = _group_ids(key)
        if key.get("enabled") is not True or key_groups != [probe["id"]]:
            await self._request(
                "POST", "client-keys/batch-update",
                json={"ids": [key_id], "enabled": True, "groupIds": [probe["id"]]},
            )
        if probe.get("enabled") is not True:
            await self._request("POST", "account-groups/enable", json={"id": probe["id"]})
        return CprRound(self.config, probe["id"], target["id"], plaintext, drift_id)

    async def members(self, group_id: str) -> list[CprAccount]:
        accounts = []
        async for item in self._page_items("accounts", groupId=group_id):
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
