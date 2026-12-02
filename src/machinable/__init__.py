"""machinable."""

__all__ = [
    "Interface",
    "Data",
    "PlainConfig",
    "Widget",
    "Inference",
    "Figure",
    "Execution",
    "Project",
    "Storage",
    "Transport",
    "Index",
    "Scope",
    "Discovery",
    "get",
    "from_cli",
    "Field",
    "import_ref",
    "resolve_ref",
    "result",
]
__doc__ = """A modular system for machinable research code"""

from importlib.metadata import PackageNotFoundError, version

from machinable.cli import from_cli
from machinable.config import Field, import_ref, resolve_ref
from machinable.data import Data
from machinable.discovery import Discovery
from machinable.execution import Execution
from machinable.figure import Figure
from machinable.index import Index
from machinable.inference import Inference
from machinable.interface import Interface
from machinable.plain import PlainConfig
from machinable.project import Project
from machinable.query import Query
from machinable.results import result
from machinable.scope import Scope
from machinable.storage import Storage
from machinable.transport import Transport
from machinable.widget import Widget


def get_version() -> str:
    try:
        return version(__name__)
    except PackageNotFoundError:  # pragma: no cover
        return "unknown"


__version__: str = get_version()

get = Query()
