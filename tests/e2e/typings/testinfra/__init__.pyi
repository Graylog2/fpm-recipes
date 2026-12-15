# Type stubs for the parts of pytest-testinfra the suite uses. testinfra
# ships no py.typed, and the modules behind host.file(), host.service() etc.
# are looked up dynamically, so mypy can't see their attributes.

from testinfra.host import Host as Host
from testinfra.host import get_host as get_host
