import unittest
from hamyar_bot.privacy.aliases import replace_unresolved_display_aliases, restore_display_aliases


class AliasDisplayTests(unittest.TestCase):
    def test_known_alias_format_variants_restore_to_original(self):
        rows = [("[سازمان-011]", "گروه آزمایشی"), ("[شخص-001]", "فرد آزمایشی")]
        for value in ("[سازمان-011]", "سازمان 011", "[سازمان ۰۱۱]",
                      "سازمان–٠١١", "【سازمان-011】", "سازمان شماره 011",
                      "سازمان-011]", "[سازمان-011"):
            self.assertEqual(restore_display_aliases(value, rows), "گروه آزمایشی")
        self.assertEqual(restore_display_aliases("با [شخص-001] و سازمان 011", rows),
                         "با فرد آزمایشی و گروه آزمایشی")

    def test_unknown_aliases_and_number_substrings_are_not_guessed(self):
        rows = [("[سازمان-011]", "گروه آزمایشی")]
        for value in ("سازمان 012", "سازمان 0112", "سازمان 11", "پیشسازمان 011"):
            self.assertEqual(restore_display_aliases(value, rows), value)

    def test_nested_aliases_restore_all_the_way_to_the_original(self):
        rows = [("[شخص-001]", "[سازمان-011]"), ("[سازمان-011]", "گروه")]
        self.assertEqual(restore_display_aliases("[شخص-001]", rows), "گروه")

    def test_nested_aliases_preserve_surrounding_words(self):
        rows = [("[سازمان-033]", "کلاس [سازمان-011]"), ("[سازمان-011]", "گروه")]
        self.assertEqual(restore_display_aliases("[سازمان-033]", rows), "کلاس گروه")

    def test_cycles_terminate_without_guessing_a_name(self):
        rows = [("[سازمان-001]", "[سازمان-002]"), ("[سازمان-002]", "[سازمان-001]")]
        self.assertEqual(restore_display_aliases("[سازمان-001]", rows),
                         "نام اصلی قابل بازیابی نیست")

    def test_group_boundary_hides_unresolved_alias_variants(self):
        for value in ("[سازمان-001]", "سازمان ۰۰۱", "【شخص–٠١٢】"):
            self.assertEqual(
                replace_unresolved_display_aliases(value),
                "نام اصلی قابل بازیابی نیست",
            )
        self.assertEqual(replace_unresolved_display_aliases("COVID-19"), "COVID-19")


if __name__ == "__main__":
    unittest.main()
