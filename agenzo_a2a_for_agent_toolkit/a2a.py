"""Self-contained A2A transport for the Agenzo orchestrator.

Deliberately depends only on ``httpx`` (no ``a2a-sdk``): the JSON-RPC envelope and the card
extraction are simple and stable enough to build/parse directly. This mirrors the reference
implementation in ``agenzo-agent-orchestrator-base/scripts/prod/a2a_common.py`` while dropping
all interactive prompts (the chat agent drives instead).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from agenzo_a2a_for_agent_toolkit.flow import (
    BAGGAGE_HEADER,
    build_baggage,
    new_flow_id,
)

logger = logging.getLogger("agenzo_a2a")


class AuthError(RuntimeError):
    """Onboarding (register / token exchange) failed, with a human-readable reason."""


def _short(text: str | None, limit: int = 400) -> str:
    return (text or "").strip().replace("\n", " ")[:limit]


# ─────────────────────────────────────────────────────────────────────────────
# Request construction (JSON-RPC 2.0 over the A2A message endpoints)
# ─────────────────────────────────────────────────────────────────────────────
def _rpc(parts: list[dict[str, Any]], context_id: str | None, streaming: bool) -> dict[str, Any]:
    message: dict[str, Any] = {"messageId": uuid4().hex, "role": "user", "parts": parts}
    if context_id:
        message["contextId"] = context_id  # one context per conversation → server session_id
    return {
        "jsonrpc": "2.0",
        "id": uuid4().hex,
        "method": "message/stream" if streaming else "message/send",
        "params": {"message": message},
    }


def text_body(text: str, context_id: str | None, streaming: bool = False) -> dict[str, Any]:
    """Natural-language turn (a single TextPart)."""
    return _rpc([{"kind": "text", "text": text}], context_id, streaming)


def data_body(data: dict[str, Any], context_id: str | None, streaming: bool = False) -> dict[str, Any]:
    """Structured card action (a single DataPart), e.g. ``{component, action, payload}``."""
    return _rpc([{"kind": "data", "data": data}], context_id, streaming)


# ─────────────────────────────────────────────────────────────────────────────
# Response parsing (blocking single-JSON or streamed SSE both supported)
# ─────────────────────────────────────────────────────────────────────────────
def _part_root(p: Any) -> dict[str, Any]:
    if not isinstance(p, dict):
        return {}
    return p.get("root") if isinstance(p.get("root"), dict) else p


def cards_and_texts(task: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Collect all DataPart envelopes + all TextPart strings from a Task (history + status.message)."""
    cards: list[dict[str, Any]] = []
    texts: list[str] = []
    msgs = list(task.get("history") or [])
    status = task.get("status")
    if isinstance(status, dict) and isinstance(status.get("message"), dict):
        msgs.append(status["message"])
    for m in msgs:
        if not isinstance(m, dict):
            continue
        for p in m.get("parts") or []:
            root = _part_root(p)
            if root.get("kind") == "text" and isinstance(root.get("text"), str):
                texts.append(root["text"])
            elif root.get("kind") == "data" and isinstance(root.get("data"), dict):
                cards.append(root["data"])
    return cards, texts


def _iter_sse_data(raw: str) -> Iterator[str]:
    """Yield each SSE block's joined ``data:`` payload (a JSON string) from a raw event stream."""
    for block in raw.split("\n\n"):
        data_str = "".join(
            line[len("data:"):].strip() for line in block.splitlines() if line.startswith("data:")
        )
        if data_str:
            yield data_str


def sse_frames(raw: str) -> list[dict[str, Any]]:
    """Parse a raw SSE stream into the list of JSON-RPC frame objects it carried (best-effort).

    Each frame is one ``event:/data:`` block's parsed ``data`` object (e.g. a
    ``SendStreamingMessageSuccessResponse`` whose ``result`` is a ``TaskStatusUpdateEvent`` /
    ``Message`` / ``Task``). Non-JSON blocks are skipped. Used both to find the final Task and to
    surface the raw frames for protocol inspection."""
    frames: list[dict[str, Any]] = []
    for data_str in _iter_sse_data(raw):
        try:
            obj = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            frames.append(obj)
    return frames


def final_task(raw: str | None) -> dict[str, Any] | None:
    """Extract the final Task ``result`` from a response (single JSON, or SSE with many frames)."""
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.startswith("{"):  # blocking: whole body is one JSON-RPC response
        try:
            obj = json.loads(raw)
            res = obj.get("result") if isinstance(obj, dict) else None
            return res if isinstance(res, dict) else None
        except json.JSONDecodeError:
            return None
    # streaming: last `data:` frame whose result kind == "task" (else last result)
    last_task: dict[str, Any] | None = None
    last_result: dict[str, Any] | None = None
    for obj in sse_frames(raw):
        res = obj.get("result") if isinstance(obj, dict) else None
        if isinstance(res, dict):
            last_result = res
            if res.get("kind") == "task":
                last_task = res
    return last_task or last_result


def task_state(task: dict[str, Any]) -> str:
    st = task.get("status") if isinstance(task, dict) else None
    return str(st.get("state") or "") if isinstance(st, dict) else ""


# Action metadata the orchestrator already sends on each card. Preserving it lets the chat agent
# drive **generically** (no hardcoded per-domain cheat-sheet): the payload for an action is exactly
# the fields named in ``carries``, plus any ``requires`` fields; ``scenario`` means the action navigates to another scenario;
# ``capability``/``data_ref``/``callback`` describe out-of-band steps (e.g. open_url → callback).
#
# ``role``/``component``/``payload``/``confirm_of``/``retry_of`` matter for the orchestrator's two
# **base-level** cards (``confirmation`` and ``error``). Their single action does NOT belong to the
# card it arrives on — it points back at the action that was just blocked or that just failed, on
# ANOTHER component. Dropping ``component`` left the agent with an action id and no idea where to
# send it (the card's own ``component`` is ``confirmation``, which has no such action); dropping
# ``payload`` lost the only machine-readable statement of what to add when re-sending (for the
# confirmation card that is ``{"confirm": true}`` — and the orchestrator only reads confirmation
# from the payload, never from the action's top level). ``confirm_of``/``retry_of`` mark the action
# as a RE-SEND rather than a new step; ``role`` tells confirm/retry apart from an ordinary action.
#
# ``requires``：该动作 payload 必须带、值由调用方自己给（卡片 data 里没有）的字段清单，形如
# ``[{"field": "idempotency_key", "description": "..."}]``；逐笔写写成 ``selected_rates[].idempotency_key``
# 这类「列表[].字段」。不投影的话模型看不到它，写动作会因缺幂等键被编排器拒掉。
_ACTION_KEYS = (
    "id",
    "dispatch",
    "carries",
    "requires",
    "scenario",
    "capability",
    "data_ref",
    "callback",
    "refresh",
    "role",
    "component",
    "payload",
    "confirm_of",
    "retry_of",
)


def _norm_action(a: Any) -> dict[str, Any] | None:
    """Keep the action's meaningful fields (drop absent ones so the envelope stays compact)."""
    if not isinstance(a, dict):
        return None
    out = {k: a[k] for k in _ACTION_KEYS if a.get(k) is not None}
    return out or None


def _norm_actions(actions: Any) -> list[dict[str, Any]]:
    return [na for a in (actions or []) if (na := _norm_action(a)) is not None]


# ─────────────────────────────────────────────────────────────────────────────
# Tool-output slimming: denylist projection + opaque-token handle-ization
#
# The orchestrator returns rich cards (hotel prose + dozens of image URLs + every room's image
# array + policies; flight per-segment baggage tables; and ~800-char opaque `product_token`/`pt_…`
# blobs). Passed verbatim into the MCP client's context they blow the window in a few turns and the
# flow gets summarized mid-booking. We slim the *model-facing view only* — the raw payload still
# goes on the wire to the orchestrator, and is logged verbatim (DEBUG trace) / retrievable via
# ``inspect()`` — so nothing is lost for driving or auditing.
#
# Two invariants keep this safe (see server.py + README):
#   1. carries-safe: the denylist holds only heavy *content* keys (media/prose/policy tables), never
#      the id/token keys an action's ``carries`` names — so no field needed to build an ``act``
#      payload is ever dropped.
#   2. round-trippable tokens: a long opaque token is replaced by a short handle via ``mint_handle``
#      (a per-session codec owned by the bridge). ``act`` resolves the handle back to the real token
#      before sending, so the orchestrator always receives the real value.
# ─────────────────────────────────────────────────────────────────────────────

# Heavy *content* keys dropped from card ``data`` wherever they appear (nested too). Curated to hold
# only media/prose/policy fields — never an id/token an action ``carries``.
_DEFAULT_HEAVY_KEYS: frozenset[str] = frozenset(
    {
        # hotel.detail / rooms — verbose media & prose the agent never needs to drive the flow
        "images", "image", "main_image", "appearance_image",
        "intro", "description", "description_html",
        "facilities", "comment", "comments",
        "hotel_certificates", "hotel_text_policies", "hotel_structured_policies",
        "special_instructions", "tips", "living_room_beds",
        # flight.offer-list — per-segment baggage tables + verbose per-fare change/refund policy
        # prose. Each of the 8 offers carries these, so they dominate the offer-list card that the
        # model reads only to let the user PICK a flight (by price / airline / cabin / times). The
        # change/refund policy detail is post-selection and is re-fetchable via verify/order-detail,
        # so dropping it here is safe. NOTE (carries-safe): none of these is an id/token any action
        # ``carries`` — selection/settlement keys (product_token, price_key*, identifier, order_no,
        # payment_*) are deliberately NOT listed and stay intact.
        "baggage_rules",
        "refund_rules", "change_rules", "refund_original_text", "change_original_text",
    }
)

# Parent keys whose whole subtree is request data the caller must send back, not display prose: heavy
# keys are NOT dropped under them. ``description`` is a hotel prose key above, but a Visa authorization's
# ``mandates[].description`` / ``mandate.description`` is a field the platform requires on the create call.
_HEAVY_EXEMPT_PARENTS: frozenset[str] = frozenset({"mandates", "mandate"})

# Only strings this long AND made purely of token/base64 characters (no spaces/`:`, so names,
# addresses and image URLs are excluded) are treated as opaque tokens. 64 cleanly separates the
# ~800-char product_token from meaningful short ids (order_id/charge_no/session_id ≈ 20-30 chars).
_DEFAULT_TOKEN_MIN_LEN = 64
_TOKEN_CHARSET = re.compile(r"^[A-Za-z0-9_\-=./+]+$")


def _looks_opaque(s: str, min_len: int) -> bool:
    return len(s) >= min_len and _TOKEN_CHARSET.match(s) is not None


def _project(
    value: Any,
    *,
    heavy_keys: frozenset[str],
    mint: Callable[[str], str] | None,
    token_min_len: int,
    str_cap: int,
    exempt: bool = False,
) -> Any:
    """Recursively drop heavy keys, handle-ize opaque tokens, and optionally cap long strings.

    ``exempt``: inside a :data:`_HEAVY_EXEMPT_PARENTS` subtree (e.g. ``mandates``) heavy keys are kept."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if k in heavy_keys and not exempt:
                continue
            out[k] = _project(
                v,
                heavy_keys=heavy_keys,
                mint=mint,
                token_min_len=token_min_len,
                str_cap=str_cap,
                exempt=exempt or k in _HEAVY_EXEMPT_PARENTS,
            )
        return out
    if isinstance(value, list):
        return [
            _project(
                v,
                heavy_keys=heavy_keys,
                mint=mint,
                token_min_len=token_min_len,
                str_cap=str_cap,
                exempt=exempt,
            )
            for v in value
        ]
    if isinstance(value, str):
        if mint is not None and _looks_opaque(value, token_min_len):
            return mint(value)
        if str_cap and len(value) > str_cap:
            return value[:str_cap] + "…"
        return value
    return value


def normalize_task(
    task: dict[str, Any] | None,
    *,
    mint_handle: Callable[[str], str] | None = None,
    heavy_keys: frozenset[str] | None = None,
    token_min_len: int = _DEFAULT_TOKEN_MIN_LEN,
    str_cap: int = 0,
) -> dict[str, Any]:
    """Turn a Task into a compact, chat-friendly shape: ``{state, text, cards[], primary_component}``.

    Card ``actions`` (and list ``item_actions``) keep the full driving contract the orchestrator
    sends — notably ``carries`` (the exact payload fields for that action) and ``scenario`` (a
    scenario-navigation action). This is what lets the agent advance **without** a hardcoded,
    per-domain cheat-sheet: it reads the last card's ``component`` + ``actions[].id`` and copies the
    ``carries`` fields (or the form's ``data`` fields) into the ``act`` payload.

    Card ``data`` is **projected** to keep the MCP client's context small (see the block above):
      - ``heavy_keys`` (default :data:`_DEFAULT_HEAVY_KEYS`) are dropped wherever they appear. Pass
        an empty set to disable dropping.
      - when ``mint_handle`` is given, opaque tokens (≥ ``token_min_len`` token-charset chars) are
        replaced by short handles both in ``data`` and in the rendered ``text``; the bridge resolves
        them back before sending an ``act``. Without it, tokens pass through verbatim.
      - ``str_cap`` (0 = off) truncates any other over-long string as a last-resort backstop.

    When at least one token handle is minted this turn, the result also carries ``token_handles`` =
    ``{"handles": [...], "note": "..."}`` — a self-describing hint telling the model that a ``@tokN``
    value is a *usable reference* to pass back verbatim (the bridge resolves it to the real token on
    ``act``), so it never needs to recover the real token or re-run the search to "get a usable" one.
    Domain-agnostic: it describes only the handle convention, never any card/field name.
    """
    if not isinstance(task, dict):
        return {"state": "", "text": "", "cards": [], "primary_component": None}
    keys = _DEFAULT_HEAVY_KEYS if heavy_keys is None else heavy_keys
    cards_raw, texts = cards_and_texts(task)

    minted: list[tuple[str, str]] = []
    mint: Callable[[str], str] | None = None
    if mint_handle is not None:
        def mint(real: str) -> str:  # records (real, handle) so we can scrub the text too
            handle = mint_handle(real)
            minted.append((real, handle))
            return handle

    cards: list[dict[str, Any]] = []
    for env in cards_raw:
        if not isinstance(env, dict):
            continue
        data = env.get("data")
        projected = (
            _project(data, heavy_keys=keys, mint=mint, token_min_len=token_min_len, str_cap=str_cap)
            if isinstance(data, (dict, list))
            else data
        )
        cards.append(
            {
                "component": env.get("component"),
                "kind": env.get("kind"),
                "data": projected,
                "actions": _norm_actions(env.get("actions")),
                "item_actions": _norm_actions(env.get("item_actions")),
            }
        )

    text = "\n".join(t for t in texts if t)
    # Keep the rendered text consistent with the projected data: swap any opaque token that also
    # appears verbatim in the text (e.g. "Product Token: pt_…") for its handle. Longest-first so a
    # token that is a prefix of another can't partially clobber it.
    for real, handle in sorted(minted, key=lambda p: len(p[0]), reverse=True):
        if real:
            text = text.replace(real, handle)

    result: dict[str, Any] = {
        "state": task_state(task),
        "text": text,
        "cards": cards,
        "primary_component": cards[-1]["component"] if cards else None,
    }
    # Self-describing hint for the handles minted THIS turn: tell the model a @tokN value is a usable
    # reference (pass it back verbatim; the bridge resolves it on ``act``), so it does not treat the
    # handle as a redaction to recover or re-query. Only present when something was actually minted —
    # a turn that touched no long tokens is byte-for-byte unchanged. Domain-agnostic (no card/field).
    if minted:
        handles = list(dict.fromkeys(h for _real, h in minted))
        result["token_handles"] = {
            "handles": handles,
            "note": (
                "Values shown as @tokN are SHORT HANDLES standing in for long opaque tokens, swapped "
                "only to save context. A handle is directly USABLE: when an action's `carries` names "
                "such a field, copy the @tokN value VERBATIM into the act() payload — the bridge "
                "restores the real token before it reaches the orchestrator. You never need the real "
                "token. Do NOT treat @tokN as redacted/lost, do NOT ask the user for it, and do NOT "
                "re-run the search to 'get a usable token' (that just starts a fresh, re-priced list "
                "with new handles). Handles are valid for THIS session."
            ),
        }
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Raw protocol inspection: capture the exact A2A request/response for debugging
# ─────────────────────────────────────────────────────────────────────────────
def _context_of(body: dict[str, Any]) -> str | None:
    """Best-effort extract of ``params.message.contextId`` from a JSON-RPC A2A body."""
    try:
        return body["params"]["message"].get("contextId")
    except (KeyError, TypeError, AttributeError):
        return None


_CARD_SECRET_KEYS = ("cvv", "expiry")


def _redact_card(value: Any) -> Any:
    """返回脱敏副本：任意层级里名为 ``card`` 的对象，``number`` 只留后 4 位，``cvv`` / ``expiry`` 置空。

    只用于 DEBUG 日志与 inspect() 的记录，不影响发往编排器的请求。"""
    if isinstance(value, list):
        return [_redact_card(v) for v in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for key, val in value.items():
        if key == "card" and isinstance(val, dict):
            masked = dict(val)
            number = "".join(ch for ch in str(masked.get("number") or "") if ch.isdigit())
            if number:
                masked["number"] = "****" + number[-4:]
            for secret in _CARD_SECRET_KEYS:
                if masked.get(secret):
                    masked[secret] = "***"
            out[key] = masked
        else:
            out[key] = _redact_card(val)
    return out


def _cap(text: str, maxlen: int) -> str:
    """Truncate ``text`` to ``maxlen`` chars (0 = no cap), appending a truncation note."""
    if maxlen and len(text) > maxlen:
        return text[:maxlen] + f"\n…[truncated {len(text) - maxlen} chars]"
    return text


def _curl_repro(record: dict[str, Any]) -> str:
    """Build a copy-pasteable ``curl`` that reproduces the captured request.

    The Bearer token is shown as ``$AGENZO_A2A_TOKEN`` (never the real value) so the line is safe
    to share; set that env var (or paste your own token) to replay it."""
    parts = [f"curl -X {record.get('method', 'POST')} '{record.get('url', '')}'"]
    parts.append("  -H 'Content-Type: application/json'")
    parts.append("  -H 'Authorization: Bearer '\"$AGENZO_A2A_TOKEN\"")
    if record.get("transport") == "stream":
        parts.append("  -H 'Accept: text/event-stream'")
    body = json.dumps(record.get("request") or {}, ensure_ascii=False)
    parts.append(f"  -d '{body}'")
    return " \\\n".join(parts)


def exchange_view(record: dict[str, Any], *, maxlen: int = 0) -> dict[str, Any]:
    """Render a captured exchange into a faithful, inspectable dict.

    Surfaces the exact request body plus the response as both raw text (``response_raw``) and,
    best-effort, structured form (``response_json`` for a blocking JSON-RPC reply, or
    ``response_frames`` for a streamed SSE reply). Includes a ``curl`` reproduction."""
    raw = record.get("response") or ""
    view: dict[str, Any] = {
        "seq": record.get("seq"),
        "ts": record.get("ts"),
        "kind": record.get("kind"),
        "transport": record.get("transport"),
        "method": record.get("method"),
        "url": record.get("url"),
        "context_id": record.get("context_id"),
        # 跨服务查全链路就用这个键：trace 只覆盖一个轮次，context_id 只覆盖一个会话。
        "flow_id": record.get("flow_id"),
        "status": record.get("status"),
        "request": record.get("request"),
        "response_raw": _cap(raw, maxlen),
    }
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            view["response_json"] = json.loads(stripped)
        except json.JSONDecodeError:
            view["response_json"] = None
    elif stripped:
        frames = sse_frames(raw)
        if frames:
            view["response_frames"] = frames
    view["curl"] = _curl_repro(record)
    return view


# ─────────────────────────────────────────────────────────────────────────────
# Bridge: holds the async client + a cached short-lived token, drives A2A turns
# ─────────────────────────────────────────────────────────────────────────────
class A2ABridge:
    def __init__(self, cfg: Any) -> None:
        self.cfg = cfg
        self._client = httpx.AsyncClient(timeout=cfg.HTTP_TIMEOUT)
        self._token: str | None = None
        self._member_id: str = cfg.MEMBER_ID
        self._lock = asyncio.Lock()
        # flow_id —— 当前这一次用户任务的关联键（见 flow.py）。本桥是唯一知道「订单会话与
        # 支付会话属于同一次任务」的角色（支付会话是它代为开的），所以它在这里铸造一次，
        # 并在两个会话上带同一个值。
        self._flow_id: str | None = None
        # Raw-exchange capture (for inspect() / debug output). Bounded ring buffer; each turn's
        # exact request body + response text is recorded here so integrators can see the real A2A
        # protocol that the normalized tool output hides.
        self.debug: bool = bool(getattr(cfg, "DEBUG", False))
        self._maxlen: int = int(getattr(cfg, "DEBUG_MAXLEN", 20000))
        buffer = max(1, int(getattr(cfg, "DEBUG_BUFFER", 50)))
        self._exchanges: deque[dict[str, Any]] = deque(maxlen=buffer)
        self._seq: int = 0

    # ── raw-exchange capture / retrieval ──────────────────────────────────────
    def _record(
        self,
        *,
        kind: str,
        transport: str,
        method: str,
        url: str,
        request_body: dict[str, Any],
        status: int,
        response_text: str,
    ) -> dict[str, Any]:
        """Append one exchange to the ring buffer and emit a DEBUG log line. Returns the record."""
        self._seq += 1
        record = {
            "seq": self._seq,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "kind": kind,
            "transport": transport,
            "method": method,
            "url": url,
            "context_id": _context_of(request_body),
            # 记下本次交换所属的任务，这样 inspect() 不用翻服务器日志就能回答「这笔的
            # flow_id 是什么」——它是跨服务查全链路的那个键。
            "flow_id": self._flow_id,
            # 只脱敏记录副本：卡号只留后 4 位，CVV / 有效期不留。线上发出去的请求体不变。
            "request": _redact_card(request_body),
            "status": status,
            # Cap stored response to bound memory; exposure re-caps as needed.
            "response": _cap(response_text, self._maxlen),
        }
        self._exchanges.append(record)
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "A2A %s %s -> HTTP %s\n  request:  %s\n  response: %s",
                transport,
                url,
                status,
                json.dumps(record["request"], ensure_ascii=False),
                record["response"],
            )
        return record

    def recent_exchanges(
        self, limit: int | None = None, context_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return captured exchanges (oldest→newest), optionally filtered by ``context_id`` and
        capped to the most recent ``limit`` entries."""
        items = list(self._exchanges)
        if context_id:
            items = [e for e in items if e.get("context_id") == context_id]
        if limit is not None and limit >= 0:
            items = items[-limit:]
        return items

    def last_exchange(self, context_id: str | None = None) -> dict[str, Any] | None:
        """Return the most recent captured exchange (optionally for a given ``context_id``)."""
        items = self.recent_exchanges(context_id=context_id)
        return items[-1] if items else None

    @property
    def buffer_capacity(self) -> int | None:
        """Max number of raw exchanges retained in the ring buffer."""
        return self._exchanges.maxlen

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def flow_id(self) -> str | None:
        """当前任务的 ``flow_id``（还没开始任何任务时为 ``None``）。"""
        return self._flow_id

    def start_new_flow(self) -> str:
        """开启一次**新**任务：铸一个新 ``flow_id`` 并设为当前值。

        由 ``book()`` 调用——它的语义就是「开一段新的会话」。强制换新而不是复用，否则同一
        个进程里先后办的两件事会被并进同一条旅程，按 flow_id 查会捞出不相干的订单。
        """
        self._flow_id = new_flow_id()
        return self._flow_id

    def ensure_flow(self) -> str:
        """返回当前 ``flow_id``，没有则铸一个。

        由支付类入口（``start_payment`` / ``start_token_creation``）调用：它们开的是**同一次
        任务**里的独立支付会话，必须沿用当前值——这正是 flow_id 存在的理由。仅当调用方没先
        ``book()`` 就直接开支付（如独立收款、单独铸 token）时才铸新的。
        """
        if not self._flow_id:
            self._flow_id = new_flow_id()
        return self._flow_id

    @property
    def member_id(self) -> str:
        return self._member_id

    async def set_member(self, member_id: str) -> None:
        """Switch the acting member (JWT sub). Forces a token re-exchange on next call."""
        member_id = (member_id or "").strip()
        if member_id and member_id != self._member_id:
            self._member_id = member_id
            self._token = None

    # ── discovery ────────────────────────────────────────────────────────────
    async def agent_card(self) -> dict[str, Any]:
        url = f"{self.cfg.BASE_URL}/a2a/agents/{self.cfg.AGENT_ID}/.well-known/agent-card.json"
        resp = await self._client.get(url, timeout=15)
        resp.raise_for_status()
        return resp.json()

    # ── auth: api_key (env / file / register) → short-lived token ─────────────
    def _read_key_file(self) -> str | None:
        try:
            p = Path(self.cfg.API_KEY_FILE)
            if not p.is_file():
                return None
            for line in p.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s and not s.startswith("#"):
                    return s
        except OSError:
            return None
        return None

    def _save_key_file(self, api_key: str) -> None:
        try:
            p = Path(self.cfg.API_KEY_FILE)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                "# agenzo-a2a-for-agent-toolkit developer api_key (auto-saved on first register).\n"
                "# gitignored (*.local). Do not commit.\n" + api_key + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass

    async def _register(self) -> str:
        # 通用免鉴权前缀下的 A2A 上线端点：公网部署时 nginx 把 /orch-public/* 与 /a2a/* 一起反代到
        # orchestrator-base，故 register/token 与后续 /a2a 落到同一服务（token 由该服务验签）。
        url = f"{self.cfg.BASE_URL}/orch-public/auth/register"
        payload: dict[str, str] = {"name": self.cfg.AGENT_NAME}
        if self.cfg.INVITATION_CODE:
            payload["invitation_code"] = self.cfg.INVITATION_CODE
        try:
            resp = await self._client.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise AuthError(f"cannot reach orchestrator at {url}: {exc}") from exc
        if resp.status_code == 200:
            body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            api_key = body.get("api_key") if isinstance(body, dict) else None
            if api_key:
                self._save_key_file(api_key)
                return api_key
            raise AuthError(f"register returned 200 but no api_key: {_short(resp.text)}")
        raise AuthError(
            f"register failed (HTTP {resp.status_code}): {_short(resp.text)}. "
            "Set AGENZO_A2A_API_KEY (or AGENZO_A2A_API_KEY_FILE) to reuse a key, "
            "or AGENZO_A2A_INVITATION_CODE to self-register."
        )

    async def _exchange_token(self, api_key: str) -> str:
        # 见 _register：走通用免鉴权前缀，确保与 /a2a 落到同一 orchestrator-base（token 同源验签）。
        url = f"{self.cfg.BASE_URL}/orch-public/auth/token"
        try:
            resp = await self._client.post(url, json={"api_key": api_key, "member_id": self._member_id})
        except httpx.HTTPError as exc:
            raise AuthError(f"cannot reach orchestrator at {url}: {exc}") from exc
        if resp.status_code == 200:
            token = resp.json().get("access_token")
            if token:
                return token
            raise AuthError(f"token exchange returned 200 but no access_token: {_short(resp.text)}")
        raise AuthError(f"token exchange failed (HTTP {resp.status_code}): {_short(resp.text)}")

    async def ensure_token(self, *, force: bool = False) -> str:
        if self._token and not force:
            return self._token
        async with self._lock:
            if self._token and not force:
                return self._token
            api_key = (self.cfg.API_KEY or "").strip() or self._read_key_file()
            if not api_key:
                api_key = await self._register()
            self._token = await self._exchange_token(api_key)
            return self._token

    # ── driving turns (with a single 401 re-auth retry) ───────────────────────
    def _context_headers(self) -> dict[str, str]:
        """本次任务要带给下游的关联头（当前只有 ``baggage`` 里的 ``flow_id``）。

        一处构造、各出站点复用，避免「A2A 带了、工具端点忘了带」这类逐点遗漏。没有
        flow_id 时返回空字典，调用方可以无条件 ``headers.update(...)``。
        """
        baggage = build_baggage(self._flow_id)
        return {BAGGAGE_HEADER: baggage} if baggage else {}

    async def _raw_post(self, body: dict[str, Any], token: str) -> tuple[int, str]:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            **self._context_headers(),
        }
        base, agent = self.cfg.BASE_URL, self.cfg.AGENT_ID
        if self.cfg.STREAM:
            url = f"{base}/a2a/agents/{agent}/v1/message:stream"
            buf = ""
            async with self._client.stream(
                "POST", url, json=body, headers={**headers, "Accept": "text/event-stream"}
            ) as resp:
                if resp.status_code >= 400:
                    err = (await resp.aread()).decode(errors="replace")
                    self._record(
                        kind="a2a", transport="stream", method="POST", url=url,
                        request_body=body, status=resp.status_code, response_text=err,
                    )
                    return resp.status_code, err
                async for chunk in resp.aiter_text():
                    buf += chunk
            self._record(
                kind="a2a", transport="stream", method="POST", url=url,
                request_body=body, status=200, response_text=buf,
            )
            return 200, buf
        url = f"{base}/a2a/agents/{agent}/v1/message:send"
        resp = await self._client.post(url, json=body, headers=headers)
        self._record(
            kind="a2a", transport="send", method="POST", url=url,
            request_body=body, status=resp.status_code, response_text=resp.text,
        )
        return resp.status_code, resp.text

    async def _drive(self, body: dict[str, Any]) -> tuple[int, str]:
        token = await self.ensure_token()
        status, text = await self._raw_post(body, token)
        if status == 401:  # token likely expired → re-exchange once and retry
            token = await self.ensure_token(force=True)
            status, text = await self._raw_post(body, token)
        return status, text

    # ── calling the orchestrator's authed utility endpoints (non-A2A, e.g. /tools/*) ──
    async def _raw_tool_post(
        self, path: str, payload: dict[str, Any], token: str
    ) -> tuple[int, str]:
        url = f"{self.cfg.BASE_URL}{path}"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            **self._context_headers(),
        }
        resp = await self._client.post(url, json=payload, headers=headers)
        self._record(
            kind="tool", transport="http", method="POST", url=url,
            request_body=payload, status=resp.status_code, response_text=resp.text,
        )
        return resp.status_code, resp.text

    async def call_tool(self, path: str, payload: dict[str, Any]) -> tuple[int, str]:
        """POST a JSON payload to an orchestrator utility endpoint (e.g. ``/orch-public/tools/resolve-location``).

        Mirrors :meth:`_drive`'s single 401 re-auth retry, but targets a plain HTTP endpoint (not the
        A2A message transport). Used by the geocoding / pickup-time tools so the chat agent can resolve
        place names + times to real coordinates/epoch before submitting a ride."""
        token = await self.ensure_token()
        status, text = await self._raw_tool_post(path, payload, token)
        if status == 401:  # token likely expired → re-exchange once and retry
            token = await self.ensure_token(force=True)
            status, text = await self._raw_tool_post(path, payload, token)
        return status, text

    async def send_text(self, context_id: str, text: str) -> tuple[int, str]:
        return await self._drive(text_body(text, context_id, self.cfg.STREAM))

    async def send_action(
        self, context_id: str, component: str, action: str, payload: dict[str, Any] | None
    ) -> tuple[int, str]:
        data = {"component": component, "action": action, "payload": payload or {}}
        return await self._drive(data_body(data, context_id, self.cfg.STREAM))
