from pathlib import Path

from .catalog import Catalog
from .credentials import WindowsCredentials
from .muse import MuseProvider
from .provider import FalProvider
from .results import save_outputs
from .store import Store
from .tasks import Tasks


class Application:
    def __init__(self, data_path, *, credentials=None, provider=None, download=save_outputs):
        directory = Path(data_path)
        directory.mkdir(parents=True, exist_ok=True)
        self.store = Store(directory / "cadence.sqlite3")
        if credentials is None:
            credentials = WindowsCredentials()
        if provider is None:
            provider = FalProvider(credentials)
        self.catalog = Catalog(self.store, credentials, provider, MuseProvider(credentials))
        self.tasks = Tasks(self.store, self.catalog, download)

