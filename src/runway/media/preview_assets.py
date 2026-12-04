from __future__ import annotations

import json
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from runway.config import Settings
from runway.db.models import MediaAsset
from runway.domain.enums import MediaKind
from runway.media.service import create_square_preview, inspect_image


def ensure_square_preview_asset(
    session: Session,
    settings: Settings,
    *,
    source_asset: MediaAsset,
    source_sha256: str,
    filename_suffix: str,
    original_url: str | None,
    source_page_url: str | None,
    source_domain: str | None,
    rights_status: str,
) -> MediaAsset:
    preview_path = (
        settings.resolved_data_dir / "media" / "previews" / f"{source_sha256}{filename_suffix}.jpg"
    )
    create_square_preview(settings.resolved_data_dir / source_asset.local_path, preview_path)
    preview_features = inspect_image(preview_path)
    preview = session.scalar(
        select(MediaAsset).where(MediaAsset.sha256 == preview_features.sha256).limit(1)
    )
    if preview is None:
        preview = MediaAsset(
            kind=MediaKind.PREVIEW.value,
            local_path=preview_path.relative_to(settings.resolved_data_dir).as_posix(),
            original_url=original_url,
            source_page_url=source_page_url,
            source_domain=source_domain,
            original_filename=preview_path.name,
            mime_type=preview_features.mime_type,
            width=preview_features.width,
            height=preview_features.height,
            file_size=preview_features.file_size,
            sha256=preview_features.sha256,
            perceptual_hash=preview_features.perceptual_hash,
            crop_resistant_hash=preview_features.crop_resistant_hash,
            embedding_model=preview_features.embedding_model,
            embedding_vector=preview_features.embedding_bytes(),
            blur_score=preview_features.blur_score,
            quality_metrics_json=json.dumps(preview_features.quality_metrics, sort_keys=True),
            downloaded_at=datetime.now(UTC),
            rights_status=rights_status,
        )
        session.add(preview)
        session.flush()
    return preview
