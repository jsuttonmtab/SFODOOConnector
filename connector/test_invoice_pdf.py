"""Invoice PDFs on the opportunity (sf_invoices.py). Fakes only: no Odoo or Salesforce calls.

Run from the repo root:  python -m unittest connector.test_invoice_pdf
"""
import base64
import hashlib
import io
import json
import re
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

from connector import config
import importlib.util
import sys
from pathlib import Path

from connector.sf_invoices import attachment_name, invoice_targets, render_reason, write_invoice_pdfs
from connector.test_finance_review import FakeOdoo

OPP_A = "006AAAAAAAAAAAAAAA"
OPP_B = "006BBBBBBBBBBBBBBB"
ORG = "00Dhu000000FxMMEA0"
OLD = "2026-11-10 10:00:00"
NEW = "2026-11-16 09:00:00"  # the invoice changed after it was sent


RENDER_KEY = "render-key-1"  # what the fake Odoo reports as the invoice's render key by default


def pdf_bytes(tag):
    return f"%PDF-1.4 fake invoice {tag}".encode() * 40


class FakeInvoiceOdoo(FakeOdoo):
    """FakeOdoo that also answers the connector's JSON-2 method sf_invoice_pdf, and joins invoice lines to sale lines."""

    def __init__(self, tables, pdfs):
        super().__init__(tables)
        self.pdfs = pdfs  # invoice id -> bytes
        self.renders = []
        self.render_keys = {}  # invoice id -> render key (default RENDER_KEY)
        self.saved_pdfs = {}  # invoice id -> the saved send PDF when it differs from pdfs (default: pdfs)
        self.saved_reads = []  # (invoice id, with_pdf) for each sf_saved_pdf call

    def call(self, model, method, **kwargs):
        if model == "account.move" and method == "sf_render_keys":
            # Odoo returns JSON, so the invoice ids are text.
            return {str(i): self.render_keys.get(i, RENDER_KEY) for i in kwargs["ids"]}
        if model == "account.move" and method == "sf_saved_pdf":
            out = []
            for move_id in kwargs["ids"]:
                self.saved_reads.append((move_id, kwargs.get("with_pdf", True)))
                row = next(r for r in self.tables["account.move"] if r["id"] == move_id)
                if not row.get("invoice_pdf_report_id"):
                    continue
                pdf = self.saved_pdfs.get(move_id, self.pdfs[move_id])
                name = row["name"]
                item = {"id": move_id, "name": name, "filename": f"{name.replace('/', '-')}.pdf",
                        "checksum": hashlib.sha256(pdf).hexdigest()}
                if kwargs.get("with_pdf", True):
                    item["pdf_base64"] = base64.b64encode(pdf).decode()
                out.append(item)
            return out
        if model == "account.move" and method == "sf_invoice_pdf":
            out = []
            for move_id in kwargs["ids"]:
                self.renders.append(move_id)
                pdf = self.pdfs[move_id]
                row = next(r for r in self.tables["account.move"] if r["id"] == move_id)
                name = row["name"]
                out.append({"id": move_id, "name": name, "filename": f"{name.replace('/', '-')}.pdf",
                            "pdf_base64": base64.b64encode(pdf).decode(), "checksum": hashlib.sha256(pdf).hexdigest()})
            return out
        return super().call(model, method, **kwargs)

    def search_read(self, model, domain, fields, **kwargs):
        if model == "account.move.line":
            wanted = next(v for f, op, v in domain if f == "sale_line_ids")
            return [dict(r) for r in self.tables.get(model, []) if set(r["sale_line_ids"]) & set(wanted)]
        return super().search_read(model, domain, fields, **kwargs)


class FakeOrgSF:
    """Salesforce: the sandbox check, the attachments query, and Attachment create and update."""
    api_version = "68.0"

    def __init__(self, attachments=()):
        self.session = SimpleNamespace()
        self.attachments = [dict(a) for a in attachments]
        self.writes = []  # (method, path, body)
        self._n = 0

    def query(self, soql):
        if "FROM Organization" in soql:
            return [{"Id": ORG, "IsSandbox": True, "Name": "sandbox"}]
        if "FROM Attachment" in soql:
            ids = re.findall(r"'([^']+)'", soql)
            return [dict(a) for a in self.attachments if a["ParentId"] in ids]
        raise AssertionError(soql)

    def request(self, method, path, body=None):
        self.writes.append((method, path, body))
        if method == "POST" and path.endswith("/sobjects/Attachment"):
            self._n += 1
            att = {"Id": f"00P{self._n:012d}", "ParentId": body["ParentId"], "Name": body["Name"],
                   "BodyLength": len(base64.b64decode(body["Body"]))}
            self.attachments.append(att)
            return {"id": att["Id"], "success": True}
        if method == "PATCH" and "/sobjects/Attachment/" in path:
            att_id = path.rsplit("/", 1)[1]
            for att in self.attachments:
                if att["Id"] == att_id:
                    att["BodyLength"] = len(base64.b64decode(body["Body"]))
            return None
        raise AssertionError((method, path))

    def sent(self, method):
        return [w for w in self.writes if w[0] == method]


def tables(moves, sale_orders, lines=None, inv_lines=None):
    return {
        "sale.order": sale_orders,
        "sale.order.line": lines or [],
        "account.move.line": inv_lines or [],
        "account.move": moves,
    }


def move(move_id, name, write_date=NEW, sent_at=None, checksum=None, move_type="out_invoice", render_key=RENDER_KEY,
         ids=None, saved_pdf=False, payment_state="not_paid", reversed_of=None):
    """ids: {opportunity Id: Attachment Id} of the files this connector created (sf_pdf_attachment_ids).
    saved_pdf: Odoo saved a PDF from a Send (invoice_pdf_report_id). Print and our own upload never set it."""
    return {"id": move_id, "name": name, "move_type": move_type, "state": "posted", "write_date": write_date,
            "sf_pdf_checksum": checksum, "sf_pdf_sent_at": sent_at, "sf_pdf_render_key": render_key,
            "sf_pdf_attachment_ids": json.dumps(ids) if ids else None,
            "invoice_pdf_report_id": [900, "saved send PDF"] if saved_pdf else False,
            "payment_state": payment_state,
            "reversed_entry_id": reversed_of or False}


OURS = {OPP_A: "00Pa"}  # the recorded Id of our file on OPP_A (matches the attachment fixtures below)


def order(order_id, opp):
    return {"id": order_id, "sf_opportunity_id": opp}


def line(line_id, order_id):
    return {"id": line_id, "order_id": order_id}


def inv_line(inv_id, move_id, sale_lines):
    return {"id": inv_id, "move_id": move_id, "sale_line_ids": sale_lines}


PDF = pdf_bytes("S00478")
NAME = attachment_name("INV/2026/00478")  # INV-2026-00478.pdf


class InvoicePdfTests(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.object(config, "SF_WRITEBACK", True),
            mock.patch.object(config, "SF_INVOICE_PDF", True),
            mock.patch.object(config, "SF_INVOICE_PDF_REFUNDS", True),
            mock.patch.object(config, "SF_EXPECTED_ORG_ID", ORG),
            mock.patch.object(config, "SF_REQUIRE_SANDBOX", True),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def one_order_tables(self, move_row):
        return tables([move_row], [order(10, OPP_A)], [line(100, 10)], [inv_line(1000, move_row["id"], [100])])

    def test_new_attach_names_the_file_and_records_the_send(self):
        odoo = FakeInvoiceOdoo(self.one_order_tables(move(500, "INV/2026/00478")), {500: PDF})
        sf = FakeOrgSF()
        failed = write_invoice_pdfs(sf, odoo, dry_run=False)
        self.assertEqual(failed, 0)
        posts = sf.sent("POST")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][2]["ParentId"], OPP_A)
        self.assertEqual(posts[0][2]["Name"], NAME)
        self.assertEqual(base64.b64decode(posts[0][2]["Body"]), PDF)
        self.assertEqual(posts[0][1], "/services/data/v68.0/sobjects/Attachment")
        row = odoo.tables["account.move"][0]
        self.assertEqual(row["sf_pdf_checksum"], hashlib.sha256(PDF).hexdigest())
        self.assertTrue(row["sf_pdf_sent_at"])

    def test_pdf_on_writeback_off_writes_only_attachments(self):
        # New attachment with write-back off: the one Salesforce write is an Attachment POST; nothing else.
        with mock.patch.object(config, "SF_WRITEBACK", False):
            odoo = FakeInvoiceOdoo(self.one_order_tables(move(500, "INV/2026/00478")), {500: PDF})
            sf = FakeOrgSF()
            self.assertEqual(write_invoice_pdfs(sf, odoo, dry_run=False), 0)
        writes = sf.sent("POST") + sf.sent("PATCH")
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][1], "/services/data/v68.0/sobjects/Attachment")
        self.assertEqual(sf.sent("PATCH"), [])

    def test_replacement_with_writeback_off_patches_only_the_attachment_body(self):
        with mock.patch.object(config, "SF_WRITEBACK", False):
            m = move(500, "INV/2026/00478", write_date=NEW, sent_at=OLD, checksum="stale", ids=OURS)
            odoo = FakeInvoiceOdoo(self.one_order_tables(m), {500: PDF})
            sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": 5}])
            self.assertEqual(write_invoice_pdfs(sf, odoo, dry_run=False), 0)
        self.assertEqual(sf.sent("POST"), [])
        patches = sf.sent("PATCH")
        self.assertEqual(len(patches), 1)
        self.assertIn("/sobjects/Attachment/00Pa", patches[0][1])
        self.assertEqual(set(patches[0][2].keys()), {"Body"})  # the body only: no Odoo_* or other field

    def test_unchanged_is_skipped_without_rendering(self):
        sent_at = NEW  # sent after the invoice last changed: the fast path
        m = move(500, "INV/2026/00478", write_date=OLD, sent_at=sent_at, checksum=hashlib.sha256(PDF).hexdigest(),
                 ids=OURS)
        odoo = FakeInvoiceOdoo(self.one_order_tables(m), {500: PDF})
        sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": len(PDF)}])
        self.assertEqual(write_invoice_pdfs(sf, odoo, dry_run=False), 0)
        self.assertEqual(odoo.renders, [])  # not rendered
        self.assertEqual(sf.writes, [])

    def test_changed_render_key_renders_again_even_when_sent_after_the_last_change(self):
        # A template or company-settings change: the invoice itself is unchanged and was sent after its last change,
        # but the render key differs from the one recorded with the send, so the PDF is rendered again.
        m = move(500, "INV/2026/00478", write_date=OLD, sent_at=NEW, checksum=hashlib.sha256(PDF).hexdigest(),
                 render_key="render-key-0", ids=OURS)
        odoo = FakeInvoiceOdoo(self.one_order_tables(m), {500: PDF})
        sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": len(PDF)}])
        write_invoice_pdfs(sf, odoo, dry_run=False)
        self.assertEqual(odoo.renders, [500])
        self.assertEqual(odoo.tables["account.move"][0]["sf_pdf_render_key"], RENDER_KEY)

    def test_send_records_the_render_key(self):
        odoo = FakeInvoiceOdoo(self.one_order_tables(move(500, "INV/2026/00478")), {500: PDF})
        write_invoice_pdfs(FakeOrgSF(), odoo, dry_run=False)
        self.assertEqual(odoo.tables["account.move"][0]["sf_pdf_render_key"], RENDER_KEY)

    def test_unchanged_after_render_writes_nothing_on_salesforce(self):
        # Changed since sent (so it is rendered), but the PDF is the same as the attachment: unchanged.
        m = move(500, "INV/2026/00478", write_date=NEW, sent_at=OLD, checksum=hashlib.sha256(PDF).hexdigest(), ids=OURS)
        odoo = FakeInvoiceOdoo(self.one_order_tables(m), {500: PDF})
        sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": len(PDF)}])
        write_invoice_pdfs(sf, odoo, dry_run=False)
        self.assertEqual(odoo.renders, [500])
        self.assertEqual(sf.writes, [])

    def test_changed_invoice_replaces_the_same_attachment(self):
        # Reset to draft and posted again: the PDF changed. The attachment of the same name is replaced.
        new_pdf = pdf_bytes("S00478-reposted-with-new-date")
        m = move(500, "INV/2026/00478", write_date=NEW, sent_at=OLD, checksum=hashlib.sha256(PDF).hexdigest(), ids=OURS)
        odoo = FakeInvoiceOdoo(self.one_order_tables(m), {500: new_pdf})
        sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": len(PDF)}])
        failed = write_invoice_pdfs(sf, odoo, dry_run=False)
        self.assertEqual(failed, 0)
        self.assertEqual(sf.sent("POST"), [])  # no second attachment
        patches = sf.sent("PATCH")
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0][1], "/services/data/v68.0/sobjects/Attachment/00Pa")
        self.assertEqual(base64.b64decode(patches[0][2]["Body"]), new_pdf)
        self.assertEqual(len([a for a in sf.attachments if a["Name"] == NAME]), 1)
        self.assertEqual(odoo.tables["account.move"][0]["sf_pdf_checksum"], hashlib.sha256(new_pdf).hexdigest())

    def test_invoice_spanning_two_orders_is_attached_to_each_opportunity_once(self):
        m = move(500, "INV/2026/00478")
        odoo = FakeInvoiceOdoo(tables([m], [order(10, OPP_A), order(11, OPP_B)],
                                      [line(100, 10), line(101, 11)],
                                      [inv_line(1000, 500, [100]), inv_line(1001, 500, [101])]), {500: PDF})
        sf = FakeOrgSF()
        write_invoice_pdfs(sf, odoo, dry_run=False)
        self.assertEqual(odoo.renders, [500])  # rendered once
        posts = sf.sent("POST")
        self.assertEqual(sorted(p[2]["ParentId"] for p in posts), sorted([OPP_A, OPP_B]))
        self.assertEqual({p[2]["Name"] for p in posts}, {NAME})

    def test_credit_note_is_attached_when_refunds_are_on(self):
        m = move(600, "RINV/2026/00007", move_type="out_refund")
        odoo = FakeInvoiceOdoo(tables([m], [order(10, OPP_A)], [line(100, 10)], [inv_line(1000, 600, [100])]),
                               {600: pdf_bytes("credit")})
        sf = FakeOrgSF()
        write_invoice_pdfs(sf, odoo, dry_run=False)
        self.assertEqual([p[2]["Name"] for p in sf.sent("POST")], ["RINV-2026-00007.pdf"])

    def test_credit_note_is_left_out_when_refunds_are_off(self):
        m = move(600, "RINV/2026/00007", move_type="out_refund")
        odoo = FakeInvoiceOdoo(tables([m], [order(10, OPP_A)], [line(100, 10)], [inv_line(1000, 600, [100])]),
                               {600: pdf_bytes("credit")})
        sf = FakeOrgSF()
        with mock.patch.object(config, "SF_INVOICE_PDF_REFUNDS", False):
            write_invoice_pdfs(sf, odoo, dry_run=False)
        self.assertEqual(odoo.renders, [])
        self.assertEqual(sf.writes, [])

    def test_dry_run_writes_nothing(self):
        odoo = FakeInvoiceOdoo(self.one_order_tables(move(500, "INV/2026/00478")), {500: PDF})
        sf = FakeOrgSF()
        odoo_writes_before = len(odoo.log)
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            write_invoice_pdfs(sf, odoo, dry_run=True)
        self.assertEqual(sf.writes, [])  # nothing on Salesforce
        self.assertEqual([e for e in odoo.log[odoo_writes_before:] if e[0] in ("write", "create")], [])
        self.assertIn(f"[dry-run] would attach {NAME} on {OPP_A}", out.getvalue())
        self.assertIn("attached 1", out.getvalue())

    def test_opportunity_filter_limits_the_step(self):
        m1, m2 = move(500, "INV/2026/00478"), move(501, "INV/2026/00479")
        odoo = FakeInvoiceOdoo(tables([m1, m2], [order(10, OPP_A), order(11, OPP_B)],
                                      [line(100, 10), line(101, 11)],
                                      [inv_line(1000, 500, [100]), inv_line(1001, 501, [101])]),
                               {500: PDF, 501: pdf_bytes("other")})
        sf = FakeOrgSF()
        write_invoice_pdfs(sf, odoo, dry_run=False, opportunity=OPP_B)
        self.assertEqual([p[2]["ParentId"] for p in sf.sent("POST")], [OPP_B])

    def test_draft_and_unlinked_invoices_are_not_targets(self):
        draft = move(700, "INV/2026/00999")
        draft["state"] = "draft"
        odoo = FakeInvoiceOdoo(tables([draft], [order(10, OPP_A)], [line(100, 10)], [inv_line(1000, 700, [100])]),
                               {700: PDF})
        self.assertEqual(invoice_targets(odoo, None, True), {})



class RenderDecisionTests(unittest.TestCase):
    """What the connector re-renders, and why (render_reason), and --refresh-pdfs."""

    def setUp(self):
        patches = [
            mock.patch.object(config, "SF_WRITEBACK", True),
            mock.patch.object(config, "SF_INVOICE_PDF", True),
            mock.patch.object(config, "SF_INVOICE_PDF_REFUNDS", True),
            mock.patch.object(config, "SF_EXPECTED_ORG_ID", ORG),
            mock.patch.object(config, "SF_REQUIRE_SANDBOX", True),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def one_order(self, move_row):
        return FakeInvoiceOdoo(tables([move_row], [order(10, OPP_A)], [line(100, 10)],
                                      [inv_line(1000, move_row["id"], [100])]), {500: PDF})

    def sent_current(self, **kw):
        """A send recorded after the last change, with the current render key and the same PDF."""
        kw.setdefault("ids", OURS)
        return move(500, "INV/2026/00478", write_date=OLD, sent_at=NEW, checksum=hashlib.sha256(PDF).hexdigest(), **kw)

    def attached(self):
        return FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": len(PDF)}])

    def test_cleared_send_fields_render_and_replace_the_attachment(self):
        # The sent stamp and checksum cleared (the sandbox test): nothing to skip on, so the PDF is rendered and sent.
        m = move(500, "INV/2026/00478", write_date=OLD, sent_at=None, checksum=None, ids=OURS)
        odoo = self.one_order(m)
        sf = self.attached()
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(write_invoice_pdfs(sf, odoo, dry_run=False), 0)
        self.assertEqual(odoo.renders, [500])
        self.assertEqual(len(sf.sent("PATCH")), 1)
        self.assertNotIn("unchanged INV", out.getvalue())
        self.assertIn("render INV-2026-00478.pdf: changed (or never sent) since the last send", out.getvalue())

    def test_skip_needs_the_same_render_key_before_anything_else(self):
        m = self.sent_current(render_key="render-key-0")  # sent after the last change, but with other settings
        self.assertEqual(render_reason(m, RENDER_KEY, True),
                         "module version or company invoice settings changed since the last send")

    def test_reason_says_why_each_invoice_is_rendered_or_skipped(self):
        cases = [
            (move(500, "x", render_key=""), "no send recorded with the current settings"),
            (self.sent_current(render_key="other"), "module version or company invoice settings changed since the last send"),
            (move(500, "x", write_date=NEW, sent_at=OLD, checksum="c", render_key=RENDER_KEY),
             "changed (or never sent) since the last send"),
            (self.sent_current(), None),
        ]
        for row, expected in cases:
            self.assertEqual(render_reason(row, RENDER_KEY, True), expected)
        self.assertEqual(render_reason(self.sent_current(), RENDER_KEY, False), "not on every opportunity yet")
        self.assertEqual(render_reason(self.sent_current(), None, True), "Odoo gave no render key")
        self.assertEqual(render_reason(self.sent_current(), RENDER_KEY, True, refresh=True),
                         "re-render requested (--refresh-pdfs)")

    def test_unchanged_invoice_is_skipped_and_the_output_says_so(self):
        odoo = self.one_order(self.sent_current())
        sf = self.attached()
        with redirect_stdout(io.StringIO()) as out:
            write_invoice_pdfs(sf, odoo, dry_run=False)
        self.assertEqual(odoo.renders, [])
        self.assertIn("unchanged INV-2026-00478.pdf on " + OPP_A, out.getvalue())

    def test_refresh_renders_and_replaces_even_when_the_send_looks_current(self):
        odoo = self.one_order(self.sent_current())
        sf = self.attached()
        with redirect_stdout(io.StringIO()):
            failed = write_invoice_pdfs(sf, odoo, dry_run=False, opportunity=OPP_A, refresh=True)
        self.assertEqual(failed, 0)
        self.assertEqual(odoo.renders, [500])
        self.assertEqual(sf.sent("POST"), [])
        self.assertEqual(len(sf.sent("PATCH")), 1)  # the same attachment, replaced
        self.assertEqual(odoo.tables["account.move"][0]["sf_pdf_render_key"], RENDER_KEY)

    def test_refresh_attaches_when_the_attachment_is_missing(self):
        odoo = self.one_order(self.sent_current())
        sf = FakeOrgSF()
        with redirect_stdout(io.StringIO()):
            write_invoice_pdfs(sf, odoo, dry_run=False, opportunity=OPP_A, refresh=True)
        self.assertEqual(len(sf.sent("POST")), 1)
        self.assertEqual(sf.sent("PATCH"), [])

    def test_refresh_without_an_opportunity_renders_nothing(self):
        odoo = self.one_order(self.sent_current())
        sf = self.attached()
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(write_invoice_pdfs(sf, odoo, dry_run=False, refresh=True), 1)
        self.assertEqual(odoo.renders, [])
        self.assertEqual(sf.writes, [])
        self.assertIn("needs --opportunity", out.getvalue())

    def test_refresh_flag_needs_an_opportunity_on_the_command_line(self):
        from connector import sync_orders
        with redirect_stdout(io.StringIO()) as out, mock.patch.object(config, "use_utf8_output"):
            self.assertEqual(sync_orders.main(["--refresh-pdfs", "--dry-run"]), 1)
        self.assertIn("--refresh-pdfs needs --opportunity", out.getvalue())

    def test_refresh_dry_run_writes_nothing(self):
        odoo = self.one_order(self.sent_current())
        sf = self.attached()
        with redirect_stdout(io.StringIO()):
            write_invoice_pdfs(sf, odoo, dry_run=True, opportunity=OPP_A, refresh=True)
        self.assertEqual(sf.writes, [])
        self.assertEqual(odoo.tables["account.move"][0]["sf_pdf_sent_at"], NEW)  # not recorded either


FOREIGN = {"Id": "01NS00000000001", "ParentId": OPP_A, "Name": NAME, "BodyLength": 5}  # a NetSuite/Celigo file


class OwnershipAndLockTests(unittest.TestCase):
    """19.0.1.8.17: only our own files are replaced (recorded Attachment Ids); a locked invoice is not replaced."""

    def setUp(self):
        patches = [
            mock.patch.object(config, "SF_WRITEBACK", True),
            mock.patch.object(config, "SF_INVOICE_PDF", True),
            mock.patch.object(config, "SF_INVOICE_PDF_REFUNDS", True),
            mock.patch.object(config, "SF_EXPECTED_ORG_ID", ORG),
            mock.patch.object(config, "SF_REQUIRE_SANDBOX", True),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_sync(self, m, sf, refresh=False, dry_run=False, opportunity=None, saved=None):
        odoo = FakeInvoiceOdoo(tables([m], [order(10, OPP_A)], [line(100, 10)], [inv_line(1000, 500, [100])]),
                               {500: PDF})
        if saved is not None:
            odoo.saved_pdfs[500] = saved
        out = io.StringIO()
        with redirect_stdout(out):
            failed = write_invoice_pdfs(sf, odoo, dry_run=dry_run, opportunity=opportunity, refresh=refresh)
        return odoo, failed, out.getvalue()

    def sent_current(self, **kw):
        return move(500, "INV/2026/00478", write_date=OLD, sent_at=NEW, checksum=hashlib.sha256(PDF).hexdigest(), **kw)

    def test_same_name_file_that_is_not_ours_is_left_untouched_and_logged(self):
        sf = FakeOrgSF([dict(FOREIGN)])
        odoo, failed, out = self.run_sync(move(500, "INV/2026/00478"), sf)
        self.assertEqual(failed, 1)
        self.assertEqual(sf.writes, [])  # no POST, no PATCH, no DELETE
        self.assertIn(f"ERROR attachment {FOREIGN['Id']} named {NAME} is not ours", out)
        self.assertIn(f"(INV/2026/00478 on {OPP_A})", out)
        self.assertIn("FAILED INV/2026/00478", out)

    def test_foreign_file_is_refused_even_when_refreshing(self):
        sf = FakeOrgSF([dict(FOREIGN)])
        odoo, failed, out = self.run_sync(self.sent_current(), sf, refresh=True, opportunity=OPP_A)
        self.assertEqual(failed, 1)
        self.assertEqual(sf.writes, [])
        self.assertIn("is not ours", out)

    def test_first_upload_records_the_attachment_id_we_were_given(self):
        sf = FakeOrgSF([])
        odoo, failed, _ = self.run_sync(move(500, "INV/2026/00478"), sf)
        self.assertEqual(failed, 0)
        recorded = json.loads(odoo.tables["account.move"][0]["sf_pdf_attachment_ids"])
        self.assertEqual(recorded, {OPP_A: "00P000000000001"})

    def test_recorded_file_missing_on_salesforce_is_reattached_and_logged(self):
        # Our file was deleted in Salesforce: it is attached again under a new Id, and that Id is recorded.
        sf = FakeOrgSF([])
        odoo, failed, out = self.run_sync(self.sent_current(ids=OURS), sf)
        self.assertEqual(failed, 0)
        self.assertEqual(len(sf.sent("POST")), 1)
        self.assertIn(f"re-attach {NAME} on {OPP_A} (missing on Salesforce)", out)
        self.assertIn("re-attached 1", out)
        self.assertEqual(json.loads(odoo.tables["account.move"][0]["sf_pdf_attachment_ids"]),
                         {OPP_A: "00P000000000001"})

    def test_recorded_file_gone_but_a_foreign_file_with_the_name_is_refused(self):
        sf = FakeOrgSF([dict(FOREIGN)])  # ours (00Pa) is gone; someone else's file has the name
        odoo, failed, out = self.run_sync(self.sent_current(ids=OURS), sf)
        self.assertEqual(failed, 1)
        self.assertEqual(sf.writes, [])
        self.assertIn("is not ours", out)

    def test_unchanged_only_when_our_recorded_file_is_on_the_opportunity(self):
        # Sent with the current settings, but the recorded file is not there: not "unchanged", and not rendered as
        # unchanged. It is attached again.
        sf = FakeOrgSF([])
        odoo, _, out = self.run_sync(self.sent_current(ids=OURS), sf)
        self.assertNotIn("unchanged INV", out)
        self.assertEqual(len(sf.sent("POST")), 1)

    def test_sent_and_unchanged_is_skipped_with_no_render_and_no_upload(self):
        m = move(500, "INV/2026/00478", write_date=NEW, sent_at=OLD, checksum=hashlib.sha256(PDF).hexdigest(),
                 ids=OURS, saved_pdf=True)
        sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": len(PDF)}])
        odoo, failed, out = self.run_sync(m, sf)
        self.assertEqual(failed, 0)
        self.assertEqual(sf.writes, [])
        self.assertEqual(odoo.renders, [])  # the saved PDF is never rendered again
        self.assertIn(f"unchanged {NAME} on {OPP_A} (Odoo's saved PDF is the one on Salesforce)", out)

    def test_sent_invoice_replaces_the_copy_when_the_saved_pdf_changes(self):
        # A reissue: reset to draft, corrected, re-posted and sent again. Odoo's saved PDF is the new one.
        reissued = pdf_bytes("reissued")
        m = move(500, "INV/2026/00478", write_date=NEW, sent_at=OLD, checksum=hashlib.sha256(PDF).hexdigest(),
                 ids=OURS, saved_pdf=True)
        sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": len(PDF)}])
        odoo, failed, out = self.run_sync(m, sf, saved=reissued)
        self.assertEqual(failed, 0)
        self.assertEqual(odoo.renders, [])
        patches = sf.sent("PATCH")
        self.assertEqual(len(patches), 1)
        self.assertEqual(base64.b64decode(patches[0][2]["Body"]), reissued)  # exactly the saved PDF
        self.assertEqual(odoo.tables["account.move"][0]["sf_pdf_checksum"], hashlib.sha256(reissued).hexdigest())

    def test_sent_invoice_missing_on_salesforce_gets_the_saved_pdf(self):
        sf = FakeOrgSF([])
        odoo, failed, out = self.run_sync(move(500, "INV/2026/00478", ids=OURS, saved_pdf=True), sf)
        self.assertEqual(failed, 0)
        self.assertEqual(odoo.renders, [])
        self.assertEqual(len(sf.sent("POST")), 1)
        self.assertEqual(base64.b64decode(sf.sent("POST")[0][2]["Body"]), PDF)
        self.assertIn(f"re-attach {NAME} on {OPP_A} (missing on Salesforce)", out)

    def test_sent_invoice_ignores_settings_changes_and_refresh(self):
        # The render key changed (footer or template edit). A sent invoice is not rendered or replaced for it.
        m = move(500, "INV/2026/00478", write_date=OLD, sent_at=NEW, checksum=hashlib.sha256(PDF).hexdigest(),
                 ids=OURS, saved_pdf=True, render_key="old-key")
        sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": len(PDF)}])
        odoo, failed, out = self.run_sync(m, sf, refresh=True, opportunity=OPP_A)
        self.assertEqual(sf.writes, [])
        self.assertEqual(odoo.renders, [])

    def test_locked_by_any_payment_state_other_than_not_paid_is_never_replaced(self):
        for state in ("partial", "in_payment", "paid", "reversed"):
            with self.subTest(state=state):
                m = move(500, "INV/2026/00478", write_date=NEW, sent_at=OLD, checksum="stale", ids=OURS,
                         payment_state=state)
                sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": 5}])
                _, _, out = self.run_sync(m, sf)
                self.assertEqual(sf.writes, [], state)
                self.assertIn(f"payment state {state}", out)

    def test_not_paid_and_not_sent_is_not_locked(self):
        m = move(500, "INV/2026/00478", write_date=NEW, sent_at=OLD, checksum="stale", ids=OURS, payment_state="not_paid")
        sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": 5}])
        _, _, out = self.run_sync(m, sf)
        self.assertEqual(len(sf.sent("PATCH")), 1)
        self.assertNotIn("locked INV", out)

    def test_print_and_our_upload_do_not_lock_but_a_saved_send_pdf_is_its_own_source(self):
        # Print writes nothing on the invoice, and our upload writes only sf_pdf_*: neither sets invoice_pdf_report_id.
        from connector.sf_invoices import invoice_source
        after_our_upload = move(500, "INV/2026/00478", write_date=OLD, sent_at=NEW,
                                checksum=hashlib.sha256(PDF).hexdigest(), ids=OURS)
        self.assertEqual(invoice_source(after_our_upload), "render")
        self.assertEqual(invoice_source(move(500, "INV/2026/00478")), "render")  # printed or never sent
        self.assertEqual(invoice_source(move(500, "INV/2026/00478", saved_pdf=True)), "saved")
        self.assertEqual(invoice_source(move(500, "INV/2026/00478", payment_state="partial")), "paid")

        # After our own upload, a changed PDF is still replaced (not locked).
        m = move(500, "INV/2026/00478", write_date=NEW, sent_at=OLD, checksum="stale", ids=OURS)
        sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": 5}])
        _, failed, _ = self.run_sync(m, sf)
        self.assertEqual(failed, 0)
        self.assertEqual(len(sf.sent("PATCH")), 1)

    def test_paid_and_never_sent_is_frozen_at_its_first_upload(self):
        # Nothing on Salesforce yet: rendered once and recorded; while paid it is never replaced.
        m = move(500, "INV/2026/00478", payment_state="paid")
        sf = FakeOrgSF([])
        odoo, failed, out = self.run_sync(m, sf)
        self.assertEqual(failed, 0)
        self.assertEqual(odoo.renders, [500])
        self.assertEqual(len(sf.sent("POST")), 1)
        self.assertEqual(odoo.tables["account.move"][0]["sf_pdf_checksum"], hashlib.sha256(PDF).hexdigest())

    def test_paid_invoice_is_not_replaced_even_when_its_render_changes(self):
        m = move(500, "INV/2026/00478", write_date=NEW, sent_at=OLD, checksum="recorded-earlier", ids=OURS,
                 payment_state="paid", render_key="old-key")
        sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": 5}])
        odoo, failed, out = self.run_sync(m, sf)
        self.assertEqual(sf.writes, [])
        self.assertEqual(odoo.renders, [])
        self.assertIn("payment state paid): not replaced", out)

    def test_locked_and_missing_is_reattached_only_with_the_content_that_was_sent(self):
        same = move(500, "INV/2026/00478", write_date=OLD, sent_at=NEW, checksum=hashlib.sha256(PDF).hexdigest(),
                    ids=OURS, payment_state="paid")
        sf = FakeOrgSF([])
        _, failed, out = self.run_sync(same, sf)
        self.assertEqual(failed, 0)
        self.assertEqual(len(sf.sent("POST")), 1)
        self.assertIn(f"re-attach {NAME} on {OPP_A} (missing on Salesforce)", out)

        changed = move(500, "INV/2026/00478", write_date=OLD, sent_at=NEW, checksum="a-different-pdf", ids=OURS,
                       payment_state="paid")
        sf = FakeOrgSF([])
        _, failed, out = self.run_sync(changed, sf)
        self.assertEqual(failed, 0)
        self.assertEqual(sf.writes, [])
        self.assertIn("missing on Salesforce and changed since it was recorded: not re-attached", out)

    def test_refresh_does_not_bypass_the_lock(self):
        m = self.sent_current(ids=OURS, payment_state="partial")
        sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": 5}])
        odoo, failed, out = self.run_sync(m, sf, refresh=True, opportunity=OPP_A)
        self.assertEqual(sf.writes, [])
        self.assertEqual(odoo.renders, [])
        self.assertIn("locked", out)

    def test_refresh_replaces_our_own_unlocked_file(self):
        sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": len(PDF)}])
        odoo, failed, out = self.run_sync(self.sent_current(ids=OURS), sf, refresh=True, opportunity=OPP_A)
        self.assertEqual(failed, 0)
        self.assertEqual(len(sf.sent("PATCH")), 1)
        self.assertEqual(sf.sent("POST"), [])

    def test_dry_run_writes_nothing_and_reports_the_error_and_the_lock(self):
        m = move(500, "INV/2026/00478", write_date=NEW, sent_at=OLD, checksum="stale", ids=OURS,
                 payment_state="partial")
        sf = FakeOrgSF([dict(FOREIGN)])
        odoo, failed, out = self.run_sync(m, sf, dry_run=True)
        self.assertEqual(sf.writes, [])
        self.assertEqual(odoo.tables["account.move"][0]["sf_pdf_sent_at"], OLD)  # not recorded
        self.assertIn("is not ours", out)

    def test_dry_run_reports_a_reattach_without_doing_it(self):
        sf = FakeOrgSF([])
        odoo, _, out = self.run_sync(self.sent_current(ids=OURS), sf, dry_run=True)
        self.assertEqual(sf.writes, [])
        self.assertIn(f"[dry-run] would re-attach {NAME} on {OPP_A} (missing on Salesforce)", out)

    def test_recorded_id_is_kept_when_a_second_file_with_the_name_appears(self):
        # Ours is still there; someone else added a same-name file. Ours is replaced; theirs is not touched.
        sf = FakeOrgSF([{"Id": "00Pa", "ParentId": OPP_A, "Name": NAME, "BodyLength": 5}, dict(FOREIGN)])
        odoo, failed, out = self.run_sync(self.sent_current(ids=OURS), sf, refresh=True, opportunity=OPP_A)
        self.assertEqual(len(sf.sent("PATCH")), 1)
        self.assertEqual(sf.sent("PATCH")[0][1], "/services/data/v68.0/sobjects/Attachment/00Pa")
        self.assertFalse([w for w in sf.writes if FOREIGN["Id"] in w[1]])


class CreditNoteLinkTests(unittest.TestCase):
    """19.0.1.8.19: a credit note is attached to the opportunity of its sale lines (Reverse copies them), else of the
    invoice it reverses. One with neither is skipped and reported as "no opportunity"."""

    def setUp(self):
        patches = [
            mock.patch.object(config, "SF_WRITEBACK", True),
            mock.patch.object(config, "SF_INVOICE_PDF", True),
            mock.patch.object(config, "SF_INVOICE_PDF_REFUNDS", True),
            mock.patch.object(config, "SF_EXPECTED_ORG_ID", ORG),
            mock.patch.object(config, "SF_REQUIRE_SANDBOX", True),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def odoo(self, moves, inv_lines):
        return FakeInvoiceOdoo(tables(moves, [order(10, OPP_A)], [line(100, 10)], inv_lines), {500: PDF, 501: PDF})

    def test_reverse_copies_the_sale_line_so_the_credit_note_is_linked(self):
        moves = [move(500, "INV/2026/00478"), move(501, "RINV/2026/00001", move_type="out_refund")]
        odoo = self.odoo(moves, [inv_line(1000, 500, [100]), inv_line(1001, 501, [100])])
        self.assertEqual(invoice_targets(odoo, None, True)[501]["opps"], {OPP_A})

    def test_manual_credit_note_follows_the_invoice_it_reverses(self):
        moves = [move(500, "INV/2026/00478"), move(501, "RINV/2026/00001", move_type="out_refund", reversed_of=500)]
        odoo = self.odoo(moves, [inv_line(1000, 500, [100])])
        self.assertEqual(invoice_targets(odoo, None, True)[501]["opps"], {OPP_A})

    def test_credit_note_with_no_link_is_skipped_and_reported_as_no_opportunity(self):
        moves = [move(500, "INV/2026/00478"), move(501, "RINV/2026/00001", move_type="out_refund")]
        odoo = self.odoo(moves, [])
        sf = FakeOrgSF([])
        out = io.StringIO()
        with redirect_stdout(out):
            failed = write_invoice_pdfs(sf, odoo, dry_run=False)
        self.assertEqual(failed, 0)
        self.assertEqual(sf.writes, [])
        self.assertEqual(odoo.renders, [])
        self.assertIn("no opportunity RINV-2026-00001.pdf: skipped", out.getvalue())
        self.assertIn("no opportunity 1, failed 0", out.getvalue())

    def test_credit_note_of_an_invoice_with_no_opportunity_is_reported_too(self):
        moves = [move(500, "INV/2026/00478"), move(501, "RINV/2026/00001", move_type="out_refund", reversed_of=500)]
        odoo = self.odoo(moves, [inv_line(1000, 500, [])])  # the original has no sale line
        self.assertEqual(invoice_targets(odoo, None, True), {})

    def test_draft_credit_note_is_not_a_target(self):
        draft = move(501, "RINV/2026/00001", move_type="out_refund", reversed_of=500)
        draft["state"] = "draft"
        odoo = self.odoo([move(500, "INV/2026/00478"), draft], [inv_line(1000, 500, [100])])
        self.assertNotIn(501, invoice_targets(odoo, None, True))


class RefundDefaultTests(unittest.TestCase):
    """Credit notes are attached by default (19.0.1.8.19), and can be turned off in the environment."""

    def test_credit_notes_are_on_by_default_in_config_and_the_example_file(self):
        root = Path(__file__).resolve().parent
        self.assertIn('"SF_INVOICE_PDF_REFUNDS", "true"', (root / "config.py").read_text(encoding="utf-8"))
        self.assertIn("SF_INVOICE_PDF_REFUNDS=true", (root / ".env.example").read_text(encoding="utf-8"))



def _load_account_move():
    """The sf_connector model file, loaded against a stand-in for odoo (as the other model tests do)."""
    from connector.test_invoice_print_and_lines import _odoo_standin
    model = Path(__file__).resolve().parent.parent / "odoo_addons" / "sf_connector" / "models" / "account_move.py"
    with mock.patch.dict(sys.modules, _odoo_standin()):
        spec = importlib.util.spec_from_file_location("account_move_checksum_test", model)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class NormalisedChecksumTests(unittest.TestCase):
    """The checksum ignores the render time (wkhtmltopdf writes /CreationDate to the second) and nothing else."""

    def setUp(self):
        self.checksum = _load_account_move().normalised_checksum

    def pdf(self, when, body=b"invoice body"):
        return b"%PDF-1.4\n<< /CreationDate (D:" + when + b"Z) /Producer (wkhtmltopdf) >>\n" + body + b"\n%%EOF"

    def test_two_renders_of_the_same_content_have_the_same_checksum(self):
        a = self.pdf(b"20261208232649")
        b = self.pdf(b"20261208232650")
        self.assertNotEqual(hashlib.sha256(a).hexdigest(), hashlib.sha256(b).hexdigest())  # the raw bytes differ
        self.assertEqual(self.checksum(a), self.checksum(b))

    def test_different_content_has_a_different_checksum(self):
        self.assertNotEqual(self.checksum(self.pdf(b"20261208232649")),
                            self.checksum(self.pdf(b"20261208232649", body=b"invoice body, amount changed")))

    def test_the_blanked_date_has_the_same_length(self):
        # The stand-in date has the same number of digits, so the file size (BodyLength) is unaffected.
        module = _load_account_move()
        a = self.pdf(b"20261208232649")
        self.assertEqual(len(module._CREATION_DATE.sub(rb"\g<1>" + module._FIXED_CREATION_DATE, a)), len(a))


if __name__ == "__main__":
    unittest.main()
