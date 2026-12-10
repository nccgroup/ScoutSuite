import re
import time
import requests

from ScoutSuite.core.console import print_exception
from ScoutSuite.providers.utils import run_concurrently


def get_resource_group_name(id):
    return re.findall("/resourceGroups/(.*?)/", id)[0]


def _request_with_retry(method, url, headers, params=None, timeout=30, max_retries=3):
    """Execute an HTTP request with retry/backoff for throttling (429) and transient 5xx responses."""
    last_exc = None
    for attempt in range(max_retries + 1):
        try:
            resp = requests.request(method, url, headers=headers, params=params, timeout=timeout)
            if resp.status_code == 429 or resp.status_code in (500, 502, 503, 504):
                if attempt < max_retries:
                    retry_after = resp.headers.get("Retry-After")
                    try:
                        delay = max(1.0, float(retry_after)) if retry_after else float(2 ** attempt)
                    except ValueError:
                        delay = float(2 ** attempt)
                    time.sleep(min(delay, 15.0))
                    continue
            return resp
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(float(2 ** attempt))
                continue
            raise
    if last_exc:
        raise last_exc


def _get_bearer_headers(credentials, scope):
    token = credentials.get_credentials().get_token(scope)
    return {
        "Authorization": f"Bearer {token.token}",
        "Content-Type": "application/json",
    }


def _arm_url(path_or_url):
    if path_or_url.startswith("https://") or path_or_url.startswith("http://"):
        return path_or_url
    if not path_or_url.startswith("/"):
        path_or_url = "/" + path_or_url
    return f"https://management.azure.com{path_or_url}"


async def arm_get(credentials, path_or_url, params=None, timeout=30):
    """Perform a single ARM GET call and return (payload_dict_or_None, error_dict_or_None)."""
    def _do():
        try:
            headers = _get_bearer_headers(credentials, "https://management.core.windows.net/.default")
            resp = _request_with_retry("GET", _arm_url(path_or_url), headers, params=params, timeout=timeout)
            if resp.status_code == 200:
                return resp.json(), None
            if resp.status_code == 404:
                return None, {"status_code": 404, "code": "NotFound", "message": resp.text[:300]}
            if resp.status_code in (401, 403):
                return None, {"status_code": resp.status_code, "code": "Forbidden", "message": resp.text[:300]}
            return None, {"status_code": resp.status_code, "code": "HttpError", "message": resp.text[:300]}
        except Exception as exc:
            return None, {"status_code": None, "code": "Exception", "message": str(exc)}

    return await run_concurrently(_do)


async def arm_get_paginated(credentials, path_or_url, params=None, timeout=30):
    """Perform a paginated ARM GET call following nextLink and return (items_list, error_dict_or_None)."""
    def _do():
        items = []
        url = _arm_url(path_or_url)
        first = True
        try:
            headers = _get_bearer_headers(credentials, "https://management.core.windows.net/.default")
            while url:
                resp = _request_with_retry(
                    "GET", url, headers, params=params if first else None, timeout=timeout
                )
                first = False
                if resp.status_code == 200:
                    body = resp.json() or {}
                    items.extend(body.get("value", []))
                    url = body.get("nextLink") or body.get("@odata.nextLink")
                elif resp.status_code == 404:
                    return [], {"status_code": 404, "code": "NotFound", "message": resp.text[:300]}
                elif resp.status_code in (401, 403):
                    return [], {"status_code": resp.status_code, "code": "Forbidden", "message": resp.text[:300]}
                else:
                    return [], {"status_code": resp.status_code, "code": "HttpError", "message": resp.text[:300]}
            return items, None
        except Exception as exc:
            return [], {"status_code": None, "code": "Exception", "message": str(exc)}

    return await run_concurrently(_do)


async def graph_get(credentials, resource, api_version="v1.0", timeout=30):
    """Perform a Microsoft Graph GET call and return (payload_dict_or_None, error_dict_or_None)."""
    def _do():
        try:
            headers = _get_bearer_headers(credentials, "https://graph.microsoft.com/.default")
            url = (
                resource
                if resource.startswith("https://")
                else f"https://graph.microsoft.com/{api_version}/{resource.lstrip('/')}"
            )
            resp = _request_with_retry("GET", url, headers, timeout=timeout)
            if resp.status_code == 200:
                return resp.json(), None
            if resp.status_code == 404:
                return None, {"status_code": 404, "code": "NotFound", "message": resp.text[:300]}
            if resp.status_code in (401, 403):
                return None, {"status_code": resp.status_code, "code": "Forbidden", "message": resp.text[:300]}
            return None, {"status_code": resp.status_code, "code": "HttpError", "message": resp.text[:300]}
        except Exception as exc:
            return None, {"status_code": None, "code": "Exception", "message": str(exc)}

    return await run_concurrently(_do)


async def graph_get_paginated(credentials, resource, api_version="v1.0", timeout=30):
    """Perform a paginated Microsoft Graph GET call and return (items_list, error_dict_or_None)."""
    def _do():
        items = []
        url = (
            resource
            if resource.startswith("https://")
            else f"https://graph.microsoft.com/{api_version}/{resource.lstrip('/')}"
        )
        try:
            headers = _get_bearer_headers(credentials, "https://graph.microsoft.com/.default")
            while url:
                resp = _request_with_retry("GET", url, headers, timeout=timeout)
                if resp.status_code == 200:
                    body = resp.json() or {}
                    items.extend(body.get("value", []))
                    url = body.get("@odata.nextLink")
                elif resp.status_code == 404:
                    return [], {"status_code": 404, "code": "NotFound", "message": resp.text[:300]}
                elif resp.status_code in (401, 403):
                    return [], {"status_code": resp.status_code, "code": "Forbidden", "message": resp.text[:300]}
                else:
                    return [], {"status_code": resp.status_code, "code": "HttpError", "message": resp.text[:300]}
            return items, None
        except Exception as exc:
            return [], {"status_code": None, "code": "Exception", "message": str(exc)}

    return await run_concurrently(_do)


async def keyvault_dataplane_get(credentials, vault_uri, path, api_version="7.4", timeout=15):
    """Query a single Azure Key Vault data-plane object safely."""
    def _do():
        base = vault_uri.rstrip("/")
        sep = "&" if "?" in path else "?"
        url = f"{base}/{path.lstrip('/')}{sep}api-version={api_version}"
        try:
            headers = _get_bearer_headers(credentials, "https://vault.azure.net/.default")
            resp = _request_with_retry("GET", url, headers, timeout=timeout, max_retries=1)
            if resp.status_code == 200:
                return resp.json(), None
            if resp.status_code in (401, 403):
                return None, {"status_code": resp.status_code, "code": "Forbidden", "message": resp.text[:300]}
            if resp.status_code == 404:
                return None, {"status_code": 404, "code": "NotFound", "message": resp.text[:300]}
            return None, {"status_code": resp.status_code, "code": "HttpError", "message": resp.text[:300]}
        except Exception as exc:
            return None, {"status_code": None, "code": "Exception", "message": str(exc)}

    return await run_concurrently(_do)


async def keyvault_dataplane_get_paginated(credentials, vault_uri, path, api_version="7.4", timeout=15):
    """Query Azure Key Vault data plane safely, surfacing RBAC/firewall errors explicitly."""
    def _do():
        items = []
        base = vault_uri.rstrip("/")
        sep = "&" if "?" in path else "?"
        url = f"{base}/{path.lstrip('/')}{sep}api-version={api_version}"
        try:
            headers = _get_bearer_headers(credentials, "https://vault.azure.net/.default")
            while url:
                resp = _request_with_retry("GET", url, headers, timeout=timeout, max_retries=1)
                if resp.status_code == 200:
                    body = resp.json() or {}
                    items.extend(body.get("value", []))
                    url = body.get("nextLink")
                elif resp.status_code in (401, 403):
                    return [], {"status_code": resp.status_code, "code": "Forbidden", "message": resp.text[:300]}
                elif resp.status_code == 404:
                    return [], {"status_code": 404, "code": "NotFound", "message": resp.text[:300]}
                else:
                    return [], {"status_code": resp.status_code, "code": "HttpError", "message": resp.text[:300]}
            return items, None
        except Exception as exc:
            print_exception(f"Failed Key Vault data-plane query {url}: {exc}")
            return [], {"status_code": None, "code": "Exception", "message": str(exc)}

    return await run_concurrently(_do)
