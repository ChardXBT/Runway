from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image, ImageDraw
from sqlalchemy import func, select

from runway.config import Settings
from runway.db.base import Database
from runway.db.models import MediaAsset
from runway.media.preview_assets import ensure_square_preview_asset
from runway.media.service import inspect_image


def _write_banded_source(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (900, 300), (30, 30, 200))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 299, 299), fill=(200, 30, 30))
    draw.rectangle((300, 0, 599, 299), fill=(30, 200, 30))
    image.save(path)


def _source_asset(settings: Settings, source: Path) -> MediaAsset:
    features = inspect_image(source)
    return MediaAsset(
        kind="candidate",
        local_path=source.relative_to(settings.resolved_data_dir).as_posix(),
        original_url="fixture://banded",
        source_page_url="https://fixture.local/page",
        source_domain="fixture.local",
        original_filename=source.name,
        mime_type=features.mime_type,
        width=features.width,
        height=features.height,
        file_size=features.file_size,
        sha256=features.sha256,
        perceptual_hash=features.perceptual_hash,
        crop_resistant_hash=features.crop_resistant_hash,
        embedding_model=features.embedding_model,
        embedding_vector=features.embedding_bytes(),
        blur_score=features.blur_score,
        quality_metrics_json=json.dumps(features.quality_metrics, sort_keys=True),
        downloaded_at=datetime.now(UTC),
        rights_status="creator_owned",
    )


def test_square_preview_asset_centers_wide_images_and_is_idempotent(
    database: Database, settings: Settings
) -> None:
    source = settings.resolved_data_dir / "media" / "candidate" / "banded.png"
    _write_banded_source(source)

    with database.session() as session:
        asset = _source_asset(settings, source)
        session.add(asset)
        session.flush()
        first = ensure_square_preview_asset(
            session,
            settings,
            source_asset=asset,
            source_sha256=asset.sha256,
            filename_suffix="-square",
            original_url="fixture://banded",
            source_page_url="https://fixture.local/page",
            source_domain="fixture.local",
            rights_status="unknown",
        )
        second = ensure_square_preview_asset(
            session,
            settings,
            source_asset=asset,
            source_sha256=asset.sha256,
            filename_suffix="-square",
            original_url="fixture://banded",
            source_page_url="https://fixture.local/page",
            source_domain="fixture.local",
            rights_status="unknown",
        )
        preview_count = session.scalar(
            select(func.count(MediaAsset.id)).where(MediaAsset.kind == "preview")
        )
        preview_path = settings.resolved_data_dir / first.local_path
        assert second.id == first.id
        assert preview_count == 1
        assert first.kind == "preview"
        assert first.original_url == "fixture://banded"
        assert first.source_page_url == "https://fixture.local/page"
        assert first.source_domain == "fixture.local"
        assert first.rights_status == "unknown"

    assert preview_path.exists()
    with Image.open(preview_path) as preview_image:
        assert preview_image.size == (640, 640)
        red, green, blue = preview_image.convert("RGB").getpixel((320, 320))
    assert green > 150
    assert red < 100
    assert blue < 100


def test_identical_preview_content_reuses_first_asset_across_ingest_provenance(
    database: Database, settings: Settings
) -> None:
    source = settings.resolved_data_dir / "media" / "candidate" / "banded.png"
    _write_banded_source(source)

    with database.session() as session:
        asset = _source_asset(settings, source)
        session.add(asset)
        session.flush()
        discovery_preview = ensure_square_preview_asset(
            session,
            settings,
            source_asset=asset,
            source_sha256=asset.sha256,
            filename_suffix="-square",
            original_url="fixture://banded",
            source_page_url="https://fixture.local/page",
            source_domain="fixture.local",
            rights_status="unknown",
        )
        generated_preview = ensure_square_preview_asset(
            session,
            settings,
            source_asset=asset,
            source_sha256=asset.sha256,
            filename_suffix="-generated-square",
            original_url="generated://1/1",
            source_page_url=None,
            source_domain="runway.local",
            rights_status="creator_owned",
        )
        preview_count = session.scalar(
            select(func.count(MediaAsset.id)).where(MediaAsset.kind == "preview")
        )
        assert generated_preview.id == discovery_preview.id
        assert generated_preview.local_path == discovery_preview.local_path
        assert generated_preview.original_url == "fixture://banded"
        assert preview_count == 1
        source_sha256 = asset.sha256

    assert (
        settings.resolved_data_dir / "media" / "previews" / f"{source_sha256}-generated-square.jpg"
    ).exists()
