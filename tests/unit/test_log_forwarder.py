# Copyright 2020 Canonical Ltd.
# See LICENSE file for licensing details.

import dataclasses
import json

import pytest
from charms.loki_k8s.v1.loki_push_api import LogForwarder, _PebbleLogClient
from ops import pebble
from ops.charm import CharmBase
from ops.model import MaintenanceStatus
from ops.testing import Context, Exec, Mount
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


# Log forwarding with the opt-in CA options (`ca_paths`, `ca_relations`, `trust_marker_path`).

HTTP_URL = "http://loki-0:3100/loki/api/v1/push"
HTTPS_URL = "https://loki-0:3100/loki/api/v1/push"
CA = "-----BEGIN CERTIFICATE-----\n ... CA ... \n-----END CERTIFICATE-----"
OTHER_CA = "-----BEGIN CERTIFICATE-----\n ... OTHER CA ... \n-----END CERTIFICATE-----"
KILL_PEBBLE = ["sh", "-c", "kill -TERM 1"]

CERTS_DIR = "/certs"
RECEIVED_CAS = f"{CERTS_DIR}/received"
TRUST_MARKER = f"{CERTS_DIR}/.pebble-trust-sha"

TLS_CHARM_META = {
    "name": "fake-tls-charm",
    "containers": {"consumer": {"resource": "consumer-image"}},
    "requires": {
        "logging": {"interface": "loki_push_api"},
        "receive-ca-cert": {"interface": "certificate_transfer"},
    },
}


class FakeTlsCharm(CharmBase):
    """A `LogForwarder` consumer that opts in to the CA options, and installs the CAs it gets."""

    def __init__(self, *args):
        super().__init__(*args)
        self.log_forwarder = LogForwarder(
            self,
            ca_paths=(RECEIVED_CAS,),
            ca_relations=("receive-ca-cert",),
            trust_marker_path=TRUST_MARKER,
        )
        self.framework.observe(self.on["receive-ca-cert"].relation_changed, self._on_ca_changed)

    def _on_ca_changed(self, event):
        container = self.unit.get_container("consumer")
        for i, cert in enumerate(json.loads(event.relation.data[event.app]["certificates"])):
            container.push(f"{RECEIVED_CAS}/{i}.crt", cert, make_dirs=True)
        if self.log_forwarder.reconcile():
            self.unit.status = MaintenanceStatus("Restarting Pebble")


@pytest.fixture
def tls_context():
    return Context(FakeTlsCharm, meta=TLS_CHARM_META)


@pytest.fixture
def tls_state(tmp_path) -> State:
    """A state whose workload keeps its CAs and Pebble's marker from run to run.

    `ops.testing` wipes the workload filesystem before each run, so the folder is mounted.
    The workload can be told to kill Pebble.
    """
    container = Container(
        "consumer",
        can_connect=True,
        mounts={"certs": Mount(location=CERTS_DIR, source=tmp_path)},
        execs={Exec(KILL_PEBBLE)},
    )
    return State(containers=[container], planned_units=1)


def _logging(url: str) -> Relation:
    return Relation(
        "logging",
        remote_app_name="loki",
        remote_units_data={0: {"endpoint": json.dumps({"url": url})}},
    )


def _ca_relation(*cas: str) -> Relation:
    data = {"certificates": json.dumps(list(cas))}
    return Relation("receive-ca-cert", remote_app_data=data)


def _with(state: State, *relations: Relation) -> State:
    """`state` with its relations replaced, by endpoint, by the given ones."""
    endpoints = {r.endpoint for r in relations}
    kept = [r for r in state.relations if r.endpoint not in endpoints]
    return dataclasses.replace(state, relations=[*kept, *relations])


def _targets(state: State) -> dict:
    return state.get_container("consumer").plan.to_dict().get("log-targets", {})


def _forwarded_to(state: State) -> set:
    return {t["location"] for t in _targets(state).values() if t["services"] == ["all"]}


def _pebble_was_killed(context: Context) -> bool:
    return any(args.command == KILL_PEBBLE for args in context.exec_history.get("consumer", []))


def test_a_loki_url_change_forwards_through_a_new_log_target(log_forwarder_context):
    """Pebble keeps sending to a log target's first URL, so a changed URL needs a new target.

    This holds for every charm, so it runs on the plain charm, without the CA options.
    """
    # GIVEN logs are forwarded to a plain-http loki
    context = log_forwarder_context
    plain_state = State(containers=[Container("consumer", can_connect=True)], planned_units=1)
    http = _logging(HTTP_URL)
    state = context.run(context.on.relation_changed(http), _with(plain_state, http))
    (http_target,) = _targets(state)

    # WHEN the same loki unit moves to https
    https = _logging(HTTPS_URL)
    state = context.run(context.on.relation_changed(https), _with(state, https))

    # THEN the https url is forwarded to under a different target name than the http one
    targets = _targets(state)
    (https_target,) = (n for n, t in targets.items() if t["location"] == HTTPS_URL)
    assert https_target != http_target
    assert targets[https_target]["services"] == ["all"]
    # AND the stale target no longer forwards anything
    assert targets[http_target]["services"] == ["-all"]


def test_https_loki_is_not_forwarded_to_until_the_expected_ca_arrives(tls_context, tls_state):
    """Pebble caches its CA pool at its first https request, so it must not make one too early."""
    # GIVEN the charm is related to a CA provider that has not sent its CA yet
    # WHEN loki is related over https
    https, ca = _logging(HTTPS_URL), Relation("receive-ca-cert")
    state = tls_context.run(tls_context.on.relation_changed(https), _with(tls_state, https, ca))

    # THEN nothing is forwarded to loki
    assert _forwarded_to(state) == set()

    # WHEN the CA arrives
    ca = _ca_relation(CA)
    state = tls_context.run(tls_context.on.relation_changed(ca), _with(state, ca))

    # THEN logs are forwarded to loki over https
    assert _forwarded_to(state) == {HTTPS_URL}


def test_https_loki_is_forwarded_to_at_once_when_no_ca_is_expected(tls_context, tls_state):
    """A loki with a public CA needs no CA from a relation, so there is nothing to wait for."""
    # GIVEN the charm has no CA relation
    # WHEN loki is related over https
    https = _logging(HTTPS_URL)
    state = tls_context.run(tls_context.on.relation_changed(https), _with(tls_state, https))

    # THEN logs are forwarded to it
    assert _forwarded_to(state) == {HTTPS_URL}


def _forwarding_over_https(context: Context, state: State, *cas: str) -> State:
    https, ca = _logging(HTTPS_URL), _ca_relation(*cas)
    state = context.run(context.on.relation_changed(ca), _with(state, https, ca))
    assert _forwarded_to(state) == {HTTPS_URL}
    assert not _pebble_was_killed(context)
    return state


def test_pebble_is_restarted_when_the_ca_changes_after_it_forwarded_over_https(
    tls_context, tls_state
):
    """Pebble caches its CA pool at its first https request, so only a restart can refresh it."""
    # GIVEN logs are forwarded over https, verified against a received CA
    state = _forwarding_over_https(tls_context, tls_state, CA)

    # WHEN the CA is replaced
    ca = _ca_relation(OTHER_CA)
    state = tls_context.run(tls_context.on.relation_changed(ca), _with(state, ca))

    # THEN the charm restarts Pebble
    assert _pebble_was_killed(tls_context)
    assert isinstance(state.unit_status, MaintenanceStatus)


def test_pebble_is_not_restarted_when_the_ca_is_unchanged(tls_context, tls_state):
    # GIVEN logs are forwarded over https
    state = _forwarding_over_https(tls_context, tls_state, CA)

    # WHEN the CA relation changes without changing the CA
    ca = _ca_relation(CA)
    tls_context.run(tls_context.on.relation_changed(ca), _with(state, ca))

    # THEN Pebble is left alone
    assert not _pebble_was_killed(tls_context)


def test_pebble_is_not_restarted_when_the_same_cas_are_numbered_in_another_order(
    tls_context, tls_state
):
    """A charm may number received CAs from an unordered set, so their file names can swap."""
    # GIVEN logs are forwarded over https, verified against two received CAs
    state = _forwarding_over_https(tls_context, tls_state, CA, OTHER_CA)

    # WHEN the same CAs come back in the other order
    ca = _ca_relation(OTHER_CA, CA)
    tls_context.run(tls_context.on.relation_changed(ca), _with(state, ca))

    # THEN Pebble is left alone
    assert not _pebble_was_killed(tls_context)
