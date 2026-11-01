"""Builds the entity graph across marketplaces: usernames, PGP keys, wallets,
and trust relationships (vouches, repeated co-occurrence in listings/reviews).
"""
from app.services.graph.neo4j_client import get_neo4j_client


def ingest_marketplace_record(record: dict) -> None:
    """record shape (from scraper/dataset):
    {
        "username": "shadow_vendor",
        "platform": "mock_marketplace_1",
        "pgp_key": "ABCD1234...",
        "wallet": "1A2b3C...",
        "vouched_by": ["other_username"],
        "onion_address": "abcd1234....onion",  # optional — confirmed infra leak
    }
    """
    ingest_marketplace_records([record])


def ingest_marketplace_records(records: list[dict]) -> None:
    """Pushes many records in two batched round trips (all nodes, then all
    links) instead of one per node/link — see
    Neo4jClient.bulk_upsert_identifiers for why that matters."""
    nodes: list[dict] = []
    links: list[dict] = []

    def node(identifier_type: str, value: str, platform: str) -> None:
        nodes.append({"type": identifier_type, "value": value, "source_platform": platform})

    def link(value_a, value_b, relationship, platform_a=None, platform_b=None) -> None:
        links.append(
            {
                "value_a": value_a,
                "value_b": value_b,
                "relationship": relationship,
                "weight": 1.0,
                "platform_a": platform_a,
                "platform_b": platform_b,
            }
        )

    for record in records:
        platform = record["platform"]
        node("username", record["username"], platform)

        # platform_a scopes the username-side match — see Neo4jClient.link_identifiers.
        # Wallet/PGP-key sides don't need it: those nodes merge by value alone.
        if record.get("pgp_key"):
            node("pgp_key", record["pgp_key"], platform)
            link(record["username"], record["pgp_key"], "USES_KEY", platform_a=platform)

        if record.get("wallet"):
            node("wallet", record["wallet"], platform)
            link(record["username"], record["wallet"], "USES_WALLET", platform_a=platform)

        for voucher in record.get("vouched_by", []):
            node("username", voucher, platform)
            link(
                voucher, record["username"], "VOUCHES_FOR", platform_a=platform, platform_b=platform
            )

        # Infra-fingerprinting pillar (app.services.infra_scan) previously only
        # ever reached Postgres (InfraFinding, actor_id FK) and a boolean flag in
        # scoring — it had no representation in the relationship graph at all, so
        # an actor tied to a confirmed leak looked identical in Neo4j to one with
        # no infra evidence. This is what wires it in as a real graph edge.
        if record.get("onion_address"):
            node("onion_address", record["onion_address"], platform)
            link(record["username"], record["onion_address"], "RELATED_TO", platform_a=platform)

    client = get_neo4j_client()
    client.bulk_upsert_identifiers(nodes)
    client.bulk_link_identifiers(links)


def find_related_identifiers(value: str, depth: int = 2) -> list[dict]:
    client = get_neo4j_client()
    return client.get_connected_component(value, depth=depth)


def get_actor_graph(
    identifier_values: list[str],
    depth: int = 1,
    entity_types: list[str] | None = None,
    relationship_types: list[str] | None = None,
    source: str | None = None,
) -> dict:
    """Nodes + edges for the dashboard's graph view, seeded from an actor's
    known identifiers (not just one) so the whole cluster's neighborhood shows
    up, not just whatever one node happens to be reachable from. Filters are
    forwarded to Neo4jClient.get_subgraph, which applies them as real Cypher
    WHERE clauses — see that method's docstring."""
    if not identifier_values:
        return {"nodes": [], "edges": []}
    client = get_neo4j_client()
    return client.get_subgraph(
        identifier_values,
        depth=depth,
        entity_types=entity_types,
        relationship_types=relationship_types,
        source=source,
    )
