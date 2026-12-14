"""Enable `python -m ach` execution."""
from .cli import configure_stdio, main

if __name__ == "__main__":
    configure_stdio()
    raise SystemExit(main())
