"""The snapshot's tar archives and the migration's identities (U8 plan Step 31; BR8.11,
BR8.12, BR4.3).

An archive carries its members' checksums in a manifest written first; reading it back
refuses a member outside the archive's form, a repeated or unreadable or missing
manifest, a member the manifest does not list and a member whose bytes changed. The
migration's canonical paper identity prefers the arXiv identifier, then the DOI, then a
bounded key, and refuses a paper with none.
"""

from __future__ import annotations

import io
import json
import tarfile

import pytest

from backend.modules.operations.migration import identities
from docsuri_ops.backup_agent import archives
from docsuri_ops.backup_agent.archives import ArchiveRefused, pack, unpack_bytes, verify


def raw_tar(entries: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name, payload in entries:
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def manifest(**members: str) -> bytes:
    return json.dumps({"members": members}).encode()


def test_a_packed_archive_reads_back_and_verifies(tmp_path):
    payload = pack({"b.json": b"{}", "a/doc.json": b"[1]"})
    assert unpack_bytes(payload) == {"a/doc.json": b"[1]", "b.json": b"{}"}
    assert pack({"b.json": b"{}", "a/doc.json": b"[1]"}) == payload  # deterministic
    path = tmp_path / "part.tar"
    path.write_bytes(payload)
    assert verify(path)
    path.write_bytes(payload[:100])
    assert not verify(path)


def test_a_private_upload_key_from_v1_packs_and_reads_back():
    # v1 keeps private uploads under `doc-model/userdoc:<uuid>/` (v1_source).
    key = "doc-model/userdoc:02c84aac-ddb1-589e-9bd1-f2a662100083/v1.json"
    assert unpack_bytes(pack({key: b"{}"})) == {key: b"{}"}


@pytest.mark.parametrize("name", ["../escape", "/absolute", archives.MANIFEST, ""])
def test_a_member_outside_the_form_is_not_packed(name):
    with pytest.raises(ArchiveRefused):
        pack({name: b"x"})


@pytest.mark.parametrize("entries", [
    [("doc.json", b"x")],  # no manifest
    [(archives.MANIFEST, b"not json"), ("doc.json", b"x")],
    [(archives.MANIFEST, manifest()), (archives.MANIFEST, manifest())],
    [(archives.MANIFEST, manifest(**{"doc.json": "0" * 64})), ("../doc.json", b"x")],
    [(archives.MANIFEST, manifest()), ("doc.json", b"x")],  # a member not listed
    [(archives.MANIFEST, manifest(**{"doc.json": "0" * 64})), ("doc.json", b"x")],
], ids=["missing", "unreadable", "repeated", "unsafe-name", "unlisted", "changed"])
def test_an_archive_that_differs_from_its_manifest_is_refused(entries):
    with pytest.raises(ArchiveRefused):
        unpack_bytes(raw_tar(entries))


def test_a_snapshot_records_each_parts_size(tmp_path, clock):
    """Step 71(e), NFR7.14: the take records each part's size from the agent's receipts
    on the copy, outside the parts file and its digest."""
    from backend.modules.operations.retained_copies import RetainedCopies
    from backend.u8_policy import SYNTHETIC_OPERATIONS
    from docsuri_ops.migration.snapshot import Snapshot
    from tests.u8_service_operations_integration import recovery_flows as rf

    sizes = {"index": 2048, "objects": 4096}
    calls: list = []

    def dump(kind, record_id, decided):
        calls.append(("dump", kind))
        return {"location": f"archives/{record_id}-database.archive", "sha256": "a" * 64,
                "size": 1024, "databaseBytes": 1048576, "integrity": "passed",
                "docModelRefs": ["s3://v1-bucket/doc-model/b/v1.json"], "savedPaperIds": []}

    def stream(header, payload):
        calls.append(("stream", header["part"]))
        return {"location": f"archives/{header['recordId']}-{header['part']}.archive",
                "sha256": header["sha256"], "size": sizes[header["part"]],
                "integrity": "passed"}

    ledger = rf.open_ledger(tmp_path, clock)
    try:
        copies = RetainedCopies(ledger, SYNTHETIC_OPERATIONS, clock=clock)
        asked: list = []

        def objects(wanted):
            asked.append(set(wanted))
            return {"doc-model/b/v1.json": b"{}"}

        snapshot = Snapshot(copies, dump=dump, stream=stream,
                            index=lambda: [{"id": 1, "paperId": "a", "version": 2}],
                            objects=objects, evidence=tmp_path / "evidence")
        record = snapshot.record("dry-run-snapshot", "run-fixture")
        taken = snapshot.take(record)
        assert calls == [("dump", "dry-run-snapshot"), ("stream", "index"),
                         ("stream", "objects")]
        # Only the models the import can read: the agent's references and the index's
        # own pairs (L1-37 as revised on 2026-12-16).
        assert asked == [{"doc-model/b/v1.json", "doc-model/a/v2.json"}]
        assert taken["partSizes"] == {"database": 1024, "index": 2048, "objects": 4096}
        assert taken["sourceDatabaseBytes"] == 1048576
        parts = snapshot.verified_parts(taken)  # its checksum is unchanged
        assert set(parts) == {"database", "index", "objects"}
        assert all(set(value) == {"path", "sha256"} for value in parts.values())
    finally:
        ledger.close()


def test_bytes_that_are_no_archive_are_refused():
    with pytest.raises(ArchiveRefused):
        unpack_bytes(b"\x00" * 10 + b"not a tar archive")


def test_the_canonical_paper_prefers_arxiv_then_doi_then_a_key():
    assert identities.canonical_paper(arxiv="arXiv:1706.03762v5") == "arxiv:1706.03762"
    assert identities.canonical_paper(arxiv="not an id", doi="doi:10.1000/ABC") == (
        "doi:10.1000/abc")
    assert identities.canonical_paper(doi="nonsense", key="Local-Paper-1") == (
        "key:local-paper-1")
    for given in ({}, {"arxiv": "x", "doi": "y", "key": "#bad key#"}):
        with pytest.raises(ValueError):
            identities.canonical_paper(**given)


def test_identities_refuse_values_outside_their_bounds():
    assert identities.arxiv_parts("hep-th/9901001v2") == ("hep-th/9901001", 2)
    assert identities.arxiv_parts("") is None
    assert identities.version_identity("arxiv:1706.03762", 2) == "arxiv:1706.03762@v2"
    for version in (0, 10000, "2", True):
        with pytest.raises(ValueError):
            identities.version_identity("arxiv:1706.03762", version)
    with pytest.raises(ValueError):
        identities.target_id("not-a-kind", "x")
    kind = sorted(identities.KINDS)[0]
    with pytest.raises(ValueError):
        identities.target_id(kind, "")
    assert identities.target_id(kind, "1") == identities.target_id(kind, "1")


def test_the_models_the_import_can_read_are_the_references_and_the_index_pairs():
    """L1-37 as revised on 2026-12-16: the copy holds the models v1's paper versions name
    and each public index pair's default model, nothing else."""
    from backend.modules.operations.migration.v1_source import model_keys

    keys = model_keys(["s3://v1-bucket/doc-model/x/v3.json", "doc-model/y/v1.json", "s3://b"],
                      [{"paperId": "p", "version": 1}, {"paperId": "p", "version": 1},
                       {"paperId": "userdoc:u", "version": 1}, {"paperId": "q"},
                       {"paperId": "r", "version": 0}])
    assert keys == {"doc-model/x/v3.json", "doc-model/y/v1.json", "doc-model/p/v1.json"}


def test_the_bucket_reader_copies_only_wanted_public_models_and_lists_the_rest():
    """An orphan model, a private document's model and an upload are listed and never
    read, even when a reference names them; the wanted public model is copied."""
    import io

    from backend.modules.operations.migration.v1_source import LISTING_MEMBER, split_listing
    from docsuri_ops.migration.snapshot import BucketObjects

    stored = {"doc-model/p/v1.json": b"{}", "doc-model/orphan/v1.json": b"{}",
              "doc-model/userdoc:0123/v1.json": b"{}", "uploads/evidence/a/b/c.pdf": b"%PDF"}

    class Store:
        def __init__(self):
            self.asked: list[str] = []

        def list_objects_v2(self, **options):
            return {"Contents": [{"Key": key, "Size": len(body), "ETag": '"e"'}
                                 for key, body in stored.items()], "IsTruncated": False}

        def get_object(self, *, Bucket, Key):
            self.asked.append(Key)
            return {"Body": io.BytesIO(stored[Key])}

    store = Store()
    read = BucketObjects(store, "v1-bucket")(
        {"doc-model/p/v1.json", "doc-model/userdoc:0123/v1.json", "uploads/evidence/a/b/c.pdf",
         "doc-model/missing/v1.json"})
    assert store.asked == ["doc-model/p/v1.json"]
    assert set(read) == {"doc-model/p/v1.json", LISTING_MEMBER}
    assert {item["key"] for item in split_listing(read[LISTING_MEMBER])} == set(stored)


@pytest.mark.parametrize("receipt", [{}, {"docModelRefs": "doc-model/a/v1.json"},
                                     {"docModelRefs": [1]}],
                         ids=["missing", "not-a-list", "not-text"])
def test_a_dump_receipt_without_its_references_is_refused(receipt):
    from docsuri_ops.migration.snapshot import SnapshotRefused, _references

    with pytest.raises(SnapshotRefused) as refused:
        _references(receipt)
    assert refused.value.reason == "v1-references-refused"


@pytest.mark.parametrize("receipt", [{"docModelRefs": []},
                                     {"docModelRefs": [], "savedPaperIds": "2406.13200v1"},
                                     {"docModelRefs": [], "savedPaperIds": [7]}],
                         ids=["missing", "not-a-list", "not-text"])
def test_a_dump_receipt_without_its_saved_papers_is_refused(receipt):
    """Your decision of 2026-12-19: the agent answers the saved papers beside the
    references, and a receipt without them is refused rather than read as none."""
    from docsuri_ops.migration.snapshot import SnapshotRefused, _references

    with pytest.raises(SnapshotRefused) as refused:
        _references(receipt, "savedPaperIds")
    assert refused.value.reason == "v1-references-refused"


# --- the saved papers v1 never held (your decisions of 2026-12-19) ---------------------------


def test_the_models_wanted_include_every_version_of_each_saved_paper():
    """A saved paper's versions are known only to the bucket's listing, so it is wanted by
    paper; iterating the keys still gives only the named ones."""
    from backend.modules.operations.migration.v1_source import (
        model_keys,
        model_paper,
        saved_paper_id,
    )

    keys = model_keys(["doc-model/x/v3.json"], [{"paperId": "p", "version": 1}],
                      ["2406.13200v1", "arXiv:1910.01108", "not an id", "userdoc:u"])
    assert set(keys) == {"doc-model/x/v3.json", "doc-model/p/v1.json"}
    assert keys.saved == {"2406.13200", "1910.01108"}
    for key in ("doc-model/x/v3.json", "doc-model/p/v1.json", "doc-model/2406.13200/v1.json",
                "doc-model/2406.13200/v2.json", "doc-model/1910.01108/v4.json"):
        assert key in keys
    for key in ("doc-model/x/v1.json", "doc-model/2406.13200/figure.json",
                "doc-model/2406.13200/v0.json", "assets/2406.13200/v1/a.webp",
                "doc-model/userdoc:u/v1.json", "doc-model/2406.1320/v1.json", 7):
        assert key not in keys
    assert model_paper("doc-model/2406.13200/v2.json") == ("2406.13200", 2)
    assert model_paper("doc-model/hep-th/9901001/v1.json") == ("hep-th/9901001", 1)
    for key in ("doc-model/userdoc:u/v1.json", "doc-model/p/v10000.json", "arxiv/p/v1.json"):
        assert model_paper(key) is None
    assert saved_paper_id("arXiv:2406.13200v1") == "2406.13200"
    assert saved_paper_id("hep-th/9901001v2") == "hep-th/9901001"
    assert saved_paper_id("not an id") is None


def test_a_saved_papers_card_gives_its_title_authors_and_year():
    from backend.modules.operations.migration.v1_source import card_metadata

    card = {"title": "A saved paper", "authors": ["A. One", "", 3, "B. Two"], "year": 2025,
            "arxivId": "2406.13200v1", "arxivUrl": "https://arxiv.org/abs/2406.13200v1"}
    assert card_metadata(card) == {"title": "A saved paper", "authors": ["A. One", "B. Two"],
                                   "year": 2025}
    assert card_metadata(json.dumps(card)) == card_metadata(card)
    assert card_metadata({"title": "No authors", "year": "2025"}) == {
        "title": "No authors", "authors": []}
    for meta in ({}, {"title": " "}, {"title": 7}, [], "not json", None):
        assert card_metadata(meta) is None


def test_the_bucket_reader_copies_every_version_of_a_saved_papers_model():
    import io

    from backend.modules.operations.migration.v1_source import LISTING_MEMBER, model_keys
    from docsuri_ops.migration.snapshot import BucketObjects

    stored = {"doc-model/2503.18888/v1.json": b"{}", "doc-model/2503.18888/v2.json": b"{}",
              "doc-model/2101.00009/v1.json": b"{}", "summaries/2503.18888/v1.json": b"{}"}

    class Store:
        def __init__(self):
            self.asked: list[str] = []

        def list_objects_v2(self, **options):
            return {"Contents": [{"Key": key, "Size": len(body), "ETag": '"e"'}
                                 for key, body in stored.items()], "IsTruncated": False}

        def get_object(self, *, Bucket, Key):
            self.asked.append(Key)
            return {"Body": io.BytesIO(stored[Key])}

    store = Store()
    read = BucketObjects(store, "v1-bucket")(model_keys([], [], ["2503.18888v1"]))
    assert store.asked == ["doc-model/2503.18888/v1.json", "doc-model/2503.18888/v2.json"]
    assert set(read) == {*store.asked, LISTING_MEMBER}


def test_a_snapshot_asks_arxiv_only_for_saved_papers_v1_has_no_metadata_of(tmp_path, clock):
    from backend.modules.operations.retained_copies import RetainedCopies
    from backend.u8_policy import SYNTHETIC_OPERATIONS
    from docsuri_ops.migration.snapshot import Snapshot
    from tests.u8_service_operations_integration import recovery_flows as rf

    streamed: dict = {}

    def dump(kind, record_id, decided):
        return {"location": f"archives/{record_id}-database.archive", "sha256": "a" * 64,
                "size": 1, "integrity": "passed", "docModelRefs": [],
                "savedPaperIds": ["2406.13200v1", "1910.01108", "1706.03762v5"]}

    def stream(header, payload):
        streamed[header["part"]] = payload
        return {"location": f"archives/{header['recordId']}-{header['part']}.archive",
                "sha256": header["sha256"], "size": len(payload), "integrity": "passed"}

    def objects(wanted):
        assert "doc-model/2406.13200/v1.json" in wanted
        return {"doc-model/2406.13200/v1.json": b"{}", "doc-model/1706.03762/v5.json": b"{}"}

    asked: list = []

    def arxiv(saved, indexed, modelled):
        asked.append((list(saved), set(indexed), set(modelled)))
        return {"arxiv/1910.01108/metadata.json": b"{}", "arxiv/1910.01108/v4.json": b"{}"}

    ledger = rf.open_ledger(tmp_path, clock)
    try:
        copies = RetainedCopies(ledger, SYNTHETIC_OPERATIONS, clock=clock)
        snapshot = Snapshot(copies, dump=dump, stream=stream,
                            index=lambda: [{"paperId": "1706.03762", "version": 5}],
                            objects=objects, evidence=tmp_path / "evidence", arxiv=arxiv)
        snapshot.take(snapshot.record("dry-run-snapshot", "run-fixture"))
    finally:
        ledger.close()
    assert asked == [(["2406.13200v1", "1910.01108", "1706.03762v5"], {"1706.03762"},
                      {"2406.13200", "1706.03762"})]
    assert set(unpack_bytes(streamed["objects"])) == {
        "doc-model/2406.13200/v1.json", "doc-model/1706.03762/v5.json",
        "arxiv/1910.01108/metadata.json", "arxiv/1910.01108/v4.json"}


# --- what arXiv answers (your decision of 2026-12-19, "fetch the authors from arXiv") ---------

BODY = "This is a full paragraph of body prose for the saved paper. " * 12
PAGE = ('<html><head><title>[{id}] {title}</title></head><body>'
        '<article class="ltx_document"><h1 class="ltx_title ltx_title_document">{title}</h1>'
        '<section class="ltx_section" id="S1"><h2 class="ltx_title ltx_title_section">'
        '1 Introduction</h2><div class="ltx_para"><p class="ltx_p">{body}</p></div></section>'
        '</article></body></html>')
FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
{entries}
</feed>"""
ENTRY = """<entry><id>http://arxiv.org/abs/{id}</id><title>{title}</title>
<summary>An abstract.</summary>{authors}</entry>"""


def entry(arxiv_id: str, title: str, authors: list[str]) -> str:
    names = "".join(f"<author><name>{name}</name></author>" for name in authors)
    return ENTRY.format(id=arxiv_id, title=title, authors=names)


class Arxiv:
    """arXiv's two hosts, recorded: the API answers `papers`, ar5iv answers `pages`."""

    def __init__(self, papers: dict[str, tuple[int, str, list[str]]], pages: dict[str, str],
                 *, api_status: int = 200):
        self.papers, self.pages, self.api_status = papers, pages, api_status
        self.asked: list[str] = []

    def handle(self, request):
        import httpx

        self.asked.append(str(request.url))
        if request.url.host == "export.arxiv.org":
            ids = request.url.params["id_list"].split(",")
            entries = [entry(f"{key}v{self.papers[key][0]}", *self.papers[key][1:])
                       for key in ids if key in self.papers]
            # The API's own answer for an identifier it does not know.
            entries.append("<entry><id>http://arxiv.org/api/errors#bad</id>"
                           "<title>Error</title><summary>bad id</summary></entry>")
            return httpx.Response(self.api_status, text=FEED.format(entries="".join(entries)),
                                  headers={"content-type": "application/atom+xml"})
        key = request.url.path.rsplit("/", 1)[-1]
        if key == "redirected":
            return httpx.Response(302, headers={"location": "https://example.com/elsewhere"})
        if key not in self.pages:
            return httpx.Response(404, text="not found", headers={"content-type": "text/html"})
        return httpx.Response(200, text=self.pages[key],
                              headers={"content-type": "text/html; charset=utf-8"})

    def papers_step(self, pauses: list):
        import datetime as dt

        import httpx

        from docsuri_ops.migration.arxiv import ArxivPapers

        return ArxivPapers(transport_factory=lambda: httpx.MockTransport(self.handle),
                           pause=pauses.append,
                           clock=lambda: dt.datetime(2026, 12, 19, tzinfo=dt.UTC))


def test_arxiv_answers_metadata_for_each_and_a_model_only_where_v1_built_none():
    from backend.modules.corpus.limits import PRODUCTION_LIMITS
    from backend.modules.corpus.paper_import import convert
    from docsuri_ops.migration.arxiv import PAUSE_SECONDS

    site = Arxiv({"1910.01108": (4, "DistilBERT", ["V. Sanh", "L. Debut"]),
                  "2406.13200": (1, "Modelled", ["A. One"]),
                  "2604.02488": (2, "Abstract only", ["B. Two"])},
                 {"1910.01108": PAGE.format(id="1910.01108", title="DistilBERT", body=BODY),
                  "2604.02488": PAGE.format(id="2604.02488", title="Abstract only",
                                            body="Too short.")})
    pauses: list = []
    members = site.papers_step(pauses).supplement(
        ["1910.01108", "2406.13200v1", "2604.02488v1", "2604.02488v2", "1706.03762v5", "x"],
        {"1706.03762"}, {"2406.13200"})
    assert site.asked == [
        "https://export.arxiv.org/api/query?id_list=1910.01108%2C2406.13200%2C2604.02488"
        "&max_results=3",
        "https://ar5iv.labs.arxiv.org/html/1910.01108",
        "https://ar5iv.labs.arxiv.org/html/2604.02488"]
    assert pauses == [PAUSE_SECONDS, PAUSE_SECONDS]  # one every three seconds
    assert sorted(members) == ["arxiv/1910.01108/metadata.json", "arxiv/1910.01108/v4.json",
                               "arxiv/2406.13200/metadata.json", "arxiv/2604.02488/metadata.json"]
    assert json.loads(members["arxiv/1910.01108/metadata.json"]) == {
        "arxivId": "1910.01108", "version": 4, "title": "DistilBERT",
        "authors": ["V. Sanh", "L. Debut"]}
    model = json.loads(members["arxiv/1910.01108/v4.json"])
    assert model["meta"]["paperId"] == "1910.01108" and model["meta"]["version"] == 4
    assert model["meta"]["provenance"]["sourceTier"] == "ar5iv"
    assert convert(model, PRODUCTION_LIMITS)["chunks"]


def test_arxiv_unanswered_leaves_the_papers_out_and_the_copy_goes_on():
    site = Arxiv({"1910.01108": (4, "DistilBERT", ["V. Sanh"])}, {}, api_status=503)
    assert site.papers_step([]).supplement(["1910.01108"], set(), set()) == {}
    # A page ar5iv lacks, and a redirect away from arXiv, give metadata and no model.
    site = Arxiv({"1910.01108": (4, "DistilBERT", ["V. Sanh"]),
                  "redirected": (1, "Elsewhere", ["C. Three"])}, {})
    members = site.papers_step([]).supplement(["1910.01108", "redirected"], set(), set())
    assert sorted(members) == ["arxiv/1910.01108/metadata.json"]
    assert site.papers_step([]).supplement([], set(), set()) == {}


def test_the_feed_parser_keeps_only_entries_naming_a_versioned_arxiv_id():
    from docsuri_ops.migration.arxiv import Refused, parse_feed

    body = FEED.format(entries="".join([
        entry("1910.01108v4", "  DistilBERT,\n  a distilled  BERT ", ["V. Sanh", " "]),
        entry("2006.06195", "No version", ["A. One"]),
        entry("2604.02488v1", " ", ["B. Two"]),
    ])).encode()
    assert parse_feed(body) == {"1910.01108": {
        "arxivId": "1910.01108", "version": 4, "title": "DistilBERT, a distilled BERT",
        "authors": ["V. Sanh"], "abstract": "An abstract."}}
    with pytest.raises(Refused):
        parse_feed(b"<not xml")
