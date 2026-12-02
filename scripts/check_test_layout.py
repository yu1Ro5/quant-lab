import sys
from collections import defaultdict
from pathlib import Path


def expected_test_paths(source_root: Path, test_root: Path) -> dict[str, set[str]]:
    expected_by_name: dict[str, set[str]] = defaultdict(set)
    for source in source_root.rglob("*.py"):
        relative = source.relative_to(source_root)
        test_name = f"test_{relative.name}"
        expected_by_name[test_name].add((test_root / relative.with_name(test_name)).as_posix())
    return expected_by_name


def check_test_layout(root: Path) -> list[str]:
    integration_root = Path("tests/integration")
    script_test_root = Path("tests/scripts")
    package_source = Path("src/quant_lab")
    script_source = Path("scripts")
    expected_by_source = {
        package_source: expected_test_paths(root / package_source, Path("tests")),
        script_source: expected_test_paths(root / script_source, script_test_root),
    }

    errors = []
    test_packages: set[Path] = set()
    for test in sorted((root / "tests").rglob("test*.py")):
        if not test.is_file():
            continue
        relative_test = test.relative_to(root)
        test_path = relative_test.as_posix()
        test_packages.update(relative_test.parents[:-1])
        if relative_test.is_relative_to(integration_root):
            continue

        source = script_source if relative_test.is_relative_to(script_test_root) else package_source
        expected = expected_by_source[source].get(test.name, set())
        if test_path in expected:
            continue
        if expected:
            errors.append(f"{test_path}: expected {' or '.join(sorted(expected))}")
        else:
            errors.append(
                f"{test_path}: no matching module under {source.as_posix()}. "
                "Use the corresponding module name and path."
            )

    for package in sorted(test_packages):
        init = package / "__init__.py"
        if not (root / init).is_file():
            errors.append(f"{init.as_posix()}: required for unittest discovery")
    return errors


if __name__ == "__main__":
    errors = check_test_layout(Path(__file__).resolve().parents[1])
    if errors:
        print("\n".join(errors), file=sys.stderr)
        sys.exit(1)
    print("Test layout check passed.")
