"""Per-page recognition reuse; caller holds the store workspace's writer lock."""

from pydantic import ValidationError

from iceshelf_capture.artifact_store import ArtifactKey, ArtifactStore
from iceshelf_capture.models_observation import ObservationSet
from iceshelf_capture.models_recognition import profile_digest
from iceshelf_capture.publication import canonical_json, sha256


def artifact_key(digest, page, profile, engine, renderer):
    return ArtifactKey(
        input_sha256=digest,
        page_number=page,
        operation="recognize-ocr/1",
        engine_version=engine.version,
        params_digest=sha256(
            canonical_json(
                {
                    "profile": profile_digest(profile),
                    "engine": engine.model_dump(mode="json"),
                    "renderer": renderer.model_dump(mode="json"),
                    "implementation": "ocr-geometry/4",
                }
            )
        ),
    )


def reusable(result: ObservationSet) -> bool:
    sources = [o for o in result.observations if o.kind == "text_source"]
    return len(sources) == 1 and sources[0].text_source.status != "incomplete"


def load_page(store: ArtifactStore, key):
    blob = store.lookup(key)
    if blob is None:
        return None
    try:
        result = ObservationSet.model_validate_json(store.get(blob))
    except (ValidationError, ValueError, TypeError):
        return None
    return result if reusable(result) else None
