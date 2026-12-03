import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.check_test_layout import check_test_layout


class TestCheckTestLayout(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.create_files("tests/__init__.py")

    def create_files(self, *relative_paths: str) -> None:
        for relative_path in relative_paths:
            path = self.root / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def test_accepts_matching_package_and_script_paths(self) -> None:
        self.create_files(
            "src/quant_lab/example/reader.py",
            "scripts/example/reader.py",
            "tests/example/__init__.py",
            "tests/example/test_reader.py",
            "tests/scripts/__init__.py",
            "tests/scripts/example/__init__.py",
            "tests/scripts/example/test_reader.py",
        )

        self.assertEqual(check_test_layout(self.root), [])

    def test_reports_expected_paths_within_each_source_tree(self) -> None:
        self.create_files(
            "src/quant_lab/package_tools/reader.py",
            "scripts/script_tools/reader.py",
            "tests/test_reader.py",
            "tests/scripts/__init__.py",
            "tests/scripts/test_reader.py",
        )

        self.assertCountEqual(
            check_test_layout(self.root),
            [
                "tests/test_reader.py: expected tests/package_tools/test_reader.py",
                "tests/scripts/test_reader.py: expected tests/scripts/script_tools/test_reader.py",
            ],
        )

    def test_rejects_modules_found_only_in_the_other_source_tree(self) -> None:
        self.create_files(
            "src/quant_lab/package_reader.py",
            "scripts/script_reader.py",
            "tests/test_script_reader.py",
            "tests/scripts/__init__.py",
            "tests/scripts/test_package_reader.py",
        )

        self.assertCountEqual(
            check_test_layout(self.root),
            [
                "tests/test_script_reader.py: no matching module under src/quant_lab. "
                "Use the corresponding module name and path.",
                "tests/scripts/test_package_reader.py: no matching module under scripts. "
                "Use the corresponding module name and path.",
            ],
        )

    def test_accepts_integration_test_without_a_source_module(self) -> None:
        self.create_files(
            "tests/integration/__init__.py",
            "tests/integration/scenarios/__init__.py",
            "tests/integration/scenarios/test_workflow.py",
        )

        self.assertEqual(check_test_layout(self.root), [])

    def test_requires_init_files_for_integration_test_discovery(self) -> None:
        self.create_files("tests/integration/scenarios/test_workflow.py")

        self.assertCountEqual(
            check_test_layout(self.root),
            [
                "tests/integration/__init__.py: required for unittest discovery",
                "tests/integration/scenarios/__init__.py: required for unittest discovery",
            ],
        )
