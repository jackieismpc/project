__all__ = ["GelInspector"]


def __getattr__(name):
    if name == "GelInspector":
        from .inspector import GelInspector

        return GelInspector
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
