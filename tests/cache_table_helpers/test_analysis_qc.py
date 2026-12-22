"""Tests for the analysis quality-control cache table."""

import json
from unittest.mock import patch

import pandas as pd

import biodata_cache.registry as registry
from biodata_cache.backend import MemoryBackend
from biodata_cache.cache_table_helpers import analysis_qc as module
from biodata_cache.cache_table_helpers.analysis_qc import (
    ANALYSIS_COLLECTIONS_ENV,
    analysis_collections,
    analysis_qc,
    analysis_qc_columns,
    build_analysis_qc_rows,
)
from biodata_cache.table_specs import PARTITION_KEYS, TABLE_SPECS_BY_KEY

TABLE = "analysis_quality_control"


def setup_function():
    registry.BACKEND = MemoryBackend()


def _metric(name, status="Pass", **extra):
    return {
        "object_type": "QC metric",
        "name": name,
        "modality": {"name": "Planar optical physiology", "abbreviation": "pophys"},
        "stage": "Analysis",
        "value": {"n_units": 3},
        "status_history": [
            {"evaluator": "Automated", "status": "Pending", "timestamp": "2026-12-01T00:00:00Z"},
            {"evaluator": "Automated", "status": status, "timestamp": "2026-12-02T00:00:00Z"},
        ],
        "tags": {"analysis": "fit"},
        "evaluated_assets": ["raw_asset_1"],
        **extra,
    }


def _record(analysis_id, metrics, **extra):
    return {
        "_id": analysis_id,
        "name": analysis_id,
        "location": f"s3://analysis-bucket/{analysis_id}",
        "_created": "2026-12-03T00:00:00Z",
        "processing": {
            "data_processes": [
                {
                    "name": "Fit model",
                    "end_date_time": "2026-12-02T12:00:00Z",
                    "code": {"version": "1.2.0", "input_data": [{"name": "raw_asset_1"}]},
                }
            ]
        },
        "quality_control": {"metrics": metrics, "default_grouping": ["stage"]},
        **extra,
    }


def _mock_client(records):
    """Return a client side effect: an id index, then the requested records."""

    def retrieve(filter_query, projection, limit):
        if "quality_control" in filter_query:
            return [{"_id": record["_id"]} for record in records]
        ids = filter_query["_id"]["$in"]
        return [record for record in records if record["_id"] in ids]

    return retrieve


def test_table_spec_partitions_by_collection():
    spec = TABLE_SPECS_BY_KEY["analysis_qc"]
    assert spec.name == TABLE
    assert spec.sync_job == "analysis_qc"
    assert PARTITION_KEYS[TABLE] == "analysis_collection"
    assert TABLE in registry.TABLE_REGISTRY


def test_build_rows_flattens_one_row_per_metric():
    record = _record("abc123", [_metric("units", status="Fail"), _metric("drift"), {"no_name": True}, "bad"])

    rows = build_analysis_qc_rows([record], "project_a")

    assert [row["name"] for row in rows] == ["units", "drift"]
    row = rows[0]
    assert row["status"] == "Fail"
    assert row["modality"] == "pophys"
    assert json.loads(row["value"]) == {"n_units": 3}
    assert row["analysis_id"] == "abc123"
    assert row["analysis_collection"] == "project_a"
    assert row["analysis_name"] == "Fit model"
    assert row["analysis_version"] == "1.2.0"
    assert row["analysis_location"] == "s3://analysis-bucket/abc123"
    assert json.loads(row["input_data"]) == [{"name": "raw_asset_1"}]
    assert json.loads(row["evaluated_assets"]) == ["raw_asset_1"]
    assert json.loads(row["default_grouping"]) == ["stage"]
    assert json.loads(row["metric_json"])["name"] == "units"
    assert set(row) == {column.name for column in analysis_qc_columns()}


def test_build_rows_tolerates_missing_processing_and_name():
    record = {"_id": "id-only", "quality_control": {"metrics": [_metric("units")]}}

    (row,) = build_analysis_qc_rows([record], "project_a")

    assert row["analysis_id"] == "id-only"
    assert row["analysis_name"] is None
    assert row["input_data"] is None


def test_analysis_collections_env_override(monkeypatch):
    monkeypatch.setattr(module, "ANALYSIS_COLLECTIONS", ("default",))
    assert analysis_collections() == ["default"]
    monkeypatch.setenv(ANALYSIS_COLLECTIONS_ENV, " project_a, ,project_b ")
    assert analysis_collections() == ["project_a", "project_b"]


@patch("aind_data_access_api.document_db.MetadataDbClient")
def test_force_update_writes_one_partition_per_collection(mock_client_class, monkeypatch):
    monkeypatch.setenv(ANALYSIS_COLLECTIONS_ENV, "project_a,project_b")
    records = {
        "project_a": [_record("a1", [_metric("units")]), _record("a2", [_metric("units"), _metric("drift")])],
        "project_b": [_record("b1", [_metric("units")])],
    }

    def client_for(host, database, collection):
        assert database == "analysis"
        client = mock_client_class.return_value.__class__()
        client.retrieve_docdb_records.side_effect = _mock_client(records[collection])
        return client

    mock_client_class.side_effect = client_for

    df = analysis_qc(force_update=True)

    assert len(df) == 4
    assert sorted(df["analysis_collection"].unique()) == ["project_a", "project_b"]
    assert isinstance(df["created"].dtype, pd.DatetimeTZDtype)
    part_a = analysis_qc("project_a")
    assert sorted(part_a["analysis_id"]) == ["a1", "a2", "a2"]
    assert analysis_qc("project_a", analysis_ids="a1")["analysis_id"].tolist() == ["a1"]
    assert analysis_qc("project_b")["analysis_id"].tolist() == ["b1"]
    for call in mock_client_class.call_args_list:
        assert "version" not in call.kwargs


@patch("aind_data_access_api.document_db.MetadataDbClient")
def test_force_update_writes_one_file_per_analysis(mock_client_class, monkeypatch):
    monkeypatch.setenv(ANALYSIS_COLLECTIONS_ENV, "project_a")
    records = [_record("a1", [_metric("units")]), _record("a2", [_metric("units"), _metric("drift")])]
    mock_client_class.return_value.retrieve_docdb_records.side_effect = _mock_client(records)

    with patch.object(
        registry.BACKEND, "write_partition_file", wraps=registry.BACKEND.write_partition_file
    ) as write_file:
        analysis_qc(force_update=True, return_df=False)

    written = {call.args[2]: call.args[1] for call in write_file.call_args_list}
    assert {call.args[0] for call in write_file.call_args_list} == {f"{TABLE}/project_a"}
    assert sorted(written) == ["a1", "a2"]
    assert written["a1"]["analysis_id"].tolist() == ["a1"]
    assert written["a2"]["name"].tolist() == ["units", "drift"]


@patch("aind_data_access_api.document_db.MetadataDbClient")
def test_force_update_batches_record_fetches(mock_client_class, monkeypatch):
    monkeypatch.setenv(ANALYSIS_COLLECTIONS_ENV, "project_a")
    monkeypatch.setattr(module, "ANALYSIS_QC_FETCH_BATCH_SIZE", 2)
    records = [_record(f"a{i}", [_metric("units")]) for i in range(5)]
    client = mock_client_class.return_value
    client.retrieve_docdb_records.side_effect = _mock_client(records)

    analysis_qc(force_update=True, return_df=False)

    # One index query, then ceil(5 / 2) batched fetches.
    assert client.retrieve_docdb_records.call_count == 4
    assert len(analysis_qc("project_a")) == 5


@patch("aind_data_access_api.document_db.MetadataDbClient")
def test_collection_without_qc_clears_stale_partition(mock_client_class, monkeypatch):
    monkeypatch.setenv(ANALYSIS_COLLECTIONS_ENV, "project_a")
    registry.BACKEND.write(f"{TABLE}/project_a", pd.DataFrame({"analysis_id": ["stale"]}))
    mock_client_class.return_value.retrieve_docdb_records.side_effect = _mock_client([])

    df = analysis_qc(force_update=True)

    assert df.empty
    assert analysis_qc("project_a").empty


def test_no_collections_configured_is_a_no_op(monkeypatch):
    monkeypatch.delenv(ANALYSIS_COLLECTIONS_ENV, raising=False)
    monkeypatch.setattr(module, "ANALYSIS_COLLECTIONS", ())
    with patch("aind_data_access_api.document_db.MetadataDbClient") as mock_client_class:
        assert analysis_qc(force_update=True).empty
    mock_client_class.assert_not_called()


def test_read_without_force_update_and_lazy():
    df = pd.DataFrame({"analysis_id": ["a1"], "name": ["units"]})
    registry.BACKEND.write(f"{TABLE}/project_a", df)

    assert analysis_qc().empty
    assert analysis_qc("project_a")["analysis_id"].tolist() == ["a1"]
    assert analysis_qc("missing").empty
    assert analysis_qc("project_a", lazy=True).endswith(f"{TABLE}/analysis_collection=project_a/")
