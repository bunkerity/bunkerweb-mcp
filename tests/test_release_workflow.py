"""Structural checks on .github/workflows/release.yml (the workflow itself cannot run here)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
IMAGE_SOURCE = "docker.io/bunkerity/bunkerweb-mcp@${{ needs.image-build.outputs.digest }}"
FINALIZE_IF = (
    "always() && ((github.event_name == 'push' && needs.registry.result == 'success') "
    "|| github.event_name == 'workflow_dispatch')"
)
PINNED = re.compile(r"^[\w./-]+@[0-9a-f]{40}$")


@pytest.fixture(scope="module")
def wf() -> dict[Any, Any]:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


@pytest.fixture(scope="module")
def jobs(wf: dict[Any, Any]) -> dict[str, dict[str, Any]]:
    return dict(wf["jobs"])


def needs(job: dict[str, Any]) -> set[str]:
    value = job.get("needs", [])
    return {value} if isinstance(value, str) else set(value)


def text(job: dict[str, Any]) -> str:
    return json.dumps(job, sort_keys=True)


def steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return list(job["steps"])


def test_triggers_are_a_tag_push_and_a_manual_resume(wf: dict[Any, Any]) -> None:
    on = wf.get("on", wf.get(True))
    assert on["push"]["tags"] == ["v*.*.*"]
    assert "tag" in on["workflow_dispatch"]["inputs"]
    assert on["workflow_dispatch"]["inputs"]["tag"]["required"] is True


def test_expected_jobs_exist(jobs: dict[str, dict[str, Any]]) -> None:
    expected = {
        "plumber",
        "python-dist",
        "verify-version",
        "packages",
        "attest",
        "image-build",
        "draft-release",
        "registry-precheck",
        "image-publish",
        "pypi",
        "pypi-verify",
        "registry",
        "finalize",
    }
    assert set(jobs) == expected


def test_package_jobs_use_the_reusable_workflow(jobs: dict[str, dict[str, Any]]) -> None:
    assert jobs["packages"]["uses"] == "./.github/workflows/packages.yml"
    assert "verify-version" in needs(jobs["packages"])
    assert jobs["packages"]["with"]["version"] == "${{ needs.verify-version.outputs.version }}"
    assert "python-dist" in needs(jobs["verify-version"])
    assert {"packages", "python-dist"} <= needs(jobs["attest"])


def test_the_registry_chain_is_ordered(jobs: dict[str, dict[str, Any]]) -> None:
    assert {"plumber", "packages", "verify-version"} <= needs(jobs["image-build"])
    assert {"plumber", "verify-version", "attest", "image-build"} <= needs(jobs["draft-release"])
    assert {"draft-release", "image-build", "registry-precheck"} <= needs(jobs["image-publish"])
    assert "image-publish" in needs(jobs["pypi"])
    assert "pypi" in needs(jobs["pypi-verify"])
    assert "pypi-verify" in needs(jobs["registry"])
    assert "registry" in needs(jobs["finalize"])


def test_id_token_is_granted_to_four_jobs_only(jobs: dict[str, dict[str, Any]]) -> None:
    granted = {n for n, j in jobs.items() if j["permissions"].get("id-token") == "write"}
    assert granted == {"plumber", "attest", "pypi", "registry"}


def test_every_job_sets_explicit_permissions(jobs: dict[str, dict[str, Any]]) -> None:
    for name, job in jobs.items():
        assert isinstance(job.get("permissions"), dict) and job["permissions"], name


def test_only_the_jobs_that_need_it_can_write(jobs: dict[str, dict[str, Any]]) -> None:
    writers = {
        n: {k for k, v in j["permissions"].items() if v == "write"} - {"id-token"}
        for n, j in jobs.items()
    }
    assert {n: w for n, w in writers.items() if w} == {
        "plumber": {"security-events"},
        "attest": {"attestations"},
        "draft-release": {"contents"},
        "finalize": {"contents"},
    }


def test_pypi_publishes_from_its_environment_and_tolerates_a_rerun(
    jobs: dict[str, dict[str, Any]],
) -> None:
    assert jobs["pypi"]["environment"] == "pypi"
    publish = [s for s in steps(jobs["pypi"]) if "gh-action-pypi-publish" in s.get("uses", "")]
    assert len(publish) == 1
    assert publish[0]["with"]["skip-existing"] is True


def test_the_registry_job_runs_a_checksummed_publisher(jobs: dict[str, dict[str, Any]]) -> None:
    body = text(jobs["registry"])
    assert re.search(r"sha256sum -c", body)
    assert re.search(r"mcp-publisher_linux_amd64\.tar\.gz", body)
    assert re.search(r"v1\.8\.9", body)
    assert re.search(r"[0-9a-f]{64}", body)
    assert "login github-oidc" in body
    assert "mcp-publisher publish" in body or "./mcp-publisher publish" in body


def test_image_publish_retags_the_built_digest_and_never_builds(
    jobs: dict[str, dict[str, Any]],
) -> None:
    body = text(jobs["image-publish"])
    assert "build-push-action" not in body
    assert "imagetools create" in body
    assert IMAGE_SOURCE in body
    assert text(jobs["image-build"]).count("push-by-digest=true") == 1
    assert jobs["image-build"]["outputs"]["digest"]


def test_nothing_but_finalize_runs_on_a_resume(jobs: dict[str, dict[str, Any]]) -> None:
    for name, job in jobs.items():
        if name != "finalize":
            assert job["if"] == "github.event_name == 'push'", name
    assert " ".join(jobs["finalize"]["if"].split()) == FINALIZE_IF


def test_finalize_verifies_before_it_undrafts(jobs: dict[str, dict[str, Any]]) -> None:
    run = [s.get("run", "") for s in steps(jobs["finalize"])]
    verify = next(i for i, r in enumerate(run) if "scripts/verify_release.py" in r)
    undraft = next(i for i, r in enumerate(run) if "draft=false" in r)
    assert verify < undraft
    assert "image-digest.txt" in text(jobs["finalize"])


def test_actions_are_pinned_by_full_commit_sha(jobs: dict[str, dict[str, Any]]) -> None:
    for name, job in jobs.items():
        for step in job.get("steps", []):
            uses = step.get("uses")
            if uses:
                assert PINNED.match(uses), f"{name}: {uses}"


def test_run_steps_do_not_interpolate_untrusted_expressions(
    jobs: dict[str, dict[str, Any]],
) -> None:
    unsafe = re.compile(r"\$\{\{\s*(github\.(ref_name|ref|head_ref)|inputs\.)")
    for name, job in jobs.items():
        for step in job.get("steps", []):
            assert not unsafe.search(step.get("run", "")), f"{name}: {step.get('name')}"


def test_every_runner_job_has_a_timeout(jobs: dict[str, dict[str, Any]]) -> None:
    for name, job in jobs.items():
        if "uses" not in job:
            assert isinstance(job.get("timeout-minutes"), int), name


def test_draft_release_checks_the_inventory_before_the_checksums(
    jobs: dict[str, dict[str, Any]],
) -> None:
    run = [s.get("run", "") for s in steps(jobs["draft-release"])]
    inventory = next(i for i, r in enumerate(run) if "verify_release.py --inventory" in r)
    checksums = next(i for i, r in enumerate(run) if "sha256sum" in r)
    assert inventory < checksums


def test_image_publish_is_serialized(jobs: dict[str, dict[str, Any]]) -> None:
    concurrency = jobs["image-publish"]["concurrency"]
    assert concurrency["group"]
    assert concurrency["cancel-in-progress"] is False


def test_image_publish_sees_every_git_tag(jobs: dict[str, dict[str, Any]]) -> None:
    checkout = [s for s in steps(jobs["image-publish"]) if "actions/checkout" in s.get("uses", "")]
    assert len(checkout) == 1
    assert checkout[0]["with"]["fetch-depth"] == 0
    assert checkout[0]["with"]["persist-credentials"] is False


def test_image_publish_takes_its_tags_from_the_script(jobs: dict[str, dict[str, Any]]) -> None:
    body = text(jobs["image-publish"])
    assert "scripts/image_tags.py" in body
    assert ":latest" not in body
    assert "BASH_REMATCH" not in body


def test_the_registry_precheck_runs_before_anything_is_published(
    jobs: dict[str, dict[str, Any]],
) -> None:
    job = jobs["registry-precheck"]
    assert {"python-dist", "image-build"} <= needs(job)
    assert "registry-precheck" in needs(jobs["image-publish"])
    publishing = {"image-publish", "pypi", "pypi-verify", "registry", "finalize"}
    assert not publishing & needs(job)
    assert job["permissions"] == {"contents": "read"}
    body = text(job)
    assert "secrets." not in body
    assert "docker/login-action" not in body


def test_the_registry_precheck_checks_the_retained_files_and_digest(
    jobs: dict[str, dict[str, Any]],
) -> None:
    job = jobs["registry-precheck"]
    check = next(s for s in steps(job) if "check_registry.py" in s.get("run", ""))
    assert check["env"]["DIGEST"] == "${{ needs.image-build.outputs.digest }}"
    assert "${{" not in check["run"]
    for argument in ("server.json", "--dist dist", "docker.io/bunkerity/bunkerweb-mcp@${DIGEST}"):
        assert argument in check["run"]
    download = [s for s in steps(job) if "download-artifact" in s.get("uses", "")]
    assert [d["with"]["name"] for d in download] == ["python-dist"]
