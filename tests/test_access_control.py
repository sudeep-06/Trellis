"""Per-user document access control: policy, payload filter, post-filter, API tokens."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from entsearch import ui
from entsearch.access import (
    ADMIN,
    ALL_GROUPS,
    AccessPolicy,
    Principal,
    TokenError,
    parse_access_tokens,
)
from entsearch.answer import ACCESS_REFUSAL, REFUSAL
from entsearch.api import create_app
from entsearch.config import Settings
from entsearch.ingest import ingest
from entsearch.models import RetrievedChunk
from entsearch.service import SearchService
from entsearch.store import ChunkStore

ENG_DOC = "dsid_" + "e" * 32
PUBLIC_DOC = "dsid_" + "p" * 32
LEGAL_DOC = "dsid_" + "l" * 32
OPEN_GITHUB_DOC = "dsid_" + "o" * 32
ROOT = Path(__file__).resolve().parents[1]

DEMO_SOURCE_COUNTS = {
    "confluence": 75,
    "github": 50,
    "jira": 50,
    "hubspot": 30,
    "google_drive": 25,
    "linear": 25,
    "fireflies": 20,
    "gmail": 13,
    "slack": 12,
}
DEMO_SOURCE_GROUPS = {
    "github": ["group:engineering"],
    "jira": ["group:engineering"],
    "linear": ["group:engineering"],
    "hubspot": ["group:sales"],
    "gmail": ["group:sales"],
    "google_drive": ["group:hr"],
    "fireflies": ["group:hr"],
    "confluence": ["group:support"],
    "slack": ["group:support"],
}
# Gold doc id and whether the suggestion is deliberately restricted for that persona.
DEMO_SUGGESTION_GOLDS = {
    "Alice": [
        ("dsid_47fa00c889fb4446b0481efea384a7ce", False),
        ("dsid_d921e1d4282b45a7b4990e2366bedc05", False),
        ("dsid_ae068ee4aa9640159427cd941bef0238", False),
        ("dsid_8412db85d95a45f7bbfb14dacedb4d8b", False),
        ("dsid_94f011e1d2d04c89a4edc1d68ed9d855", True),
        ("dsid_46a4cb87db414e769f2df86f01626948", True),
    ],
    "Bob": [
        ("dsid_4b0f5e573e5e4ce8bbbcf370c3ea7eaa", False),
        ("dsid_94f011e1d2d04c89a4edc1d68ed9d855", False),
        ("dsid_509b34ee9a334f68a693e61dfbf558c4", False),
        ("dsid_398e6e782364403a9fcfc73cac68ac5c", False),
        ("dsid_47fa00c889fb4446b0481efea384a7ce", True),
        ("dsid_46a4cb87db414e769f2df86f01626948", True),
    ],
    "HR": [
        ("dsid_5fc2dba9f6ac4af2b49b4f546a4298d0", False),
        ("dsid_9eda2ec9cbda4188936246d888df1d0b", False),
        ("dsid_9ed01291d81947f49500df5fb28ab724", False),
        ("dsid_c054271735b541ba91e42c4dbe8a4883", False),
        ("dsid_ae068ee4aa9640159427cd941bef0238", True),
        ("dsid_46a4cb87db414e769f2df86f01626948", True),
    ],
    "Support": [
        ("dsid_46a4cb87db414e769f2df86f01626948", False),
        ("dsid_06682ba9559b4b2192ffe6dee7a7abba", False),
        ("dsid_c198dbbcf28a4c73ad1d705809634176", False),
        ("dsid_fa2d9f0bda0e4d6b9174ae6b15f7b37e", False),
        ("dsid_ae068ee4aa9640159427cd941bef0238", True),
        ("dsid_5fc2dba9f6ac4af2b49b4f546a4298d0", True),
    ],
    "Admin": [
        ("dsid_47fa00c889fb4446b0481efea384a7ce", False),
        ("dsid_d921e1d4282b45a7b4990e2366bedc05", False),
        ("dsid_4b0f5e573e5e4ce8bbbcf370c3ea7eaa", False),
        ("dsid_94f011e1d2d04c89a4edc1d68ed9d855", False),
        ("dsid_46a4cb87db414e769f2df86f01626948", False),
        ("dsid_5fc2dba9f6ac4af2b49b4f546a4298d0", False),
    ],
}

CORPUS = [
    {
        "doc_id": ENG_DOC,
        "source_type": "github",
        "title": "PR 812: reroute misrouted shard traffic",
        "content": "description:\nMisrouted shard traffic was caused by a stale routing table on the canary fleet. "
        "The fix pins the routing table version per shard.",
    },
    {
        "doc_id": PUBLIC_DOC,
        "source_type": "confluence",
        "title": "Company holiday calendar 2026",
        "content": "The holiday calendar lists the office closure dates for 2026. "
        "Offices close on 25 December and 1 January.",
    },
    {
        "doc_id": LEGAL_DOC,
        "source_type": "gmail",
        "title": "Settlement terms with vendor Aster",
        "content": "The settlement with vendor Aster sets a payment of 40,000 dollars in three instalments. "
        "The terms are confidential to the legal team.",
        "allowed_groups": ["group:legal"],
    },
    {
        "doc_id": OPEN_GITHUB_DOC,
        "source_type": "github",
        "title": "Public changelog for the SDK",
        "content": "The changelog lists every release of the public SDK, newest first.",
        "allowed_groups": ["group:all"],
    },
]

POLICY = {
    "default_groups": ["group:all"],
    "source_type_groups": {
        "github": ["group:engineering"],
        "gmail": ["group:all"],
    },
}

ENGINEER = Principal(subject="dev", groups=frozenset({"group:engineering"}))
SALES = Principal(subject="sales", groups=frozenset({"group:sales"}))
NOBODY = Principal(subject="intern", groups=frozenset())


# --- policy and tokens -----------------------------------------------------
def write_policy(tmp_path: Path) -> Path:
    path = tmp_path / "access_policy.json"
    path.write_text(json.dumps(POLICY), encoding="utf-8")
    return path


def test_policy_maps_source_type_and_prefers_explicit_groups(tmp_path: Path) -> None:
    policy = AccessPolicy.load(write_policy(tmp_path))
    assert policy.acl_for("github") == ["group:engineering"]
    assert policy.acl_for("confluence") == ["group:all"]
    assert policy.acl_for("github", ["group:legal", "group:audit"]) == [
        "group:audit",
        "group:legal",
    ]


def test_missing_policy_file_falls_back_to_public() -> None:
    policy = AccessPolicy.load("does/not/exist.json")
    assert policy.acl_for("github") == [ALL_GROUPS]


def test_demo_personas_map_to_policy_groups() -> None:
    policy = AccessPolicy.load(ROOT / "config" / "access_policy.json")
    assert [persona.label for persona in policy.demo_personas] == [
        "Alice (engineering)",
        "Bob (sales)",
        "HR",
        "Support",
        "Admin",
    ]
    personas = {persona.name: persona for persona in policy.demo_personas}
    assert personas["Alice"].groups == frozenset({"group:engineering"})
    assert personas["Bob"].groups == frozenset({"group:sales"})
    assert personas["HR"].groups == frozenset({"group:hr"})
    assert personas["Support"].groups == frozenset({"group:support"})
    assert personas["Admin"].groups == frozenset({ALL_GROUPS})
    assert policy.persona().name == "Admin"
    assert policy.persona().principal().sees_everything
    assert personas["Alice"].principal() == Principal(
        subject="alice", groups=frozenset({"group:engineering"})
    )
    assert personas["Bob"].principal().store_groups == ["group:all", "group:sales"]
    assert personas["HR"].principal().store_groups == ["group:all", "group:hr"]
    assert personas["Support"].principal().store_groups == ["group:all", "group:support"]

    policy_groups = set(policy.default_groups)
    for groups in policy.source_type_groups.values():
        policy_groups.update(groups)
    for persona in policy.demo_personas:
        assert persona.groups <= policy_groups


def test_parse_access_tokens_keeps_group_colons() -> None:
    tokens = parse_access_tokens("t1=alice:group:engineering|group:finance; t2=bob:group:sales")
    assert set(tokens) == {"t1", "t2"}
    assert tokens["t1"].subject == "alice"
    assert tokens["t1"].groups == frozenset({"group:engineering", "group:finance"})
    assert tokens["t2"].groups == frozenset({"group:sales"})


def test_parse_access_tokens_rejects_malformed_records() -> None:
    with pytest.raises(TokenError):
        parse_access_tokens("no-equals-sign")
    with pytest.raises(TokenError):
        parse_access_tokens("token=")


def test_anonymous_access_is_closed_by_default() -> None:
    settings = Settings(_env_file=None)  # ignore the local .env on purpose
    assert settings.allow_anonymous is False
    assert settings.access_tokens == ""


def test_can_read_public_restricted_and_admin() -> None:
    assert NOBODY.can_read([ALL_GROUPS]) is True  # public document
    assert NOBODY.can_read(["group:engineering"]) is False
    assert ENGINEER.can_read(["group:engineering"]) is True
    assert SALES.can_read(["group:engineering"]) is False
    assert ADMIN.can_read([]) is True
    assert NOBODY.store_groups == [ALL_GROUPS]
    assert ADMIN.store_groups is None


# --- index and retrieval ---------------------------------------------------
def local_settings(tmp_path: Path) -> Settings:
    return Settings(
        openrouter_api_key="",
        embedding_provider="hashing",
        # Test isolation: a local .env may point QDRANT_URL at a real server.
        qdrant_url="",
        qdrant_local_path=str(tmp_path / "qdrant"),
        qdrant_collection="acl",
        chunk_strategy="record",
        chunk_size=600,
        chunk_overlap=0,
        top_k=5,
        candidate_k=20,
        rerank_provider="lexical",
        generation_provider="extractive",
        access_policy_path=str(write_policy(tmp_path)),
    )


def index_corpus(tmp_path: Path, settings: Settings) -> dict:
    """Index the test corpus and close the writer, so the reader can take the lock."""
    corpus = tmp_path / "docs.jsonl"
    corpus.write_text("\n".join(json.dumps(doc) for doc in CORPUS), encoding="utf-8")
    store = ChunkStore(settings)
    summary = ingest(
        [corpus], settings, recreate=True, store=store, spool_path=tmp_path / "spool.jsonl"
    )
    store.close()
    return summary


def build(tmp_path: Path) -> tuple[Settings, SearchService]:
    settings = local_settings(tmp_path)
    summary = index_corpus(tmp_path, settings)
    assert summary["restricted_documents"] == 2  # the engineering doc and the legal doc
    return settings, SearchService(settings)


def doc_ids(chunks: list[RetrievedChunk]) -> set[str]:
    return {chunk.doc_id for chunk in chunks}


def test_acl_is_stored_on_every_chunk(tmp_path: Path) -> None:
    _, service = build(tmp_path)
    hits, _ = service.search("misrouted shard", mode="keyword", principal=ADMIN, rerank=False)
    eng = [c for c in hits if c.doc_id == ENG_DOC]
    assert eng and eng[0].acl == ["group:engineering"]
    service.close()


def test_engineering_doc_is_invisible_to_sales(tmp_path: Path) -> None:
    _, service = build(tmp_path)
    for mode in ("keyword", "semantic", "hybrid"):
        hits, _ = service.search("misrouted shard traffic routing table", mode=mode, principal=SALES)
        assert ENG_DOC not in doc_ids(hits), f"{mode} leaked a restricted document"

    hits, _ = service.search("misrouted shard traffic routing table", mode="hybrid", principal=ENGINEER)
    assert ENG_DOC in doc_ids(hits)
    service.close()


def test_public_document_is_readable_without_groups(tmp_path: Path) -> None:
    _, service = build(tmp_path)
    hits, _ = service.search("holiday calendar office closure", principal=NOBODY, rerank=False)
    assert PUBLIC_DOC in doc_ids(hits)
    assert ENG_DOC not in doc_ids(hits)
    service.close()


def test_explicit_public_acl_overrides_source_policy(tmp_path: Path) -> None:
    _, service = build(tmp_path)
    hits, _ = service.search("changelog public SDK releases", principal=SALES, rerank=False)
    assert OPEN_GITHUB_DOC in doc_ids(hits)
    service.close()


def test_legal_document_visible_only_to_legal_group(tmp_path: Path) -> None:
    _, service = build(tmp_path)
    legal = Principal(subject="counsel", groups=frozenset({"group:legal"}))
    hits, _ = service.search("settlement vendor Aster payment", principal=legal, rerank=False)
    assert LEGAL_DOC in doc_ids(hits)

    hits, _ = service.search("settlement vendor Aster payment", principal=SALES, rerank=False)
    assert LEGAL_DOC not in doc_ids(hits)
    service.close()


def test_answer_cites_only_documents_the_caller_may_see(tmp_path: Path) -> None:
    _, service = build(tmp_path)
    question = "What caused the misrouted shard traffic and how was it fixed?"

    sales = service.answer(question, principal=SALES)
    assert sales.refused is True
    assert sales.access_restricted is True
    assert sales.answer == ACCESS_REFUSAL
    assert sales.citations == []
    assert sales.contexts == []
    assert sales.retrieved_doc_ids == []

    engineer = service.answer(question, principal=ENGINEER)
    assert engineer.access_restricted is False
    assert ENG_DOC in {c.doc_id for c in engineer.citations}
    service.close()


def test_demo_corpus_maps_sources_counts_and_persona_visibility(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        openrouter_api_key="",
        embedding_provider="hashing",
        qdrant_url="",
        qdrant_local_path=str(tmp_path / "qdrant"),
        qdrant_collection="personas",
        rerank_provider="lexical",
        generation_provider="extractive",
        access_policy_path=str(ROOT / "config" / "access_policy.json"),
    )
    demo_path = ROOT / "data" / "demo_docs.jsonl"
    summary = ingest(
        [demo_path], settings, recreate=True, spool_path=tmp_path / "spool.jsonl"
    )
    assert summary["documents"] == 300

    rows = [
        json.loads(line)
        for line in demo_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 300
    assert len({row["doc_id"] for row in rows}) == 300
    assert dict(Counter(row["source_type"] for row in rows)) == DEMO_SOURCE_COUNTS
    for row in rows:
        assert row["content"].strip()
        assert row["allowed_groups"] == DEMO_SOURCE_GROUPS[row["source_type"]]
    restricted = sum(
        count
        for source, count in DEMO_SOURCE_COUNTS.items()
        if DEMO_SOURCE_GROUPS[source] != [ALL_GROUPS]
    )
    assert restricted == 300
    assert summary["restricted_documents"] == restricted

    policy = AccessPolicy.load(settings.access_policy_path)
    assert {
        source: list(groups) for source, groups in policy.source_type_groups.items()
    } == DEMO_SOURCE_GROUPS

    by_id = {row["doc_id"]: row for row in rows}
    assert set(ui.PERSONA_SUGGESTIONS) == set(DEMO_SUGGESTION_GOLDS)
    suggestion_texts: dict[str, tuple[str, ...]] = {}
    for persona_name, expected in DEMO_SUGGESTION_GOLDS.items():
        suggestions = ui.suggestions_for_persona(policy.persona(persona_name))
        assert len(suggestions) == 6
        assert len({item.text for item in suggestions}) == 6
        suggestion_texts[persona_name] = tuple(item.text for item in suggestions)
        if persona_name == "Admin":
            assert all(not item.restricted for item in suggestions)
        else:
            assert [item.restricted for item in suggestions] == [
                False,
                False,
                False,
                False,
                True,
                True,
            ]
        principal = policy.persona(persona_name).principal()
        for suggestion, (gold_id, is_restricted) in zip(suggestions, expected):
            assert suggestion.restricted is is_restricted
            assert gold_id in by_id
            groups = set(DEMO_SOURCE_GROUPS[by_id[gold_id]["source_type"]])
            allowed = (
                principal.sees_everything
                or ALL_GROUPS in groups
                or bool(principal.groups & groups)
            )
            assert allowed is not is_restricted
    assert len(set(suggestion_texts.values())) == len(suggestion_texts)

    service = SearchService(settings)
    for persona_name, expected in DEMO_SUGGESTION_GOLDS.items():
        principal = policy.persona(persona_name).principal()
        suggestions = ui.suggestions_for_persona(policy.persona(persona_name))
        for suggestion, (gold_id, is_restricted) in zip(suggestions, expected):
            answer = service.answer(suggestion.text, principal=principal)
            if is_restricted:
                assert answer.refused is True
                assert answer.access_restricted is True
                assert answer.answer == ACCESS_REFUSAL
                assert answer.citations == []
                assert answer.contexts == []
                assert answer.retrieved_doc_ids == []
                gold_doc = by_id[gold_id]
                assert gold_id not in answer.answer
                assert gold_doc["title"] not in answer.answer
            else:
                assert answer.refused is False
                assert answer.access_restricted is False
                assert gold_id in {citation.doc_id for citation in answer.citations}

    for persona_name in ("Alice", "Bob", "HR", "Support"):
        principal = policy.persona(persona_name).principal()
        answer = service.answer("What is the capital of France?", principal=principal)
        assert answer.refused is True
        assert answer.access_restricted is False
        assert answer.answer == REFUSAL

    alice = policy.persona("Alice").principal()
    bob = policy.persona("Bob").principal()
    cost_question = ui.suggestions_for_persona(policy.persona("Alice"))[0].text
    cost_id = DEMO_SUGGESTION_GOLDS["Alice"][0][0]
    acme_question = ui.suggestions_for_persona(policy.persona("Bob"))[0].text
    acme_id = DEMO_SUGGESTION_GOLDS["Bob"][0][0]
    bob_engineering = service.answer(cost_question, principal=bob)
    alice_sales = service.answer(acme_question, principal=alice)
    assert bob_engineering.access_restricted is True
    assert alice_sales.access_restricted is True
    assert cost_id not in bob_engineering.retrieved_doc_ids
    assert acme_id not in alice_sales.retrieved_doc_ids
    assert bob_engineering.citations == [] and alice_sales.citations == []
    service.close()


def test_expand_to_documents_skips_restricted_neighbours(tmp_path: Path) -> None:
    _, service = build(tmp_path)
    hits, _ = service.search("misrouted shard", mode="keyword", principal=ADMIN, rerank=False)
    eng = [c for c in hits if c.doc_id == ENG_DOC]

    expanded = service.retriever.expand_to_documents(eng[:1], principal=SALES)
    assert [c.doc_id for c in expanded] == [ENG_DOC]  # the hit itself, no extras
    service.close()


# --- API -------------------------------------------------------------------
def api_settings(tmp_path: Path) -> Settings:
    return local_settings(tmp_path)


def test_api_rejects_missing_and_unknown_tokens(tmp_path: Path, monkeypatch) -> None:
    settings = api_settings(tmp_path)
    settings.access_tokens = "eng-token=dev:group:engineering"
    settings.allow_anonymous = False
    index_corpus(tmp_path, settings)
    monkeypatch.setattr("entsearch.api.get_settings", lambda: settings)

    with TestClient(create_app()) as client:
        missing = client.post("/answer", json={"query": "misrouted shard"})
        assert missing.status_code == 401
        assert missing.headers["www-authenticate"] == "Bearer"

        unknown = client.post(
            "/search", json={"query": "misrouted shard"}, headers={"Authorization": "Bearer nope"}
        )
        assert unknown.status_code == 401

        health = client.get("/health").json()
        assert health["access_control"]["tokens_configured"] is True
        assert health["access_control"]["anonymous_allowed"] is False


def test_api_token_scopes_search_and_answer(tmp_path: Path, monkeypatch) -> None:
    settings = api_settings(tmp_path)
    settings.access_tokens = "eng-token=dev:group:engineering;sales-token=sales:group:sales"
    settings.allow_anonymous = False
    index_corpus(tmp_path, settings)
    monkeypatch.setattr("entsearch.api.get_settings", lambda: settings)

    question = "What caused the misrouted shard traffic and how was it fixed?"
    with TestClient(create_app()) as client:
        eng = client.post(
            "/answer",
            json={"query": question, "top_k": 5},
            headers={"Authorization": "Bearer eng-token"},
        )
        assert eng.status_code == 200
        assert ENG_DOC in {c["doc_id"] for c in eng.json()["citations"]}

        sales = client.post(
            "/answer",
            json={"query": question, "top_k": 5},
            headers={"Authorization": "Bearer sales-token"},
        )
        assert sales.status_code == 200
        assert sales.json()["access_restricted"] is True
        assert sales.json()["refused"] is True
        assert sales.json()["answer"] == ACCESS_REFUSAL
        assert sales.json()["citations"] == []
        assert sales.json()["contexts"] == []
        assert ENG_DOC not in sales.json()["answer"]

        sales_search = client.post(
            "/search",
            json={"query": "misrouted shard traffic", "top_k": 5},
            headers={"Authorization": "Bearer sales-token"},
        )
        assert ENG_DOC not in {r["doc_id"] for r in sales_search.json()["results"]}

        key_header = client.post(
            "/search",
            json={"query": "misrouted shard traffic", "top_k": 5},
            headers={"X-API-Key": "eng-token"},
        )
        assert key_header.status_code == 200
        assert ENG_DOC in {r["doc_id"] for r in key_header.json()["results"]}


def test_api_anonymous_admin_when_no_tokens_configured(tmp_path: Path, monkeypatch) -> None:
    settings = api_settings(tmp_path)
    settings.access_tokens = ""
    settings.allow_anonymous = True
    index_corpus(tmp_path, settings)
    monkeypatch.setattr("entsearch.api.get_settings", lambda: settings)

    with TestClient(create_app()) as client:
        response = client.post("/search", json={"query": "misrouted shard traffic", "top_k": 5})
        assert response.status_code == 200
        assert ENG_DOC in {r["doc_id"] for r in response.json()["results"]}
