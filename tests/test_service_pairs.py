"""service -> database / queue pairs in a footprint: a span with `db.system` / `messaging.*` belongs to its own
service, no parent span needed. Units are named exactly as the blast radius names them."""
import pytest

from flowscout import blast
from flowscout.otel import parse_spans, reduce_footprint, split_by_call
from tests.test_footprint_by_call import A, call, span, step
from tests.test_otel import BACKENDS, _trace


@pytest.mark.parametrize("backend", BACKENDS)
def test_the_real_order_trace_says_who_touches_which_store(backend):
    fp = reduce_footprint(parse_spans(_trace(backend)))
    assert fp["service_calls"] == [["cart", "db:redis"], ["checkout", "queue:kafka:orders"], ["product-catalog", "db:postgresql"]]


def test_an_addressed_database_is_the_unit_an_operator_can_stop():
    fp = reduce_footprint([span(A, "cart", db_system="redis", db_address="valkey-cart:6379"),
                           span(A, "product-catalog", db_system="postgresql", db_address="astronomy-db:5432"),
                           span(A, "frontend")])
    assert fp["service_calls"] == [["cart", "db:redis@valkey-cart:6379"], ["product-catalog", "db:postgresql@astronomy-db:5432"]]


def test_a_span_without_an_address_gives_the_coarse_unit_and_a_missing_port_joins_the_one_with_a_port():
    fp = reduce_footprint([span(A, "cart", db_system="redis", db_address="valkey"),
                           span(A, "cart", db_system="redis", db_address="valkey:6379"),
                           span(A, "report", db_system="mysql")])
    assert fp["db_instances"] == ["redis@valkey:6379"]
    assert fp["service_calls"] == [["cart", "db:redis@valkey:6379"], ["report", "db:mysql"]]


def test_a_queue_without_a_destination_is_a_question_mark_like_in_blast():
    fp = reduce_footprint([span(A, "worker", messaging_system="rabbitmq", messaging_destination="")])
    assert fp["service_calls"] == [["worker", "queue:rabbitmq:?"]]
    assert "queue:rabbitmq:?" in blast.footprint_components(fp)


def test_two_services_on_one_database_are_two_pairs_and_the_same_pair_once():
    fp = reduce_footprint([span(A, "cart", db_system="redis", db_address="v:1"), span(A, "cart", db_system="redis", db_address="v:1"),
                           span(A, "checkout", db_system="redis", db_address="v:1")])
    assert fp["service_calls"] == [["cart", "db:redis@v:1"], ["checkout", "db:redis@v:1"]]


def test_browser_telemetry_makes_no_pair():
    fp = reduce_footprint([span(A, "frontend-web", client=True, db_system="indexeddb"), span(A, "frontend")])
    assert fp["service_calls"] == []


def test_every_pair_names_a_unit_and_a_service_the_footprint_names_too():
    spans = [span(A, "cart", db_system="redis", db_address="valkey"), span(A, "cart", db_system="redis", db_address="valkey:6379"),
             span(A, "report", db_system="mysql"), span(A, "worker", messaging_system="kafka", messaging_destination="orders")]
    fp = reduce_footprint(spans)
    units = blast.footprint_components(fp)
    assert all(f"service:{s}" in units and u in units for s, u in fp["service_calls"]) and fp["service_calls"]


def test_pairs_are_none_for_a_footprint_from_before_them_not_an_empty_set():
    old = {"services": ["cart"], "db_systems": ["redis"], "messaging": []}
    assert blast.footprint_pairs(old) is None
    assert blast.footprint_pairs({**old, "service_calls": []}) == set()
    assert blast.footprint_pairs({**old, "service_calls": [["cart", "db:redis"]]}) == {("service:cart", "db:redis")}


def test_the_split_by_call_carries_the_pairs_of_its_own_traces():
    spans = {A: [span(A, "cart", db_system="redis", db_address="v:1")], "b" * 32: [span("b" * 32, "recommendation")]}
    out = split_by_call(step([call("POST", "/api/cart", A), call("GET", "/api/r", "b" * 32)], ids=(A, "b" * 32)), spans)
    assert out["calls"]["POST /api/cart"]["service_calls"] == [["cart", "db:redis@v:1"]]
    assert out["calls"]["GET /api/r"]["service_calls"] == []


def test_a_footprint_without_pairs_is_not_a_legacy_one_so_nothing_is_read_again_because_of_them():
    from flowscout.otel import is_legacy_footprint
    complete_without_pairs = {"status": "complete", "services": ["cart"], "db_systems": [], "db_instances": [],
                              "db_unaddressed": [], "messaging": [], "client_services": [], "span_count": 3}
    assert not is_legacy_footprint(complete_without_pairs)
    assert not is_legacy_footprint(reduce_footprint([span(A, "cart")]))
