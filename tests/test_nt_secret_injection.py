import ast
import unittest
from pathlib import Path

from scripts.inject_nt_secrets import inject_nt_defaults


class NotionSecretInjectionTests(unittest.TestCase):
    def test_inject_nt_defaults_preserves_values_in_application_source(self):
        source_path = (
            Path(__file__).resolve().parents[1]
            / "query_tool"
            / "utils"
            / "nt_sn.py"
        )
        source = source_path.read_text(encoding="utf-8")
        values = {
            "NT_TOKEN": "token with ' quote",
            "NT_DBID": "db-id",
            "NT_CFID": "config-id",
        }

        injected_source = inject_nt_defaults(source, values)
        module = ast.parse(injected_source)
        defaults_assignment = next(
            node
            for node in module.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "_NT_DEFAULTS"
                for target in node.targets
            )
        )

        self.assertEqual(ast.literal_eval(defaults_assignment.value), values)

    def test_inject_nt_defaults_requires_all_three_values(self):
        source_path = (
            Path(__file__).resolve().parents[1]
            / "query_tool"
            / "utils"
            / "nt_sn.py"
        )
        source = source_path.read_text(encoding="utf-8")
        values = {"NT_TOKEN": "token", "NT_DBID": "", "NT_CFID": "config-id"}

        with self.assertRaisesRegex(ValueError, "NT_DBID"):
            inject_nt_defaults(source, values)


if __name__ == "__main__":
    unittest.main()
