"""CLI entry point. The worker must be importable by macOS spawn."""

from .runner import main

if __name__ == "__main__":
    main()
