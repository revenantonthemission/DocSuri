"""v1's records, read from the run's snapshot (U8 plan Step 31; BR8.1, BR8.11, Workflow 9).

The import reads only the run's own copy of v1: its database through the run's import
database, restored from the snapshot's dump, and the search index's documents and the
selected objects from the snapshot's tar archives, whose member checksums were checked
before use. Nothing here reaches v1 itself.

`V1Source` reads v1's own tables by v1's own column names (its migrations under
`backend/migrations/registry.py`): `accounts`, `account_deletions`, `social_identities`,
`personalization_settings`, `user_interest_profiles`, `onboarding_status`,
`paper_version_state`, `paper_asset`, `library_items`, and, counted only, the tables of
the kinds Q13 did not name. A table a deployment lacks is read as empty.

v1's papers come from three sources (U8 plan Step 68(f), L1-57): the rows of
`paper_version_state`, each distinct (`paperId`, `version`) pair of the snapshot's search
index documents that no row names, whose document model is v1's own key under
`doc-model/`, and, by your decision of 2026-12-19 ("reject, then bring the 17 in"), each
version of a paper v1's users saved whose document model v1 built but whose paper its
index never held (`SAVED_ONLY`). v1 built a model whenever someone opened a paper, so
most saved papers have one; their title and authors come from the card v1 kept with the
saved paper (`library_items.meta`), which is also what any paper without index metadata
falls back to. For a saved paper with neither a model nor a card naming its authors, the
snapshot holds what arXiv answered (your decision of 2026-12-19, "fetch the authors from
arXiv"; `docsuri_ops.migration.arxiv`): its metadata, and its model when v1 built none
(`ARXIV`). The bucket's whole listing (key, size and ETag of every object) travels
beside the document models (Step 68(c), L1-37), and v1's private uploads are counted from
it by a hashed source id, never by their key (Step 68(d), L1-20).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .identities import arxiv_parts
from .misfits import NOT_IN_SCOPE_KINDS

# v1's own document model prefix: `S3DocModelStore`'s default, `doc-model/{paperId}/
# v{version}.json` (ingestion/src/docsuri_ingestion/adapters/aws.py).
DOCMODEL_PREFIX = "doc-model/"
# The bucket's listing, as the objects part's reserved member: outside `doc-model/` and
# not `manifest.json`, so no member can take its name.
LISTING_MEMBER = "v1-object-listing.jsonl"
# v1's own upload prefixes (`object_key_for_upload`'s defaults).
UPLOAD_PREFIXES = ("uploads/", "novelty/")
# v1's private documents' paper ids (`docsuri_shared.private_docs`).
PRIVATE_PAPER_ID_PREFIX = "userdoc:"
# The status of a paper only v1's search index names.
INDEX_ONLY = "index-only"
# The status of a paper only v1's saved papers name, whose document model v1 built.
SAVED_ONLY = "saved-only"
# A public document model's key: `doc-model/{paperId}/v{version}.json`.
_MODEL_KEY = re.compile(r"doc-model/(.+)/v([1-9][0-9]{0,3})\.json")
# The status of a saved paper whose model the snapshot holds from arXiv, and where what
# arXiv answered travels in the snapshot's objects archive.
ARXIV = "arxiv"
ARXIV_PREFIX = "arxiv/"
_ARXIV_MODEL = re.compile(r"arxiv/(.+)/v([1-9][0-9]{0,3})\.json")
_ARXIV_METADATA = re.compile(r"arxiv/(.+)/metadata\.json")

STATUSES = {"PENDING": "pending", "ACTIVE": "active", "LOCKED": "locked",
            "DEACTIVATED": "deactivated"}
PROVIDERS = {"GOOGLE": "google", "ORCID": "orcid"}
# Each kind Q13 did not name: its v1 table and identifying column.
NOT_IN_SCOPE_TABLES = {
    "followed-topic": ("followed_topics", "id"),
    "digest-settings": ("digest_settings", "owner_id"),
    "glossary": ("user_glossary", "id"),
    "saved-search": ("saved_searches", "id"),
    "search-history": ("search_history", "id"),
    "behavior-event": ("user_behavior_events", "id"),
    "plan-record": ("plan_assignments", "id"),
    "private-upload": (None, None),
    "research-history": ("research_jobs", "job_id"),
    "novelty-history": ("novelty_jobs", "job_id"),
    "summary": ("content_jobs", "job_id"),
}
MAX_ROWS = 200_000


@dataclass(frozen=True)
class V1Account:
    source_id: str
    email: str | None
    password_hash: str | None
    state: str
    role: str
    created_at: dt.datetime


@dataclass(frozen=True)
class V1Link:
    provider: str
    subject: str
    account_id: str
    confirmed: bool
    linked_at: dt.datetime
    orcid_name: str | None


@dataclass(frozen=True)
class V1Preferences:
    owner_id: str
    enabled: bool
    summary_defaults: dict
    translation_defaults: dict
    has_weights: bool
    onboarded: bool


@dataclass(frozen=True)
class V1Paper:
    paper_id: str
    version: int
    doc_model_ref: str | None
    status: str
    figures: int


@dataclass(frozen=True)
class V1Saved:
    source_id: str
    owner_id: str
    arxiv_id: str
    added_at: dt.datetime


def encode_listing(entries: Iterable[Mapping]) -> bytes:
    """The listing's JSON Lines form, sorted by key: one `{"key", "size", "etag"}` per
    listed object."""
    rows = sorted(({"key": str(item["key"]), "size": int(item["size"]),
                    "etag": str(item["etag"])} for item in entries),
                  key=lambda item: item["key"])
    return b"".join(json.dumps(item, sort_keys=True, separators=(",", ":")).encode() + b"\n"
                    for item in rows)


def split_listing(payload: bytes) -> list[dict]:
    """The one parser of the listing (L1-37): each line's `{"key", "size", "etag"}`."""
    entries = []
    for line in payload.splitlines():
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict) or set(value) != {"key", "size", "etag"}:
            raise ValueError("v1 object listing outside its form")
        entries.append({"key": str(value["key"]), "size": int(value["size"]),
                        "etag": str(value["etag"])})
    return entries


def split_objects(objects: Mapping[str, bytes]) -> tuple[dict[str, bytes], list[dict]]:
    """An objects part's members, with its reserved listing member taken out and parsed;
    a part without it reads as an empty listing."""
    members = {key: value for key, value in objects.items() if key != LISTING_MEMBER}
    payload = objects.get(LISTING_MEMBER)
    return members, split_listing(payload) if payload is not None else []


def upload_source_id(key: str) -> str:
    """A private upload's opaque source id: never its key, which names its owner and file."""
    return "upload:" + hashlib.sha256(key.encode()).hexdigest()[:16]


def object_key(ref: str) -> str:
    """An object's key in the snapshot: v1's `s3://<bucket>/<key>` reference without its
    bucket."""
    if ref.startswith("s3://"):
        parts = ref.split("/", 3)
        return parts[3] if len(parts) == 4 else ""
    return ref


def index_pairs(documents: Iterable[Mapping]) -> set[tuple[str, int]]:
    """The index documents' (`paperId`, `version`) pairs that name a public paper: a
    non-empty paper id outside v1's private namespace, and a version of at least 1."""
    pairs = set()
    for document in documents:
        paper_id, version = document.get("paperId"), document.get("version")
        if (isinstance(paper_id, str) and paper_id
                and not paper_id.startswith(PRIVATE_PAPER_ID_PREFIX)
                and type(version) is int and version >= 1):
            pairs.add((paper_id, version))
    return pairs


def default_model_key(paper_id: str, version: int) -> str:
    """Where v1's writer stores a public paper version's document model."""
    return f"{DOCMODEL_PREFIX}{paper_id}/v{version}.json"


def model_paper(key: str) -> tuple[str, int] | None:
    """The (`paperId`, `version`) a public document model's key names, or None."""
    match = _MODEL_KEY.fullmatch(key)
    if match is None or match.group(1).startswith(PRIVATE_PAPER_ID_PREFIX):
        return None
    return match.group(1), int(match.group(2))


def arxiv_metadata_key(paper_id: str) -> str:
    """Where the snapshot holds the arXiv API's answer for a paper."""
    return f"{ARXIV_PREFIX}{paper_id}/metadata.json"


def arxiv_model_key(paper_id: str, version: int) -> str:
    """Where the snapshot holds the model of a paper's ar5iv page."""
    return f"{ARXIV_PREFIX}{paper_id}/v{version}.json"


def saved_paper_id(value: str) -> str | None:
    """A saved paper's arXiv identifier as v1's document models are keyed: without its
    version suffix (`2406.13200v1` -> `2406.13200`), or None when it is no arXiv id."""
    parts = arxiv_parts(value)
    return parts[0] if parts is not None else None


class ModelKeys(frozenset):
    """The keys of the models the import can read, and every version's model of each
    saved paper (`saved`), whose versions only the bucket's listing knows: `key in
    keys` holds for both, iterating gives the named keys alone."""

    saved: frozenset[str]

    def __new__(cls, keys: Iterable[str] = (), saved: Iterable[str] = ()):
        value = super().__new__(cls, keys)
        value.saved = frozenset(saved)
        return value

    def __contains__(self, key: object) -> bool:
        if super().__contains__(key):
            return True
        named = model_paper(key) if isinstance(key, str) else None
        return named is not None and named[0] in self.saved


def model_keys(references: Iterable[str], documents: Iterable[Mapping],
               saved: Iterable[str] = ()) -> ModelKeys:
    """Every object key `V1Source.document` can be asked for (L1-37 as revised on
    2026-12-16): the key of each `doc_model_ref` v1's paper versions hold, the default
    key of each index pair, and (your decision of 2026-12-19) each version's model of a
    paper v1's users saved (`saved`, the `arxiv_id`s of `library_items`). The snapshot
    copies the bodies of these alone; every other object, orphans included, is only
    listed."""
    keys = {object_key(ref) for ref in references}
    keys.update(default_model_key(paper_id, version)
                for paper_id, version in index_pairs(documents))
    keys.discard("")
    return ModelKeys(keys, filter(None, (saved_paper_id(value) for value in saved)))


def card_metadata(meta: object) -> dict | None:
    """The metadata a saved paper's card holds (`library_items.meta`: title, authors,
    year), in the index documents' shape, or None when it holds no title. Its address is
    left out: a card names the version it was saved at, and the import builds each
    version's own address."""
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            return None
    if not isinstance(meta, dict):
        return None
    title = meta.get("title")
    if not isinstance(title, str) or not title.strip():
        return None
    authors = meta.get("authors")
    value = {"title": title,
             "authors": [name for name in authors if isinstance(name, str) and name]
             if isinstance(authors, list) else []}
    if type(meta.get("year")) is int:
        value["year"] = meta["year"]
    return value


def _aware(moment: dt.datetime | None) -> dt.datetime:
    """v1 keeps some times without a zone; they are UTC."""
    if moment is None:
        return dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=dt.UTC)


class V1Source:
    def __init__(self, conn, *, index_documents: list[dict] | None = None,
                 objects: Mapping[str, bytes] | None = None,
                 listing: Iterable[Mapping] | None = None):
        """`conn` reads the run's import database; `index_documents` and `objects` are
        the snapshot's archives, already checked against their manifests; `listing` is
        the bucket's listing (`split_listing`'s entries)."""
        self.conn = conn
        self.index_documents = list(index_documents or [])
        self.objects = dict(objects or {})
        self.listing = [dict(item) for item in listing or ()]
        self._cards: dict[str, dict | None] | None = None
        self._arxiv: dict[str, dict] | None = None

    def _exists(self, table: str) -> bool:
        row = self.conn.execute("SELECT to_regclass(%s) AS name", (f"public.{table}",)).fetchone()
        return (row["name"] if isinstance(row, dict) else row[0]) is not None

    def _rows(self, query: str, table: str, params: tuple = ()) -> list[dict]:
        if not self._exists(table):
            return []
        rows = self.conn.execute(query + f" LIMIT {MAX_ROWS + 1}", params).fetchall()
        if len(rows) > MAX_ROWS:
            raise ValueError("a v1 table exceeds the migration's bound")
        return rows

    # --- the Q13 groups ----------------------------------------------------------

    def accounts(self) -> list[V1Account]:
        closing = {row["account_id"] for row in self._rows(
            "SELECT account_id FROM account_deletions", "account_deletions")}
        accounts = []
        for row in self._rows("SELECT id,email,password_hash,status,role,created_at "
                              "FROM accounts ORDER BY id", "accounts"):
            # An account with a pending deletion is closed whatever its status says.
            state = ("pending_deletion" if row["id"] in closing
                     else STATUSES.get(row["status"], "pending"))
            accounts.append(V1Account(
                row["id"], row["email"], row["password_hash"], state,
                "admin" if (row["role"] or "").upper() == "ADMIN" else "user",
                _aware(row["created_at"])))
        return accounts

    def links(self) -> list[V1Link]:
        has_name = self._exists("social_identities") and self.conn.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name='social_identities' "
            "AND column_name='orcid_name'").fetchone() is not None
        name = "orcid_name" if has_name else "NULL AS orcid_name"
        return [
            V1Link(PROVIDERS.get(row["provider"], row["provider"].lower()),
                   row["provider_subject"], row["account_id"], row["status"] == "LINKED",
                   _aware(row["linked_at"]), row["orcid_name"])
            for row in self._rows(
                f"SELECT provider,provider_subject,account_id,status,linked_at,{name} "
                "FROM social_identities ORDER BY provider,provider_subject", "social_identities")
        ]

    def preferences(self) -> list[V1Preferences]:
        settings = {row["owner_id"]: row for row in self._rows(
            "SELECT owner_id,enabled FROM personalization_settings ORDER BY owner_id",
            "personalization_settings")}
        profiles = {row["owner_id"]: row for row in self._rows(
            "SELECT owner_id,category_weights,keyword_weights,summary_defaults,"
            "translation_defaults FROM user_interest_profiles ORDER BY owner_id",
            "user_interest_profiles")}
        onboarding = {row["owner_id"]: row["state"] for row in self._rows(
            "SELECT owner_id,state FROM onboarding_status ORDER BY owner_id",
            "onboarding_status")}
        result = []
        for owner in sorted(set(settings) | set(profiles) | set(onboarding)):
            profile = profiles.get(owner) or {}
            result.append(V1Preferences(
                owner, bool((settings.get(owner) or {}).get("enabled", True)),
                dict(profile.get("summary_defaults") or {}),
                dict(profile.get("translation_defaults") or {}),
                bool(profile.get("category_weights") or profile.get("keyword_weights")),
                onboarding.get(owner) == "completed"))
        return result

    def papers(self) -> list[V1Paper]:
        """The table's rows, each with its own reference and status, each distinct
        (`paperId`, `version`) pair of the index documents that no row names, and each
        version of a saved paper whose model the snapshot holds that neither names
        (`SAVED_ONLY` for v1's own model, `ARXIV` for its ar5iv page's), sorted by
        (`paper_id`, `version`)."""
        figures: dict[tuple[str, int], int] = {}
        for row in self._rows("SELECT paper_id,version,count(*) AS n FROM paper_asset "
                              "GROUP BY paper_id,version", "paper_asset"):
            figures[(row["paper_id"], int(row["version"]))] = int(row["n"])
        papers = {
            (row["paper_id"], int(row["version"])): V1Paper(
                row["paper_id"], int(row["version"]), row["doc_model_ref"], row["status"],
                figures.get((row["paper_id"], int(row["version"])), 0))
            for row in self._rows("SELECT paper_id,version,doc_model_ref,status FROM "
                                  "paper_version_state ORDER BY paper_id,version",
                                  "paper_version_state")
        }
        for pair in self._index_pairs():
            if pair not in papers:
                paper_id, version = pair
                papers[pair] = V1Paper(paper_id, version,
                                       default_model_key(paper_id, version),
                                       INDEX_ONLY, figures.get(pair, 0))
        saved = set(self._saved_cards())
        for key in sorted(self.objects):
            pair, status = model_paper(key), SAVED_ONLY
            if pair is None:
                match = _ARXIV_MODEL.fullmatch(key)
                pair = (match.group(1), int(match.group(2))) if match else None
                status = ARXIV
            if pair is not None and pair[0] in saved and pair not in papers:
                papers[pair] = V1Paper(pair[0], pair[1], key, status, figures.get(pair, 0))
        return [papers[pair] for pair in sorted(papers)]

    def _index_pairs(self) -> set[tuple[str, int]]:
        return index_pairs(self.index_documents)

    def saved(self) -> list[V1Saved]:
        return [
            V1Saved(row["id"], row["owner_id"], row["arxiv_id"], _aware(row["added_at"]))
            for row in self._rows("SELECT id,owner_id,arxiv_id,added_at FROM library_items "
                                  "ORDER BY owner_id,added_at,id", "library_items")
        ]

    def _saved_cards(self) -> dict[str, dict | None]:
        """Each saved paper (`saved_paper_id`) and the metadata of its fullest card
        (`card_metadata`): a card with a title before one without, one with authors
        before one without, then the latest saved."""
        if self._cards is None:
            cards: dict[str, tuple[tuple[bool, bool], dict | None]] = {}
            for row in self._rows("SELECT arxiv_id,meta,added_at FROM library_items "
                                  "ORDER BY added_at,id", "library_items"):
                paper_id = saved_paper_id(row["arxiv_id"] or "")
                if paper_id is None:
                    continue
                metadata = card_metadata(row["meta"])
                rank = (metadata is not None, bool(metadata and metadata["authors"]))
                if paper_id not in cards or rank >= cards[paper_id][0]:
                    cards[paper_id] = (rank, metadata)
            self._cards = {paper_id: metadata for paper_id, (_, metadata) in cards.items()}
        return self._cards

    def _arxiv_metadata(self) -> dict[str, dict]:
        """What arXiv answered for each paper the snapshot holds its answer for, in the
        card's shape (`card_metadata`): only an answer that names a title."""
        if self._arxiv is None:
            self._arxiv = {}
            for key, body in sorted(self.objects.items()):
                match = _ARXIV_METADATA.fullmatch(key)
                if match is None:
                    continue
                try:
                    metadata = card_metadata(json.loads(body))
                except ValueError:
                    metadata = None
                if metadata is not None:
                    self._arxiv[match.group(1)] = metadata
        return self._arxiv

    # --- the snapshot's archives ------------------------------------------------------

    def metadata(self, paper_id: str, version: int) -> dict | None:
        """The paper's metadata from its index documents (title, authors, year, arXiv
        identifier, DOI, address), else from the card v1 kept with a saved paper (title,
        authors, year: `card_metadata`) when it names authors, else from what arXiv
        answered (title, authors), else from a card without authors, or None when none
        holds any."""
        for document in self.index_documents:
            if document.get("paperId") == paper_id and int(document.get("version", 0)) == version:
                return document
        key = saved_paper_id(paper_id) or paper_id
        card = self._saved_cards().get(key)
        if card is not None and card["authors"]:
            return card
        return self._arxiv_metadata().get(key) or card

    def embedded(self, paper_id: str, version: int) -> bool:
        """Whether v1's index holds vectors for this version (whose provenance is never
        proven, BR8.8)."""
        return any(
            document.get("paperId") == paper_id and int(document.get("version", 0)) == version
            and document.get("vector") for document in self.index_documents
        )

    object_key = staticmethod(object_key)

    def document(self, ref: str | None) -> dict | None:
        if not ref:
            return None
        ref = self.object_key(ref)
        if ref not in self.objects:
            return None
        try:
            value = json.loads(self.objects[ref])
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    # --- what is only counted -------------------------------------------------------------

    def not_in_scope(self) -> dict[str, list[str]]:
        """The source identifiers of each kind Q13 did not name."""
        result: dict[str, list[str]] = {}
        for kind in NOT_IN_SCOPE_KINDS:
            table, column = NOT_IN_SCOPE_TABLES[kind]
            if kind == "private-upload":
                # One opaque id per listed key under v1's upload prefixes; no body read.
                result[kind] = sorted({upload_source_id(item["key"]) for item in self.listing
                                       if str(item["key"]).startswith(UPLOAD_PREFIXES)})
                continue
            if table is None:
                result[kind] = []
                continue
            result[kind] = [str(row["source"]) for row in self._rows(
                f"SELECT {column}::text AS source FROM {table} ORDER BY 1", table)]
        return result
