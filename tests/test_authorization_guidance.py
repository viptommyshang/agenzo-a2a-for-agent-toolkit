"""授权类请求（只用一次 / 以后多次 / 按商店限额 / 再取 / 扣款 / 撤销）的工具说明：

调用方模型只看工具说明决定怎么调。这里锁住：说明里讲清三种授权、要求走 ``book(用户原话)``，
并且不再把令牌写死成 REUSABLE、不让模型对授权类说法先追问用途。只检查说明文字，不改参数契约。
"""

from __future__ import annotations

import inspect
import unittest

from agenzo_a2a_for_agent_toolkit import server


class AuthorizationGuidanceTest(unittest.TestCase):
    def test_start_token_creation_points_authorizations_to_book(self) -> None:
        doc = inspect.getdoc(server.start_token_creation) or ""
        self.assertIn("NOT FOR AUTHORIZATIONS", doc)
        self.assertIn("book(<the user's words", doc)
        for kind in ("ONE-TIME", "SEVERAL TIMES", "SEPARATE LIMIT PER STORE"):
            self.assertIn(kind, doc)
        self.assertIn("MORE AMOUNTS", doc)
        self.assertIn("revoke authorization", doc)
        self.assertIn("charge token", doc)

    def test_token_is_no_longer_described_as_always_reusable(self) -> None:
        self.assertNotIn("REUSABLE", inspect.getdoc(server.start_token_creation) or "")
        self.assertNotIn("REUSABLE", server.__doc__ or "")

    def test_purpose_question_is_scoped_to_plain_token_requests(self) -> None:
        doc = inspect.getdoc(server.start_token_creation) or ""
        self.assertIn("said NOTHING about what it is for", doc)
        self.assertIn(
            "ASK the user first", doc
        )  # 纯「生成网络令牌」没说用途时仍要问（Henry 的两步规则）

    def test_book_and_guide_cover_the_authorization_phrases(self) -> None:
        book_doc = inspect.getdoc(server.book) or ""
        self.assertIn("just this once", book_doc)
        self.assertIn("Revoke authorization ptk_abc", book_doc)
        self.assertIn("PAYMENT AUTHORIZATIONS", server._GUIDE_GENERIC)
        self.assertIn("never ask which kind", server._GUIDE_GENERIC)

    def test_order_description_is_taken_from_the_users_words_not_asked(self) -> None:
        """Visa 授权缺 order_description 时服务端不建令牌（2026-12-25 Henry 实测）：说明里要写清调用方自己从原话取。"""
        doc = inspect.getdoc(server.start_token_creation) or ""
        self.assertIn("ORDER_DESCRIPTION IS REQUIRED FOR A VISA CARD", doc)
        self.assertIn("do not ask the user for it", doc)
        self.assertIn('"Missing: order_description', doc)
        self.assertIn("resend", doc)
        guide = server._GUIDE_GENERIC.split("PAYMENT AUTHORIZATIONS", 1)[1].split(
            "CARD MANAGEMENT", 1
        )[0]
        self.assertIn("ALWAYS add", guide)
        self.assertIn("order_description", guide)
        self.assertIn("never ask the user for it", guide)

    def test_mandate_types_draw_field_name_and_which_authorization_rules(self) -> None:
        """自测缺陷 D1 / D3 / 6②：每项类型、draw 字段叫 mandate_id、授权不明确时列出来让用户选。"""
        doc = inspect.getdoc(server.start_token_creation) or ""
        guide = server._GUIDE_GENERIC.split("PAYMENT AUTHORIZATIONS", 1)[1].split(
            "CARD MANAGEMENT", 1
        )[0]
        for text in (doc, guide):
            self.assertIn("INTEGER", text)
            self.assertIn("STRING of digits", text)
            self.assertIn(
                "NOT `order_mandate_id`"
                if text is guide
                else "NOT ``order_mandate_id``",
                text,
            )
            self.assertIn("do NOT pick", text)
            self.assertIn("even if an older one exists", text)
            self.assertIn("other topics in between is NOT", " ".join(text.split()))
        self.assertIn("``mandate_id`` + ``description``", doc)

    def test_no_jargon_is_told_to_the_user(self) -> None:
        guide = server._GUIDE_GENERIC.split("PAYMENT AUTHORIZATIONS", 1)[1].split(
            "CARD MANAGEMENT", 1
        )[0]
        self.assertIn("do not say", guide)
        self.assertIn("mandate, usage, idempotency, MCC", guide)


if __name__ == "__main__":
    unittest.main()
