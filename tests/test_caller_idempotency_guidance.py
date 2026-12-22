"""写动作幂等键由调用方提供：示例 bridge 侧的说明与卡片投影。

编排器把 hotel / flight / ride / trip 的写动作改成「调用方必须在 payload 里带自己的
``idempotency_key``」，并在卡片动作上用 ``requires`` 机器可读地标出这个必填字段。本文件锁两件事：

  - **投影不丢 ``requires``**：``normalize_task`` 把卡片动作投影给模型时保留 ``actions[].requires``
    （含 ``item_actions`` 与逐笔写的 ``selected_rates[].idempotency_key`` 形状），逐字不变。
  - **模型可见的文案写明契约**：``act`` 的工具说明与 ``guide()`` 都写出 ``requires`` 的读法、
    ``idempotency_key``、逐笔写的位置（``selected_rates[]`` / ``orders[]``）和契约规则
    （同意图同 key、新意图新 key、建议 UUID、不跨用户 / 订单共用、永不过期、两个错误码）。

bridge 本身不替模型构造 18 个写的 payload（``act`` 原样转发），所以这里不测 bridge 补 key。
仅以假 bridge 替换模块级 ``server._bridge``，不改被测实现。
"""

from __future__ import annotations

import os
import sys
import unittest
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agenzo_a2a_for_agent_toolkit import server  # noqa: E402
from agenzo_a2a_for_agent_toolkit.a2a import normalize_task  # noqa: E402

_KEY_REQUIRES = [{"field": "idempotency_key", "description": "Required. Your own idempotency key."}]
_PER_ITEM_REQUIRES = [
    {"field": "selected_rates[].idempotency_key", "description": "Required for every item."}
]


# A3 契约的 7 条规则 + 两个错误码的处理 + key 归属（小写、折叠空白后匹配）。``act`` 的工具说明与
# ``guide()`` 共用这一组断言，免得两处以后又写得不一致。
_A3_CONTRACT_PHRASES = (
    # 规则 1
    "one key per business intent",
    # 规则 2
    "same key with exactly the same content",
    # 规则 3（含五种新意图）
    "a new intent needs a new key",
    "rebooking after a cancellation",
    "changing any field",
    "paying after the order is created",
    "resuming after 3ds",
    "each room of a multi-room selection",
    # 规则 4
    "returns the first result, even if that order has since been cancelled",
    # 规则 5
    "reusing an old key with changed content has an undefined result",
    "idempotency_conflict",
    # 规则 6
    "unique within your integration",
    "across end users",
    "across orders",
    # 规则 7
    "never expire",
    # UUID 只用于新意图，同一意图的重试沿用原 key
    "fresh uuid for each new intent",
    "reuses its original key",
    # 两个错误码的处理
    "idempotency_key_required",
    "generate a new key for the changed request",
    # key 归属：服务端不生成；支付 / 铸令牌子流程不需要调用方给 key
    "never generates, derives or rewrites",
    "token-mint sub-flows",
)


def _flat(text: str) -> str:
    """小写并把换行 / 缩进折成单个空格：文案按行宽折行，短语可能跨行。"""
    return " ".join(text.split()).lower()


def _task(cards: list[dict[str, Any]]) -> dict[str, Any]:
    parts = [{"kind": "data", "data": c} for c in cards]
    return {"kind": "task", "status": {"state": "input-required"}, "history": [{"role": "agent", "parts": parts}]}


def _confirm_card() -> dict[str, Any]:
    return {
        "component": "hotel.booking-confirm",
        "kind": "confirm",
        "data": {"totalAmount": 84, "currency": "USD"},
        "actions": [
            {
                "role": "confirm",
                "id": "confirm",
                "dispatch": "agent",
                "carries": ["total_amount"],
                "requires": _KEY_REQUIRES,
            }
        ],
    }


def _multi_rate_card() -> dict[str, Any]:
    return {
        "component": "hotel.detail",
        "kind": "detail",
        "data": {"rooms": [{"rate_id": "r1"}]},
        "actions": [],
        "item_actions": [
            {"id": "select-rate-multi", "dispatch": "agent", "requires": _PER_ITEM_REQUIRES},
        ],
    }


class _OfflineBridge:
    """``guide()`` 只调 ``agent_card``；这里模拟编排器不可达，guide 仍返回通用驾驶法则。"""

    async def agent_card(self) -> dict[str, Any]:
        raise RuntimeError("orchestrator offline")


class RequiresProjectionTest(unittest.TestCase):
    def test_actions_requires_survives_projection(self) -> None:
        out = normalize_task(_task([_confirm_card()]))
        action = out["cards"][0]["actions"][0]
        self.assertEqual(action["requires"], _KEY_REQUIRES)
        self.assertEqual(action["carries"], ["total_amount"])

    def test_item_actions_per_item_requires_survives_projection(self) -> None:
        out = normalize_task(_task([_multi_rate_card()]))
        item_action = out["cards"][0]["item_actions"][0]
        self.assertEqual(item_action["requires"], _PER_ITEM_REQUIRES)

    def test_action_without_requires_stays_compact(self) -> None:
        card = _confirm_card()
        del card["actions"][0]["requires"]
        out = normalize_task(_task([card]))
        self.assertNotIn("requires", out["cards"][0]["actions"][0])


class CallerIdempotencyGuidanceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._orig_bridge = server._bridge
        server._bridge = _OfflineBridge()  # type: ignore[assignment]

    def tearDown(self) -> None:
        server._bridge = self._orig_bridge

    async def _act_description(self) -> str:
        tools = {t.name: (t.description or "") for t in await server.mcp.list_tools()}
        return tools["act"]

    def _assert_caller_key_contract(self, text: str) -> None:
        """``act`` 与 ``guide()`` 共用：``requires`` 读法、逐笔写位置、A3 全部规则与错误处理。"""
        self.assertIn("idempotency_key", text)
        # 新加的 ``requires`` 读法（基线文本里只有动词 requires，没有这个声明形状）。
        self.assertIn("`requires: [{field", text)
        lowered = _flat(text)
        for phrase in ("selected_rates[]", "orders[]", *_A3_CONTRACT_PHRASES):
            self.assertIn(phrase, lowered, phrase)

    async def test_guide_states_caller_idempotency_contract(self) -> None:
        text = await server.guide()
        self.assertIn("IDEMPOTENCY KEYS", text)
        self._assert_caller_key_contract(text)
        # checkout 工具自己生成并沿用 key，模型不要传。
        self.assertIn("never pass one there", _flat(text))

    async def test_act_description_states_caller_idempotency_contract(self) -> None:
        doc = await self._act_description()
        self._assert_caller_key_contract(doc)
        self.assertIn("makes and keeps its own key", _flat(doc))


if __name__ == "__main__":
    unittest.main(verbosity=2)
