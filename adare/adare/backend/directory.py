# external imports
# internal imports
# configure logging
import logging
import shutil
from pathlib import Path

log = logging.getLogger(__name__)


class Directory:
    path: Path

    def __init__(self, path: Path):
        self.path = path

    def clean(self):
        shutil.rmtree(self.path)
        log.info(f'remove directory {self.path}')
