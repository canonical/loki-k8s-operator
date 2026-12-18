# Copyright 2020 Canonical Ltd.
# See LICENSE file for licensing details.

import json

import pytest
from charms.loki_k8s.v1.loki_push_api import LogForwarder, _PebbleLogClient, watch_cas
from ops import pebble
from ops.charm import CharmBase
from ops.testing import Context
from scenario import Container, Mount, Relation, State

FAKE_CHARM_META = {
    "name": "fake-charm",
    "containers": {"consumer": {"resource": "consumer-image"}},
    "requires": {"logging": {"interface": "loki_push_api"}},
}


class FakeCharm(CharmBase):
    """Container charm for forwarding logs using the logforwarder class."""

    def __init__(self, *args):
        super().__init__(*args)
        self.log_forwarder = LogForwarder(self)


@pytest.fixture
def log_forwarder_context():
    return Context(FakeCharm, meta=FAKE_CHARM_META)


def test_handle_logging_with_relation_lifecycle(log_forwarder_context):
    """Test that log forwarding handles relation lifecycle correctly."""
    # Create relation with 2 loki units
    logging_relation = Relation(
        "logging",
        remote_app_name="loki",
        remote_units_data={
            0: {"endpoint": json.dumps({"url": "http://loki-0:3100/loki/api/v1/push"})},
            1: {"endpoint": json.dumps({"url": "http://loki-1:3100/loki/api/v1/push"})},
        },
    )

    # Add consumer container
    consumer_container = Container("consumer", can_connect=True)

    state = State(relations=[logging_relation], containers=[consumer_container], planned_units=1)

    with log_forwarder_context(
        log_forwarder_context.on.relation_changed(logging_relation), state
    ) as mgr:
        charm = mgr.charm
        relation_obj = charm.model.relations["logging"][0]

        expected_endpoints = {
            "loki/0": "http://loki-0:3100/loki/api/v1/push",
            "loki/1": "http://loki-1:3100/loki/api/v1/push",
        }
        assert charm.log_forwarder._fetch_endpoints(relation_obj) == expected_endpoints

        expected_layer_config = {
            "loki/0": {
                "override": "replace",
                "type": "loki",
                "location": "http://loki-0:3100/loki/api/v1/push",
                "services": ["all"],
                "labels": {
                    "product": "Juju",
                    "charm": charm.log_forwarder.topology._charm_name,
                    "juju_model": charm.log_forwarder.topology._model,
                    "juju_model_uuid": charm.log_forwarder.topology._model_uuid,
                    "juju_application": charm.log_forwarder.topology._application,
                    "juju_unit": charm.log_forwarder.topology._unit,
                    "job": f"juju_{charm.log_forwarder.topology.identifier}",
                },
            },
            "loki/1": {
                "override": "replace",
                "type": "loki",
                "location": "http://loki-1:3100/loki/api/v1/push",
                "services": ["all"],
                "labels": {
                    "product": "Juju",
                    "charm": charm.log_forwarder.topology._charm_name,
                    "juju_model": charm.log_forwarder.topology._model,
                    "juju_model_uuid": charm.log_forwarder.topology._model_uuid,
                    "juju_application": charm.log_forwarder.topology._application,
                    "juju_unit": charm.log_forwarder.topology._unit,
                    "job": f"juju_{charm.log_forwarder.topology.identifier}",
                },
            },
        }
        actual_layer_config = _PebbleLogClient._build_log_targets(
            expected_endpoints, charm.log_forwarder.topology, True
        )
        assert expected_layer_config == actual_layer_config


def test_relation_broken_disables_log_target(log_forwarder_context):
    """Removing the last Loki relation disables the stale log target.

    ``_update_logging`` used to return early when no endpoints remained, leaving the
    target of a removed relation enabled so that Pebble kept retrying the old endpoint.
    """
    # GIVEN a consumer already forwarding to a Loki endpoint
    consumer_container = Container(
        "consumer",
        can_connect=True,
        layers={
            "consumer-log-forwarding": pebble.Layer(
                {
                    "log-targets": {
                        "loki/0": {
                            "override": "replace",
                            "type": "loki",
                            "location": "http://loki-0:3100/loki/api/v1/push",
                            "services": ["all"],
                        }
                    }
                }
            )
        },
    )
    # AND the relation has been removed, so it carries no endpoints
    broken_relation = Relation("logging", remote_app_name="loki")
    state = State(relations=[broken_relation], containers=[consumer_container], planned_units=1)

    # WHEN relation-broken fires
    with log_forwarder_context(
        log_forwarder_context.on.relation_broken(broken_relation), state
    ) as mgr:
        state_out = mgr.run()

    # THEN the stale target is disabled
    layer = state_out.get_container("consumer").layers["consumer-log-forwarding"]
    assert layer.to_dict()["log-targets"]["loki/0"]["services"] == ["-all"]


def _loki_url(scheme: str) -> str:
    return f"{scheme}://loki-0:3100/loki/api/v1/push"


def _consumer_with_targets(targets: dict) -> Container:
    return Container(
        "consumer",
        can_connect=True,
        layers={"consumer-log-forwarding": pebble.Layer({"log-targets": targets})},
    )


def test_a_loki_moving_from_http_to_https_gets_a_new_log_target(log_forwarder_context):
    """Pebble builds a target's client once, so a new URL must not reuse the old target."""
    # GIVEN a consumer forwarding to Loki over http
    consumer_container = _consumer_with_targets(
        {
            "loki/0": {
                "override": "replace",
                "type": "loki",
                "location": _loki_url("http"),
                "services": ["all"],
            }
        }
    )
    # AND the Loki unit now advertises an https URL
    relation = Relation(
        "logging",
        remote_app_name="loki",
        remote_units_data={0: {"endpoint": json.dumps({"url": _loki_url("https")})}},
    )
    state = State(relations=[relation], containers=[consumer_container], planned_units=1)

    # WHEN the relation changes
    state_out = log_forwarder_context.run(
        log_forwarder_context.on.relation_changed(relation), state
    )

    # THEN the https URL is forwarded to by a target of its own
    targets = (
        state_out.get_container("consumer")
        .layers["consumer-log-forwarding"]
        .to_dict()["log-targets"]
    )
    enabled = {n: t["location"] for n, t in targets.items() if "all" in t["services"]}
    assert list(enabled.values()) == [_loki_url("https")]
    # AND the http target is disabled
    assert targets["loki/0"]["services"] == ["-all"]


CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"


def _cert(name: str) -> str:
    return f"-----BEGIN CERTIFICATE-----\n{name}\n-----END CERTIFICATE-----\n"


OLD_CAS = _cert("a") + _cert("b")


def _target(scheme: str, services=("all",)) -> dict:
    return {
        "override": "replace",
        "type": "loki",
        "location": _loki_url(scheme),
        "services": list(services),
    }


def _consumer_with_ca_bundle(tmp_path, targets: dict, bundle=None) -> Container:
    """A consumer with log targets, and `bundle` as its CA bundle (none if None)."""
    mounts = {}
    if bundle is not None:
        source = tmp_path / "ca-certificates.crt"
        source.write_text(bundle)
        mounts = {"bundle": Mount(location=CA_BUNDLE, source=source)}
    return Container(
        "consumer",
        can_connect=True,
        layers={"consumer-log-forwarding": pebble.Layer({"log-targets": targets})},
        mounts=mounts,
    )


def _installing_cas(context, container: Container, event: str, new_bundle: str, fail=False):
    """Run `watch_cas` around an installation that leaves `new_bundle`; return its outcome."""
    event = (
        context.on.pebble_ready(container)
        if event == "pebble_ready"
        else context.on.update_status()
    )
    with context(event, State(containers=[container])) as mgr:
        workload = mgr.charm.unit.get_container("consumer")
        cas = None
        try:
            with watch_cas(workload) as cas:
                workload.push(CA_BUNDLE, new_bundle, make_dirs=True)
                if fail:
                    raise RuntimeError("the installation failed halfway")
        except RuntimeError:
            pass
        assert cas is not None
        return cas


@pytest.mark.parametrize(
    "targets, event, new_bundle, expected",
    [
        # The CAs changed while Pebble forwards over https: it may hold a stale CA pool.
        ({"t": _target("https")}, "update_status", OLD_CAS + _cert("c"), True),
        ({"t": _target("https")}, "update_status", _cert("a"), True),
        # The CAs did not change: not even when they come in another order, or with other spacing.
        ({"t": _target("https")}, "update_status", OLD_CAS, False),
        ({"t": _target("https")}, "update_status", _cert("b") + "\n# x\n" + _cert("a"), False),
        # Nothing pushed over https yet: Pebble has not loaded any CA.
        ({"t": _target("http")}, "update_status", OLD_CAS + _cert("c"), False),
        ({}, "update_status", OLD_CAS + _cert("c"), False),
        # A disabled https target does not forward: Pebble has not used it.
        ({"t": _target("https", ["-all"])}, "update_status", OLD_CAS + _cert("c"), False),
        # Pebble has just started: it has not loaded the CAs, whatever the plan says.
        ({"t": _target("https")}, "pebble_ready", OLD_CAS + _cert("c"), False),
    ],
)
def test_watch_cas_tells_when_pebble_holds_a_stale_ca_pool(
    log_forwarder_context, tmp_path, targets, event, new_bundle, expected
):
    # GIVEN a consumer with a CA bundle and log targets
    container = _consumer_with_ca_bundle(tmp_path, targets, OLD_CAS)

    # WHEN the charm installs CAs inside `watch_cas`
    cas = _installing_cas(log_forwarder_context, container, event, new_bundle)

    # THEN a restart is required only if Pebble may have loaded the CAs that changed
    assert cas.pebble_restart_required is expected


def test_watch_cas_reports_a_change_even_if_the_installation_fails(
    log_forwarder_context, tmp_path
):
    # GIVEN a consumer forwarding over https
    container = _consumer_with_ca_bundle(tmp_path, {"t": _target("https")}, OLD_CAS)

    # WHEN the installation changes the CAs and then fails
    cas = _installing_cas(
        log_forwarder_context, container, "update_status", OLD_CAS + _cert("c"), fail=True
    )

    # THEN the change is not lost: the charm can still restart Pebble
    assert cas.pebble_restart_required is True


def test_watch_cas_does_not_require_a_restart_when_the_bundle_cannot_be_read(
    log_forwarder_context, tmp_path
):
    # GIVEN a consumer forwarding over https, whose image has no CA bundle
    container = _consumer_with_ca_bundle(tmp_path, {"t": _target("https")}, bundle=None)
    state = State(containers=[container])

    # WHEN the charm watches a bundle that is never written
    with log_forwarder_context(log_forwarder_context.on.update_status(), state) as mgr:
        workload = mgr.charm.unit.get_container("consumer")
        with watch_cas(workload) as cas:
            pass

    # THEN nothing is reported
    assert cas.pebble_restart_required is False
