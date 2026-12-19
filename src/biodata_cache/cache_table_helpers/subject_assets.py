"""Compact navigation index and subject assets with prejoined provenance."""

from zlib import crc32

import biodata_cache.registry as registry
from biodata_cache.cache_table_helpers.asset_basics import asset_basics_columns
from biodata_cache.models import Column

LOCATOR = ["name", "subject_id", "project_name"]
DETAILS = LOCATOR + ["acquisition_start_time", "modalities", "data_level", "code_ocean", "location", "acquisition_type"]


def _bucket(value):
    return crc32(str(value).encode()) % 64


def locator_columns():
    """Describe the lookup index."""
    return [c for c in asset_basics_columns() if c.name in LOCATOR] + [
        Column(name="bucket_id", description="Partition containing the subject's assets")
    ]


def subject_columns():
    """Describe the subject detail rows."""
    return [c for c in asset_basics_columns() if c.name in DETAILS] + [
        Column(name="source_data", description="List of parent asset names")
    ]


@registry.register_table("asset_locator")
def asset_locator(force_update=False, *, basics=None):
    """Map subject and project selectors and asset links to subject partitions."""
    if not force_update and registry.BACKEND.cache_exists("asset_locator"):
        return registry.BACKEND.read("asset_locator")
    if basics is None:
        basics = registry.BACKEND.read("asset_basics")
    index = basics[LOCATOR].copy()
    index["bucket_id"] = index.subject_id.map(_bucket)
    registry.BACKEND.write("asset_locator", index)
    return index


@registry.register_table("subject_assets")
def subject_assets(force_update=False, *, basics=None, sources=None):
    """Write a bounded number of partitions, keeping each subject together."""
    if basics is None:
        basics = registry.BACKEND.read("asset_basics")
    if sources is None:
        sources = registry.BACKEND.read("source_data")
    parents = sources.loc[sources.source_data.notna() & sources.source_data.ne(""), ["name", "source_data"]]
    by_name = parents.drop_duplicates().groupby("name", sort=False).source_data.agg(list)
    details = basics.loc[basics.subject_id.notna(), DETAILS].copy()
    details["source_data"] = details.name.map(by_name)
    buckets = details.subject_id.map(_bucket)
    for bucket, rows in details.groupby(buckets):
        key = f"subject_assets/{bucket}"
        if force_update or not registry.BACKEND.cache_exists(key):
            registry.BACKEND.write(key, rows.reset_index(drop=True))
    return details
