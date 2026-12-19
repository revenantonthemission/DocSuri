"""What arXiv answers for the papers v1's users saved that v1 never held (your decisions of
2026-12-19: "reject, then bring the 17 in", and "fetch the authors from arXiv").

Most saved papers v1 never indexed still have the document model v1 built when someone
opened them, and the card v1 kept with the saved paper names their title and authors. A
few have neither: the citation tree saved them without authors, and nobody opened them.
For these, and only while a snapshot is taken, the migration tool asks arXiv, the source
v1's own ingestion asked:

- the arXiv API (`export.arxiv.org/api/query`, one query of at most `MAX_IDS_PER_QUERY`
  identifiers) for each saved paper the search index holds no metadata for: its title,
  authors, abstract and latest version;
- ar5iv (`ar5iv.labs.arxiv.org/html/<id>`), the LaTeXML HTML v1's document-model builder
  read (its only source tier: native arXiv HTML leaks raw TeX through the parser), for
  each of those whose model v1 never built, parsed by the same parser
  (`docsuri_ingestion.docmodel.parser`) into the shared document model, at the latest
  version the API names (ar5iv's address without a version renders its latest). Checked
  on this Mac on 2026-12-19 against the four papers it is for: each page parsed whole
  (13,697 to 147,952 characters, 30 to 171 chunks, at most 1,668 estimated tokens).

What arXiv answered travels in the snapshot's objects archive beside v1's models, under
`arxiv/` (`metadata_key`, `model_key`), checksummed like every member, so the import reads
it from the copy and never from arXiv, and a resumed run reads exactly what the first one
did. v2 itself still fetches nothing from outside ($0, BR7.1): this is the operator tool's
copy step, in person.

Only GET requests to those two hosts are made, at most one every `PAUSE_SECONDS` (arXiv's
API terms), each body read up to its bound. A paper arXiv does not answer for, or whose
page parses to no body (`MIN_BODY_CHARS` outside the abstract, as v1's builder checked),
is left out, and stays a misfit the report names: the copy never fails for it.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
from collections.abc import Callable, Collection, Iterable

from backend.modules.operations.migration.identities import arxiv_parts
from backend.modules.operations.migration.v1_source import arxiv_metadata_key as metadata_key
from backend.modules.operations.migration.v1_source import arxiv_model_key as model_key

API = "https://export.arxiv.org/api/query"
AR5IV = "https://ar5iv.labs.arxiv.org/html/"
HOSTS = frozenset({"export.arxiv.org", "ar5iv.labs.arxiv.org"})
PAUSE_SECONDS = 3.0
MAX_PAPERS = 200
MAX_IDS_PER_QUERY = 50
MAX_FEED_BYTES = 4 * 1024 * 1024
MAX_PAGE_BYTES = 16 * 1024 * 1024
MIN_BODY_CHARS = 500
MAX_TITLE, MAX_AUTHORS, MAX_AUTHOR = 400, 64, 200
USER_AGENT = "docsuri-migration/1.0"
_ATOM = {"atom": "http://www.w3.org/2005/Atom"}

log = logging.getLogger(__name__)


class Refused(Exception):
    """A request arXiv did not answer as asked; a fixed reason."""


def _within(text: str | None, bound: int) -> str:
    value = " ".join((text or "").split())
    return value if len(value) <= bound else ""


def parse_feed(body: bytes) -> dict[str, dict]:
    """Each entry of an arXiv API feed, by its identifier without a version: its title,
    authors, abstract and latest version. An entry with no arXiv identifier (the API's
    own error entry) or no title is left out."""
    from defusedxml.ElementTree import fromstring

    try:
        root = fromstring(body)
    except Exception:  # noqa: BLE001 - any parse failure is the same refusal
        raise Refused("feed-unreadable") from None
    papers = {}
    for entry in root.findall("atom:entry", _ATOM):
        address = (entry.findtext("atom:id", default="", namespaces=_ATOM) or "").strip()
        parts = arxiv_parts(address.rsplit("/abs/", 1)[-1]) if "/abs/" in address else None
        title = _within(entry.findtext("atom:title", default="", namespaces=_ATOM), MAX_TITLE)
        if parts is None or parts[1] is None or not title:
            continue
        authors = [_within(author.findtext("atom:name", default="", namespaces=_ATOM),
                           MAX_AUTHOR)
                   for author in entry.findall("atom:author", _ATOM)]
        papers[parts[0]] = {
            "arxivId": parts[0], "version": parts[1], "title": title,
            "authors": [name for name in authors if name][:MAX_AUTHORS],
            "abstract": _within(entry.findtext("atom:summary", default="", namespaces=_ATOM),
                                64 * 1024),
        }
    return papers


def body_chars(document: dict) -> int:
    """The characters of a document model's text outside its abstract, at any depth (the
    signal v1's builder read to tell a whole paper from an abstract-only page)."""

    def block(item: dict) -> int:
        kind = item.get("type")
        if kind in ("paragraph", "code"):
            return len(item.get("text") or item.get("code") or "")
        if kind == "formula":
            return len(item.get("latex") or "")
        if kind == "list":
            return sum(len(entry.get("text") or "") for entry in item.get("items") or [])
        if kind in ("figure", "table"):
            cells = sum(len(str(cell.get("text") or "")) for row in item.get("rows") or []
                        for cell in row.get("cells") or [])
            return len(item.get("caption") or "") + cells
        return len(item.get("text") or "")

    def count(sections) -> int:
        total = 0
        for section in sections or []:
            if str(section.get("title") or "").strip().lower() == "abstract":
                continue
            total += sum(block(item) for item in section.get("blocks") or []
                         if isinstance(item, dict))
            total += count(section.get("sections"))
        return total

    return count(document.get("sections"))


def parse_page(html: str, *, paper_id: str, version: int, title: str, abstract: str,
               fetched_at: dt.datetime) -> dict | None:
    """An ar5iv page as the shared document model (the parser v1's builder used, its ar5iv
    tier), or None when it parses to no body."""
    from docsuri_ingestion.docmodel.parser import parse_html_to_docmodel
    from docsuri_shared.docmodel_contract import DOCMODEL_PARSER_VERSION, DOCMODEL_SCHEMA_VERSION
    from docsuri_shared.dtos import SourceTier

    try:
        document = parse_html_to_docmodel(
            html, paper_id=paper_id, version=version, title=title,
            abstract=abstract or None, source_tier=SourceTier.ar5iv,
            parser_version=DOCMODEL_PARSER_VERSION, schema_version=DOCMODEL_SCHEMA_VERSION,
            generated_at=fetched_at,
        ).model_dump(mode="json", exclude_none=True)
    except Exception:  # noqa: BLE001 - a page the parser cannot read is no source
        return None
    return document if body_chars(document) >= MIN_BODY_CHARS else None


class ArxivPapers:
    """The snapshot's arXiv step: `supplement(saved, indexed, modelled)` answers the
    members to add to the objects archive."""

    def __init__(self, *, transport_factory: Callable | None = None,
                 pause: Callable[[float], None] = time.sleep,
                 clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
                 timeout: float = 30.0):
        self.transport_factory, self.pause, self.clock = transport_factory, pause, clock
        self.timeout = timeout
        self._asked = False

    # --- requests ----------------------------------------------------------------------

    def _get(self, url: str, params: dict | None, bound: int, kind: str) -> bytes:
        import httpx

        def only_arxiv(request) -> None:
            # Each request, redirects included: GET to arXiv's two hosts over HTTPS only.
            if (request.method != "GET" or request.url.scheme != "https"
                    or request.url.host not in HOSTS):
                raise Refused("request-outside-arxiv")

        if self._asked:
            self.pause(PAUSE_SECONDS)
        self._asked = True
        transport = self.transport_factory() if self.transport_factory else None
        with httpx.Client(transport=transport, timeout=self.timeout, follow_redirects=True,
                          max_redirects=3, headers={"User-Agent": USER_AGENT},
                          event_hooks={"request": [only_arxiv]}) as client:
            with client.stream("GET", url, params=params) as response:
                if response.status_code != 200 or kind not in response.headers.get(
                        "content-type", "").lower():
                    raise Refused("not-answered")
                data = bytearray()
                for chunk in response.iter_bytes():
                    data += chunk
                    if len(data) > bound:
                        raise Refused("answer-exceeds-its-bound")
                return bytes(data)

    def metadata(self, ids: Collection[str]) -> dict[str, dict]:
        """The API's answer for each identifier, in queries of at most
        `MAX_IDS_PER_QUERY`; a query that fails answers nothing for its identifiers."""
        papers: dict[str, dict] = {}
        ordered = sorted(ids)
        for start in range(0, len(ordered), MAX_IDS_PER_QUERY):
            batch = ordered[start:start + MAX_IDS_PER_QUERY]
            try:
                body = self._get(API, {"id_list": ",".join(batch),
                                       "max_results": str(len(batch))}, MAX_FEED_BYTES, "xml")
                answered = parse_feed(body)
            except Exception as error:  # noqa: BLE001 - arXiv unavailable is no failure
                log.warning("arxiv-metadata-unanswered", extra={
                    "papers": len(batch), "reasonKey": getattr(error, "args", ["?"])[0]
                    if isinstance(error, Refused) else type(error).__name__})
                continue
            papers.update({key: value for key, value in answered.items() if key in batch})
        return papers

    def document(self, paper: dict) -> dict | None:
        """The paper's ar5iv page as a document model at its latest version, or None."""
        paper_id, version = paper["arxivId"], paper["version"]
        try:
            page = self._get(f"{AR5IV}{paper_id}", None, MAX_PAGE_BYTES, "html")
        except Exception as error:  # noqa: BLE001 - a page ar5iv lacks is no failure
            log.warning("arxiv-page-unanswered", extra={
                "reasonKey": error.args[0] if isinstance(error, Refused)
                else type(error).__name__})
            return None
        return parse_page(page.decode("utf-8", errors="replace"), paper_id=paper_id,
                          version=version, title=paper["title"], abstract=paper["abstract"],
                          fetched_at=self.clock())

    # --- the snapshot's step ---------------------------------------------------------------

    def supplement(self, saved: Iterable[str], indexed: Collection[str],
                   modelled: Collection[str]) -> dict[str, bytes]:
        """The members for each saved paper (`saved`, the `arxiv_id`s v1's saved papers
        name) whose identifier the index holds no metadata for (`indexed`): its metadata,
        and, when v1 built no model of it (`modelled`), its model at arXiv's latest
        version."""
        wanted = sorted({parts[0] for parts in map(arxiv_parts, saved)
                         if parts is not None and parts[0] not in indexed})
        if len(wanted) > MAX_PAPERS:
            log.warning("arxiv-papers-exceed-their-bound", extra={"papers": len(wanted)})
            wanted = wanted[:MAX_PAPERS]
        members: dict[str, bytes] = {}
        papers = self.metadata(wanted) if wanted else {}
        for paper_id, paper in sorted(papers.items()):
            members[metadata_key(paper_id)] = _encode(
                {key: paper[key] for key in ("arxivId", "version", "title", "authors")})
            if paper_id in modelled:
                continue
            document = self.document(paper)
            if document is not None:
                members[model_key(paper_id, paper["version"])] = _encode(document)
        return members


def _encode(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
