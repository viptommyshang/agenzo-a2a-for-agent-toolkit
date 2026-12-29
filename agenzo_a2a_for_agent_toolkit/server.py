"""FastMCP server: lets AI agents drive the Agenzo A2A orchestrator to book hotels/flights.

Design
------
The orchestrator speaks a *domain-agnostic card protocol*: every step returns one or more cards
(``{component, kind, data, actions}``) and you advance by sending a structured action referencing
one of ``actions[].id`` with a payload built from the previous card's ``data``. These tools are a
thin, **stateful** bridge over that protocol — the chat agent is the client that reads cards, asks
the user what it needs, and calls the next tool. New domains/schemas work with zero changes here.

Standalone payment & refund (merchant-independent)
--------------------------------------------------
Besides paying WITHIN an order (see ``start_payment``), the platform exposes three standalone,
merchant-independent flows — just ``book(...)`` them in natural language and drive with ``act(...)``
like any other scenario (no code changes here):
  - **make a payment** (``pay`` scenario): pick a bound card, then a **confirm card**
    (``payment.pay-confirm``) shows amount + currency — you MUST get the USER's explicit ``confirm``
    before any money moves. Routing follows the chosen card's brand, same generic loop: UnionPay →
    ``payment.action-required`` (``open_url`` passkey → ``paid`` → poll) then the charge is captured
    and ``payment.pay-result`` is returned; Mastercard → ``payment.card-action-required``
    (``open_url`` 3DS → ``paid`` → ``poll`` ``payment.card-await`` until terminal) then
    ``payment.card-result``. A successful charge returns a ``charge_no`` — keep it for refunds.
  - **refund** (``refund`` scenario): give the ``charge_no`` (or ``payment_token_id``) and an optional
    partial amount; a **confirm card** (``payment.refund-confirm``) requires the USER's explicit
    ``confirm`` before the refund is issued; ``payment.refund-result`` returns the outcome.
  - **create a network token** (``create-token`` scenario): create a network token for a
    bound card WITHOUT charging — pick a card (or, when the user already named the card, pass its
    ``payment_method_id`` to ``start_token_creation`` to skip the picker), then it is minted by the
    CARD BRAND on ALL THREE
    rails: UnionPay (``open_url`` checkout passkey → poll to ACTIVE), Visa (``open_url`` payment_url
    FIDO passkey → poll to ACTIVE), or Mastercard — an acquiring-gateway Mastercard mints
    SYNCHRONOUSLY (no browser step), while a Mastercard AGENT PAY card needs an authentication page
    on EVERY mint (``payment.mc-action-required``: ``open_url`` → ``paid`` → poll ``payment.await``
    until it returns ``payment.token-result``). No charge and no ``charge_no`` occur;
    ``payment.token-result`` returns the ``payment_token_id`` (+ status).
    NOTE: minting is NOT UnionPay-only here — EVERY listed brand mints. (``start_payment`` hands a
    picked Visa / Mastercard card back as a ``payment_method_id``, but paying an order still defaults to
    a token minted from that card here; ``payment_method_id`` settles only with an explicit
    ``direct_card_charge=true`` user choice, and never for a Mastercard Agent Pay card.)
  - **payment authorizations** (also ``create-token``): the user can authorize a card (only one whose card-list row shows
    ``supports_authorization: true``) for ONE payment
    ("just this once"), for SEVERAL payments with a total limit and a validity period ("from now on,
    $50 in total within an hour, $10 now"), or with a separate limit and expiry per store ("store A up
    to $50, store B up to $200, valid two hours"). Start it with ``book(<the user's words, verbatim>)``
    (NOT ``start_token_creation``, which has no such options). After a several-times authorization is
    ACTIVE, more amounts are taken WITHOUT the cardholder via ``book("take another $30 from
    authorization ptk_…")`` (``draw-credential``; "this is the last one" closes it); the authorization is
    cancelled with ``book("revoke authorization ptk_…")`` (``revoke-token``) and a held token is charged
    with ``book("charge token ptk_…")`` (``charge-token``). See ``guide()``, PAYMENT AUTHORIZATIONS.
Never auto-confirm a funds action (pay/refund) — always surface the confirm card's amount to the
user and only send ``confirm`` after they approve. Drive the whole sub-flow with structured
``act(...)`` (no free-text ``send_message`` mid-payment).

Tools
-----
- ``discover()``            – agent card (which domains/skills are available: bookable + lookupable).
- ``configure(...)``        – override orchestrator connection settings at runtime.
- ``guide()``              – domain-agnostic driving law + LIVE domains/scenarios (from the card).
- ``book(request)``        – start a TRANSACTION from natural language (order / card / payment).
- ``lookup(request)``      – READ-ONLY information lookup from natural language (prices, market data,
                             web & news search, social, SEO, research). Questions go here, not to
                             ``book``; some lookups are billed per call.
- ``send_message(sid,txt)``– natural-language turn (answer a server follow-up).
- ``act(sid,comp,action,payload)`` – structured card action (the main driver).
- ``poll(sid,comp)``       – re-check an ``*-await`` card (``action:"poll"``).
- ``start_payment(...)``   – separate payment session (pick/verify a card before confirming).
- ``open_url(url)``        – open a checkout/enrollment page in the local browser.
- ``resolve_location(addr)``            – geocode a place name → {lat,lng,timezone} (ride: before submit).
- ``resolve_pickup_time(dt,tz)``        – local datetime → UTC epoch (ride: scheduled pickupTime).
- ``inspect(sid,limit)``   – dump the exact A2A JSON-RPC request/response exchanges (debugging).

Protocol visibility
-------------------
The normal tools return a normalized ``{state, text, cards[]}`` view of each A2A Task — the exact
JSON-RPC traffic is NEVER inlined into tool results (that would bloat the chat context). To see the
raw A2A protocol:
  - Set ``AGENZO_A2A_DEBUG=1`` (or ``configure(debug="1")``) to LOG each exchange (request body +
    response) to stderr, and to ``AGENZO_A2A_LOG_FILE`` when that path is configured. This goes to
    the log only, not into the model context.
  - Call ``inspect()`` any time (independent of the flag) to pull the captured raw exchanges on
    demand: request body, response frames, ``url``/``status``, and a ``curl`` reproduction.
"""

from __future__ import annotations

import json
import re
import webbrowser
from datetime import datetime
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from mcp.server.fastmcp import FastMCP

from . import config as cfg
from .a2a import A2ABridge, AuthError, exchange_view, final_task, normalize_task, _short

mcp = FastMCP(
    "agenzo-travel",
    instructions=(
        "To DO anything here — book, add a card, pay, authorize, revoke, or register an agent / a Visa Agent "
        "('注册 agent', 'register an agent', '开通 Visa agent') — call book(<the user's words, verbatim>) and let "
        "the card it returns ask for the details; do not answer such a request in plain text and do not collect "
        "the details in chat yourself. Questions about prices, market data, news or research go to lookup(...). "
        "A confirmation card is shown to the user first; confirm only after they clearly agree in a later message. "
        "Talk to the user like a person at the service: never mention tool names, card names (payment.*), "
        "'data' or field keys; when a result has ask_user_for, ask for exactly those items in plain words."
    ),
)

_bridge: A2ABridge | None = None
# session_id → {"context_id", "kind"}. context_id == session_id (one A2A context per session).
_sessions: dict[str, dict[str, str]] = {}

# Runtime config overrides (set by configure() tool or env vars)
_runtime_cfg: dict[str, Any] = {}


# ── Per-session opaque-token vault (tool-output slimming) ─────────────────────
# a2a.normalize_task shows the model a short handle (e.g. "@tok1") instead of an ~800-char opaque
# product_token/pt_… blob. This vault remembers handle → real token per session so ``act`` can swap
# the handle back to the real value BEFORE it goes on the wire — the orchestrator always receives
# the real token, and the trace log records the real value, so nothing is lost for driving/auditing.
class _TokenVault:
    """Bidirectional short-handle codec for one session's opaque tokens (in-memory, per session)."""

    __slots__ = ("_h2r", "_r2h", "_n")

    def __init__(self) -> None:
        self._h2r: dict[str, str] = {}
        self._r2h: dict[str, str] = {}
        self._n = 0

    def mint(self, real: str) -> str:
        """Return a stable short handle for ``real`` (same real → same handle within the session)."""
        handle = self._r2h.get(real)
        if handle is None:
            self._n += 1
            handle = f"@tok{self._n}"
            self._h2r[handle] = real
            self._r2h[real] = handle
        return handle

    def resolve(self, value: str) -> str:
        """Swap a handle back to its real token; pass through anything that isn't a known handle."""
        return self._h2r.get(value, value)


_token_vaults: dict[str, _TokenVault] = {}
# 每个会话见过的卡片动作声明：``{session_id: {"<component>#<action>": {"carries": (...)}}}``。
# 由 :func:`_remember_card_actions` 在每轮结果上填充，供 :func:`_is_settle_action` 按声明（而非
# 按组件名 substring 猜测）判定"这个动作是否会实际扣款"。
_action_decls: dict[str, dict[str, dict[str, Any]]] = {}
# 每个会话见过的**入口 form 卡**的标量预填字段：``{session_id: {component: {field: value}}}``。
# 编排器在 form 卡的 ``data`` 里按抽取结果预填 llm_field（如 ``list_statuses="ACTIVE,DISABLED,…"``），
# 但表单是**无状态**的：客户端提交时必须把这些值回传，否则编排器 capture 步回落字段默认值（如列卡
# 只列 ACTIVE、看不到停用卡）。由 :func:`_remember_card_actions` 记下每张 form 卡的标量预填，
# :func:`act` 在提交时为被调用方**漏传**的字段用它兜底（调用方显式给的值永远优先）。只存标量、跳过
# 数组/对象——像 ``ride.search`` 的 ``required_fields``/``missing_required`` 是**展示用元信息**、不是提交字段。
_form_prefills: dict[str, dict[str, dict[str, Any]]] = {}


def _vault(session_id: str) -> _TokenVault:
    v = _token_vaults.get(session_id)
    if v is None:
        v = _TokenVault()
        _token_vaults[session_id] = v
    return v


def _walk_resolve(value: Any, vault: _TokenVault) -> Any:
    if isinstance(value, dict):
        return {k: _walk_resolve(x, vault) for k, x in value.items()}
    if isinstance(value, list):
        return [_walk_resolve(x, vault) for x in value]
    if isinstance(value, str):
        return vault.resolve(value)
    return value


def _resolve_handles(session_id: str, payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """Swap any minted handle in an outgoing ``act`` payload back to its real opaque token.

    No-op when the session minted no handles (vault absent/empty), so a payload that never touched a
    handle-ized card passes through unchanged."""
    v = _token_vaults.get(session_id)
    if not v or not payload:
        return payload
    return _walk_resolve(payload, v)


def _get_bridge() -> A2ABridge:
    global _bridge
    if _bridge is None:
        # Apply runtime overrides to config module
        if _runtime_cfg:
            for key, val in _runtime_cfg.items():
                if hasattr(cfg, key) and val not in (None, ""):
                    setattr(cfg, key, val)
        # (Re)configure logging with the effective settings before the bridge starts tracing.
        cfg.setup_logging()
        _bridge = A2ABridge(cfg)
    return _bridge


def _reset_bridge() -> None:
    """Force re-creation of bridge with updated config."""
    global _bridge
    if _bridge is not None:
        import asyncio
        try:
            asyncio.get_event_loop().create_task(_bridge.aclose())
        except Exception:
            pass
    _bridge = None


def _new_session(kind: str) -> str:
    sid = uuid4().hex
    _sessions[sid] = {"context_id": sid, "kind": kind}
    return sid


def _ctx(session_id: str) -> str:
    s = _sessions.get(session_id)
    return s["context_id"] if s else session_id


# 代下单会话 → 本工具生成的幂等键（同一会话内的 act 沿用，见 :func:`act`）。
_checkout_keys: dict[str, str] = {}


def _new_checkout_key(checkout_url: str) -> str:
    """``<merchant>-<uuid4>``：每次新订单一个全新的键，不含任何卡信息。"""
    host = (urlparse(str(checkout_url or "")).hostname or "").removeprefix("www.")
    merchant = re.sub(r"[^a-z0-9]+", "-", host.lower()).strip("-")[:40] or "checkout"
    return f"{merchant}-{uuid4().hex}"


_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")


def _local_time(epoch: float) -> str:
    """epoch 秒 → 本机本地时间 ``YYYY-MM-DD HH:MM``（给用户看，不用 UTC）。"""
    return datetime.fromtimestamp(epoch).astimezone().strftime("%Y-%m-%d %H:%M")


def _localize_iso(text: str) -> str:
    """文字里的 ISO 时间（服务端写的是 UTC）改成本机本地时间。"""
    return _ISO_TS_RE.sub(
        lambda m: _local_time(datetime.fromisoformat(m.group().replace("Z", "+00:00")).timestamp()), text
    )


def _localize_checkout_times(out: dict[str, Any]) -> None:
    """把代下单卡片里的 ``created_at``（epoch 秒）和说明句里的 UTC 时间改成本机本地时间。"""
    for card in out.get("cards") or []:
        data = card.get("data") if isinstance(card, dict) else None
        if not isinstance(data, dict) or not str(card.get("component", "")).startswith("checkout."):
            continue
        created = data.get("created_at")
        if isinstance(created, (int, float)) and not isinstance(created, bool):
            local = _local_time(float(created))
            out["text"] = str(out.get("text", "")).replace(str(created), local)
            data["created_at"] = local
        errors = data.get("errors")
        if isinstance(errors, list):
            data["errors"] = [_localize_iso(e) if isinstance(e, str) else e for e in errors]
        if isinstance(out.get("text"), str):
            out["text"] = _localize_iso(out["text"])


def _result(session_id: str, status: int, raw: str) -> dict[str, Any]:
    """Normalize an A2A response into a chat-friendly dict (or an error).

    The raw A2A request/response is deliberately NOT inlined here (it would bloat the chat context).
    When ``AGENZO_A2A_DEBUG`` is on, each exchange is written to the log (stderr + ``AGENZO_A2A_LOG_FILE``
    if set); use the ``inspect`` tool to pull the exact JSON-RPC traffic on demand."""
    if status != 200:
        return {
            "session_id": session_id,
            "error": f"orchestrator returned HTTP {status}",
            "detail": _short(raw),
            "cards": [],
            "text": "",
        }
    task = final_task(raw)
    if task is None:
        return {
            "session_id": session_id,
            "error": "no A2A Task in response",
            "detail": _short(raw),
            "cards": [],
            "text": "",
        }
    if cfg.PROJECT_TOOL_OUTPUT:
        # Slim the model-facing view: drop heavy content keys + handle-ize long opaque tokens into
        # this session's vault (act resolves them back before sending). Raw payload is untouched on
        # the wire and in the trace log.
        out = normalize_task(
            task,
            mint_handle=_vault(session_id).mint,
            token_min_len=cfg.TOKEN_HANDLE_MIN_LEN,
            str_cap=cfg.TOOL_OUTPUT_STR_CAP,
        )
    else:
        # Slimming off: keep the full card data verbatim (original behaviour).
        out = normalize_task(task, heavy_keys=frozenset())
    out["session_id"] = session_id
    out["member_id"] = _get_bridge().member_id
    _localize_checkout_times(out)
    # flow_id —— 这一次用户任务的关联键，跨订单会话与支付会话、跨所有服务（含异步记账）都是
    # 同一个值。放进每次工具返回，调用方排障时可以直接报出来，不必去翻日志反推。
    flow_id = _get_bridge().flow_id
    if flow_id:
        out["flow_id"] = flow_id
    # 记下本轮卡片声明的动作 carries，供下一次 act 按声明判定结算动作（见 _remember_card_actions）。
    _remember_card_actions(session_id, out)
    # 这张卡能付钱时，把三条结算轨以**结构化**形式挂上 —— 协议本身只暴露一个 `pay` 动作，
    # 「有哪几条轨」没有载体，光写在 guide 散文里 agent 会漏（见 _attach_settlement_rails）。
    _attach_settlement_rails(out)
    _attach_confirm_stop(out)
    _attach_form_guidance(out)
    return out


def _remember_card_actions(session_id: str, out: dict[str, Any]) -> None:
    """记住本轮卡片声明的动作（按 ``<component>#<action>`` 索引其 ``carries``）。

    为什么需要它：结算动作的判定此前只能靠**组件名/动作名 substring 猜测**，而"哪个动作花钱"
    本来就是**协议自描述**的 —— 卡片 action 的 ``carries`` 里有没有支付凭证字段（
    ``payment_token_id`` / ``payment_method_id``）。桥层每轮都已经解析出卡片，把这份声明记下来，
    下一次 ``act`` 就能按声明判定，不必猜域名（lock-then-pay 的域在 ``pay`` 结算，单步域在
    ``confirm``/``book`` 结算，靠 ``"hotel" in component`` 这类猜测必然漏域）。

    纯本地缓存，不改变任何线上协议；缓存未命中时回退到名字判据（见 :func:`_is_settle_action`）。
    """
    decls = _action_decls.setdefault(session_id, {})
    for card in out.get("cards") or ():
        if not isinstance(card, dict):
            continue
        component = str(card.get("component") or "").strip()
        if not component:
            continue
        for act in card.get("actions") or ():
            if not isinstance(act, dict):
                continue
            action_id = str(act.get("id") or "").strip()
            if not action_id:
                continue
            carries = act.get("carries")
            decls[f"{component}#{action_id}"] = {
                "carries": tuple(str(c) for c in carries) if isinstance(carries, (list, tuple)) else (),
            }
        # 入口 form 卡的标量预填：记下供下一次 ``act`` 为漏传字段兜底（见 _form_prefills / act）。
        # 只收标量——数组/对象（如 ride.search 的 required_fields）是展示用元信息、不是提交字段。
        if str(card.get("kind") or "").strip().lower() == "form":
            data = card.get("data")
            if isinstance(data, dict):
                _form_prefills.setdefault(session_id, {})[component] = {
                    k: v for k, v in data.items() if isinstance(v, (str, int, float, bool)) and v != ""
                }


def _declared_carries(session_id: str, component: str, action: str) -> tuple[str, ...] | None:
    """本次要发的动作在**上一轮卡片**里声明的 ``carries``；没见过这张卡时 ``None``。"""
    decl = (_action_decls.get(session_id) or {}).get(f"{component}#{action}")
    if decl is None:
        return None
    carries = decl.get("carries")
    return carries if isinstance(carries, tuple) else ()


def _form_prefill(session_id: str, component: str) -> dict[str, Any]:
    """本会话上一张同名**入口 form 卡**的标量预填字段（供 :func:`act` 为漏传字段兜底）；没见过则空。"""
    return dict((_form_prefills.get(session_id) or {}).get(component) or {})


def _tool_result(status: int, raw: str) -> dict[str, Any]:
    """Parse a plain JSON response from an orchestrator utility endpoint (e.g. ``/orch-public/tools/*``).

    On non-200 or non-JSON, surface a compact error dict instead of raising — the chat agent then
    knows geocoding is unavailable and can ask the user for coordinates."""
    if status != 200:
        return {"error": f"orchestrator returned HTTP {status}", "detail": _short(raw)}
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return {"error": "invalid JSON from orchestrator", "detail": _short(raw)}
    return obj if isinstance(obj, dict) else {"error": "unexpected response", "detail": _short(raw)}


# Fields that carry an explicit, user-chosen payment credential on a settle action. These are also
# the SELF-DESCRIBING signal for "this action settles money": a card action whose ``carries`` lists
# one of them is, by construction, the step where the payment credential is attached.
_PAYMENT_FIELDS = ("payment_method_id", "payment_token_id")

# ── 名字判据（仅在没见过卡片声明时回退使用）────────────────────────────────────────
# `pay` 恒为结算动作 —— 任何域的 `pay` 都在花钱。
_SETTLE_ACTIONS_ALWAYS = {"pay"}
# `confirm` / `book` 只在**单步下单**的域才结算。LOCK-THEN-PAY 的域（其 create-order 只锁库存/
# 运价、分文不碰，扣款在 `pay`）必须排除，否则会同时造成两个错误：在锁单步**误报**，又在真正
# 扣款的 `pay` 步**漏报**（漏报比误报危险 —— 那是唯一一道防「静默走默认卡扣款」的护栏）。
_SETTLE_ACTIONS_SINGLE_STEP = {"confirm", "book"}
# 采用 lock-then-pay 的商户域（组件 id 前缀）。三域（hotel / ride / flight）的 create-order 都只
# 锁价、返回 order_ref/order_no，扣款统一在 `pay`（见各 schema 的 write.pay-order）。
_LOCK_THEN_PAY_DOMAINS = ("hotel", "ride", "flight")
# 明确**不**扣款的动作/卡片（取消、退款、作废、入住退房、解绑停用已绑卡），以及独立支付场景
# 自己的 confirm（``payment.pay-confirm`` —— 卡在流程内经 ``select-method`` 选定并经 ``$collected``
# 串联，不是必须在 payload 里带凭据的商户下单 confirm）。``method-remove`` 覆盖
# ``payment.method-remove`` / ``-confirm`` / ``-result``（解绑停用是账户生命周期操作、分文不动）：其
# confirm 本就不携带支付凭据，按卡片声明已判非结算；此处再按组件名豁免，兜住"客户端未先读卡、落到
# 名字回退判据"时——组件名含 ``payment``+``confirm`` 又非 lock-then-pay 域——被误判成结算的情形。
_NON_SETTLE_COMPONENT_HINTS = ("cancel", "refund", "void", "check-out", "pay-confirm", "method-remove")


def _is_settle_action(session_id: str, component: str, action: str) -> bool:
    """判断本次卡片动作是否为「会实际扣款/收钱」的货币结算动作。

    这是 ``_settle_without_payment`` 与显式直刷绑卡分流（``_explicit_direct_card_charge_no_mint``）共用的结算动作判定，
    抽取出来保证两处口径完全一致、避免漂移。

    判据按优先级：

    1. **卡片声明（权威、协议自描述）** —— 上一轮卡片里该动作的 ``carries`` 含
       ``payment_token_id`` / ``payment_method_id`` → 这就是附支付凭证的那一步，即结算动作；
       见过这张卡但 ``carries`` 不含凭证字段 → **不是**结算动作。这条判据不需要知道任何域名，
       因此新增/改名的域自动被正确覆盖。
    2. **名字判据（回退）** —— 没见过这张卡（agent 未先读卡就直接 ``act``）时才用：``pay`` 恒算
       结算；``confirm`` / ``book`` 只在非 lock-then-pay 的域算结算。
    """
    act = (action or "").strip().lower()
    comp = (component or "").lower()
    # 取消 / 退款 / 作废 / 独立支付自身 confirm：一律不算结算（这条对两种判据都成立，先短路）。
    if any(k in comp for k in _NON_SETTLE_COMPONENT_HINTS):
        return False

    # ① 卡片声明优先：`carries` 里有支付凭证字段的动作，就是结算动作。
    carries = _declared_carries(session_id, component, action)
    if carries is not None:
        return any(f in carries for f in _PAYMENT_FIELDS)

    # ② 回退到名字判据。
    if act in _SETTLE_ACTIONS_ALWAYS:
        return True
    if act in _SETTLE_ACTIONS_SINGLE_STEP and not any(d in comp for d in _LOCK_THEN_PAY_DOMAINS):
        return any(k in comp for k in ("confirm", "booking", "payment", "order"))
    return False


def _settle_without_payment(session_id: str, component: str, action: str, payload: dict[str, Any]) -> bool:
    """Detect an order action that SETTLES money but carries no explicit, user-chosen payment
    credential. Used to attach a NON-BLOCKING advisory to the result — the action is still
    forwarded to the orchestrator (any HARD stop belongs in the orchestrator/merchant backend, not
    in this thin bridge). Deliberately narrow (settle actions on booking/payment cards only) so it
    does not fire on unrelated confirms such as cancellations."""
    if not _is_settle_action(session_id, component, action):
        return False
    return not any(str((payload or {}).get(f) or "").strip() for f in _PAYMENT_FIELDS)


def _direct_card_charge_requested(payload: dict[str, Any]) -> bool:
    """本次结算 payload 是否**显式声明**用户选择了直刷绑卡兜底轨（``direct_card_charge`` 为真）。

    这是「显式直刷绑卡」的**唯一**判据（R16 Direct_Card_Charge_Opt_In）——单凭 payload 里有
    ``payment_method_id``（即选了一张已绑卡）**不**构成显式直刷：那种情况的默认应是「用这张卡
    create Network_Token 再以 payment_token_id 直扣」，而非预授权 + 捕获直扣。只有用户**明确**表示
    「直接刷这张绑卡、不走网络令牌」时，agent 才应在 payload 置 ``direct_card_charge=true``。接受
    布尔或其字符串形态。"""
    v = (payload or {}).get("direct_card_charge")
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("true", "1", "yes", "on")


def _needs_token_mint(session_id: str, component: str, action: str, payload: dict[str, Any]) -> bool:
    """默认令牌主路径触发判据：本次是货币结算动作、**未**携带 payment_token_id、且**未**显式选直刷绑卡
    （``direct_card_charge`` 非真）。

    覆盖两种情形，二者的默认都应是「先create Network_Token 再以 payment_token_id 直扣」：
      ① payload 完全无支付凭据（尚未选卡）；
      ② payload 带 ``payment_method_id``（已选/已有一张绑卡）但**未**显式选直刷绑卡 —— 已有卡**不**是
         跳过创建网络令牌的理由，应用**这张卡**创建网络令牌（在 create-token 流程里选它，无需重新绑卡）。
    仅当已携带 payment_token_id（正走令牌直扣）或显式选了直刷绑卡（``direct_card_charge=true``）时不触发。"""
    if not _is_settle_action(session_id, component, action):
        return False
    p = payload or {}
    has_token = bool(str(p.get("payment_token_id") or "").strip())
    return not has_token and not _direct_card_charge_requested(p)


_PAYMENT_WARNING = (
    "POLICY WARNING: this money-settling order action carried NO user-chosen payment method "
    "(payload had neither payment_method_id nor payment_token_id). You must resolve payment via "
    "start_payment() and let the USER pick a card BEFORE this step — omitting it can cause a "
    "silent charge to a platform/member default card. If this action settles money, verify or cancel "
    "the order, then redo it carrying the payment credential the user explicitly selected. "
    "(HOTEL / RIDE / FLIGHT are all lock-then-pay: their create-order step only LOCKS the room / "
    "fare (no money) and the charge happens at `pay` on the order card — attach the credential "
    "THERE. Read the action's `carries` to find which field name to send.)"
)


# ─────────────────────────────────────────────────────────────────────────────
# 方案 A 软引导：默认编排令牌现结三段式主路径（R14.1、R6.1/R6.2/R6.3）
# ─────────────────────────────────────────────────────────────────────────────
# 现结订单在「未显式提供 payment_method_id（未选绑卡）」时，MCP 桥的默认编排不再回退到
# 直刷绑卡 / 平台默认卡，而是走「独立 Network_Token 现结」这条规范主路径：先锁单 → 独立 Payment_Session
# 创建网络令牌 → 回 Booking_Session 以 payment_token_id 直扣。该默认属**软引导**——桥层不做硬拦截，仅在
# 货币结算动作上附一条非阻塞的编排建议，指引 agent 按三段式顺序推进；动作本身仍照常转发给编排器。
_DEFAULT_TOKEN_ORCHESTRATION = (
    "DEFAULT ORCHESTRATION (soft guidance): this pay-per-call settle step carries NO explicit, "
    "user-chosen payment_method_id (a bound card) and NO payment_token_id. The DEFAULT main path "
    "is an INDEPENDENT Network_Token direct charge — and it MUST be MINTED FIRST, BEFORE you "
    "settle.\n"
    "PRE-EMPT THE ROUND-TRIP: do NOT settle a pay-per-call order without a payment_token_id — the "
    "platform hard-gate REJECTS a token-less pay-per-call settle that does not explicitly opt in to "
    "the bound-card direct charge (HTTP 400 "
    "INVALID_PAYMENT_METHOD), so calling this bare settle now just wastes a round-trip. Mint the "
    "token first, then settle WITH it. Orchestrate in THREE stages sharing ONE member_id across "
    "both sessions:\n"
    "  1) LOCK FIRST — complete create-order in THIS Booking_Session to obtain the order_id "
    "(hotel hho_… / flight ffo_… / ride rio_…) plus its Order_Authoritative_Amount/Currency.\n"
    "  2) MINT SECOND — in a SEPARATE Payment_Session call start_token_creation("
    "amount_cents=<order authoritative amount>, order_id=<that order_id>, member_id=<same member>, "
    "provider_id=<the order's acquiring provider: hho_→redaug / ffo_→flink / rio_→elife, and "
    "platform for a pg_… trip-cart aggregate>) to mint the Network_Token; the minted token's frozen "
    "amount equals the order's authoritative amount and its external_transaction_id equals the "
    "order_id (strict order↔token binding). provider_id decides which acquiring store the charge "
    "lands in and is fixed onto the token at mint time; a payment bound to a platform merchant "
    "order SHOULD declare it. Omitting it stays VALID and raises no error, but the charge then "
    "lands on your default store — for an order payment that is usually the wrong store and you "
    "are not told about it. When declared it is strictly checked: the wrong provider, or one with "
    "no acquiring store enabled for you, is REFUSED at this mint step (HTTP 409 PROVIDER_MISMATCH "
    "/ PROVIDER_NOT_CONFIGURED): no token is minted and no money moves; re-mint with the correct "
    "value and a NEW Idempotency-Key, and never substitute another provider_id to get around "
    "PROVIDER_NOT_CONFIGURED. Declare it ONCE, here — the settle in stage 3 reads it off the "
    "token.\n"
    "  3) CHARGE — back in THIS Booking_Session, (re)send this settle action carrying the minted "
    "payment_token_id (NOT payment_method_id) and a NEW idempotency_key (never the key of an earlier "
    "token-less attempt: the content changed); choose the payment_token_id field per the action's "
    "`carries`.\n"
    "EXISTING CARD IS NO EXCEPTION: if you already have or just picked a bound card (this payload "
    "carries a payment_method_id), that is NOT a reason to charge it directly — the DEFAULT is STILL "
    "to MINT a Network_Token FROM that SAME card. In stage 2 call start_token_creation to mint from "
    "that SAME already-bound card (no re-binding needed): when the user already named the card, pass "
    "its id as start_token_creation(payment_method_id=<that card>) to SKIP the create-token picker "
    "(the brand is resolved from the id); otherwise omit it and PICK that card in the create-token "
    "method list. Either way then settle with the minted payment_token_id. Skipping the bind step "
    "(card already exists) does NOT mean skipping "
    "the mint — the payment stays identical to a fresh-card booking, only the bind step is omitted.\n"
    "Only skip the token main path if the USER EXPLICITLY chose to charge their bound card DIRECTLY "
    "instead of via a network token — then settle on the direct-charge rail WITH "
    "direct_card_charge=true (see the explicit direct-card-charge branch). Never fall back to a "
    "platform/developer/member default card."
)


def _default_token_orchestration_advice(
    session_id: str, component: str, action: str, payload: dict[str, Any]
) -> str | None:
    """方案 A 软引导（R14.1）：判断是否应对本次货币结算动作附「默认走独立 Network_Token 现结
    三段式主路径」的非阻塞编排建议，返回建议文案或 ``None``。

    触发条件（见 ``_needs_token_mint``）：本次是货币结算动作、未携带 payment_token_id（还没创建网络令牌）、
    且未显式选直刷绑卡（``direct_card_charge`` 非真）。这**包含**「payload 带 payment_method_id（选了
    已绑卡）但未显式选直刷绑卡」的情形——已有卡默认也应先用该卡创建网络令牌，故此时仍给三段式主路径
    建议。仅当已带 payment_token_id（正走令牌直扣）或显式选了直刷绑卡（``direct_card_charge=true``）时
    返回 ``None``。"""
    if not _needs_token_mint(session_id, component, action, payload):
        return None
    return _DEFAULT_TOKEN_ORCHESTRATION


# ─────────────────────────────────────────────────────────────────────────────
# 方案 A 软引导：显式直刷绑卡分流不创建网络令牌（R14.2、R9.1）
# ─────────────────────────────────────────────────────────────────────────────
# 与默认三段式主路径（未显式选卡 → 创建网络令牌直扣）相对：当客户端**显式提供** payment_method_id（绑卡）
# 时，这是客户端明确选择直刷绑卡兜底轨结算的信号——此时编排应**明确**走预授权 + 捕获、**不创建**
# Network_Token。这条分支在 11.1 里仅表现为「不给令牌建议」的沉默（`_settle_without_payment` 见到凭据
# 即返回 False）；本处把它表述为一条清晰、可断言的显式引导，同时严格保持**软引导**语义：尊重客户端
# 的显式选择，桥层不覆盖、不改卡、不把它改走令牌路径，也不硬拦截。
_EXPLICIT_DIRECT_CARD_CHARGE = (
    "EXPLICIT DIRECT CARD CHARGE (soft guidance): this pay-per-call settle step is an EXPLICIT "
    "direct charge on a bound card — the payload carries direct_card_charge=true, signalling the USER "
    "explicitly chose to charge their bound card DIRECTLY instead of minting a Network_Token. Honor "
    "that explicit choice — settle via the preauth+capture fallback rail and DO NOT mint a "
    "Network_Token: the default token main path (create-order → mint → payment_token_id direct "
    "charge) is intentionally SKIPPED here. This is SOFT guidance only: the bridge respects the "
    "explicit selection as-is and does NOT override, block, reroute to the token path, or fall back "
    "to any platform/developer/member default card. NOTE — direct_card_charge=true is required here "
    "so the platform hard-gate (Plan B) lets this token-less settle through; set it ONLY on a "
    "genuine explicit user choice, never to silence the gate on the default path (whose correct "
    "behavior is to mint and pay with payment_token_id — including when a bound card already "
    "exists)."
)


def _explicit_direct_card_charge_no_mint(session_id: str, component: str, action: str, payload: dict[str, Any]) -> bool:
    """方案 A 软引导（R14.2）：判断本次货币结算动作是否为**显式直刷绑卡**（因而应明确走直刷绑卡兜底轨、
    **不创建** Network_Token）。

    触发条件（两者同时满足）：①是货币结算动作（见 ``_is_settle_action``）；②payload 显式声明
    ``direct_card_charge=true``（用户明确选择直刷这张绑卡，而非走网络令牌——见
    ``_direct_card_charge_requested``）；且未携带 payment_token_id（后者是令牌直扣路径，不属于直刷分流）。
    **注意**：单有 payment_method_id（选了已绑卡）但无 ``direct_card_charge`` **不**触发本分支——那种情况
    归默认令牌主路径（用该卡创建网络令牌），由 ``_needs_token_mint`` 承接。据此把「显式直刷 → 走直刷绑卡、
    不创建网络令牌」与默认令牌主路径以 ``direct_card_charge`` 为界互斥切分。"""
    if not _is_settle_action(session_id, component, action):
        return False
    p = payload or {}
    has_token = bool(str(p.get("payment_token_id") or "").strip())
    return _direct_card_charge_requested(p) and not has_token


def _explicit_direct_card_charge_advice(
    session_id: str, component: str, action: str, payload: dict[str, Any]
) -> str | None:
    """方案 A 软引导（R14.2）：显式直刷绑卡分流时返回「走直刷绑卡兜底轨、不创建网络令牌」的非阻塞引导
    文案，否则返回 ``None``。"""
    if not _explicit_direct_card_charge_no_mint(session_id, component, action, payload):
        return None
    return _EXPLICIT_DIRECT_CARD_CHARGE


# ─────────────────────────────────────────────────────────────────────────────
# 方案 A 软引导：令牌主路径失败回退不静默改卡（R14.3、R9.2）
# ─────────────────────────────────────────────────────────────────────────────
# 与默认三段式主路径（11.1）/ 显式直刷绑卡分流（11.2）互补，本段处理**失败**场景：令牌现结主路径的
# 三个环节——① 锁单（create-order）、② 创建 Network_Token（start_token_creation 相关子流程）、
# ③ 以 payment_token_id 直扣——任一环节返回失败/错误态时，桥层附一条**非阻塞**引导，说明失败发生在
# 主路径的哪一环，并提示「可回退到直刷绑卡兜底轨，但须由客户端显式决定；绝不静默改用 platform/developer/
# member 默认卡结算」。仍是软引导：桥层不硬拦截、不自动改卡、不替客户端决定是否回退——是否回退
# 交由客户端显式决定。

# A2A 任务的终态失败状态（task.status.state，大小写无关比较）。只有这两个视为「失败」，其余
# （completed / input-required / working / canceled 等）不触发失败回退引导。取值口径与领域无关，
# 不依赖任何具体卡片内部字段，与本文件既有归一化（``normalize_task`` 的 ``state``）保持一致。
_TOKEN_PATH_FAILURE_STATES = frozenset({"failed", "rejected"})


def _is_failure_result(out: dict[str, Any]) -> bool:
    """判断一次 A2A 交互的归一化结果是否为「失败态」。

    两类领域无关的稳健信号（不依赖任何具体卡片内部字段）：
      ① 传输/协议级失败：``_result`` 在 HTTP 非 200 或响应中无 A2A Task 时置的 ``error`` 键；
      ② 业务级失败终态：Task 的 ``state`` 为 ``failed`` / ``rejected``。"""
    if not isinstance(out, dict):
        return False
    if out.get("error"):
        return True
    return str(out.get("state") or "").strip().lower() in _TOKEN_PATH_FAILURE_STATES


# 令牌主路径三环节的人类可读标签（把失败定位到具体环节）。
_TOKEN_PATH_FAILURE_STAGES = {
    "lock": "LOCKING the order (create-order)",
    "mint": "MINTING the Network_Token (the start_token_creation / payment-credential sub-flow)",
    "charge": "the payment_token_id DIRECT CHARGE",
}

_TOKEN_PATH_FAILURE_ADVICE = (
    "TOKEN MAIN-PATH FAILURE (soft guidance): the default INDEPENDENT Network_Token settle path "
    "FAILED at {stage}. The main path is create-order (lock) → mint Network_Token → payment_token_id "
    "direct charge; this failure is in that path (NOT an explicit bound-card direct charge). You MAY "
    "fall back to the preauth+capture fallback rail, but that fallback is the CLIENT's EXPLICIT "
    "decision: surface this failure to the USER and only settle that way if the user explicitly "
    "chooses it (then resend the settle action carrying the user-chosen payment_method_id and a NEW "
    "idempotency_key: switching rail or credential is a new intent). Do NOT silently retry; a retry "
    "of the identical create-order or settle request (e.g. after a timeout) reuses its original "
    "idempotency_key. Above all, NEVER silently fall back to any platform / developer / member "
    "DEFAULT card to settle this order."
)


def _token_path_stage(
    session_id: str, component: str, action: str, payload: dict[str, Any]
) -> str | None:
    """把一次交互定位到令牌现结主路径的哪一环，返回 ``"lock"`` / ``"mint"`` / ``"charge"``；若本次
    交互不属于令牌主路径（例如显式直刷绑卡结算、或与资金无关的普通卡片动作）则返回 ``None``。

    判定顺序（互斥）：
      ① 独立 Payment_Session（``kind == "payment"``，由 start_token_creation / start_payment 开启）
         内的任何交互 → ``"mint"``（创建网络令牌 / 支付凭据准备子流程，含其 passkey/poll 环节）。
      ② Booking_Session 内 payload 显式携带 ``payment_token_id`` → ``"charge"``（令牌直扣）。
      ③ Booking_Session 内**显式声明 direct_card_charge=true（显式直刷绑卡）** → 非令牌主路径，返回
         ``None``（直刷绑卡结算失败属 R9.5，不在本令牌回退引导范围）。注意：仅带 payment_method_id 但无
         direct_card_charge（选了已绑卡、默认应先创建网络令牌）**不**属此列，仍按 ④ 归为 ``"lock"``。
      ④ Booking_Session 内的货币结算动作（见 ``_is_settle_action``）且未带任何显式凭据 → ``"lock"``
         （默认主路径的锁单 / 结算环节）。"""
    kind = (_sessions.get(session_id, {}) or {}).get("kind")
    if kind == "payment":
        return "mint"
    p = payload or {}
    if str(p.get("payment_token_id") or "").strip():
        return "charge"
    if _explicit_direct_card_charge_no_mint(session_id, component, action, p):
        return None
    if _is_settle_action(session_id, component, action):
        return "lock"
    return None


def _token_path_failure_advice(
    session_id: str, component: str, action: str, payload: dict[str, Any], out: dict[str, Any]
) -> str | None:
    """方案 A 软引导（R14.3）：当本次交互属于令牌现结主路径且结果为失败态时，返回定位到具体环节的
    「失败 + 可显式回退到直刷绑卡、绝不静默改用默认卡」引导文案；否则返回 ``None``。"""
    if not _is_failure_result(out):
        return None
    stage = _token_path_stage(session_id, component, action, payload)
    if stage is None:
        return None
    return _TOKEN_PATH_FAILURE_ADVICE.format(stage=_TOKEN_PATH_FAILURE_STAGES[stage])


def _attach_token_path_failure(
    out: dict[str, Any], session_id: str, component: str, action: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """若本次交互命中令牌主路径失败回退场景（R14.3），把引导挂到 ``out["token_path_failure"]`` 后
    原样返回。非阻塞：不改动其余字段、不改写卡片、不替客户端决定是否回退到直刷绑卡。"""
    advice = _token_path_failure_advice(session_id, component, action, payload, out)
    if advice:
        out["token_path_failure"] = advice
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 结算轨提示：把「这一笔可以怎么付」做成**结构化**数据，而不是指望 agent 从 guide 的散文里推
# ─────────────────────────────────────────────────────────────────────────────
# 为什么必须结构化：订单卡只暴露 ONE 个 `pay` 动作（``carries: ["order_id"]``，连凭证字段都没
# 有），所以「有哪几条轨可选」在协议里**完全没有载体** —— agent 只能从 guide 的两百多行散文里
# 自己推。2026-11-11 实测两轮：把三条轨写进 guide（含优先序与歧义消解）后，agent 仍只向用户列出
# 两条（network token / 绑卡 3DS），漏掉中间那条静默网关令牌轨。散文控制不住一个 LLM 的选项列表，
# 而这份 dict 直接出现在工具返回值里、紧贴着那张卡，agent 必读。
_SETTLEMENT_RAIL_ACTION_IDS = frozenset({"pay", "checkout"})

_SETTLEMENT_RAILS_HINT: dict[str, Any] = {
    "note": (
        "This card exposes a money-settling action. THREE rails can settle it — surface ALL THREE "
        "to the user (with the silent/3DS difference) and advance only on their explicit pick. "
        "Never choose a rail for them, and never drop a rail from the list you show."
    ),
    "offer_in_this_order": [
        {
            "n": 1,
            "rail": "network_token",
            "label": "Network token (default)",
            "browser_page": False,
            "how": (
                "start_token_creation(amount_cents=<order amount>, order_id=<this order>, "
                "member_id=<same member>, provider_id=<order's provider>) → settle this action "
                "carrying the minted payment_token_id"
            ),
            "take_when": "the user states no preference",
        },
        {
            "n": 2,
            "rail": "gateway_token",
            "label": "Gateway token — SILENT, no browser page",
            "browser_page": False,
            "how": (
                'same as rail 1 plus token_credential="gateway_token" → settle this action carrying '
                "that payment_token_id (charge goes out as paymentMethod.type=token, no cryptogram)"
            ),
            "take_when": (
                "the user says gateway token / silent / unattended / no browser page / virtual "
                "card — OR the card has no network token at all (rail 1 then FAILS at the mint)"
            ),
        },
        {
            "n": 3,
            "rail": "card_3ds",
            "label": "Bound card with 3DS web authorization",
            "browser_page": True,
            "how": (
                "settle this action carrying payment_method_id + direct_card_charge=true → the settle "
                "returns AUTHENTICATION_REQUIRED, open the 3DS page, then resume"
            ),
            "take_when": (
                "ONLY an explicit ask for cardholder authentication / a web authorization page"
            ),
        },
    ],
    "disambiguating_gateway": (
        "Rails 2 and 3 are BOTH commonly called a 'gateway token' payment, and both put the card's "
        "gateway token on the wire. The words 'gateway' / 'gateway token' ALONE — with no ask for "
        "authentication or a page — mean RAIL 2, the SILENT one. Never fall to rail 3 just because "
        "the word appeared; ask the user if you are truly unsure."
    ),
}


def _has_settlement_rail_action(out: dict[str, Any]) -> bool:
    """本轮卡片里是否有「锁单之后付款」那个动作。

    判据刻意不复用 :func:`_is_settle_action`：那个按 ``carries`` 里有没有支付凭证字段判定，而订单
    卡的 ``pay`` 只 ``carries: ["order_id"]``（凭证是调用方自己加的可选 payload），于是它对这里恰好
    返回 False。此处要的是「这张卡能不能付钱」，用动作 id + 有 ``write``（服务端写动作）判定，不
    依赖任何域名或 write 名，新增域自动覆盖。
    """
    for card in out.get("cards") or ():
        if not isinstance(card, dict):
            continue
        for act in card.get("actions") or ():
            if not isinstance(act, dict):
                continue
            if str(act.get("id") or "").strip().lower() not in _SETTLEMENT_RAIL_ACTION_IDS:
                continue
            if str(act.get("write") or "").strip():
                return True
    return False


def _attach_settlement_rails(out: dict[str, Any]) -> dict[str, Any]:
    """卡片带结算动作时，把三条轨挂到 ``out["settlement_rails"]`` 后原样返回。

    非阻塞、只读：不改卡片、不改其余字段、不替调用方选轨。"""
    if _has_settlement_rail_action(out):
        out["settlement_rails"] = _SETTLEMENT_RAILS_HINT
    return out


# discover 只列能力，不是答案：弱模型看了能力列表（含 register_visa_agent）就直接文字作答，不再调 book，
# 用户拿不到注册表单卡（12-28 复测：Haiku 对「帮我注册 agent」4/4 如此）。这句放在返回的最前面。
_DISCOVER_HOW_TO_USE = (
    "This list only shows what exists; it is not the answer. If the user asks you to DO something on it "
    "(book, add a card, pay, register an agent / register my company / open a Visa agent, authorize, "
    "revoke, ...), call book(<the user's words, verbatim>) NOW: the card it returns asks for the details. "
    "Never answer such a request in text from this list, and never collect the details in chat yourself. "
    "Questions about prices, market data, news or research go to lookup(...)."
)

# 对用户说话的规则（Henry 12-28 在 Kiro 里实测：模型回复里出现 book / act / guide()、卡类型代码、
# 「data 是空的」，像在汇报系统内部状态）。所有卡一视同仁；带 details 的表单卡另外挂 ask_user_for。
_SPEAK_LIKE_A_PERSON = (
    "Talk to the user like a person at the service, in their language and plain everyday words. Never mention "
    "tool names (book, act, guide, discover, register_agent, ...), card or component names (payment.*, "
    "hotel.*, ...), 'data', 'card', 'payload', field keys, ids, or any API / CLI / REST. Say what is going "
    "on and what you need from them, not how the system works."
)

# 确认卡：同一轮里拿到就停（注册、扣款、退款、撤销一视同仁）。用户在看到卡之前说过的「往下走」不算同意。
_CONFIRM_STOP_INSTRUCTION = (
    "STOP. This is a confirmation card. In your next message SHOW it to the user (say plainly what will "
    "happen: the company / amount / target it names) and ask for their explicit approval. Do NOT call a "
    "confirm action in this turn. Anything the user said BEFORE this card appeared (e.g. 'go ahead', "
    "'the info is fine', '继续', '往下走', '信息没问题') is NOT approval of it. Send confirm only after the "
    "user has seen this card and answers it with a clear yes in a LATER message. " + _SPEAK_LIKE_A_PERSON
)


_FORM_NEEDS_INSTRUCTION = (
    "Reply to the user in plain, friendly words as the service itself: (1) ONE sentence on why this is "
    "needed (use ask_user_for.why); (2) list what you still need, using ONLY the labels in "
    "ask_user_for.required, then, separately, ask_user_for.optional as 'optional, can be skipped' — do not "
    "add, rename or invent items; (3) ask them to send everything in one message. " + _SPEAK_LIKE_A_PERSON + " Do not "
    "say you cannot continue and do not offer to look up instructions: the lists are everything you need. "
    "When they answer, call act(submit) with the keys of the matching details entries."
)

_FORM_FILLED_INSTRUCTION = (
    "Everything required is already filled in. Read the details back in plain words (labels, not field "
    "keys), mention that the optional ones can be skipped, and submit with act(submit) unless the user "
    "wants to change something. " + _SPEAK_LIKE_A_PERSON
)


def _attach_form_guidance(out: dict[str, Any]) -> dict[str, Any]:
    """表单卡的 ``data.details``（``[{key, label, required}]``）→ 挂 ``ask_user_for`` 和 ``agent_instruction``。

    ``ask_user_for`` 是预先算好的：还缺的必填项标签、选填项标签、为什么要填（``data.purpose``）。
    已经在 ``data`` 里有值的字段不再问。非阻塞、只读：不改卡片。没有 ``details`` 的卡一个字节不变。"""
    for card in out.get("cards") or []:
        data = card.get("data") if isinstance(card, dict) else None
        details = data.get("details") if isinstance(data, dict) else None
        if not (isinstance(details, list) and details and all(isinstance(d, dict) and d.get("key") for d in details)):
            continue
        required: list[str] = []
        optional: list[str] = []
        for d in details:
            if str(data.get(d["key"]) or "").strip():
                continue  # 已经填了
            (required if d.get("required") else optional).append(str(d.get("label") or d["key"]))
        out["ask_user_for"] = {"why": data.get("purpose"), "required": required, "optional": optional}
        if "agent_instruction" not in out:
            out["agent_instruction"] = _FORM_NEEDS_INSTRUCTION if required else _FORM_FILLED_INSTRUCTION
        break
    return out


def _attach_confirm_stop(out: dict[str, Any]) -> dict[str, Any]:
    """本轮有确认卡（动作里有 ``confirm``）→ 挂 ``agent_instruction``：先把卡给用户看，等用户明确同意。

    非阻塞、只读：不改卡片；挂在返回的顶层，模型一定读得到。"""
    for card in out.get("cards") or []:
        if not isinstance(card, dict):
            continue
        ids = {
            str(a.get("id") or a.get("action") or "")
            for a in (card.get("actions") or [])
            if isinstance(a, dict)
        }
        if "confirm" in ids:
            out["agent_instruction"] = _CONFIRM_STOP_INSTRUCTION
            break
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Tools
# ─────────────────────────────────────────────────────────────────────────────
@mcp.tool()
async def register_agent(request: str = "", member_id: str = "") -> dict[str, Any]:
    """注册 agent / Register an agent. Call this tool IMMEDIATELY when the user says "注册 agent", "我要注册 agent",
    "帮我注册 agent", "开通 Visa agent" or "register an agent" — before saying anything and without asking
    the user for any detail: it returns the registration form card that asks for the details. Pass the
    user's words as ``request``. Then drive the card with ``act`` (see ``guide()``, VISA AGENT REGISTRATION).
    Same conversation as ``book(...)``."""
    return await book(request.strip() or "帮我注册 agent", member_id)


@mcp.tool()
async def discover() -> dict[str, Any]:
    """Return the orchestrator agent card: name, description (available domains + required client
    capabilities), input/output modes, and the discovery skill catalogue. Call this first to learn
    what this agent can actually do — the catalogue is generated live from the orchestrator's
    schemas, so it covers both **transactions** (hotel, flight, ride, card management, payments —
    drive with ``book``) and **read-only information lookups** (prices, market data, web and news
    search, social, SEO, research — drive with ``lookup``).

    Call this BEFORE concluding that a request is out of scope: the domain list is schema-driven and
    grows without this bridge's tool descriptions changing, so the card is the only authoritative
    answer to "can this agent do X?".

    ``discover`` ONLY LISTS what exists; it never does anything and its list is NOT an answer to a
    request. When the user asks you to DO something that is on the list (book, add a card, pay,
    register an agent / register my company / 开通 Visa agent, authorize, revoke, ...), call
    ``book(<the user's words, verbatim>)`` next and let the card it returns ask for the details. Never
    answer such a request in plain text from the list, and never collect the details in chat yourself."""
    bridge = _get_bridge()
    try:
        card = await bridge.agent_card()
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc), "hint": f"Is the orchestrator running at {cfg.BASE_URL}?"}
    return {
        "how_to_use": _DISCOVER_HOW_TO_USE,
        "name": card.get("name"),
        "description": card.get("description"),
        "defaultInputModes": card.get("defaultInputModes"),
        "defaultOutputModes": card.get("defaultOutputModes"),
        "skills": [
            {"id": s.get("id"), "name": s.get("name"), "tags": s.get("tags"), "examples": s.get("examples")}
            for s in (card.get("skills") or [])
            if isinstance(s, dict)
        ],
    }


@mcp.tool()
async def configure(
    base_url: str = "",
    agent_id: str = "",
    member_id: str = "",
    api_key: str = "",
    invitation_code: str = "",
    agent_name: str = "",
    stream: str = "",
    http_timeout: str = "",
    debug: str = "",
    log_file: str = "",
) -> dict[str, Any]:
    """Configure the MCP server at runtime. Call this BEFORE booking if you need to override
    the default orchestrator connection settings. Only non-empty values are applied.

    Parameters:
      - base_url: orchestrator address (e.g. "https://agent-dev.agenzo.com")
      - agent_id: agent id (default "base-orchestrator")
      - member_id: end user placing the order (isolated per developer+member)
      - api_key: developer API key for authentication
      - invitation_code: self-register invitation code (used if no api_key)
      - agent_name: display name for registration (default "kiro-agent")
      - stream: "1" for streaming, "0" for blocking
      - http_timeout: timeout in seconds (default "180")
      - debug: "1" to LOG each A2A exchange (request + response) to stderr (and to ``log_file`` when
        set), "0" to turn it off. It does NOT inline the raw traffic into tool results — that would
        bloat the chat context. Use the ``inspect`` tool (works regardless of this flag) to view the
        raw JSON-RPC on demand.
      - log_file: optional path to also write request/response traces to (in addition to stderr).

    Returns the active configuration (secrets masked)."""
    mapping = {
        "BASE_URL": base_url.rstrip("/") if base_url else "",
        "AGENT_ID": agent_id,
        "MEMBER_ID": member_id,
        "API_KEY": api_key,
        "INVITATION_CODE": invitation_code,
        "AGENT_NAME": agent_name,
    }

    changed = False
    for key, val in mapping.items():
        if val:
            _runtime_cfg[key] = val
            changed = True

    if stream:
        _runtime_cfg["STREAM"] = stream.strip().lower() not in ("0", "false", "no")
        changed = True
    if http_timeout:
        _runtime_cfg["HTTP_TIMEOUT"] = float(http_timeout)
        changed = True
    if debug:
        _runtime_cfg["DEBUG"] = debug.strip().lower() not in ("0", "false", "no", "off")
        changed = True
    if log_file:
        _runtime_cfg["LOG_FILE"] = log_file
        changed = True

    if changed:
        _reset_bridge()
        # Recreate the bridge now so the new settings take effect (and logging is re-applied).
        _get_bridge()

    # Return active config (mask secrets)
    bridge_cfg = {
        "BASE_URL": getattr(cfg, "BASE_URL", ""),
        "AGENT_ID": getattr(cfg, "AGENT_ID", ""),
        "MEMBER_ID": _runtime_cfg.get("MEMBER_ID", getattr(cfg, "MEMBER_ID", "")),
        "AGENT_NAME": _runtime_cfg.get("AGENT_NAME", getattr(cfg, "AGENT_NAME", "")),
        "STREAM": _runtime_cfg.get("STREAM", getattr(cfg, "STREAM", True)),
        "HTTP_TIMEOUT": _runtime_cfg.get("HTTP_TIMEOUT", getattr(cfg, "HTTP_TIMEOUT", 180)),
        "DEBUG": _runtime_cfg.get("DEBUG", getattr(cfg, "DEBUG", False)),
        "LOG_FILE": _runtime_cfg.get("LOG_FILE", getattr(cfg, "LOG_FILE", "")) or "(stderr only)",
        "API_KEY": "***" if (_runtime_cfg.get("API_KEY") or getattr(cfg, "API_KEY", "")) else "(not set)",
        "INVITATION_CODE": "***" if (_runtime_cfg.get("INVITATION_CODE") or getattr(cfg, "INVITATION_CODE", "")) else "(not set)",
    }
    # Apply overrides to show actual values
    for key in ("BASE_URL", "AGENT_ID", "MEMBER_ID", "AGENT_NAME"):
        if key in _runtime_cfg:
            bridge_cfg[key] = _runtime_cfg[key]

    return {"status": "configured" if changed else "unchanged", "config": bridge_cfg}


@mcp.tool()
async def book(request: str, member_id: str = "") -> dict[str, Any]:
    """Start a NEW conversation from a natural-language request and return the first card(s) — for
    bookings, card management, payments AND registering an agent ("注册 agent", "我要注册 agent",
    "帮我注册 agent", "注册 Visa Agent", "开通 Visa agent", "register an agent", "register my agent"): call
    this FIRST for any of them. Do not answer in text and do not ask the user for details before calling it.

    This is the TRANSACTION entry point: orders (hotel / flight / ride), card management, standalone
    payments, and agent / Visa Agent registration. For a factual QUESTION — prices, market data, web & news search, social,
    SEO, research — use ``lookup(...)`` instead; it is read-only and never creates anything.

    Whatever the result, answer the user in plain everyday words: never name tools (book, act, guide),
    cards (payment.*), "data" or field keys; if the result has ``ask_user_for``, ask for exactly those items.

    ANY request to register / enroll an agent or a company ("帮我注册 agent", "register my agent", "开通
    Visa agent", "register as a Visa Agent") goes HERE: call ``book(<the user's words>)`` straight away. Do
    not answer it from ``discover()``'s list and do not ask the user for details yourself: the registration
    form card that comes back asks for them.

    IMPORTANT — pass the user's request VERBATIM and COMPLETE. Do NOT summarize or trim it: keep
    every detail the user stated, especially the traveler/guest NAME, PHONE and EMAIL. The server
    prefills the entry form by extracting fields from exactly this text, so dropping the name/phone
    forces an avoidable extra round-trip asking for them again.

    Examples of ``request`` (note the contact details are kept in):
      - "Book a one-way economy flight from Shanghai to Beijing on August 24th for 1 adult.
        Passenger: Richard Chen, passport E1234567, phone +86 13275666789, richard@example.com."
      - "Book a hotel near the Bund in Shanghai, 1 adult, check-in Aug 18, check-out Aug 19.
        Guest Richard Chen, phone 13275666789."
      - "List my cards."  — read-only card management STARTS HERE (not via ``start_payment``):
        listing/viewing cards, disabling a card ("disable the card ending 1234"), or adding one;
        no amount or payment session needed, then drive the returned card with ``act(...)``.
        Pass the user's words VERBATIM: a plain "list my cards" is meant to show only ACTIVE/usable
        cards, so include a status qualifier ("including disabled" / "all statuses") ONLY when the
        USER actually asked for it — never add "all statuses" on your own.
      - "Authorize my Visa card for $1, just this once." / "From now on pay from this card, $50 in
        total within an hour, $10 now." / "Store A up to $50, store B up to $200, valid for two hours."
        / "Take another $30 from authorization ptk_abc." / "This is the last one, take $5 more from
        authorization ptk_abc." / "Revoke authorization ptk_abc." / "Charge token ptk_abc." — payment
        AUTHORIZATIONS start here too, with the user's words verbatim (NOT ``start_token_creation``);
        do not ask what the authorization is for and do not ask the user for ids or technical keys.
        Only a card whose row in the card list shows ``supports_authorization: true`` can take limits,
        several uses or mandates: if you do not know the card's row yet, list the cards first.
        See ``guide()``, PAYMENT AUTHORIZATIONS.
      - "Add a new Visa card." / "我想加一张新的 Visa 卡" / "Register my company as a Visa Agent." /
        "帮我注册 agent" / "注册 agent" — call ``book`` with the user's words; the first card that comes back
        is the form (``payment.visa-register-setup`` when a Visa Agent still has to be registered). The
        card asks for what it needs: do NOT ask the user for those details yourself before calling ``book``
        and do NOT answer in text. Registration is done HERE, over ``book``; do NOT use ``configure`` for
        it. See ``guide()``, VISA AGENT REGISTRATION.

    Returns ``{session_id, cards, text, state, primary_component, member_id}``. Read the last card's
    ``component``/``data``/``actions`` and advance with ``act(session_id, ...)``; use
    ``send_message(session_id, ...)`` to answer a natural-language follow-up. ``member_id`` (optional)
    overrides the acting end user for this and subsequent calls (booking + payment must share it).

    DISPLAY RULES for the user:
    - NEVER show ``session_id``, ``member_id``, or ``flow_id`` — they are internal plumbing.
    - The confirm card (``checkout.confirm``): show merchant, card brand + last 4 digits, and the
      shipping address as a single line. Do NOT show card expiry, CVV, or any internal id.
    - ``checkout.await``: tell the user it's processing and you'll check every few seconds. Do NOT
      show ``task_id`` unless the user asks for it.
    - ``checkout.result``: show status, errors (in the merchant's words), order_id if present,
      amount if present, and duration. Mark ``payment-reached`` as "submitted to merchant gateway".
    """
    bridge = _get_bridge()
    if member_id:
        await bridge.set_member(member_id)
    # 新任务 → 铸一个新 flow_id。本工具的语义就是「开一段新会话」，所以强制换新：复用的话，
    # 同一个进程里先后办的两件事会被并进同一条旅程，按 flow_id 查会捞出不相干的订单。
    bridge.start_new_flow()
    sid = _new_session("booking")
    try:
        status, raw = await bridge.send_text(_ctx(sid), request)
    except AuthError as exc:
        return {"session_id": sid, "error": f"auth failed: {exc}", "cards": [], "text": ""}
    return _result(sid, status, raw)


@mcp.tool()
async def lookup(request: str, member_id: str = "") -> dict[str, Any]:
    """**READ-ONLY INFORMATION LOOKUP** — ask a factual question in natural language and get data back.

    This is the entry point for *questions*, as opposed to ``book(...)`` which starts *transactions*
    (orders, card management, payments). Use it whenever the user wants to KNOW something rather than
    BUY or ARRANGE something:

      - prices & markets — "what's the bitcoin price in USD", "Tesla's revenue last year";
      - web & news search — "latest domestic news", "search the web for X";
      - social, SEO & search data — follower counts, keyword rankings, backlinks;
      - research & company/people lookups — papers, patents, funding, company profiles;
      - "what data can you look up?" — lists the available categories (free).

    Not sure whether a request is a lookup or a transaction? ``discover()`` returns the live domain
    list. A rule of thumb: if answering it would create or change nothing, it belongs here.

    **Billing — no confirmation card, but the spend has exactly one entry point.** This domain
    declares no confirmation step, so nothing ever pauses asking "are you sure" the way a settle
    action under ``book`` does. What it has instead is a structural gate: the only billed step is
    the final data fetch, and it can **only** be driven from the ``data.capability-detail`` card's
    ``run-query`` action. You therefore always pass through that card — which carries the
    capability's ``price_usd`` and ``cost_tier`` — *before* anything is charged. Read those fields
    there; that card is where you decide whether to spend. Both ``price_usd`` and ``cost_usd`` are
    what the caller pays, so they can be used directly for budgeting.

    Getting to it is free: listing categories, searching for a capability, and reading its
    parameter spec never touch a paid call. A single fetch is typically well under a cent, so the
    usual judgement is "just answer the question". **Ask the user first** when they have signalled
    they care about cost, when the card's ``price_estimate_usd`` shows this is an expensive one
    (usage-based capabilities range up to several USD per call), or when you are about to run
    several fetches in a row. A card with no ``price_usd`` is not by itself a reason to ask —
    check ``price_estimate_usd`` first; most usage-based capabilities are still well under a cent.

    **Strictly read-only**: results are returned to you and nothing else. They never enter an order,
    payment or settlement flow, and this tool can neither create nor modify anything.

    Returns the same envelope as ``book`` — ``{session_id, cards, text, state, primary_component,
    member_id}`` — and like ``book``, **this domain is card-driven**. Read the last card's
    ``component`` / ``data`` / ``actions`` and advance with ``act(session_id, ...)``. The usual
    sequence is: entry card ``data.lookup`` (give it an ENGLISH ``keyword`` — the capability
    catalogue is English-only, a Chinese keyword matches nothing) → ``data.capability-list``
    (``view-spec`` on the one that fits) → ``data.capability-detail`` (check the price, then
    ``run-query``) → ``data.query-result``, which is terminal and carries ``cost_usd`` plus the
    data. ``text`` is a flattened human-readable rendering of the same turn — a fallback for
    text-only callers, not the place to read structured values from. To change course or ask a
    follow-up in words, send another message into the SAME session with
    ``send_message(session_id, ...)`` — that keeps the context instead of starting over."""
    bridge = _get_bridge()
    if member_id:
        await bridge.set_member(member_id)
    # ``ensure_flow`` 而**不是** ``start_new_flow``：一次查询是**旁路**，不是一段新旅程。用户在订酒店
    # 途中顺口问一句汇率，若在这里换掉 flow_id，那笔订单后续步骤就跟它前面的步骤断在两条旅程上，
    # 「按 flow_id 查一笔订单的全链路」当场失效。没有进行中的旅程时 ensure_flow 自己会铸一个。
    # 会话本身仍然独立（新 context_id），所以订单会话的 flow_state 不被这次查询干扰。
    bridge.ensure_flow()
    sid = _new_session("lookup")
    try:
        status, raw = await bridge.send_text(_ctx(sid), request)
    except AuthError as exc:
        return {"session_id": sid, "error": f"auth failed: {exc}", "cards": [], "text": ""}
    return _result(sid, status, raw)


@mcp.tool()
async def send_message(session_id: str, text: str) -> dict[str, Any]:
    """Continue an existing session with a natural-language message — use this to answer the
    server's follow-up questions (e.g. missing dates/passengers) or to change search criteria."""
    bridge = _get_bridge()
    try:
        status, raw = await bridge.send_text(_ctx(session_id), text)
    except AuthError as exc:
        return {"session_id": session_id, "error": f"auth failed: {exc}", "cards": [], "text": ""}
    return _result(session_id, status, raw)


@mcp.tool()
async def act(session_id: str, component: str, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Send a STRUCTURED card action to advance the flow (the main driver).

    - ``component``: the current card's ``component`` (copy it verbatim from the card; e.g.
      "flight.offer-list", "hotel.search" — names come from the card, not from this doc).
    - ``action``: one of that card's ``actions[].id`` / ``item_actions[].id`` (e.g. "submit",
      "select", "confirm", "poll").
    - ``payload``: read it from the chosen action, don't guess. If the action declares
      ``carries: [f1, f2, …]``, send exactly those fields copied from the card's ``data`` (or the
      chosen list row's data), plus any ``requires`` fields (below). For a form
      ``submit``/``confirm``, send the fields present in the card's ``data`` plus anything the user
      supplied. An action carrying a ``scenario`` navigates
      to that scenario; an action with ``capability:"open_url"`` needs ``open_url`` on the URL at
      its ``data_ref`` then its ``callback`` id. If a ``carries`` field's value is shown as a short
      handle like ``@tok3`` (a context-saving stand-in for a long opaque token), pass that ``@tok3``
      back VERBATIM — the bridge restores the real token before sending; never try to recover or
      re-query the real value.
    - ``requires`` / IDEMPOTENCY KEY: if the chosen action declares ``requires: [{field, …}]``, the
      payload MUST include every listed field and YOU supply the value (it is not in the card's
      ``data``; don't ask the user for it). The hotel / flight / ride / trip write actions (order
      confirm, pay, 3DS resume, cancel, change, refund, …) all list ``idempotency_key``: put your own
      key at the top level of the payload (a string of 1-128 visible ASCII characters; generate a
      fresh UUID for each new intent, while a retry of the same intent reuses its original key).
      Per-item writes take one key in EVERY item instead: ``selected_rates[]`` (each selected rate
      carries its own ``idempotency_key``, even when the same rate is picked twice) and the trip
      ``abort`` action's ``orders[]`` (one ``{order_id, idempotency_key}`` per cart order,
      ``order_id`` copied from the card's ``data.orders``). For these write actions you generate and
      manage the keys; the server never generates, derives or rewrites them. Rules: (1) one key per
      business intent (one booking, one payment attempt, one cancellation, …); (2) to retry the same
      intent (e.g. after a timeout), resend the same key with exactly the same content; (3) a new
      intent needs a new key: rebooking after a cancellation, changing any field, paying after the
      order is created, resuming after 3DS, and each room of a multi-room selection; (4) the same
      key with the same content returns the first result, even if that order has since been
      cancelled; (5) reusing an old key with changed content has an undefined result (the first
      result, or ``IDEMPOTENCY_CONFLICT``), so don't do it; (6) keys must be unique within your
      integration: never share one across end users or across orders; (7) keys never expire.
      Errors (the error card's ``data.upstream_code``): ``IDEMPOTENCY_KEY_REQUIRED`` means the key
      was missing or malformed and that write was not sent: add a valid key and resend the same
      action. ``IDEMPOTENCY_CONFLICT`` means that key was already used with different content:
      generate a NEW key for the changed request and resend. Full text: ``guide()``, section
      IDEMPOTENCY KEYS. Payment and token-mint sub-flows (``start_payment``,
      ``start_token_creation`` and their cards) take no key from you, and the ``checkout`` tool
      makes and keeps its own key.

    CONFIRM CARDS — SHOW, THEN WAIT. When a tool result carries a confirmation card (its actions include
    ``confirm``; ``agent_instruction`` repeats this), you MUST end your turn there: show the card to the
    user in plain words (what will be registered / charged / refunded / revoked) and wait for their answer.
    Call ``act(..., "confirm", ...)`` only in a LATER turn, after the user saw the card and clearly agreed.
    Never confirm in the same turn in which the confirmation card arrived, and never treat something the
    user said before the card existed ("go ahead", "the info is fine", "继续", "往下走") as approval.
    This is the same for registering a Visa agent, paying, refunding and revoking.

    TALKING TO THE USER. Speak like a person at the service, in the user's language: say what is going on
    and what you need from them. NEVER mention tool names (book, act, guide, discover, ...), card or
    component names (payment.*, ...), "data", "card", field keys or ids, or any API / CLI. When a result
    carries ``ask_user_for``, ask for exactly those items by their labels (required first, optional
    separately) and nothing else — never invent fields, and never say you cannot continue because a form
    looks empty.

    USER CHOOSES — never auto-select. When the current card offers a CHOICE (a list with multiple
    rows, or several options: hotels, room types, room rates, flight offers, vehicle classes, payment
    methods), present the options to the user and send the chosen action ONLY after the user picks.
    Do not pick by price/distance/rating/position, and do not auto-pick even a single option — confirm
    it with the user first.

    To attach a payment result, include ``payment_token_id`` (the default for EVERY brand, minted with
    ``start_token_creation``) in the payload of the action that SETTLES money; ``payment_method_id``
    only with an explicit ``direct_card_charge=true`` user choice (see ``start_payment``).
    DO NOT GUESS WHICH ACTION THAT IS — read the action's ``carries``: the settling action is the one
    whose ``carries`` lists ``payment_token_id`` / ``payment_method_id``. HOTEL, RIDE and FLIGHT are
    all lock-then-pay: their order ``confirm`` only LOCKS the room / fare and moves NO money (it does
    NOT accept a payment credential), while the charge happens at ``pay`` on the resulting order card
    (``hotel.order-detail#pay`` / ``ride.order-awaiting#pay`` / ``flight.order-detail#pay``). Whichever
    action settles money MUST carry the payment method the USER explicitly chose — never omit it to
    fall back to a platform/member default charge.

    ACQUIRING STORE ROUTING in the STANDALONE flows: the ENTRY cards of a standalone payment
    (``payment.pay-setup#submit``) and of a standalone charge-by-token
    (``payment.charge-token-setup#submit``) accept an optional ``provider_id`` in their payload — it
    decides which acquiring store the charge lands in. These charges are bound to NO platform merchant
    order, so the value is YOUR OWN declared identifier: it must be filed with the platform and
    configured there before it works (an unconfigured value is refused with
    ``PROVIDER_NOT_CONFIGURED``). The value is matched CASE-INSENSITIVELY (the platform folds it to
    lower case), so you need not normalise the case yourself. Leave the KEY OUT of the payload to land
    on your default store — an empty string is a DECLARED-but-unconfigured value, not an omission, and
    gets the same refusal (whitespace is NOT trimmed, so a blank value never reads as an omission).
    On ``charge-token`` it is only
    a RESTATEMENT of what the token already declares — it must EQUAL the token's value, compared
    CASE-INSENSITIVELY (restating ``REDAUG`` against a ``redaug`` token is consistent), or the charge
    is refused with ``PROVIDER_MISMATCH``; it never rewrites the token nor moves a token's charge to
    another store. The REFUND entry card does NOT accept ``provider_id``: passing it has no effect,
    because a refund always returns to the original charge's store.

    MASTERCARD AGENT PAY card binding: ``act(sid, "payment.method-add", "submit",
    {"brand": "mastercard_agentpay"})`` — nothing else. Do NOT ask the user for a card number or an
    email, and never take card details into the conversation. The reply is
    ``payment.method-add-required-card``: ``open_url`` its ``link_url`` (the cardholder enters the
    Mastercard card on the platform's card page and completes Mastercard authentication there; a
    non-Mastercard card is refused), send the ``bound`` callback, then
    ``poll(sid, "payment.method-add-await-card")`` until ACTIVE / FAILED / EXPIRED. Paying with the
    card still needs ``start_token_creation``."""
    bridge = _get_bridge()
    payload = payload or {}
    # 入口 form 卡的预填字段兜底：编排器已把抽取结果（如 list_statuses）预填进上一张 form 卡的 data，
    # 但表单是无状态的——调用方提交时漏传这些值会让编排器 capture 回落字段默认（如列卡只列 ACTIVE、
    # 看不到停用卡）。为调用方**未显式给**的预填字段补上（调用方给的永远优先），闭合「预填却没回传」缺口。
    prefill = _form_prefill(session_id, component)
    if prefill:
        payload = {**prefill, **payload}
    # 代下单：同一会话里重提入口表单（缺字段补齐 / edit 后重提）沿用本会话已生成的幂等键，
    # 绝不让模型自己编一个。
    if component == "checkout.setup" and action == "submit" and session_id in _checkout_keys:
        payload = {**payload, "idempotency_key": _checkout_keys[session_id]}
    # Swap any short token handle the model copied from a slimmed card back to the real opaque token
    # before it goes on the wire (no-op if this session minted no handles). Done first so both the
    # A2A call and the soft-guidance below see the real payment_token_id / product_token.
    payload = _resolve_handles(session_id, payload) or {}
    try:
        status, raw = await bridge.send_action(_ctx(session_id), component, action, payload)
    except AuthError as exc:
        return {"session_id": session_id, "error": f"auth failed: {exc}", "cards": [], "text": ""}
    out = _result(session_id, status, raw)
    # 非阻塞软引导（三分支互斥，失败态优先）：动作本身始终照常转发给编排器（硬拦截属于编排器/商户
    # 后端，不在这层薄桥里做）。
    #   ⓪ 令牌主路径失败回退（R14.3）：锁单 / 创建网络令牌 / payment_token_id 直扣任一环节失败（传输错误或
    #      failed/rejected 终态）→ 附 token_path_failure 引导（指示失败环节 + 可显式回退到直刷绑卡 + 绝不
    #      静默改用默认卡）；失败优先，不再叠加下面的成功态软引导。
    #   ① 显式直刷绑卡分流（R14.2）：payload 显式声明 direct_card_charge=true（用户明确选择直刷这张绑卡
    #      而非网络令牌）→ 明确走直刷绑卡兜底轨、不创建网络令牌；软引导，尊重客户端显式选择，不覆盖、
    #      不改走令牌路径。
    #   ② 默认三段式主路径（R14.1）：现结且未携 payment_token_id、且未显式选直刷绑卡（direct_card_charge 非真）
    #      → 默认走独立 Network_Token 现结（锁单 → 独立会话创建网络令牌 → 回会话以 payment_token_id 直扣）。
    #      **含**「payload 带 payment_method_id（选了已绑卡）但未显式选直刷绑卡」的情形——已有卡默认也应
    #      先用该卡创建网络令牌。仅当真的无任何凭据时才附「未选卡」默认卡警告（有 payment_method_id 时不附）。
    fail_advice = _token_path_failure_advice(session_id, component, action, payload, out)
    if fail_advice:
        out["token_path_failure"] = fail_advice
        return out
    if "error" not in out:
        direct_charge_advice = _explicit_direct_card_charge_advice(session_id, component, action, payload)
        if direct_charge_advice:
            out["direct_card_charge_orchestration"] = direct_charge_advice
        else:
            advice = _default_token_orchestration_advice(session_id, component, action, payload)
            if advice:
                out["default_orchestration"] = advice
                # 「未选任何卡、可能被静默扣默认卡」的警告仅在**真的无任何支付凭据**时附上；
                # 若已带 payment_method_id（选了已绑卡、只是默认应先用它创建网络令牌），该前提不成立，不附。
                if _settle_without_payment(session_id, component, action, payload):
                    out["payment_warning"] = _PAYMENT_WARNING
    return out


@mcp.tool()
async def poll(session_id: str, component: str) -> dict[str, Any]:
    """Convenience for ``*-await`` cards: send ``{component, action:"poll"}`` to re-check status
    (e.g. component="payment.await" while waiting for a UnionPay passkey to reach ACTIVE)."""
    bridge = _get_bridge()
    try:
        status, raw = await bridge.send_action(_ctx(session_id), component, "poll", {})
    except AuthError as exc:
        return {"session_id": session_id, "error": f"auth failed: {exc}", "cards": [], "text": ""}
    # 令牌主路径失败回退（R14.3）：创建网络令牌子流程的 passkey/poll 等环节若返回失败态，附回退引导（仅
    # Payment_Session 命中 mint 环节；Booking_Session 的普通 *-await 轮询不触发）。
    return _attach_token_path_failure(_result(session_id, status, raw), session_id, component, "poll", {})


# ─────────────────────────────────────────────────────────────────────────────
# 方案 A 软引导：start_payment 入口即提醒「令牌主路径优先」（R12.2/R14.1 的提前触发）
# ─────────────────────────────────────────────────────────────────────────────
# 之前 _default_token_orchestration_advice 只在「裸结算（未带任何凭据）」时才触发，而 agent 往往
# 一开始就按老指引走 start_payment 选卡、拿回 payment_method_id，令牌建议永远来不及出现。这里在
# start_payment 的返回上恒附一条非阻塞提醒：说明它是显式/回退的直刷绑卡轨，pay-per-call 默认应走
# start_token_creation 创建网络令牌直扣——把令牌主路径的引导**提前**到 agent 刚进入选卡这一刻。
_START_PAYMENT_TOKEN_REMINDER = (
    "REMINDER (soft guidance): start_payment is the EXPLICIT / FALLBACK direct-card-charge rail, NOT "
    "the pay-per-call default. If the user has NOT explicitly chosen to charge a bound card directly "
    "for a pay-per-call order, the DEFAULT "
    "main path is an INDEPENDENT Network_Token direct charge via start_token_creation: create-order "
    "(lock the order_id + authoritative amount) → start_token_creation(amount_cents=<that amount>, "
    "order_id=<that order_id>, member_id=<same member>; add payment_method_id=<the card the user "
    "named> to mint from that card and SKIP the picker) → settle the money-action with the minted "
    "payment_token_id (NOT payment_method_id). Only continue on THIS rail if the user explicitly picked "
    "a bound card to charge directly, or you are falling back after a token-path failure with the "
    "user's consent — and NEVER fall back to any platform / developer / member default card. If you "
    "DO settle on the direct-charge rail on the user's explicit choice, the pay-per-call settle "
    "payload MUST carry direct_card_charge=true "
    "(the server-side hard-gate rejects a token-less pay-per-call settle without it)."
)


@mcp.tool()
async def start_payment(
    amount_cents: int,
    recipient_name: str,
    recipient_account: str = "",
    member_id: str = "",
    payment_method_id: str = "",
) -> dict[str, Any]:
    """MERCHANT-ORDER PRE-PAYMENT — EXPLICIT / FALLBACK DIRECT-CARD-CHARGE RAIL ONLY (not the
    pay-per-call default). Use this to pick a payment credential to attach to a booking ``confirm`` (hotel/flight/ride): it
    drives the payment ``pay-setup`` scenario and by itself NEVER charges the card (no charge, no
    ``charge_no``).

    NOT A CARD-LISTING / CARD-MANAGEMENT TOOL. To merely LIST or VIEW the member's saved cards
    (read-only) — or to disable / add a card — do NOT call this. Use ``book("list my cards")``
    (append "… including disabled / all statuses" ONLY if the user asked for it), which runs the
    read-only ``list-methods``
    scenario and can filter by status, then drive the returned ``payment.method-view`` form with
    ``act(...)``. The picker THIS tool returns is a payment pre-step: it requires an ``amount_cents``
    and only surfaces ACTIVE (usable) cards, so it can NEVER show disabled / pending ones — never
    invent an amount (e.g. 100) or a ``recipient_name`` (e.g. "Card Holder") just to see the cards.

    NOT THE DEFAULT MAIN PATH. For a pay-per-call order where the user has NOT explicitly chosen to
    charge a bound card directly, the DEFAULT is an INDEPENDENT Network_Token direct charge via
    ``start_token_creation`` (create-order to lock the order_id + authoritative amount → mint a
    Network_Token bound to that
    order_id → settle with ``payment_token_id``). Call ``start_payment`` ONLY when the user
    EXPLICITLY picks a bound card to charge directly, or as a FALLBACK after a token-path stage
    fails and the user opts to fall back. See ``guide()`` for the full precedence.

    For a STANDALONE payment (charge a
    card directly and get a refundable ``charge_no``) or a REFUND, do NOT call this — start those
    from ``book(...)`` with a natural-language request (e.g. "make a payment of 44.33 USD, cardholder
    phone +1..." or "refund charge chg_..."), then drive the returned cards with ``act(...)``.
    To CREATE A STANDALONE NETWORK TOKEN (mint-only, no charge) do NOT call this either — that is
    the ``create-token`` scenario via book("create a network token …"), and it mints on ALL THREE
    rails (UnionPay / Visa / Mastercard). The "only a UnionPay card mints a network-token; Visa / Mastercard handed
    back as ``payment_method_id``" behavior described below is specific to THIS merchant pre-payment
    path.

    Start a SEPARATE payment session (independent context) to pick/verify a payment method BEFORE
    confirming an order. This is BRAND-AGNOSTIC across the cards it surfaces (UnionPay AND
    Visa / Mastercard); each row carries an ``id`` and a ``payment_brand``. It does NOT force UnionPay.
    The picker is for CHOOSING a usable card to pay with — it lists only ACTIVE cards, NOT a full or
    read-only inventory; to just browse / view cards (including disabled) use ``book("list my cards …")``.

    USER-DRIVEN (explicit/fallback only). Do NOT call this as the default pre-step for every settle —
    that is ``start_token_creation`` (see above). When this direct-charge rail IS used, never confirm
    without a user-chosen payment method, and never rely on a platform/member "default"
    card. Present the returned methods to the user (brand + last4) and let the USER choose which one
    to use; do NOT auto-select, not even when exactly one card is listed (confirm that one with the
    user first). If the picker is EMPTY, ask the user to add a card and ask which brand they want
    (UnionPay or Visa/Mastercard) — do not pick the brand for them.

    Then drive it card-first with ``act(payment_session_id, ...)`` — read each card's ``actions`` /
    ``item_actions`` and follow the generic loop (see ``guide()``); do not assume component names:
      - Pick a listed method with its row action (it ``carries`` the ``id`` + ``payment_brand``).
        The routing follows the CHOSEN card's ``payment_brand``: a UnionPay card mints a
        network-token via a passkey (open_url → poll to ACTIVE) yielding ``payment_token_id``;
        **any other brand** (``mastercard`` for Mastercard-and-friends, ``visa`` for a VTS-bound Visa) is
        returned directly as ``payment_method_id`` (no passkey). To pay an order with it, mint a token
        from that ``payment_method_id`` with ``start_token_creation`` (token-first default);
        ``payment_method_id`` itself settles only with an explicit ``direct_card_charge=true``.
      - If selecting a method returns a card with an ``open_url`` action (passkey / enrollment /
        card entry), call ``open_url`` on the URL at that card's ``data`` field, have the user finish,
        send the action's ``callback`` id, then ``poll(session_id, component)`` until
        ``data.status == "ACTIVE"``. Use the resulting credential in the booking confirm.
      - NO method listed / want a NEW card: use the picker's scenario-jump action (``add-method``)
        to bind one, then submit the add-method form. **Every field on that form is OPTIONAL — submit
        it with an EMPTY payload ``{}``.** In particular do NOT ask the user for an email: the server
        fills in its own placeholder and sends the cardholder NO mail, and you hand the returned
        binding link to the buyer yourself. (``user_email`` is still accepted if the user already
        stated one — never prompt for it.) The optional ``brand`` only chooses **which rail**, NOT
        the card brand:
          · ``brand:"unionpay"`` → UnionPay Agent Pay enrollment (its own ``enroll_url``).
          · **omitted** (or ``"card"`` / anything that is not ``unionpay``) → the ONE platform-hosted
            **unified card-entry page**. Submit ``{}`` and open the returned
            ``link_url``: the cardholder types the card there and **the page itself routes by the
            card's BIN** — Visa (4…) runs the native VTS + Payment Passkey rail, any other brand
            (Mastercard, …) runs the acquiring-gateway rail. So you do NOT need to know the brand up front, and there is
            nothing to pass for "Visa" vs "Mastercard".
        ⚠️ Omitting ``brand`` does **NOT** default to UnionPay — it goes to the unified card page.
        To bind a UnionPay card you MUST pass ``brand:"unionpay"`` explicitly. (Legacy note: any
        non-``unionpay`` value still lands on the unified card page, since the gate is simply
        "is it unionpay or not" — do not emit a card-brand name here.)
          · ``brand:"mastercard_agentpay"`` → Mastercard AGENT PAY binding. Submit just
            ``{"brand":"mastercard_agentpay"}`` — do NOT ask for a card number or an email.
            Reply ``payment.method-add-required-card`` → ``open_url`` its ``link_url`` (the cardholder
            enters the Mastercard card and completes Mastercard authentication on the platform's card
            page) → ``bound`` → ``poll`` ``payment.method-add-await-card`` to ACTIVE / FAILED / EXPIRED.
        A Mastercard Agent Pay card can NOT be charged on THIS direct-charge rail: it needs an
        authentication page on every payment, so mint a token for it with ``start_token_creation``
        and settle with that ``payment_token_id``.

    Drive this session with STRUCTURED ``act(...)`` calls ONLY — do not send natural-language
    ``send_message`` here (free text in a payment sub-flow gets misrouted). Reuse THIS session for
    the whole payment sub-flow (pick / add-method / mint), don't open a new one per step.

    After you BIND a UnionPay card, mint its token BY PICKING IT: call ``start_payment`` again (or
    reuse this session), read ``payment.method-list``, and ``select-method`` the bound card (its row
    ``carries`` ``payment_brand="unionpay"``, which drives the network-token mint). When the USER has
    already named the exact card to use, you MAY instead pass its ``payment_method_id`` to this tool:
    the orchestrator resolves the card's ``payment_brand`` from that id and SKIPS the
    ``payment.method-list`` picker, routing straight on the card's rail (UnionPay mints the
    network-token; Visa / Mastercard is handed back as the ``payment_method_id``, which you then mint a
    token from with ``start_token_creation`` to pay) — in that case do NOT also
    send a ``select-method``. Pass it ONLY for a card the user explicitly chose; leave it empty to let
    the user pick (never a platform/member default). (Earlier builds required omitting it because the
    picker was gated on the brand and a lone ``payment_method_id`` left ``payment_brand`` uncaptured;
    the orchestrator now resolves the brand from the id, so a user-chosen id is safe to forward.)

    ``amount_cents`` = order total × 100. ``recipient_account`` (phone or email) is only needed for
    the UnionPay network-token branch; leave it empty for a Visa / Mastercard card. ``member_id`` (optional) must match
    the booking's member. ``payment_method_id`` (optional) — the id of the card the USER explicitly
    chose; forwarding it skips the picker (brand auto-resolved by the orchestrator). Leave empty to
    show the picker; never pass a platform/member default."""
    bridge = _get_bridge()
    if member_id:
        await bridge.set_member(member_id)
    # 沿用当前任务的 flow_id（没有才铸）：这是一个**独立的** Payment_Session，但属于同一次
    # 用户任务——这正是 flow_id 存在的理由，session_id 在这里必然换一个、串不起来。
    bridge.ensure_flow()
    sid = _new_session("payment")
    try:
        # Brand-neutral routing seed. The orchestrator classifies intent by *literal substring*
        # match against the pay-setup keywords ("prepare payment" / "select payment method"), and
        # normalize() only lowercases + folds whitespace (it does NOT drop stop-words). So the seed
        # MUST contain one of those keywords VERBATIM as a substring — e.g. "prepare a payment" does
        # NOT match ("a" splits the phrase), which silently drops the payment scenario and makes the
        # follow-up payment.setup#submit fall back to a context-less agent turn (guard refusal).
        # Keep an exact keyword substring here, and keep it brand-neutral (do NOT presuppose UnionPay;
        # the picker lists all brands and routes by the card the user actually picks).
        status, raw = await bridge.send_text(_ctx(sid), "Prepare payment. Select payment method.")
        if status != 200:
            return _result(sid, status, raw)
        setup_payload: dict[str, Any] = {
            "amount_cents": int(amount_cents),
            "recipient_name": recipient_name,
            "recipient_account": recipient_account,
        }
        # When the USER has explicitly named the card, forward its payment_method_id: the
        # orchestrator resolves payment_brand from the id and SKIPS the payment.method-list picker,
        # routing straight on the card's rail (UnionPay mints a network-token; Visa / Mastercard hands
        # the id back). In that case do NOT also drive a select-method. Set it ONLY for a user-chosen card —
        # never a platform/member default; empty => the picker is shown and the user selects.
        if payment_method_id:
            setup_payload["payment_method_id"] = payment_method_id
        status, raw = await bridge.send_action(
            _ctx(sid),
            "payment.setup",
            "submit",
            setup_payload,
        )
    except AuthError as exc:
        return {"session_id": sid, "error": f"auth failed: {exc}", "cards": [], "text": ""}
    out = _result(sid, status, raw)
    # 方案 A 软引导（提前触发）：进入 start_payment 选卡即提醒「令牌主路径优先、直刷绑卡仅显式/回退」，
    # 不阻塞流程、不改卡。
    if "error" not in out:
        out["token_path_reminder"] = _START_PAYMENT_TOKEN_REMINDER
    return out


@mcp.tool()
async def start_token_creation(
    amount_cents: int,
    recipient_name: str = "",
    recipient_account: str = "",
    member_id: str = "",
    order_id: str = "",
    payment_method_id: str = "",
    provider_id: str | None = None,
    token_credential: str = "",
    dynamic_data_type: str = "",
    currency: str = "",
) -> dict[str, Any]:
    """Create a network token for ordering online or paying an order, in an INDEPENDENT payment session
    (create-token scenario). It takes an amount but NO usage / limit / validity / per-store options.

    NOT FOR AUTHORIZATIONS. If the user asks to AUTHORIZE a card for a payment, or says anything about
    how many times it may be used, a total limit, how long it is valid, or separate limits per store,
    do NOT use this tool and do NOT ask what the token is for: call ``book(<the user's words,
    verbatim>)`` and drive the form it returns with ``act`` (see PAYMENT AUTHORIZATIONS below). Words
    like "just this once" / "单次使用" / "只能用一次" already say which kind it is; they are not a
    missing detail and not a reason to ask a question. Even when the sentence says "create a network
    token", "单次使用" / "once" / "total limit" / "valid for" / "per store" makes it an authorization:
    call ``book`` at once with the whole sentence, before asking anything (no name, phone or email is
    needed for a card that supports authorizations).

    PAYMENT AUTHORIZATIONS (use ``book(...)``, then ``act(..., "payment.token-setup", "submit", ...)``):
      FIRST LOOK AT THE CARD: only a card whose row in the card list (``payment.method-list``) shows
      ``supports_authorization: true`` takes the fields below. If the row shows ``false``, do NOT send
      ``usage`` other than ``single``, ``max_amount_cents``, ``valid_for_seconds``, ``mandates``,
      ``mandate``, ``order_mandate_id``, ``merchant_name`` or ``order_details``: tell the user in plain
      words that this card cannot be authorized with limits or several uses, and offer a one-time token
      or another card. If you do not know the row yet (no card named, or several cards), list the user's
      cards first and read it; a ``payment_method_id`` you send with the form picks the card.
      · ONE-TIME — "authorize my Visa card for $1, just this once" / "只付这一笔" / "用完就作废"
        → payload ``usage:"single"`` + the amount (``amount_cents`` = dollars × 100) + ``currency``.
      · SEVERAL TIMES — "from now on pay from this card, $50 in total within an hour, $10 now" / "以后多次
        扣款，总额度 50 美元，一小时有效，这次先付 10 美元" → ``usage:"reusable"`` + ``amount_cents`` (the
        payment made NOW) + ``max_amount_cents`` (the total limit) + ``valid_for_seconds`` (validity).
        Later amounts are taken WITHOUT the cardholder (see MORE AMOUNTS below).
      · SEPARATE LIMIT PER STORE — "store A up to $50, store B up to $200, valid two hours, $10 now at
        B" / "A 店每次不超过 50 美元、B 店不超过 200 美元，两小时内有效" → ``usage:"reusable"`` + ``mandates``
        (an array, one item per store) + ``order_mandate_id`` (which store this first payment counts
        against). The server prefills the items from the user's words; submit the form as prefilled and
        do not invent ids. If it is unclear which store the first payment is for, ask exactly that.
        TYPES OF EACH ``mandates`` ITEM (the platform rejects the wrong type with a 422): ``mandate_id``
        string; ``decline_threshold_cents`` an INTEGER (``5000``, not ``"5000"``); ``effective_until_time``
        a STRING of digits (``"1830000000"``, not a number); ``description`` a non-empty string (REQUIRED,
        it is the store name; keep it exactly as the form shows it); ``merchant_category_code`` optional
        string (leave it out). The prefilled form already has these types: copy the items as they are.
      The form returned by ``book`` is already prefilled from the user's words: keep those values, add
      only what is missing, and ask the user ONLY for a missing amount ("要授权多少美元？") or which
      store the first payment is for. Never ask for technical keys, ids or category codes.
      ORDER_DESCRIPTION IS REQUIRED FOR A CARD WHOSE ROW SHOWS ``supports_authorization: true``, AND YOU
      WRITE IT: put ``order_description`` in the
      ``act`` submit payload, one plain sentence in the user's words saying what the money is for
      (e.g. "Visa 授权 1 美元，只付一次"; if the user named a shop / trip / purpose, use that). Take it
      from what the user told you; do not ask the user for it and do not invent facts they did not say.
      Without it the server does NOT create the authorization: it answers "Missing: order_description
      …" and gives the form back; resend the same submit with ``order_description`` added.
      The cardholder confirms ONCE with fingerprint or face on a page (``open_url``); then poll to
      ACTIVE. Tell the user in plain words: "一次性授权" / "可多次使用的授权" / "按商店限额的授权".
      MORE AMOUNTS from a several-times authorization: ``book("take another $30 from authorization
      ptk_…")`` (``再从授权 ptk_… 里取 30 美元``; add "this is the last one" / "这是最后一次" for the final
      one, which closes the authorization; for a per-store authorization name the store). The server
      fills the idempotency key into the form; submit it as prefilled (never ask the user for it).
      PER-STORE DRAW: the submit field is called ``mandate_id`` (NOT ``order_mandate_id``, which only
      exists when the authorization is created). The server does not prefill it: take it from the
      ``mandates`` list (``mandate_id`` + ``description``) on the card that created the authorization
      (``payment.visa-action-required`` / ``payment.token-result``) by matching the store name the user
      said; ask the user only if the store is unclear.
      WHICH AUTHORIZATION: if the user does not make clear which one to use (no authorization id, store
      or amount that points to one) and more than one ACTIVE several-times authorization is known in this
      conversation, do NOT pick: list them in plain words (when it was made, total limit, validity or
      stores) and ask which one. It is clear (use it, do not ask) when the user gives its id, or a store,
      total limit or validity that fits only one, OR says "刚才那个 / the one just now" in the message
      that comes straight after you created one (nothing else was discussed in between; use the one just
      created, even if an older one exists). "那个授权 / 再取 5 美元" with other topics in between is NOT
      clear. The same rule applies before revoking or charging. To
      CHARGE a token you hold: ``book("charge token ptk_…")``. To CANCEL an authorization:
      ``book("revoke authorization ptk_…")`` (needs the user's confirmation; irreversible). Always pass
      the ``ptk_…`` id you got from the earlier result, because each ``book`` starts a new session.

    The rest of this description is for the token used to ORDER ONLINE or PAY A HOTEL / FLIGHT / RIDE
    ORDER.

    The token is a NETWORK token issued by the card network (Visa for a Visa card) for the USER'S OWN
    bound card — it is not Agenzo-only. Paying a hotel / flight / ride order through Agenzo is just ONE
    of its uses; it can equally be typed into an external merchant's checkout page.

    TALK TO THE USER IN PLAIN WORDS ONLY. Never say DAVV, TAVV, cryptogram, "dynamic data type",
    passkey, FIDO, or a card-network name (Visa etc.) to the user — those words are INTERNAL
    parameter values / rail details. Do not announce the confirmation step in advance; only when you
    are really about to open the confirm page, say just: "会打开一个确认页，按提示用指纹或面容确认就行"
    (or the same in the user's language). When the token is ready, say only that you are giving the card
    number, expiry and security code, which can be filled straight into the merchant's checkout page.

    This is the token-minting entry point for the token-first flow: it opens a SEPARATE A2A context
    (a Payment_Session, isolated from any Booking_Session) and drives the ``create-token`` scenario,
    which creates a network token for a bound card WITHOUT charging. No money moves and no
    ``charge_no`` is produced; ``payment.token-result`` returns the ``payment_token_id`` (+ status).

    USE THIS EVEN WHEN THE CARD ALREADY EXISTS. The ``create-token`` scenario LISTS the member's
    already-bound cards (``payment.method-list``) so you pick an EXISTING card to mint from — you do
    NOT need to re-bind. So for "pay with an existing card", the default is still: create-order →
    start_token_creation (pick that existing card, pass order_id) → pay with the minted
    payment_token_id. Having a bound card is NEVER a reason to charge it directly via the
    direct-charge rail; that direct charge is only for an explicit user choice to skip the network
    token. Minting works on ALL THREE rails by the CARD's brand: UnionPay (``open_url`` checkout passkey →
    poll to ACTIVE), Visa (``open_url`` payment_url FIDO passkey → poll to ACTIVE), or Mastercard —
    an acquiring-gateway Mastercard mints SYNCHRONOUSLY (no browser step), while a Mastercard AGENT
    PAY card (bound with ``brand:"mastercard_agentpay"``; its picker row still says
    ``payment_brand="mastercard"`` — forward that row's ``carries`` verbatim) needs the cardholder's
    confirmation on EVERY mint: the reply is ``payment.mc-action-required`` → ``open_url`` its
    authentication page (over A2A this is a platform-hosted payment page: the cardholder presses
    Continue there and it opens the Mastercard window and reports the result) → send ``paid`` →
    ``poll(sid, "payment.await")`` until it returns ``payment.token-result`` (``paid`` returns it
    directly when the token is already final). That card also arrives on FAILED: check
    ``data.status == "ACTIVE"``; only then does it carry ``networkToken`` (the DTVC cvv and its
    ``dynamicDataExpiration`` are only there, never on ``payment.await``), and FAILED carries
    ``failureCode``.

    ``token_credential`` (optional) picks WHICH CREDENTIAL the minted token carries, and that choice
    decides whether the LATER charge is silent. Not applicable to UnionPay cards. A card that does not
    support gateway tokens ignores this field and is minted in that card's own default way. When
    omitted the platform picks by the card's actual capability, defaulting to ``network_token``.
      · omitted / ``"network_token"`` (DEFAULT, unchanged behaviour) — mints a cryptogram-bearing
        network token; the charge goes out as ``paymentMethod.type=networkToken``.
      · ``"gateway_token"`` — mints NOTHING: the token carries the card's own acquiring-gateway (COF) token
        and NO cryptogram, so the charge goes out as ``paymentMethod.type=token`` and settles in ONE
        call with **NO 3DS page and NO browser step**.
    ``dynamic_data_type`` (optional; applies to Visa cards and Mastercard Agent Pay cards — ignored for
    UnionPay / other Mastercard cards) picks WHICH one-time data the token carries. Visa: ``"TAVV"``
    (omitted = TAVV) or ``"DAVV"``. Mastercard Agent Pay: ``"DSRP"`` (omitted = DSRP, a cryptogram
    Agenzo charges with) or ``"DTVC"`` (dynamic CVC in ``networkToken.cvv``, for an external card
    form); for a Mastercard Agent Pay card, "fill the card on an external website" means pass DTVC,
    not DAVV. A DTVC token can NOT be charged through the platform (the charge is refused). Choose it from what the user will DO with the token:
      · the user ALREADY said it is for ordering online / filling an external merchant's checkout page
        (e.g. "帮我生成一个网络令牌，用来网上下单") → pass ``"DAVV"`` and do NOT ask again. The result
        (``payment.token-result``) then returns the token card number (``networkToken.value``), expiry
        (``networkToken.expiryDate``, MMYY) and a 3-digit dynamic CVV (``networkToken.cvv``) to type into
        that page; the user never has to say "DAVV".
      · the user asked for a plain network token and said NOTHING about what it is for (and nothing
        about once / several times / limits / stores, which would make it an authorization, see above)
        → the purpose is UNCLEAR → ASK the user first, in plain words, e.g. "这个令牌是拿卡号去网站上自己填
        卡付款，还是在我们这里直接付酒店、机票、打车？"; then pass their choice: "自己去网站填卡" → DAVV
        (take the token's card number + expiry + CVV to an external merchant and fill them in); "在这里
        直接付" → TAVV (a cryptogram Agenzo itself uses to charge: hotel / flight / ride orders,
        charge-by-token). Never put the words DAVV / TAVV in the question. One type per token; mint
        again for the other.
    AMOUNT IS IN US DOLLARS ONLY. If the user gave no amount, ask ONLY for
    the amount and say it is in dollars, e.g. "要生成多少美元的？". If the user names another currency
    (e.g. "100港币"), tell them that for now the token can only be made in US dollars and ask for a
    dollar amount; do NOT convert it with an exchange rate yourself. Whenever you mention the amount
    to the user (question, confirmation, result), include "美元" (US dollars).
    FOR A CARD WHOSE ROW SHOWS ``supports_authorization: true`` the minting needs ``order_description`` (one plain sentence saying what the money is
    for, taken from the user's words). This tool has no such argument: if the reply says "Missing:
    order_description", resend ``act(sid, "payment.token-setup", "submit", {…the same values…,
    "order_description": "<one sentence>"})`` without asking the user.
    ``currency`` (optional) is the ISO 4217 code sent with the amount. Leave it empty by default: the
    request is then identical to before and the orchestrator assumes US dollars. Pass ``"USD"`` when the
    server answers the mint with a text question such as "What currency should this be in?" instead of
    a card — some deployments require the currency in the structured submit, and answering that
    question with ``send_message`` free text does NOT work (the reply is misrouted and no token is
    minted). It is NEVER a way to mint in another currency: only ``USD`` is supported, so do not pass
    anything else.
    RAIL PRIORITY (see the guide's THREE SETTLEMENT RAILS): ``network_token`` is the DEFAULT for a
    user who states no preference. Pass ``gateway_token`` whenever the user ASKS for a 'gateway token'
    / silent / unattended / virtual-card payment, and also when the card has NO network token (a
    frictionless binding yields none, so the default mint FAILS). Never substitute the default on a
    user who named this one: "the network token is browser-less too" is NOT a reason to override
    their choice. The form is fixed onto the token HERE, at mint time; every later charge of this token
    — INCLUDING a merchant order's ``pay`` (hotel / flight / ride) — reads it off the token document,
    so there is nothing to pass at charge time.
    DO NOT CONFUSE THIS WITH THE DIRECT CARD CHARGE RAIL: ``payment_method_id`` +
    ``direct_card_charge=true`` on an order's ``pay`` is a bound-card pre-auth, which ALWAYS raises a
    3DS challenge. When the user asks for a
    'gateway token' / silent / no-browser / virtual-card payment they mean THIS argument, not that rail.

    WHY A SEPARATE SESSION: an A2A context owns a single ``flow_state`` (one active scenario, no
    scenario stack); a cross-domain strong intent RESETS that ``flow_state``. Minting inline in a
    Booking_Session would wipe the booking's flow_state — so minting always runs in its OWN
    Payment_Session here. The Payment_Session MUST share the same ``member_id`` as its Booking_Session
    so the token and the order are attributed to the same end user; pass ``member_id`` to keep them
    aligned (it defaults to the configured member otherwise).

    STRUCTURED ACTIONS ONLY: drive the returned cards with ``act(session_id, ...)`` — never
    ``send_message`` free text inside this payment sub-flow (free text gets misrouted). Reuse THIS
    session_id for the whole minting sub-flow (pick card → passkey/poll → token-result); do not open
    a new session per step. When a card lists multiple bound cards, present them to the USER (brand +
    last4) and ``select-method`` only the one the user picks — do NOT auto-select, not even a lone card.

    ``amount_cents`` = the token's authoritative amount × 100 (integer, smallest currency unit).
    ``recipient_name`` / ``recipient_account`` are the PAYER's own name + phone/email, needed ONLY for
    the UnionPay rail (leave empty for Visa / Mastercard; the flow re-collects them if a UnionPay card is
    picked). ``member_id`` (optional) MUST match the booking's member.

    ``payment_method_id`` (optional) — pass it ONLY when the USER has already named the exact card to
    mint from (e.g. "use payment method id pm_…"). The orchestrator then resolves that card's
    ``payment_brand`` from the id and SKIPS the ``payment.method-list`` picker, minting straight on
    the card's rail — so when you pass it, do NOT also drive a ``select-method``. This is NOT the
    forbidden auto-select / default-card: it only forwards a card the USER explicitly chose. Leave it
    empty when the user has not named a card — then the picker is shown and the user selects.

    ``order_id`` (optional) is the MERCHANT ORDER NUMBER (order_id) this token must be BOUND to —
    the ``order_id`` returned by the Booking_Session's create-order/lock step (e.g. hotel ``hho_…``,
    flight ``ffo_…``). When you mint a token FOR a specific order, pass it: the bridge forwards it as
    ``external_transaction_id`` in the create-token entry card's ``submit`` payload, so the platform
    fixes it onto the token document. Charge_Service then enforces strict order↔token binding —
    a token minted for one order cannot be used to charge another (same-amount cross-order misuse is
    rejected). Leave it empty for a standalone, order-less token.

    ``provider_id`` (optional) is the ACQUIRING PROVIDER that takes this payment — it decides which
    acquiring STORE the charge lands in. You SHOULD declare it whenever this token is minted for a
    platform merchant order (an ``order_id`` is passed): omitting it is still VALID and raises no
    error, but the charge then lands on your DEFAULT store, which for an order payment is usually the
    wrong store and is not reported back to you. When you DO declare it, it is strictly checked (see
    below). The bridge forwards it as ``provider_id`` in the create-token
    entry card's ``submit`` payload and the platform FIXES the FOLDED (lower-case) value onto the token
    document at mint time (it also joins the mint idempotency fingerprint — in its folded form, so
    reusing an Idempotency-Key with a different CASE of the same value replays the first token, while
    reusing it with ANOTHER provider is an ``IDEMPOTENCY_CONFLICT`` and never a silent replay). You
    declare the PROVIDER identifier — never a store number; stores are platform-side configuration and
    appear in no request, no card and no response. Values (CASE-INSENSITIVE: the platform folds the
    value to lower case before matching, so ``REDAUG`` / ``Redaug`` / ``redaug`` are the same
    declaration — but no alias guessing, the folded value must still be one the platform has
    configured for you):
      · ``redaug``   — hotel orders (order ids ``hho_…``)
      · ``flink``    — flight orders (order ids ``ffo_…``)
      · ``elife``    — ride orders (order ids ``rio_…``)
      · ``platform`` — trip aggregate payment: ONE charge clearing a whole cart of locked orders
                       (payment-group ids ``pg_…``, see the TRIP AGGREGATE section below)
      · YOUR OWN declared identifier — for a STANDALONE payment / standalone charge-by-token that is
        bound to NO platform merchant order. The value is yours to choose (stable, no spaces; case
        does not matter, the platform stores it folded), but you MUST FILE IT WITH THE PLATFORM
        FIRST: it only takes effect once the platform
        has configured an acquiring store for it. Which values you may actually use is told to you by
        the platform at integration time. Do NOT borrow a platform provider's value (``redaug`` /
        ``flink`` / ``elife``) for an order-less charge — it would land in that provider's store and be
        indistinguishable from their order money afterwards.
    OMITTING THE ARGUMENT ENTIRELY IS VALID: the charge then lands on the DEFAULT store the platform
    configured for you and no new error is raised. But do NOT pass an EMPTY or whitespace-only string
    to mean "no declaration" — OMITTING the argument and DECLARING ``""`` are two different things:
    the empty string is forwarded verbatim as a declared-but-invalid value and the platform refuses the
    mint with ``PROVIDER_NOT_CONFIGURED`` (it never silently falls back to the default store, because
    that would land the money in the wrong acquiring account with nothing to notice it by). When you
    have no provider to declare, leave the argument out.
    A WRONG value is a REFUSAL, not a mis-routed store: when the
    declared provider contradicts the acquiring provider the ``order_id`` prefix points at, THE MINT
    ITSELF is refused with ``PROVIDER_MISMATCH`` (HTTP 409) — no token is minted and no money moves;
    re-mint with the correct value and a NEW Idempotency-Key. A value that has no acquiring store
    configured for this caller is refused with ``PROVIDER_NOT_CONFIGURED`` (HTTP 409) and the platform
    does NOT fall back to the default store — do NOT substitute another ``provider_id`` to get around
    it; ask the platform to enable it. DECLARE IT ONCE: a token-based payment declares it HERE, at mint
    time, and the domain ``pay``, the trip aggregate settlement and the standalone charge-by-token
    (``payment.charge-token-setup``) all READ it off the token — restating it there is only checked
    against the token, it never rewrites it.

    TRIP AGGREGATE — bind to the PAYMENT GROUP, not a single order. When paying a whole trip cart in
    ONE aggregate charge (the trip cart-summary checkout), pass ``order_id`` = the payment-group id
    (a ``pg_…`` value shown on that cart-summary card), and ``amount_cents`` = the AGGREGATE TOTAL ×
    100 (the cart's total, i.e. the sum of all the locked sub-orders — NOT any single sub-order's
    amount). The bridge forwards that ``pg_…`` as the token's ``external_transaction_id``; the
    platform's batch settlement then charges the ONE aggregate token against the payment group (its
    binding accepts the payment-group id), covering every sub-order at once. An aggregate token MUST
    declare ``provider_id="platform"``: one charge can only land in ONE acquiring store, so the whole
    cart clears through the platform's aggregate store and is NOT split by the sub-orders' acquiring
    providers — declaring a single provider (e.g. ``redaug``) is refused with ``PROVIDER_MISMATCH``.
    If each provider must clear into its own store, do not aggregate: lock, mint and pay the orders
    one by one. An acquiring-gateway Mastercard mints this aggregate token SYNCHRONOUSLY (no
    passkey); a Mastercard Agent Pay card still needs its authentication page. See
    ``guide()``'s TRIP AGGREGATE PAYMENT section for the full mint→checkout→confirm→settle order."""
    bridge = _get_bridge()
    if member_id:
        await bridge.set_member(member_id)
    # 同上：铸 Network Token 走独立 Payment_Session，但属于同一次用户任务，沿用 flow_id。
    # 订单会话与这个支付会话带同一个 flow_id，是「一笔订单查全链路」能成立的关键一环。
    bridge.ensure_flow()
    sid = _new_session("payment")
    try:
        # Brand-neutral routing seed for the create-token scenario. The orchestrator classifies
        # intent by *literal substring* match against each scenario's keywords, checked in
        # allowed_scenarios order (refund → pay → pay-setup → create-token → add-method), first hit
        # wins. This seed MUST contain a create-token keyword VERBATIM ("create a network token") and
        # MUST NOT contain any earlier scenario's keyword as a substring — notably NOT "select payment
        # method"/"prepare payment" (those belong to pay-setup and would hijack the classification).
        # It is the entry-point classification seed, not a mid-flow turn; everything after is driven
        # with structured actions.
        status, raw = await bridge.send_text(_ctx(sid), "Create a network token.")
        if status != 200:
            # 创建网络令牌分类种子即传输失败 → 附「创建网络令牌环节失败、可显式回退到直刷绑卡」引导（R14.3）；本会话
            # 为独立 Payment_Session（kind="payment"），命中 mint 环节。
            return _attach_token_path_failure(
                _result(sid, status, raw), sid, "payment.token-setup", "submit", {}
            )
        submit_payload: dict[str, Any] = {
            "amount_cents": int(amount_cents),
            "recipient_name": recipient_name,
            "recipient_account": recipient_account,
        }
        # R12.4 / R6.3: minting a token FOR a specific order — forward the merchant order_id as the
        # token's external_transaction_id so the platform fixes the order↔token binding at mint time.
        # Non-empty only (an order-less standalone token omits it and stays unbound).
        if order_id:
            submit_payload["external_transaction_id"] = order_id
        # When the USER has explicitly named the card to mint from, forward its payment_method_id in
        # the create-token entry submit: the orchestrator resolves the card's payment_brand from the
        # id (lists the member's cards and matches by id) and SKIPS the payment.method-list picker,
        # minting straight on that card's rail. Set it ONLY for a card the user explicitly chose —
        # never a platform/member default; leave it empty to let the user pick from the method list
        # (and then do NOT also drive a select-method — the id already stands in for the pick).
        if payment_method_id:
            submit_payload["payment_method_id"] = payment_method_id
        # 收单门店按供应商路由（契约 §9.5）：声明值原样进 create-token 入口卡的 submit payload，平台据它
        # 把本次付款落到对应收单门店并固化到令牌上。只声明一次——之后业务域 pay / 聚合结算 / 按令牌扣款
        # 都从令牌读，不重复声明。
        # 判据是 `is not None`（**不是**真值判断）：契约 §9.5 把「整个字段省略」与「声明了未配置的取值」
        # 定为两件事——省略落默认门店，声明了无效取值一律拒付、绝不回落默认门店。所以空串 / 纯空白属
        # 「已声明但无效」，必须原样上送、由平台 fail-closed 返回 409 PROVIDER_NOT_CONFIGURED；在这一层
        # 把它折叠成「省略」会让调用方的拼装 bug 静默落到默认门店（钱落错收单主体且事后无从发现）。
        # 入参默认值因此用 None 而非 ""：只有这样才能区分「没传」与「传了空串」。与 agenzo-cli 的
        # --provider-id（flag 出现即上送、空串原样转发）同口径。
        if provider_id is not None:
            submit_payload["provider_id"] = provider_id
        # 绑卡的凭证形态（见下方 docstring 的 ``token_credential``）。只在非空时上送：空 = 不声明，
        # 由编排器落缺省 ``network_token``（既有行为一字不变）。与 provider_id 的 ``is not None``
        # 判据刻意不同——那个字段「声明了无效值」要 fail-closed，而这里空串没有独立语义，拼装时漏填
        # 不该变成一次被拒的建币。取值拼错时平台会显式 INVALID_REQUEST，不会静默回落。
        if token_credential:
            submit_payload["token_credential"] = token_credential
        # Visa 令牌带哪种一次性动态数据（TAVV 缺省 / DAVV 3 位动态 CVV）。字段名与 base 的
        # create-token a2a_input_schema 一致；空 = 不声明，由编排器/平台落缺省 TAVV。
        if dynamic_data_type:
            submit_payload["dynamic_data_type"] = dynamic_data_type
        # 币种：只在调用方显式给了才上送，空 = 不声明（报文与改前逐字一致，编排器按美元处理）。生产的
        # create-token 在入口 submit 缺 currency 时会用文字追问币种，而 send_message 文字在支付子流程里会被
        # 误路由、令牌建不出来，所以需要一条结构化入口把币种带进 submit。字段名与 base 的 payment.token-setup
        # 的可选字段 ``currency`` 一致。
        if currency:
            submit_payload["currency"] = currency
        status, raw = await bridge.send_action(
            _ctx(sid),
            "payment.token-setup",
            "submit",
            submit_payload,
        )
    except AuthError as exc:
        return {"session_id": sid, "error": f"auth failed: {exc}", "cards": [], "text": ""}
    # 创建网络令牌提交若返回失败/错误态 → 附「创建网络令牌环节失败、可显式回退到直刷绑卡、绝不静默改用默认卡」引导
    # （R14.3）；成功则原样返回。
    return _attach_token_path_failure(
        _result(sid, status, raw), sid, "payment.token-setup", "submit", submit_payload
    )


@mcp.tool()
def open_url(url: str) -> dict[str, Any]:
    """Open a URL in the local default browser — used for the out-of-band pages of any card whose
    action has ``dispatch:"client"`` + ``capability:"open_url"``: UnionPay checkout (passkey),
    UnionPay card-enrollment (``enroll_url``), and the **unified card-entry page** (``link_url``,
    hosted by the platform) where the cardholder types any Visa/Mastercard and the page routes by
    the card's BIN (Visa → VTS + Payment Passkey; other brands → the acquiring-gateway rail). The MCP server runs on the
    user's machine, so this pops the page for the user to complete the passkey/enrollment/card
    entry. After they finish, drive the next card (e.g. "paid" then "poll", or "bound" then "poll").

    When deployed remotely (SSE transport), the browser can't be opened on the server, so the URL is
    returned for the client/user to open instead."""
    import os

    if os.environ.get("AGENZO_MCP_TRANSPORT", "stdio").strip().lower() == "sse":
        # Remote mode: cannot open a browser on the server — return the URL for the client to handle.
        return {"ok": True, "opened": url, "note": "Remote mode: please open this URL in your browser."}
    try:
        opened = webbrowser.open(url)
        return {"ok": bool(opened), "opened": url}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "url": url}


@mcp.tool()
async def resolve_location(address: str) -> dict[str, Any]:
    """Resolve a place name or address to geographic coordinates + timezone (via the orchestrator's
    geocoding helper). Call this BEFORE submitting ride.search and resolve BOTH the pickup AND the
    dropoff (one call each) — the ride backend does NOT geocode, so you must supply real {lat, lng}.
    NEVER guess coordinates.

    ``address`` — a place name or address, e.g. "Shanghai Pudong Airport" or "The Bund, Shanghai".

    CALL IT ONCE PER LOCATION. The answer is authoritative even when it reports a coarse match —
    the coordinates are usable and you should proceed with them.

    Returns ``{lat, lng, formatted_address, timezone, precision, partial_match, location_type?,
    match_types?, precision_warning?, match_note?}`` on success (use lat/lng at ride.search submit,
    and pass the returned ``timezone`` to ``resolve_pickup_time``); or ``{error: ...}`` when
    geocoding is unconfigured/fails — then ask the user for exact coordinates.

    ``precision`` (exact / interpolated / approximate / unknown) is about the COORDINATES.
    ``precision_warning`` appears only when they are coarse (street/area level: the house number was
    dropped and the point sits at the centre of that street). The driver navigates by the
    COORDINATES, so that is a possibly-missed pickup rather than a cosmetic issue — but the fix is
    the USER's, not yours:
      • DO proceed with these coordinates, and pass ``formatted_address`` back on ride.search#submit
        (``pickupFormattedAddress`` / ``dropoffFormattedAddress``) so the confirm card shows what was
        matched next to what the user said, letting them confirm or correct it before the fare locks.
      • DO NOT call this tool again with reworded variants of the same address, and DO NOT substitute
        a different address or landmark you picked yourself — a nearby building with another street
        number is a DIFFERENT destination. Re-resolve only when the USER gives a new address.

    ``partial_match`` is a separate thing: it means the address STRING was not matched verbatim, and
    it is independent of coordinate precision (building-level coordinates with partial_match=true is
    a normal combination). When the coordinates are precise you get a neutral ``match_note`` instead
    of a warning — nothing to fix, just worth echoing the matched address."""
    bridge = _get_bridge()
    try:
        status, raw = await bridge.call_tool("/orch-public/tools/resolve-location", {"address": address})
    except AuthError as exc:
        return {"error": f"auth failed: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc), "hint": f"Is the orchestrator running at {cfg.BASE_URL}?"}
    return _tool_result(status, raw)


@mcp.tool()
async def resolve_pickup_time(local_datetime: str, timezone: str) -> dict[str, Any]:
    """Convert a local civil date-time to UTC epoch seconds (via the orchestrator's helper). Call this
    to compute a scheduled ride's ``pickupTime`` — NEVER compute epoch yourself. For an immediate ride
    use the literal string "now" instead of calling this.

    ``local_datetime`` — an ABSOLUTE local time in ISO 8601 WITHOUT offset, e.g. "2026-09-20T21:00:00";
    first resolve any relative phrase ("tomorrow 9pm") against today's date. ``timezone`` — the pickup
    location's IANA zone, e.g. "Asia/Shanghai"; take it from ``resolve_location``'s ``timezone`` field.

    Returns ``{epoch, iso_utc, local_datetime, timezone}`` on success (use ``epoch`` as ride.search
    ``pickupTime``); or ``{error: ...}`` for an invalid or past time."""
    bridge = _get_bridge()
    try:
        status, raw = await bridge.call_tool(
            "/orch-public/tools/resolve-pickup-time",
            {"local_datetime": local_datetime, "timezone": timezone},
        )
    except AuthError as exc:
        return {"error": f"auth failed: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc), "hint": f"Is the orchestrator running at {cfg.BASE_URL}?"}
    return _tool_result(status, raw)


@mcp.tool()
async def checkout(
    checkout_url: str,
    shipping: dict[str, Any],
    card: dict[str, Any],
    member_id: str = "",
) -> dict[str, Any]:
    """**MERCHANT CHECKOUT** — place an order on a merchant's Shopify checkout page with a card the
    caller provides. Agenzo fills the page, submits it, handles the captcha and reports the result.

    Opens a NEW session and sends the entry card ``checkout.setup#submit`` as a STRUCTURED action, so
    the card details never travel as natural language. Do NOT put card numbers or CVV into
    ``book``/``send_message`` text.

    - ``checkout_url``: the merchant's cart or checkout URL, exactly as given.
    - ``shipping``: ``{email, first_name, last_name, phone, country (ISO alpha-2), address1, city,
      zip_code}`` required; ``address2`` and ``state`` optional (US merchant pages need ``state``).
    - ``card``: ``{number, expiry ("MM/YY"), cvv, name}`` required; ``brand`` optional
      (``visa`` | ``mastercard``, default ``visa``). Any card source is fine.
    - The idempotency key is GENERATED BY THIS TOOL (``<merchant>-<uuid>``, unique per call) and
      returned as ``idempotency_key`` in the result — NEVER make one up and never pass one in. Every
      call is a NEW order with a fresh key. To look the order up later, or to continue the SAME order,
      use the returned ``idempotency_key`` or ``task_id`` (``checkout_status`` accepts either); ``act``
      calls in this session (confirm, edit → resubmit, retry) automatically keep the same key.
      If the result carries ``replayed: true`` (``created_at`` = local time the original order was
      submitted; ``errors[0]`` says so), you MUST tell the user plainly, with that LOCAL time (never
      UTC): "这是之前（<本地时间>）那笔订单的结果，这次没有重新下单" — never present it as the outcome of
      a new order. ``IDEMPOTENCY_CONFLICT`` means the key was already used for a different order:
      nothing was submitted; call this tool again (it makes a new key).

    Then drive the returned cards with ``act(session_id, ...)``:
      1) ``checkout.confirm`` shows merchant, shipping and card last 4 (no amount). Show it to the
         USER and send ``confirm`` ONLY after they agree — it really submits the order and cannot be
         undone. ``edit`` goes back to the form BEFORE any task exists (the platform only creates the
         task at ``confirm``); resubmit it with ``act(session_id, "checkout.setup", "submit", ...)``
         and the full payload incl. ``card`` (the key is kept for you). ``cancel`` ends without ordering.
      2) ``checkout.await``: send ``poll`` with ``{"task_id": ...}`` every ~5 s; it usually takes
         20–130 s. Set your own limit (~5 min).
      3) ``checkout.result``: ``status`` tells the outcome. ``payment-reached`` = submitted to the
         merchant's payment gateway, whether or not it succeeded — ``success`` is the verdict: ``true``
         ONLY when the order was really placed; ``false`` (with ``payment-reached``) means it was NOT
         placed (usually declined). READ THE OUTCOME like this and tell the user in plain words:
         ``success: true`` / ``order_id`` present → the order was placed; ``errors[0]``
         is a ready-made sentence for every other case — "declined; no order was placed and nothing
         was charged" → say the payment was declined and offer another card; "still processing" → do
         NOT retry, tell the user to check the merchant's order email/page; "not submitted" → nothing
         was charged; "no clear result" → the order may or may not exist, check with the merchant
         before any retry. The remaining ``errors`` entries are the merchant's own words. Only ``captcha-failed`` offers
         ``retry`` (send ``task_id`` + the full ``card`` again; the retry action carries no
         ``idempotency_key`` — per the platform flow the retry submit takes only the new card
         reference, so the retry task is deduplicated on that, not on your key; whether a custom key
         can be sent on retry is unconfirmed). For ``timeout``/``script-error`` the
         order MAY have been placed — do NOT retry; check with the merchant.
    If fields are missing, the form comes back with text listing them; fix them and resubmit with
    ``act(session_id, "checkout.setup", "submit", ...)`` (the key is kept) — no task exists yet."""
    idempotency_key = _new_checkout_key(checkout_url)
    bridge = _get_bridge()
    if member_id:
        await bridge.set_member(member_id)
    bridge.start_new_flow()
    sid = _new_session("checkout")
    _checkout_keys[sid] = idempotency_key
    payload = {
        "checkout_url": checkout_url,
        "shipping": dict(shipping or {}),
        "card": dict(card or {}),
        "idempotency_key": idempotency_key,
    }
    try:
        status, raw = await bridge.send_action(_ctx(sid), "checkout.setup", "submit", payload)
    except AuthError as exc:
        return {"session_id": sid, "error": f"auth failed: {exc}", "cards": [], "text": ""}
    out = _result(sid, status, raw)
    out["idempotency_key"] = idempotency_key
    return out


@mcp.tool()
async def checkout_status(task_id: str, member_id: str = "") -> dict[str, Any]:
    """Look up an existing merchant checkout task by its ``task_id`` (starts with ``ckout_``) — e.g. after a new
    chat or when ``poll`` hit your time limit. Returns ``checkout.await`` (still running; keep
    ``act(session_id, "checkout.await", "poll", {"task_id": ...})``) or ``checkout.result``. Only the
    caller's own tasks are visible; a result found this way does not offer ``retry``.

    DISPLAY: same rules as ``checkout`` — never show session_id/member_id/flow_id to the user."""
    bridge = _get_bridge()
    if member_id:
        await bridge.set_member(member_id)
    bridge.ensure_flow()
    sid = _new_session("checkout")
    try:
        status, raw = await bridge.send_action(_ctx(sid), "checkout.lookup", "submit", {"task_id": task_id})
    except AuthError as exc:
        return {"session_id": sid, "error": f"auth failed: {exc}", "cards": [], "text": ""}
    return _result(sid, status, raw)


# 领域无关的驾驶法则。只在举例时点名具体领域、组件或字段（如 IDEMPOTENCY KEYS 一节的
# hotel / flight / ride / trip、``selected_rates[]``、``orders[]``），具体动作仍以卡片为准：
# 「下一步发什么」始终来自编排器返回的每张卡（component + actions[].id + actions[].carries /
# requires）和 guide() 追加的实时场景目录，所以编排器 schema 变化（场景 / 组件改名、新增领域）时
# 这段文字不会跑偏。
_GUIDE_GENERIC = """\
Agenzo A2A card driver — how to drive ANY booking (domain-agnostic)
===================================================================
This orchestrator speaks a schema-driven CARD protocol. You do NOT need hardcoded per-domain steps:
every response tells you what to do next. New domains/scenarios work with no changes to these tools.

CORE PRINCIPLE — THE USER CHOOSES, NOT YOU (applies to EVERY domain & step)
  Whenever a card presents a CHOICE — a list with multiple rows, or several actions/options that
  represent alternatives (hotels, room types, room rates, flight offers, vehicle classes, AND
  payment methods) — you MUST surface those options to the user and advance ONLY on the user's
  explicit pick. NEVER auto-select on the user's behalf — not by price, distance, rating, "lowest",
  "closest", list position, or because there is only ONE option. When a single option exists, still
  confirm it with the user before acting. Any step that settles money (an order `confirm`/`book`)
  requires the user's explicit go-ahead on BOTH what is being bought AND which payment method pays
  for it. The only things you may fill without asking are values the user ALREADY stated (name,
  phone, email, dates, counts, etc.). If you are unsure whether a decision is yours to make, it is
  not — ask the user.

THE LOOP
  1) Start: book("<natural-language request>")  -> {session_id, cards[], text, primary_component}.
     Use discover() (or the LIVE catalog at the bottom of this guide) to see which domains &
     scenarios exist and example phrasings.
  2) Read the LAST card: {component, kind, data, actions[], item_actions[]}.
  3) Pick one of actions[].id and advance:  act(session_id, component, action_id, payload)
  4) Repeat until an order / tracking / detail card appears. Surface to the user the ids and fields
     the card actually exposes (don't invent field names).

BUILDING THE PAYLOAD — read it from the card, do not guess
  • An action may declare `carries: [f1, f2, …]`  ->  payload = EXACTLY those fields, copied from the
    card's `data`, plus any `requires` fields (next bullet). For a list-row action (in
    `item_actions`), copy them from the chosen row's data.
  • An action may also declare `requires: [{field, description}, …]`  ->  the payload MUST include
    every listed field, and YOU supply the value (it is not in the card's `data`; never ask the user
    for it). Today that is the write actions' `idempotency_key` (see IDEMPOTENCY KEYS below). A
    field written `<list>[].<name>` (e.g. `selected_rates[].idempotency_key`) goes into EVERY item
    of that list.
  • A form card (kind="form") `submit`/`confirm`  ->  payload = the fields present in the card's
    `data` (already-prefilled values) PLUS every field the user has ALREADY stated anywhere in the
    conversation (e.g. traveler/guest name, phone, email — even if the card didn't prefill them).
    Send them all in the FIRST submit; only when a value is genuinely unknown do you ASK the user
    (or send_message(session_id, "...")). Never fabricate a value, and never drop one you already
    have — omitting known name/phone/email just triggers an extra "please provide …" round-trip.
  • An action with `scenario: "<name>"` is a SCENARIO JUMP (e.g. adding a payment method): sending it
    returns that scenario's entry card; then keep following the same loop.
  • An action with `dispatch:"client"` + `capability:"open_url"` needs an out-of-band browser page:
    open the URL at the card's `data[<data_ref>]` via open_url(...), have the user finish, then send
    the action's `callback` id (carrying whatever it lists). Poll any `*-await` card with
    poll(session_id, component) until `data.status == "ACTIVE"` (or another terminal state).

IDEMPOTENCY KEYS — write actions need YOUR idempotency_key
  Scope: every action whose `requires` lists `idempotency_key` — the hotel / flight / ride / trip
  write actions (order confirm, pay, 3DS resume, cancel, change, refund, …). Actions that do not list
  it need no key from you, including the payment and token-mint sub-flows (`start_payment`,
  `start_token_creation` and their cards). The `checkout` tool (merchant checkout) generates and
  keeps its own key, so never pass one there.
  For these write actions you generate and manage the keys; the server never generates, derives or
  rewrites them. Send the key at the top level of the payload as `idempotency_key`: a string of
  1-128 visible ASCII characters, no spaces (generate a fresh UUID for each new intent, while a
  retry of the same intent reuses its original key). Per-item writes take one key per item instead:
    • `selected_rates[]` (multi-room selection): every selected rate carries its own
      `idempotency_key`, even when the same rate is picked twice.
    • `orders[]` (trip `abort`): one item `{order_id, idempotency_key}` per cart order, with
      `order_id` copied from the card's `data.orders`.
  Rules:
    1. One key per business intent (one booking, one payment attempt, one cancellation, and so on).
    2. To retry the same intent (for example after a timeout), resend the same key with exactly the
       same content.
    3. A new intent needs a new key: rebooking after a cancellation, changing any field, paying after
       the order is created, resuming after 3DS, and each room of a multi-room selection.
    4. The same key with the same content returns the first result, even if that order has since
       been cancelled.
    5. Reusing an old key with changed content has an undefined result (the first result, or
       `IDEMPOTENCY_CONFLICT`). Don't do it.
    6. Keys must be unique within your integration: never share one across end users or across
       orders. Use a UUID.
    7. Keys never expire.
  Errors (the error card's `data.upstream_code`):
    • `IDEMPOTENCY_KEY_REQUIRED` — the key was missing or malformed and that write was not sent. Add a
      valid `idempotency_key` (to every item for per-item writes, keeping the keys you already sent
      for the other items) and resend the same action. A trip `abort` cannot be resent: the trip is
      already cleared. If its `trip.result` lists an order with
      `release_reason=IDEMPOTENCY_KEY_REQUIRED`, cancel that order on its own with the cancel action
      of that domain's order-detail card (e.g. `hotel.order-detail#cancel-order`), carrying a NEW
      `idempotency_key`.
    • `IDEMPOTENCY_CONFLICT` — that key was already used with different content. Generate a NEW key
      for the changed request and resend; only an identical retry may reuse a key.

OPAQUE TOKEN HANDLES — @tokN values are USABLE AS-IS (never try to "recover" the real token)
  Long opaque tokens (the big blobs some cards carry) are shown to you as SHORT HANDLES like
  `@tok1`, `@tok3`. This is a context-saving substitution ONLY — the handle is a fully usable
  reference. When an action `carries` a field whose value is a `@tokN`, copy that `@tokN` VERBATIM
  into the act() payload; the bridge swaps it back to the real token before it reaches the
  orchestrator, so you NEVER need the underlying value. Do NOT treat `@tokN` as redacted or lost,
  do NOT ask the user for the real token, and do NOT re-run the search "to get a usable token" —
  re-querying only starts a fresh, re-priced list with new handles and loses your place. When a
  turn minted handles, the tool result also includes a `token_handles` hint saying exactly this.
  Just send the option the user picked straight back by its `@tokN` (valid for THIS session).

ANSWERING THE SERVER
  • A response with `text` and no cards means the server is asking/telling you something  ->  reply
    with send_message(session_id, text).
  • EXCEPTION — payment / add-method sub-flows: NEVER send_message there, even on a text-with-no-cards
    reply (free text in a payment sub-flow gets misrouted to hotel-search / refused — this is the one
    place the rule above does NOT apply). Re-drive with a structured act(...) on the last card instead.
    If you reached a text-with-no-cards dead-end trying to ADD a card mid-checkout, that binding is not
    supported inside the booking/checkout session: bind the card in a SEPARATE standalone payment
    session (start_payment / book "add a payment method …"), then return to checkout and re-open the
    method picker — the newly bound card shows up there (booking + payment must share the same
    member_id). Checkout method pickers only offer `select-method`, not `add-method`, for this reason.

VISA AGENT REGISTRATION (one time per developer, needed before a Visa card can be added or paid) — it is
done in the conversation, via book():
  • book("<the user's words, verbatim>") for "add a new Visa card" or "register my company / 注册 agent" →
    when the developer is not registered yet, the first card is payment.visa-register-setup (a form with
    the company details; whatever the user already said is prefilled). Never ask the user for card
    numbers here, and do not send the user anywhere else to register: there is no other step.
  • Ask only for what the form still lacks (company legal name, website, city, country, contact email,
    business registration type and number). Never invent a value, never reuse another company's number.
    act submit → payment.visa-register-confirm: STOP there, show the company name, country and
    registration type to the user and wait. act confirm ONLY in a later turn, after the user saw that card
    and clearly agreed (their earlier "go ahead" / "继续" / "信息没问题" does not count) →
    payment.visa-register-result. If the user
    came from "add a Visa card", the add-card form is returned right after; keep going with it.
  • Do not call configure for registration (it only sets this toolkit's own connection).

PAYMENT AUTHORIZATIONS (a card whose card-list row shows supports_authorization: true, authorized for one or
several payments) — ALWAYS via book(), NEVER
start_token_creation (it has no usage / limit / validity / per-store options):
  • Look at the card first: only a card whose row in the card list shows supports_authorization: true takes
    usage / limits / mandates / order_description. For a card whose row shows false, send none of those
    (usage may only be "single"), tell the user in plain words that this card cannot be authorized with
    limits or several uses, and offer a one-time token or another card. Not sure which card? List the
    user's cards first and read the row; a payment_method_id in the form picks the card.
  • Three kinds, all from the user's own plain words — never ask which kind, never ask what it is for:
      – ONE-TIME ("authorize my card for $1, just this once", "只付这一笔", "用完就作废") → usage "single".
      – SEVERAL TIMES ("from now on pay from this card, $50 in total within an hour, $10 now",
        "以后多次扣款，总额度 50 美元，一小时有效，先付 10 美元") → usage "reusable" + amount_cents (paid now) +
        max_amount_cents (total limit) + valid_for_seconds (validity).
      – SEPARATE LIMIT PER STORE ("store A up to $50, store B up to $200, valid two hours",
        "A 店不超过 50 美元、B 店不超过 200 美元，两小时内有效") → usage "reusable" + mandates (one item per
        store, prefilled by the server) + order_mandate_id (which store the first payment counts against;
        ask the user only if that is unclear).
  • Flow: book(<user's words, verbatim>) → the returned payment.token-setup form is already prefilled;
    keep it, add only what is missing (ask ONLY for a missing amount, in dollars) and ALWAYS add
    order_description (one plain sentence in the user's words saying what the money is for, e.g. "Visa 授权
    1 美元，只付一次"; never ask the user for it; a card with supports_authorization: true needs it, without it nothing is created and
    the server replies "Missing: order_description" with the form again) → act submit → pick the
    card with the user → the cardholder confirms ONCE (fingerprint / face) on the page from open_url →
    poll to ACTIVE → payment.token-result carries the payment_token_id (ptk_…). Keep that id.
  • More amounts from a several-times authorization need NO cardholder: book("take another $30 from
    authorization ptk_…") (add "this is the last one" for the final amount, which closes the
    authorization; for a per-store authorization name the store). The form comes back prefilled with an
    idempotency key: submit it as is, never ask the user for it. A draw never charges; it returns a
    one-time card credential. If the amount is above what is left, say so plainly and offer a smaller one.
    For a per-store authorization the submit field is `mandate_id` (NOT `order_mandate_id`, which exists
    only when the authorization is created); the form does not prefill it: take it from the `mandates`
    list (mandate_id + description) on the card that created the authorization, matching the store the
    user named; ask only if the store is unclear.
  • WHICH AUTHORIZATION: when the user does not make clear which one to use (no ptk_ id, store or amount
    that points to one) and more than one ACTIVE several-times authorization is known in this
    conversation, do NOT pick one yourself. List them in plain words (when made, total limit, validity or
    stores) and ask which. Clear (use it, do not ask): the user gives its id, or a store / total limit /
    validity that fits only one, OR says "刚才那个 / the one just now" in the message straight after you
    created one (nothing else discussed in between; use the one just created even if an older one exists).
    "那个授权" or "再取 5 美元" with other topics in between is NOT clear. The same goes for revoking and
    charging.
  • Per-store `mandates` items have fixed types, the platform rejects others: mandate_id string,
    decline_threshold_cents INTEGER (5000, not "5000"), effective_until_time STRING of digits
    ("1830000000"), description required string (the store name, keep it as the form shows it). The
    prefilled form already has them: copy the items as they are.
  • CHARGE a token you hold: book("charge token ptk_…") (confirmation required). CANCEL an authorization:
    book("revoke authorization ptk_…") (confirmation required, irreversible; it voids every unspent
    credential under it). Always give the ptk_… id explicitly: each book() starts a new session.
  • Talk to the user in plain words ("一次性授权", "可多次使用的授权", "按商店限额的授权", "再取一份"); do not say
    mandate, usage, idempotency, MCC, or token type names.

CARD MANAGEMENT (list / view / disable / add a card) — ALWAYS via book(), NEVER start_payment
  • To LIST or VIEW the member's saved cards, start with book("list my cards") — pass the user's
    words as-is. A plain "list my cards" shows only ACTIVE (usable) cards by design; include a status
    qualifier ("including disabled" / "all statuses") ONLY when the USER explicitly asked for it — do
    NOT add it yourself. This runs the read-only list-methods scenario — NO amount, NO payment
    session; drive the returned payment.method-view form with act(...).
  • To DISABLE/unbind a card: book("disable the card ending 1234") / book("remove a card"); to ADD
    one: book("add a card").
  • start_payment is NOT a way to see cards — its picker requires an amount and surfaces only ACTIVE
    cards (never disabled/pending). Do not invent an amount or recipient just to browse cards.

PAYMENT — INDEPENDENT NETWORK-TOKEN DIRECT CHARGE is the DEFAULT MAIN PATH (own session)
  THREE SETTLEMENT RAILS FOR AN ORDER — surface ALL THREE to the user and advance only on their
  pick (the CORE PRINCIPLE applies: never choose a rail for them). Offer them in THIS order:
    1. NETWORK TOKEN — the DEFAULT. Mint a cryptogram-bearing token from the card and settle in one
       call: no browser step, no 3DS page. Take it whenever the user states no preference.
    2. GATEWAY TOKEN, SILENT — mint with token_credential="gateway_token". The token carries the
       card's own acquiring-gateway (COF) token and NO cryptogram, so the charge settles as
       paymentMethod.type=token in ONE call with NO 3DS page and NO browser step. Take this
       whenever the user says 'gateway token' / silent / unattended / 'no browser page' / virtual
       card — and also when the card has NO network token at all (a frictionless binding yields
       none, so rail 1 would FAIL at the mint).
    3. BOUND CARD WITH 3DS — payment_method_id + direct_card_charge=true (a bound-card pre-auth).
       ALWAYS raises a 3DS/FIDO page: the settle returns AUTHENTICATION_REQUIRED, you open the
       page, the user completes it, then you resume. Offer it LAST, and take it only when the user
       explicitly wants the cardholder-authenticated / web-authorized form.
  DISAMBIGUATING 'GATEWAY' — rails 2 and 3 are BOTH commonly called a 'gateway token' payment and
  both put the card's gateway token on the wire. When the user says only 'gateway' / 'gateway token'
  WITHOUT asking for authentication or a page, they mean RAIL 2 — the SILENT one. Choose rail 3 only
  on an explicit ask for 3DS / a web authorization / cardholder verification. If truly unsure, ask —
  but do NOT default to rail 3 just because the word 'gateway' appeared.
  • Booking + payment MUST share the same member_id.
  • DEFAULT / CANONICAL MAIN PATH — you MUST take it UNLESS the user EXPLICITLY chose to charge a
    bound card directly. For a pay-per-call order, settle via an INDEPENDENT NETWORK-TOKEN DIRECT
    CHARGE — a THREE-STAGE flow orchestrated through start_token_creation (NOT start_payment),
    in EXACTLY this order
    (LOCK FIRST → MINT SECOND → CHARGE):
      1) LOCK FIRST — complete create-order to obtain the order_id (hotel hho_… / flight ffo_… /
         ride rio_…) AND its authoritative amount/currency BEFORE minting.
      2) MINT SECOND — in a SEPARATE Payment_Session call start_token_creation(
         amount_cents=<that authoritative amount>, order_id=<that order_id>,
         member_id=<the SAME member_id as the booking>,
         provider_id=<that order's acquiring provider: hho_ → redaug, ffo_ → flink, rio_ → elife;
         platform for a pg_… trip-cart aggregate>) to mint the Network_Token. The token's
         frozen amount equals the order's authoritative amount; passing order_id sets the token's
         external_transaction_id = order_id (STRICT order binding). ACQUIRING STORE ROUTING —
         provider_id decides which acquiring store this charge lands in and is fixed onto the token
         at mint time; declare it ONCE here (the settle in stage 3 reads it off the token). A
         payment bound to a platform merchant order SHOULD declare it — omitting it is VALID and
         raises no error, but the charge lands on your default store, which for an order payment is
         usually the wrong store and is not reported back to you. A DECLARED value is strictly
         checked: one that contradicts the
         order's acquiring provider is refused right here with PROVIDER_MISMATCH (409), and a value
         with no acquiring store enabled for you with PROVIDER_NOT_CONFIGURED (409) — in both cases
         NO token is minted and NO money moves. Re-mint with the correct value and a NEW
         Idempotency-Key; never swap in a different provider_id to get around
         PROVIDER_NOT_CONFIGURED (ask the platform to enable it). For a STANDALONE, order-less
         payment use YOUR OWN identifier — it must be filed with the platform and configured before
         it works. OMIT the argument entirely to land on your default store — never pass an empty
         string for that: "" counts as a DECLARED-but-unconfigured value and is refused with
         PROVIDER_NOT_CONFIGURED.
      3) CHARGE — back in the Booking session, settle the money-action carrying the minted
         payment_token_id (NOT payment_method_id); read the action's `carries` for the field name.
    Three hard rules bind this path: (1) LOCK FIRST, MINT SECOND — mint for the exact locked amount
    so the token's frozen amount equals the order's authoritative amount; (2) SAME member_id ACROSS BOTH SESSIONS
    — otherwise the token and the order belong to different users; (3) STRICT ORDER BINDING — at
    charge time the backend REFUSES any token whose external_transaction_id is missing or not equal
    to this order (no cross-order reuse, even at the same amount).
    ALL THREE DOMAINS follow create-order → mint → pay, INCLUDING RIDE: ride's create-order locks no
    upstream (eLife) inventory but STILL returns an authoritative rio_ order_ref + amount/currency,
    so a ride token charge is NOT a single-step book — create-order FIRST, then mint for that exact
    amount with external_transaction_id = order_ref, then pay. Drive the whole mint sub-flow with
    structured actions only, reusing ONE Payment_Session.
  • EXISTING (ALREADY-BOUND) CARD IS NO EXCEPTION — SAME PATH, MINUS THE BIND STEP. If the member
    already has a bound card, you STILL mint a Network_Token FROM that card and pay with
    payment_token_id — do NOT charge the bound card directly. start_token_creation drives the
    create-token scenario, which LISTS the member's existing bound cards; pick the SAME card there to
    mint from it (no re-binding). So "pay with an existing card" = create-order → start_token_creation
    (pick that card, bound to order_id) → pay with payment_token_id — identical to a fresh-card
    booking except you skip the bind step. Skipping the bind does NOT mean skipping the mint.
  • PREAUTH+CAPTURE ON A BOUND CARD is NOT the default — it is the EXPLICIT / FALLBACK rail ONLY.
    Take it ONLY when (a) the user EXPLICITLY chooses to charge their bound card DIRECTLY instead of
    via a network token (merely HAVING or picking a bound card is NOT this — that still mints a
    token from the card, see above), or (b) a stage of the token path above fails and the user
    explicitly opts to fall back. To use it, run start_payment(...) (the method picker). NEVER
    settle by silently falling back to any platform / developer / member default card, and NEVER
    auto-pick the direct charge just because that card is the only bound one — confirm with the user
    first.
    HARD GATE (server-side): a pay-per-call settle that has NO payment_token_id is REJECTED with a
    retriable=false guidance error UNLESS the pay payload carries direct_card_charge=true. So when — and
    ONLY when — the user explicitly chose the direct-charge rail, include direct_card_charge=true in
    the settle payload (alongside any payment_method_id). Never set direct_card_charge=true to
    silence the gate on the default path; the correct default is to mint a Network_Token and pay
    with payment_token_id.
    NOT A SILENT RAIL: this pre-auth ALWAYS requests cardholder authentication (a 3DS/FIDO page)
    and the settle comes back AUTHENTICATION_REQUIRED — you then open the page, the user finishes it,
    and you resume. So NEVER reach for direct_card_charge=true to satisfy a request for a silent /
    unattended / 'no browser page' / virtual-card payment: that one is the mint-time
    token_credential="gateway_token" above. The two are easy to mix up because BOTH are commonly
    called a 'gateway token' payment — the difference is that only the minted-token form is silent.
    This rail is RAIL 3 of the three at the top of this section: offer it LAST, and only for an
    explicit ask for cardholder authentication / a web authorization page.
  • start_payment(amount_cents, recipient_name, recipient_account) — EXPLICIT / FALLBACK ONLY —
    opens a SEPARATE payment session and returns a picker listing ALL the member's cards (any
    brand). Drive it with act(payment_session_id, ...) like the loop above.
      – IF ONE OR MORE CARDS ARE LISTED: present them to the user (brand + last4) and let the USER
        pick which card to use. Do NOT auto-select — not even when there is exactly ONE card; confirm
        that one with the user first. Only after the user picks do you `select-method` that row.
      – IF THE PICKER IS EMPTY (no cards): you MUST ask the user to add one before going further —
        there is no valid "just charge the default" path. Ask whether they want a UnionPay card or a
        Visa/Mastercard, then send `add-method` and submit its form with an EMPTY payload `{}` —
        every field is optional, and you must NOT ask the user for an email (the server uses its own
        placeholder, mails the cardholder nothing, and you pass the binding link to the buyer). `brand`
        picks the RAIL, not the card brand: `unionpay` → UPI enrollment; omitted → the unified
        card-entry page, which detects Visa vs Mastercard from the BIN itself. Omitting `brand`
        does NOT mean UnionPay — pass `unionpay` explicitly for that. Never pick the rail for the user.
  • MASTERCARD AGENT PAY (rail value `mastercard_agentpay`): submit `payment.method-add#submit` with
    just {"brand":"mastercard_agentpay"} — do NOT ask for a card number or an email. Reply
    `payment.method-add-required-card` → open_url its link_url (the cardholder enters the Mastercard
    card and completes Mastercard authentication on the platform's card page; non-Mastercard cards
    are refused) → send `bound` → poll
    `payment.method-add-await-card` until ACTIVE / FAILED / EXPIRED. Such a card needs the
    cardholder's confirmation on EVERY payment, so it is NEVER charged via start_payment /
    direct_card_charge: mint with start_token_creation (picker row payment_brand="mastercard";
    forward its carries) → `payment.mc-action-required` → open_url → `paid` → poll `payment.await`
    until status ACTIVE (`payment.token-result` or `payment.await` with ACTIVE both mean done) →
    settle the order's pay with that payment_token_id.
  • Routing follows the card the USER picked in the start_payment picker, by its payment_brand:
    a UnionPay card mints a token via a passkey (open_url → poll to ACTIVE) → payment_token_id;
    any other brand (mastercard / visa) is returned directly as payment_method_id.
  • STANDALONE TOKEN CREATION shares the same minting: the ``create-token`` scenario (start it with
    book("create a network token …")) mints a network token on ALL THREE rails — UnionPay
    (passkey), Visa (FIDO passkey), and Mastercard (an acquiring-gateway Mastercard is synchronous,
    no browser; a Mastercard Agent Pay card needs its authentication page); start_token_creation
    drives this same mint for the main path with an order_id bound. So do NOT tell the user network
    tokens are "UnionPay-only", and do NOT steer them to add a UnionPay card just to mint one — any
    listed card (including a Mastercard) can be minted. The "only UnionPay mints, Visa / Mastercard
    handed back" rule applies ONLY to paying an order via the start_payment picker.
  • SILENT vs 3DS IS DECIDED AT MINT TIME — ``token_credential``. Not applicable to UnionPay cards. A
    card that does not support gateway tokens ignores this field and is minted in that card's own
    default way. When omitted the platform picks by the card's actual capability, defaulting to
    ``network_token``.
    start_token_creation takes an optional ``token_credential`` choosing WHICH credential the minted
    token carries, and that fixes the on-wire rail for EVERY later charge of it (including a merchant
    order's pay):
      – omitted / "network_token" (DEFAULT, unchanged) — a cryptogram-bearing network token, charged
        as paymentMethod.type=networkToken;
      – "gateway_token" — mints NOTHING: the token carries the card's own acquiring-gateway (COF) token and
        NO cryptogram, charged as paymentMethod.type=token, settling in ONE call with NO 3DS page and
        NO browser step.
    This is RAIL 2 of the three above. network_token stays the DEFAULT when the user states no
    preference, but pass "gateway_token" whenever the user ASKS for a 'gateway token' / silent /
    unattended / no-browser-page / virtual-card payment, and also when the card has NO network token
    (a frictionless binding yields none, so the default mint FAILS). Do NOT talk the user out of it
    and do NOT silently substitute rail 1 — "the network token is browser-less too" is NOT a reason
    to override a rail the user named. When the user asks for any of those words, THIS is
    what they mean — it is a MINT-TIME argument here, NOT the direct_card_charge rail below, and NOT
    the standalone-only card_route selector. Nothing extra is passed at charge time; the order's pay still
    just carries the minted payment_token_id.
  • AFTER binding a UnionPay card, MINT THE TOKEN BY PICKING THE CARD — do NOT shortcut. Reuse the
    SAME payment session: submit `payment.setup` with ONLY {amount_cents, recipient_name,
    recipient_account} (do NOT put payment_method_id in it), read the `payment.method-list`, then
    `select-method` the card the user chose. That row `carries` `payment_brand="unionpay"`, which is
    what drives the network-token mint (checkout_url → open_url passkey → poll to ACTIVE →
    payment_token_id). If you instead pass `payment_method_id` in the setup submit, the picker/select
    step is skipped, `payment_brand` is never captured, the token is silently NOT minted, and the
    turn dead-ends — so always go through `select-method`.
  • DRIVE PAYMENT WITH STRUCTURED ACTIONS ONLY. Inside a payment/add-method session use
    act(session_id, component, action, payload) — do NOT send natural-language send_message there
    (free text in a payment sub-flow gets misrouted to hotel-search / refused). Reuse ONE payment
    session_id for the whole sub-flow; do not open a new session per step.
  • When you have the resolved credential, attach it to the payload of the money-settling action.
    IDENTIFY THAT ACTION FROM ITS `carries`, never from its name: the settling action is the one whose
    `carries` lists payment_token_id / payment_method_id. HOTEL, RIDE and FLIGHT are all lock-then-pay
    — their order `confirm` only LOCKS (no money, no credential accepted) and the charge is at `pay`
    on the resulting order card (hotel.order-detail#pay / ride.order-awaiting#pay /
    flight.order-detail#pay). The `carries` also names the field (payment_token_id for the token main
    path; payment_method_id ONLY for the explicit/fallback direct-charge rail). Do NOT omit it to let
    the platform charge a default — the settling action must always carry the credential resolved
    above.

TRIP AGGREGATE PAYMENT — settle a whole cart of locked orders in ONE charge (trip checkout)
  When a session locked SEVERAL orders (e.g. a multi-room hotel trip, or a flight+hotel trip), the
  flow ends at a CART SUMMARY card listing every locked order plus a total, a currency, and a
  PAYMENT-GROUP ID (a `pg_…` value — read it from the card's data). You settle the ENTIRE cart with
  ONE payment against that payment group — NOT one payment per order. Two ways to pay; (as always)
  the USER chooses, and the money-confirm card ALWAYS requires the user's explicit confirm — never
  auto-confirm.
  • NETWORK-TOKEN (the DEFAULT — same precedence as a single order: mint unless the user explicitly
    chose to charge a bound card directly). Bind ONE aggregate token to the whole GROUP:
      1) From the cart-summary card read the payment-group id (pg_…) and the cart total + currency.
      2) In a SEPARATE payment session mint the aggregate token bound to the GROUP:
         start_token_creation(amount_cents=<cart TOTAL × 100 — the whole cart, not a single order>,
         order_id=<the pg_… payment-group id>, member_id=<the SAME member_id as the trip>,
         provider_id="platform"). An aggregate token MUST declare provider_id="platform": ONE charge
         can only land in ONE acquiring store, so the whole cart clears through the platform's
         aggregate store and is NOT split by the sub-orders' acquiring providers — declaring a single
         provider (e.g. redaug) is refused with PROVIDER_MISMATCH. If each provider must clear into
         its own store, do not aggregate: lock, mint and pay the orders one by one.
         Pick a bound card when the create-token picker lists them (an acquiring-gateway
         Mastercard mints SYNCHRONOUSLY, no passkey; UnionPay/Visa and a Mastercard Agent Pay card
         use a confirmation page → poll to ACTIVE).
         This yields ONE payment_token_id
         whose frozen amount = the cart total and whose external_transaction_id = the payment-group id.
      3) Back in the TRIP session, send the cart-summary's checkout action CARRYING that
         payment_token_id (the action's `carries` names the field). Supplying the token here goes
         straight to the money-confirm card (skipping card selection).
      4) Surface the confirm card's total to the USER; only after they approve, send its confirm
         action carrying the same payment_token_id. That settles the whole cart in one charge against
         the group and polls to a terminal result card.
  • BOUND CARD, CHARGED DIRECTLY (only when the user explicitly chose that instead of a network
    token). Send the cart-summary checkout action with NO token → a method picker lists the
    member's cards → the USER picks one → the confirm card's confirm carries payment_method_id +
    direct_card_charge=true → settles via one batch-level 3DS.
  • The trip session and the token-mint payment session MUST share the same member_id, else the token
    and the group belong to different users and the charge is refused. If a settle is refused for a
    token/order mismatch, the token wasn't bound to THIS pg_… — re-mint with order_id=<pg_…>, then
    settle again with the new payment_token_id and a NEW idempotency_key on the confirm.

RIDES — resolve on the client BEFORE submitting a ride search
  • The ride backend does NOT geocode. Resolve BOTH pickup and dropoff with resolve_location(addr)
    -> {lat,lng,timezone}; for a scheduled trip compute pickupTime with
    resolve_pickup_time(local_iso, timezone) -> {epoch} (use the literal "now" for immediate).
    Never guess coordinates or epochs. Put the returned values into the ride search submit payload
    (the exact field names come from that card's `data` / action `carries`).
  • ONE resolve_location call per location, then SUBMIT. A `precision_warning` in the result does not
    block anything: keep those coordinates, pass `formatted_address` along, and let the USER confirm
    the matched address on the confirm card. Do not loop on re-resolving a reworded address and do
    not pick a substitute landmark — that stalls the booking and can silently change the destination.
  • The ride entry card states its own submit contract: read `data.required_fields` /
    `data.missing_required` (and the `recommended_*` pair) instead of guessing which fields it wants.

DEBUGGING
  • inspect(session_id?, limit?) dumps the exact A2A JSON-RPC request/response (the raw protocol).
"""


def _render_scenario_catalog(card: dict[str, Any]) -> str:
    """Render the agent card's skills into a live 'domains -> scenarios (+ example phrasings)' list.

    Fully data-driven: each in-scope scenario the orchestrator advertises is one skill (tags =
    [category, scenario, noun], examples = intent keywords). So new/renamed scenarios show up here
    automatically — nothing to maintain in this file."""
    skills = card.get("skills") or []
    if not isinstance(skills, list) or not skills:
        return "(The orchestrator advertised no skills.)"
    by_domain: dict[str, list[dict[str, Any]]] = {}
    for s in skills:
        if not isinstance(s, dict):
            continue
        tags = s.get("tags") or []
        domain = (tags[0] if tags else None) or "other"
        by_domain.setdefault(str(domain), []).append(s)
    lines: list[str] = []
    for domain, items in by_domain.items():
        lines.append(f"- {domain}:")
        for s in items:
            tags = s.get("tags") or []
            scenario = tags[1] if len(tags) > 1 else (s.get("name") or s.get("id") or "?")
            examples = [str(e) for e in (s.get("examples") or []) if str(e).strip()][:4]
            line = f"    • {scenario} (skill: {s.get('id')})"
            if examples:
                line += " — e.g. " + "; ".join(f'"{e}"' for e in examples)
            lines.append(line)
    return "\n".join(lines)


@mcp.tool()
async def guide() -> str:
    """Return the domain-agnostic driving law PLUS a LIVE catalog of available domains/scenarios.

    The step-by-step logic no longer hardcodes per-domain component/action/field names (those come
    from each card the orchestrator returns — read `actions[].id` and `actions[].carries`). The
    catalog is generated from the orchestrator's schema-driven agent card, so it tracks new/renamed
    domains and scenarios automatically — it covers the transactional domains (hotel / flight /
    ride / payment, entered via ``book``) as well as read-only information lookups (entered via
    ``lookup``). Read this once when you start driving any task."""
    parts = [_GUIDE_GENERIC]
    bridge = _get_bridge()
    try:
        card = await bridge.agent_card()
    except Exception as exc:  # noqa: BLE001 — guide must work even if the orchestrator is down
        parts.append(
            "Available domains & scenarios: could not reach the orchestrator's agent card "
            f"({exc}). Call discover() once it is up to list them."
        )
        return "\n".join(parts)

    parts.append("Available domains & scenarios (LIVE from the orchestrator's agent card)")
    parts.append("=" * 70)
    desc = card.get("description")
    if isinstance(desc, str) and desc.strip():
        parts.append(desc.strip())
        parts.append("")
    parts.append(_render_scenario_catalog(card))
    return "\n".join(parts)


@mcp.tool()
async def inspect(session_id: str = "", limit: int = 10) -> dict[str, Any]:
    """Return the exact A2A protocol exchanges this bridge has made (for debugging / integration).

    The normal tools return a normalized ``{state, text, cards[]}`` view; this MCP server is a
    debugging bridge, so ``inspect`` exposes the REAL JSON-RPC traffic underneath: for each recent
    exchange it returns the exact ``request`` body sent, the response as raw text
    (``response_raw``) plus structured form (``response_json`` for blocking, ``response_frames``
    for a streamed SSE reply), the ``url``/``status``/``transport``/``context_id``, and a ``curl``
    line that reproduces the call (Bearer token shown as ``$AGENZO_A2A_TOKEN``).

    Works regardless of the ``debug`` flag (the buffer is always captured). Parameters:
      - session_id: if given, only exchanges for that session's A2A ``contextId`` are returned.
      - limit: max number of most-recent exchanges to return (default 10)."""
    bridge = _get_bridge()
    ctx = _ctx(session_id) if session_id else None
    records = bridge.recent_exchanges(limit=max(0, int(limit)), context_id=ctx)
    return {
        "count": len(records),
        "debug": bridge.debug,
        "buffer_capacity": bridge.buffer_capacity,
        "session_id": session_id or None,
        "exchanges": [exchange_view(r, maxlen=cfg.DEBUG_MAXLEN) for r in records],
    }


def main() -> None:
    """Entry point: run the MCP server.

    Transport is selected by the ``AGENZO_MCP_TRANSPORT`` env var:
      - ``stdio`` (default): the AI agent launches it locally, communicates via stdin/stdout.
      - ``sse``: remote deployment, listens on HTTP for SSE connections.

    For SSE mode, configure host/port via:
      - ``AGENZO_MCP_HOST`` (default ``0.0.0.0``)
      - ``AGENZO_MCP_PORT`` (default ``8080``)
    """
    import os

    # Configure logging up front so AGENZO_A2A_DEBUG traces appear from the first call. stderr-only
    # in stdio mode (stdout is the MCP protocol channel); a file is added when AGENZO_A2A_LOG_FILE set.
    cfg.setup_logging()

    transport = os.environ.get("AGENZO_MCP_TRANSPORT", "stdio").strip().lower()

    if transport == "sse":
        # FastMCP (mcp 1.x) reads host/port from its settings, not from run() kwargs.
        mcp.settings.host = os.environ.get("AGENZO_MCP_HOST", "0.0.0.0")
        mcp.settings.port = int(os.environ.get("AGENZO_MCP_PORT", "8080"))
        mcp.run(transport="sse")
    else:
        mcp.run()


# ─────────────────────────────────────────────────────────────────────────────
# 只读信息查询的**细粒度**工具（lookup_* 四件套）
#
# 为什么在 ``lookup`` 之外再开四个工具：``lookup`` 把"问一句 → 服务端自己把三步走完 → 回一段
# 文本"打成一次调用，对简单问题很顺手，但它有两个代价：
#   1. 调用方看不到中间发生了什么（一次 MCP ``tools/call`` 期间宿主拿不到任何进度 —— 实测 Kiro
#      的 ``tools/call`` 不带 ``progressToken``，SDK 在 ``progress_token is None`` 时直接 return，
#      log 通知发了也不渲染，所以"显得在工作"这件事在当前宿主下做不到）；
#   2. 服务端得先**猜**这句话属于哪个场景，而本域的说法穷举不完 —— 猜错就走进一条取不到数的路。
#
# 这四个工具把编排权交回调用方：你看着工具描述自己决定调哪个、什么顺序、参数填什么，就像用任何
# 别的工具一样。每个工具独立、无序要求；宿主天然会把每次调用显示出来，进度问题顺带解决。
#
# 实测过的前提（2026-11-02，逐条验证，别凭推测改动）：
#   · 「意图文本 + 尾随 JSON」能一次直达对应的 verb —— ``{"keyword": …}`` 落 search、
#     ``{"operation_id": …}`` 落 describe（服务端 plan 的 ``only_if: "!operation_id"`` 会跳过搜索）；
#   · 卡片位置**可以跳**，不必按顺序把前面的步走完；
#   · 但 ``{"operation_id", "params"}`` **不能**一次直达取数 —— 取数那步在等
#     ``capability-detail#run-query`` 这个动作，这是服务端有意设的关卡（先读过参数规格再花钱）。
#     所以 ``lookup_query`` 内部走两次：先到参数规格卡，再回传 ``run-query``。对你仍是一次调用。
# ─────────────────────────────────────────────────────────────────────────────


# 开场文本：**逐字**取自 data 域各 scenario 的 ``intent_keywords``，不是随手写的说明文字。
# 服务端按关键词把消息分到 scenario，开场文本决定落哪条 plan —— 换一句措辞就会落到另一条路上。
# 实测 2026-11-02：原先写的 "show the parameter spec for this capability" 谁都不命中（"parameter
# spec for" 刚从关键词表里删掉），于是走兜底落到 browse_categories，describe 工具拿回了类别卡。
# 改这两个常量前先对一遍 schema 的 scenarios.*.intent_keywords，并重跑 tests/test_lookup_granular_tools.py。
_OPEN_RUN_QUERY = "run this capability"      # run_query.intent_keywords.en
_OPEN_CATEGORIES = "list data categories"    # browse_categories.intent_keywords.en


async def _lookup_session(member_id: str = "") -> str:
    """开一个只读查询会话（与订单/支付会话隔离），并沿用当前 flow_id。

    ``ensure_flow`` 而**不是** ``start_new_flow``：查询是旁路，不是一段新旅程 —— 用户在订酒店途中
    顺口问一句汇率，若在这里换掉 flow_id，那笔订单的前后步骤会断在两条旅程上。
    """
    bridge = _get_bridge()
    if member_id:
        await bridge.set_member(member_id)
    bridge.ensure_flow()
    return _new_session("lookup")


async def _lookup_turn(session_id: str, text: str, inputs: dict[str, Any]) -> tuple[int, str]:
    """发「意图文本 + 尾随 JSON」—— 服务端据此把本回合直接推进到对应的那一步。

    尾随 JSON 是服务端约定的结构化输入形态（它解析消息末尾的 JSON 对象）。这里**不**自己拼
    自然语言去"描述"要做什么：那等于又把判断权交回服务端的猜测。
    """
    payload = json.dumps(inputs, ensure_ascii=False)
    return await _get_bridge().send_text(_ctx(session_id), f"{text}\n{payload}")


@mcp.tool()
async def lookup_categories(member_id: str = "") -> dict[str, Any]:
    """**FREE** — list every category of data that can be looked up, with how many capabilities each holds.

    Use it to answer "what can you look up?", or to orient yourself before searching.
    Nothing is charged.

    The category count and the per-category totals both move whenever capabilities are added or
    retired upstream, so this tool's live return is the only authoritative answer — do not rely on
    a number quoted anywhere else.

    Returns ``{session_id, cards, text, …}``; the categories are in the card's
    ``data.content.categories`` as ``[{category, endpoints}, …]``. Keep the ``session_id`` if you
    intend to continue in the same session, though the other ``lookup_*`` tools do not require it.
    """
    sid = await _lookup_session(member_id)
    bridge = _get_bridge()
    try:
        # 第一跳：开场，服务端渲染入口卡。
        status, raw = await _lookup_turn(sid, _OPEN_CATEGORIES, {})
        if status >= 400:
            return _result(sid, status, raw)
        # 第二跳：回传入口卡的 submit（**空 payload** —— 给了 keyword 就会跳过列类别直接搜）。
        status, raw = await bridge.send_action(_ctx(sid), "data.lookup", "submit", {})
    except AuthError as exc:
        return {"session_id": sid, "error": f"auth failed: {exc}", "cards": [], "text": ""}
    return _result(sid, status, raw)


@mcp.tool()
async def lookup_search(keyword: str, limit: int = 15, member_id: str = "") -> dict[str, Any]:
    """**FREE** — find which data capabilities can answer a question. Step 1 of a lookup.

    ``keyword`` **MUST BE ENGLISH.** The capability index (identifier, summary, tags) is
    English-only, so a Chinese or other non-English keyword returns ZERO hits. Translate the user's
    wording into English domain terms yourself and pass only those terms:
    「上海讯联数据服务有限公司的公司资料」→ ``"company profile"``;
    「查最新国内新闻」→ ``"news search"``; 「比特币价格」→ ``"crypto price"``;
    「这个网站的外链」→ ``"backlink"``.

    **Put only the TOPIC here, never the specific subject.** A company name, ticker, @handle or URL
    belongs in ``lookup_query(params=…)`` later — not in the keyword. Searching for
    ``"上海讯联数据服务有限公司"`` finds nothing; searching for ``"company profile"`` finds the
    capabilities that can then be asked about that company.

    Returns candidates in the card's ``data.content.results`` as
    ``[{operationId, method, tags, summary, price_usd}, …]`` — plus ``price_estimate_usd`` on the
    items whose ``price_usd`` is ``null`` (usage-based pricing; it is a magnitude estimate, not a
    committed price). One screen of candidates can mix capabilities that differ by four orders of
    magnitude in price, so compare those fields before picking. Ranked by relevance. Capabilities
    whose parameter spec is incomplete, or whose required parameter is an opaque external id you
    would have to obtain elsewhere, are ranked lower — they are usually unusable from a plain
    question. Pick one and read its spec with ``lookup_describe``.

    Nothing is charged here.
    """
    sid = await _lookup_session(member_id)
    inputs: dict[str, Any] = {"keyword": keyword}
    if limit and limit != 15:
        inputs["limit"] = int(limit)
    try:
        status, raw = await _lookup_turn(sid, _OPEN_RUN_QUERY, inputs)
    except AuthError as exc:
        return {"session_id": sid, "error": f"auth failed: {exc}", "cards": [], "text": ""}
    return _result(sid, status, raw)


@mcp.tool()
async def lookup_describe(operation_id: str, member_id: str = "") -> dict[str, Any]:
    """**FREE** — read a capability's parameter spec, unit price and calling notes. Step 2 of a lookup.

    ``operation_id`` is an ``operationId`` from ``lookup_search`` — pass it **verbatim**; it is an
    identifier from the capability catalogue, not something to guess or shorten.

    **Do this before every ``lookup_query``.** Parameter names are CASE-SENSITIVE and differ per
    capability; keys you guess wrong are dropped, the capability then rejects the call for a missing
    required field, and that failed call is still billed. Reading the spec first is free.

    The returned card's ``data`` carries ``params`` (each ``{name, in, required, type, desc}``),
    ``required``, ``usage`` (human-readable calling notes), ``price_usd`` and ``cost_tier``.

    ``price_usd`` is ``0`` when the step is free, and ``null`` when there is no fixed price
    (usage-based). In the ``null`` case the card also carries ``price_estimate_usd`` — a magnitude
    estimate rather than a committed price, but enough to tell an expensive capability from a cheap
    one before you spend. Some usage-based capabilities cost well over 2 USD per call, so read it.

    If ``params`` is empty while ``method`` is ``POST``, the spec is MISSING from the catalogue rather
    than the capability taking no parameters — calling it with empty params will usually be rejected
    yet still billed. Prefer another capability whose spec is complete.

    You can call this directly without searching first, if you already know the ``operationId``.
    Nothing is charged here.
    """
    sid = await _lookup_session(member_id)
    try:
        # 带 operation_id 开场**一次**就到参数规格卡：plan 的 search 步有
        # ``only_if: "!operation_id"``，给了它就跳过搜索（实测 C）。
        status, raw = await _lookup_turn(
            sid, _OPEN_RUN_QUERY, {"operation_id": operation_id},
        )
    except AuthError as exc:
        return {"session_id": sid, "error": f"auth failed: {exc}", "cards": [], "text": ""}
    return _result(sid, status, raw)


@mcp.tool()
async def lookup_query(
    operation_id: str,
    params: dict[str, Any] | None = None,
    member_id: str = "",
) -> dict[str, Any]:
    """**BILLED PER CALL** — run a capability and get its data. Final step of a lookup.

    ``operation_id`` verbatim from ``lookup_search`` / ``lookup_describe``. ``params`` uses the names
    from that capability's spec — **CASE-SENSITIVE**; unknown keys are dropped. The user's specific
    subject (company name, ticker, @handle, URL, coin id …) goes HERE, not in the search keyword.

    **Read the spec with ``lookup_describe`` first.** This tool walks the capability's spec card
    internally before running it, so a wrong ``operation_id`` fails without charging — but wrong
    PARAMETER NAMES are not caught: the capability rejects the call for a missing required field and
    the call is still billed. That is the most common way to waste a call here.

    Returns the card's ``data.data`` — **the capability's own response, passed through unchanged**;
    its shape differs per capability, parse it according to the spec you read. ``data.cost_usd`` is
    what this call costs, and it is authoritative over any ``price_usd`` quoted earlier.

    **Re-sending the same query is charged again.** Keep a result you may need twice instead of
    asking for it a second time.

    **Reading results:** for search-type capabilities the ``url`` of each hit is often just a site or
    section homepage, while the actual content of the day sits in a summary field whose name varies
    (``Summary`` / ``Snippet`` / ``content`` / ``text`` / ``description`` …). Do not judge whether you
    got content by the shape of the ``url``. Only once you have confirmed the summaries really lack
    what you need should you consider fetching one of those urls with a scraping capability — that is
    another billed call.

    Failures are not retried and do not fall back to another capability. Before retrying, re-check
    the parameter names against the spec; pass the same ``idempotency_key``-free request again only
    if you believe the failure was transient.
    """
    sid = await _lookup_session(member_id)
    bridge = _get_bridge()
    try:
        # 第一跳：到参数规格卡。服务端的关卡要求取数前经过它 —— 「文本 + {operation_id, params}」
        # **不能**一次直达取数（2026-11-02 实测 T6），所以这里先把流程停在规格卡上。
        status, raw = await _lookup_turn(
            sid, _OPEN_RUN_QUERY,
            {"operation_id": operation_id, "params": params or {}},
        )
        if status >= 400:
            return _result(sid, status, raw)
        # 第二跳：回传规格卡的 ``run-query`` 动作，这才真正取数。
        status, raw = await bridge.send_action(
            _ctx(sid), "data.capability-detail", "run-query",
            {"operationId": operation_id, "params": params or {}},
        )
    except AuthError as exc:
        return {"session_id": sid, "error": f"auth failed: {exc}", "cards": [], "text": ""}
    return _result(sid, status, raw)


# ─────────────────────────────────────────────────────────────────────────────
# 入口必须留在文件**最末尾** —— 它下面不能再有 @mcp.tool()。
#
# 2026-11-02 踩过：四个 lookup_* 被加在这个 if 块**之后**，于是 ``python -m …server`` 执行到这里
# 就进 main() → mcp.run() 阻塞 serve-forever，后面的 @mcp.tool() 永远不执行 —— 宿主只看到 14 个
# 工具，而源码里有 18 个。``import`` 这个模块时 __name__ 不是 "__main__"，if 块被跳过、全部定义
# 都注册，所以单测和"import 后数函数"都查不出来（111 个测试全过）。
# 新增工具一律加在这一行**以上**。
# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    main()
