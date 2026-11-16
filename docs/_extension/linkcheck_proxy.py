"""Use the shared link-check-proxy to avoid re-checking external links in CI.

See https://link-check-proxy.carreau.workers.dev for what the service is.
It keeps a public cache of link statuses so that many CI jobs do not hit the
same remote servers over and over.

This extension only does something for the ``linkcheck`` builder, and only
when ``LINKCHECK_PROXY`` is set in the environment:

``LINKCHECK_PROXY=snapshot``
    Download the *public* snapshot (no credentials) and skip the local check
    of every link that the proxy reports as freshly OK. Everything else
    (unknown, stale, failing, redirected, or with an anchor to verify) is
    still checked locally as usual. Used on pull requests.

``LINKCHECK_PROXY=submit``
    Send all external links to the proxy with a GitHub Actions OIDC token so
    that it starts tracking them, then skip the local check altogether. Used
    on ``main``. This needs ``permissions: id-token: write`` and a repository
    allowed by the proxy (``config/github-oidc.json`` in its repository).

Whatever happens, a proxy failure never fails the build: we warn and fall back
to the regular local check. Note that all submitted URLs become public.
"""

import json
import os
import re
import time
import urllib.parse
import urllib.request

from typing import Any, Dict, Iterable, List, Optional

from sphinx.application import Sphinx
from sphinx.util import logging


logger = logging.getLogger(__name__)

DEFAULT_URL = "https://link-check-proxy.carreau.workers.dev"
AUDIENCE = "link-check-proxy"
BATCH_SIZE = 1000  # maximum number of URLs per /v1/check request
TIMEOUT = 30


def _request(url: str, data: Optional[dict] = None, token: Optional[str] = None) -> Any:
    """Make a (JSON) request and decode the JSON answer."""
    headers = {"User-Agent": "pydata-sphinx-theme-docs linkcheck_proxy"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
        return json.load(response)


def normalize(uri: str) -> str:
    """Approximate the proxy's normalization (WHATWG URL, no fragment)."""
    parts = urllib.parse.urlsplit(uri)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower().replace(".:", ":")
    if netloc.endswith("."):
        netloc = netloc[:-1]
    for default in (("http", ":80"), ("https", ":443")):
        if scheme == default[0] and netloc.endswith(default[1]):
            netloc = netloc[: -len(default[1])]
    return urllib.parse.urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))


def fetch_snapshot(base: str) -> Dict[str, list]:
    """Return ``{url: [status, error, checked_at, expires_at, failures]}``."""
    snapshot = _request(f"{base}/v1/snapshot.json")
    if snapshot.get("format") != 1:
        raise ValueError(f"unsupported snapshot format {snapshot.get('format')!r}")
    fields = snapshot["fields"]
    if fields[:4] != ["status", "error", "checked_at", "expires_at"]:
        raise ValueError(f"unexpected snapshot fields {fields!r}")
    return snapshot["urls"]


def oidc_token() -> str:
    """Mint a GitHub Actions OIDC token for the proxy."""
    request_url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    request_token = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not (request_url and request_token):
        raise RuntimeError(
            "no OIDC token available: the job needs `permissions: id-token: write`"
        )
    sep = "&" if "?" in request_url else "?"
    answer = _request(f"{request_url}{sep}audience={AUDIENCE}", token=request_token)
    return answer["value"]


def submit(base: str, urls: List[str]) -> Dict[str, dict]:
    """Register URLs with the proxy and return its answers, by URL."""
    token = oidc_token()
    results: Dict[str, dict] = {}
    for start in range(0, len(urls), BATCH_SIZE):
        batch = urls[start : start + BATCH_SIZE]
        answer = _request(f"{base}/v1/check", {"urls": batch}, token=token)
        results.update(answer["results"])
    return results


def is_fresh_ok(entry: Optional[list], now: float) -> bool:
    """Whether a snapshot entry says "reachable, and not due for a re-check"."""
    if not entry:
        return False
    status, error, _checked_at, expires_at = entry[:4]
    return (
        status is not None
        and 200 <= status < 300
        and error is None
        and expires_at is not None
        and expires_at > now
    )


def anchor_needs_check(app: Sphinx, fragment: str) -> bool:
    """Whether linkcheck would verify this anchor itself (the proxy can't)."""
    config = app.config
    if not config.linkcheck_anchors or not fragment:
        return False
    return not any(re.match(rex, fragment) for rex in config.linkcheck_anchors_ignore)


def candidates(app: Sphinx, hyperlinks: Iterable[str]) -> List[str]:
    """The http(s) links that linkcheck would really check."""
    ignore = [re.compile(rex) for rex in app.config.linkcheck_ignore]
    return [
        uri
        for uri in hyperlinks
        if uri.startswith(("http://", "https://"))
        and not any(rex.match(uri) for rex in ignore)
    ]


def wrap_finish(app: Sphinx) -> None:
    """Wrap ``LinkCheckBuilder.finish`` to filter the links before checking."""
    mode = app.config.linkcheck_proxy_mode
    if app.builder.name != "linkcheck" or not mode:
        return
    if mode not in {"snapshot", "submit"}:
        logger.warning("linkcheck_proxy: unknown mode %r, ignoring it", mode)
        return

    builder = app.builder
    original_finish = builder.finish
    base = app.config.linkcheck_proxy_url.rstrip("/")

    def finish() -> None:
        hyperlinks = builder.hyperlinks
        urls = candidates(app, hyperlinks)
        try:
            if mode == "submit":
                skipped = submit_links(app, base, urls)
            else:
                skipped = skip_known_good(app, base, urls)
        except Exception as exc:  # the proxy is an optimisation, never a blocker
            logger.warning(
                "linkcheck_proxy: %s failed (%s: %s), checking all links locally",
                mode,
                type(exc).__name__,
                exc,
            )
            skipped = set()
        for uri in skipped:
            del hyperlinks[uri]
        original_finish()

    builder.finish = finish


def skip_known_good(app: Sphinx, base: str, urls: List[str]) -> set:
    """Pull request mode: return the links the public snapshot vouches for."""
    snapshot = fetch_snapshot(base)
    now = time.time()
    skipped = set()
    for uri in urls:
        fragment = urllib.parse.urlsplit(uri).fragment
        if anchor_needs_check(app, fragment):
            continue
        if is_fresh_ok(snapshot.get(normalize(uri)), now):
            skipped.add(uri)
    logger.info(
        "linkcheck_proxy: %d of %d links are fresh in the proxy snapshot (%d entries),"
        " skipping them",
        len(skipped),
        len(urls),
        len(snapshot),
    )
    return skipped


def submit_links(app: Sphinx, base: str, urls: List[str]) -> set:
    """Main branch mode: register all links, the proxy checks them for us."""
    unique = sorted({normalize(uri) for uri in urls})
    results = submit(base, unique)
    states: Dict[str, int] = {}
    for result in results.values():
        key = result.get("state", "?")
        if result.get("reason"):
            key += f" ({result['reason']})"
        states[key] = states.get(key, 0) + 1
    summary = ", ".join(f"{count} {state}" for state, count in sorted(states.items()))
    logger.info("linkcheck_proxy: submitted %d links: %s", len(unique), summary)
    # the proxy does the checking from now on, nothing to check here
    return set(urls)


def setup(app: Sphinx) -> Dict[str, Any]:
    """Register the extension."""
    app.add_config_value(
        "linkcheck_proxy_mode", os.environ.get("LINKCHECK_PROXY", ""), "env", [str]
    )
    app.add_config_value(
        "linkcheck_proxy_url",
        os.environ.get("LINKCHECK_PROXY_URL", DEFAULT_URL),
        "env",
        [str],
    )
    app.connect("builder-inited", wrap_finish)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
