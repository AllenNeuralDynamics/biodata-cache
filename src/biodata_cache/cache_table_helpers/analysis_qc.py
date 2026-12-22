"""Quality-control metrics from analysis records, partitioned by analysis collection.

Analysis records live in the ``analysis`` DocDB database, one collection per
project, and are written by ``analysis-pipeline-utils``. A record's ``name`` and
``_id`` are the analysis id (a hash of the analysis process code), which is also
the results prefix in the analysis bucket. Only records that carry a
``quality_control`` block contribute rows.

Layout: one folder per collection and one file per analysis, i.e.
``analysis_quality_control/analysis_collection=<collection>/<analysis_id>.pqt``.
"""

import logging
import os

import pandas as pd

import biodata_cache.registry as registry
from biodata_cache.cache_table_helpers.qc import (
    _json_dumps,
    _json_field,
    _latest_status,
    _metric_modality,
    _metric_value,
)
from biodata_cache.models import Column
from biodata_cache.utils import CacheLogMessage, setup_logging

ANALYSIS_DATABASE = "analysis"

# Project collections in the analysis database to cache. Override with a
# comma-separated list in ``BIODATA_CACHE_ANALYSIS_COLLECTIONS``.
ANALYSIS_COLLECTIONS: tuple[str, ...] = ()
ANALYSIS_COLLECTIONS_ENV = "BIODATA_CACHE_ANALYSIS_COLLECTIONS"

ANALYSIS_QC_FETCH_BATCH_SIZE = 50
ANALYSIS_QC_FILTER = {"quality_control": {"$exists": True}}
ANALYSIS_QC_INDEX_PROJECTION = {"_id": 1}
ANALYSIS_QC_PROJECTION = {
    "_id": 1,
    "name": 1,
    "location": 1,
    "_created": 1,
    "processing.data_processes.name": 1,
    "processing.data_processes.end_date_time": 1,
    "processing.data_processes.code.version": 1,
    "processing.data_processes.code.input_data": 1,
    "quality_control.metrics": 1,
    "quality_control.default_grouping": 1,
}


def analysis_collections() -> list[str]:
    """Return the analysis collections to cache, honoring the environment override."""
    override = os.getenv(ANALYSIS_COLLECTIONS_ENV)
    if override:
        return [name.strip() for name in override.split(",") if name.strip()]
    return list(ANALYSIS_COLLECTIONS)


def _analysis_client(collection: str):
    """Return a DocDB client for one analysis collection.

    The analysis database has no API version, so the client's default is kept.
    """
    from aind_data_access_api.document_db import MetadataDbClient

    return MetadataDbClient(host=registry.API_GATEWAY_HOST, database=ANALYSIS_DATABASE, collection=collection)


def _analysis_process(record: dict) -> dict:
    """Return the record's analysis process, or an empty dict."""
    processes = (record.get("processing", {}) or {}).get("data_processes") or []
    first = processes[0] if isinstance(processes, list) and processes else {}
    return first if isinstance(first, dict) else {}


def _row_for_metric(metric: dict, metric_index: int, record: dict, collection: str) -> dict:
    process = _analysis_process(record)
    code = process.get("code", {}) or {}
    return {
        "name": metric.get("name"),
        "stage": metric.get("stage"),
        "modality": _metric_modality(metric),
        "value": _metric_value(metric.get("value")),
        "status": _latest_status(metric),
        "analysis_id": record.get("name") or (str(record["_id"]) if record.get("_id") is not None else None),
        "analysis_collection": collection,
        "analysis_name": process.get("name"),
        "analysis_version": code.get("version"),
        "analysis_location": record.get("location"),
        "analysis_end_time": process.get("end_date_time"),
        "input_data": _json_field(code.get("input_data")),
        "created": record.get("_created"),
        "description": metric.get("description"),
        "reference": metric.get("reference"),
        "tags": _json_field(metric.get("tags")),
        "object_type": metric.get("object_type"),
        "type": metric.get("type"),
        "evaluated_assets": _json_field(metric.get("evaluated_assets")),
        "metric_index": metric_index,
        "metric_json": _json_dumps(metric),
        "default_grouping": _json_field((record.get("quality_control", {}) or {}).get("default_grouping")),
    }


def build_analysis_qc_rows(records: list[dict], collection: str) -> list[dict]:
    """Flatten analysis records into one row per QC metric."""
    rows = []
    for record in records:
        qc_data = record.get("quality_control", {}) or {}
        for metric_index, metric in enumerate(qc_data.get("metrics", []) or []):
            if not isinstance(metric, dict) or not metric.get("name"):
                continue
            rows.append(_row_for_metric(metric, metric_index, record, collection))
    return rows


def _fetch_collection_records(client, collection: str) -> list[dict]:
    """Fetch every QC-bearing record of one collection in bounded batches."""
    index = client.retrieve_docdb_records(
        filter_query=ANALYSIS_QC_FILTER,
        projection=ANALYSIS_QC_INDEX_PROJECTION,
        limit=0,
    )
    record_ids = list(dict.fromkeys(record["_id"] for record in index if record.get("_id") is not None))
    records = []
    for start in range(0, len(record_ids), ANALYSIS_QC_FETCH_BATCH_SIZE):
        batch_ids = record_ids[start : start + ANALYSIS_QC_FETCH_BATCH_SIZE]
        records.extend(
            client.retrieve_docdb_records(
                filter_query={"_id": {"$in": batch_ids}},
                projection=ANALYSIS_QC_PROJECTION,
                limit=len(batch_ids),
            )
        )
        logging.info(
            CacheLogMessage(
                backend=registry.BACKEND.__class__.__name__,
                table=registry.NAMES["analysis_qc"],
                message=f"Fetched {len(records)}/{len(record_ids)} QC records from analysis collection {collection}",
            ).to_json()
        )
    return records


def _rows_to_df(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame.from_records(rows, columns=[column.name for column in analysis_qc_columns()])
    for column in ("analysis_end_time", "created"):
        df[column] = pd.to_datetime(df[column], utc=True, errors="coerce", format="ISO8601")
    return df


def _fetch_all_analysis_qc(return_df: bool = True) -> pd.DataFrame:
    """Rebuild every analysis collection's partition from DocDB."""
    setup_logging()
    table = registry.NAMES["analysis_qc"]
    collections = analysis_collections()
    if not collections:
        logging.warning(
            CacheLogMessage(
                backend=registry.BACKEND.__class__.__name__,
                table=table,
                message=f"No analysis collections configured; set {ANALYSIS_COLLECTIONS_ENV}",
            ).to_json()
        )
        return pd.DataFrame()

    frames = []
    for collection in collections:
        records = _fetch_collection_records(_analysis_client(collection), collection)
        rows = build_analysis_qc_rows(records, collection)
        cache_key = f"{table}/{collection}"
        registry.BACKEND.clear_partition(cache_key)
        if rows:
            df = _rows_to_df(rows)
            for analysis_id, analysis_df in df.groupby("analysis_id", sort=True):
                registry.BACKEND.write_partition_file(cache_key, analysis_df.reset_index(drop=True), analysis_id)
            if return_df:
                frames.append(df)
        logging.info(
            CacheLogMessage(
                backend=registry.BACKEND.__class__.__name__,
                table=table,
                message=f"Cached {len(rows)} QC metrics from {len(records)} records in {collection}",
            ).to_json()
        )
        del records, rows

    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


@registry.register_table(registry.NAMES["analysis_qc"])
def analysis_qc(
    analysis_collection: str | None = None,
    analysis_ids: str | list[str] | None = None,
    force_update: bool = False,
    lazy: bool = False,
    return_df: bool = True,
) -> pd.DataFrame | str:
    """Read an analysis collection's QC partition, rebuilding all partitions when requested.

    Args:
        analysis_collection: Analysis DocDB collection; the partition key.
        analysis_ids: Optionally narrow the partition to these analysis ids.
        force_update: If True, rebuild every configured collection from DocDB.
        lazy: If True, return the partition folder instead of a DataFrame.
        return_df: When rebuilding without a collection, whether to return the rows.

    Returns:
        The QC rows, or the partition location when ``lazy`` is True.
    """
    if analysis_collection is None:
        return _fetch_all_analysis_qc(return_df=return_df) if force_update else pd.DataFrame()

    cache_key = f"{registry.NAMES['analysis_qc']}/{analysis_collection}"
    if force_update:
        _fetch_all_analysis_qc(return_df=False)
    if lazy:
        # The partition holds one file per analysis, so return its folder.
        return registry.BACKEND.get_location(cache_key).rsplit("/", 1)[0] + "/"
    df = registry.BACKEND.read(cache_key)
    if analysis_ids is not None and not df.empty and "analysis_id" in df.columns:
        ids = [analysis_ids] if isinstance(analysis_ids, str) else analysis_ids
        df = df[df["analysis_id"].isin(ids)].reset_index(drop=True)
    if df.empty and not force_update:
        logging.error(
            CacheLogMessage(
                backend=registry.BACKEND.__class__.__name__,
                table=registry.NAMES["analysis_qc"],
                message=f"Cache is empty for analysis collection {analysis_collection}. "
                "Use force_update=True to rebuild.",
            ).to_json()
        )
    return df


def analysis_qc_columns() -> list[Column]:
    """Return analysis QC cache table column definitions."""
    return [
        Column(name="name", description="Metric name"),
        Column(name="stage", description="Metric stage"),
        Column(name="modality", description="Modality abbreviation"),
        Column(name="value", description="Metric value; objects and arrays are JSON strings"),
        Column(name="status", description="Latest metric status (Pass, Fail, Pending)"),
        Column(
            name="analysis_id", description="Analysis id: the record name and results prefix in the analysis bucket"
        ),
        Column(name="analysis_collection", description="Analysis DocDB collection; the partition key"),
        Column(name="analysis_name", description="Name of the analysis process"),
        Column(name="analysis_version", description="Version of the analysis code"),
        Column(name="analysis_location", description="S3 location of the analysis results"),
        Column(name="analysis_end_time", description="End time of the analysis process"),
        Column(name="input_data", description="Analysis input data as a JSON string"),
        Column(name="created", description="Creation time of the analysis record"),
        Column(name="description", description="Metric description"),
        Column(name="reference", description="Metric reference media or URL"),
        Column(name="tags", description="Metric tags as a JSON string"),
        Column(name="object_type", description="QC metric object type"),
        Column(name="type", description="Optional curation metric type"),
        Column(name="evaluated_assets", description="Evaluated assets as a JSON string"),
        Column(name="metric_index", description="Metric index in the analysis record's QC"),
        Column(name="metric_json", description="Complete source QC metric as JSON"),
        Column(name="default_grouping", description="Source QC default grouping as a JSON string"),
    ]
