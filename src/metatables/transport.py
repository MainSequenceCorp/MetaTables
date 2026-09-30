"""Use SDK-issued release access without replacing the platform session."""

import os
import threading
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

import requests

from .endpoint import ApiResolutionError, _release_access, _validate_url, resolve_api_endpoint

_lock = threading.RLock()
_credentials = WeakKeyDictionary()
_sessions = threading.local()


def _after_fork():
    global _lock, _credentials, _sessions
    _lock = threading.RLock()
    _credentials = WeakKeyDictionary()
    _sessions = threading.local()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def remember_release_access(endpoint, access):
    from mainsequence.client.utils import SessionJWTAuthProvider

    if (access.get("mode") != "token" or not isinstance(access.get("token"), str)
            or not access["token"].strip()):
        raise ApiResolutionError("The SDK returned no usable access credential for the MetaTables release.")
    if _validate_url(access["rpc_url"]) != endpoint.url:
        raise ApiResolutionError("The deployment endpoint changed; reset API discovery before starting a new operation.")
    with _lock:
        # The SDK owns Bearer formatting. Empty refresh_token deliberately keeps
        # this release credential independent of the platform refresh credential.
        _credentials[endpoint] = SessionJWTAuthProvider(access_token=access["token"], refresh_token="")


class ApiLoaders:
    @property
    def auth_headers(self):
        return self.refresh_headers()

    def refresh_headers(self, force=False, session=None):
        from mainsequence.client import ResourceRelease
        from mainsequence.client.utils import AuthError, loaders

        endpoint = resolve_api_endpoint()
        target = urlsplit(endpoint.url)
        if os.environ.get("METATABLES_LOCAL_TOKEN") and target.scheme == "http" and target.hostname == "127.0.0.1":
            # Local admission is owned by the launcher's private token. The API
            # already resolved the developer's SDK identity during startup.
            return {}
        if endpoint.release_uid is None:
            return loaders.refresh_headers(force=force, session=session)
        with _lock:
            if force or endpoint not in _credentials:
                release = ResourceRelease(uid=endpoint.release_uid, release_kind="fastapi")
                try:
                    remember_release_access(endpoint, _release_access(release))
                except ApiResolutionError as exc:
                    # Let the SDK stop its single credential-refresh attempt;
                    # this is not a transport failure to retry repeatedly.
                    raise AuthError(str(exc)) from exc
            return _credentials[endpoint].get_headers()


api_loaders = ApiLoaders()


def release_session():
    # Keep release Bearer headers out of the SDK's shared platform session and
    # keep concurrently executing client requests from changing each other's headers.
    if not hasattr(_sessions, "session"):
        _sessions.session = requests.Session()
    return _sessions.session
