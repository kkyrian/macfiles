"""Ship the committed helper requirement with source and wheel installations."""
from pathlib import Path
import re

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version, build_data):
        root = Path(self.root)
        source = root / 'helper/designated-requirement.txt'
        target = root / 'src/macfiles/data/designated-requirement.txt'
        if source.is_file():
            requirement = source.read_text().strip()
            if not re.fullmatch(r'identifier "org\.macfiles\.eventkit" and certificate leaf = H"[a-fA-F0-9]{40}"', requirement):
                raise ValueError('Invalid helper designated requirement')
            target.write_text(requirement + '\n')
