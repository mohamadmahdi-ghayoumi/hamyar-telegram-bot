import unittest
from unittest.mock import Mock

from hamyar_bot.ai.summarization import summary_source_chunks, unified_summary


def format_source(rows):
    return "\n\n".join(f"date: {date}\nsender: {sender}\nbody: {body}"
                       for date, sender, body in rows)


class SummaryPipelineTests(unittest.TestCase):
    def test_short_input_has_one_call(self):
        generate = Mock(return_value="final")
        self.assertEqual(unified_summary([("d", "s", "short")], 100,
                                        format_source, "prompt", generate), "final")
        self.assertEqual(generate.call_count, 1)
        self.assertTrue(generate.call_args.kwargs["restore_output"])

    def test_reports_are_not_split_when_they_fit(self):
        rows = [("day1", "reporter1", "first event"),
                ("day2", "reporter2", "second event")]
        chunks = summary_source_chunks(rows, 9, format_source)
        self.assertEqual(chunks, [format_source([row]) for row in rows])

    def test_oversized_reports_keep_metadata_and_continuation(self):
        rows = [("day1", "reporter1", " ".join(f"word{i}" for i in range(40)))]
        chunks = summary_source_chunks(rows, 22, format_source)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all("day1" in c and "reporter1" in c for c in chunks))
        self.assertTrue(all("ادامهٔ همان گزارش" in c for c in chunks))
        for i in range(40):
            self.assertEqual(sum(c.split().count(f"word{i}") for c in chunks), 1)

    def test_long_input_returns_merge_not_joined_partials(self):
        generate = Mock(side_effect=["partial A", "partial B", "ONE FINAL"])
        rows = [("d1", "s1", "event one"), ("d2", "s2", "event two")]
        result = unified_summary(rows, 9, format_source, "prompt", generate)
        self.assertEqual(result, "ONE FINAL")
        final = generate.call_args
        self.assertIn("partial A", final.args[0])
        self.assertIn("partial B", final.args[0])
        self.assertIn("هر عنوان را فقط یک بار", final.args[0])
        self.assertEqual([c.kwargs["restore_output"] for c in generate.call_args_list],
                         [False, False, True])

    def test_many_partials_reduce_without_losing_any_branch(self):
        def generate(content, **kwargs):
            if "یادداشت میانیِ مستند" in content:
                return content.split("body: ", 1)[1]
            return content.split("حدس نزن.\n", 1)[1]
        rows = [(f"d{i}", "s", f"EVENT{i}") for i in range(7)]
        result = unified_summary(rows, 7, format_source, "prompt", generate)
        for i in range(7):
            self.assertIn(f"EVENT{i}", result)


if __name__ == "__main__":
    unittest.main()
