"""The workflow deploys this API with development controls disabled."""

from pathlib import Path

from metatables.api.app.main import create_app
from metatables.api.app.runtime import RuntimeConfig

app = create_app(RuntimeConfig(local_mode=False, configuration_path=Path(__file__).with_name("configuration.yaml")))
