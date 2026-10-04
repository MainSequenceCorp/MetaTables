"""The workflow deploys this API with development controls disabled."""

from pathlib import Path

from mainsequence.server.fastapi import install_request_identity

from metatables.api.app.main import create_app
from metatables.api.app.runtime import RuntimeConfig

app = create_app(RuntimeConfig(local_mode=False, configuration_path=Path(__file__).with_name("configuration.yaml")))
# The platform's FastAPI launcher serves only an app that installed the SDK's
# request identity. Its middleware rejects a request without a valid caller
# assertion before any route runs; the API's own boundary then verifies the same
# assertion again to admit the caller.
install_request_identity(app)
