"""Print, Send and the saved invoice PDF for customer invoices and credit notes: always the company's own layout. A
partner's template is ignored, Odoo's standard layouts are never used, and the Send wizard does not offer them.
Several invoices render each with their company's report and come back in the order asked for.
The modules are loaded against a stand-in for odoo (base classes and the environment are simple fakes). No Odoo needed.

Run from the repo root:  python -m unittest connector.test_invoice_send_and_print
"""
import importlib.util
import sys
import types
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
MODELS = ROOT / "odoo_addons" / "sf_connector" / "models"


def load(name, filename, base):
    """Load one model file with models.Model / AbstractModel bound to the given fake base class."""
    odoo = types.ModuleType("odoo")
    odoo.models = types.SimpleNamespace(Model=base, AbstractModel=base)
    odoo.api = types.SimpleNamespace(model=lambda f: f)
    odoo.fields = _Anything()
    exceptions = types.ModuleType("odoo.exceptions")
    exceptions.UserError = type("UserError", (Exception,), {})
    odoo.exceptions = exceptions
    with mock.patch.dict(sys.modules, {"odoo": odoo, "odoo.exceptions": exceptions}):
        spec = importlib.util.spec_from_file_location(name, MODELS / filename)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class _Anything:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class Company:
    def __init__(self, cid, layout):
        self.id = cid
        self.sf_invoice_layout = layout


class Move:
    def __init__(self, mid, move_type="out_invoice", company=None, partner_choice=None):
        self.id = mid
        self.move_type = move_type
        self.company_id = company
        self.commercial_partner_id = types.SimpleNamespace(
            with_company=lambda c: types.SimpleNamespace(invoice_template_pdf_report_id=partner_choice))

    def _sf_invoice_report_xmlid(self):
        return ("sf_connector.report_sf_invoice_gamma" if self.company_id.sf_invoice_layout == "gamma"
                else "sf_connector.report_sf_invoice_llc")


class Report:
    def __init__(self, name, report_name="sf_connector.report_sf_invoice", model="account.move",
                 report_id=None, is_invoice_report=False):
        self.name = name
        self.report_name = report_name
        self.model = model
        self.id = report_id if report_id is not None else id(self)
        self.is_invoice_report = is_invoice_report


class FakeEnv(dict):
    """ref(xmlid) gives a report stand-in; env['account.move'].browse gives the moves by id."""
    def __init__(self, moves):
        by_id = {m.id: m for m in moves}
        super().__init__({"account.move": types.SimpleNamespace(browse=lambda ids: [by_id[i] for i in ids])})
        self.refs = {}

    def ref(self, xmlid):
        return self.refs.setdefault(xmlid, Report(xmlid, report_name="sf_connector.report_sf_invoice"))


class RenderBase:
    """The Odoo renderer, as far as these tests need it: one stream per id, pdf."""
    def __init__(self, env, report):
        self.env = env
        self.report = report
        self.calls = []

    def with_company(self, company_id):
        return self

    def _get_report(self, report_ref):
        return report_ref if isinstance(report_ref, Report) else self.report

    def _pre_render_qweb_pdf(self, report_ref, res_ids=None, data=None):
        self.calls.append((getattr(report_ref, "name", report_ref), list(res_ids)))
        return OrderedDict((i, {"stream": f"pdf-{i}"}) for i in res_ids), "pdf"


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.llc, self.gamma = Company(1, "llc"), Company(2, "gamma")

    def render(self, moves, report, res_ids):
        module = load("ir_actions_report_under_test", "ir_actions_report.py", RenderBase)
        instance = module.IrActionsReport(FakeEnv(moves), report)  # the Odoo renderer is the base class
        result = instance._pre_render_qweb_pdf(report, res_ids=res_ids)
        return result, instance.calls

    def test_mixed_companies_each_render_with_their_own_report_and_keep_the_order(self):
        moves = [Move(1, company=self.llc), Move(2, company=self.gamma), Move(3, company=self.llc)]
        (streams, kind), calls = self.render(moves, Report("standard", report_name="account.report_invoice_with_payments",
                                                          model="account.move"), [3, 1, 2])
        self.assertEqual(kind, "pdf")
        self.assertEqual(list(streams.keys()), [3, 1, 2])  # the order asked for
        names = sorted(name for name, _ in calls)
        self.assertEqual(names, ["sf_connector.report_sf_invoice_gamma", "sf_connector.report_sf_invoice_llc"])
        self.assertIn(("sf_connector.report_sf_invoice_llc", [3, 1]), calls)  # in the order asked for
        self.assertIn(("sf_connector.report_sf_invoice_gamma", [2]), calls)

    def test_our_own_report_is_split_by_company_too(self):
        moves = [Move(1, company=self.gamma), Move(2, company=self.llc)]
        (streams, _), calls = self.render(moves, Report("ours"), [1, 2])
        self.assertEqual(sorted(streams.keys()), [1, 2])
        self.assertEqual(len(calls), 2)

    def test_bills_and_other_documents_are_left_to_odoo(self):
        moves = [Move(1, move_type="in_invoice", company=self.llc)]
        (streams, kind), calls = self.render(moves, Report("standard", report_name="account.report_invoice_with_payments",
                                                          model="account.move"), [1])
        self.assertEqual(calls, [("standard", [1])])  # rendered once, with the report asked for

    def test_standard_pdf_without_payment_is_rendered_with_ours_too(self):
        moves = [Move(1, company=self.llc)]
        (streams, kind), calls = self.render(moves, Report("PDF without Payment", report_name="account.report_invoice",
                                                          model="account.move"), [1])
        self.assertEqual(calls, [("sf_connector.report_sf_invoice_llc", [1])])

    def test_other_reports_are_left_to_odoo(self):
        moves = [Move(1, company=self.llc)]
        (streams, kind), calls = self.render(moves, Report("payment receipt", report_name="account.report_payment_receipt",
                                                          model="account.payment"), [1])
        self.assertEqual(calls, [("payment receipt", [1])])


class DefaultReportTests(unittest.TestCase):
    """Account send's default PDF report, as Print and the wizard use it."""

    def setUp(self):
        class Base:
            def __init__(self, env):
                self.env = env

            def _get_default_pdf_report_id(self, move):
                return "STANDARD"
        self.Base = Base
        self.module = load("account_move_send_under_test", "account_move_send.py", Base)
        self.company = Company(2, "gamma")

    def env(self):
        return types.SimpleNamespace(ref=lambda xmlid: f"OURS:{xmlid}")

    def send(self, move):
        return self.module.AccountMoveSend(self.env())._get_default_pdf_report_id(move)

    def test_customer_invoice_gets_its_company_layout(self):
        self.assertEqual(self.send(Move(1, company=self.company)), "OURS:sf_connector.report_sf_invoice_gamma")

    def test_credit_note_gets_its_company_layout(self):
        self.assertEqual(self.send(Move(2, move_type="out_refund", company=Company(1, "llc"))),
                         "OURS:sf_connector.report_sf_invoice_llc")

    def test_partner_template_is_ignored_for_customer_documents(self):
        self.assertEqual(self.send(Move(3, company=self.company, partner_choice="PARTNER")),
                         "OURS:sf_connector.report_sf_invoice_gamma")

    def test_partner_standard_layout_is_ignored_too(self):
        self.assertEqual(self.send(Move(5, company=Company(1, "llc"), partner_choice="Invoice PDF")),
                         "OURS:sf_connector.report_sf_invoice_llc")

    def test_bills_keep_odoos_default(self):
        self.assertEqual(self.send(Move(4, move_type="in_invoice", company=self.company)), "STANDARD")


class Reports(list):
    """Stand-in for an ir.actions.report recordset: filtered() returns the same kind."""
    def filtered(self, function):
        return Reports([r for r in self if function(r)])


LLC_REPORT = Report("Invoice (mTab LLC)", report_id=11, is_invoice_report=True)
GAMMA_REPORT = Report("Invoice (G.A.M.M.A)", report_id=12, is_invoice_report=True)
OWN_BY_XMLID = {"sf_connector.report_sf_invoice_llc": LLC_REPORT, "sf_connector.report_sf_invoice_gamma": GAMMA_REPORT}


def own_report_of(move):
    """Stand-in for env.ref(move._sf_invoice_report_xmlid())."""
    return OWN_BY_XMLID[move._sf_invoice_report_xmlid()]


class WizardChoiceTests(unittest.TestCase):
    """The Send wizard's choices: Odoo's standard layouts are removed for customer documents, and only the move's own
    company report is offered (never the other company's)."""

    def setUp(self):
        self.module = load("account_move_under_test", "account_move.py", object)
        self.llc, self.gamma = Company(1, "llc"), Company(2, "gamma")
        self.reports = Reports([Report("Invoice PDF", "account.report_invoice_with_payments", report_id=1),
                                Report("PDF without Payment", "account.report_invoice", report_id=2),
                                LLC_REPORT, GAMMA_REPORT])

    def choices(self, moves):
        return [r.name for r in self.module.sf_without_standard_reports(self.reports, moves, own_report_of)]

    def test_llc_invoice_gets_only_the_llc_report(self):
        self.assertEqual(self.choices([Move(1, company=self.llc)]), ["Invoice (mTab LLC)"])

    def test_gamma_invoice_gets_only_the_gamma_report(self):
        self.assertEqual(self.choices([Move(1, company=self.gamma)]), ["Invoice (G.A.M.M.A)"])

    def test_credit_notes_get_only_their_own_company_report(self):
        self.assertEqual(self.choices([Move(1, move_type="out_refund", company=self.llc)]), ["Invoice (mTab LLC)"])
        self.assertEqual(self.choices([Move(1, move_type="out_refund", company=self.gamma)]), ["Invoice (G.A.M.M.A)"])

    def test_selection_across_companies_offers_each_own_report_only(self):
        self.assertEqual(self.choices([Move(1, company=self.llc), Move(2, company=self.gamma)]),
                         ["Invoice (mTab LLC)", "Invoice (G.A.M.M.A)"])

    def test_bills_keep_odoos_choices(self):
        self.assertEqual(len(self.choices([Move(1, move_type="in_invoice", company=self.llc)])), 4)

    def test_mixed_selection_keeps_odoos_choices(self):
        self.assertEqual(len(self.choices([Move(1, company=self.llc), Move(2, move_type="in_invoice", company=self.llc)])), 4)

    def test_no_customer_document_choice_is_empty(self):
        for company in (self.llc, self.gamma):
            self.assertTrue(self.choices([Move(1, company=company)]))


class ReportFlagTests(unittest.TestCase):
    """Odoo offers and checks invoice reports by is_invoice_report (account/models/account_move.py,
    _get_available_action_reports; account/models/account_move_send.py, _check_invoice_report). Both company reports
    must set it."""

    def setUp(self):
        import xml.etree.ElementTree as ET
        tree = ET.parse(ROOT / "odoo_addons" / "sf_connector" / "report" / "report_invoice.xml")
        self.records = {r.get("id"): r for r in tree.iter("record") if r.get("model") == "ir.actions.report"}

    def flag(self, xmlid):
        for field in self.records[xmlid].iter("field"):
            if field.get("name") == "is_invoice_report":
                return field.text.strip()
        return None

    def test_llc_report_is_an_invoice_report(self):
        self.assertEqual(self.flag("report_sf_invoice_llc"), "True")

    def test_gamma_report_is_an_invoice_report(self):
        self.assertEqual(self.flag("report_sf_invoice_gamma"), "True")

    def test_both_reports_render_the_same_template(self):
        for xmlid in ("report_sf_invoice_llc", "report_sf_invoice_gamma"):
            report_name = [f for f in self.records[xmlid].iter("field") if f.get("name") == "report_name"][0].text
            self.assertEqual(report_name, "sf_connector.report_sf_invoice")


class SendCheckTests(unittest.TestCase):
    """Generate runs Odoo's _check_sending_data, which calls _check_invoice_report for every send, download-only
    included. Its rule (account/models/account_move_send.py): the default report must be an invoice report. The
    check is reproduced here with our default report, for both companies."""

    @staticmethod
    def check_invoice_report(default_report, pdf_report=None, available=True):
        # The second condition of Odoo's _check_invoice_report; pdf_report is only checked when one is chosen.
        if pdf_report is not None and not available:
            return "error"
        if not default_report.is_invoice_report:
            return "error"
        return "ok"

    def setUp(self):
        class Base:
            def __init__(self, env):
                self.env = env

            def _get_default_pdf_report_id(self, move):
                return "STANDARD"
        self.module = load("account_move_send_under_test", "account_move_send.py", Base)

    def default_for(self, company):
        env = types.SimpleNamespace(ref=lambda xmlid: OWN_BY_XMLID[xmlid])
        return self.module.AccountMoveSend(env)._get_default_pdf_report_id(Move(1, company=company))

    def test_download_only_passes_for_llc(self):
        self.assertEqual(self.check_invoice_report(self.default_for(Company(1, "llc"))), "ok")

    def test_download_only_passes_for_gamma(self):
        self.assertEqual(self.check_invoice_report(self.default_for(Company(2, "gamma"))), "ok")

    def test_the_check_fails_without_the_flag(self):
        # The state before this fix: the report is not an invoice report, so every Generate was refused.
        self.assertEqual(self.check_invoice_report(Report("ours", report_id=99, is_invoice_report=False)), "error")

    def test_default_is_the_move_company_report(self):
        self.assertIs(self.default_for(Company(1, "llc")), LLC_REPORT)
        self.assertIs(self.default_for(Company(2, "gamma")), GAMMA_REPORT)


if __name__ == "__main__":
    unittest.main()
