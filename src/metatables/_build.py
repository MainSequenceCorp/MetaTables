"""Bundle the authoritative API workflow; client skills are ordinary package data."""

import shutil
from pathlib import Path

from setuptools.command.build_py import build_py


class BuildPy(build_py):
    def run(self):
        if not self.editable_mode:
            # Earlier releases staged generic packages and generated skill
            # references here. A build reusing that directory must not copy
            # them into the namespaced wheel.
            for name in ("api", "examples", "metatables/_client_skills"):
                stale = Path(self.build_lib) / name
                if stale.is_dir():
                    shutil.rmtree(stale)
        super().run()
        # Editable clients read the workflow from their source tree.
        # Setuptools deliberately does not populate build_lib in this mode.
        if self.editable_mode:
            return
        target = Path(self.build_lib) / "metatables" / "_api_workflow.yaml"
        self.copy_file(".mainsequence/workflows/metatables-api.yaml", str(target))

    def get_outputs(self, include_bytecode=True):
        if self.editable_mode:
            return super().get_outputs(include_bytecode)
        return [*super().get_outputs(include_bytecode),
                str(Path(self.build_lib) / "metatables" / "_api_workflow.yaml")]
