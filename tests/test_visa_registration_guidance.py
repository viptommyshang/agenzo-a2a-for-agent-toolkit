"""Visa Agent 注册走 A2A 对话（Henry 12-28）：工具说明要让调用方模型用大白话就能触发注册，且确认卡必须先给用户看。

只检查说明文字和返回里的引导：
- 有一个名字就叫 register_agent 的工具，说明短、排在第一个（12-28 复测：Haiku 对「注册 agent」类说法
  会直接文字作答不调工具，长说明里的规则它读不到；短说明 + 排第一才稳）；
- discover 返回最前面有 how_to_use，只列能力不当答案；
- 确认卡（动作里有 confirm）返回时挂 agent_instruction：同一轮不得 confirm，先给用户看；
- 不出现「不能加 Visa 卡 / 不做注册」一类把注册挡在 A2A 之外的口径。
"""

from __future__ import annotations

import asyncio
import inspect
import re
import unittest

from agenzo_a2a_for_agent_toolkit import server

_BLOCKING_PHRASES = (
    "cannot add visa",
    "not done over a2a",
    "not offered",
    "contact the service provider",
    "不做注册",
    "不能加 Visa",
)


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


class VisaRegistrationGuidanceTest(unittest.TestCase):
    def test_book_examples_trigger_registration_in_plain_words(self) -> None:
        doc = _flat(inspect.getdoc(server.book) or "")
        for phrase in (
            "我想加一张新的 Visa 卡",
            "帮我注册 agent",
            "我要注册 agent",
            "payment.visa-register-setup",
        ):
            self.assertIn(phrase, doc)
        self.assertIn("do NOT use ``configure``", doc)
        # 说明里不能把表单字段列出来：模型读到字段清单就自己在聊天里问，不调工具了
        self.assertNotIn("registration type and number", doc)

    def test_register_agent_tool_is_first_and_short(self) -> None:
        tools = asyncio.run(server.mcp.list_tools())
        self.assertEqual(tools[0].name, "register_agent")
        desc = tools[0].description or ""
        self.assertLess(len(desc), 700)
        for phrase in ("注册 agent", "帮我注册 agent", "我要注册 agent", "IMMEDIATELY"):
            self.assertIn(phrase, desc)

    def test_register_agent_is_the_same_conversation_as_book(self) -> None:
        calls: list[tuple[str, str]] = []

        async def fake_book(request: str, member_id: str = "") -> dict:
            calls.append((request, member_id))
            return {"cards": []}

        original = server.book
        server.book = fake_book  # type: ignore[assignment]
        try:
            asyncio.run(server.register_agent("我要注册 agent", "m1"))
            asyncio.run(server.register_agent("", ""))
        finally:
            server.book = original  # type: ignore[assignment]
        self.assertEqual(calls, [("我要注册 agent", "m1"), ("帮我注册 agent", "")])

    def test_discover_says_the_list_is_not_the_answer(self) -> None:
        self.assertIn("book(", server._DISCOVER_HOW_TO_USE)
        self.assertIn("register an agent", server._DISCOVER_HOW_TO_USE)
        self.assertIn(
            "Never answer such a request in text", server._DISCOVER_HOW_TO_USE
        )
        self.assertIn("book(", _flat(inspect.getdoc(server.discover) or ""))

    def test_discover_result_leads_with_how_to_use(self) -> None:
        class _Bridge:
            async def agent_card(self) -> dict:
                return {
                    "name": "n",
                    "description": "d",
                    "skills": [{"id": "register_visa_agent"}],
                }

        original = server._get_bridge
        server._get_bridge = lambda: _Bridge()  # type: ignore[assignment]
        try:
            out = asyncio.run(server.discover())
        finally:
            server._get_bridge = original  # type: ignore[assignment]
        self.assertEqual(next(iter(out)), "how_to_use")
        self.assertEqual(out["how_to_use"], server._DISCOVER_HOW_TO_USE)

    def test_guide_has_a_registration_section(self) -> None:
        guide_text = inspect.getsource(server)
        self.assertIn("VISA AGENT REGISTRATION", guide_text)
        for step in (
            "payment.visa-register-setup",
            "payment.visa-register-confirm",
            "payment.visa-register-result",
        ):
            self.assertIn(step, guide_text)

    def test_nothing_tells_the_model_registration_is_unavailable(self) -> None:
        text = (inspect.getsource(server) + (server.__doc__ or "")).lower()
        for phrase in _BLOCKING_PHRASES:
            self.assertNotIn(phrase.lower(), text)


class ConfirmCardStopTest(unittest.TestCase):
    def test_a_confirm_card_gets_the_stop_instruction(self) -> None:
        for component in (
            "payment.visa-register-confirm",
            "payment.pay-confirm",
            "payment.revoke-token-confirm",
        ):
            out = server._attach_confirm_stop(
                {
                    "cards": [
                        {
                            "component": component,
                            "actions": [{"id": "confirm"}, {"id": "cancel"}],
                        }
                    ]
                }
            )
            text = _flat(out["agent_instruction"])
            self.assertIn("STOP", text, component)
            self.assertIn("Do NOT call a confirm action in this turn", text)
            self.assertIn("往下走", text)

    def test_other_cards_get_no_instruction(self) -> None:
        for card in (
            {"component": "payment.visa-register-setup", "actions": [{"id": "submit"}]},
            {"component": "payment.method-list", "actions": [{"id": "select-method"}]},
        ):
            self.assertNotIn(
                "agent_instruction", server._attach_confirm_stop({"cards": [card]})
            )
        self.assertNotIn(
            "agent_instruction", server._attach_confirm_stop({"cards": []})
        )

    def test_act_doc_requires_show_then_wait(self) -> None:
        doc = _flat(inspect.getdoc(server.act) or "")
        self.assertIn("CONFIRM CARDS — SHOW, THEN WAIT", doc)
        self.assertIn("Never confirm in the same turn", doc)
        self.assertIn("registering a Visa agent, paying, refunding and revoking", doc)

    def test_result_attaches_the_instruction_end_to_end(self) -> None:
        # _result 里要真的挂上（不是只有函数存在）
        src = inspect.getsource(server._result)
        self.assertIn("_attach_confirm_stop(out)", src)


class FormGuidanceTest(unittest.TestCase):
    """12-28 Kiro 实测：表单卡 data 为空，模型拿不到字段只能编，还把 book / act / guide() / 卡类型说给用户听。"""

    _DETAILS = [
        {
            "key": "company_legal_name",
            "label": "公司法定名称 (company legal name)",
            "required": True,
        },
        {"key": "company_city", "label": "公司所在城市 (city)", "required": True},
        {
            "key": "company_phone",
            "label": "公司电话 (company phone)",
            "required": False,
        },
    ]

    def _card(self, **filled: str) -> dict:
        data = {"purpose": "注册只需做一次", "details": self._DETAILS, **filled}
        return {
            "cards": [
                {
                    "component": "payment.visa-register-setup",
                    "data": data,
                    "actions": [{"id": "submit"}],
                }
            ]
        }

    def test_empty_form_lists_everything_by_label(self) -> None:
        out = server._attach_form_guidance(self._card())
        self.assertEqual(
            out["ask_user_for"],
            {
                "why": "注册只需做一次",
                "required": [
                    "公司法定名称 (company legal name)",
                    "公司所在城市 (city)",
                ],
                "optional": ["公司电话 (company phone)"],
            },
        )
        text = _flat(out["agent_instruction"])
        self.assertIn("ONLY the labels", text)
        self.assertIn("Never mention tool names", text)

    def test_already_filled_fields_are_not_asked_again(self) -> None:
        out = server._attach_form_guidance(
            self._card(company_legal_name="Demo Trade Ltd")
        )
        self.assertEqual(out["ask_user_for"]["required"], ["公司所在城市 (city)"])

    def test_when_required_is_all_filled_the_card_is_read_back_and_submitted(
        self,
    ) -> None:
        out = server._attach_form_guidance(
            self._card(company_legal_name="A", company_city="B")
        )
        self.assertEqual(out["ask_user_for"]["required"], [])
        self.assertIn(
            "Everything required is already filled in", out["agent_instruction"]
        )

    def test_cards_without_details_are_untouched(self) -> None:
        out = server._attach_form_guidance(
            {"cards": [{"component": "x.form", "data": {"a": 1}, "actions": []}]}
        )
        self.assertNotIn("ask_user_for", out)
        self.assertNotIn("agent_instruction", out)

    def test_a_confirm_card_keeps_its_stop_instruction(self) -> None:
        out = server._attach_confirm_stop(
            {"cards": [{"component": "x-confirm", "actions": [{"id": "confirm"}]}]}
        )
        server._attach_form_guidance(out)
        self.assertIn("STOP", out["agent_instruction"])

    def test_every_instruction_forbids_naming_internals(self) -> None:
        for text in (
            server._FORM_NEEDS_INSTRUCTION,
            server._FORM_FILLED_INSTRUCTION,
            server._CONFIRM_STOP_INSTRUCTION,
        ):
            self.assertIn("tool names (book, act, guide", text)
            self.assertIn("payment.*", text)

    def test_tool_descriptions_carry_the_speaking_rule(self) -> None:
        for fn in (server.act, server.book):
            doc = _flat(inspect.getdoc(fn) or "")
            self.assertIn("ask_user_for", doc)
            self.assertIn("book, act, guide", doc)
        self.assertIn("ask_user_for", server.mcp.instructions or "")
        self.assertIn("TALKING TO THE USER", _flat(inspect.getdoc(server.act) or ""))

    def test_result_attaches_form_guidance(self) -> None:
        self.assertIn("_attach_form_guidance(out)", inspect.getsource(server._result))


if __name__ == "__main__":
    unittest.main()
