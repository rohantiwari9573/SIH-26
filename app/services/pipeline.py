"""The full "database collection, storage, analysis" pipeline the PS asks for,
as one reusable function: read every submitted RawPersona, re-derive actor
clusters from scratch, and persist the result. Shared by the CLI script
(`scripts/ingest_and_attribute.py`) and the Celery task that runs when a new
lead is submitted through the API — one implementation, not two copies that
drift apart.

Re-deriving from scratch on every run (rather than incrementally patching
existing Actor rows) is a deliberate simplicity choice: a new submission can
legitimately change an old conclusion (two previously-separate actors turning
out to share a wallet), and recomputing the whole clustering is the only way
to get that right without hand-rolling incremental-clustering logic that a
7-day hackathon build has no business attempting.
"""
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.actor import (
    Actor,
    AttributionEdge,
    Identifier,
    InfraFinding,
    RawActivity,
    RawPersona,
    RealWorldEntity,
    StyleProfile,
    ThreatActivity,
)
from app.models.external import CorrelationEvidence
from app.services.attribution import build_clusters
from app.services.correlation import (
    correlate_hibp_breaches,
    correlate_misp_indicators,
    correlate_tor_relays,
)
from app.services.entity_linkage import derive_real_world_entities
from app.services.graph.neo4j_client import get_neo4j_client
from app.services.graph.relationship_mapper import ingest_marketplace_records
from app.services.infra_scan.scanner import SEVERITY_BY_FINDING_TYPE
from app.services.stylometry.features import extract_features
from app.services.threat_categorization import classify_activity

# Arbitrary fixed key for pg_advisory_xact_lock — see run_full_analysis.
_ANALYSIS_LOCK_KEY = 727181


def _persona_dict(raw: RawPersona) -> dict:
    return {
        "username": raw.username,
        "platform": raw.platform,
        "sample_text": raw.sample_text,
        "wallet": raw.wallet,
        "pgp_key": raw.pgp_key,
        "onion_address": raw.onion_address,
        "vouched_by": raw.vouched_by or [],
    }


def run_full_analysis(
    db: Session, wallet_transactions: list[dict] | None = None
) -> list[Actor]:
    """wallet_transactions: optional co-spending data (see
    app.services.wallet_cluster) feeding the wallet-clustering pillar into
    attribution. Omitted by the live POST /api/leads path — RawPersona has no
    transaction-level wallet data source yet, only a single address string
    per persona — but scripts/ingest_and_attribute.py passes
    data/wallet_transactions.json through so the demo dataset actually
    exercises this pillar rather than just falling back to exact-string
    wallet matching.
    """
    if db.bind.dialect.name == "postgresql":
        # Two POST /api/leads calls submitted close together each enqueue a
        # reanalyze_all Celery task, and Celery's default worker concurrency
        # runs multiple tasks in parallel processes — without this lock, one
        # task's "DELETE FROM identifiers" can hit a live ForeignKeyViolation
        # against rows another concurrently-running task just committed,
        # crashing and silently discarding that submission's contribution to
        # the analysis (reproduced live: two leads submitted back to back,
        # one task crashed, the other "succeeded" using a stale pre-second-lead
        # snapshot). pg_advisory_xact_lock serializes the whole read-rebuild-
        # write cycle across concurrent transactions and auto-releases at
        # commit/rollback, so no manual unlock is needed even on an exception.
        # Guarded to Postgres only — SQLite (used in tests) has no such
        # function and doesn't need it (no real concurrent-connection risk
        # in a single-file test DB).
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _ANALYSIS_LOCK_KEY})
        # build_clusters below is CPU-bound and runs with this transaction
        # open but idle. On a fractional-CPU host it takes minutes, which
        # exceeds Neon's default idle_in_transaction_session_timeout (5 min):
        # the server dropped the connection and every scheduled run failed
        # at the next statement. SET LOCAL scopes the override to this
        # transaction only.
        db.execute(text("SET LOCAL idle_in_transaction_session_timeout = '30min'"))

    raw_personas = db.query(RawPersona).all()
    personas = [_persona_dict(p) for p in raw_personas]

    # Cleared first, then fully re-pushed below — Neo4j MERGE only ever
    # adds/updates, so without this a persona removed from RawPersona would
    # keep showing up in relationship graphs indefinitely.
    get_neo4j_client().clear_all()
    ingest_marketplace_records(
        [
            {
                "username": persona["username"],
                "platform": persona["platform"],
                "pgp_key": persona.get("pgp_key"),
                "wallet": persona.get("wallet"),
                "vouched_by": persona.get("vouched_by", []),
                "onion_address": persona.get("onion_address"),
            }
            for persona in personas
        ]
    )

    # Infra-scan results aren't re-run live here (see app/services/infra_scan —
    # it targets a controlled mock host, not arbitrary onion addresses); a
    # persona flagged with onion_address is treated as already-confirmed-leaked,
    # consistent with how scripts/ingest_and_attribute.py has always modeled it.
    infra_leaked_persona_keys = {
        (p["username"], p["platform"]) for p in personas if p.get("onion_address")
    }
    clusters = build_clusters(
        personas,
        infra_leaked_persona_keys=infra_leaked_persona_keys,
        wallet_transactions=wallet_transactions,
    )
    # Keyed by (username, platform), not bare username — RawPersona allows
    # the same username on two different platforms as two different real
    # personas, and a bare-username dict here would silently drop one of
    # them (whichever lost the key collision) instead of persisting both.
    personas_by_key = {(p["username"], p["platform"]): p for p in personas}

    # Derived tables are rebuilt from scratch each run — see module docstring.
    # CorrelationEvidence and RealWorldEntity must go first: both
    # FK-reference actors with no DB-level cascade, so deleting Actor first
    # would crash with a ForeignKeyViolation the moment either has a row.
    # Both are regenerated a few lines down anyway (correlate_*/
    # derive_real_world_entities run again below), so dropping them here is
    # consistent with every other derived table's "rebuilt fresh each run"
    # behavior, not a data-loss risk.
    db.query(CorrelationEvidence).delete()
    db.query(RealWorldEntity).delete()
    db.query(ThreatActivity).delete()
    db.query(StyleProfile).delete()
    # InfraFinding is NOT blanket-deleted: a row with scan_job_id set came
    # from a real live scan (app.workers.tasks.run_infra_scan) and is
    # durable evidence tied to an immutable AnalysisJob record — exactly
    # like RawActivity, it must survive a pipeline rebuild, not get wiped
    # the next time anyone submits a lead or the 6-hourly scheduled
    # collection run fires. Only the synthetic per-persona findings this
    # function itself creates below (scan_job_id always None) are rebuilt.
    # A real finding's actor_id is unlinked (not deleted) first — Actor rows
    # themselves ARE fully recreated with new UUIDs every run (below), so
    # any old actor_id link is guaranteed stale immediately after; an
    # investigator sees the finding as unlinked rather than it silently
    # disappearing or blocking this rebuild with a ForeignKeyViolation.
    db.query(InfraFinding).filter(InfraFinding.scan_job_id.isnot(None)).update(
        {"actor_id": None}, synchronize_session=False
    )
    db.query(InfraFinding).filter(InfraFinding.scan_job_id.is_(None)).delete(
        synchronize_session=False
    )
    db.query(AttributionEdge).delete()
    db.query(Identifier).delete()
    db.query(Actor).delete()
    db.flush()

    # (username, platform) -> RawPersona.id, so completed clusters below can
    # be turned into a raw_persona_id -> actor_id map for ThreatActivity
    # (RawActivity's provenance FK is to RawPersona, which is never deleted
    # here — see RawActivity's docstring — but the actor each persona
    # belongs to is only known once clustering below has actually run).
    raw_persona_id_by_key = {(p.username, p.platform): p.id for p in raw_personas}
    raw_personas_by_id = {p.id: p for p in raw_personas}
    actor_id_by_raw_persona_id: dict = {}

    persisted_actors: list[Actor] = []
    for cluster in clusters:
        label = " / ".join(sorted(cluster.usernames))
        actor = Actor(label=f"Actor: {label}", confidence_score=cluster.confidence)
        db.add(actor)
        db.flush()

        for persona_key in cluster.persona_keys:
            username, _platform = persona_key
            persona = personas_by_key[persona_key]

            raw_persona_id = raw_persona_id_by_key.get(persona_key)
            if raw_persona_id is not None:
                actor_id_by_raw_persona_id[raw_persona_id] = actor.id

            identifier = Identifier(
                actor_id=actor.id,
                identifier_type="username",
                value=username,
                source_platform=persona["platform"],
            )
            db.add(identifier)
            db.flush()

            if persona.get("wallet"):
                db.add(
                    Identifier(
                        actor_id=actor.id,
                        identifier_type="wallet",
                        value=persona["wallet"],
                        source_platform=persona["platform"],
                    )
                )
            if persona.get("pgp_key"):
                db.add(
                    Identifier(
                        actor_id=actor.id,
                        identifier_type="pgp_key",
                        value=persona["pgp_key"],
                        source_platform=persona["platform"],
                    )
                )
            if persona.get("sample_text"):
                db.add(
                    StyleProfile(
                        actor_id=actor.id,
                        identifier_id=identifier.id,
                        feature_vector=extract_features(persona["sample_text"]),
                        sample_count=1,
                    )
                )
            if persona.get("onion_address"):
                db.add(
                    InfraFinding(
                        actor_id=actor.id,
                        onion_address=persona["onion_address"],
                        finding_type="ssl_leak",
                        detail={"note": "matched via mock_leaky_service scan"},
                        severity=SEVERITY_BY_FINDING_TYPE["ssl_leak"],
                    )
                )

        for username_a, platform_a, username_b, platform_b, edge_type, weight in cluster.edges:
            db.add(
                AttributionEdge(
                    actor_id=actor.id,
                    username_a=username_a,
                    platform_a=platform_a,
                    username_b=username_b,
                    platform_b=platform_b,
                    edge_type=edge_type,
                    weight=weight,
                )
            )

        persisted_actors.append(actor)

    # Threat-activity classification — a SEPARATE analytical pipeline from
    # attribution above (see app.services.threat_categorization's module
    # docstring): reads RawActivity (real, individually-ingested listing/
    # post records, never deleted by this function), classifies each one
    # deterministically, and links only genuinely-classified results to the
    # actor that persona was just clustered into. Never touches
    # confidence_score/WEIGHTS. Unclassified activities are simply not
    # persisted — see ThreatActivity's docstring.
    for raw_activity in db.query(RawActivity).all():
        result = classify_activity(
            title=raw_activity.title,
            text=raw_activity.text,
            source_category=raw_activity.source_category,
        )
        if result is None:
            continue
        raw_persona = raw_personas_by_id.get(raw_activity.raw_persona_id)
        db.add(
            ThreatActivity(
                raw_activity_id=raw_activity.id,
                actor_id=actor_id_by_raw_persona_id.get(raw_activity.raw_persona_id),
                persona_username=raw_persona.username if raw_persona else "",
                source_platform=raw_activity.platform,
                source_record_id=raw_activity.source_record_id,
                title=raw_activity.title,
                observed_at=raw_activity.observed_at,
                category=result.category,
                classification_reason=result.reason,
                classification_method=result.method,
                classification_confidence=result.confidence,
            )
        )

    # Deterministic correlation against the four "live/feed" sources (Tor
    # Onionoo, both MISP feeds, HIBP) — see app.services.correlation. Runs
    # in the same session/transaction as everything above so a fresh infra
    # leak is checked against already-ingested external intel immediately,
    # not on some separate schedule. Deliberately does NOT touch
    # confidence/scoring — see that module's docstring.
    #
    # Explicit flush required: SessionLocal is autoflush=False (see
    # app/db/session.py), so without this, correlate_*'s queries (e.g.
    # _infra_lookup's db.query(InfraFinding).all()) would not see the very
    # last persona's/cluster's InfraFinding/Identifier rows added above,
    # which were only implicitly flushed by a *later* iteration's flush
    # calls — there is no later iteration for the last one. Currently
    # dormant (pipeline-created InfraFinding rows don't yet populate the
    # resolved_ip/subject_cn/san fields correlate_* keys on, so the gap
    # doesn't change today's output) but real and load-bearing the moment
    # that changes — see the autoflush=False class of bug this session
    # already hit once in scripts/ingest_evolution.py.
    db.flush()
    correlate_tor_relays(db)
    correlate_misp_indicators(db)
    correlate_hibp_breaches(db)

    # Real-world entity attribution (see app.services.entity_linkage) — must
    # run AFTER correlate_* above, since one of its two derivation paths
    # reads the CorrelationEvidence rows those calls just (re)created.
    derive_real_world_entities(db)

    db.commit()
    return persisted_actors
