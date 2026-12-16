"""conflusync: two-way sync between Confluence pages and local Markdown files."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("conflusync")
except PackageNotFoundError:  # pragma: no cover - running from a source checkout
    __version__ = "0.0.0"
