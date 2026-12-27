"""Every released schema version stays readable with unchanged bytes and digests (#70).

A plan digest covers the full model dump, defaults included, and plan versions share base
classes. A new field with a default in a shared class would therefore invalidate stored
plans and interrupted runs of older versions without any other test noticing. The fixtures
under ``fixtures/schema_compat`` come from synthetic input. Versions that no writer emits
any more were built through their models: feature-report/1 to /4, features/1 to /3,
textlayer-plan/1 and /2, their manifests, and promote-receipt/1, whose released form has no
``error_code``. A failing case here is a compatibility break: give the change its own schema
version instead of refreshing the fixture.
"""

import json
from pathlib import Path
from typing import Annotated

import pytest
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from iceshelf_capture import status
from iceshelf_capture.batch_compose import layout_adapter
from iceshelf_capture.batch_planning import digest_batch_plan
from iceshelf_capture.feature_status import report_adapter
from iceshelf_capture.models_features import DocumentFeatures, DocumentFeaturesV4
from iceshelf_capture.models_promote import PromoteReceipt
from iceshelf_capture.plan_io import parse_plan
from iceshelf_capture.planning import digest_plan
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.textlayer_planning import digest_plan as digest_textlayer_plan

FIXTURES = Path(__file__).parent / "fixtures" / "schema_compat"
FEATURES = TypeAdapter(
    Annotated[DocumentFeatures | DocumentFeaturesV4, Field(discriminator="schema_version")]
)
RECEIPT = TypeAdapter(PromoteReceipt)
ADAPTERS = {
    "completion": status._receipts,
    "feature-report": report_adapter,
    "features": FEATURES,
    "layout": layout_adapter,
    "manifest": status._manifests,
    "plan": status._plans,
    "promote-receipt": RECEIPT,
    "textlayer-completion": status._receipts,
    "textlayer-manifest": status._manifests,
    "textlayer-plan": status._plans,
}
# SHA-256 of the canonical bytes of each fixture.
HASHES = {
    "completion/1": "fb561f31217366e0251de520c8c0ca7eebe7957edf20741467f5daddd3f48a53",
    "completion/2": "75767c78e1336c4bc70492a934cf655e4d194a18ec02605e78daaa9446be0808",
    "feature-report/1": "2b350717d0bb011206d159afa0d9c28771b6ee4921b795aeb8ab6c3cd02f19d3",
    "feature-report/2": "603be268bfdce0f8b2e63a5fc1d708026d178dd8b6d9b36d761ecfb20cce2a59",
    "feature-report/3": "67569d2113ea1d1020b8a4bcf887bfe96a6a7113bd969a1ae1d0049b422d5db2",
    "feature-report/4": "cead2e6d7e9d135988060824e5bb6da3aaa3188a7879f24c3cd1617150692fa2",
    "feature-report/5": "deea5c467567ccde4376deef43617423ce9aa2fc9a12f8f85b19b3bd5ad2bbb4",
    "features/1": "08c97a1f8bc277ef4185eaf0f7cc1edd414406b818821e6f3d9f95c14a96ee27",
    "features/2": "bb7f2fa765231d0f821d7a9d4f29cdb03e7ede5dc904729c227d6023f2afe28c",
    "features/3": "707b31b4ef94d2aaeeb633c473457a40dc685dfd762f5846bb82d66143dcd052",
    "features/4": "8d903f994d509dff312fa9d5280313dc0e5b0ee7cd872c72f24a63e0cf24c46a",
    "layout/1": "dade5dda20c1bde858d747fb3970344469e984dff851a25f4c06ad7981267275",
    "layout/2": "19a172a015701319183e07cf4d93b03b366f2d4d321ebacb17abcc78f864732e",
    "manifest/1": "40477b265ebe80e330fc510a883949bddad0a6f06e219868e07dba48f46a8676",
    "manifest/2": "ef937cc3b7d465c0cf04455b49de77009ad4aef163c3737889047acc24eaf232",
    "manifest/3": "b507e56c520073db7fe8b52ed3ba14e4fc3cb69240d7b710b00dacdfc8ef73b4",
    "manifest/4": "6578610e6a3cca92d8c1554b5bc9e7f6df4a9b153ee21ed7509113fa58a96f31",
    "manifest/5": "e8798abcfe8bc73bbadeb301bd31fdc1e122378fab4e90cc45c6ef0e214077d2",
    "manifest/6": "e29dfb7708adb137a11929dba2806ef3d5d2033d3774adb3d81b736c0c523083",
    "plan/1": "b43cbc0e5c74497513a314938871bed9512019529045179e5f72836f4c6a36b7",
    "plan/2": "7c5f9fa9c02b45664500aa818a139d5d147f134e0a2930308119278aba2a6bda",
    "plan/3": "9748897b0fc3e4f304de26f6de039b9bd4640492fae1a78d2bc5ffc9ac52b244",
    "plan/4": "f0bd5a4e37718df651105b187c0d516fc488fa75ecf5d1418a6c38b98b5167e0",
    "plan/5": "5878b63f3db076214dfbc6ef7966d68ed4c186144a3a38927198b5883afceeb1",
    "plan/6": "23782bc95deb920266597826a0c7a0c871ad8a0663cc6ed7b05f68c37eb6607f",
    "promote-receipt/1": "692e45db107f937b2f94e3725017295200a0d49234cce17014db12660e6b6f66",
    "promote-receipt/2": "5af41c67bfebe9defa718421674a689335e48d735e57ea8c50a0ee00812aee13",
    "textlayer-completion/1": "5517fdd233e7b0fa4d9b385cdabc85170713ccb66a8166e135ac911e5768a08d",
    "textlayer-manifest/1": "550060fa1090d499198781e009196655e54cdaa405ccd27592cff5fb3fe64f35",
    "textlayer-manifest/2": "dec7dd128a5408218ee78fd3b6709f5c99c94e62e8e3398a2698ebff8356cfba",
    "textlayer-manifest/3": "6418039524dfd40781d4bdf4153c60c3a5366b018ddeb8b7fabf010174f02685",
    "textlayer-manifest/4": "e635bb5efa7e56bf7b3c4a4a5d45a77236c404a058fcecc46f8e7db399c8bd0e",
    "textlayer-plan/1": "31a3daadd696033d6efa80a8b3620308edc953842225c0300f3ae6f773d59b2e",
    "textlayer-plan/2": "3db979cb57a0c6ac71115d19bd13f24853c305df1f0e124d102798167d156bfb",
    "textlayer-plan/3": "fe0bebbd78aee596c8c48b69dae7df210f64e449d772489d8744114c27c41ccc",
    "textlayer-plan/4": "10835bd6d70a4315f2cf478aba088a096bcdbe29243a5955913ed4a39d4c4803",
}
PLAN_DIGESTS = {
    "plan/1": "cc8fb267be4aef7ea7aa67dd9c4980a48661fd85211fd7a8c123d58bee8b73e7",
    "plan/2": "ec79a762d7dcdb4e0adc6823d760fee21b3d5b7b8f74410eaaf08cbec67302ae",
    "plan/3": "0ccd5f8b1ab5b294a1950a46e0d5a30de20ab905f07a4f6469acb7a2ba20aec0",
    "plan/4": "ec626de77e42196a885e80efe4ac1c4c233bcea5d5605c245fb4b077320776fe",
    "plan/5": "1fcd2eb9c723ab77b40e373c3555f72f5a253f40dbe47b5ab42a706f07d12ab6",
    "plan/6": "72bd3dc88ab2bad65f294398494f19a9804b4f2d5073bb452b9a9a78d713b969",
    "textlayer-plan/1": "4689cc283ad51deb8a1c7405985362e6ad5e46d0cbc82a144be650951965cf0d",
    "textlayer-plan/2": "b7f1df984d4bdfe113f410efbc97a39ef18dd13d9edc711e9b83a6d05a9b2cfb",
    "textlayer-plan/3": "8a849acfb41d2b2ae48254be73a9368234053ece6c9b694627db3b7b6a4c39e5",
    "textlayer-plan/4": "045b8cec8e7a3135f41ae8726f3e08c646f761f0e753daad5ec4af3f5a2e824d",
}


def split(schema: str) -> tuple[str, str]:
    family, version = schema.split("/")
    return family, version


def stored(schema: str) -> bytes:
    return (FIXTURES / f"{schema.replace('/', '-')}.json").read_bytes()


def parse(schema: str, data: bytes) -> BaseModel:
    return ADAPTERS[split(schema)[0]].validate_json(data)


def recomputed(plan) -> str:
    if plan.schema_version.startswith("textlayer-"):
        return digest_textlayer_plan(plan)
    if plan.schema_version in ("plan/1", "plan/2"):
        return digest_plan(plan)
    return digest_batch_plan(plan)


def test_every_stored_fixture_is_pinned():
    assert {path.stem for path in FIXTURES.iterdir()} == {s.replace("/", "-") for s in HASHES}


@pytest.mark.parametrize("schema", HASHES)
def test_released_version_keeps_its_bytes(schema):
    data = stored(schema)
    assert sha256(data.removesuffix(b"\n")) == HASHES[schema]
    model = parse(schema, data)
    assert model.schema_version == schema
    # Released promote-receipt/1 files have no error_code; every other version is complete.
    dumped = model.model_dump(mode="json", exclude_unset=schema == "promote-receipt/1")
    assert canonical_json(dumped) + b"\n" == data


@pytest.mark.parametrize("schema", PLAN_DIGESTS)
def test_released_plan_keeps_its_digest(schema):
    plan = parse(schema, stored(schema))
    assert plan.plan_digest == recomputed(plan) == PLAN_DIGESTS[schema]


@pytest.mark.parametrize("schema", [s for s in PLAN_DIGESTS if s.startswith("plan/")])
def test_released_plan_is_accepted_by_the_plan_reader(schema):
    assert parse_plan(stored(schema)).schema_version == schema


@pytest.mark.parametrize("schema", HASHES)
def test_unknown_version_is_rejected(schema):
    data = json.loads(stored(schema))
    data["schema_version"] = f"{split(schema)[0]}/99"
    with pytest.raises(ValidationError):
        parse(schema, json.dumps(data).encode())
