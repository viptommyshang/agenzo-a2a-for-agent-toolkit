"""模型视图的瘦身不能误删授权里的 ``mandates[].description``（2026-12-25 自测缺陷 D2）。

``description`` 在 ``_DEFAULT_HEAVY_KEYS`` 里是为酒店长文案设计的，递归删除所有层级；但平台把
``mandates[].description`` 当必填，被删后模型看不到它、提交时就缺这一项（422 ``Missing required field``）。
现在 ``mandates`` / ``mandate`` 子树里的 heavy key 一律保留，其它位置（酒店等）照旧删。
"""

from __future__ import annotations

import unittest

from agenzo_a2a_for_agent_toolkit.a2a import _DEFAULT_HEAVY_KEYS, _project


def _proj(value: object) -> object:
    return _project(
        value, heavy_keys=_DEFAULT_HEAVY_KEYS, mint=None, token_min_len=64, str_cap=0
    )


class MandateDescriptionKeptTest(unittest.TestCase):
    def test_mandates_items_keep_description(self) -> None:
        data = {
            "amount_cents": "1000",
            "mandates": [
                {
                    "mandate_id": "mandate-1",
                    "description": "A 店",
                    "decline_threshold_cents": 5000,
                },
                {
                    "mandate_id": "mandate-2",
                    "description": "B 店",
                    "decline_threshold_cents": 20000,
                },
            ],
        }
        out = _proj(data)
        self.assertEqual([m["description"] for m in out["mandates"]], ["A 店", "B 店"])  # type: ignore[index]

    def test_single_mandate_object_keeps_description(self) -> None:
        out = _proj({"mandate": {"mandate_id": "m1", "description": "Order at Shop A"}})
        self.assertEqual(out["mandate"]["description"], "Order at Shop A")  # type: ignore[index]

    def test_hotel_prose_is_still_dropped(self) -> None:
        out = _proj(
            {
                "description": "长文案",
                "hotel": {"intro": "x", "description": "y", "name": "Aurora"},
            }
        )
        self.assertEqual(out, {"hotel": {"name": "Aurora"}})

    def test_other_heavy_keys_under_mandates_are_kept_too(self) -> None:
        out = _proj({"mandates": [{"mandate_id": "m1", "comment": "keep"}]})
        self.assertEqual(out["mandates"][0]["comment"], "keep")  # type: ignore[index]


if __name__ == "__main__":
    unittest.main()
