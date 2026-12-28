"""Owner-scoped receipt decisions, independent of payment and price evidence."""

import hashlib
import json
import re
import unicodedata
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from app.catalogue import QUALIFIERS, variant_conflict
from app.errors import ConflictError
from app.models import TransactionDetail

Row = dict[str, Any]


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    anchor_id: UUID | None = None
    remember: bool = False
    anchor_revision: int | None = None
    new_product: str | None = Field(default=None, min_length=2, max_length=160, pattern=r"\S")
    reject: bool = False


def key(value: Any) -> str:
    return " ".join(unicodedata.normalize("NFC", str(value or "")).casefold().replace(chr(8217), chr(39)).split())


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def scope(t: Row) -> list[str]:
    return [key(t.get(k)) for k in ("merchant_name_raw", "purchase_channel", "provider_key", "source_type")]


def identity(i: Row) -> Row:
    return dict((i.get("field_provenance") or {}).get("identity") or {})


def identifier(i: Row) -> str:
    evidence = identity(i)
    if evidence.get("source") not in ("observed_receipt", "user_confirmed"):
        return ""
    ref = str(evidence.get("source_ref") or "")
    if re.fullmatch(r"sku:[A-Za-z0-9._-]{1,64}", ref):
        return ref
    if re.fullmatch(r"gtin:(?:[0-9]{8}|[0-9]{12,14})", ref):
        digits = ref[5:]
        if (
            len(set(digits)) > 1
            and sum(int(d) * (1 if n % 2 == 0 else 3) for n, d in enumerate(reversed(digits))) % 10 == 0
        ):
            return ref
    return ""


def pack(i: Row) -> str:
    v, u = i.get("package_value"), key(i.get("package_unit"))
    if not v or not u:
        return ""
    value = Decimal(str(v))
    if u in ("kg", "l"):
        value *= 1000
        u = {"kg": "g", "l": "ml"}[u]
    return f"{value.normalize():f} {u}"


def target(i: Row) -> str:
    return digest([i.get("variant_id"), i.get("product_identity_key"), pack(i), key(i.get("size_text"))])


MARKERS = QUALIFIERS | {
    "fairtrade",
    "multigrain",
    "sandwich",
    "pomegranate",
    "pear",
    "apple",
    "banana",
    "medium",
    "large",
    "lactosefree",
    "diesel",
    "unleaded",
    "87",
    "89",
    "91",
    "93",
}


def markers(row: Row) -> set[str]:
    text = " ".join(key(row.get(k)) for k in ("raw_name", "normalized_name", "size_text"))
    tokens = {w.removesuffix("s") for w in re.findall(r"\w+", text)}
    return (tokens & MARKERS) | set(re.findall(r"\d+(?:\.\d+)?%|\d+\s*[x×](?=\s*\d)", text))


TRUSTED = {"observed_receipt", "user_confirmed"}


def source(i: Row, field: str) -> str:
    return str(((i.get("field_provenance") or {}).get(field) or {}).get("source", "unknown"))


def units(value: Any, unit: Any) -> tuple[Decimal, str]:
    amount = Decimal(str(value))
    name = key(unit)
    return (amount * 1000, {"kg": "g", "l": "ml"}[name]) if name in ("kg", "l") else (amount, name)


def conflicting_measurement(i: Row, a: Row) -> bool:
    # A scale observation alone is variable. Compare to a labelled fixed pack
    # only when both describe the same dimension of a packaged purchase.
    if not pack(a):
        return False
    amount, unit = units(a["package_value"], a["package_unit"])
    if unit not in {"ml", "g", "each", "ct"}:
        return False
    for r in (i, a):
        if r.get("measured_value") is not None and r.get("measured_unit"):
            measured, dimension = units(r["measured_value"], r["measured_unit"])
            if dimension == unit:
                count = (
                    Decimal(str(r.get("quantity") or 1))
                    if key(r.get("unit")) in ("", "each", "ea", "ct", "pack")
                    else Decimal(1)
                )
                if measured != amount * count:
                    return True
            elif {dimension, unit} == {"g", "ml"}:
                return True
        for field in ("raw_name", "size_text", "normalized_name"):
            for n, v, u in re.findall(
                r"(?<![\d.])(?:(\d+)\s*[x\u00d7]\s*)?(\d+(?:\.\d+)?)\s*(ml|l|kg|g)\b", key(r.get(field))
            ):
                size, dim = units(v, u)
                if dim == unit and (
                    size != amount
                    or (
                        n
                        and int(n) > 1
                        and not re.search(rf"\b{n}\s*[x\u00d7]", key(a.get("size_text") or a.get("raw_name")))
                    )
                ):
                    return True
    return False


def compatible(i: Row, a: Row) -> bool:
    if conflicting_measurement(i, a):
        return False
    if markers(i) - markers(a):
        return False
    if any(
        i.get(k) and a.get(k) and key(i[k]) != key(a[k])
        for k in (
            "brand",
            "product_type_key",
            "variant_id",
            "product_identity_key",
            "measured_unit",
            "unit",
            "size_text",
        )
    ):
        return False
    if (
        i.get("normalized_name")
        and a.get("normalized_name")
        and (key(i["normalized_name"]) != key(a["normalized_name"]))
    ):
        return False
    if pack(i) and pack(a) and pack(i) != pack(a):
        return False
    if (
        identifier(i)
        and identifier(a)
        and identifier(i).split(":")[0] == identifier(a).split(":")[0]
        and identifier(i) != identifier(a)
    ):
        return False
    if a.get("decision") and a.get("identifier") and identifier(i) and a["identifier"] != identifier(i):
        return False
    return not (
        variant_conflict(i)
        or variant_conflict(a)
        or variant_conflict({**a, "raw_name": i.get("raw_name"), "variant_name": i.get("normalized_name")})
    )


def resolve(i: Row, history: list[Row]) -> Row:
    raw = key(i.get("raw_name"))
    code = identifier(i)
    options: dict[str, Row] = {}
    rivals = set()
    blocked = False
    for a in history:
        same = bool(raw and raw == key(a.get("alias") or a.get("raw_name")))
        exact = bool(code and code == (a.get("identifier") or identifier(a)))
        if not (same or exact or (raw and raw == key(a.get("normalized_name")))):
            continue
        if a.get("challenge"):
            if a.get("rival") and not (pack(i) and pack(a) and pack(i) != pack(a)):
                blocked = True
            continue
        ref = target(a)
        if not (pack(i) and pack(a) and pack(i) != pack(a) and source(i, "package_size") in TRUSTED):
            rivals.add(ref)
        if not compatible(i, a) or (code and a.get("identifier") and code != a["identifier"]):
            continue
        learned = a.get("decision") in ("remember", "restore")
        # Raw wording plus a reviewed rule can stand on its own. Expanded
        # model fields cannot confirm the mapping that supplied them.
        supported = all(
            source(i, f) not in {"historical_inference", "estimate", "external_match"}
            for f in ("identity", "brand", "product_type", "measured_value", "package_count")
        )
        supported = supported and not (markers(i) - markers(a))
        if i.get("measured_value") and source(i, "measured_value") not in TRUSTED:
            supported = False
        if i.get("quantity") and Decimal(str(i["quantity"])) > 1 and source(i, "package_count") not in TRUSTED:
            supported = False
        proof = (i.get("field_provenance") or {}).get("package_size", {}).get("source")
        anchor_proof = (a.get("field_provenance") or {}).get("package_size", {}).get("source")
        complete = bool(
            pack(i)
            and pack(i) == pack(a)
            and proof in ("observed_receipt", "user_confirmed")
            and anchor_proof in ("observed_receipt", "user_confirmed")
        )
        rank = (
            0
            if learned and exact and supported and (not pack(a) or complete)
            else 1
            if (
                learned
                and same
                and complete
                and supported
                and not a.get("identifier")
                and not identity(i).get("source_ref")
                and bool(a.get("product_identity_key") or a.get("variant_id"))
            )
            else 2
        )
        label = " · ".join(str(v) for v in (a.get("brand"), a.get("normalized_name") or a["raw_name"], pack(a)) if v)
        option = dict(
            anchor_id=str(a["id"]),
            label=label,
            anchor_revision=a.get("evidence_revision"),
            rank=rank,
            target=ref,
            missing=[
                name
                for name in ("brand", "product_type_key", "package_value", "unit")
                if a.get(name) and not i.get(name)
            ],
            basis=["identifier", "remembered store rule", "history"][rank],
        )
        if ref not in options or rank < options[ref]["rank"]:
            options[ref] = option
    ordered = sorted(options.values(), key=lambda x: (x["rank"], x["label"], x["target"]))
    state = "unknown"
    if len(ordered) > 1:
        state = "ambiguous"
    elif ordered:
        state = "strong" if ordered[0]["rank"] < 2 and len(rivals) == 1 and not blocked else "suggested"
    elif rivals:
        state = "conflicting"
    return dict(
        item_id=str(i["id"]),
        raw=i.get("raw_name"),
        state=state,
        proposed=ordered[0] if state == "strong" else None,
        options=ordered[:4],
        reason={
            "strong": "Unique reviewed match",
            "suggested": "Check product and pack",
            "ambiguous": "Which product or size?",
            "unknown": "No supported match",
            "conflicting": "Evidence conflicts",
        }[state],
    )


def candidates(conn: Any, owner: UUID, store: list[str], lock: bool = False) -> list[Row]:
    if not store[0] or store[0] in {"unknown", "n/a", "unidentified"}:
        return []
    if lock:
        conn.execute("select pg_advisory_xact_lock(hashtextextended(%s,42))", (str(owner),))
    rows = conn.execute(
        """
        select i.id,i.raw_name,i.normalized_name,i.brand,i.product_type_key,i.product_identity_key,
        i.variant_id,i.concept_id,i.quantity,i.measured_value,pv.size_text,i.package_value,i.package_unit,i.measured_unit,i.unit,i.field_provenance,
        i.evidence_revision,t.merchant_name_raw,t.purchase_channel,t.provider_key,t.source_type,
        t.updated_at, i.transaction_id
        from transaction_items i join transactions t on t.id=i.transaction_id and t.user_id=i.user_id
        left join product_variants pv on pv.id=i.variant_id
        where i.user_id=%s and t.status='confirmed' and t.transaction_type='expense'
        and i.item_role='purchase' and t.purchase_channel=%s and t.source_type=%s
        and coalesce((select d.decision from product_review_decisions d
                      where d.user_id=i.user_id and d.item_id=i.id and d.issue_key='product_data'
                      and d.evidence_revision=i.evidence_revision
                      order by d.created_at desc,d.id desc limit 1), 'confirmed')='confirmed'
        and lower(coalesce(t.provider_key,''))=%s
        and lower(trim(regexp_replace(replace(normalize(t.merchant_name_raw, NFC), chr(8217), chr(39)),
            '[[:space:]]+',' ','g')))=lower(%s)
        order by i.id
    """
        + (" for share of i,t" if lock else ""),
        (owner, store[1], store[3], store[2], store[0]),
    ).fetchall()
    by_id = {r["id"]: r for r in rows if scope(r) == store}
    result = [
        r
        for r in by_id.values()
        if (
            identity(r).get("source") == "user_confirmed"
            and (r["product_identity_key"] or r["variant_id"])
            and not str(identity(r).get("source_ref") or "").startswith("choice:")
            and not variant_conflict(r)
        )
    ]
    # Independent printed evidence can challenge a remembered spelling even
    # before an owner has identified the competing product.
    result.extend(
        {**r, "challenge": True}
        for r in by_id.values()
        if identity(r).get("source") != "user_confirmed"
        and not str(identity(r).get("source_ref") or "").startswith("choice:")
        and any(source(r, f) in TRUSTED for f in ("package_size", "brand", "product_type", "identity"))
    )
    events = conn.execute(
        """
        select c.* from receipt_choices c where user_id=%s and scope=%s
        and not exists(select from receipt_choices n where n.user_id=c.user_id and n.predecessor=c.id)
        order by c.id
    """,
        (owner, Jsonb(store)),
    ).fetchall()
    for e in events:
        a = by_id.get(e["anchor_id"])
        observation = by_id.get(e["item_id"])
        if (
            a
            and observation
            and a["evidence_revision"] == e["anchor_revision"]
            and observation["evidence_revision"] == e["evidence_revision"]
            and target(a) == e["target"]
            and identity(a).get("source") == "user_confirmed"
            and observation["raw_name"] == e["raw_name"]
            and e["decision"] in ("remember", "restore", "once")
        ):
            result.append(
                {
                    **a,
                    "alias": e["raw_name"],
                    "identifier": e["identifier"],
                    "decision": e["decision"],
                    "event": e["id"],
                }
            )
    for challenger in result:
        if challenger.get("challenge"):
            for rule in result:
                if (
                    rule.get("decision") in ("remember", "restore")
                    and key(rule["alias"]) == key(challenger["raw_name"])
                    and not compatible(challenger, rule)
                ):
                    challenger["rival"] = True
    return result


def owner_lock(conn: Any, owner: UUID) -> None:
    conn.execute("select pg_advisory_xact_lock(hashtextextended(%s,42))", (str(owner),))


def progress(conn: Any, owner: UUID, tx: UUID) -> Row:
    return dict(
        conn.execute(
            """
        select evidence,answers,version,approval_hash from receipt_review_progress
        where user_id=%s and transaction_id=%s
    """,
            (owner, tx),
        ).fetchone()
        or {}
    )


def preview(conn: Any, owner: UUID, t: TransactionDetail, lock: bool = False, context: Row | None = None) -> Row:
    data = t.model_dump(mode="json", exclude={"validation_issues"})
    history = candidates(conn, owner, scope(data), lock) if t.items else []
    anchors = {str(a["id"]): a for a in history if not a.get("decision") and not a.get("challenge")}
    state = progress(conn, owner, t.id)
    labels = {key(i.get("raw_name")) for i in data["items"]} - {""}
    codes = {identifier(i) for i in data["items"]} - {""}
    history = [
        a
        for a in history
        if key(a.get("alias") or a.get("raw_name")) in labels
        or key(a.get("normalized_name")) in labels
        or (a.get("identifier") or identifier(a)) in codes
    ]
    lines = [resolve(i, history) for i in data["items"] if i["item_role"] == "purchase"]
    evidence = digest(
        [owner, {k: v for k, v in data.items() if k not in ("updated_at", "reconciliation_delta_amount")}, history]
    )
    warnings = [(v.code, v.metadata) for v in t.validation_issues if v.severity == "warning"]
    saved = state.get("answers", []) if state.get("evidence") == evidence else []
    saved = [
        c
        for c in saved
        if not c.get("anchor_id")
        or (c["anchor_id"] in anchors and anchors[c["anchor_id"]]["evidence_revision"] == c["anchor_revision"])
    ]
    if context is not None:
        context.update(anchors=anchors, evidence=evidence)
    return {
        "token": digest([evidence, t.updated_at, warnings, state.get("version", 0)]),
        "answers": saved,
        "catalogue": [
            dict(
                anchor_id=k,
                anchor_revision=a["evidence_revision"],
                label=" / ".join(
                    str(x) for x in (a.get("brand"), a.get("normalized_name") or a["raw_name"], pack(a)) if x
                ),
            )
            for k, a in anchors.items()
        ],
        "matched_count": sum(line["state"] == "strong" for line in lines),
        "lines": lines,
        "clean": bool(lines)
        and not saved
        and len(lines) == len(t.items)
        and all(line["state"] == "strong" for line in lines)
        and all(i.taxonomy_node_key != "unclassified.needs_review" for i in t.items),
    }


def record(conn: Any, owner: UUID, t: TransactionDetail, review: Row, choices: list[Choice]) -> None:
    by_id = {str(c.item_id): c for c in choices}
    lines = {line["item_id"]: line for line in review["lines"]}
    if len(by_id) != len(choices) or by_id.keys() - lines.keys():
        raise ConflictError("Review each current line only once")
    data = t.model_dump(mode="json")
    for i in data["items"]:
        line = lines.get(i["id"])
        if not line:
            continue
        c = by_id.get(i["id"])
        anchor = str(c.anchor_id) if c and c.anchor_id else None
        selected = next((o for o in line["options"] if o["anchor_id"] == anchor), None) if c else line["proposed"]
        selected = line.get("accepted", selected)
        if not c and not selected:
            continue
        if (anchor and not selected) or (c and c.remember and not (selected and scope(data)[0] and key(i["raw_name"]))):
            raise ConflictError("Invalid product choice")
        action = "inferred" if not c else "remember" if c.remember else "once" if selected else "unknown"
        conn.execute(
            """
            insert into receipt_choices(user_id,item_id,evidence_revision,anchor_id,anchor_revision,
            scope,raw_name,lookup_key,identifier,target,decision,preview)
            values (%s,%s,%s,%s,(select evidence_revision from transaction_items where user_id=%s and id=%s),
            %s,%s,%s,%s,%s,%s,%s)
        """,
            (
                owner,
                i["id"],
                i["evidence_revision"],
                selected and selected["anchor_id"],
                owner,
                selected and selected["anchor_id"],
                Jsonb(scope(data)),
                i["raw_name"] or "",
                key(i["raw_name"]),
                line.get("printed_identifier", identifier(i)),
                selected and selected["target"],
                action,
                review["token"],
            ),
        )


class MemoryChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: UUID
    event_id: UUID
    decision: Literal["forget", "restore"]


def change_memory(conn: Any, owner: UUID, request: MemoryChange) -> bool:
    """Append a reversal against one exact event. Never rewrite another observation."""
    conn.execute("select pg_advisory_xact_lock(hashtextextended(%s,42))", (str(owner),))
    previous = conn.execute(
        """
        select predecessor,decision from receipt_choices where user_id=%s and id=%s
    """,
        (owner, request.operation_id),
    ).fetchone()
    if previous:
        if previous["predecessor"] != request.event_id or previous["decision"] != request.decision:
            raise ConflictError("Operation already used")
        return True
    change = conn.execute(
        """
        insert into receipt_choices(id,user_id,item_id,evidence_revision,anchor_id,anchor_revision,
           scope,raw_name,lookup_key,identifier,target,decision,preview,predecessor)
        select %s,c.user_id,c.item_id,c.evidence_revision,c.anchor_id,c.anchor_revision,c.scope,
           c.raw_name,c.lookup_key,c.identifier,c.target,%s,%s,c.id
        from receipt_choices c where c.user_id=%s and c.id=%s
           and c.decision=any(%s) and not exists(
               select from receipt_choices n where n.user_id=c.user_id and n.predecessor=c.id)
    """,
        (
            request.operation_id,
            request.decision,
            str(request.operation_id),
            owner,
            request.event_id,
            ["remember", "restore"] if request.decision == "forget" else ["forget"],
        ),
    )
    if not change.rowcount:
        raise ConflictError("Review the latest store decision")
    return False


def dependent_reviews(conn: Any, owner: UUID, rows: list[Row]) -> set[Any]:
    inferred = {
        r["id"]: r
        for r in rows
        if identity(r).get("source") == "historical_inference"
        and str(identity(r).get("source_ref") or "").startswith("choice:")
    }
    if not inferred:
        return set()
    events = conn.execute(
        """
        select c.item_id,c.scope,c.target,c.identifier,c.evidence_revision from receipt_choices c
        where c.user_id=%s and c.decision='inferred' and c.item_id=any(%s)
    """,
        (owner, list(inferred)),
    ).fetchall()
    stores: dict[tuple[str, ...], list[Row]] = {}
    affected = set()
    for event in events:
        item = inferred[event["item_id"]]
        store = tuple(event["scope"])
        if store not in stores:
            stores[store] = candidates(conn, owner, list(store))
        if list(store) != scope(item) or not still_supported(item, event, stores[store]):
            affected.add(item["id"])
    return affected


def still_supported(item: Row, event: Row, history: list[Row]) -> bool:
    # Never use the past inference itself to settle a collision.
    masked = dict(item)
    masked.update(product_identity_key=None, variant_id=None, normalized_name=None)
    proofs = dict(item["field_provenance"])
    for field, column in (("brand", "brand"), ("product_type", "product_type_key")):
        if source(item, field) not in TRUSTED:
            masked[column] = None
            proofs.pop(field, None)
    proofs["identity"] = {"source": "observed_receipt", "source_ref": event["identifier"]}
    masked["field_provenance"] = proofs
    match = resolve(masked, history)["proposed"]
    return bool(match and match["target"] == event["target"])


def inspect_memory(conn: Any, owner: UUID, t: TransactionDetail) -> Row:
    events = conn.execute(
        """
        select c.id,c.item_id,c.decision,c.anchor_id,c.raw_name,c.created_at,c.scope,c.target,c.identifier
        from receipt_choices c where c.user_id=%s and c.item_id=any(%s)
        and not exists(select from receipt_choices n where n.user_id=c.user_id and n.predecessor=c.id)
        order by c.created_at,c.id
    """,
        (owner, [i.id for i in t.items]),
    ).fetchall()
    history = candidates(conn, owner, scope(t.model_dump(mode="json"))) if events else []
    lines = {i.id: i for i in t.items}
    for event in events:
        if event["decision"] == "inferred":
            event["needs_review"] = not still_supported(lines[event["item_id"]].model_dump(mode="json"), event, history)
    return {"events": events}


def prepare(t: TransactionDetail, review: Row, context: Row, choices: list[Choice]) -> list[Row]:
    lines = {line["item_id"]: line for line in review["lines"]}
    items = {str(i.id): i.model_dump(mode="json") for i in t.items}
    seen = set()
    answers = []
    for c in choices:
        k = str(c.item_id)
        if (
            k in seen
            or k not in lines
            or (c.anchor_id and c.new_product)
            or (c.reject and (c.anchor_id or c.new_product or c.remember))
        ):
            raise ConflictError("Invalid or repeated receipt decision")
        seen.add(k)
        i = items[k]
        if c.remember and (
            not key(t.merchant_name_raw) or not key(i["raw_name"]) or not (c.anchor_id or c.new_product)
        ):
            raise ConflictError("Remember requires a retailer, wording and reviewed product")
        answer = c.model_dump(mode="json")
        if c.anchor_id:
            anchor = context["anchors"].get(str(c.anchor_id))
            offered = next((o for o in lines[k]["options"] if o["anchor_id"] == str(c.anchor_id)), None)
            expected = c.anchor_revision if c.anchor_revision is not None else (offered or {}).get("anchor_revision")
            if not anchor or anchor["evidence_revision"] != expected or not compatible(i, anchor):
                raise ConflictError("Review this product and its current pack again")
            answer["anchor_revision"] = expected
        if c.new_product and (
            not key(c.new_product)
            or variant_conflict({**i, "variant_name": c.new_product})
            or conflicting_measurement(i, i)
        ):
            raise ConflictError("Check the new product against the printed line")
        answers.append(answer)
    return answers


def persist(conn: Any, owner: UUID, tx: UUID, context: Row, answers: list[Row], approval: str | None = None) -> None:
    result = conn.execute(
        """
        insert into receipt_review_progress(user_id,transaction_id,evidence,answers,approval_hash)
        values (%s,%s,%s,%s,%s)
        on conflict(user_id,transaction_id) do update set evidence=excluded.evidence,
        answers=excluded.answers,approval_hash=excluded.approval_hash,version=receipt_review_progress.version+1
        where receipt_review_progress.approval_hash is null
    """,
        (owner, tx, context["evidence"], Jsonb(answers), approval),
    )
    if not result.rowcount:
        raise ConflictError("Receipt decisions were already committed")


def apply_products(
    conn: Any, owner: UUID, t: TransactionDetail, review: Row, context: Row, choices: list[Choice]
) -> None:
    """Materialize identity only. Never copy a price, amount, quantity or measurement."""
    answers = {str(c.item_id): c for c in choices}
    items = {str(i.id): i.model_dump(mode="json") for i in t.items}
    for line in review["lines"]:
        i = items[line["item_id"]]
        c = answers.get(i["id"])
        selected = line["proposed"] if not c else None
        if not c and not selected:
            continue
        creating = bool(c and c.new_product)
        anchor_id = str(c.anchor_id) if c and c.anchor_id else (selected or {}).get("anchor_id")
        a = context["anchors"].get(anchor_id) if anchor_id else None
        if anchor_id and not a:
            raise ConflictError("The selected anchor is no longer available")
        if creating and c:
            a = {
                **i,
                "normalized_name": c.new_product,
                "product_identity_key": "reviewed-" + digest([owner, i["id"]])[:32],
            }
        provenance = dict(i["field_provenance"])
        evidence = "user_confirmed" if c and a else "historical_inference" if a else "unknown"
        name = (a.get("normalized_name") or a.get("raw_name")) if a else None
        provenance["identity"] = {
            "source": evidence,
            "source_ref": "reviewed:" + i["id"]
            if creating
            else "choice:" + str(anchor_id or ("rejected" if c and c.reject else "unknown")),
            "source_text": str(name)[:500] if name else None,
        }
        if a and not creating:
            for f, column in (("brand", "brand"), ("product_type", "product_type_key")):
                if a.get(column) and source(i, f) not in TRUSTED:
                    provenance[f] = {"source": evidence, "source_ref": "choice:" + str(a["id"])}
        updated = conn.execute(
            """
            update transaction_items set product_identity_key=%s,variant_id=%s,concept_id=%s,
              normalized_name=coalesce(%s,normalized_name),brand=coalesce(%s,brand),
              product_type_key=coalesce(%s,product_type_key),field_provenance=%s
            where user_id=%s and transaction_id=%s and id=%s and evidence_revision=%s
        """,
            (
                (a or {}).get("product_identity_key"),
                (a or {}).get("variant_id"),
                (a or {}).get("concept_id"),
                name,
                (a or {}).get("brand"),
                (a or {}).get("product_type_key"),
                Jsonb(provenance),
                owner,
                t.id,
                i["id"],
                i["evidence_revision"],
            ),
        )
        if updated.rowcount != 1:
            raise ConflictError("Receipt line changed during review")
        if a and c:
            line["accepted"] = {"anchor_id": str(a["id"]), "target": target(a)}
        line["printed_identifier"] = identifier(i)
