"""Creating a job and starting its run survive transient API failures, without duplicating work."""

import asyncio
import logging

import httpx
import pytest
import respx

from prefect_northflank.client import NorthflankClient
from prefect_northflank.credentials import Northflank
from prefect_northflank.worker import FlattenedNorthflankJobConfiguration

BASE = "https://api.northflank.test"
RUNS = "/v1/projects/project/jobs/pf-job/runs"
JOBS = "/v1/projects/project/jobs"


def client(**options) -> NorthflankClient:
    return NorthflankClient("token", BASE, backoff_seconds=0, **options)


def start(nf: NorthflankClient) -> str:
    async def go():
        async with nf:
            return await nf.start_job_run("project", "pf-job", {})

    return asyncio.run(go())


def create(nf: NorthflankClient) -> str:
    request = FlattenedNorthflankJobConfiguration(
        credentials=Northflank(api_token="token"),
        project_id="project",
        deployment_external_image_path="prefecthq/prefect:3-latest",
    ).to_nested_config()
    request.name = "pf-job"

    async def go():
        async with nf:
            return await nf.create_job("project", request)

    return asyncio.run(go())


def not_found() -> httpx.Response:
    return httpx.Response(404, json={"error": {"status": 404, "message": "Could not find job 'pf-job'"}})


def test_start_retries_a_404_until_the_new_job_is_visible():
    with respx.mock(base_url=BASE) as api:
        post = api.post(RUNS).mock(side_effect=[not_found(), httpx.Response(201, json={"data": {"id": "run-1"}})])
        listing = api.get(RUNS).mock(return_value=not_found())
        assert start(client()) == "run-1"
    assert post.call_count == 2
    assert listing.call_count == 1


def test_start_adopts_a_run_an_earlier_attempt_started():
    with respx.mock(base_url=BASE) as api:
        post = api.post(RUNS).mock(return_value=httpx.Response(500, json={"error": {"message": "Internal Server Error"}}))
        api.get(RUNS).mock(return_value=httpx.Response(200, json={"data": {"runs": [{"id": "run-9"}]}}))
        assert start(client()) == "run-9"
    assert post.call_count == 1  # never a second run of the same flow run


def test_start_retries_a_network_error():
    with respx.mock(base_url=BASE) as api:
        post = api.post(RUNS).mock(
            side_effect=[httpx.ConnectError("connection reset"), httpx.Response(201, json={"data": {"id": "run-2"}})]
        )
        api.get(RUNS).mock(return_value=httpx.Response(200, json={"data": {"runs": []}}))
        assert start(client()) == "run-2"
    assert post.call_count == 2


def test_start_gives_up_after_the_last_attempt_with_the_api_answer():
    with respx.mock(base_url=BASE) as api:
        post = api.post(RUNS).mock(return_value=httpx.Response(503, json={"error": {"message": "unavailable"}}))
        api.get(RUNS).mock(return_value=httpx.Response(200, json={"data": {"runs": []}}))
        with pytest.raises(httpx.HTTPStatusError, match="HTTP 503"):
            start(client(max_attempts=3))
    assert post.call_count == 3


def test_start_does_not_retry_a_client_error():
    with respx.mock(base_url=BASE, assert_all_called=False) as api:
        post = api.post(RUNS).mock(return_value=httpx.Response(400, json={"error": {"message": "bad request"}}))
        listing = api.get(RUNS)
        with pytest.raises(httpx.HTTPStatusError, match="HTTP 400"):
            start(client())
    assert post.call_count == 1
    assert listing.call_count == 0


def test_create_uses_the_job_an_earlier_attempt_created():
    with respx.mock(base_url=BASE) as api:
        post = api.post(JOBS).mock(
            side_effect=[
                httpx.Response(502, json={"error": {"message": "bad gateway"}}),
                httpx.Response(409, json={"error": {"message": "already exists"}}),
            ]
        )
        api.get(f"{JOBS}/pf-job").mock(return_value=httpx.Response(200, json={"data": {"id": "pf-job"}}))
        assert create(client()) == "pf-job"
    assert post.call_count == 2


def test_create_does_not_retry_a_missing_project():
    with respx.mock(base_url=BASE) as api:
        post = api.post(JOBS).mock(return_value=httpx.Response(404, json={"error": {"message": "Could not find project"}}))
        with pytest.raises(httpx.HTTPStatusError, match="HTTP 404"):
            create(client())
    assert post.call_count == 1


def test_create_refuses_a_name_that_was_taken_before_the_first_attempt():
    with respx.mock(base_url=BASE) as api:
        post = api.post(JOBS).mock(return_value=httpx.Response(409, json={"error": {"message": "already exists"}}))
        with pytest.raises(httpx.HTTPStatusError, match="HTTP 409"):
            create(client())
    assert post.call_count == 1


def test_each_retry_is_logged(caplog):
    with respx.mock(base_url=BASE) as api:
        api.post(RUNS).mock(side_effect=[not_found(), httpx.Response(201, json={"data": {"id": "run-3"}})])
        api.get(RUNS).mock(return_value=not_found())
        with caplog.at_level(logging.WARNING, logger="prefect_northflank.client"):
            start(client())
    assert any(
        "HTTP 404 starting a run of job pf-job; retrying in 0s (attempt 2 of 5)" in r.getMessage()
        for r in caplog.records
    )
