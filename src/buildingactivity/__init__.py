"""BuildingActivity API v1 clients: the `buildingactivity` command line tool and the
`buildingactivity-mcp` MCP server. Both are thin HTTP clients of https://api.buildingactivity.com."""
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _package_version

try:
    __version__ = _package_version("buildingactivity")
except PackageNotFoundError:  # a checkout that was never installed
    __version__ = "0.0.0+unknown"
