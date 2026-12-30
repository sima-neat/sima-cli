from __future__ import annotations

import errno
import hashlib
import json
from copy import deepcopy
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests
from click.testing import CliRunner
from rich.console import Console

from sima_cli.cli import main
from sima_cli.download.parallel import PARALLEL_MIN_SIZE
from sima_cli.models import rendering
from sima_cli.models.client import (
    PRODUCTION_BASE_URL,
    STAGING_BASE_URL,
    ModelRegistryError,
    _download_lock,
    RegistryClient,
    artifact_filename,
    find_latest_run,
    latest_runs_by_model_variant,
    resolve_base_url,
    safe_output_path,
    select_model_artifact,
)
from sima_cli.models.commands import models_group
from sima_cli.models.rendering import model_card, render_model_card


def _run(
    run_id="run-1",
    model_id="resnet_50",
    variant_id="int8",
    finished_at="2026-08-30T12:00:00Z",
    compiler="2.1.3",
):
    return {
        "id": run_id,
        "repository": "sima-neat/models",
        "run_type": "model_compile",
        "status": "completed",
        "git_ref": "refs/heads/develop",
        "commit_sha": "a" * 40,
        "created_at": finished_at,
        "finished_at": finished_at,
        "toolchain_name": "model-compiler",
        "toolchain_version": compiler,
        "target_platform": "modalix",
        "metadata": {"model_id": model_id, "variant_id": variant_id},
    }


def _package_summary(run):
    return {"run": run, "artifacts": [{
        "name": "package", "artifact_type": "model-package", "object_status": "available",
        "size_bytes": 123, "sha256": "c" * 64, "media_type": "application/gzip",
    }]}


FINGERPRINT = "f" * 64
PYNEAT = "0.6.0+feat-benchmark-sentinel-telemetry.82d758ef18ee"
# Trimmed from the Models repository's artifact-browser/fixtures/model-report-*.json.
PERFORMANCE_REPORT = {
    "schema": "sima.model-report",
    "schema_version": 1,
    "stage": "performance",
    "runtime": {"pyneat": PYNEAT, "build": {}},
    "workload": "Model.benchmark with default options",
    "metrics": {
        "throughput_fps": 886.925587921827,
        "latency_avg_ms": 2.4093143350000013,
        "avg_power_watts": 11.316666666666666,
        "energy_per_inference_joules": 0.01276,
    },
    "telemetry": {"status": "ok"},
    "components": {"model": {"execution_plan": {}, "layer_stats": []}},
}
COMPONENT_PERFORMANCE_REPORT = {
    "schema": "sima.model-report",
    "schema_version": 1,
    "stage": "performance",
    "scope": "components",
    "runtime": {"pyneat": PYNEAT, "build": {}},
    # Deliberately opposite the expected display order.
    "components": {
        "text_encoder": {
            "workload": "One prompt padded to 77 tokens",
            "metrics": {
                "throughput_fps": 643.9, "latency_avg_ms": 2.76,
                "avg_power_watts": 9.1, "energy_per_inference_joules": 0.0141,
                "mla_memory_peak_mib": 35,
            },
            "telemetry": {"status": "ok", "power_som_watts": {"mean": 9.1}},
            "execution_plan": {"name": "text_encoder"},
            "mla_layer_stats": {"status": "ok", "layers": []},
            "mla_stage_stats": {"status": "ok", "stages": []},
        },
        "image_encoder": {
            "workload": "Image preprocessing, encoder and tensor conversions",
            "metrics": {
                "throughput_fps": 230.5, "latency_avg_ms": 6.37,
                "avg_power_watts": 11.3, "energy_per_inference_joules": 0.049,
                "mla_memory_peak_mib": 120,
            },
            "telemetry": {"status": "ok", "power_som_watts": {"mean": 11.3}},
            "execution_plan": {"name": "image_encoder"},
            "mla_layer_stats": {"status": "ok", "layers": []},
            "mla_stage_stats": {"status": "ok", "stages": []},
        },
    },
}
ACCURACY_REPORT = {
    "schema": "sima.model-report",
    "schema_version": 1,
    "stage": "accuracy",
    "runtime": {"pyneat": PYNEAT, "build": {}},
    "datasets": {
        "imagenet-2012-mini": {
            "split": "val",
            "evaluated_samples": 1000,
            "available_samples": 1000,
            "metrics": {"top5_accuracy": 0.9318, "top1_accuracy": 0.7652},
            "details": {"inference_seconds": 41.3},
        }
    },
}


def _test_result(suite, summary, name="model", status="passed"):
    """A /v1/runs/{id}/test-results entry as the registry returns it."""
    return {
        "id": f"{suite}-{name}", "suite": suite, "name": name, "version": "1", "status": status,
        "duration_ms": None, "attempt": 1, "failure_classification": None, "summary": summary,
    }


class FakeResponse:
    def __init__(self, status_code=200, payload=None, content=b"", reason="", headers=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._payload = payload
        self._content = content
        self.reason = reason

    def json(self):
        if isinstance(self._payload, BaseException):
            raise self._payload
        return self._payload

    def iter_content(self, chunk_size=0):
        del chunk_size
        yield self._content

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


def test_models_group_is_hidden_but_directly_invokable(monkeypatch):
    monkeypatch.setattr("sima_cli.cli.check_for_update", lambda *_: False)
    runner = CliRunner()

    help_result = runner.invoke(main, ["--help"])
    direct_result = runner.invoke(main, ["models", "--help"])

    assert help_result.exit_code == 0, help_result.output
    assert "\n  models " not in help_result.output
    assert direct_result.exit_code == 0, direct_result.output
    assert "branches" in direct_result.output
    assert "download" in direct_result.output


@pytest.mark.parametrize(
    "arguments",
    [
        ["models", "--stg", "branches", "--json"],
        ["models", "--stg", "list", "--json"],
        [
            "models",
            "--stg",
            "download",
            "--id",
            "resnet_50",
            "--variant",
            "int8",
            "--json",
        ],
    ],
)
def test_top_level_models_json_keeps_root_diagnostics_on_stderr(arguments):
    run = _run()
    artifact = {
        "name": "mpk",
        "artifact_type": "model-pack",
        "size_bytes": 5,
        "sha256": hashlib.sha256(b"model").hexdigest(),
    }
    signed = {
        "download_url": "https://download.example/model",
        "s3_key": "models/run/resnet_50_int8_mpk.tar.gz",
    }
    fake_client = Mock()
    fake_client.branches.return_value = [{"name": "main"}]
    fake_client.catalog_models.return_value = [{**run, "downloadable": True}]
    fake_client.hydrate_catalog_model.return_value = fake_client.catalog_models.return_value[0]
    fake_client.run.return_value = {"run": run, "artifacts": [artifact]}
    fake_client.artifact_download.return_value = signed
    fake_client.download.return_value = Path(
        "models/resnet_50/int8/resnet_50_int8_mpk.tar.gz"
    )

    with patch(
        "sima_cli.cli.check_for_update",
        side_effect=lambda *_: print("update diagnostic"),
    ), patch("sima_cli.models.commands.RegistryClient", return_value=fake_client):
        result = CliRunner().invoke(main, arguments)

    assert result.exit_code == 0, result.output
    json.loads(result.stdout)
    assert "update diagnostic" not in result.stdout
    assert "Environment:" not in result.stdout
    assert "update diagnostic" in result.stderr
    assert "Environment:" in result.stderr


def test_resolve_base_url_defaults_to_production(monkeypatch):
    monkeypatch.delenv("SIMA_MODELS_REGISTRY_BASE_URL", raising=False)
    monkeypatch.delenv("SIMA_MODELS_REGISTRY_PRODUCTION_URL", raising=False)

    assert resolve_base_url(staging=True) == STAGING_BASE_URL
    assert resolve_base_url() == PRODUCTION_BASE_URL


def test_base_url_override_takes_precedence(monkeypatch):
    monkeypatch.setenv("SIMA_MODELS_REGISTRY_BASE_URL", "https://registry.example/")
    assert resolve_base_url(staging=True) == "https://registry.example"


def test_latest_runs_collapses_compiler_builds_deterministically():
    old = _run(run_id="old", finished_at="2026-08-29T12:00:00Z", compiler="2.1.2")
    newest = _run(run_id="new", finished_at="2026-08-30T12:00:00Z", compiler="2.1.3")
    other = _run(run_id="other", model_id="yolo", variant_id="bf16")

    result = latest_runs_by_model_variant([newest, other, old])

    assert [item["id"] for item in result] == ["new", "other"]
    assert find_latest_run([old, newest], "resnet_50", "int8")["id"] == "new"


def test_find_latest_run_reports_missing_model():
    with pytest.raises(ModelRegistryError, match="No completed model build"):
        find_latest_run([], "missing", "int8")


def test_find_latest_run_prefers_default_promoted_package():
    packages = []
    for package_id in ("extras", "default"):
        run = _run(run_id=package_id)
        run["run_type"] = "model_package"
        run["metadata"]["package_id"] = package_id
        packages.append(run)

    assert find_latest_run(packages, "resnet_50", "int8")["id"] == "default"


def test_client_paginates_runs_and_preserves_search_filters():
    first = _run("one")
    second = _run("two")
    first["git_ref"] = "refs/heads/feature/models v2"
    second["git_ref"] = "refs/heads/feature/models v2"
    session = FakeSession(
        [
            FakeResponse(
                payload={"runs": [first], "has_more": True, "next_cursor": "next"}
            ),
            FakeResponse(
                payload={"runs": [second], "has_more": False, "next_cursor": None}
            ),
        ]
    )
    client = RegistryClient("https://registry.example", session=session)

    assert [item["id"] for item in client.runs("feature/models v2", query="yolo drone")] == [
        "one",
        "two",
    ]
    assert session.calls[0][1]["params"]["git_ref"] == "refs/heads/feature/models v2"
    assert session.calls[0][1]["params"]["q"] == "yolo drone"
    assert session.calls[1][1]["params"]["cursor"] == "next"
    assert session.calls[1][1]["params"]["q"] == "yolo drone"
    assert "latest_per_model_compiler" in session.calls[0][1]["params"]


def test_client_rejects_repeated_pagination_cursor():
    page = {"runs": [], "has_more": True, "next_cursor": "same"}
    client = RegistryClient(
        "https://registry.example",
        session=FakeSession([FakeResponse(payload=page), FakeResponse(payload=page)]),
    )

    with pytest.raises(ModelRegistryError, match="pagination cursor"):
        client.runs("develop")


def test_client_resolves_promoted_grouped_model_package_from_catalog():
    catalog = {
        "catalog": {
            "document": {
                "catalog_revision": "b" * 40,
                "models": [
                    {
                        "id": "rf_detr_small",
                        "display_name": "RF-DETR Small 512x512",
                        "description": "Grouped object detector.",
                        "categories": {"tasks": ["object_detection"]},
                        "builds": [
                            {"build_profile_id": "modalix_int8_bf16", "component_id": "backbone", "run_id": "backbone"},
                            {"build_profile_id": "modalix_int8_bf16", "component_id": "transformer", "run_id": "transformer"},
                        ],
                        "benchmark_fingerprints": {"modalix_int8_bf16": {"performance": FINGERPRINT}},
                        "packages": [
                            {
                                "run_id": "package-run",
                                "package_id": "default",
                                "build_profile_id": "modalix_int8_bf16",
                                "component_run_ids": {
                                    "backbone": "backbone",
                                    "transformer": "transformer",
                                },
                                "size_bytes": 123,
                                "artifact_sha256": "c" * 64,
                            }
                        ],
                    }
                ],
            }
        }
    }
    package_run = _run(
        "package-run", model_id="rf_detr_small", variant_id="modalix_int8_bf16"
    )
    package_run["run_type"] = "model_package"
    package_run["metadata"].update(
        {
            "package_id": "default",
            "component_run_ids": {
                "backbone": "backbone",
                "transformer": "transformer",
            },
        }
    )
    session = FakeSession(
        [
            FakeResponse(payload=catalog),
            FakeResponse(payload=_package_summary(package_run)),
        ]
    )

    models = RegistryClient("https://registry.example", session=session).catalog_models(
        "develop", query="RF-DETR object detection"
    )

    assert len(models) == 1
    package = models[0]
    assert package["id"] == "package-run"
    assert package["run_type"] == "model_package"
    assert package["metadata"]["variant_id"] == "modalix_int8_bf16"
    assert package["metadata"]["component_run_ids"] == {
        "backbone": "backbone",
        "transformer": "transformer",
    }
    assert package["benchmark_fingerprints"] == {"performance": FINGERPRINT}
    assert find_latest_run(models, "rf_detr_small", "modalix_int8_bf16") == package
    assert session.calls[0][1]["params"] == {"git_ref": "refs/heads/develop"}
    assert len(session.calls) == 2
    assert session.calls[1][0].endswith("/v1/runs/package-run")


@pytest.mark.parametrize("failure", [None, "missing_root", "unavailable_root", "wrong_profile", "wrong_root_type"])
@pytest.mark.parametrize(("selection_field", "branch"), [
    ("approved_deployments", "develop"),
    ("branch_deployments", "feature/model"),
])
def test_client_uses_exact_selected_root(selection_field, branch, failure):
    run = _run("selected-run", model_id="qwen3_5_0_8b", variant_id="w4a16")
    run.update(run_type="model_package", git_ref="refs/heads/feature/model")
    run["metadata"].update(package_id="default", component_run_ids={"model": "candidate-build"})
    artifact = {
        "name": "package", "artifact_type": "model-package", "object_status": "available",
        "size_bytes": 100, "sha256": "c" * 64, "media_type": "application/json",
        "metadata": {"layout": "directory", "deployment_size_bytes": 10000},
    }
    other = {**artifact, "name": "other-root"}
    if failure == "missing_root":
        artifact["name"] = "not-the-selected-root"
    elif failure == "unavailable_root":
        artifact["object_status"] = "missing"
    elif failure == "wrong_profile":
        run["metadata"]["variant_id"] = "w8a16"
    elif failure == "wrong_root_type":
        artifact["artifact_type"] = "model-pack"
    catalog = {"catalog": {"document": {"models": [{
        "id": "qwen3_5_0_8b", "display_name": "Qwen3.5-0.8B", "build_on_demand": True,
        "packages": [{"run_id": "newer-unapproved", "build_profile_id": "w4a16"}],
        "builds": [{"build_profile_id": "w4a16", "component_id": "model", "run_id": "catalog-build"}],
        "benchmark_fingerprints": {"w4a16": {"performance": FINGERPRINT}},
        selection_field: {"w4a16": {
            "deployment_id": "11111111-1111-4111-8111-111111111111", "manifest_digest": "b" * 64,
            "artifacts": [{
                "role": "package-default", "package_id": "default", "run_id": "selected-run",
                "artifact_name": "package", "layout": "directory", "format": "llima",
            }],
        }},
    }]}}}
    if selection_field == "branch_deployments":
        catalog["catalog"]["document"]["models"][0]["approved_deployments"] = {"w4a16": {"artifacts": [{
            "package_id": "default", "run_id": "inherited-approval", "artifact_name": "package",
        }]}}
    session = FakeSession([
        FakeResponse(payload=catalog),
        FakeResponse(payload={"run": run, "artifacts": [other, artifact]}),
    ])
    client = RegistryClient("https://registry.example", session=session)
    if failure:
        with pytest.raises(ModelRegistryError, match="no available.*artifact|does not match"):
            client.catalog_models(branch)
    else:
        selected = find_latest_run(client.catalog_models(branch), "qwen3_5_0_8b", "w4a16")
        assert selected["id"] == "selected-run"
        assert selected["artifact_name"] == "package"
        assert selected["git_ref"] == "refs/heads/feature/model"
        assert selected["size_bytes"] == 10000
        assert selected["sha256"] == "c" * 64
        # The fingerprint measured the catalog's build, not this deployment's.
        assert selected["benchmark_fingerprints"] == {}
    assert len(session.calls) == 2
    assert session.calls[0][1]["params"] == {"git_ref": f"refs/heads/{branch}"}
    assert session.calls[1][0].endswith("/v1/runs/selected-run")


def test_client_keeps_inherited_catalog_packages_on_feature_branch():
    catalog = {
        "catalog": {
            "document": {
                "catalog_revision": "b" * 40,
                "models": [
                    {
                        "id": "resnet_50",
                        "display_name": "ResNet-50",
                        "packages": [
                            {
                                "run_id": "develop-package",
                                "package_id": "default",
                                "build_profile_id": "modalix_int8",
                                "component_run_ids": {"model": "develop-compile"},
                            }
                        ],
                    }
                ],
            }
        }
    }
    inherited_package = _run("develop-package", variant_id="modalix_int8")
    inherited_package["run_type"] = "model_package"
    inherited_package["metadata"].update(
        {"package_id": "default", "component_run_ids": {"model": "develop-compile"}}
    )
    client = RegistryClient(
        "https://registry.example",
        session=FakeSession(
            [
                FakeResponse(payload=catalog),
                FakeResponse(payload=_package_summary(inherited_package)),
            ]
        ),
    )

    selected = client.catalog_models("feature/readme-only")[0]
    assert selected["id"] == "develop-package"
    assert selected["git_ref"] == "refs/heads/develop"


def test_client_excludes_native_package_not_promoted_in_catalog():
    catalog = {
        "catalog": {
            "document": {
                "catalog_revision": "b" * 40,
                "models": [{"id": "resnet_50", "packages": []}],
            }
        }
    }
    client = RegistryClient(
        "https://registry.example",
        session=FakeSession(
            [
                FakeResponse(payload=catalog),
            ]
        ),
    )

    assert client.catalog_models("feature/model") == []


def test_client_keeps_promoted_package_when_newer_unpromoted_rerun_exists():
    catalog = {
        "catalog": {
            "document": {
                "catalog_revision": "b" * 40,
                "models": [
                    {
                        "id": "resnet_50",
                        "packages": [
                            {
                                "run_id": "promoted-package",
                                "package_id": "default",
                                "build_profile_id": "modalix_int8",
                                "component_run_ids": {"model": "feature-compile"},
                            }
                        ],
                    }
                ],
            }
        }
    }
    promoted = _run("promoted-package", variant_id="modalix_int8", finished_at="2026-08-30T12:01:00Z")
    promoted.update(run_type="model_package", git_ref="refs/heads/feature/model")
    promoted["metadata"].update(package_id="default", component_run_ids={"model": "feature-compile"})
    client = RegistryClient(
        "https://registry.example",
        session=FakeSession(
            [
                FakeResponse(payload=catalog),
                FakeResponse(payload=_package_summary(promoted)),
            ]
        ),
    )

    assert [run["id"] for run in client.catalog_models("feature/model")] == [
        "promoted-package"
    ]
    assert len(client.session.calls) == 2
    assert client.session.calls[1][0].endswith("/v1/runs/promoted-package")


def test_client_rejects_catalog_without_models():
    client = RegistryClient(
        "https://registry.example",
        session=FakeSession([FakeResponse(payload={"catalog": {"document": {}}})]),
    )

    with pytest.raises(ModelRegistryError, match="current model catalog"):
        client.catalog_models("develop")


def test_whole_model_result_without_fingerprint_makes_no_request():
    session = FakeSession([])
    assert RegistryClient("https://registry.example", session=session).whole_model_result("accuracy", None) is None
    assert session.calls == []


def test_whole_model_result_treats_unmeasured_fingerprint_as_normal():
    session = FakeSession([FakeResponse(status_code=404, payload={"error": {"code": "fingerprint_not_found"}})])
    client = RegistryClient("https://registry.example", session=session)

    assert client.whole_model_result("performance", FINGERPRINT) is None
    assert session.calls[0][0] == "https://registry.example/v1/repositories/sima-neat/models/resolve"
    assert session.calls[0][1]["params"] == {"run_type": "model_performance", "fingerprint": FINGERPRINT}


def test_whole_model_result_returns_the_model_test_of_the_resolved_run():
    model_result = _test_result("accuracy", ACCURACY_REPORT)
    session = FakeSession([
        FakeResponse(payload={"run": {"id": "accuracy-run", "run_type": "model_accuracy", "status": "completed"}}),
        FakeResponse(payload={"run_id": "accuracy-run", "test_results": [
            _test_result("accuracy", {"schema_version": 2}, name="coco_accuracy"),
            model_result,
            _test_result("performance", PERFORMANCE_REPORT),
        ]}),
    ])

    result = RegistryClient("https://registry.example", session=session).whole_model_result("accuracy", FINGERPRINT)

    assert result == model_result
    assert session.calls[1][0] == "https://registry.example/v1/runs/accuracy-run/test-results"


def test_select_model_artifact_requires_one_available_model_package():
    artifact = {
        "name": "resnet_int8_mpk.tar.gz",
        "artifact_type": "model-package",
        "object_status": "available",
    }
    assert select_model_artifact([artifact]) == artifact
    with pytest.raises(ModelRegistryError, match="no available model-package"):
        select_model_artifact([{"name": "log", "artifact_type": "log"}])


@pytest.mark.parametrize("name,variant", [
    ("../model", "int8"), ("../model", None), ("model/child", None),
    ("model\\child", None), ("C:drive", None), ("model\x00", None), ("model.", None),
])
def test_safe_output_path_rejects_path_traversal(tmp_path, name, variant):
    with pytest.raises(ModelRegistryError, match="unsafe model ID"):
        safe_output_path(tmp_path, name, variant)


def test_artifact_filename_uses_real_s3_object_name():
    assert artifact_filename(
        {
            "name": "mpk",
            "s3_key": "models/run/resnet_50_modalix_int8_mpk.tar.gz",
        }
    ) == "resnet_50_modalix_int8_mpk.tar.gz"


def test_download_is_atomic_and_verifies_size_and_sha(tmp_path):
    content = b"verified model artifact"
    artifact = {
        "name": "resnet_int8_mpk.tar.gz",
        "artifact_type": "model-pack",
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }
    session = FakeSession(
        [
            FakeResponse(payload={"artifact": {"download_url": "https://download.example/model"}}),
            FakeResponse(content=content),
        ]
    )
    destination = tmp_path / artifact["name"]

    result = RegistryClient("https://registry.example", session=session).download(
        "run-1", artifact, destination
    )

    assert result == destination
    assert destination.read_bytes() == content
    assert not (tmp_path / f".{artifact['name']}.part").exists()


def test_download_refreshes_an_expired_presigned_url_once(tmp_path):
    content = b"model"
    artifact = {
        "name": "model_mpk.tar.gz",
        "artifact_type": "model-pack",
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }
    session = FakeSession(
        [
            FakeResponse(payload={"artifact": {"download_url": "https://download.example/expired"}}),
            FakeResponse(status_code=403, payload={}, reason="Forbidden"),
            FakeResponse(payload={"artifact": {"download_url": "https://download.example/fresh"}}),
            FakeResponse(content=content),
        ]
    )

    RegistryClient("https://registry.example", session=session).download(
        "run-1", artifact, tmp_path / artifact["name"]
    )

    assert len(session.calls) == 4


def test_download_preserves_existing_file_without_force(tmp_path):
    destination = tmp_path / "model_mpk.tar.gz"
    destination.write_bytes(b"existing")
    artifact = {
        "name": destination.name,
        "size_bytes": 1,
        "sha256": "a" * 64,
    }
    with pytest.raises(ModelRegistryError, match="already exists"):
        RegistryClient("https://registry.example", session=FakeSession([])).download(
            "run", artifact, destination
        )
    assert destination.read_bytes() == b"existing"


def test_checksum_failure_removes_partial_file(tmp_path):
    artifact = {
        "name": "model_mpk.tar.gz",
        "size_bytes": 5,
        "sha256": "a" * 64,
    }
    client = RegistryClient(
        "https://registry.example",
        session=FakeSession(
            [
                FakeResponse(payload={"artifact": {"download_url": "https://download.example/model"}}),
                FakeResponse(content=b"model"),
            ]
        ),
    )

    with pytest.raises(ModelRegistryError, match="SHA-256 mismatch"):
        client.download("run", artifact, tmp_path / artifact["name"])
    assert list(tmp_path.iterdir()) == [tmp_path / f".{artifact['name']}.lock"]


def _detail(benchmark=None, accuracy=None):
    return {
        "summary": {"run": _run(), "artifacts": []},
        "provenance": {
            "inputs": [{"metadata": {"model_card": "https://huggingface.co/example/model"}}],
            "parameters": {"parameters": {"compile_parameters": {"precision": "INT8"}}},
        },
        "tests": {"test_results": []},
        "metrics": {"measurements": []},
        "benchmark": benchmark,
        "accuracy": accuracy,
    }


def test_model_card_reads_whole_model_reports():
    card = model_card(_detail(
        _test_result("performance", PERFORMANCE_REPORT, status="failed"),
        _test_result("accuracy", ACCURACY_REPORT),
    ))

    assert card["compiler"]["precision"] == "INT8"
    assert card["model_card"] == "https://huggingface.co/example/model"
    assert card["github_model_folder"] == (
        f"https://github.com/sima-neat/models/tree/{'a' * 40}/models/resnet_50"
    )
    assert card["benchmark"]["status"] == "failed"
    assert card["benchmark"]["pyneat_version"] == PYNEAT
    assert list(card["benchmark"]["measurements"]) == [
        "avg_power_watts", "energy_per_inference_joules", "latency_avg_ms", "throughput_fps",
    ]
    assert card["accuracy"]["status"] == "passed"
    assert card["accuracy"]["datasets"] == [{
        "id": "imagenet-2012-mini",
        "split": "val",
        "evaluated_samples": 1000,
        "available_samples": 1000,
        "metrics": {"top1_accuracy": 0.7652, "top5_accuracy": 0.9318},
    }]


def test_model_card_reads_explicit_model_scope_with_composed_components():
    report = {**PERFORMANCE_REPORT, "scope": "model", "components": {
        "backbone": {"execution_plan": {}},
        "decoder": {"execution_plan": {}},
    }}
    benchmark = model_card(_detail(_test_result("performance", report)))["benchmark"]
    assert benchmark == model_card(_detail(_test_result("performance", PERFORMANCE_REPORT)))["benchmark"]
    assert "components" not in benchmark


def test_model_card_preserves_independent_component_results_and_evidence():
    card = model_card(_detail(
        _test_result("performance", COMPONENT_PERFORMANCE_REPORT, status="failed"),
        _test_result("accuracy", ACCURACY_REPORT),
    ))
    benchmark = card["benchmark"]
    assert benchmark["status"] == "failed"
    assert benchmark["pyneat_version"] == PYNEAT
    assert benchmark["scope"] == "components"
    assert benchmark["measurements"] == {}
    assert benchmark["workload"] is None
    assert [c["id"] for c in benchmark["components"]] == ["image_encoder", "text_encoder"]
    for component in benchmark["components"]:
        original = COMPONENT_PERFORMANCE_REPORT["components"][component["id"]]
        assert component["measurements"] == original["metrics"]
        assert component["workload"] == original["workload"]
        for key in ("telemetry", "execution_plan", "mla_layer_stats", "mla_stage_stats"):
            assert component[key] == original[key]
    assert card["accuracy"] == model_card(_detail(accuracy=_test_result("accuracy", ACCURACY_REPORT)))["accuracy"]


def test_component_results_support_arbitrary_ids_and_stable_order():
    report = deepcopy(COMPONENT_PERFORMANCE_REPORT)
    report["components"] = {
        "z_audio_decoder": report["components"]["text_encoder"],
        "a_feature_extractor": report["components"]["image_encoder"],
    }
    first = model_card(_detail(_test_result("performance", report)))["benchmark"]
    report["components"] = dict(reversed(list(report["components"].items())))
    second = model_card(_detail(_test_result("performance", report)))["benchmark"]
    assert first == second
    assert [c["id"] for c in first["components"]] == ["a_feature_extractor", "z_audio_decoder"]


@pytest.mark.parametrize("components", [
    None, [], {}, {"image_encoder": None}, {"image_encoder": []},
    {"image_encoder": {}}, {"bad id": {"metrics": {}, "workload": "work"}},
    {"encoder": {"metrics": [], "workload": "work"}},
    {"encoder": {"metrics": {"throughput_fps": True}, "workload": "work"}},
    {"encoder": {"metrics": {"throughput_fps": "fast"}, "workload": "work"}},
    {"encoder": {"metrics": {}, "workload": None}},
    {"encoder": {"metrics": {}, "workload": " "}},
    {"encoder": {"metrics": {}, "workload": "work", "telemetry": []}},
    {"encoder": {"metrics": {}, "workload": "work", "execution_plan": []}},
])
def test_model_card_rejects_malformed_component_maps(components):
    report = {**COMPONENT_PERFORMANCE_REPORT, "components": components}
    benchmark = model_card(_detail(_test_result("performance", report)))["benchmark"]
    assert benchmark["status"] == "unsupported format"
    assert benchmark["measurements"] == {}
    assert not benchmark.get("components")


@pytest.mark.parametrize("scope", [None, "unknown", "", [], {}])
def test_model_card_rejects_invalid_scope_even_with_top_level_metrics(scope):
    report = {**PERFORMANCE_REPORT, "scope": scope}
    assert model_card(_detail(_test_result("performance", report)))["benchmark"]["status"] == "unsupported format"


@pytest.mark.parametrize("field,value", [
    ("schema_version", None), ("schema_version", 99), ("schema_version", "1"),
    ("schema_version", True), ("stage", "accuracy"), ("runtime", []),
    ("runtime", {}), ("runtime", {"pyneat": []}),
    ("runtime", {"pyneat": PYNEAT, "build": []}),
    ("runtime", "bad runtime"), ("metrics", {}), ("workload", "aggregate"),
    ("telemetry", {}),
])
def test_model_card_rejects_unsupported_component_reports(field, value):
    report = {**COMPONENT_PERFORMANCE_REPORT, field: value}
    benchmark = model_card(_detail(_test_result("performance", report)))["benchmark"]
    assert benchmark["status"] == "unsupported format"
    assert benchmark["measurements"] == {}


def test_model_card_rejects_missing_component_report_version():
    report = {key: value for key, value in COMPONENT_PERFORMANCE_REPORT.items() if key != "schema_version"}
    assert model_card(_detail(_test_result("performance", report)))["benchmark"]["status"] == "unsupported format"


@pytest.mark.parametrize("width", [80, 120])
def test_component_benchmark_rendering_labels_each_workload_and_measurement(monkeypatch, width):
    output = StringIO()
    monkeypatch.setattr(rendering, "_console", lambda: Console(file=output, width=width, color_system=None))
    card = model_card(_detail(_test_result("performance", COMPONENT_PERFORMANCE_REPORT)))
    render_model_card(card)
    rendered = output.getvalue()
    image = rendered.index("Image encoder (image_encoder)")
    text = rendered.index("Text encoder (text_encoder)")
    assert image < text
    for component_id, start, end in (("image_encoder", image, text), ("text_encoder", text, len(rendered))):
        section = rendered[start:end]
        original = COMPONENT_PERFORMANCE_REPORT["components"][component_id]
        # Rich wraps workloads at terminal width; compare words rather than border characters.
        assert all(word in section for word in original["workload"].split())
        for metric, value in original["metrics"].items():
            assert metric in section
            assert str(value) in section
    assert "Independent component benchmarks" in rendered
    assert "unsupported format" not in rendered
    assert "874.4" not in rendered  # No sum of independently measured throughputs.


@pytest.mark.parametrize("report", [
    {**PERFORMANCE_REPORT, "schema_version": 2},
    {**PERFORMANCE_REPORT, "schema": "sima.benchmark"},
    {**PERFORMANCE_REPORT, "stage": "accuracy"},
    {**PERFORMANCE_REPORT, "metrics": None},
    None,
])
def test_model_card_rejects_unsupported_reports(report):
    benchmark = model_card(_detail(_test_result("performance", report)))["benchmark"]
    assert benchmark["status"] == "unsupported format"
    assert benchmark["measurements"] == {}


def test_model_card_reports_unmeasured_stages():
    card = model_card(_detail())
    assert card["benchmark"]["status"] == "not measured"
    assert card["accuracy"] == {"status": "not measured", "pyneat_version": None, "datasets": []}


def test_model_card_rendering_uses_panels_and_report_metrics(monkeypatch):
    output = StringIO()
    monkeypatch.setattr(
        rendering,
        "_console",
        lambda: Console(file=output, width=100, color_system=None),
    )
    card = model_card(_detail(
        _test_result("performance", PERFORMANCE_REPORT),
        _test_result("accuracy", ACCURACY_REPORT),
    ))
    card["artifacts"] = [
        {
            "name": "mpk",
            "artifact_type": "model-pack",
            "size_bytes": 31_469_497,
            "sha256": "c" * 64,
        }
    ]

    render_model_card(card)
    rendered = output.getvalue()

    assert "╭─ Model Card" in rendered
    assert "╭─ Artifacts" in rendered
    assert "30.0 MiB" in rendered
    assert "throughput_fps" in rendered
    assert "886.926" in rendered
    assert "imagenet-2012-mini / val" in rendered
    assert "1,000 / 1,000" in rendered
    assert "76.52%" in rendered
    assert "93.18%" in rendered
    assert "GitHub commit" not in rendered
    assert "Model folder" in rendered
    assert "/models/resnet_50" in rendered


def test_branches_accepts_staging_flag_before_or_after_subcommand():
    fake_client = Mock()
    fake_client.branches.return_value = [{"name": "develop"}]
    runner = CliRunner()
    with patch("sima_cli.models.commands.RegistryClient", return_value=fake_client) as client_type:
        first = runner.invoke(models_group, ["--stg", "branches"])
        second = runner.invoke(models_group, ["branches", "--stg"])

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert all(call.args[0] == STAGING_BASE_URL for call in client_type.call_args_list)


def test_list_json_is_non_interactive_and_returns_catalog_models():
    fake_client = Mock()
    fake_client.catalog_models.return_value = [_run("package")]
    runner = CliRunner()
    with patch("sima_cli.models.commands.RegistryClient", return_value=fake_client), patch(
        "sima_cli.models.commands.select_run"
    ) as select:
        result = runner.invoke(models_group, ["--stg", "list", "--branch", "develop", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["models"][0]["id"] == "package"
    select.assert_not_called()


def test_list_json_defaults_to_main_without_prompting():
    fake_client = Mock()
    fake_client.catalog_models.return_value = []

    with patch(
        "sima_cli.models.commands.RegistryClient", return_value=fake_client
    ), patch(
        "sima_cli.models.commands._is_interactive", return_value=True
    ), patch(
        "sima_cli.models.commands.select_branch"
    ) as select:
        result = CliRunner().invoke(models_group, ["--stg", "list", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["branch"] == "main"
    fake_client.catalog_models.assert_called_once_with("main", query=None, hydrate=True)
    fake_client.branches.assert_not_called()
    select.assert_not_called()


@pytest.mark.parametrize("interactive", [False, True])
def test_list_defaults_to_main_without_branch_picker(interactive):
    fake_client = Mock()
    fake_client.catalog_models.return_value = []

    with patch("sima_cli.models.commands.RegistryClient", return_value=fake_client), patch(
        "sima_cli.models.commands._is_interactive", return_value=interactive
    ):
        result = CliRunner().invoke(models_group, ["--stg", "list"])

    assert result.exit_code == 0, result.output
    fake_client.branches.assert_not_called()
    fake_client.catalog_models.assert_called_once_with("main", query=None, hydrate=False)


def test_noninteractive_list_requires_json_instead_of_rendering_overview_table():
    fake_client = Mock()
    fake_client.catalog_models.return_value = [_run()]

    with patch("sima_cli.models.commands.RegistryClient", return_value=fake_client):
        result = CliRunner().invoke(
            models_group, ["--stg", "list", "--branch", "develop"]
        )

    assert result.exit_code == 1
    assert "Use --json to list models" in result.output
    assert "Package    Target    Size" not in result.output
    fake_client.catalog_models.assert_called_once_with("develop", query=None, hydrate=False)


def test_model_variant_group_rejects_ambiguous_promoted_packages():
    packages = []
    for package_id in ("optimized", "portable"):
        run = _run(run_id=package_id, variant_id="modalix_int8")
        run["run_type"] = "model_package"
        run["metadata"]["package_id"] = package_id
        packages.append(run)
    with pytest.raises(ModelRegistryError, match="optimized, portable"):
        rendering.group_model_variants(packages)


def test_model_variant_group_prefers_the_default_package():
    packages = []
    for package_id in ("optimized", "default"):
        run = _run(run_id=package_id, variant_id="modalix_int8")
        run["run_type"] = "model_package"
        run["metadata"]["package_id"] = package_id
        packages.append(run)

    models = rendering.group_model_variants(packages)

    assert models[0]["variants"][0]["run"]["id"] == "default"


def test_interactive_selection_chooses_model_then_variant(monkeypatch):
    resnet = _run(run_id="resnet", variant_id="modalix_int8")
    resnet["metadata"]["display_name"] = "ResNet-50"
    yolo_bf16 = _run(
        run_id="yolo-bf16", model_id="yolo26_tiny", variant_id="modalix_bf16"
    )
    yolo_bf16["metadata"]["display_name"] = "YOLO26 Tiny"
    yolo_int8 = _run(
        run_id="yolo-int8", model_id="yolo26_tiny", variant_id="modalix_int8"
    )
    yolo_int8["metadata"]["display_name"] = "YOLO26 Tiny"
    prompts = []

    def fuzzy(**kwargs):
        prompts.append(kwargs)
        prompt = Mock()
        prompt.execute.return_value = (
            "YOLO26 Tiny (yolo26_tiny) — 2 variants"
            if len(prompts) == 1
            else "yolo26_tiny / modalix_int8 — model-compiler 2.1.3 — modalix"
        )
        return prompt

    monkeypatch.setattr(rendering.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(rendering.inquirer, "fuzzy", fuzzy)

    selected = rendering.select_run([yolo_int8, resnet, yolo_bf16])

    assert selected["id"] == "yolo-int8"
    assert [prompt["message"] for prompt in prompts] == [
        "Select a model:",
        "Select a variant:",
    ]
    assert prompts[0]["choices"][-1] == "Cancel"
    assert prompts[1]["choices"][-1] == "Cancel"


def test_interactive_branch_selection_uses_available_branch_names(monkeypatch):
    prompt = Mock()
    prompt.execute.return_value = "develop"
    fuzzy = Mock(return_value=prompt)
    monkeypatch.setattr(rendering.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(rendering.inquirer, "fuzzy", fuzzy)

    selected = rendering.select_branch(
        [{"name": "develop", "run_count": 335}, {"name": "main", "run_count": 11}]
    )

    assert selected == "develop"
    assert fuzzy.call_args.kwargs["message"] == "Select a branch:"
    assert fuzzy.call_args.kwargs["choices"] == [
        {"name": "develop", "value": "develop"},
        {"name": "main", "value": "main"},
        {"name": "Cancel", "value": None},
    ]


def test_list_accepts_short_branch_option():
    fake_client = Mock()
    fake_client.catalog_models.return_value = []

    with patch("sima_cli.models.commands.RegistryClient", return_value=fake_client):
        result = CliRunner().invoke(models_group, ["--stg", "list", "-b", "develop"])

    assert result.exit_code == 0, result.output
    fake_client.catalog_models.assert_called_once_with("develop", query=None, hydrate=False)
    fake_client.branches.assert_not_called()


def test_list_prompts_for_branch_on_request():
    fake_client = Mock()
    fake_client.branches.return_value = [{"name": "develop"}, {"name": "main"}]
    fake_client.catalog_models.return_value = []

    with patch(
        "sima_cli.models.commands.RegistryClient", return_value=fake_client
    ), patch(
        "sima_cli.models.commands._is_interactive", return_value=True
    ), patch(
        "sima_cli.models.commands.select_branch", return_value="develop"
    ) as select:
        result = CliRunner().invoke(models_group, ["--stg", "list", "--select-branch"])

    assert result.exit_code == 0, result.output
    fake_client.branches.assert_called_once_with()
    select.assert_called_once_with(fake_client.branches.return_value)
    fake_client.catalog_models.assert_called_once_with("develop", query=None, hydrate=False)


def test_list_passes_query_to_registry_search():
    fake_client = Mock()
    fake_client.catalog_models.return_value = []

    with patch("sima_cli.models.commands.RegistryClient", return_value=fake_client):
        result = CliRunner().invoke(
            models_group,
            [
                "--stg",
                "list",
                "--branch",
                "main",
                "--query",
                "yolo object detection",
            ],
        )

    assert result.exit_code == 0, result.output
    fake_client.catalog_models.assert_called_once_with("main", query="yolo object detection", hydrate=False)


def test_interactive_list_renders_selected_model_card_without_forcing_download():
    run = _run()
    fake_client = Mock()
    fake_client.hydrate_catalog_model.return_value = run
    fake_client.catalog_models.return_value = [run]
    fake_client.run.return_value = {"run": run, "artifacts": []}
    fake_client.detail.return_value = {
        "summary": {"run": run, "artifacts": []},
        "provenance": {},
        "tests": {"test_results": []},
        "metrics": {"measurements": []},
    }
    fake_client.whole_model_result.return_value = None
    fake_client.taxonomy.return_value = None

    with patch("sima_cli.models.commands.RegistryClient", return_value=fake_client), patch(
        "sima_cli.models.commands._is_interactive", return_value=True
    ), patch("sima_cli.models.commands.select_run", return_value=run), patch(
        "sima_cli.models.commands.click.confirm", return_value=False
    ):
        result = CliRunner().invoke(
            models_group, ["--stg", "list", "--branch", "develop"]
        )

    assert result.exit_code == 0, result.output
    assert "resnet_50" in result.output
    assert "Benchmark" in result.output
    assert "not measured" in result.output
    assert "Package    Target    Size" not in result.output
    fake_client.run.assert_called_once_with("run-1")
    fake_client.detail.assert_called_once_with("run-1", summary=fake_client.run.return_value)
    fake_client.download.assert_not_called()


@pytest.mark.parametrize("report", [PERFORMANCE_REPORT, COMPONENT_PERFORMANCE_REPORT])
def test_interactive_package_selection_loads_whole_model_results_for_its_profile(report):
    package = _run(run_id="package-run", variant_id="modalix_int8")
    package["run_type"] = "model_package"
    package["metadata"].update(
        {
            "build_profile_id": "modalix_int8",
            "package_id": "default",
            "component_run_ids": {"model": "compile-run"},
        }
    )
    package["benchmark_fingerprints"] = {"performance": FINGERPRINT}
    compile_run = _run(run_id="compile-run", variant_id="modalix_int8")
    fake_client = Mock(spec=RegistryClient)
    fake_client.hydrate_catalog_model.return_value = package
    fake_client.catalog_models.return_value = [package]
    fake_client.run.return_value = {"run": package, "artifacts": []}
    fake_client.detail.return_value = {
        "summary": {"run": compile_run, "artifacts": []},
        "provenance": {},
        "tests": {"test_results": []},
        "metrics": {"measurements": []},
    }
    fake_client.whole_model_result.side_effect = lambda stage, fingerprint: (
        _test_result("performance", report) if fingerprint else None
    )
    fake_client.taxonomy.return_value = None

    with patch("sima_cli.models.commands.RegistryClient", return_value=fake_client), patch(
        "sima_cli.models.commands._is_interactive", return_value=True
    ), patch("sima_cli.models.commands.select_run", return_value=package), patch(
        "sima_cli.models.commands.click.confirm", return_value=False
    ):
        result = CliRunner().invoke(
            models_group, ["--stg", "list", "--branch", "develop"]
        )

    assert result.exit_code == 0, result.output
    assert "latency_avg_ms" in result.output
    if report.get("scope") == "components":
        assert "Image encoder" in result.output
        assert "Text encoder" in result.output
        assert "230.5" in result.output
        assert "643.9" in result.output
    assert "not measured" in result.output
    assert [call.args for call in fake_client.whole_model_result.call_args_list] == [
        ("performance", FINGERPRINT),
        ("accuracy", None),
    ]
    fake_client.detail.assert_called_once_with("compile-run")
    fake_client.run.assert_called_once_with("package-run")


@pytest.mark.parametrize("command", ["branches", "list", "download"])
def test_default_commands_use_production(monkeypatch, command):
    monkeypatch.delenv("SIMA_MODELS_REGISTRY_BASE_URL", raising=False)
    monkeypatch.delenv("SIMA_MODELS_REGISTRY_PRODUCTION_URL", raising=False)
    client = Mock()
    client.branches.return_value = []
    client.catalog_models.return_value = []
    args = [command, "--json"]
    if command == "download":
        args += ["--id", "missing", "--variant", "int8"]
    with patch("sima_cli.models.commands.RegistryClient", return_value=client) as constructor:
        result = CliRunner().invoke(models_group, args)
    constructor.assert_called_once_with(PRODUCTION_BASE_URL)
    assert result.exit_code == (1 if command == "download" else 0)


def test_download_command_resolves_and_downloads_selected_model(tmp_path):
    run = _run(run_id="package-run", model_id="rf_detr_small")
    run["run_type"] = "model_package"
    run["metadata"] = {
        "model_id": "rf_detr_small",
        "build_profile_id": "modalix_int8_bf16",
        "package_id": "default",
        "component_run_ids": {
            "backbone": "backbone-run",
            "transformer": "transformer-run",
        },
    }
    content = b"model"
    artifact = {
        "name": "package",
        "artifact_type": "model-package",
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }
    fake_client = Mock()
    fake_client.catalog_models.return_value = [{**run, "downloadable": True}]
    fake_client.hydrate_catalog_model.return_value = fake_client.catalog_models.return_value[0]
    fake_client.run.return_value = {"run": run, "artifacts": [artifact]}
    signed = {
        "download_url": "https://download.example/model",
        "s3_key": (
            "models/develop/revision/rf_detr_small/modalix_int8_bf16/packages/"
            "default/rf_detr_small_modalix_int8_bf16_default.zip"
        ),
    }
    fake_client.artifact_download.return_value = signed
    expected = (
        tmp_path
        / "rf_detr_small"
        / "modalix_int8_bf16"
        / "rf_detr_small_modalix_int8_bf16_default.zip"
    )
    fake_client.download.return_value = expected

    with patch("sima_cli.models.commands.RegistryClient", return_value=fake_client):
        result = CliRunner().invoke(
            models_group,
            [
                "--stg",
                "download",
                "--id",
                "rf_detr_small",
                "--variant",
                "modalix_int8_bf16",
                "--output",
                str(tmp_path),
                "--json",
            ],
        )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["path"] == str(expected)
    assert payload["build_profile_id"] == "modalix_int8_bf16"
    assert payload["filename"] == "rf_detr_small_modalix_int8_bf16_default.zip"
    fake_client.catalog_models.assert_called_once_with(
        "main", model_id="rf_detr_small", variant_id="modalix_int8_bf16", for_download=True, hydrate=False,
    )
    fake_client.download.assert_called_once_with(
        "package-run", artifact, expected, force=False, initial_download=signed
    )


def test_download_accepts_short_branch_option(tmp_path):
    run = _run()
    artifact = {
        "name": "mpk",
        "artifact_type": "model-pack",
        "size_bytes": 5,
        "sha256": hashlib.sha256(b"model").hexdigest(),
    }
    signed = {
        "download_url": "https://download.example/model",
        "s3_key": "models/run/resnet_50_int8_mpk.tar.gz",
    }
    fake_client = Mock()
    fake_client.catalog_models.return_value = [{**run, "downloadable": True}]
    fake_client.hydrate_catalog_model.return_value = fake_client.catalog_models.return_value[0]
    fake_client.run.return_value = {"run": run, "artifacts": [artifact]}
    fake_client.artifact_download.return_value = signed
    destination = tmp_path / "resnet_50" / "int8" / "resnet_50_int8_mpk.tar.gz"
    fake_client.download.return_value = destination

    with patch("sima_cli.models.commands.RegistryClient", return_value=fake_client):
        result = CliRunner().invoke(
            models_group,
            [
                "--stg",
                "download",
                "-b",
                "develop",
                "--id",
                "resnet_50",
                "--variant",
                "int8",
                "--output",
                str(tmp_path),
            ],
        )

    assert result.exit_code == 0, result.output
    fake_client.catalog_models.assert_called_once_with(
        "develop", model_id="resnet_50", variant_id="int8", for_download=True, hydrate=False,
    )


@pytest.mark.parametrize("failure", [False, True])
def test_archive_retry_reclaims_own_orphan_partial(tmp_path, failure):
    destination = tmp_path / "model.zip"
    destination.write_bytes(b"previous working archive")
    partial = tmp_path / ".model.zip.part"
    partial.write_bytes(b"orphan from a terminated process" * 100)
    unrelated = tmp_path / ".other.zip.part"
    unrelated.write_bytes(b"another download")
    content = b"verified archive"
    artifact = {"name": "package", "size_bytes": len(content),
                "sha256": "a" * 64 if failure else hashlib.sha256(content).hexdigest()}
    session = FakeSession([
        FakeResponse(payload={"artifact": {"download_url": "https://download.example/model"}}),
        FakeResponse(content=content),
    ])
    client = RegistryClient("https://registry.example", session=session)
    if failure:
        with pytest.raises(ModelRegistryError, match="SHA-256 mismatch"):
            client.download("run", artifact, destination, force=True)
        assert destination.read_bytes() == b"previous working archive"
    else:
        client.download("run", artifact, destination, force=True)
        assert destination.read_bytes() == content
    assert not partial.exists()
    assert unrelated.read_bytes() == b"another download"
    assert list(tmp_path.glob("*.part")) == [unrelated]


def test_archive_download_lock_preserves_active_partial(tmp_path):
    destination = tmp_path / "model.zip"
    partial = tmp_path / ".model.zip.part"
    partial.write_bytes(b"active transfer")
    session = FakeSession([])
    artifact = {"name": "package", "size_bytes": 1, "sha256": "a" * 64}
    with _download_lock(destination):
        with pytest.raises(ModelRegistryError, match="Another download"):
            RegistryClient("https://registry.example", session=session).download("run", artifact, destination)
    assert partial.read_bytes() == b"active transfer"
    assert session.calls == []


@pytest.mark.parametrize("staging", [False, True])
def test_endpoint_override_precedence(monkeypatch, staging):
    monkeypatch.setenv("SIMA_MODELS_REGISTRY_PRODUCTION_URL", "https://production.example/")
    monkeypatch.setenv("SIMA_MODELS_REGISTRY_BASE_URL", "https://base.example/")
    assert resolve_base_url(staging, "https://explicit.example/") == "https://explicit.example"
    assert resolve_base_url(staging) == "https://base.example"
    monkeypatch.delenv("SIMA_MODELS_REGISTRY_BASE_URL")
    assert resolve_base_url(staging) == (STAGING_BASE_URL if staging else "https://production.example")


@pytest.mark.parametrize("flag", ["--stg", "--staging"])
@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("command", ["branches", "list", "download"])
def test_cli_staging_and_conflicting_overrides(monkeypatch, flag, before, override, command):
    monkeypatch.delenv("SIMA_MODELS_REGISTRY_BASE_URL", raising=False)
    monkeypatch.setenv("SIMA_MODELS_REGISTRY_PRODUCTION_URL", "https://production.example")
    if override:
        monkeypatch.setenv("SIMA_MODELS_REGISTRY_BASE_URL", "https://base.example")
    client = Mock()
    client.branches.return_value = []
    client.catalog_models.return_value = []
    args = [flag, command] if before else [command, flag]
    args += ["--json"]
    if command == "download":
        args += ["--id", "missing", "--variant", "int8"]
    with patch("sima_cli.models.commands.RegistryClient", return_value=client) as constructor:
        result = CliRunner().invoke(models_group, args)
    constructor.assert_called_once_with("https://base.example" if override else STAGING_BASE_URL)
    assert result.exit_code == (1 if command == "download" else 0)


@pytest.mark.parametrize("base_url", [PRODUCTION_BASE_URL, STAGING_BASE_URL])
@pytest.mark.parametrize("status", [404, 403, 503])
def test_catalog_errors_never_fall_back(base_url, status):
    session = FakeSession([FakeResponse(status_code=status, payload={"error": {"message": "Unavailable"}})])
    client = RegistryClient(base_url, session=session)
    with patch("sima_cli.models.commands.RegistryClient", return_value=client):
        result = CliRunner().invoke(models_group, ["list", "--branch", "develop", "--json"])
    assert result.exit_code == 1
    assert base_url in result.output
    assert str(status) in result.output
    if status == 404:
        assert "No published model catalog for branch 'develop'" in result.output
    assert len(session.calls) == 1
    assert session.calls[0][1]["params"] == {"git_ref": "refs/heads/develop"}


@pytest.mark.parametrize("json_output", [False, True])
def test_empty_published_catalog_is_clear(json_output):
    session = FakeSession([FakeResponse(payload={"catalog": {"document": {"models": []}}})])
    client = RegistryClient(PRODUCTION_BASE_URL, session=session)
    args = ["list", "--branch", "empty"] + (["--json"] if json_output else [])
    with patch("sima_cli.models.commands.RegistryClient", return_value=client):
        result = CliRunner().invoke(models_group, args)
    assert result.exit_code == 0
    if json_output:
        assert json.loads(result.output)["models"] == []
    else:
        assert "No completed model builds match branch 'empty'" in result.output
    assert len(session.calls) == 1


@pytest.mark.parametrize("base_url", [PRODUCTION_BASE_URL, STAGING_BASE_URL])
@pytest.mark.parametrize("failure", [None, "size", "checksum"])
def test_verified_download_on_both_endpoints(tmp_path, base_url, failure):
    content = b"verified model bytes"
    artifact = {
        "name": "package", "size_bytes": len(content) + (failure == "size"),
        "sha256": "0" * 64 if failure == "checksum" else hashlib.sha256(content).hexdigest(),
    }
    session = FakeSession([
        FakeResponse(payload={"artifact": {"download_url": "https://download.example/model"}}),
        FakeResponse(content=content),
    ])
    client = RegistryClient(base_url, session=session)
    destination = tmp_path / "model.tar.gz"
    if failure:
        with pytest.raises(ModelRegistryError, match="size mismatch" if failure == "size" else "SHA-256 mismatch"):
            client.download("run", artifact, destination)
        assert not destination.exists()
        assert not destination.with_name(".model.tar.gz.part").exists()
    else:
        assert client.download("run", artifact, destination) == destination
        assert destination.read_bytes() == content
    assert session.calls[0][0] == base_url + "/v1/runs/run/artifacts/package"


def _registry_client_with_existing_download(tmp_path):
    """A real client whose download target already exists under tmp_path."""
    run = _run()
    artifact = {
        "name": "mpk",
        "artifact_type": "model-pack",
        "size_bytes": 5,
        "sha256": hashlib.sha256(b"model").hexdigest(),
    }
    catalog = {"catalog": {"document": {"models": [{
        "id": "resnet_50", "license": {"spdx": "Apache-2.0"},
        "approved_deployments": {"int8": {"artifacts": [{
            "run_id": run["id"], "component_id": "model", "artifact_name": "mpk",
        }]}},
    }]}}}
    client = RegistryClient(PRODUCTION_BASE_URL, session=FakeSession([
        FakeResponse(payload=catalog),
        FakeResponse(payload={"run": run, "artifacts": [artifact]}),
    ]))
    client.artifact_download = Mock(return_value={
        "download_url": "https://download.example/model",
        "s3_key": "models/run/resnet_50_int8_mpk.tar.gz",
    })
    existing = tmp_path / "resnet_50" / "int8" / "resnet_50_int8_mpk.tar.gz"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"model")
    return client, existing


def test_download_json_reports_existing_destination_as_json(tmp_path):
    client, existing = _registry_client_with_existing_download(tmp_path)
    args = ["download", "--branch", "develop", "--id", "resnet_50", "--variant", "int8",
            "--output", str(tmp_path), "--json"]
    with patch("sima_cli.models.commands.RegistryClient", return_value=client):
        result = CliRunner().invoke(models_group, args)

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "destination_exists"
    assert str(existing) in payload["error"]["message"]
    assert "--force" in payload["error"]["message"]
    assert "Error:" not in result.stdout
    assert existing.read_bytes() == b"model"


def test_download_without_json_keeps_plain_text_error(tmp_path):
    client, existing = _registry_client_with_existing_download(tmp_path)
    args = ["download", "--branch", "develop", "--id", "resnet_50", "--variant", "int8",
            "--output", str(tmp_path)]
    with patch("sima_cli.models.commands.RegistryClient", return_value=client):
        result = CliRunner().invoke(models_group, args)

    assert result.exit_code == 1
    assert result.stdout == ""
    assert f"Error: Destination already exists: {existing}" in result.stderr


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (["branches", "--json"], "http_error"),
        (["list", "--branch", "develop", "--json"], "http_error"),
        (["download", "--branch", "develop", "--id", "resnet_50", "--variant", "int8", "--json"],
         "http_error"),
        (["list", "--branch", "missing", "--json"], "branch_not_found"),
    ],
)
def test_models_json_commands_report_registry_errors_as_json(args, code):
    status = 404 if code == "branch_not_found" else 503
    session = FakeSession([FakeResponse(status_code=status, payload={"error": {"message": "Unavailable"}})])
    client = RegistryClient(PRODUCTION_BASE_URL, session=session)
    with patch("sima_cli.models.commands.RegistryClient", return_value=client):
        result = CliRunner().invoke(models_group, args)

    assert result.exit_code == 1, result.output
    error = json.loads(result.stdout)["error"]
    assert error["code"] == code
    assert PRODUCTION_BASE_URL in error["message"]


def test_download_json_reports_missing_build_as_json():
    client = Mock()
    client.catalog_models.return_value = []
    args = ["download", "--id", "missing", "--variant", "int8", "--json"]
    with patch("sima_cli.models.commands.RegistryClient", return_value=client):
        result = CliRunner().invoke(models_group, args)

    assert result.exit_code == 1
    assert json.loads(result.stdout) == {"error": {
        "code": "build_not_found",
        "message": "No completed model build found for model 'missing', variant 'int8'.",
    }}


@pytest.mark.parametrize("json_output", [True, False])
def test_download_reports_filesystem_errors_without_traceback(tmp_path, json_output):
    client, _ = _registry_client_with_existing_download(tmp_path)
    args = ["download", "--branch", "develop", "--id", "resnet_50", "--variant", "int8",
            "--output", str(tmp_path / "out")] + (["--json"] if json_output else [])
    denied = PermissionError(13, "Permission denied", str(tmp_path / "out"))
    with patch("sima_cli.models.commands.RegistryClient", return_value=client), \
            patch("pathlib.Path.mkdir", side_effect=denied):
        result = CliRunner().invoke(models_group, args)

    assert result.exit_code == 1
    assert not isinstance(result.exception, PermissionError)
    if json_output:
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "filesystem_error"
        assert "Permission denied" in error["message"]
    else:
        assert result.stdout == ""
        assert "Error: [Errno 13] Permission denied" in result.stderr


class _FailingStreamResponse(FakeResponse):
    def __init__(self, error):
        super().__init__()
        self._error = error

    def iter_content(self, chunk_size=0):
        del chunk_size
        raise self._error


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        ("disk_full", "filesystem_error"),
        ("connection_reset", "network_error"),
    ],
)
def test_wrapped_download_io_errors_keep_their_code(tmp_path, failure, code):
    content = b"verified model bytes"
    artifact = {"name": "package", "size_bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest()}
    if failure == "disk_full":
        stream = _FailingStreamResponse(OSError(errno.ENOSPC, "No space left on device"))
    else:
        stream = _FailingStreamResponse(requests.ConnectionError("Connection reset by peer"))
    session = FakeSession([
        FakeResponse(payload={"artifact": {"download_url": "https://download.example/model"}}),
        stream,
    ])
    client = RegistryClient(PRODUCTION_BASE_URL, session=session)

    with pytest.raises(ModelRegistryError) as caught:
        client.download("run", artifact, tmp_path / "model.tar.gz")

    assert caught.value.code == code
    assert not (tmp_path / "model.tar.gz").exists()


def _deployment_catalog(selection_field, license_id="Apache-2.0"):
    return {"catalog": {"document": {"models": [
        {"id": "other", "packages": [{
            "build_profile_id": "int8", "package_id": "default", "run_id": "other-run",
        }]},
        {"id": "detector", "license": {"spdx": license_id}, "builds": [],
         "benchmark_fingerprints": {"int8": {"performance": FINGERPRINT}},
         selection_field: {"int8": {"artifacts": [
             {"component_id": "encoder", "run_id": "encoder-run", "artifact_name": "mpk"},
             {"component_id": "decoder", "run_id": "decoder-run", "artifact_name": "mpk"},
             {"package_id": "default", "run_id": "selected", "artifact_name": "package"},
         ]}}},
    ]}}}


@pytest.mark.parametrize("selection_field", ["approved_deployments", "branch_deployments"])
@pytest.mark.parametrize("complete", [True, False])
def test_selected_deployment_uses_its_component_runs_for_benchmark(selection_field, complete):
    run = _run("selected", model_id="detector")
    run["run_type"] = "model_package"
    components = {"encoder": "encoder-run"}
    if complete:
        components["decoder"] = "decoder-run"
    run["metadata"].update(package_id="default", component_run_ids=components)
    session = FakeSession([
        FakeResponse(payload=_deployment_catalog(selection_field)),
        FakeResponse(payload=_package_summary(run)),
    ])
    client = RegistryClient("https://registry.example", session=session)

    rows = client.catalog_models("main", model_id="detector", variant_id="int8", for_download=True)

    assert len(session.calls) == 2
    assert session.calls[-1][0].endswith("/v1/runs/selected")
    assert rows[0]["benchmark_fingerprints"] == ({"performance": FINGERPRINT} if complete else {})


@pytest.mark.parametrize("selection_field", ["approved_deployments", "branch_deployments"])
def test_package_only_deployment_keeps_fingerprints_when_catalog_builds_match(selection_field):
    catalog = _deployment_catalog(selection_field)
    model = catalog["catalog"]["document"]["models"][1]
    deployment = model[selection_field]["int8"]
    model["builds"] = [
        {**root, "build_profile_id": "int8"}
        for root in deployment["artifacts"] if "component_id" in root
    ]
    deployment["artifacts"] = [root for root in deployment["artifacts"] if "package_id" in root]
    fingerprints = {"accuracy": "e" * 64, "performance": FINGERPRINT}
    model["benchmark_fingerprints"]["int8"] = fingerprints
    run = _run("selected", model_id="detector")
    run["run_type"] = "model_package"
    run["metadata"].update(
        package_id="default", component_run_ids={"encoder": "encoder-run", "decoder": "decoder-run"},
    )
    client = RegistryClient("https://registry.example", session=FakeSession([
        FakeResponse(payload=catalog),
        FakeResponse(payload=_package_summary(run)),
    ]))

    [selected] = client.catalog_models("main", model_id="detector", variant_id="int8")

    assert selected["benchmark_fingerprints"] == fingerprints
    assert selected["benchmark_component_run_ids"] == ["decoder-run", "encoder-run"]


def test_catalog_picker_reads_no_run_summaries_until_selection():
    session = FakeSession([FakeResponse(payload=_deployment_catalog("approved_deployments"))])
    client = RegistryClient("https://registry.example", session=session)

    assert {row["id"] for row in client.catalog_models("main", hydrate=False)} == {"selected", "other-run"}
    assert len(session.calls) == 1


@pytest.mark.parametrize(("query", "expected"), [("modalities", set()), ("embeddings", {"selected"})])
def test_catalog_query_matches_category_values_not_key_names(query, expected):
    catalog = _deployment_catalog("approved_deployments")
    catalog["catalog"]["document"]["models"][1]["categories"] = {
        "modalities": {"inputs": ["image"], "outputs": ["embeddings"]},
    }
    client = RegistryClient("https://registry.example", session=FakeSession([FakeResponse(payload=catalog)]))

    assert {row["id"] for row in client.catalog_models("main", query=query, hydrate=False)} == expected


@pytest.mark.parametrize("license_id", ["LicenseRef-OpenStereo-Academic", None])
def test_download_blocks_catalog_license_before_run_lookup(license_id):
    session = FakeSession([FakeResponse(payload=_deployment_catalog("approved_deployments", license_id))])
    client = RegistryClient("https://registry.example", session=session)
    with patch("sima_cli.models.commands.RegistryClient", return_value=client):
        result = CliRunner().invoke(models_group, ["download", "--id", "detector", "--variant", "int8"])

    assert result.exit_code == 1
    assert "not downloadable" in result.output
    assert (license_id or "does not identify the model's license") in result.output
    assert len(session.calls) == 1


@pytest.mark.parametrize("variant, code", [("int8", "not_downloadable"), ("nosuch", "build_not_found")])
def test_download_json_codes_licence_refusal_after_variant_check(variant, code):
    session = FakeSession([FakeResponse(payload=_deployment_catalog(
        "approved_deployments", "LicenseRef-OpenStereo-Academic"))])
    client = RegistryClient("https://registry.example", session=session)
    with patch("sima_cli.models.commands.RegistryClient", return_value=client):
        result = CliRunner().invoke(
            models_group, ["download", "--id", "detector", "--variant", variant, "--json"])

    assert result.exit_code == 1
    assert json.loads(result.output)["error"]["code"] == code


@pytest.mark.parametrize("license_id", ["CC-BY-4.0", "LicenseRef-OpenMDW-1.1", "LicenseRef-Unlisted"])
def test_download_allows_license_the_cli_does_not_block(license_id):
    run = _run("selected", model_id="detector")
    run["run_type"] = "model_package"
    run["metadata"].update(
        package_id="default", component_run_ids={"encoder": "encoder-run", "decoder": "decoder-run"},
    )
    session = FakeSession([
        FakeResponse(payload=_deployment_catalog("approved_deployments", license_id)),
        FakeResponse(payload=_package_summary(run)),
    ])
    client = RegistryClient("https://registry.example", session=session)

    [selected] = client.catalog_models("main", model_id="detector", variant_id="int8", for_download=True)

    assert selected["downloadable"] is True
    assert selected["download_block_reason"] is None


def test_interactive_list_refuses_download_even_with_yes():
    run = {**_run(), "downloadable": False, "download_block_reason": "Redistribution prohibited."}
    client = Mock(spec=RegistryClient)
    client.catalog_models.return_value = [run]
    client.hydrate_catalog_model.return_value = run
    client.run.return_value = {"run": run, "artifacts": []}
    with patch("sima_cli.models.commands.RegistryClient", return_value=client), patch(
        "sima_cli.models.commands._is_interactive", return_value=True
    ), patch("sima_cli.models.commands.select_run", return_value=run), patch(
        "sima_cli.models.commands._selected_model_detail", return_value=_detail()
    ), patch("sima_cli.models.commands._taxonomy", return_value=None), patch(
        "sima_cli.models.commands.click.confirm"
    ) as confirm:
        result = CliRunner().invoke(models_group, ["list"], obj={"yes": True})

    assert result.exit_code == 0, result.output
    assert "Redistribution prohibited." in result.output
    confirm.assert_not_called()
    client.artifact_download.assert_not_called()
    client.download.assert_not_called()


@pytest.mark.parametrize(("status", "headers", "expected"), [
    (403, {"X-Cache": "Error from cloudfront"}, "may be rate limiting"),
    (403, {}, "Forbidden"),
    (429, {}, "rate limited"),
])
def test_registry_rate_limit_errors_distinguish_edge_blocks(status, headers, expected):
    client = RegistryClient(PRODUCTION_BASE_URL, session=FakeSession([
        FakeResponse(status_code=status, reason="Forbidden", headers=headers),
    ]))
    with pytest.raises(ModelRegistryError, match=expected) as caught:
        client.branches()
    assert caught.value.code == "http_error"


def test_deployment_benchmark_rejects_stale_catalog_fingerprint():
    session = FakeSession([
        FakeResponse(payload={"run": {"id": "old-benchmark"}}),
        FakeResponse(payload={"inputs": [{"metadata": {"compile_run_id": "old-compile"}}]}),
    ])
    client = RegistryClient("https://registry.example", session=session)

    assert client.whole_model_result("performance", FINGERPRINT, ["new-compile"]) is None
    assert len(session.calls) == 2


def test_generation_report_renders_llima_and_each_workload(monkeypatch):
    # The real LLiMa schema uses a measurement object for each workload metric.
    report = {
        "schema": "sima.model-report", "schema_version": 1, "stage": "performance",
        "runtime": {"llima": "0.6.1+develop.510f52757c3b", "build": {}},
        "generation": {"workloads": [
            {"id": "text_n128", "kind": "text", "metrics": {
                "ttft_ms": {"value": 43.34, "unit": "ms"},
                "decode_tps": {"value": 74.27, "unit": "tokens/s"},
            }},
            {"id": "image_text", "kind": "image", "metrics": {
                "ttft_ms": {"value": 258.43, "unit": "ms"},
            }},
        ]},
    }
    card = model_card(_detail(_test_result("performance", report)))
    assert card["benchmark"]["status"] == "passed"
    assert card["benchmark"]["generation_workloads"][0]["measurements"]["decode_tps"] == 74.27
    output = StringIO()
    monkeypatch.setattr(rendering, "_console", lambda: Console(file=output, width=110))
    render_model_card(card)
    rendered = output.getvalue()
    for field in ("LLiMa version", "0.6.1+develop.510f52757c3b", "text_n128", "image_text",
                  "Time to first token (ms)", "Decode (tokens/s)"):
        assert field in rendered


def test_unfiltered_json_list_batches_summaries_and_preserves_output():
    models = []
    summaries = {}
    for i in range(81):
        run_id = f"00000000-0000-4000-8000-{i:012d}"
        model_id = f"model_{i:03d}"
        run = _run(run_id, model_id=model_id)
        run.update(run_type="model_package", git_ref="refs/heads/inherited", failure_classification=None)
        run["metadata"].update(package_id="default", component_run_ids={"model": f"compile-{i}"})
        models.append({
            "id": model_id, "license": {"spdx": "Apache-2.0"},
            "packages": [{"run_id": run_id, "package_id": "default", "build_profile_id": "int8"}],
            "builds": [{"run_id": f"compile-{i}", "build_profile_id": "int8"}],
            "benchmark_fingerprints": {"int8": {"performance": FINGERPRINT}},
        })
        summaries[run_id] = _package_summary(run)
    catalog = {"catalog": {"document": {"models": models}}}

    class Session:
        def __init__(self, batch_supported):
            self.batch_supported = batch_supported
            self.batches = []
            self.single_lookups = []

        def get(self, url, params, **kwargs):
            if url.endswith("/catalogs/current"):
                return FakeResponse(payload=catalog)
            if url.endswith("/repositories/sima-neat/models/runs"):
                batch = params["summary_ids"].split(",")
                self.batches.append(batch)
                payload = (
                    {"summaries": [summaries[run_id] for run_id in reversed(batch)]}
                    if self.batch_supported else {"runs": []}
                )
                return FakeResponse(payload=payload)
            run_id = url.rsplit("/", 1)[-1]
            self.single_lookups.append(run_id)
            return FakeResponse(payload=summaries[run_id])

    def list_json(session):
        client = RegistryClient("https://registry.example", session=session)
        with patch("sima_cli.models.commands.RegistryClient", return_value=client):
            result = CliRunner().invoke(models_group, ["list", "--json"])
        assert result.exit_code == 0, result.output
        return result.stdout

    batch = Session(batch_supported=True)
    legacy = Session(batch_supported=False)
    assert list_json(batch) == list_json(legacy)
    assert [len(ids) for ids in batch.batches] == [40, 40, 1]
    assert batch.single_lookups == []
    assert len(legacy.batches) == 1
    assert sorted(legacy.single_lookups) == sorted(summaries)


@pytest.mark.parametrize("size", [1024, PARALLEL_MIN_SIZE], ids=["sequential", "parallel"])
@pytest.mark.parametrize("status", [404, 503])
def test_artifact_http_failures_keep_http_error_code(tmp_path, size, status):
    signed_url = "https://download.example/model?signature=private"
    response = requests.Response()
    response.status_code = status
    response.url = signed_url
    response.reason = "Unavailable"
    response._content = b""
    response._content_consumed = True
    with requests.Session() as session:
        client = RegistryClient(PRODUCTION_BASE_URL, session=session)
        with patch.object(requests.Session, "get", return_value=response) as get, \
                pytest.raises(ModelRegistryError) as caught:
            client.download(
                "run", {"name": "package", "size_bytes": size, "sha256": "a" * 64},
                tmp_path / "model.tar.gz", initial_download={"download_url": signed_url},
            )

    assert ("Range" in get.call_args.kwargs.get("headers", {})) == (size >= PARALLEL_MIN_SIZE)
    assert caught.value.code == "http_error"
    assert f"HTTP {status}" in str(caught.value)
    assert signed_url not in str(caught.value)
    assert not (tmp_path / "model.tar.gz").exists()


CATALOG_URL = f"{PRODUCTION_BASE_URL}/v1/repositories/sima-neat/models/catalogs/current"
SELECTION = {
    "id": "11111111-2222-4333-8444-555555555555", "platform_version": "3.0.0",
    "neat_core_version": "1.2.0", "neat_core_revision": "a" * 40,
}


def _version_catalog(models=()):
    return {"catalog": {"document": {"models": list(models)}}, "selection": SELECTION}


def _packaged_model(model_id, run_id, **fields):
    return {
        "id": model_id, "license": {"spdx": "Apache-2.0"},
        "packages": [{"run_id": run_id, "package_id": "default", "build_profile_id": "int8"}],
        **fields,
    }


def _invoke_models(session, args):
    client = RegistryClient(PRODUCTION_BASE_URL, session=session)
    with patch("sima_cli.models.commands.RegistryClient", return_value=client):
        return CliRunner().invoke(models_group, args)


@pytest.mark.parametrize("args", [
    ["list", "--json"],
    ["download", "--id", "missing", "--variant", "int8", "--json"],
])
def test_commands_without_version_options_read_only_the_main_branch(args):
    session = FakeSession([FakeResponse(payload={"catalog": {"document": {"models": []}}})])

    result = _invoke_models(session, args)

    assert [(url, kwargs["params"]) for url, kwargs in session.calls] == [
        (CATALOG_URL, {"git_ref": "refs/heads/main"}),
    ]
    if args[0] == "list":
        assert json.loads(result.stdout) == {"branch": "main", "query": None, "models": []}


@pytest.mark.parametrize(("options", "params"), [
    (["--platform-version", "3.0.0"], {"platform_version": "3.0.0"}),
    (["--platform-version", "3.0.0", "--core-version", "1.2.0"],
     {"platform_version": "3.0.0", "neat_core_version": "1.2.0"}),
])
def test_list_json_reads_a_published_version_and_names_it(options, params):
    session = FakeSession([FakeResponse(payload=_version_catalog())])

    result = _invoke_models(session, ["list", "--json", *options])

    assert result.exit_code == 0, result.output
    assert [(url, kwargs["params"]) for url, kwargs in session.calls] == [(CATALOG_URL, params)]
    assert json.loads(result.stdout) == {
        "platform_version": "3.0.0", "neat_core_version": "1.2.0", "selection_id": SELECTION["id"],
        "query": None, "models": [],
    }


@pytest.mark.parametrize(("args", "expected", "extra_responses"), [
    (["list", "--platform-version", "3.0.0"], "platform version '3.0.0'", []),
    (
        ["list", "--platform-version", "3.0.0", "--core-version", "0.6.2", "--compiler-version", "3.0.1.0"],
        "platform version '3.0.0', Neat Core version '0.6.2', compiler version '3.0.1.0'",
        [FakeResponse(payload={"has_more": False, "models": []})],
    ),
    (
        ["list", "--compiler-version", "9.9.9.9"],
        "branch 'main', compiler version '9.9.9.9'",
        [FakeResponse(payload={"has_more": False, "models": []})],
    ),
])
def test_list_reports_an_empty_published_version(args, expected, extra_responses):
    result = _invoke_models(
        FakeSession([FakeResponse(payload=_version_catalog()), *extra_responses]), args,
    )

    assert result.exit_code == 0, result.output
    assert f"No completed model builds match {expected} and the requested query." in result.output


def test_download_reads_a_published_version():
    session = FakeSession([FakeResponse(payload=_version_catalog())])
    args = ["download", "--platform-version", "3.0.0", "--core-version", "1.2.0",
            "--id", "missing", "--variant", "int8", "--json"]

    result = _invoke_models(session, args)

    assert json.loads(result.stdout)["error"]["code"] == "build_not_found"
    assert [(url, kwargs["params"]) for url, kwargs in session.calls] == [
        (CATALOG_URL, {"platform_version": "3.0.0", "neat_core_version": "1.2.0"}),
    ]


def test_download_downloads_a_model_from_a_published_version(tmp_path):
    content = b"published-model-bytes"
    sha256 = hashlib.sha256(content).hexdigest()
    run = {
        "id": "run-pub-1",
        "status": "completed",
        "run_type": "model_package",
        "metadata": {
            "model_id": "densenet_121",
            "build_profile_id": "int8",
            "package_id": "default",
        },
    }
    artifact = {
        "name": "package",
        "artifact_type": "model-package",
        "size_bytes": len(content),
        "sha256": sha256,
    }
    session = FakeSession([
        FakeResponse(payload=_version_catalog([_packaged_model("densenet_121", "run-pub-1")])),
        FakeResponse(payload={"run": run, "artifacts": [artifact]}),
        FakeResponse(payload={"artifact": {
            "download_url": "https://download.example/densenet_121_int8_default.zip",
            "s3_key": "models/published/densenet_121_int8_default.zip",
        }}),
        FakeResponse(content=content),
    ])
    args = [
        "download", "--platform-version", "3.0.0", "--core-version", "1.2.0",
        "--id", "densenet_121", "--variant", "int8", "--output", str(tmp_path), "--json",
    ]

    result = _invoke_models(session, args)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    expected_path = tmp_path / "densenet_121" / "int8" / "densenet_121_int8_default.zip"
    assert payload["run_id"] == "run-pub-1"
    assert payload["model_id"] == "densenet_121"
    assert payload["variant_id"] == "int8"
    assert payload["path"] == str(expected_path)
    assert payload["sha256"] == sha256
    assert expected_path.read_bytes() == content
    assert session.calls[0] == (
        CATALOG_URL,
        {"params": {"platform_version": "3.0.0", "neat_core_version": "1.2.0"}, "timeout": (5.0, 60.0)},
    )


@pytest.mark.parametrize(("args", "message"), [
    (["list", "--core-version", "1.2.0"], "--core-version requires --platform-version."),
    (["list", "--platform-version", "3.0.0", "--branch", "main"],
     "--platform-version cannot be used with --branch or --select-branch."),
    (["list", "--platform-version", "3.0.0", "--select-branch"],
     "--platform-version cannot be used with --branch or --select-branch."),
    (["download", "--id", "m", "--variant", "int8", "--core-version", "1.2.0"],
     "--core-version requires --platform-version."),
    (["download", "--id", "m", "--variant", "int8", "--platform-version", "3.0.0", "--branch", "main"],
     "--platform-version cannot be used with --branch or --select-branch."),
])
def test_version_options_reject_conflicting_sources_before_any_request(args, message):
    session = FakeSession([])

    result = _invoke_models(session, args)

    assert result.exit_code == 2
    assert message in result.output
    assert session.calls == []


@pytest.mark.parametrize(("options", "expected_prefix", "expects_core_hint"), [
    (["--platform-version", "9.9.9"], "No default published model catalog for platform version '9.9.9'", True),
    (["--platform-version", "9.9.9", "--core-version", "1.2.0"],
     "No published model catalog for platform version '9.9.9', Neat Core version '1.2.0'", False),
])
@pytest.mark.parametrize("json_output", [True, False])
def test_unpublished_version_is_reported_as_version_not_found(
    options, expected_prefix, expects_core_hint, json_output,
):
    session = FakeSession([FakeResponse(
        status_code=404, payload={"error": {"code": "catalog_selection_not_found", "message": "Unavailable"}},
    )])

    result = _invoke_models(session, ["list", *options] + (["--json"] if json_output else []))

    assert result.exit_code == 1
    assert len(session.calls) == 1
    if json_output:
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "version_not_found"
        message = error["message"]
    else:
        message = result.output
    assert f"{expected_prefix} at {PRODUCTION_BASE_URL}" in message
    assert "sima-cli models versions" in message
    assert ("--core-version" in message) is expects_core_hint


def test_ambiguous_version_is_reported_as_ambiguous_version():
    session = FakeSession([FakeResponse(
        status_code=409,
        payload={"error": {"code": "catalog_selection_ambiguous", "message": "Specify neat_core_revision"}},
    )])
    args = ["download", "--platform-version", "3.0.0", "--core-version", "1.2.0",
            "--id", "m", "--variant", "int8", "--json"]

    result = _invoke_models(session, args)

    assert result.exit_code == 1
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "ambiguous_version"
    assert "platform version '3.0.0', Neat Core version '1.2.0'" in error["message"]


def test_version_read_without_a_selection_is_rejected():
    session = FakeSession([FakeResponse(payload={"catalog": {"document": {"models": []}}})])
    client = RegistryClient(PRODUCTION_BASE_URL, session=session)

    with pytest.raises(ModelRegistryError, match="did not identify the published version"):
        client.catalog_models(None, platform_version="3.0.0")


def test_resolve_after_a_version_read_stays_in_that_version():
    session = FakeSession([
        FakeResponse(payload=_version_catalog()),
        FakeResponse(status_code=404, payload={"error": {"code": "fingerprint_not_found"}}),
        FakeResponse(payload={"catalog": {"document": {"models": []}}}),
        FakeResponse(status_code=404, payload={"error": {"code": "fingerprint_not_found"}}),
    ])
    client = RegistryClient(PRODUCTION_BASE_URL, session=session)

    client.catalog_models(None, platform_version="3.0.0")
    assert client.whole_model_result("performance", FINGERPRINT) is None
    client.catalog_models("main")
    assert client.whole_model_result("performance", FINGERPRINT) is None

    assert session.calls[1][1]["params"] == {
        "run_type": "model_performance", "fingerprint": FINGERPRINT, "selection_id": SELECTION["id"],
    }
    assert session.calls[3][1]["params"] == {"run_type": "model_performance", "fingerprint": FINGERPRINT}


@pytest.mark.parametrize(("version", "source"), [
    (None, {"git_ref": "refs/heads/develop"}),
    ("3.0.0", {"selection_id": SELECTION["id"]}),
])
def test_compiler_version_keeps_only_variants_built_with_it(version, source):
    catalog = _version_catalog([
        _packaged_model("built_here", "run-a"),
        _packaged_model("built_elsewhere", "run-b"),
        _packaged_model("other_profile", "run-c"),
    ])
    session = FakeSession([
        FakeResponse(payload=catalog),
        FakeResponse(payload={"has_more": True, "next_cursor": "page-2", "models": [
            {"model_id": "built_here", "builds": [{"build_profile_id": "int8", "toolchain_version": "3.0.0.2"}]},
        ]}),
        FakeResponse(payload={"has_more": False, "models": [
            {"model_id": "other_profile", "builds": [
                {"build_profile_id": "int8", "toolchain_version": "3.0.0.1"},
                {"build_profile_id": "bf16", "toolchain_version": "3.0.0.2"},
            ]},
        ]}),
    ])
    client = RegistryClient(PRODUCTION_BASE_URL, session=session)

    rows = client.catalog_models(
        None if version else "develop", platform_version=version, compiler_version="3.0.0.2", hydrate=False,
    )

    assert [row["metadata"]["model_id"] for row in rows] == ["built_here"]
    filtered = {**source, "toolchain_version": "3.0.0.2", "limit": 200}
    assert [(url, kwargs["params"]) for url, kwargs in session.calls[1:]] == [
        (f"{PRODUCTION_BASE_URL}/v1/repositories/sima-neat/models/models", filtered),
        (f"{PRODUCTION_BASE_URL}/v1/repositories/sima-neat/models/models", {**filtered, "cursor": "page-2"}),
    ]


@pytest.mark.parametrize(("selection", "shown"), [
    ({"requirements": {"compiler_version": "3.0.0.2"}}, True),
    ({"requirements": {"compiler_version": "3.0.0.1"}}, False),
    ({}, True),
])
def test_compiler_version_reads_a_selected_deployment_from_its_requirements(selection, shown):
    deployment = {"int8": {**selection, "artifacts": [
        {"package_id": "default", "run_id": "selected", "artifact_name": "package"},
    ]}}
    session = FakeSession([
        FakeResponse(payload={"catalog": {"document": {"models": [
            {"id": "detector", "approved_deployments": deployment},
        ]}}}),
        FakeResponse(payload={"has_more": False, "models": [{
            "model_id": "detector", "approved_deployments": deployment,
            "build_requirements": {"int8": {"compiler_version": "3.0.0.2"}},
            # A branch build of a profile is not what its selected deployment ships.
            "builds": [{"build_profile_id": "int8", "toolchain_version": "3.0.0.2"}],
        }]}),
    ])
    client = RegistryClient(PRODUCTION_BASE_URL, session=session)

    rows = client.catalog_models("main", compiler_version="3.0.0.2", hydrate=False)

    assert [row["id"] for row in rows] == (["selected"] if shown else [])


def test_list_json_names_the_requested_compiler_version():
    session = FakeSession([
        FakeResponse(payload={"catalog": {"document": {"models": [_packaged_model("detector", "run-a")]}}}),
        FakeResponse(payload={"has_more": False, "models": []}),
    ])

    result = _invoke_models(session, ["list", "--compiler-version", "3.0.0.2", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "branch": "main", "compiler_version": "3.0.0.2", "query": None, "models": [],
    }


VERSIONS_URL = f"{PRODUCTION_BASE_URL}/v1/repositories/sima-neat/models/models/filters"


def _published_version(platform, core, compilers, is_default=False, retired=False):
    return {
        "selection_id": f"selection-{platform}-{core}", "catalog_id": f"catalog-{platform}-{core}",
        "platform_version": platform, "neat_core_version": core, "neat_core_revision": "a" * 40,
        "retired": retired, "is_default": is_default, "toolchain_versions": compilers,
    }


def _filters(*selections):
    return {
        "scope": "published", "platform_versions": [], "neat_core_versions": [], "toolchain_versions": [],
        "selections": list(selections),
    }


def test_versions_prints_a_table_of_published_versions():
    session = FakeSession([FakeResponse(payload=_filters(
        _published_version("3.0.0", "0.10.0", ["3.0.0.2"]),
        _published_version("3.0.0", "0.6.2", ["3.0.0.1", "3.0.0.2"], is_default=True),
        _published_version("2.1.3", "0.5.0", ["2.1.3.0"], retired=True),
    ))])

    result = _invoke_models(session, ["versions"])

    assert result.exit_code == 0, result.output
    assert session.calls[0][0] == VERSIONS_URL
    lines = result.output.splitlines()
    assert lines[0].split() == ["Platform", "Neat", "Core", "Compilers", "Default"]
    assert [line.split() for line in lines[2:]] == [
        ["3.0.0", "0.6.2", "3.0.0.1,", "3.0.0.2", "yes"],
        ["3.0.0", "0.10.0", "3.0.0.2"],
    ]


def test_versions_json_returns_the_published_versions():
    version = _published_version("3.0.0", "1.2.0", ["3.0.0.2"], is_default=True)

    result = _invoke_models(FakeSession([FakeResponse(payload=_filters(version))]), ["versions", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"versions": [version]}


def test_versions_reports_that_none_is_published():
    result = _invoke_models(FakeSession([FakeResponse(payload=_filters())]), ["versions"])

    assert result.exit_code == 0, result.output
    assert result.output == "No model catalog version is published yet.\n"


def test_versions_uses_the_staging_registry_on_request():
    session = FakeSession([FakeResponse(payload=_filters())])
    with patch("sima_cli.models.commands.RegistryClient", return_value=RegistryClient(
        STAGING_BASE_URL, session=session,
    )) as constructor:
        result = CliRunner().invoke(models_group, ["versions", "--stg", "--json"])

    assert result.exit_code == 0, result.output
    constructor.assert_called_once_with(STAGING_BASE_URL)
    assert json.loads(result.stdout) == {"versions": []}


@pytest.mark.parametrize("json_output", [True, False])
def test_versions_reports_a_registry_without_the_route(json_output):
    session = FakeSession([FakeResponse(status_code=404, payload={"error": {"message": "Not found"}})])

    result = _invoke_models(session, ["versions"] + (["--json"] if json_output else []))

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    expected = f"The Model Registry at {PRODUCTION_BASE_URL} does not list published versions (HTTP 404)."
    if json_output:
        assert json.loads(result.stdout) == {"error": {"code": "http_error", "message": expected}}
    else:
        assert f"Error: {expected}" in result.output
