"""SceneSmith process-local network defaults.

Never changes the parent shell or other projects. Set SCENESMITH_PROXY_URL
for a different proxy, or to an empty string for direct connections.
"""

import os

_proxy = os.environ.get("SCENESMITH_PROXY_URL", "http://127.0.0.1:7897")
for _name in (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
):
    if _proxy:
        os.environ[_name] = _proxy
    else:
        os.environ.pop(_name, None)

# Blender and other local services must not pass through the external proxy.
_bypass = dict.fromkeys(
    (
        os.environ.get("NO_PROXY", "")
        + ","
        + os.environ.get("no_proxy", "")
        + ",127.0.0.1,localhost,::1,0.0.0.0"
    ).split(",")
)
for _name in ("NO_PROXY", "no_proxy"):
    os.environ[_name] = ",".join(value for value in _bypass if value)
