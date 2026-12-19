"""Subject navigation cache contracts."""

import pandas as pd

from biodata_cache import registry
from biodata_cache.backend import MemoryBackend
from biodata_cache.cache_table_helpers.subject_assets import DETAILS, asset_locator, subject_assets
from biodata_cache.table_specs import TABLE_SPECS_BY_NAME


def test_subject_partition_preserves_assets_and_all_parents(monkeypatch):
    backend = MemoryBackend()
    monkeypatch.setattr(registry, "BACKEND", backend)
    basics = pd.DataFrame({"name": ["a", "b", "child", "unknown"], "subject_id": ["42", "42", "42", None]}).reindex(
        columns=DETAILS
    )
    sources = pd.DataFrame({"name": ["child"] * 4, "source_data": ["a", "b", "a", ""]})
    subject_assets(force_update=True, basics=basics, sources=sources)
    index = asset_locator(force_update=True, basics=basics)
    assert len(index) == 4
    bucket = index.iloc[0].bucket_id
    key = f"subject_assets/{bucket}"
    assert backend.get_location(key).endswith(f"/subject_assets/bucket_id={bucket}/data.pqt")
    rows = backend.read(key)
    assert rows.name.tolist() == ["a", "b", "child"]
    assert rows.iloc[2].source_data == ["a", "b"]
    for name, frame in [("subject_assets", rows), ("asset_locator", index)]:
        assert set(frame.columns) == {col.name for col in TABLE_SPECS_BY_NAME[name].columns()}
