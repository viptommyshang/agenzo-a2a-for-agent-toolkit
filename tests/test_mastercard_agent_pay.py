"""FEAT-004：Mastercard Agent Pay 轨在 MCP 桥上的转发契约（plan.md 第 1.3 节）。

被测对象：``server.act`` 对 ``payment.method-add#submit``（brand=mastercard_agentpay）的原样转发（不再本地校验卡号/邮箱）、
``select-method`` 带 ``payment_brand`` 原样转发、``start_token_creation`` 遇到 ``payment.mc-action-required``
不报失败、``a2a._redact_card`` 对加卡载荷脱敏、``guide()`` 文案提到新轨。

仿 ``test_token_first_two_session.py``：只用标准库 unittest + 替换 ``server._bridge`` 的假 bridge，不联网。
"""

from __future__ import annotations

import inspect
import os
import sys
import unittest
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agenzo_a2a_for_agent_toolkit import a2a, server
from tests.test_token_first_two_session import FakeBridge, _task_json

# plan.md 1.3 的契约字面量（加卡载荷）
_MC_ADD_PAYLOAD: dict[str, Any] = {
    "brand": "mastercard_agentpay",
    "user_email": "a@b.co",
    "card": {"number": "5555555555554444", "expiry": "1230", "cvv": "123", "name": "Tom Lee"},
}


class _GuideBridge(FakeBridge):
    """guide() 需要读编排器 agent card；这里给一个空技能表。"""

    async def agent_card(self) -> dict[str, Any]:
        return {"skills": []}


def _copy_payload() -> dict[str, Any]:
    return {**_MC_ADD_PAYLOAD, "card": dict(_MC_ADD_PAYLOAD["card"])}


class MastercardAgentPayTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._orig_bridge = server._bridge
        self._orig_sessions = dict(server._sessions)
        server._sessions.clear()
        self.fake = _GuideBridge(member_id="m-shared")
        server._bridge = self.fake

    def tearDown(self) -> None:
        server._bridge = self._orig_bridge
        server._sessions.clear()
        server._sessions.update(self._orig_sessions)

    async def _sid(self) -> str:
        return (await server.book("add a card", member_id="m-shared"))["session_id"]

    def _actions(self, component: str) -> list[tuple[str, str, str, dict]]:
        return [a for a in self.fake.action_calls if a[1] == component]

    # ── 加卡：{"brand":"mastercard_agentpay"} 原样转发（统一收卡页 link_url 流程）──────────
    async def test_brand_only_payload_forwarded_verbatim(self) -> None:
        sid = await self._sid()
        self.fake.queue_action_response(200, _task_json(cards=[{
            "component": "payment.method-add-required-card",
            "kind": "detail",
            "data": {"linkUrl": "https://pay.example/x", "paymentMethodId": "pm_1", "status": "PENDING"},
        }]))
        out = await server.act(sid, "payment.method-add", "submit", {"brand": "mastercard_agentpay"})
        self.assertNotIn("error", out)
        calls = self._actions("payment.method-add")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][2], "submit")
        self.assertEqual(calls[0][3], {"brand": "mastercard_agentpay"})
        self.assertEqual(out["cards"][-1]["component"], "payment.method-add-required-card")

    async def test_missing_email_and_card_not_rejected_locally(self) -> None:
        sid = await self._sid()
        out = await server.act(sid, "payment.method-add", "submit", {"brand": "mastercard_agentpay", "user_email": "x"})
        self.assertNotIn("error", out)
        self.assertEqual(len(self._actions("payment.method-add")), 1)

    async def test_legacy_full_payload_still_forwarded(self) -> None:
        sid = await self._sid()
        out = await server.act(sid, "payment.method-add", "submit", _copy_payload())
        self.assertNotIn("error", out)
        self.assertEqual(self._actions("payment.method-add")[0][3]["brand"], "mastercard_agentpay")

    def test_local_validator_removed(self) -> None:
        self.assertFalse(hasattr(server, "_mc_agent_pay_add_method_error"))

    # ── 其他轨不受影响：空载荷仍原样转发 ──────────────────────────────────────
    async def test_non_mc_add_method_empty_payload_still_forwarded(self) -> None:
        sid = await self._sid()
        out = await server.act(sid, "payment.method-add", "submit", {})
        self.assertNotIn("error", out)
        calls = self._actions("payment.method-add")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][3], {})

    # ── 选卡：payment_brand 原样转发 ─────────────────────────────────────────
    async def test_select_method_forwards_payment_brand(self) -> None:
        token = await server.start_token_creation(amount_cents=3850, order_id="hho_MC1", member_id="m-shared")
        sid = token["session_id"]
        await server.act(sid, "payment.method-list", "select-method", {"id": "pm_1", "payment_brand": "mastercard"})
        calls = self._actions("payment.method-list")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], sid)
        self.assertEqual(calls[0][2], "select-method")
        self.assertEqual(calls[0][3], {"id": "pm_1", "payment_brand": "mastercard"})

    # ── 铸 token 回 mc-action-required：不报失败 ──────────────────────────────
    async def test_mint_returning_mc_action_required_is_not_a_failure(self) -> None:
        self.fake.queue_action_response(200, _task_json(cards=[{
            "component": "payment.mc-action-required",
            "kind": "detail",
            "data": {"authenticationUrl": "https://auth.example/t", "paymentTokenId": "ptk_1", "status": "PENDING"},
        }]))
        out = await server.start_token_creation(
            amount_cents=3850, order_id="hho_MC2", member_id="m-shared", payment_method_id="pm_1"
        )
        self.assertNotIn("error", out)
        self.assertNotIn("token_path_failure", out)
        self.assertEqual(out["cards"][-1]["component"], "payment.mc-action-required")

    # ── 脱敏：number 只留后 4 位，cvv / expiry 置 *** ────────────────────────────
    def test_redact_card_masks_mc_add_payload(self) -> None:
        red = a2a._redact_card(_copy_payload())
        self.assertEqual(red["card"]["number"], "****4444")
        self.assertEqual(red["card"]["cvv"], "***")
        self.assertEqual(red["card"]["expiry"], "***")
        self.assertEqual(red["user_email"], "a@b.co")
        # 原载荷不被改写
        self.assertEqual(_MC_ADD_PAYLOAD["card"]["number"], "5555555555554444")

    # ── guide 文案 ───────────────────────────────────────────────────────────
    async def test_guide_mentions_mastercard_agentpay(self) -> None:
        text = await server.guide()
        self.assertIn("mastercard_agentpay", text)
        self.assertIn("payment.method-add-required-card", text)
        self.assertIn("link_url", text)
        self.assertNotIn("REQUIRES the cardholder's REAL", text)
        self.assertNotIn("REQUIRES the cardholder's REAL", inspect.getdoc(server.start_payment) or "")
        self.assertIn("payment.mc-action-required", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
