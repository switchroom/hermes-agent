"""Fork-only: the merge queue builds the Agent image and the push promotes that exact build."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.ci import fork_image_prebuild as prebuild

REPO = "switchroom/hermes-agent"
SHA = "a" * 40
CI_RUN = 100
IMAGE_RUN = 200
WORKFLOW = ROOT / ".github/workflows/fork-agent-image.yml"
DIGEST = "sha256:" + "d" * 64
IMAGE_ID = "sha256:" + "e" * 64


def _run(run_id: int, **over: Any) -> dict[str, Any]:
    run = {
        "id": run_id,
        "run_attempt": 1,
        "event": "merge_group",
        "head_sha": SHA,
        "head_branch": f"gh-readonly-queue/main/pr-9-{'b' * 40}",
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-12-21T01:00:00Z",
        "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
        "repository": {"full_name": REPO},
        "head_repository": {"full_name": REPO},
    }
    run.update(over)
    return run


def _ci_run(**over: Any) -> dict[str, Any]:
    return _run(CI_RUN, **{"path": ".github/workflows/fork-ci.yml", **over})


def _image_run(**over: Any) -> dict[str, Any]:
    return _run(IMAGE_RUN, **{"path": ".github/workflows/fork-agent-image.yml", **over})


def _job(name: str, run_id: int, conclusion: str = "success", **over: Any) -> dict[str, Any]:
    job = {"name": name, "status": "completed", "conclusion": conclusion,
           "run_id": run_id, "run_attempt": 1, "head_sha": SHA}
    job.update(over)
    return job


def _ci_jobs() -> list[dict[str, Any]]:
    return [_job(name, CI_RUN) for name in (
        "Detect affected areas", "Python tests / Run tests (1, 16)", "Python lints / Python lints",
        "JS & TS checks / JS & TS checks (checks)", "Image required checks pass", "All required checks pass",
    )]


class Fake:
    """GitHub API answers for one commit's queue runs; tests mutate the attributes."""

    def __init__(self) -> None:
        self.ci_runs = [_ci_run()]
        self.image_runs = [_image_run()]
        self.ci_jobs = _ci_jobs()
        self.image_jobs = [_job("Detect image inputs", IMAGE_RUN), _job(prebuild.QUEUE_BUILD_JOB, IMAGE_RUN)]
        self.artifacts = [{"name": f"agent-image-prebuild-{SHA}", "expired": False}]
        self.calls: list[str] = []

    def __call__(self, path: str) -> Any:
        self.calls.append(path)
        if "/workflows/fork-ci.yml/runs" in path:
            assert "event=merge_group" in path and f"head_sha={SHA}" in path
            return {"workflow_runs": self.ci_runs}
        if "/workflows/fork-agent-image.yml/runs" in path:
            assert "event=merge_group" in path and f"head_sha={SHA}" in path
            return {"workflow_runs": self.image_runs}
        if f"/runs/{CI_RUN}/attempts/1/jobs" in path:
            return {"jobs": self.ci_jobs if "page=1" in path else []}
        if f"/runs/{IMAGE_RUN}/attempts/1/jobs" in path:
            return {"jobs": self.image_jobs if "page=1" in path else []}
        if f"/runs/{IMAGE_RUN}/artifacts" in path:
            return {"artifacts": self.artifacts}
        if "/git/commits/" in path:
            raise RuntimeError("no other run proves this tree")
        raise AssertionError(path)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _find(api: Fake, clock: Clock | None = None, timeout: float = 600) -> dict[str, str] | None:
    clock = clock or Clock()
    return prebuild.find_prebuilt(REPO, SHA, api, timeout_seconds=timeout, interval_seconds=15,
                                  clock=clock, sleep=clock.sleep, log=lambda _m: None)


def _wait(api: Any, clock: Clock | None = None, timeout: float = 600) -> bool:
    clock = clock or Clock()
    return prebuild.wait_for_queue_ci(REPO, SHA, api, timeout_seconds=timeout, interval_seconds=15,
                                      clock=clock, sleep=clock.sleep, log=lambda _m: None)


# ───────────────────────── push side: find the queue build ─────────────────────────

def test_a_green_queue_build_with_its_artifact_and_ci_proof_is_promoted() -> None:
    assert _find(Fake()) == {"run-id": str(IMAGE_RUN), "run-url": f"https://github.com/{REPO}/actions/runs/{IMAGE_RUN}"}


@pytest.mark.parametrize("change", [
    {"conclusion": "failure"},
    {"conclusion": "cancelled"},
    {"event": "push"},
    {"head_sha": "c" * 40},
    {"head_branch": "feature/x"},
    {"path": ".github/workflows/fork-ci.yml"},
    {"head_repository": {"full_name": "fork/hermes-agent"}},
    {"run_attempt": 0},
])
def test_anything_but_a_green_queue_image_run_of_this_commit_builds_on_the_push(change: dict[str, Any]) -> None:
    api = Fake()
    api.image_runs = [_image_run(**change)]
    assert _find(api) is None


def test_no_queue_image_run_builds_on_the_push_at_once() -> None:
    api, clock = Fake(), Clock()
    api.image_runs = []
    assert _find(api, clock) is None
    assert clock.sleeps == []


def test_the_newest_queue_image_run_decides() -> None:
    api = Fake()
    api.image_runs = [_image_run(), _image_run(id=IMAGE_RUN + 1, conclusion="failure", created_at="2026-12-21T02:00:00Z")]
    assert _find(api) is None


@pytest.mark.parametrize("jobs", [
    [],
    [_job(prebuild.QUEUE_BUILD_JOB, IMAGE_RUN, "skipped")],
    [_job(prebuild.QUEUE_BUILD_JOB, IMAGE_RUN), _job(prebuild.QUEUE_BUILD_JOB, IMAGE_RUN)],
    [_job(prebuild.QUEUE_BUILD_JOB, IMAGE_RUN, run_attempt=2)],
    [_job(prebuild.QUEUE_BUILD_JOB, IMAGE_RUN, head_sha="c" * 40)],
])
def test_the_queue_build_job_itself_must_have_run_green_in_that_attempt(jobs: list[dict[str, Any]]) -> None:
    # A docs-only entry concludes success with the build skipped: nothing to promote.
    api = Fake()
    api.image_jobs = jobs
    assert _find(api) is None


@pytest.mark.parametrize("artifacts", [[], [{"name": f"agent-image-prebuild-{SHA}", "expired": True}],
                                       [{"name": f"agent-image-prebuild-{'c' * 40}", "expired": False}]])
def test_the_prebuild_artifact_for_this_exact_commit_must_exist(artifacts: list[dict[str, Any]]) -> None:
    api = Fake()
    api.artifacts = artifacts
    assert _find(api) is None


def test_no_queue_ci_proof_means_no_promotion() -> None:
    api = Fake()
    api.ci_jobs = [j for j in _ci_jobs() if j["name"] != "Image required checks pass"]
    assert _find(api) is None


def test_a_queue_build_still_pushing_is_waited_for() -> None:
    api, clock = Fake(), Clock()
    running = _image_run(status="in_progress", conclusion=None)
    answers = iter([[running], [running], [_image_run()]])

    def api_with_progress(path: str) -> Any:
        if "/workflows/fork-agent-image.yml/runs" in path:
            return {"workflow_runs": next(answers)}
        return api(path)

    assert prebuild.find_prebuilt(REPO, SHA, api_with_progress, timeout_seconds=600, interval_seconds=15,
                                  clock=clock, sleep=clock.sleep, log=lambda _m: None) is not None
    assert clock.sleeps == [15, 15]


def test_a_queue_build_still_running_at_the_timeout_builds_on_the_push() -> None:
    api, clock = Fake(), Clock()
    api.image_runs = [_image_run(status="in_progress", conclusion=None)]
    assert _find(api, clock, timeout=60) is None
    assert sum(clock.sleeps) == 60


def test_a_lookup_error_builds_on_the_push() -> None:
    def broken(_path: str) -> Any:
        raise RuntimeError("HTTP 502")

    assert prebuild.find_prebuilt(REPO, SHA, broken, timeout_seconds=60, interval_seconds=15,
                                  log=lambda _m: None) is None


# ───────────────────────── queue side: wait for the CI proof ─────────────────────────

def test_the_queue_build_waits_for_its_commits_ci_proof() -> None:
    api, clock = Fake(), Clock()
    running = _ci_run(status="in_progress", conclusion=None)
    answers = iter([[], [running], [_ci_run()], [_ci_run()]])

    def api_with_progress(path: str) -> Any:
        if "/workflows/fork-ci.yml/runs" in path:
            return {"workflow_runs": next(answers)}
        return api(path)

    assert _wait(api_with_progress, clock) is True
    assert clock.sleeps == [15, 15]


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_a_failed_cancelled_or_ejected_entry_pushes_nothing(conclusion: str) -> None:
    api, clock = Fake(), Clock()
    api.ci_runs = [_ci_run(conclusion=conclusion)]
    assert _wait(api, clock) is False
    assert clock.sleeps == []


def test_a_green_run_with_a_failed_lane_is_no_proof() -> None:
    api = Fake()
    api.ci_jobs = _ci_jobs() + [_job("Catalog tests / Catalog tests", CI_RUN, "failure")]
    assert _wait(api) is False


def test_a_rerun_of_the_queue_ci_is_judged_by_its_newest_run() -> None:
    api = Fake()
    api.ci_runs = [_ci_run(), _ci_run(id=CI_RUN + 1, conclusion="cancelled", created_at="2026-12-21T03:00:00Z")]
    assert _wait(api) is False


def test_unfinished_ci_at_the_timeout_pushes_nothing() -> None:
    api, clock = Fake(), Clock()
    api.ci_runs = [_ci_run(status="in_progress", conclusion=None)]
    assert _wait(api, clock, timeout=90) is False
    assert sum(clock.sleeps) == 90


def test_api_errors_while_waiting_are_retried_until_the_deadline() -> None:
    clock = Clock()

    def broken(_path: str) -> Any:
        raise RuntimeError("HTTP 502")

    assert _wait(broken, clock, timeout=45) is False
    assert sum(clock.sleeps) == 45


@pytest.mark.parametrize("sha", ["", "main", "a" * 39, "A" * 40])
def test_only_a_full_sha_is_waited_for(sha: str) -> None:
    def boom(_path: str) -> Any:
        raise AssertionError("no lookup for a malformed SHA")

    assert prebuild.wait_for_queue_ci(REPO, sha, boom, timeout_seconds=60, interval_seconds=15,
                                      log=lambda _m: None) is False
    assert prebuild.find_prebuilt(REPO, sha, boom, timeout_seconds=60, interval_seconds=15,
                                  log=lambda _m: None) is None


# ───────────────────────── the prebuild record ─────────────────────────

def _record(tmp_path: Path, **over: str) -> Path:
    path = tmp_path / "prebuild.json"
    values = {"repository": "ghcr.io/switchroom/hermes-agent", "revision": SHA, "digest": DIGEST,
              "image_id": IMAGE_ID, "run_id": str(IMAGE_RUN), "run_attempt": "1",
              "run_url": f"https://github.com/{REPO}/actions/runs/{IMAGE_RUN}"}
    values.update(over)
    prebuild.write_record(path, **values)
    return path


def test_the_record_round_trips_for_the_commit_it_was_built_from(tmp_path: Path) -> None:
    path = _record(tmp_path)
    assert prebuild.check_record(path, repository="ghcr.io/switchroom/hermes-agent", revision=SHA,
                                 run_id=str(IMAGE_RUN)) == {
        "digest": DIGEST, "image-id": IMAGE_ID,
        "build-run-url": f"https://github.com/{REPO}/actions/runs/{IMAGE_RUN}",
    }


@pytest.mark.parametrize("field,value", [("digest", "sha256:abc"), ("image_id", "latest"),
                                         ("revision", "main"), ("repository", "docker.io/x/y")])
def test_a_malformed_record_is_never_written(tmp_path: Path, field: str, value: str) -> None:
    with pytest.raises(ValueError):
        _record(tmp_path, **{field: value})


@pytest.mark.parametrize("check", [
    {"revision": "c" * 40},
    {"run_id": str(IMAGE_RUN + 1)},
    {"repository": "ghcr.io/switchroom/other"},
])
def test_a_record_for_another_commit_run_or_repository_is_refused(tmp_path: Path, check: dict[str, str]) -> None:
    path = _record(tmp_path)
    args = {"repository": "ghcr.io/switchroom/hermes-agent", "revision": SHA, "run_id": str(IMAGE_RUN)}
    args.update(check)
    with pytest.raises(ValueError):
        prebuild.check_record(path, **args)


def test_check_record_refuses_a_tampered_digest(tmp_path: Path) -> None:
    path = _record(tmp_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["digest"] = "sha256:short"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        prebuild.check_record(path, repository="ghcr.io/switchroom/hermes-agent", revision=SHA, run_id=str(IMAGE_RUN))


def test_find_writes_found_false_and_exits_zero_on_any_doubt(tmp_path: Path) -> None:
    output = tmp_path / "out"
    api = Fake()
    api.image_runs = []
    assert prebuild.main(["find"], {"REPO": REPO, "SHA": SHA, "GITHUB_OUTPUT": str(output)}, api) == 0
    assert output.read_text(encoding="utf-8") == "found=false\n"


def test_find_writes_the_run_to_promote(tmp_path: Path) -> None:
    output = tmp_path / "out"
    assert prebuild.main(["find"], {"REPO": REPO, "SHA": SHA, "GITHUB_OUTPUT": str(output)}, Fake()) == 0
    assert output.read_text(encoding="utf-8").splitlines() == [
        "found=true", f"run-id={IMAGE_RUN}", f"run-url=https://github.com/{REPO}/actions/runs/{IMAGE_RUN}",
    ]


# ───────────────────────── the workflow wiring ─────────────────────────

def _jobs() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def test_the_queue_build_job_name_is_the_one_the_lookup_reads() -> None:
    assert _jobs()["queue-build"]["name"] == prebuild.QUEUE_BUILD_JOB


def test_the_queue_build_pushes_only_after_scan_and_queue_ci_proof() -> None:
    job = _jobs()["queue-build"]
    assert "github.event_name == 'merge_group'" in job["if"]
    assert "environment" not in job
    assert job["permissions"] == {"contents": "read", "actions": "read", "packages": "write"}
    steps = job["steps"]
    names = [s.get("name", "") for s in steps]
    scan = next(i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith(
        "switchroom/switchroom/.github/actions/agent-image-evidence@"))
    gate = next(i for i, s in enumerate(steps) if "fork_image_prebuild.py wait-for-queue-ci" in s.get("run", ""))
    login = next(i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("docker/login-action@"))
    push = next(i for i, s in enumerate(steps) if "push-image-with-retry.py" in s.get("run", ""))
    upload = next(i for i, s in enumerate(steps) if s.get("with", {}).get("name") == "agent-image-prebuild-${{ github.sha }}")
    assert scan < gate < login < push < upload, names
    for step in steps:
        assert "if" not in step or step["if"] == "always()", step.get("name")
        assert not str(step.get("uses", "")).startswith("actions/attest-"), step.get("name")
        assert "imagetools create" not in step.get("run", ""), step.get("name")
        assert "agent-image-manifest" not in json.dumps(step), step.get("name")
    build = next(s for s in steps if str(s.get("uses", "")).startswith("docker/build-push-action@"))
    assert "cache-to" not in build["with"]


def test_the_push_promotes_only_a_found_build_and_otherwise_builds() -> None:
    jobs = _jobs()
    assert jobs["prebuilt"]["permissions"] == {"contents": "read", "actions": "read"}
    assert "github.event_name == 'push'" in jobs["prebuilt"]["if"]
    promote, publish = jobs["promote"], jobs["publish"]
    assert promote["if"].startswith("needs.prebuilt.outputs.found == 'true' &&")
    assert "needs.prebuilt.outputs.found != 'true'" in publish["if"]
    assert "!cancelled()" in publish["if"]
    for job in (promote, publish):
        assert job["concurrency"] == {"group": "fork-agent-image-publish", "cancel-in-progress": False}
        assert job["environment"] == "agent-image-publish"


def test_promotion_gates_registry_access_and_hands_off_the_same_manifest() -> None:
    steps = _jobs()["promote"]["steps"]
    names = [s.get("name", "") for s in steps]
    record = next(i for i, s in enumerate(steps) if "check-record" in s.get("run", ""))
    gate = next(i for i, s in enumerate(steps) if "fork_image_prebuild.py verify-proof" in s.get("run", ""))
    login = next(i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("docker/login-action@"))
    promote = next(i for i, s in enumerate(steps) if "imagetools create" in s.get("run", ""))
    attest = [i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("actions/attest-")]
    manifest = next(i for i, s in enumerate(steps) if s.get("with", {}).get("name") == "agent-image-manifest-${{ github.sha }}")
    assert record < gate < login < promote < min(attest) and max(attest) < manifest, names
    assert len(attest) == 2
    assert '"$RELEASE_TOOLS/verify-remote-image-config.py"' in steps[promote]["run"]
    assert 'test "$promoted_digest" = "$DIGEST"' in steps[promote]["run"]
    assert '"$RELEASE_TOOLS/emit-agent-image-manifest.py"' in steps[promote]["run"]
    download = next(s for s in steps if str(s.get("uses", "")).startswith("actions/download-artifact@"))
    assert download["with"]["run-id"] == "${{ needs.prebuilt.outputs.run-id }}"
    assert download["with"]["name"] == f"{prebuild.ARTIFACT_PREFIX}${{{{ github.sha }}}}"
    assert "docker push" not in json.dumps(steps)
    assert "push-image-with-retry.py" not in json.dumps(steps)
    assert "build-push-action" not in json.dumps(steps)
