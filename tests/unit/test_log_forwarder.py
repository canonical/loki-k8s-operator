# Copyright 2020 Canonical Ltd.
# See LICENSE file for licensing details.

import dataclasses
import itertools
import json

import pytest
from charms.loki_k8s.v1.loki_push_api import LogForwarder, _PebbleLogClient
from ops import pebble
from ops.charm import CharmBase
from ops.testing import Context
from scenario import Container, Relation, State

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


INGRESS_URL = "http://10.0.0.1:3500/loki/api/v1/push"


def _unit_data(url: str) -> dict:
    return {"endpoint": json.dumps({"url": url})}


def _log_targets(state_out: State) -> dict:
    return {
        name: target.to_dict()
        for name, target in state_out.get_container("consumer").plan.log_targets.items()
    }


def _enabled_locations(state_out: State) -> list:
    return sorted(
        target["location"]
        for target in _log_targets(state_out).values()
        if target["services"] == ["all"]
    )


def _triplicated_layer() -> pebble.Layer:
    """Layer written by previous library versions: one target per unit, all to the same URL."""
    return pebble.Layer(
        {
            "log-targets": {
                f"otelcol/{i}": {
                    "override": "replace",
                    "type": "loki",
                    "location": INGRESS_URL,
                    "services": ["all"],
                }
                for i in range(3)
            }
        }
    )


def test_units_sharing_an_url_get_a_single_log_target(log_forwarder_context):
    """Units publishing the same URL (e.g. behind an ingress) must not duplicate log lines."""
    # GIVEN three remote units publishing the same ingress URL
    relation = Relation(
        "logging",
        remote_app_name="otelcol",
        remote_units_data={i: _unit_data(INGRESS_URL) for i in range(3)},
    )
    # AND a plan with one target per unit, as written by previous library versions
    container = Container(
        "consumer", can_connect=True, layers={"consumer-log-forwarding": _triplicated_layer()}
    )
    state = State(relations=[relation], containers=[container])

    # WHEN the relation changes
    state_out = log_forwarder_context.run(
        log_forwarder_context.on.relation_changed(relation), state
    )

    # THEN the URL is forwarded to exactly once, by the lowest-numbered unit's target
    targets = _log_targets(state_out)
    assert targets["otelcol/0"]["services"] == ["all"]
    assert targets["otelcol/0"]["location"] == INGRESS_URL
    # AND the duplicate targets are disabled
    assert targets["otelcol/1"]["services"] == ["-all"]
    assert targets["otelcol/2"]["services"] == ["-all"]
    assert _enabled_locations(state_out) == [INGRESS_URL]


def test_distinct_urls_keep_their_own_log_target(log_forwarder_context):
    # GIVEN two units sharing an ingress URL and a unit with its own address
    relation = Relation(
        "logging",
        remote_app_name="otelcol",
        remote_units_data={
            0: _unit_data(INGRESS_URL),
            1: _unit_data(INGRESS_URL),
            2: _unit_data("http://otelcol-2:3500/loki/api/v1/push"),
        },
    )
    state = State(relations=[relation], containers=[Container("consumer", can_connect=True)])

    # WHEN the relation changes
    state_out = log_forwarder_context.run(
        log_forwarder_context.on.relation_changed(relation), state
    )

    # THEN each distinct URL gets exactly one target
    targets = _log_targets(state_out)
    assert set(targets) == {"otelcol/0", "otelcol/2"}
    assert _enabled_locations(state_out) == sorted(
        [INGRESS_URL, "http://otelcol-2:3500/loki/api/v1/push"]
    )


@pytest.mark.parametrize(
    "unit_names", list(itertools.permutations(["otelcol/10", "otelcol/2", "otelcol/3"]))
)
def test_log_target_name_does_not_depend_on_unit_order(log_forwarder_context, unit_names):
    """relation.units is a set: the target name must not depend on its iteration order."""
    state = State(containers=[Container("consumer", can_connect=True)])

    with log_forwarder_context(log_forwarder_context.on.update_status(), state) as mgr:
        container = mgr.charm.unit.get_container("consumer")
        # WHEN the same endpoints are enabled, in any order
        _PebbleLogClient.enable_endpoints(
            container=container,
            active_endpoints=dict.fromkeys(unit_names, INGRESS_URL),
            topology=mgr.charm.log_forwarder.topology,
        )

        # THEN the target is always named after the lowest-numbered unit (natural sort)
        assert list(container.get_plan().log_targets) == ["otelcol/2"]


def test_url_still_forwarded_once_when_target_owner_departs(log_forwarder_context):
    # GIVEN three units sharing a URL, forwarded once through the otelcol/0 target
    relation = Relation(
        "logging",
        remote_app_name="otelcol",
        remote_units_data={i: _unit_data(INGRESS_URL) for i in range(3)},
    )
    state = State(relations=[relation], containers=[Container("consumer", can_connect=True)])
    state = log_forwarder_context.run(log_forwarder_context.on.relation_changed(relation), state)
    assert _log_targets(state)["otelcol/0"]["services"] == ["all"]

    # WHEN otelcol/0 departs
    relation = dataclasses.replace(
        relation, remote_units_data={i: _unit_data(INGRESS_URL) for i in (1, 2)}
    )
    state = dataclasses.replace(state, relations=[relation])
    state_out = log_forwarder_context.run(
        log_forwarder_context.on.relation_departed(relation, remote_unit=0, departing_unit=0),
        state,
    )

    # THEN the next unit's target takes over and the departed unit's target is disabled
    targets = _log_targets(state_out)
    assert targets["otelcol/0"]["services"] == ["-all"]
    assert targets["otelcol/1"]["services"] == ["all"]
    assert targets["otelcol/1"]["location"] == INGRESS_URL
    assert targets.get("otelcol/2", {}).get("services") != ["all"]
    # AND the URL is still forwarded to exactly once
    assert _enabled_locations(state_out) == [INGRESS_URL]
