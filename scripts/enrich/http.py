"""cr#634 (ENRICH-WEB 6b): guarded enrichment HTTP on LocatorHttp.

Strict LocatorHttp integration with per-attempt hooks: every outbound
attempt (robots, pages, images, redirect hops, retries, failed
transport) is admitted through the NightLedger, logged with host/URL/
status-or-transport-error/bytes, and block-detected (403/429 or a listed
signature, even on HTTP 200). A block stops the host without retrying,
persists a ≥7-day cooldown and writes a deduplicated issue-ready report.
Retry-After (delta-seconds or HTTP-date) is honoured and persisted;
invalid headers never shorten existing delays.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import yaml

from crawler.store.locator import LocatorHttp
from scripts.enrich.limits import AdmissionRefused, NightLedger
from scripts.enrich.schedule import ZAGREB

USER_AGENT = "razbojnice-crawler/1.0 (+contact)"
DEFAULT_SIGNATURES = (
    Path(__file__).resolve().parents[2] / "data" / "enrich_block_signatures.yaml"
)


class EnrichmentBlock(Exception):
    """403/429/signature hit: host stopped, cooldown persisted."""

    def __init__(self, message: str, status: int | str, signature: str | None = None):
        super().__init__(message)
        self.status = status
        self.signature = signature


def load_signatures(path: Path = DEFAULT_SIGNATURES) -> list[dict[str, str]]:
    """Fail closed when the signature file is absent or invalid."""
    if not Path(path).exists():
        raise AdmissionRefused(f"block signature file missing: {path}")
    data = yaml.safe_load(Path(path).read_text())
    sigs = data.get("signatures")
    if not isinstance(sigs, list) or not sigs:
        raise AdmissionRefused(f"block signature file invalid: {path}")
    out = []
    for s in sigs:
        if not isinstance(s, dict) or not s.get("id") or not s.get("match"):
            raise AdmissionRefused(f"signature entry invalid: {s!r}")
        out.append({"id": str(s["id"]), "match": str(s["match"])})
    ids = [s["id"] for s in out]
    if len(ids) != len(set(ids)):
        raise AdmissionRefused("duplicate signature ids")
    return out


def match_signature(body: str, sigs: list[dict[str, str]]) -> str | None:
    low = body.lower()
    for s in sigs:
        if s["match"].lower() in low:
            return s["id"]
    return None


def parse_retry_after(value: str | None, now: datetime) -> datetime | None:
    """Delta-seconds or HTTP-date; invalid never shortens (returns None)."""
    if not value:
        return None
    value = value.strip()
    try:
        secs = int(value)
        if secs < 0:
            return None
        return now + timedelta(seconds=secs)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZAGREB).replace(tzinfo=None)
    except (ValueError, TypeError):
        return None


class _Hooks:
    def __init__(
        self,
        ledger: NightLedger,
        sigs: list[dict[str, str]],
        state_dir: Path,
        chain: str,
    ):
        self.ledger = ledger
        self.sigs = sigs
        self.state_dir = Path(state_dir)
        self.chain = chain
        self._reported: set[str] = set()

    def pre(self, url: str, method: str, attempt: int) -> None:
        host = urlsplit(url).hostname or ""
        kind = "robots" if url.endswith("/robots.txt") else "page"
        self.ledger.admit(host, kind, url)

    def post(self, url: str, method: str, attempt: int, outcome: Any) -> None:
        host = urlsplit(url).hostname or ""
        if isinstance(outcome, httpx.HTTPError):
            # Failed transport attempt: logged with an explicit status.
            self.ledger.record(
                getattr(outcome, "_attempt_id", 0) or self._last_attempt(host), "ERR", 0
            )
            return
        resp: httpx.Response = outcome
        status = resp.status_code
        nbytes = len(resp.content)
        self.ledger.record(self._last_attempt(host), status, nbytes)
        sig = match_signature(resp.text, self.sigs) if resp.text else None
        if status in (403, 429) or sig:
            # cr#634 follow-up: the block must use the ledger's clock so the
            # night_date it writes matches the requests it counted (the test
            # rig's fake clock). Wall-clock here made the blocked night drift
            # across Zagreb midnight and left cooldown_until NULL on the
            # night the test (and the morning check) reads.
            now = self.ledger._clock()
            self.ledger.block_host(
                host, f"HTTP {status}" + (f" sig {sig}" if sig else ""), now
            )
            ra = parse_retry_after(resp.headers.get("retry-after"), now)
            if ra is not None:
                self.ledger.set_retry_deadline(host, ra)
            self._report(host, url, status, sig, now)
            raise EnrichmentBlock(
                f"{url}: HTTP {status}" + (f" signature {sig}" if sig else ""),
                status,
                sig,
            )

    def _last_attempt(self, host: str) -> int:
        rows = self.ledger._conn.execute(
            "SELECT attempt_id FROM attempts WHERE host = ? AND finished_at IS NULL ORDER BY attempt_id DESC LIMIT 1",
            (host,),
        ).fetchall()
        return rows[0][0] if rows else 0

    def _report(
        self, host: str, url: str, status: int, sig: str | None, now: datetime
    ) -> None:
        key = f"{host}:{status}:{sig}"
        if key in self._reported:
            return
        self._reported.add(key)
        reports = self.state_dir / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        row = self.ledger._host_row(host, self.ledger._night(now))
        cap = row["cap"] if row else "?"
        reserved = row["reserved"] if row else "?"
        cooldown = row["cooldown_until"] if row else "?"
        path = reports / f"block-{host}-{status}-{sig or 'none'}.md"
        path.write_text(
            f"# Enrichment block: {host}\n\n"
            f"- chain: {self.chain}\n- url: {url}\n- status/signature: {status} / {sig or '-'}\n"
            f"- count/cap: {reserved}/{cap}\n- cooldown expiry (epoch): {cooldown}\n"
            f"- time (UTC/local): {now:%Y-%m-%d %H:%M} Zagreb\n"
            f"- recovery: cooldown expiry or parent-cleared halt; no automatic retry.\n"
        )


class EnrichmentHttp:
    """LocatorHttp wired with enrichment admission, blocks and logging."""

    def __init__(
        self,
        ledger: NightLedger,
        state_dir: Path,
        chain: str = "unknown",
        signatures_path: Path = DEFAULT_SIGNATURES,
        **locator_kwargs: Any,
    ):
        self.sigs = load_signatures(signatures_path)
        self.hooks = _Hooks(ledger, self.sigs, Path(state_dir), chain)
        locator_kwargs.setdefault("strict_403", True)
        locator_kwargs.setdefault("min_interval", 1.0)
        self.http = LocatorHttp(attempt_hooks=self.hooks, **locator_kwargs)
        self.http._client.headers["User-Agent"] = USER_AGENT

    def get(self, url: str) -> httpx.Response:
        return self.http.get(url)

    def close(self) -> None:
        self.http.close()
