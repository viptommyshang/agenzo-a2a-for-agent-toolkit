# agenzo-a2a-for-agent-toolkit

An **MCP server** that lets AI agents book hotels and flights by driving the Agenzo
orchestrator's standard **A2A card protocol** — the same protocol the reference scripts
(`agenzo-agent-orchestrator-base/scripts/prod/prod_hotel_flow.py` / `prod_flight_flow.py`) use,
minus the interactive CLI. Any AI agent (Kiro, Claude Desktop, etc.) becomes the A2A client:
it reads each card, asks the user for anything it needs, and calls the next tool until the
order is placed.

## Why MCP

AI agents don't book travel natively, but they support MCP servers. This server exposes a small set of
**stateful tools** over the orchestrator's domain-agnostic card flow. Because the protocol is
schema-driven, new domains (added as orchestrator schemas) work here with **no code changes**.

## Tools

| Tool | Purpose |
| --- | --- |
| `configure(...)` | Configure the MCP server at runtime (override connection settings). |
| `discover()` | Agent card: which domains/skills are bookable + required client capabilities. |
| `guide()` | Domain-agnostic driving law + a LIVE catalog of bookable domains/scenarios (from the agent card). |
| `book(request)` | Start a TRANSACTION from natural language (order / card management / payment); returns a `session_id` + cards. |
| `register_agent(request)` | Register the developer's Visa agent (once per developer) from the user's words: returns the registration form card; continue with `act`. |
| `lookup(request)` | READ-ONLY information lookup from natural language (prices, market data, web & news search, social, SEO, research). Questions go here, not to `book`; some lookups are billed per call. |
| `send_message(session_id, text)` | Natural-language turn (answer a server follow-up). |
| `act(session_id, component, action, payload)` | Structured card action (the main driver). |
| `poll(session_id, component)` | Re-check an `*-await` card (`action:"poll"`). |
| `start_payment(amount_cents, recipient_name, recipient_account)` | Separate payment session: pick/verify a card before confirming. |
| `checkout(checkout_url, shipping, card)` | Merchant checkout: Agenzo fills and submits a Shopify checkout page with the caller's card (sent as a structured action, never as text). The tool generates a unique idempotency key (`<merchant>-<uuid>`) for every call and returns it as `idempotency_key`; use it (or `task_id`) with `checkout_status` to look the order up. Then `confirm` → `poll` → result via `act`. |
| `checkout_status(task_id)` | Look up an existing checkout task (progress or result) by `ckout_…` id. |
| `open_url(url)` | Open a checkout / card-enrollment page in the local browser. |
| `resolve_location(address)` | Geocode a place name → `{lat, lng, timezone}` (ride: call before `ride.search`). |
| `resolve_pickup_time(local_datetime, timezone)` | Local datetime → UTC epoch for a scheduled ride `pickupTime`. |
| `inspect(session_id, limit)` | Dump the exact A2A JSON-RPC request/response exchanges (debugging / integration). |

## Prerequisites

- The orchestrator (orchestrator-base) running (default `http://localhost:8000`) and its platform (`:8001`).
- A developer `api_key` **or** an invitation code. See auth below.
- [`uv`](https://docs.astral.sh/uv/) installed (the server is launched with `uv run`).

> **Routing behind a gateway.** `AGENZO_A2A_BASE_URL` must reach orchestrator-base on **two**
> surfaces: `/a2a/*` (conversation, Bearer token) and `/orch-public/*` (auth-free: agent onboarding
> `register`/`token`, ride geocoding tools `resolve_location`/`resolve_pickup_time`, and the hosted
> drop-in card-binding page). The client obtains its token via `POST /orch-public/auth/token`, so onboarding and
> conversation land on the **same** service and the token verifies. When deploying behind a public
> gateway, proxy **both** prefixes to orchestrator-base (a human-login `/api/v1/auth/*` gateway route
> may point at a different orchestrator and is not used by this client).

## Configuration

Set these via the `env` block in `.kiro/settings/mcp.json` (recommended) or a local `.env`
(copy from `.env.example`):

- `AGENZO_A2A_BASE_URL` — orchestrator address (default `http://localhost:8000`).
- `AGENZO_A2A_AGENT_ID` — agent id (default `base-orchestrator`).
- `AGENZO_A2A_MEMBER_ID` — the end user placing the order (= JWT `sub`). Booking + payment share it.
- Auth (pick one):
  - `AGENZO_A2A_API_KEY` — reuse a key directly, or
  - `AGENZO_A2A_API_KEY_FILE` — path to a cached key file (defaults to `./api_key.local`; you can
    point it at `…/agenzo-agent-orchestrator-base/scripts/prod/api_key.local` to reuse the key the
    reference scripts already created), or
  - `AGENZO_A2A_INVITATION_CODE` — self-register when no key is found (key is cached for reuse).
- Debugging / raw protocol visibility (all optional):
  - `AGENZO_A2A_DEBUG` — `1` to LOG each A2A exchange (request + response) to stderr (and to
    `AGENZO_A2A_LOG_FILE` when set); `0` (default) stays quiet. It does **not** inline the raw
    traffic into tool results (that would bloat the chat context) — use `inspect()` for that.
  - `AGENZO_A2A_LOG_FILE` — path to also write request/response traces to (in addition to stderr).
  - `AGENZO_A2A_DEBUG_BUFFER` — how many recent exchanges `inspect()` keeps in memory (default `50`).
  - `AGENZO_A2A_DEBUG_MAXLEN` — char cap applied to surfaced request/response bodies (default
    `20000`; `0` disables the cap).

## Register with your AI agent

Add the following to your MCP config — workspace `.kiro/settings/mcp.json` (or user-level
`~/.kiro/settings/mcp.json`). Merge into an existing `mcpServers` object if you already have one:

```json
{
  "mcpServers": {
    "agenzo-travel": {
      "command": "uvx",
      "args": ["agenzo-a2a-for-agent-toolkit"],
      "env": {
        "AGENZO_A2A_BASE_URL": "https://agent-dev.agenzo.com",
        "AGENZO_A2A_AGENT_ID": "your_agent_id",
        "AGENZO_A2A_MEMBER_ID": "your_member_id",
        "AGENZO_A2A_API_KEY": "your_api_key",
        "AGENZO_A2A_STREAM": "1",
        "AGENZO_A2A_HTTP_TIMEOUT": "180"
      },
      "disabled": false,
      "autoApprove": ["discover", "guide", "configure", "book", "send_message", "act", "poll", "start_payment", "open_url", "resolve_location", "resolve_pickup_time", "inspect"]
    }
  }
}
```

> If the package is not published to PyPI, use `--from git+https://...` to pull from your repo:
> ```json
> "args": ["--from", "git+https://your-gitlab.com/group/agenzo-a2a-for-agent-toolkit.git", "agenzo-a2a-for-agent-toolkit"]
> ```

After the orchestrator is up, reconnect the server from Kiro's **MCP Server** view (or restart
your agent). Then just ask in chat, e.g. *"Book a one-way flight from Shanghai to Beijing on Aug 24 for
1 adult"*, and the agent will drive the flow, asking you for passengers, card selection, etc.

## Run standalone (debug)

```bash
uv run python -m agenzo_a2a_for_agent_toolkit.server   # serves MCP over stdio
```

## Seeing the raw A2A protocol

The tools return a **normalized** view (`{state, text, cards[], primary_component}`) that is easy
for the chat agent to drive — it is *not* the raw A2A message. Likewise, what your MCP client (e.g.
Kiro) shows as the tool input (`{request, _meta: …}`) is the **MCP call**, not the A2A request: the
`request` string becomes a single `TextPart`, and the real JSON-RPC envelope (`contextId`,
`messageId`, `parts`, …) is built inside the bridge. Integrators who talk to A2A directly need the
real request/response — expose it two ways:

1. **`inspect(session_id?, limit?)`** — dumps the captured exchanges regardless of any flag. Each
   entry has the exact `request` body, the `response_raw` text plus structured `response_json`
   (blocking) or `response_frames` (streamed SSE), the `url` / `status` / `transport` / `context_id`,
   and a `curl` line that reproduces the call (token shown as `$AGENZO_A2A_TOKEN`). This is the
   primary way to view raw traffic — it never pollutes the chat context unless you ask for it.
2. **Debug logging** — set `AGENZO_A2A_DEBUG=1` (env) or call `configure(debug="1")`; each exchange
   is then LOGGED (request + response) to stderr, plus `AGENZO_A2A_LOG_FILE` when set. The raw
   traffic is **not** inlined into tool results (that would bloat the chat context). In stdio
   transport, logs go to **stderr only** — stdout is the MCP protocol channel.

A captured `book(...)` turn looks like this on the wire:

```json
{
  "jsonrpc": "2.0",
  "id": "…",
  "method": "message/stream",
  "params": {
    "message": {
      "messageId": "…",
      "role": "user",
      "parts": [{ "kind": "text", "text": "Book a ride from …" }],
      "contextId": "…"
    }
  }
}
```

POSTed to `/a2a/agents/<agent_id>/v1/message:stream` (or `:send` when `AGENZO_A2A_STREAM=0`). One
A2A `contextId` is reused for the whole session (`start_payment` opens a separate one).

## Payment notes

Payment runs in its own session, separate from the booking session. Hotel, flight and ride are
lock-then-pay: create-order only locks the order, and money moves at the `pay` step. The default
path is token-first, also when the user already has a bound card:

1. **Lock**: run create-order in the booking session to get the `order_id` and its amount.
2. **Mint**: call `start_token_creation` with that amount and `order_id`. It lists the member's
   bound cards (or pass the card's `payment_method_id` when the user already named it) and mints a
   network token from that card without charging it. Every brand mints: UnionPay and Visa open a
   passkey page, an acquiring-gateway Mastercard mints with no browser step, and a Mastercard Agent
   Pay card opens an authentication page (see below).
3. **Pay**: back in the booking session, send the settle action with the minted
   `payment_token_id`.

Charge a bound card directly (`start_payment` to pick the card, then settle with its
`payment_method_id` and `direct_card_charge=true`) only when the user explicitly chooses to skip
the network token. Having a bound card is not a reason to charge it directly. A Mastercard Agent
Pay card cannot take the direct charge.

### Mastercard Agent Pay

A Mastercard Agent Pay card is a separate kind of Mastercard card, and it pays only with a
`payment_token_id`:

- **Add the card**: `act(sid, "payment.method-add", "submit", {"brand": "mastercard_agentpay"})`
  and nothing else; do not ask the user for a card number or an email. Open the `link_url` of the
  returned `payment.method-add-required-card` with `open_url` (the cardholder enters the Mastercard
  card and completes Mastercard authentication on the platform's page), send `bound`, then
  `poll(sid, "payment.method-add-await-card")` until `ACTIVE`, `FAILED` or `EXPIRED`. On `FAILED`,
  `data.failureCode` `PASSKEY_NOT_CREATED` means the passkey step was skipped: ask the cardholder to
  add the card again and create a passkey, or press LINK PASSKEY when Mastercard offers the passkey
  already on the device (needed for a new card; re-adding the same card needs only the issuer check).
- **Mint a token**: `start_token_creation`. The cardholder confirms on EVERY mint: the reply is
  `payment.mc-action-required` → `open_url` its authentication page → send `paid` →
  `poll(sid, "payment.await")` until it returns `payment.token-result` (`paid` may return it
  directly). That card also arrives on `FAILED`: check `data.status == "ACTIVE"`. In the card picker
  the row still says `payment_brand="mastercard"` (with `card_program="agentpay"`); forward that
  row's `carries` verbatim.
- **`dynamic_data_type`**: `"DSRP"` (default, a cryptogram Agenzo charges with) or `"DTVC"` (a
  dynamic CVC in `networkToken.cvv`, for an external card form). The cvv and its
  `dynamicDataExpiration` are only on `payment.token-result`, never on `payment.await`. A DTVC
  token cannot be charged through the platform.
- **Pay**: settle with that `payment_token_id`. This card cannot be charged on the direct-charge
  rail (`payment_method_id` with `direct_card_charge`), so `start_payment` alone is not enough.

### Breaking change — your own idempotency key on write actions

Every hotel / flight / ride / trip write action (the card action declares
`requires: [{"field": "idempotency_key", …}]`) must carry your own `idempotency_key` in the `act`
payload; per-item writes take one key per item (`selected_rates[]`, trip `abort` `orders[]`). A
missing or malformed key comes back as `IDEMPOTENCY_KEY_REQUIRED`. This bridge only forwards the
key. The rules (reuse a key only for an identical retry, a new key for every new intent) are in
`guide()`, section IDEMPOTENCY KEYS.

### Breaking change — field names (settle a bound card directly)

This example now uses the current field names, and the orchestrator accepts only these:

| Name | Where |
|---|---|
| `direct_card_charge` | settle (`pay` / `confirm` / `checkout`) payload — explicit opt-in to charge a bound card directly instead of minting a network token |
| `card_route` | standalone payment entry card — picks the sub-path (four values unchanged) |
| `direct_card_charge_orchestration` | result key of `act(...)` in **this bridge** |
| `card_3ds` | value of `settlement_rails.offer_in_this_order[2].rail` returned by **this bridge** (was `evo_3ds`) |

The last two names are produced by this example bridge, not by the orchestrator contract. The
result key carries the non-blocking advice for an explicit direct charge on a bound card (mutually
exclusive with `default_orchestration`). The `rail` value sits in the `settlement_rails` dict that
every tool result with a money-settling action carries — if your agent branches on either name,
read these.

The predecessors of the first two names are listed with the full old→new mapping in the
orchestrator's own contract changelog (the `修订记录` section of its a2a docs portal) — that
changelog, not this README, is the authoritative migration note.

Security: this is a client only — it adds no network-exposed endpoints. It talks to the
orchestrator on two surfaces: the **conversation** surface `/a2a/*` with a short-lived Bearer token
(obtained via the auth-free `/orch-public/auth/token`), and the **auth-free** `/orch-public/*`
surface (onboarding, ride geocoding, hosted drop-in card-binding page). It can also open your browser for
checkout / card enrollment. The Bearer token is issued by orchestrator-base and only sent to it.
