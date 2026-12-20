from __future__ import annotations

import threading

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from runway.capture.service import CaptureService
from runway.config import Settings
from runway.db.base import Database
from runway.db.models import (
    Channel,
    Post,
    RepresentationRecord,
    RepresentationSet,
    RepresentationSetItem,
)
from runway.db.repositories import get_channel
from runway.intelligence.embeddings import (
    ActiveRepresentationResolver,
    DeterministicTextEmbeddingProvider,
    RepresentationProviderRegistry,
    RepresentationResult,
    RepresentationStore,
    content_hash,
)
from runway.intelligence.representation_sets import (
    REQUIRED_CHALLENGER_ACTIVATION_GATES,
    RepresentationSetService,
)


class FixtureTextProvider(DeterministicTextEmbeddingProvider):
    name = "fixture-v2"
    model = "signed-subword-concepts-fixture"
    version = "2"

    def __init__(self) -> None:
        super().__init__(dimensions=128)


def _finish_backfill(
    service: RepresentationSetService,
    representation_set_id: int,
) -> None:
    for _ in range(20):
        result = service.backfill(representation_set_id, batch_size=2)
        if result["complete"] == result["expected"]:
            return
    raise AssertionError("resumable representation backfill did not finish")


def test_representation_set_plan_resume_validate_activate_and_rollback(
    database: Database,
    settings: Settings,
) -> None:
    CaptureService(database, settings).run_fixture()
    registry = RepresentationProviderRegistry()
    registry.register_text("fixture-v2", FixtureTextProvider())
    service = RepresentationSetService(database, settings, registry)

    first = service.plan_history("text")
    repeated = service.plan_history("text")
    assert repeated["representation_set_id"] == first["representation_set_id"]
    assert repeated["created"] is False

    first_id = int(first["representation_set_id"])
    partial = service.backfill(first_id, batch_size=2)
    assert partial["batch_completed"] == 2
    with pytest.raises(ValueError, match="complete, validated"):
        service.activate(first_id, reason="must fail closed")

    _finish_backfill(service, first_id)
    validated = service.validate(first_id)
    assert validated["valid"] is True
    assert validated["coverage"] == 1.0
    assert service.activate(first_id, reason="fixture baseline")["active"] is True

    second = service.plan_history("text", provider_name="fixture-v2")
    second_id = int(second["representation_set_id"])
    _finish_backfill(service, second_id)
    assert service.validate(second_id)["valid"] is True
    with pytest.raises(ValueError, match="requires passing evaluation gates"):
        service.activate(
            second_id,
            reason="incomplete fixture challenger evaluation",
            gate_results={"quality_non_regression": True},
        )
    activated = service.activate(
        second_id,
        reason="fixture challenger",
        gate_results={gate: True for gate in REQUIRED_CHALLENGER_ACTIVATION_GATES},
    )
    assert activated["active"] is True
    with database.session() as session:
        channel_id = get_channel(session, settings.channel_handle).id
    resolved_provider, resolution = ActiveRepresentationResolver(database, registry).resolve(
        channel_id,
        modality="text",
    )
    assert resolved_provider.name == "fixture-v2"
    assert resolution.representation_set_id == second_id
    assert resolution.resolution == "active_set"
    with pytest.raises(LookupError, match="not fall back"):
        ActiveRepresentationResolver(database).resolve(
            channel_id,
            modality="text",
        )
    with database.session() as session:
        assert session.get(RepresentationSet, first_id).status == "superseded"  # type: ignore[union-attr]
        assert session.get(RepresentationSet, second_id).active is True  # type: ignore[union-attr]

    restored = service.rollback(second_id, reason="fixture rollback")
    assert restored["representation_set_id"] == first_id
    assert restored["active"] is True


def test_representation_store_exact_cache_active_resolution_and_stale_marking(
    database: Database,
    settings: Settings,
) -> None:
    CaptureService(database, settings).run_fixture()
    service = RepresentationSetService(database, settings)
    planned = service.plan_history("text")
    set_id = int(planned["representation_set_id"])
    _finish_backfill(service, set_id)
    assert service.validate(set_id)["valid"] is True
    service.activate(set_id, reason="cache fixture")

    store = RepresentationStore(database)
    with database.session() as session:
        channel = get_channel(session, settings.channel_handle)
        post = session.scalar(select(Post).order_by(Post.id).limit(1))
        assert post is not None
        channel_id = channel.id
        post_id = post.id
        source_hash = content_hash(post.caption or "")
    active = store.get_active(
        channel_id=channel_id,
        scope="historical_text",
        purpose="historical_caption_semantics",
        entity_type="post",
        entity_id=post_id,
        field="caption",
        source_content_hash=source_hash,
    )
    assert active is not None
    assert store.diagnostics()["active_hits"] == 1

    calls = 0
    provider = DeterministicTextEmbeddingProvider()

    def produce() -> object:
        nonlocal calls
        calls += 1
        return provider.embed_text("cache me", purpose="candidate_text")

    first = store.get_or_create(
        channel_id=channel_id,
        entity_type="fixture",
        entity_id=1,
        field="text",
        modality="text",
        purpose="candidate_text",
        provider=provider.name,
        model=provider.model,
        model_version=provider.version,
        source_content_hash=content_hash("cache me"),
        configuration_hash=provider.configuration_fingerprint,
        producer=produce,  # type: ignore[arg-type]
    )
    second = store.get_or_create(
        channel_id=channel_id,
        entity_type="fixture",
        entity_id=1,
        field="text",
        modality="text",
        purpose="candidate_text",
        provider=provider.name,
        model=provider.model,
        model_version=provider.version,
        source_content_hash=content_hash("cache me"),
        configuration_hash=provider.configuration_fingerprint,
        producer=produce,  # type: ignore[arg-type]
    )
    assert first.id == second.id
    assert calls == 1

    assert (
        store.mark_stale(
            channel_id=channel_id,
            entity_type="post",
            entity_id=post_id,
            field="caption",
            current_source_content_hash=content_hash("changed"),
        )
        == 1
    )
    assert (
        store.active_set(
            channel_id=channel_id,
            scope="historical_text",
            purpose="historical_caption_semantics",
        )
        is None
    )
    with database.session() as session:
        item = session.scalar(
            select(RepresentationSetItem).where(
                RepresentationSetItem.representation_set_id == set_id,
                RepresentationSetItem.entity_id == post_id,
            )
        )
        assert item is not None
        assert item.status == "stale"


def test_invalid_vectors_cannot_validate_or_activate(
    database: Database,
    settings: Settings,
) -> None:
    CaptureService(database, settings).run_fixture()
    service = RepresentationSetService(database, settings)
    planned = service.plan_history("text")
    set_id = int(planned["representation_set_id"])
    _finish_backfill(service, set_id)
    with database.session() as session:
        item = session.scalar(
            select(RepresentationSetItem)
            .where(RepresentationSetItem.representation_set_id == set_id)
            .order_by(RepresentationSetItem.id)
            .limit(1)
        )
        assert item is not None
        record = session.get(
            RepresentationRecord,
            item.representation_record_id,
        )
        assert record is not None
        record.serialized_data = b"\x00" * (record.dimensions * 4)

    validation = service.validate(set_id)
    assert validation["valid"] is False
    assert validation["errors"]
    with pytest.raises(ValueError, match="complete, validated"):
        service.activate(set_id, reason="invalid vectors must fail closed")


def test_active_representation_resolution_is_channel_isolated(
    database: Database,
    settings: Settings,
) -> None:
    CaptureService(database, settings).run_fixture()
    service = RepresentationSetService(database, settings)
    planned = service.plan_history("text")
    set_id = int(planned["representation_set_id"])
    _finish_backfill(service, set_id)
    assert service.validate(set_id)["valid"] is True
    service.activate(set_id, reason="channel isolation fixture")
    with database.session() as session:
        post = session.scalar(select(Post).order_by(Post.id).limit(1))
        assert post is not None
        other = Channel(
            name="Other",
            handle="other-channel",
            timezone="UTC",
            default_post_time="10:00",
            planning_horizon_days=0,
            duplicate_window_days=30,
        )
        session.add(other)
        session.flush()
        other_channel_id = other.id

    store = RepresentationStore(database)
    assert (
        store.get_active(
            channel_id=other_channel_id,
            scope="historical_text",
            purpose="historical_caption_semantics",
            entity_type="post",
            entity_id=post.id,
            field="caption",
            source_content_hash=content_hash(post.caption or ""),
        )
        is None
    )
    assert store.diagnostics()["active_hits"] == 0


@pytest.mark.parametrize("same_set_metadata", [True, False])
def test_concurrent_exact_representation_creation_converges(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    same_set_metadata: bool,
) -> None:
    with database.session() as session:
        channel_id = get_channel(session, settings.channel_handle).id
    provider = DeterministicTextEmbeddingProvider()
    store = RepresentationStore(database)
    barrier = threading.Barrier(2)
    real_as_bytes = RepresentationResult.as_bytes

    def blocking_as_bytes(result: RepresentationResult) -> bytes:
        barrier.wait(timeout=5)
        return real_as_bytes(result)

    monkeypatch.setattr(RepresentationResult, "as_bytes", blocking_as_bytes)
    ids: list[int] = []
    errors: list[BaseException] = []

    def producer():
        return provider.embed_text("same exact caption", purpose="caption_semantics")

    def worker(worker_index: int) -> None:
        try:
            record = store.get_or_create(
                channel_id=channel_id,
                entity_type="post",
                entity_id=4100,
                field="caption",
                modality="text",
                purpose="caption_semantics",
                provider=provider.name,
                model=provider.model,
                model_version=provider.version,
                source_content_hash=content_hash("same exact caption"),
                configuration_hash=provider.configuration_fingerprint,
                producer=producer,
                metadata={
                    "representation_set_id": 1 if same_set_metadata or worker_index == 0 else 2
                },
            )
            ids.append(record.id)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors
    assert len(ids) == 2
    assert ids[0] == ids[1]
    with database.session() as session:
        assert (
            session.scalar(
                select(RepresentationRecord).where(RepresentationRecord.entity_id == 4100)
            )
            is not None
        )
        assert (
            len(
                session.scalars(
                    select(RepresentationRecord).where(RepresentationRecord.entity_id == 4100)
                ).all()
            )
            == 1
        )


def test_identity_integrity_error_adopts_committed_exact_record(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with database.session() as session:
        channel_id = get_channel(session, settings.channel_handle).id
    provider = DeterministicTextEmbeddingProvider()
    result = provider.embed_text("committed exact caption", purpose="caption_semantics")
    store = RepresentationStore(database)
    existing = store.persist(
        channel_id=channel_id,
        entity_type="post",
        entity_id=4500,
        field="caption",
        modality="text",
        result=result,
        source_content_hash=content_hash("committed exact caption"),
    )

    def raise_unique_conflict(session, **kwargs):
        raise IntegrityError(
            "INSERT INTO representation_records",
            {},
            Exception(
                "UNIQUE constraint failed: "
                "representation_records.channel_id, representation_records.entity_type, "
                "representation_records.entity_id, representation_records.field, "
                "representation_records.purpose, representation_records.provider, "
                "representation_records.model, representation_records.model_version, "
                "representation_records.source_content_hash, "
                "representation_records.configuration_hash"
            ),
        )

    monkeypatch.setattr(store, "persist_in_session", raise_unique_conflict)
    adopted = store.persist(
        channel_id=channel_id,
        entity_type="post",
        entity_id=4500,
        field="caption",
        modality="text",
        result=result,
        source_content_hash=content_hash("committed exact caption"),
    )

    assert adopted.id == existing.id


def test_representation_producer_identity_mismatch_still_fails_closed(
    database: Database,
    settings: Settings,
) -> None:
    with database.session() as session:
        channel_id = get_channel(session, settings.channel_handle).id
    provider = DeterministicTextEmbeddingProvider()
    store = RepresentationStore(database)

    def wrong_identity() -> RepresentationResult:
        result = provider.embed_text("same exact caption", purpose="caption_semantics")
        return RepresentationResult(
            provider="unexpected-provider",
            model=result.model,
            version=result.version,
            purpose=result.purpose,
            vectors=result.vectors,
            normalized=result.normalized,
            configuration_hash=result.configuration_hash,
        )

    with pytest.raises(ValueError, match="unexpected identity"):
        store.get_or_create(
            channel_id=channel_id,
            entity_type="post",
            entity_id=4200,
            field="caption",
            modality="text",
            purpose="caption_semantics",
            provider=provider.name,
            model=provider.model,
            model_version=provider.version,
            source_content_hash=content_hash("same exact caption"),
            configuration_hash=provider.configuration_fingerprint,
            producer=wrong_identity,
        )
    assert (
        store.get_exact(
            channel_id=channel_id,
            entity_type="post",
            entity_id=4200,
            field="caption",
            purpose="caption_semantics",
            provider=provider.name,
            model=provider.model,
            model_version=provider.version,
            source_content_hash=content_hash("same exact caption"),
            configuration_hash=provider.configuration_fingerprint,
        )
        is None
    )


def test_representation_non_identity_integrity_failure_is_not_swallowed(
    database: Database,
) -> None:
    provider = DeterministicTextEmbeddingProvider()
    result = provider.embed_text("orphan caption", purpose="caption_semantics")
    store = RepresentationStore(database)

    with pytest.raises(IntegrityError):
        store.persist(
            channel_id=999999,
            entity_type="post",
            entity_id=4201,
            field="caption",
            modality="text",
            result=result,
            source_content_hash=content_hash("orphan caption"),
        )


def test_backfill_still_fails_closed_on_corrupt_planned_source_hash(
    database: Database,
    settings: Settings,
) -> None:
    CaptureService(database, settings).run_fixture()
    service = RepresentationSetService(database, settings)
    planned = service.plan_history("text")
    set_id = int(planned["representation_set_id"])
    with database.session() as session:
        item = session.scalar(
            select(RepresentationSetItem).where(
                RepresentationSetItem.representation_set_id == set_id
            )
        )
        assert item is not None
        item.source_content_hash = "0" * 64

    result = service.backfill(set_id, batch_size=1)

    assert result["batch_failed"] == 1
    with database.session() as session:
        item = session.scalar(
            select(RepresentationSetItem).where(
                RepresentationSetItem.representation_set_id == set_id
            )
        )
        assert item is not None
        assert item.status == "failed"
        assert "planned source content changed" in (item.error_summary or "")


def test_concurrent_representation_partial_failure_preserves_valid_exact_record(
    database: Database,
    settings: Settings,
) -> None:
    with database.session() as session:
        channel_id = get_channel(session, settings.channel_handle).id
    provider = DeterministicTextEmbeddingProvider()
    store = RepresentationStore(database)
    barrier = threading.Barrier(2)
    ids: list[int] = []
    errors: list[BaseException] = []

    def valid_producer() -> RepresentationResult:
        barrier.wait(timeout=5)
        return provider.embed_text("partial failure caption", purpose="caption_semantics")

    def invalid_producer() -> RepresentationResult:
        barrier.wait(timeout=5)
        result = provider.embed_text("partial failure caption", purpose="caption_semantics")
        return RepresentationResult(
            provider="unexpected-provider",
            model=result.model,
            version=result.version,
            purpose=result.purpose,
            vectors=result.vectors,
            normalized=result.normalized,
            configuration_hash=result.configuration_hash,
        )

    def worker(producer) -> None:
        try:
            record = store.get_or_create(
                channel_id=channel_id,
                entity_type="post",
                entity_id=4300,
                field="caption",
                modality="text",
                purpose="caption_semantics",
                provider=provider.name,
                model=provider.model,
                model_version=provider.version,
                source_content_hash=content_hash("partial failure caption"),
                configuration_hash=provider.configuration_fingerprint,
                producer=producer,
            )
            ids.append(record.id)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(valid_producer,)),
        threading.Thread(target=worker, args=(invalid_producer,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert len(ids) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], ValueError)
    with database.session() as session:
        rows = session.scalars(
            select(RepresentationRecord).where(RepresentationRecord.entity_id == 4300)
        ).all()
        assert len(rows) == 1
        assert rows[0].id == ids[0]


def test_retry_after_duplicate_worker_ownership_expiry_reuses_exact_record(
    database: Database,
    settings: Settings,
) -> None:
    with database.session() as session:
        channel_id = get_channel(session, settings.channel_handle).id
    provider = DeterministicTextEmbeddingProvider()
    store = RepresentationStore(database)
    calls = 0

    def producer() -> RepresentationResult:
        nonlocal calls
        calls += 1
        return provider.embed_text("lease retry caption", purpose="caption_semantics")

    def create() -> RepresentationRecord:
        return store.get_or_create(
            channel_id=channel_id,
            entity_type="post",
            entity_id=4400,
            field="caption",
            modality="text",
            purpose="caption_semantics",
            provider=provider.name,
            model=provider.model,
            model_version=provider.version,
            source_content_hash=content_hash("lease retry caption"),
            configuration_hash=provider.configuration_fingerprint,
            producer=producer,
        )

    first = create()
    retry = create()

    assert retry.id == first.id
    assert calls == 1


def test_non_identity_integrity_error_is_not_swallowed_when_exact_row_exists(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.exc import IntegrityError

    with database.session() as session:
        channel_id = get_channel(session, settings.channel_handle).id
    provider = DeterministicTextEmbeddingProvider()
    store = RepresentationStore(database)
    result = provider.embed_text("existing row caption", purpose="caption_semantics")
    digest = content_hash("existing row caption")
    store.persist(
        channel_id=channel_id,
        entity_type="post",
        entity_id=4500,
        field="caption",
        modality="text",
        result=result,
        source_content_hash=digest,
    )

    def fail_not_null(*args: object, **kwargs: object) -> RepresentationRecord:
        raise IntegrityError(
            "INSERT INTO representation_records",
            {},
            Exception("NOT NULL constraint failed: representation_records.metadata_json"),
        )

    monkeypatch.setattr(RepresentationStore, "persist_in_session", staticmethod(fail_not_null))
    with pytest.raises(IntegrityError, match="NOT NULL constraint failed"):
        store.persist(
            channel_id=channel_id,
            entity_type="post",
            entity_id=4500,
            field="caption",
            modality="text",
            result=result,
            source_content_hash=digest,
        )

    # Also verify get_or_create does not swallow a non-identity IntegrityError
    # even when a subsequent exact lookup would find a matching row.
    saved = store.get_exact(
        channel_id=channel_id,
        entity_type="post",
        entity_id=4500,
        field="caption",
        purpose="caption_semantics",
        provider=provider.name,
        model=provider.model,
        model_version=provider.version,
        source_content_hash=digest,
        configuration_hash=provider.configuration_fingerprint,
    )
    assert saved is not None
    lookups = 0

    def lookup_after_first(**kwargs: object) -> RepresentationRecord | None:
        nonlocal lookups
        lookups += 1
        return None if lookups == 1 else saved

    monkeypatch.setattr(store, "get_exact", lookup_after_first)
    with pytest.raises(IntegrityError, match="NOT NULL constraint failed"):
        store.get_or_create(
            channel_id=channel_id,
            entity_type="post",
            entity_id=4500,
            field="caption",
            modality="text",
            purpose="caption_semantics",
            provider=provider.name,
            model=provider.model,
            model_version=provider.version,
            source_content_hash=digest,
            configuration_hash=provider.configuration_fingerprint,
            producer=lambda: result,
        )
    assert lookups == 1
