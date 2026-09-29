"""The workflow deploys this API with development controls disabled."""

from pathlib import Path

from api.app.main import create_app
from api.app.runtime import RuntimeConfig

app = create_app(RuntimeConfig(configuration_path=Path(__file__).with_name("configuration.yaml")))
