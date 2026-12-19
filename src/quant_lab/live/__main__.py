if __name__ == "__main__":
    try:
        from .cli import main

        raise SystemExit(main())
    except ImportError as exc:
        raise SystemExit(
            f"FAIL dependency={exc.name} Run uv sync --locked --python 3.14"
        ) from None
