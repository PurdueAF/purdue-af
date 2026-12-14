"""Tests for scope_audit.py: labels promql_scope does not cover are checked for
values that name a person's object or another namespace."""

import re
from urllib.parse import parse_qs

import httpx
import pytest
import respx
import scope_audit
from agentic_helpers import counter
from httpx import AsyncClient, Response


def test_covered_labels_are_skipped_and_the_rest_checked():
    assert {"pod", "username", "namespace", "__name__"} <= scope_audit.COVERED
    [person] = scope_audit.checks("csi_volume")
    assert (
        'csi_volume=~"(?:.*[^A-Za-z0-9.])?(?:' in person
        and "ray\\\\-train\\\\-gateway" in person
    )
    assert len(scope_audit.checks("target_namespace")) == 2


def test_a_label_name_outside_the_legacy_charset_is_quoted():
    [check] = scope_audit.checks("k8s.pod.name")
    assert check.startswith('{__name__=~".+","k8s.pod.name"=~')


def test_names_a_person_matches_their_objects_where_a_name_starts():
    regex = re.compile(scope_audit.NAMES_A_PERSON)
    assert regex.fullmatch("k8s_notebook_purdue-af-12_cms_x_0")
    assert regex.fullmatch("ray-job-1dc49bb9e8d9fecb-logs")
    assert regex.fullmatch("tls://dask-scheduler-3f2a.cms:8786")
    assert not regex.fullmatch("hub-6f7c")
    assert not regex.fullmatch("frontend.volume-results-cache.embedded-cache")


@respx.mock
async def test_audit_counts_series_per_uncovered_label(monkeypatch):
    async def scope(query, owned):
        assert owned.username == ""
        return query

    monkeypatch.setattr(scope_audit, "scope", scope)

    def labels(request):
        return Response(200, json={"data": ["__name__", "pod", "csi_volume", "le"]})

    def query(request):
        asked = parse_qs(request.content.decode())["query"][0]
        count = "4" if "csi_volume" in asked else "0"
        return Response(
            200, json={"data": {"result": [{"metric": {}, "value": [0, count]}]}}
        )

    for url in scope_audit.SOURCES.values():
        respx.post(f"{url}/api/v1/labels").mock(side_effect=labels)
        respx.post(f"{url}/api/v1/query").mock(side_effect=query)
    async with AsyncClient() as client:
        found = await scope_audit.audit(client)
    assert found == {("af", "csi_volume"): 4, ("cluster", "csi_volume"): 4}


def test_publish_replaces_the_last_audits_counts():
    scope_audit.publish({("af", "old_label"): 2})
    scope_audit.publish({("cluster", "csi_volume"): 4})
    name = "purdue_af_mcp_promql_unscoped_series"
    assert counter(name, source="cluster", label="csi_volume") == 4
    assert counter(name, source="af", label="old_label") == 0
    assert counter("purdue_af_mcp_promql_audit_timestamp_seconds") > 0


@respx.mock
async def test_a_dropped_connection_is_retried(monkeypatch):
    monkeypatch.setattr(scope_audit, "BACKOFF_S", 0)
    url = scope_audit.SOURCES["cluster"]
    route = respx.post(f"{url}/api/v1/query").mock(
        side_effect=[
            httpx.RemoteProtocolError("Server disconnected"),
            Response(503),
            Response(200, json={"data": {"result": []}}),
        ]
    )
    async with AsyncClient() as client:
        data = await scope_audit._post(client, url, "/api/v1/query", query="up")
    assert data == {"result": []}
    assert route.call_count == 3


@respx.mock
async def test_a_query_that_keeps_failing_still_fails_the_run(monkeypatch):
    monkeypatch.setattr(scope_audit, "BACKOFF_S", 0)
    url = scope_audit.SOURCES["cluster"]
    route = respx.post(f"{url}/api/v1/query").mock(
        side_effect=httpx.RemoteProtocolError("Server disconnected")
    )
    async with AsyncClient() as client:
        with pytest.raises(httpx.RemoteProtocolError):
            await scope_audit._post(client, url, "/api/v1/query", query="up")
    assert route.call_count == scope_audit.ATTEMPTS
