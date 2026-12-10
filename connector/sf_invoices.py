"""Odoo -> Salesforce: posted customer invoice PDFs on the opportunity (write-back phase 2, docs/field-mapping.md §5.2).

Each posted customer invoice linked to a synced order is attached to that order's opportunity as a classic
Attachment named "<invoice number>.pdf" ("/" replaced by "-"), the mechanism and naming Celigo used. An invoice
that spans two orders is attached to each opportunity once. A credit note (out_refund) follows
SF_INVOICE_PDF_REFUNDS (default false).

Ownership (19.0.1.8.17): the connector replaces only a file it created. The Salesforce Attachment Id of each file it
uploads is recorded on the invoice, per opportunity (sf_pdf_attachment_ids). A same-name file whose Id is not recorded
is someone else's (a NetSuite or Celigo file): it is left untouched, an ERROR is logged, and it counts as failed. Nothing
is ever deleted.

Lock (19.0.1.8.17): an invoice is locked once Odoo has saved a PDF from a Send (invoice_pdf_report_id, set only by the
send pipeline, whether the send was an email or manual; Print does not set it, nor does this connector) or its
payment_state is anything other than not_paid. A locked invoice's file is never replaced. A locked invoice whose file is missing is
re-attached only when its PDF is the same as the one last sent. --refresh-pdfs does not bypass the lock.

Idempotent. An invoice whose PDF was sent since its last change, with the same render key (the sf_connector version,
the report and the company's invoice settings, see account.move sf_render_keys), and whose file is still on every
opportunity, is skipped without rendering. The render key is checked before anything else, and each render prints its
reason (render_reason). The checksum is that of the PDF with its render time blanked (pdf_checksum.py), so two renders
of the same content are equal. refresh (--refresh-pdfs, with --opportunity) renders the invoice and replaces its own file,
unless the lock applies.

Gate: SF_INVOICE_PDF, plus the sandbox guard (sf_client.check_org). It does not need SF_WRITEBACK. Its only Salesforce
writes are Attachment records (POST new, PATCH the body of our own file). It never writes an Opportunity, an
OpportunityLineItem or any Odoo_* field, whatever SF_WRITEBACK is. --dry-run prints what would be done and writes
nothing. Does not raise: the Odoo side is already done.
"""
import base64
import json
from collections import Counter
from datetime import datetime, timedelta, timezone

from . import config
from .odoo_client import OdooError, m2o_id
from .sf_client import SalesforceError, check_org

INVOICE_TYPES = ("out_invoice", "out_refund")
MOVE_FIELDS = ["id", "name", "move_type", "state", "write_date", "sf_pdf_checksum", "sf_pdf_sent_at",
               "sf_pdf_render_key", "sf_pdf_attachment_ids", "invoice_pdf_report_id", "payment_state",
               "reversed_entry_id"]
ID_BATCH = 500
OPP_BATCH = 150
# An invoice changed after it was sent is one whose write_date is later than sf_pdf_sent_at. Recording the send
# is itself a write, so write_date may be a few seconds after sf_pdf_sent_at. Allow this much before it counts.
SENT_TOLERANCE = timedelta(seconds=60)
STAMP = "%Y-%m-%d %H:%M:%S"


def attachment_name(invoice_name):
    """The Salesforce attachment name for an invoice: "<invoice number>.pdf", "/" replaced by "-"."""
    return f"{(invoice_name or '').replace('/', '-')}.pdf"


def _batches(items, size):
    items = list(items)
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _quote(value):
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _parse(stamp):
    return datetime.strptime(stamp, STAMP).replace(tzinfo=timezone.utc) if stamp else None


def _sent_since_change(move):
    """True when the PDF was recorded after the invoice last changed (so it need not be rendered again)."""
    sent, changed = _parse(move.get("sf_pdf_sent_at")), _parse(move.get("write_date"))
    return bool(sent and changed and changed <= sent + SENT_TOLERANCE)


def invoice_source(move):
    """Which PDF this invoice's Salesforce copy follows (19.0.1.8.19):
    "saved": Odoo saved a PDF from a Send (invoice_pdf_report_id). The customer was sent that PDF, so the connector uploads
             exactly that PDF, and replaces the Salesforce copy only when the saved PDF changes (a reset to draft, a
             correction, a new send).
    "paid": the payment state is anything other than not_paid, and no PDF was sent. The Salesforce copy is frozen at what
            is there when the invoice becomes paid (the first upload, if nothing was there): never replaced while paid.
    "render": neither. The connector renders the invoice, and replaces the copy when the render key or the content changes.
    """
    if move.get("invoice_pdf_report_id"):
        return "saved"
    if (move.get("payment_state") or "not_paid") != "not_paid":
        return "paid"
    return "render"


def attachment_map(move):
    """{opportunity Id: Attachment Id} of the files this connector created. An unreadable value counts as empty, so
    nothing is taken as ours by mistake."""
    try:
        data = json.loads(move.get("sf_pdf_attachment_ids") or "{}")
    except (TypeError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def opportunity_state(rows, recorded_id):
    """What is on one opportunity under this invoice's name. ("present", row): the file we recorded is there.
    ("foreign", row): a same-name file exists, but it is not ours. ("missing", None): there is no such file."""
    for row in rows:
        if recorded_id and row["Id"] == recorded_id:
            return "present", row
    if rows:
        return "foreign", rows[0]
    return "missing", None


def render_reason(move, key, on_every_opportunity, refresh=False):
    """Why the PDF is rendered (and sent) again, or None when it was sent with these settings and is unchanged.

    The render key is checked first: it covers the installed sf_connector version, the report and the company's invoice
    settings, so a change to any of them renders every invoice again, whatever the invoice's own dates say. Then the
    send must be recorded after the invoice last changed, and our file must be on every opportunity (on_every_opportunity
    is True only when each recorded file is there). refresh always renders."""
    if refresh:
        return "re-render requested (--refresh-pdfs)"
    if not key:
        return "Odoo gave no render key"
    recorded = move.get("sf_pdf_render_key") or ""
    if not recorded:
        return "no send recorded with the current settings"
    if recorded != key:
        return "module version or company invoice settings changed since the last send"
    if not _sent_since_change(move):
        return "changed (or never sent) since the last send"
    if not on_every_opportunity:
        return "not on every opportunity yet"
    return None


def render_keys(odoo, move_ids):
    """{invoice id (as text): render key} for the invoices. Odoo returns the keys as JSON, so the ids are text."""
    keys = {}
    for chunk in _batches(sorted(move_ids), ID_BATCH):
        keys.update(odoo.call("account.move", "sf_render_keys", ids=chunk) or {})
    return {str(k): v for k, v in keys.items()}


def invoice_targets(odoo, opportunity=None, refunds=True):
    """Posted customer invoices linked to synced orders: {invoice id: {"move": row, "opps": {opportunity Ids}}}.
    The link is invoice line -> sale line -> order -> sf_opportunity_id. An invoice on two orders maps to two
    opportunities. opportunity: only that opportunity. refunds False: credit notes are left out."""
    orders = odoo.search_read("sale.order", [("sf_opportunity_id", "!=", False)], ["id", "sf_opportunity_id"])
    order_opp = {o["id"]: o["sf_opportunity_id"] for o in orders
                 if not opportunity or o["sf_opportunity_id"] == opportunity}
    line_opp = {}
    for chunk in _batches(list(order_opp), ID_BATCH):
        for line in odoo.search_read("sale.order.line", [("order_id", "in", chunk)], ["id", "order_id"]):
            line_opp[line["id"]] = order_opp[m2o_id(line["order_id"])]
    linked = {}
    for chunk in _batches(list(line_opp), ID_BATCH):
        for inv_line in odoo.search_read("account.move.line", [("sale_line_ids", "in", chunk)],
                                         ["move_id", "sale_line_ids"]):
            move_id = m2o_id(inv_line["move_id"])
            for sale_line in inv_line["sale_line_ids"] or []:
                if sale_line in line_opp:
                    linked.setdefault(move_id, set()).add(line_opp[sale_line])
    types = list(INVOICE_TYPES) if refunds else ["out_invoice"]
    targets = {}
    for chunk in _batches(list(linked), ID_BATCH):
        for move in odoo.search_read("account.move", [("id", "in", chunk), ("state", "=", "posted"),
                                                      ("move_type", "in", types)], MOVE_FIELDS):
            targets[move["id"]] = {"move": move, "opps": linked[move["id"]]}
    if refunds:
        # A credit note with no sale line of its own (Reverse copies the lines, so this is a manual one) follows the
        # invoice it reverses (reversed_entry_id), when that invoice is on an opportunity.
        for chunk in _batches(list(linked), ID_BATCH):
            for refund in odoo.search_read("account.move", [("reversed_entry_id", "in", chunk),
                                                            ("move_type", "=", "out_refund"), ("state", "=", "posted")],
                                           MOVE_FIELDS):
                original = m2o_id(refund["reversed_entry_id"])
                if refund["id"] not in targets and original in linked:
                    targets[refund["id"]] = {"move": refund, "opps": linked[original]}
    return targets


def refunds_without_opportunity(odoo, targets):
    """Posted credit notes that are not targets: no sale line and no reversed invoice on an opportunity. They are skipped
    and reported as "no opportunity", not failed."""
    rows = odoo.search_read("account.move", [("move_type", "=", "out_refund"), ("state", "=", "posted")], MOVE_FIELDS)
    return [row for row in rows if row["id"] not in targets]


def existing_attachments(sf, opp_ids):
    """Attachments already on the opportunities: (opportunity Id, Name) -> [Attachment rows]."""
    found = {}
    for chunk in _batches(sorted(opp_ids), OPP_BATCH):
        ids = ", ".join(_quote(i) for i in chunk)
        for row in sf.query(f"SELECT Id, ParentId, Name, BodyLength FROM Attachment WHERE ParentId IN ({ids})"):
            found.setdefault((row["ParentId"], row["Name"]), []).append(row)
    return found


def _now():
    return datetime.now(timezone.utc).strftime(STAMP)


def fetch_saved(odoo, move_id, with_pdf):
    """Odoo's saved send PDF for one invoice: {id, name, filename, checksum, pdf_base64 when with_pdf}, or None when the
    invoice has none. Nothing is rendered."""
    rows = odoo.call("account.move", "sf_saved_pdf", ids=[move_id], with_pdf=with_pdf) or []
    return rows[0] if rows else None


def write_invoice_pdfs(sf, odoo, dry_run, opportunity=None, refresh=False):
    """Attach the posted customer invoices of synced orders to their opportunities. Prints one line per
    invoice and opportunity and a summary. Returns the number of records that failed (0 if the step was off).

    Per invoice (invoice_source): a sent invoice uploads Odoo's saved send PDF and replaces the Salesforce copy only
    when that PDF changes; a paid invoice that was not sent is frozen; any other invoice is rendered as before.
    refresh: render the invoices again and replace our own files, even when the stored send looks current. Only for one
    opportunity (the caller checks; this refuses the rest too). It does not apply to sent or paid invoices."""
    if not config.SF_INVOICE_PDF:
        print("Invoice PDFs off (SF_INVOICE_PDF is not true): nothing attached")
        return 0
    if refresh and not opportunity:
        print("ERROR --refresh-pdfs needs --opportunity: nothing re-rendered")
        return 1
    counts = Counter()
    failed = []
    try:
        check_org(sf, dry_run, log=False)
        targets = invoice_targets(odoo, opportunity, config.SF_INVOICE_PDF_REFUNDS)
        no_opportunity = [] if opportunity or not config.SF_INVOICE_PDF_REFUNDS \
            else refunds_without_opportunity(odoo, targets)
        attachments = existing_attachments(sf, {opp for t in targets.values() for opp in t["opps"]})
        keys = render_keys(odoo, targets)
    except (SalesforceError, OdooError) as err:
        print(f"Invoice PDFs stopped: {err}")
        return 0

    for row in no_opportunity:
        counts["no_opportunity"] += 1
        print(f"no opportunity {attachment_name(row['name'])}: skipped (no sale line and no reversed invoice on an "
              f"opportunity)")

    prefix = "[dry-run] would " if dry_run else ""
    for move_id in sorted(targets):
        move, opps = targets[move_id]["move"], sorted(targets[move_id]["opps"])
        name = attachment_name(move["name"])
        key = keys.get(str(move_id))
        ours = attachment_map(move)
        states = {opp: opportunity_state(attachments.get((opp, name), []), ours.get(opp)) for opp in opps}
        source = invoice_source(move)
        payment = move.get("payment_state") or "not_paid"
        note = "sent (Odoo saved a PDF from a Send)" if source == "saved" else f"payment state {payment}"

        # A same-name file that is not ours is never touched.
        for opp in opps:
            state, row = states[opp]
            if state == "foreign":
                counts["failed"] += 1
                message = (f"ERROR attachment {row['Id']} named {name} is not ours (no recorded Id for this opportunity); "
                           f"left untouched")
                failed.append((opp, move["name"], message))
                print(f"{message} ({move['name']} on {opp})")

        if all(s == "foreign" for s, _ in states.values()):
            continue  # nothing this connector may touch: no render, no upload
        all_present = all(s == "present" for s, _ in states.values())
        recorded = move.get("sf_pdf_checksum")

        if source == "paid":
            # Frozen: present files stay as they are. Only a missing file is looked at, and only when it can be
            # re-attached with the content last recorded (or, when nothing was ever recorded, uploaded once).
            missing = [opp for opp in opps if states[opp][0] == "missing"]
            for opp in opps:
                if states[opp][0] == "present":
                    counts["locked"] += 1
                    print(f"locked {name} on {opp} ({note}): not replaced")
            if not missing:
                continue

        if source == "saved":
            info = fetch_saved(odoo, move_id, with_pdf=False)
            if info is None:
                for opp in opps:
                    counts["failed"] += 1
                    failed.append((opp, move["name"], "Odoo has no saved PDF for this invoice"))
                continue
            if all_present and recorded == info["checksum"]:
                for opp in opps:
                    counts["unchanged"] += 1
                    print(f"unchanged {name} on {opp} (Odoo's saved PDF is the one on Salesforce)")
                continue
            reason = "Odoo's saved PDF is new or changed since it was uploaded"
            rendered = None
        elif source == "paid":
            reason = f"{note}, not sent: missing on Salesforce (frozen copy)"
            rendered = None
        else:
            reason = render_reason(move, key, all_present, refresh)
            if reason is None:
                counts["unchanged"] += len(opps)
                for opp in opps:
                    print(f"unchanged {name} on {opp} (sent with the current settings since the invoice last changed)")
                continue

        print(f"render {name}: {reason}" if source == "render" else f"upload {name}: {reason}")
        try:
            if source == "saved":
                info = fetch_saved(odoo, move_id, with_pdf=True)
                body, checksum = info["pdf_base64"], info["checksum"]
            else:
                rendered = odoo.call("account.move", "sf_invoice_pdf", ids=[move_id])[0]
                body, checksum = rendered["pdf_base64"], rendered["checksum"]
        except OdooError as err:
            for opp in opps:
                counts["failed"] += 1
                failed.append((opp, move["name"], f"could not get the invoice PDF: {err}"))
            continue
        size = len(base64.b64decode(body))
        new_ids = dict(ours)
        move_ok = True
        blocked = False
        for opp in opps:
            state, row = states[opp]
            if state == "foreign":
                continue
            if state == "present":
                if source == "paid":
                    continue  # already reported as locked
                if not refresh or source == "saved":
                    if recorded == checksum and row["BodyLength"] == size:
                        counts["unchanged"] += 1
                        print(f"unchanged {name} on {opp}")
                        continue
                action = "replace"
            elif source == "paid" and recorded:
                # Frozen and missing: re-attach only the content that was recorded; a changed PDF is not uploaded.
                if recorded != checksum:
                    counts["locked"] += 1
                    blocked = True
                    print(f"locked {name} on {opp} ({note}): missing on Salesforce and changed since it was recorded: "
                          f"not re-attached")
                    continue
                action = "reattach"
            else:
                action = "reattach" if ours.get(opp) else "attach"

            verb = {"replace": "replace", "reattach": "re-attach", "attach": "attach"}[action]
            detail = {"replace": "", "reattach": " (missing on Salesforce)", "attach": " (new)"}[action]
            print(f"{prefix}{verb} {name} on {opp}{detail} ({size} bytes)")
            if dry_run:
                counts[{"replace": "replaced", "reattach": "reattached", "attach": "attached"}[action]] += 1
                continue
            try:
                if action == "replace":
                    sf.request("PATCH", f"/services/data/v{sf.api_version}/sobjects/Attachment/{row['Id']}",
                               {"Body": body})
                    counts["replaced"] += 1
                else:
                    created = sf.request("POST", f"/services/data/v{sf.api_version}/sobjects/Attachment",
                                         {"ParentId": opp, "Name": name, "Body": body})
                    new_ids[opp] = created["id"]  # our file from now on
                    counts["reattached" if action == "reattach" else "attached"] += 1
            except SalesforceError as err:
                move_ok = False
                counts["failed"] += 1
                failed.append((opp, move["name"], f"Salesforce: {err}"))

        if dry_run:
            continue
        vals = {}
        if new_ids != ours:
            vals["sf_pdf_attachment_ids"] = json.dumps(new_ids, sort_keys=True)
        if move_ok and not blocked:  # record what is on Salesforce, so the next run can skip this invoice
            vals.update({"sf_pdf_checksum": checksum, "sf_pdf_sent_at": _now(), "sf_pdf_render_key": key or ""})
        if vals:
            try:
                odoo.write("account.move", [move_id], vals)
            except OdooError as err:
                failed.append(("-", move["name"], f"could not record the send on the invoice: {err}"))
                counts["failed"] += 1

    mode = "dry run, nothing written" if dry_run else "written to Salesforce"
    print(f"\nInvoice PDFs ({mode}): attached {counts['attached']}, re-attached {counts['reattached']}, "
          f"replaced {counts['replaced']}, unchanged {counts['unchanged']}, locked {counts['locked']}, "
          f"no opportunity {counts['no_opportunity']}, failed {counts['failed']}")
    for opp, invoice, message in failed:
        print(f"  FAILED {invoice} on {opp}: {message}")
    return counts["failed"]
