"""卡片动作的 ``accepts``（可选字段 + 取值）要原样投影给模型，且说明文字教模型把它当成用户的选择。

编排器在卡片动作上用 ``accepts`` 声明「这个动作还能带哪些可选字段、各取值有什么后果」，例如加卡入口
``payment.method-add#submit`` 的 ``brand``：Mastercard 卡既能走收单网关、也能走 Mastercard Agent Pay。
桥以前只投影 ``requires``、把 ``accepts`` 丢掉，模型看不到选项，就照工具说明里唯一一段万事达绑卡写法
直接提交了 Agent Pay，没有问用户。本文件锁三件事：

  - **投影不丢 ``accepts``**：``normalize_task`` 保留 ``actions[].accepts``，逐字不变；没声明的动作不多出这个键。
  - **``act`` 的工具说明**写明 ``accepts`` 的读法，并把万事达卡的两条轨并列、要求先问用户。
  - **``guide()``** 同样写明 ``accepts`` 的读法。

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

_BRAND_ACCEPTS = [
    {
        "field": "brand",
        "values": ["card", "mastercard_agentpay", "unionpay"],
        "description": "Which rail adds the card. 'card' (DEFAULT) ... ask them which one.",
    }
]


def _flat(text: str) -> str:
    """小写并把换行 / 缩进折成单个空格：文案按行宽折行，短语可能跨行。"""
    return " ".join(text.split()).lower()


def _task(cards: list[dict[str, Any]]) -> dict[str, Any]:
    parts = [{"kind": "data", "data": c} for c in cards]
    return {"kind": "task", "status": {"state": "input-required"}, "history": [{"role": "agent", "parts": parts}]}


def _method_add_card() -> dict[str, Any]:
    return {
        "component": "payment.method-add",
        "kind": "form",
        "data": {"brand": "mastercard"},
        "actions": [{"role": "submit", "id": "submit", "dispatch": "agent", "accepts": _BRAND_ACCEPTS}],
    }


class _OfflineBridge:
    """``guide()`` 只调 ``agent_card``；这里模拟编排器不可达，guide 仍返回通用驾驶法则。"""

    async def agent_card(self) -> dict[str, Any]:
        raise RuntimeError("orchestrator offline")


class AcceptsProjectionTest(unittest.TestCase):
    def test_actions_accepts_survives_projection(self) -> None:
        out = normalize_task(_task([_method_add_card()]))
        action = out["cards"][0]["actions"][0]
        self.assertEqual(action["accepts"], _BRAND_ACCEPTS)
        self.assertEqual(action["id"], "submit")

    def test_action_without_accepts_stays_compact(self) -> None:
        card = _method_add_card()
        del card["actions"][0]["accepts"]
        out = normalize_task(_task([card]))
        self.assertNotIn("accepts", out["cards"][0]["actions"][0])


class AcceptsGuidanceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._orig_bridge = server._bridge
        server._bridge = _OfflineBridge()  # type: ignore[assignment]

    def tearDown(self) -> None:
        server._bridge = self._orig_bridge

    async def _act_description(self) -> str:
        tools = {t.name: (t.description or "") for t in await server.mcp.list_tools()}
        return tools["act"]

    async def test_act_description_explains_accepts_as_user_choice(self) -> None:
        doc = await self._act_description()
        self.assertIn("``accepts: [{field, values?, description}", doc)
        lowered = _flat(doc)
        self.assertIn("an action's ``accepts`` values that change the outcome", lowered)

    async def test_act_description_lists_both_mastercard_rails_and_asks(self) -> None:
        lowered = _flat(await self._act_description())
        self.assertIn("adding a mastercard — two rails, the user picks", lowered)
        self.assertIn("acquiring gateway", lowered)
        self.assertIn('{"brand": "mastercard_agentpay"}', lowered)
        self.assertIn("ask them before submitting", lowered)
        self.assertIn("passkey_not_created", lowered)
        # 旧文案把 Agent Pay 写成万事达绑卡的唯一写法（"— nothing else"），模型据此不问就提交。
        self.assertNotIn('{"brand": "mastercard_agentpay"})`` — nothing else', lowered)

    async def test_guide_explains_accepts(self) -> None:
        text = await server.guide()
        self.assertIn("`accepts: [{field, values?, description}", text)
        lowered = _flat(text)
        self.assertIn("they are the user's choice", lowered)
        self.assertIn("for a mastercard ask a second question", lowered)


if __name__ == "__main__":
    unittest.main(verbosity=2)
