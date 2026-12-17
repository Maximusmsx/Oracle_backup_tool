import unittest

from path_replacements import apply_replacements, parse_rule_lines, replace_text, rules_to_lines


class PathReplacementTests(unittest.TestCase):
    def test_exact_prefix_and_case_insensitive_match(self):
        rules = [{"from": "C:\\Users\\admin\\Cloud\\", "to": "G:\\Cloud\\"}]
        self.assertEqual(
            replace_text("C:\\Users\\admin\\Cloud\\sql\\case.sql", rules),
            "G:\\Cloud\\sql\\case.sql")
        self.assertEqual(
            replace_text("c:\\users\\admin\\cloud\\sql\\case.sql", rules),
            "G:\\Cloud\\sql\\case.sql")

    def test_longest_rule_wins_and_replacement_does_not_cascade(self):
        rules = [
            {"from": "C:\\", "to": "D:\\"},
            {"from": "C:\\Users\\", "to": "C:\\Moved\\"},
            {"from": "C:\\Moved\\", "to": "G:\\Moved\\"},
        ]
        self.assertEqual(replace_text("c:\\users\\a.sql", rules), "C:\\Moved\\a.sql")

    def test_recursive_values_change_but_dict_keys_do_not(self):
        rules = [{"from": "C:\\Cloud\\", "to": "G:\\Cloud\\"}]
        data = {"profile": {"path": "C:\\Cloud\\a.sql"}, "C:\\Cloud\\key": "value"}
        changed = apply_replacements(data, rules)
        self.assertEqual(changed["profile"]["path"], "G:\\Cloud\\a.sql")
        self.assertIn("C:\\Cloud\\key", changed)
        self.assertEqual(data["profile"]["path"], "C:\\Cloud\\a.sql")

    def test_rule_lines_round_trip_and_validation(self):
        rules, errors = parse_rule_lines("C:\\Cloud => G:\\Cloud\n\nD:\\Data => E:\\Data")
        self.assertEqual(errors, [])
        self.assertEqual(rules_to_lines(rules).splitlines(), [
            "C:\\Cloud => G:\\Cloud",
            "D:\\Data => E:\\Data",
        ])
        _rules, errors = parse_rule_lines("missing separator\nC:\\A =>")
        self.assertEqual(len(errors), 2)


if __name__ == "__main__":
    unittest.main()
