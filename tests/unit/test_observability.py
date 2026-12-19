# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for metrics endpoints, scrape jobs and LXD log streaming."""

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from cosl import JujuTopology
from cosl.rules import AlertRules

from ceph_mgr import CephMgrPrometheus
from observability import _LXD_METRICS_ADDRESS, ALERT_RULES_DIR, Observability

_CONFIG = {
    "scrape-interval": "30s",
    "ceph-mgr-prometheus-port": 9283,
    "ovn-exporter-listen-port": 9310,
}


# ---------------------------------------------------------------------------
# ensure_loki
# ---------------------------------------------------------------------------


class TestLxdLokiConfig:
    def test_sets_loki_api_url_stripping_push_suffix(self):
        with (
            patch("observability._lxd_has_api_extension", return_value=True),
            patch("observability._lxc_config_set") as mock_set,
        ):
            Observability({}, "microcloud").ensure_loki(
                [{"url": "http://otelcol:3500/loki/api/v1/push"}]
            )
            mock_set.assert_called_once_with("loki.api.url", "http://otelcol:3500")

    def test_skips_when_loki_api_extension_missing(self):
        with (
            patch("observability._lxd_has_api_extension", return_value=False),
            patch("observability._lxc_config_set") as mock_set,
        ):
            Observability({}, "microcloud").ensure_loki(
                [{"url": "http://otelcol:3500/loki/api/v1/push"}]
            )
            mock_set.assert_not_called()


# ---------------------------------------------------------------------------
# Scrape config generation
# ---------------------------------------------------------------------------


class TestScrapeConfigs:
    """Test the scrape config generation logic."""

    def test_lxd_always_enabled_with_https_and_no_client_cert(self):
        observability = Observability(_CONFIG, "microcloud")

        with (
            patch("observability.snap.is_installed", return_value=False),
            patch("observability.subprocess.run", return_value=MagicMock(returncode=1, stdout="")),
        ):
            configs = observability.scrape_configs()

        job_names = [c["job_name"] for c in configs]
        assert job_names == ["microcloud-lxd"]
        assert "microcloud-host-cpu-pool" not in job_names
        lxd_job = configs[0]
        assert lxd_job["scheme"] == "https"
        assert lxd_job["static_configs"][0]["targets"] == [_LXD_METRICS_ADDRESS]
        tls = lxd_job.get("tls_config", {})
        assert tls.get("insecure_skip_verify") is True
        assert "cert_file" not in tls
        assert "key_file" not in tls

    def test_microceph_job_honors_and_relabels_instance_labels(self):
        """Per-host Ceph mgr "instance" labels survive via honor_labels, while
        metrics lacking one have their loopback scrape target rewritten to the
        unit's member name so panels do not collapse across units.
        """
        observability = Observability(
            {"scrape-interval": "30s", "ceph-mgr-prometheus-port": 9283}, "microcloud"
        )

        with (
            patch.object(observability._ceph, "is_mgr_active", return_value=True),
            patch("observability.snap.is_installed", side_effect=lambda name: name == "microceph"),
            patch("microcloud.socket.gethostname", return_value="node1"),
            patch("observability.subprocess.run", return_value=MagicMock(returncode=1, stdout="")),
        ):
            configs = observability.scrape_configs()

        ceph_job = next(c for c in configs if c["job_name"] == "microcloud-microceph")
        assert ceph_job["honor_labels"] is True
        relabel = ceph_job["metric_relabel_configs"][0]
        assert relabel["source_labels"] == ["instance"]
        assert relabel["regex"] == "127\\.0\\.0\\.1:9283"
        assert relabel["replacement"] == "node1"


# ---------------------------------------------------------------------------
# Alert rules and the cluster overview dashboard
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RULES_DIR = _REPO_ROOT / ALERT_RULES_DIR
_OVERVIEW = _REPO_ROOT / "src/dashboards/microcloud/microcloud-overview.json"
_JOB_MATCHER = re.compile(r'job=~"([^"]+)"')


@pytest.fixture(scope="module")
def rule_groups() -> list[dict]:
    """Load the rule groups once, the way cos_agent does."""
    topology = JujuTopology(
        model="test",
        model_uuid="00000000-0000-4000-8000-000000000000",
        application="microcloud",
        charm_name="microcloud",
    )
    rules = AlertRules(query_type="promql", topology=topology)
    rules.add_path(_RULES_DIR)
    return rules.as_dict()["groups"]


class TestAlertRules:
    def test_rules_are_complete_and_unique(self, rule_groups):
        assert rule_groups
        names: list[str] = []
        for group in rule_groups:
            assert group["rules"], f"group {group['name']} has no rules"
            for rule in group["rules"]:
                name = rule.get("alert")
                assert name, f"rule without an alert name: {rule}"
                assert rule.get("expr"), f"{name} has no expr"
                assert rule["labels"].get("severity") in {"critical", "warning", "info"}, name
                assert rule.get("annotations", {}).get("summary"), f"{name} has no summary"
                names.append(name)
        duplicates = {name for name in names if names.count(name) > 1}
        assert not duplicates

    def test_no_rule_matches_every_target(self, rule_groups):
        # A bare up{} would fire for every scrape job of this application.
        for group in rule_groups:
            for rule in group["rules"]:
                assert not re.search(r"\bup\{\s*\}", rule["expr"]), rule["alert"]

    def test_job_matchers_match_the_renamed_jobs(self, rule_groups):
        # cos_agent renames each job to <app>_<job>_<hash>; the rules must still match it.
        with (
            patch("observability.snap.is_installed", return_value=True),
            patch("observability.subprocess.run", return_value=MagicMock(returncode=1, stdout="")),
            patch.object(CephMgrPrometheus, "is_mgr_active", return_value=True),
        ):
            jobs = [c["job_name"] for c in Observability(_CONFIG, "microcloud").scrape_configs()]
        renamed = [f"microcloud_{job}_0123abcd" for job in jobs]

        patterns = [
            p
            for group in rule_groups
            for rule in group["rules"]
            for p in _JOB_MATCHER.findall(rule["expr"])
        ]
        assert patterns
        for pattern in patterns:
            assert any(re.fullmatch(pattern, job) for job in renamed), pattern


def test_overview_dashboard_uses_prometheus_datasource_and_unique_panel_ids():
    dashboard = json.loads(_OVERVIEW.read_text())
    variables = {v["name"]: v for v in dashboard["templating"]["list"]}
    assert variables["prometheusds"]["type"] == "datasource"
    assert variables["prometheusds"]["query"] == "prometheus"
    ids = []
    for panel in dashboard["panels"]:
        ids.append(panel["id"])
        assert panel["datasource"]["uid"] == "${prometheusds}", panel["title"]
        for target in panel["targets"]:
            assert target["datasource"]["uid"] == "${prometheusds}", panel["title"]
            assert target["expr"], panel["title"]
    assert len(ids) == len(set(ids))
