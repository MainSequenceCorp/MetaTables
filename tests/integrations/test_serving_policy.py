"""The platform's per-replica request policy matches the pod's own sizing (ADR 0022)."""

from pathlib import Path

import yaml

from metatables.analyst import analysis

ROOT = Path(__file__).resolve().parents[2]


def test_the_platform_sends_a_pod_no_more_requests_than_it_serves_and_waits_for_every_tool():
    workflow = yaml.safe_load((ROOT / ".mainsequence/workflows/metatables-api.yaml").read_text())
    [api] = [row for row in workflow["resources"] if row["key"] == "metatables"]
    spec = api["spec"]
    configuration = yaml.safe_load(
        (ROOT / "src/metatables/api/metatables/configuration.yaml").read_text()
    )
    # A pod runs serving.concurrency requests at once; the platform must not send more.
    assert spec["container_concurrency"] == configuration["serving"]["concurrency"]
    # Never overwrite the Environment's floor from this shared workflow.
    assert "min_scale" not in spec
    assert spec["max_scale"] == 10
    # The release's request timeout must outlast every tool's declared limit.
    assert spec["timeout_seconds"] >= max(tool.timeout_seconds for tool in analysis.TOOLS)
