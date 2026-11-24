"""A client parses runtime descriptors from APIs older or newer than itself."""

from metatables.contracts.runtime import RuntimeContext


def test_runtime_context_ignores_fields_from_other_api_versions():
    # 0.1.18 still sent the runtime switch and hosted target fields that 0.1.19
    # removed; the nested objects stand in for fields a newer API might add.
    payload = {
        "git_source": None, "dialect": "postgresql", "paramstyle": "pyformat",
        "data_source": {"uid": "source-uid"}, "default_schema": "public",
        "runtime_switch_available": False, "runtime_switch_error": None,
        "hosted_environment_target": {"uid": "environment-uid"},
        "hosted_environment": {"uid": "environment-uid", "status": "verified", "region": "eu"},
        "credential_store": {"provider": "sdk_secrets", "status": "managed", "rotation": "daily"},
        "bootstrap": {"status": "ready", "current_revisions": [], "required_revisions": [],
                      "active": True, "can_configure": False, "operator": "workflow"},
        "transfer_limits": {"version": 1, "max_page_rows": 500, "max_stream_rows": 1},
    }
    context = RuntimeContext.model_validate(payload)
    assert context.require_data_source_uid() == "source-uid"
    assert context.hosted_environment.status == "verified"
    assert context.credential_store.provider == "sdk_secrets"
    assert context.bootstrap.status == "ready"
    assert context.transfer_limits.max_page_rows == 500
    assert "runtime_switch_available" not in context.model_dump()
