"""Full-screen terminal app (`arx` with no arguments)."""


def run() -> None:
    from .app import run as _run
    _run()
