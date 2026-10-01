"""Bundle the authoritative API workflow and portable client skills."""

import runpy
import shutil
from pathlib import Path

from setuptools.command.build_py import build_py


class BuildPy(build_py):
    def run(self):
        if not self.editable_mode:
            # Earlier releases staged generic packages here. A build reusing
            # that directory must not copy them into the namespaced wheel.
            for name in ("api", "examples"):
                stale = Path(self.build_lib) / name
                if stale.is_dir():
                    shutil.rmtree(stale)
        super().run()
        # Editable clients read the workflow and skills from their source tree.
        # Setuptools deliberately does not populate build_lib in this mode.
        if self.editable_mode:
            return
        target = Path(self.build_lib) / "metatables" / "_api_workflow.yaml"
        self.copy_file(".mainsequence/workflows/metatables-api.yaml", str(target))
        bundle = Path(self.build_lib) / "metatables" / "_client_skills"
        if bundle.exists():
            shutil.rmtree(bundle)
        builder = runpy.run_path("src/metatables/_skill_bundle.py")["build_client_skill_bundle"]
        builder(Path.cwd(), bundle)

    def get_outputs(self, include_bytecode=True):
        if self.editable_mode:
            return super().get_outputs(include_bytecode)
        return [*super().get_outputs(include_bytecode),
                str(Path(self.build_lib) / "metatables" / "_api_workflow.yaml"),
                *(str(path) for path in (Path(self.build_lib) / "metatables" / "_client_skills").rglob("*") if path.is_file())]
