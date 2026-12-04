import importlib.metadata

try:
    __version__ = importlib.metadata.version("warden")
except importlib.metadata.PackageNotFoundError:
    # Running from a checkout where `make install` was never run.
    __version__ = ""
