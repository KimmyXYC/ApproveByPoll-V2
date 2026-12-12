"""Persist Telegram operation intent before making externally visible changes."""

import re

from aiohttp import ClientConnectorError
from loguru import logger

from app.captcha import upload_photo


class Deferred(Exception):
    """Work is scheduled for retry or requires an administrator."""


class RateLimited(Deferred):
    def __init__(self, name, delay):
        self.name = name
        self.delay = delay


def retry_after(error, fallback):
    params = (getattr(error, "result_json", None) or {}).get("parameters") or {}
    delay = params.get("retry_after")
    if isinstance(delay, (int, float)) and delay > 0:
        return delay
    return fallback


class Rejected(Exception):
    """Telegram explicitly rejected a native poll; advanced fallback is safe."""


class PollUnavailable(Exception):
    """The poll cannot be stopped again; query its message for final totals."""


def error_summary(error):
    # Avoid logging URLs/token-bearing transport exception strings.
    code = getattr(error, "error_code", None)
    description = getattr(error, "description", "")
    return f"{type(error).__name__}: {code or 'transport'} {description}"[:500]


def parse_operation_error(reason):
    """Read both old SDK summaries and the startup retry limit format."""
    match = re.fullmatch(
        r"([a-zA-Z0-9_-]+): (?:\w+: )?(\d{3}|transport)\b *(.*)", reason or ""
    )
    return match.groups() if match else ("", "", "")


def member_not_found(code, description):
    return (
        code == 400
        and str(description).strip().lower().removeprefix("bad request: ")
        == "member not found"
    )


def user_deactivated(code, description):
    if code not in {400, 403}:
        return False
    description = str(description).strip().lower()
    for prefix in ("bad request: ", "forbidden: "):
        description = description.removeprefix(prefix)
    return description in {
        "user is deactivated",
        "input_user_deactivated",
        "user_deactivated",
    }


def targets_applicant(task, op):
    params = op.get("params", {})
    if op.get("policy") == "captcha_send":
        return params.get("chat_id") == task["user_chat_id"]
    return (
        op.get("method")
        in {
            "approve_chat_join_request",
            "decline_chat_join_request",
            "ban_chat_member",
            "get_chat_member",
        }
        and params.get("chat_id") == task["group_id"]
        and params.get("user_id") == task["user_id"]
    )


def saved_deactivation(task, op):
    if (
        not op
        or not targets_applicant(task, op)
        or op["state"] in {"success", "skipped"}
    ):
        return False
    if op.get("terminal_reason") == "user_deactivated":
        return True
    # Older versions stored only this sanitized summary, including the 403
    # misclassified as a permissions failure. Require an exact API error match.
    _, _, summary = (op.get("error") or "").partition(": ")
    code, _, description = summary.partition(" ")
    return code in {"400", "403"} and user_deactivated(int(code), description)


def poll_snapshot(poll):
    return dict(
        closed=bool(poll.is_closed),
        yes=int(poll.options[0].voter_count),
        no=int(poll.options[1].voter_count),
    )


def member_present(member):
    return member.status in {"member", "administrator", "creator"} or (
        member.status == "restricted" and getattr(member, "is_member", False)
    )


def serialize_result(result):
    if hasattr(result, "status"):
        return dict(status=result.status, is_member=getattr(result, "is_member", False))
    if hasattr(result, "message_id"):
        value = dict(message_id=result.message_id, chat_id=result.chat.id)
        if getattr(result, "poll", None):
            value["poll_id"] = result.poll.id
            value["poll"] = poll_snapshot(result.poll)
        return value
    if hasattr(result, "options"):
        return poll_snapshot(result)
    return result


class OperationRunner:
    def __init__(self, bot, store, clock):
        self.bot = bot
        self.store = store
        self.clock = clock

    async def attention(self, task, reason):
        await self.store.attention(task["uuid"], reason, self.clock())
        logger.warning(
            "Recovery requires administrator uuid={} reason={}", task["uuid"], reason
        )
        raise Deferred

    async def close_deactivated(self, task, name, op, error=None):
        op.update(state="failed", terminal_reason="user_deactivated", next_at=0)
        if error is not None:
            op["error"] = error_summary(error)
        # Persist proof first. If the following transaction fails, recovery can
        # finish closing without calling Telegram or claiming approval success.
        await self.store.save_operation(task["uuid"], name, op)
        await self.store.finish_external(
            task["uuid"], "closed", "user_deactivated", self.clock()
        )
        logger.info("Closed request for deactivated applicant uuid={}", task["uuid"])
        raise Deferred

    async def recover_deactivated(self, task):
        if task.get("applied"):
            return
        names = ["member_before_settle", "captcha"]
        if task.get("decision"):
            names.append("apply_" + str(task["decision"].get("generation", 0)))
        for name in names:
            op = await self.store.operation(task["uuid"], name)
            if saved_deactivation(task, op):
                await self.close_deactivated(task, name, op)

    async def reconcile(self, task, name, op):
        """Only confirm a verifiable desired state, never infer a rejection."""
        try:
            member = await self.bot.get_chat_member(task["group_id"], task["user_id"])
        except Exception as error:
            if user_deactivated(
                getattr(error, "error_code", None), getattr(error, "description", "")
            ):
                await self.close_deactivated(task, name, op, error)
            # Only HIDE_REQUESTER_MISSING proves the request is gone.
            if op.get("request_missing") and member_not_found(
                getattr(error, "error_code", None), getattr(error, "description", "")
            ):
                await self.store.finish_external(
                    task["uuid"], "closed", "request_missing", self.clock()
                )
                raise Deferred from error
            await self.retry(task, name, op, error, unknown=True)
        action = op["method"]
        if action in {"approve_chat_join_request", "decline_chat_join_request"} and (
            op.get("request_missing")
            or (action == "decline_chat_join_request" and member_present(member))
        ):
            await self.store.finish_external(
                task["uuid"],
                "approve" if member_present(member) else "closed",
                "request_missing" if op.get("request_missing") else "member_present",
                self.clock(),
            )
            raise Deferred
        confirmed = (
            action == "approve_chat_join_request"
            and (
                member.status in {"member", "administrator", "creator"}
                or (
                    member.status == "restricted"
                    and getattr(member, "is_member", False)
                )
            )
        ) or (action == "ban_chat_member" and member.status == "kicked")
        if confirmed:
            op.update(state="success", result=True, error=None)
            await self.store.save_operation(task["uuid"], name, op)
            return True
        await self.attention(task, f"uncertain_{name}")

    async def retry(self, task, name, op, error, unknown=False):
        op["attempts"] += 1
        delay = min(60, 2 ** min(op["attempts"], 6))
        op["rate_limited"] = getattr(error, "error_code", None) == 429
        if op["rate_limited"]:
            delay = retry_after(error, delay)
        op.update(
            state="unknown" if unknown else "pending",
            next_at=self.clock() + delay,
            error=error_summary(error),
        )
        await self.store.save_operation(task["uuid"], name, op)
        if op["attempts"] >= 10:
            if op["policy"] == "captcha_edit":
                op.update(state="skipped", next_at=0)
                await self.store.save_operation(task["uuid"], name, op)
            elif op["policy"] != "captcha_send":
                await self.attention(task, f"retries_exhausted_{name}: {op['error']}")
        if op["rate_limited"]:
            raise RateLimited(name, delay)
        raise Deferred

    async def call(
        self, task, name, method, params, policy="idempotent", optional=False
    ):
        op = await self.store.operation(task["uuid"], name)
        if op is None:
            op = dict(
                version=1,
                state="pending",
                attempts=0,
                next_at=0,
                method=method,
                params=params,
                policy=policy,
            )
            await self.store.save_operation(task["uuid"], name, op)
        if saved_deactivation(task, op):
            await self.close_deactivated(task, name, op)
        if op["state"] == "success":
            return op.get("result")
        if op["state"] == "skipped":
            return None
        if op["state"] == "rejected":
            raise Rejected
        if op["state"] == "unavailable":
            raise PollUnavailable
        remaining = op["next_at"] - self.clock()
        if remaining > 0:
            # Older snapshots only recorded the HTTP code in error_summary.
            limited = op.get("rate_limited")
            if limited is None:
                limited = (op.get("error") or "").partition(": ")[2].startswith("429 ")
            if limited:
                raise RateLimited(name, remaining)
            raise Deferred
        if op["state"] in {"in_flight", "unknown"}:
            if policy == "captcha_send":
                # Telegram has no idempotency key for sends. A callback can
                # recover this card's reference. Otherwise wait for expiry.
                raise Deferred
            if policy == "core_send":
                await self.attention(task, f"uncertain_{name}")
            if policy == "aux_send":
                op.update(state="skipped", error="delivery_unknown")
                await self.store.save_operation(task["uuid"], name, op)
                return None
            if policy == "approval":
                return await self.reconcile(task, name, op)
        op["state"] = "in_flight"
        await self.store.save_operation(task["uuid"], name, op)
        try:
            api = getattr(self.bot, op["method"])
            if name.startswith("captcha") and method in {
                "send_photo",
                "edit_message_media",
            }:
                result = await upload_photo(api, **op["params"])
            else:
                result = await api(**op["params"])
        except Exception as error:
            code = getattr(error, "error_code", None)
            description = str(getattr(error, "description", "")).lower()
            if targets_applicant(task, op) and user_deactivated(code, description):
                await self.close_deactivated(task, name, op, error)
            if code == 429:
                await self.retry(task, name, op, error)
            if name == "member_before_settle" and member_not_found(code, description):
                # This optional lookup cannot establish membership. Still require
                # the actual votes and a confirmed approval/decline response.
                logger.info(
                    "Member lookup unavailable uuid={} reason=member_not_found",
                    task["uuid"],
                )
                result = None
            elif code == 400 and (
                (
                    method == "delete_message"
                    and "message to delete not found" in description
                )
                or (
                    method.startswith("edit_message")
                    and "message is not modified" in description
                )
                or (
                    method == "unpin_chat_message"
                    and "message to unpin not found" in description
                )
            ):
                result = True
            elif (
                method == "stop_poll"
                and code == 400
                and not optional
                and (
                    "closed" in description
                    or "not found" in description
                    or "can't be stopped" in description
                )
            ):
                op.update(state="unavailable", error=error_summary(error))
                await self.store.save_operation(task["uuid"], name, op)
                raise PollUnavailable from error
            elif method == "send_poll" and code == 400:
                op.update(state="rejected", error=error_summary(error))
                await self.store.save_operation(task["uuid"], name, op)
                raise Rejected from error
            elif policy == "captcha_send" and (
                code == 403
                or (
                    code == 400
                    and any(
                        reason in description
                        for reason in (
                            "chat not found",
                            "user not found",
                            "peer_id_invalid",
                        )
                    )
                )
            ):
                op.update(state="skipped", error=error_summary(error))
                await self.store.save_operation(task["uuid"], name, op)
                return None
            elif code in {400, 401, 403}:
                if policy == "approval" and (
                    code in {401, 403}
                    or "rights" in description
                    or "permission" in description
                ):
                    op.update(state="pending", error=error_summary(error))
                    await self.store.save_operation(task["uuid"], name, op)
                    await self.attention(task, f"{name}: {op['error']}")
                if code == 400 and method in {
                    "approve_chat_join_request",
                    "decline_chat_join_request",
                }:
                    # Only this explicit Telegram error proves that there is no
                    # pending request. A left member or arbitrary 400 does not.
                    op["request_missing"] = "hide_requester_missing" in description
                op.update(state="unknown", error=error_summary(error))
                await self.store.save_operation(task["uuid"], name, op)
                if policy == "approval":
                    return await self.reconcile(task, name, op)
                if optional:
                    op["state"] = "skipped"
                    await self.store.save_operation(task["uuid"], name, op)
                    return None
                await self.attention(task, f"{name}: {op['error']}")
            elif policy == "captcha_send":
                await self.retry(
                    task,
                    name,
                    op,
                    error,
                    unknown=not isinstance(
                        error, (ClientConnectorError, ConnectionRefusedError)
                    ),
                )
            elif policy in {"core_send", "aux_send", "approval"}:
                op.update(state="unknown", error=error_summary(error))
                await self.store.save_operation(task["uuid"], name, op)
                if policy == "approval":
                    return await self.reconcile(task, name, op)
                if policy == "aux_send":
                    op["state"] = "skipped"
                    await self.store.save_operation(task["uuid"], name, op)
                    return None
                await self.attention(task, f"uncertain_{name}")
            else:
                await self.retry(task, name, op, error)
        # A DB failure here deliberately leaves in_flight persisted. Recovery must
        # reconcile it; it must not report success or issue a second unsafe send.
        op.update(state="success", result=serialize_result(result), error=None)
        await self.store.save_operation(task["uuid"], name, op)
        return op["result"]
