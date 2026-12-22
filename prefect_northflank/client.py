import asyncio
import logging
from typing import Any, Dict, Optional, Union

import httpx

from .schemas import JobCreationRequest  # type: ignore

# Answers worth another try when creating a job or starting its run: rate limits, timeouts and
# server errors. Starting a run also retries 404: right after a job is created, the API can still
# answer "Could not find job" for a moment.
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


class NorthflankClient:
    """
    Async HTTP client for interacting with the Northflank API.

    Creating a job and starting its run are retried on transient failures (see
    RETRYABLE_STATUS, network errors), with exponential backoff: ``max_attempts`` tries,
    waiting ``backoff_seconds`` and doubling up to ``max_backoff_seconds`` between them.
    Neither retry duplicates work: a job the first attempt created is found by its name,
    and a run an earlier attempt started is adopted instead of starting another.
    """

    def __init__(
        self,
        api_token: str,
        base_url: str = "https://api.northflank.com",
        max_attempts: int = 5,
        backoff_seconds: float = 2.0,
        max_backoff_seconds: float = 30.0,
        logger: Optional[Union[logging.Logger, logging.LoggerAdapter]] = None,
    ):
        self.api_token = api_token
        self.base_url = base_url
        self.max_attempts = max(1, max_attempts)
        self.backoff_seconds = backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self.logger = logger or logging.getLogger(__name__)
        self._client: Optional[httpx.AsyncClient] = None

    @property
    def client(self) -> httpx.AsyncClient:
        """Get or create HTTP client with authentication headers."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers={
                    "Authorization": f"Bearer {self.api_token}",
                    "Content-Type": "application/json",
                },
                timeout=30.0,
            )
        return self._client

    async def close(self):
        """Close the HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    def _handle_error_response(self, response: httpx.Response) -> None:
        """Handle error responses by extracting and including response details."""
        if response.is_success:
            return

        error_details = ""
        try:
            error_body = response.json()
            error_details = f" Response: {error_body}"
        except Exception:
            try:
                error_details = f" Response: {response.text}"
            except Exception:
                pass

        raise httpx.HTTPStatusError(
            f"HTTP {response.status_code} {response.reason_phrase} for url '{response.url}'.{error_details}",
            request=response.request,
            response=response,
        )

    async def create_job(
        self,
        project_id: str,
        job_request: JobCreationRequest,
    ) -> str:
        """
        Create a new job in Northflank using structured job request.

        Args:
            project_id: The Northflank project ID
            job_request: Complete job creation request with all configuration

        Returns:
            str: The job ID
        """
        job_request.validate_deployment()

        job_data = job_request.to_api_dict()
        what = f"creating job {job_request.name}"

        for attempt in range(1, self.max_attempts + 1):
            try:
                response = await self.client.post(
                    f"/v1/projects/{project_id}/jobs", json=job_data
                )
            except httpx.TransportError as error:
                await self._retry_or_raise(attempt, what, error)
                continue
            if response.is_success:
                return response.json()["data"]["id"]
            if response.status_code == 409 and attempt > 1 and job_request.name:
                # An earlier attempt created the job before its answer got lost.
                existing = await self._find_job_id(project_id, job_request.name)
                if existing:
                    self.logger.info(
                        f"Job {existing} was created by an earlier attempt; using it"
                    )
                    return existing
            if response.status_code not in RETRYABLE_STATUS:
                self._handle_error_response(response)
            await self._retry_or_raise(attempt, what, response)
        raise AssertionError("unreachable: the last attempt returns or raises")

    async def start_job_run(
        self,
        project_id: str,
        job_id: str,
        runtime_env_overrides: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Start a job run.

        Returns:
            str: The run ID
        """
        run_data: Dict[str, Any] = {}
        if runtime_env_overrides:
            run_data["runtimeEnvironment"] = runtime_env_overrides
        what = f"starting a run of job {job_id}"

        for attempt in range(1, self.max_attempts + 1):
            if attempt > 1:
                # A failed answer (a 5xx, a timeout) doesn't prove the run didn't start: adopt
                # one an earlier attempt started rather than run the flow twice.
                existing = await self._find_run_id(project_id, job_id)
                if existing:
                    self.logger.info(
                        f"Run {existing} of job {job_id} was started by an earlier attempt; using it"
                    )
                    return existing
            try:
                response = await self.client.post(
                    f"/v1/projects/{project_id}/jobs/{job_id}/runs", json=run_data
                )
            except httpx.TransportError as error:
                await self._retry_or_raise(attempt, what, error)
                continue
            if response.is_success:
                return response.json()["data"]["id"]
            # 404 here is the job not visible yet, right after its creation.
            if response.status_code != 404 and response.status_code not in RETRYABLE_STATUS:
                self._handle_error_response(response)
            await self._retry_or_raise(attempt, what, response)
        raise AssertionError("unreachable: the last attempt returns or raises")

    async def _retry_or_raise(
        self,
        attempt: int,
        what: str,
        failure: Union[httpx.Response, httpx.TransportError],
    ) -> None:
        """After a transient failure: raise it on the last attempt, else wait and log."""
        if attempt >= self.max_attempts:
            if isinstance(failure, httpx.Response):
                self._handle_error_response(failure)
            raise failure
        delay = min(self.backoff_seconds * 2 ** (attempt - 1), self.max_backoff_seconds)
        said = (
            f"HTTP {failure.status_code}"
            if isinstance(failure, httpx.Response)
            else type(failure).__name__
        )
        self.logger.warning(
            f"Northflank answered {said} {what}; retrying in {delay:g}s "
            f"(attempt {attempt + 1} of {self.max_attempts})"
        )
        await asyncio.sleep(delay)

    async def _find_job_id(self, project_id: str, job_name: str) -> Optional[str]:
        """The id of an existing job by its name (Northflank derives the id from it), or None."""
        try:
            response = await self.client.get(f"/v1/projects/{project_id}/jobs/{job_name}")
        except httpx.TransportError:
            return None
        if not response.is_success:
            return None
        return (response.json().get("data") or {}).get("id")

    async def _find_run_id(self, project_id: str, job_id: str) -> Optional[str]:
        """The id of a run the job already has, or None (also when the job isn't visible yet)."""
        try:
            response = await self.client.get(f"/v1/projects/{project_id}/jobs/{job_id}/runs")
        except httpx.TransportError:
            return None
        if not response.is_success:
            return None
        runs = (response.json().get("data") or {}).get("runs") or []
        return runs[0].get("id") if runs else None

    async def get_job_run_status(
        self, project_id: str, job_id: str, run_id: str
    ) -> Dict[str, Any]:
        """Get the status of a job run."""
        response = await self.client.get(
            f"/v1/projects/{project_id}/jobs/{job_id}/runs/{run_id}"
        )
        self._handle_error_response(response)
        return response.json()["data"]

    async def wait_for_completion(
        self,
        project_id: str,
        job_id: str,
        run_id: str,
        poll_interval: int = 10,
        timeout: int = 3600,
    ) -> Dict[str, Any]:
        """
        Wait for a job run to complete.

        Returns:
            Dict containing the final job run status
        """
        elapsed = 0

        while elapsed < timeout:
            status = await self.get_job_run_status(project_id, job_id, run_id)

            if status.get("status") in ["SUCCESS", "FAILED"]:
                return status

            await asyncio.sleep(poll_interval)
            elapsed += poll_interval

        raise TimeoutError(
            f"Job run {run_id} did not complete within {timeout} seconds"
        )

    async def abort_job_run(self, project_id: str, job_id: str, run_id: str) -> None:
        """Cancel a job run."""
        response = await self.client.delete(
            f"/v1/projects/{project_id}/jobs/{job_id}/runs/{run_id}"
        )
        self._handle_error_response(response)

    async def delete_job(self, project_id: str, job_id: str) -> None:
        """Delete a job."""
        response = await self.client.delete(f"/v1/projects/{project_id}/jobs/{job_id}")
        self._handle_error_response(response)
