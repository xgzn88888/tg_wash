import asyncio
import unittest

import engine as engine_mod
import legacy_controller as lc


class StaffPoolTests(unittest.TestCase):
    def setUp(self):
        self.eng = engine_mod.WashEngine.__new__(engine_mod.WashEngine)
        self.eng.pools = {}
        self.eng.state = {}
        self.settings = {
            "withdraw_amount_min": 10,
            "withdraw_amount_max": 20,
            "intern_amount": 16,
            "deposit_amount": 180,
            "languages": ["zh", "en"],
        }

    def test_uses_pool_template_first(self):
        self.eng.pools = {"staff_withdraw_zh": ["自定义{name}提取{amount}"]}
        text = self.eng._staff_message("withdraw", self.settings)
        first = text.split("\n")[0]
        self.assertTrue(first.startswith("自定义"))
        self.assertIn("提取", first)
        self.assertNotIn("{name}", first)
        self.assertNotIn("{amount}", first)

    def test_falls_back_to_builtin_when_missing(self):
        text = self.eng._staff_message("employee", self.settings)
        self.assertIn("恭喜", text.split("\n")[0])

    def test_unknown_placeholder_kept(self):
        self.eng.pools = {"staff_employee_zh": ["{name} {nope} {deposit}"]}
        text = self.eng._staff_message("employee", self.settings)
        self.assertIn("{nope}", text.split("\n")[0])

    def test_bad_format_does_not_crash(self):
        self.eng.pools = {"staff_withdraw_zh": ["{amount:02d} {name}"]}
        text = self.eng._staff_message("withdraw", self.settings)
        self.assertIn("{amount:02d}", text)

    def test_pool_keys_excludes_staff_templates(self):
        class Eng:
            pools = {"greet": ["a"], "staff_withdraw_zh": ["b"], "staff_employee_en": ["c"]}

        old = lc.engine
        lc.engine = Eng()
        try:
            keys = lc._pool_keys()
        finally:
            lc.engine = old
        self.assertEqual(keys, {"greet"})


if __name__ == "__main__":
    unittest.main()
