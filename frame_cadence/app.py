from pathlib import Path

from .canvases import Canvases
from .canvas_execution import CanvasExecution
from .canvas_packages import CanvasPackages
from .conversations import Conversations
from .catalog import Catalog
from .credentials import WindowsCredentials
from .muse import MuseProvider
from .new_providers import ADAPTERS
from .provider import FalProvider
from .results import save_outputs
from .store import Store
from .tasks import Tasks
from .workflows import Workflows


class Application:
    def __init__(self, data_path, *, credentials=None, provider=None, download=save_outputs):
        directory = Path(data_path)
        directory.mkdir(parents=True, exist_ok=True)
        self.store = Store(directory / "cadence.sqlite3")
        if credentials is None:
            credentials = WindowsCredentials()
        if provider is None:
            provider = FalProvider(credentials)
        adapters = {name: adapter(credentials, directory) for name, adapter in ADAPTERS.items()}
        self.catalog = Catalog(self.store, credentials, provider, MuseProvider(credentials), adapters)
        self.tasks = Tasks(self.store, self.catalog, download)
        self.canvases = Canvases(self.store, self.tasks.reference_directory)
        self.canvas_execution = CanvasExecution(self.store, self.canvases, self.tasks)
        self.canvases.execution = self.canvas_execution
        self.canvas_packages = CanvasPackages(self.store, self.canvases, self.tasks)
        self.conversations = Conversations(self.store, self.tasks)
        self.workflows = Workflows(self.store, self.canvases, self.tasks, credentials)

