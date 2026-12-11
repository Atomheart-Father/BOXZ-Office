import json
from pathlib import Path


MESSAGES = json.loads(Path(__file__).with_name("messages.json").read_text(encoding="utf-8"))


def delivery_messages(locale):
    return MESSAGES["en" if locale == "en" else "zh"]


def batch_text(conn, unit: str, refs, *, locale="zh") -> str:
    """Render the current actionable refs from the same Core snapshot used to select them."""
    refs = [ref for ref in (refs or ()) if isinstance(ref, str) and ref]
    copy = delivery_messages(locale)
    if not refs:
        return copy["empty_batch"] % unit
    marks = ",".join("?" * len(refs))
    from lib.mail import letter_fields
    from delivery.selection import FORMAL_KINDS, _kind_of, _meta

    rows = {r["letter_id"]: r for r in conn.execute(
        "SELECT l.letter_id, l.from_actor, l.subject, l.need, l.meta_json, s.category,"
        " s.content_override_json FROM letters l"
        " LEFT JOIN letter_states s ON s.letter_id=l.letter_id AND s.box=?"
        " WHERE l.letter_id IN (%s)" % marks, [unit, *refs]).fetchall()}
    lines = [copy["batch_header"] % (unit, len(refs))]
    fyi, owes_reply = 0, False
    for ref in refs:
        row = rows.get(ref)
        if row is None:
            lines.append(copy["unavailable_letter"] % ref)
            continue
        fields = letter_fields(row, row, ("subject", "need"))
        meta = _meta(row["meta_json"])
        if _kind_of(row, meta, fields["need"]) not in FORMAL_KINDS:
            fyi += 1
            continue
        need = fields["need"].strip()
        if meta.get("no_reply"):
            need = copy["no_reply_join"].join(filter(None, (need, copy["no_reply_need"])))
        elif not (meta.get("system") or meta.get("notice")):
            owes_reply = True
        lines.append(copy["letter"] % (ref, row["from_actor"], fields["subject"], need or copy["unspecified_need"]))
    if fyi:
        lines.append(copy["fyi_summary"] % fyi)
    # The reply hint rides only with mail that expects an answer; on notices it invites a pointless reply.
    lines.append(copy["read_instruction"] + (copy["reply_instruction"] if owes_reply else ""))
    return "\n".join(lines)


ROUND_SETTLE_RESULTS = ("accepted", "rejected", "unknown")
