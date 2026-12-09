"""Check direct imports in shared strategies without loading project modules."""

import ast
import sys
from importlib.util import resolve_name
from pathlib import Path

SRC = Path("src")
STRATEGIES = SRC / "quant_lab" / "strategies"
FORBIDDEN = {
    "futu",
    "moomoo",
    "webull",
    "yfinance",
    "quant_lab.backtest",
    "quant_lab.integrations",
    "quant_lab.live",
}


def forbidden(module: str) -> bool:
    if module.startswith("src.quant_lab."):
        module = module.removeprefix("src.")
    return any(module == root or module.startswith(root + ".") for root in FORBIDDEN)


def check_file(path: Path) -> list[str]:
    package = ".".join(path.parent.relative_to(SRC).parts)
    tree = ast.parse(path.read_bytes(), filename=str(path))
    errors = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            if forbidden(base):
                targets = [base]
            else:
                targets = [f"{base}.{alias.name}" for alias in node.names]
        else:
            continue
        for target in targets:
            if forbidden(target):
                errors.append(f"{path}:{node.lineno}: forbidden strategy import: {target}")
    return errors


def main() -> int:
    if not STRATEGIES.is_dir():
        print(f"Missing strategy directory: {STRATEGIES}", file=sys.stderr)
        return 1
    errors = []
    for path in sorted(STRATEGIES.rglob("*.py")):
        try:
            errors.extend(check_file(path))
        except (OSError, SyntaxError, ImportError) as exc:
            errors.append(f"{path}: {exc}")
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
