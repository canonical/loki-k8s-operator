# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Feature: the lightkube client used by the resources patch ignores the model's proxy env vars.

Regression tests for https://github.com/canonical/loki-k8s-operator/issues/698:
Juju sets `HTTP(S)_PROXY`/`NO_PROXY` from the model config, but httpx does not support
the CIDR notation Juju uses in `no-proxy` (e.g. `10.0.0.0/8`). If the lightkube client
trusted the environment, requests to the in-cluster Kubernetes API server would be routed
through the external proxy and fail with a 403. Kubernetes API traffic is in-cluster and
must never go through a proxy, so the client must be created with `trust_env=False`.
"""

from unittest.mock import patch

from charms.observability_libs.v0.kubernetes_compute_resources_patch import ResourcePatcher


def test_lightkube_client_ignores_proxy_env_vars():
    with patch(
        "charms.observability_libs.v0.kubernetes_compute_resources_patch.Client"
    ) as client_mock:
        ResourcePatcher("namespace", "statefulset", "container")

    client_mock.assert_called_once_with(trust_env=False)
