# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).
"""Month-end revaluation in a company whose currency is not the invoice's.

Worked example: an INR company invoices USD 10,000.

    15 Jan  invoice at 92.31             receivable 923,100.00
    31 Jan  revalue at 92.98             gain 6,700.00 (unrealised)
    01 Feb  reverse the revaluation      receivable back to 923,100.00
    10 Feb  paid at 93.50                gain 11,900.00 (realised, by Odoo)

Needs no demo data.
"""

from odoo import Command, fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon


@tagged("post_install", "-at_install")
class TestRevaluationWorkedExample(AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        inr = cls.env.ref("base.INR")
        inr.active = True
        cls.company = cls.setup_other_company(name="INR company", currency_id=inr.id)[
            "company"
        ]
        cls.env = cls.env(
            context=dict(cls.env.context, allowed_company_ids=[cls.company.id])
        )
        cls.usd = cls.env.ref("base.USD")
        cls.usd.active = True
        cls.usd.rate_ids.filtered(lambda r: r.company_id == cls.company).unlink()
        cls.env["res.currency.rate"].create(
            [
                {
                    "name": day,
                    "rate": 1 / inr_per_usd,
                    "currency_id": cls.usd.id,
                    "company_id": cls.company.id,
                }
                for day, inr_per_usd in (
                    ("2026-01-01", 92.31),
                    ("2026-01-31", 92.98),
                    ("2026-02-10", 93.50),
                )
            ]
        )
        cls.gain_account = cls.company.income_currency_exchange_account_id
        cls.company.write(
            {
                "revaluation_gain_account_id": cls.gain_account.id,
                "revaluation_loss_account_id": (
                    cls.company.expense_currency_exchange_account_id.id
                ),
                "currency_reval_journal_id": (
                    cls.company.currency_exchange_journal_id.id
                ),
                "auto_post_entries": True,
            }
        )
        cls.partner = cls.env["res.partner"].create({"name": "USD customer"})
        cls.invoice = cls.env["account.move"].create(
            {
                "move_type": "out_invoice",
                "partner_id": cls.partner.id,
                "currency_id": cls.usd.id,
                "invoice_date": "2026-01-15",
                "invoice_line_ids": [
                    Command.create(
                        {"name": "Services", "price_unit": 10000.0, "tax_ids": []}
                    )
                ],
            }
        )
        cls.invoice.action_post()
        cls.receivable = cls.invoice.line_ids.filtered(
            lambda line: line.account_id.account_type == "asset_receivable"
        ).account_id

    def _balance(self, account):
        lines = self.env["account.move.line"].search(
            [("account_id", "=", account.id), ("parent_state", "=", "posted")]
        )
        return sum(lines.mapped("balance"))

    def _revalue(self, day):
        """Run the wizard as a user would: only the date is filled in."""
        wizard = self.env["wizard.currency.revaluation"].create(
            {"revaluation_date": day}
        )
        return wizard.revaluate_currency()

    def _reverse(self, end_day, posting_day):
        wizard = self.env["wizard.reverse.currency.revaluation"].create(
            {
                "revaluation_interval_end_date": end_day,
                "reverse_posting_date": posting_day,
            }
        )
        wizard.onchange_revaluation_interval_dates()
        wizard.reverse_revaluate_currency()

    def test_month_end_gain(self):
        self.assertAlmostEqual(self._balance(self.receivable), 923100.00)
        self._revalue("2026-01-31")
        self.assertAlmostEqual(self._balance(self.receivable), 929800.00)
        self.assertAlmostEqual(self._balance(self.gain_account), -6700.00)

    def test_reverse_then_realised(self):
        self._revalue("2026-01-31")
        self._reverse("2026-01-31", "2026-02-01")
        self.assertAlmostEqual(self._balance(self.receivable), 923100.00)
        self.assertAlmostEqual(self._balance(self.gain_account), 0.00)

        self.env["account.payment.register"].with_context(
            active_model="account.move", active_ids=self.invoice.ids
        ).create({"payment_date": "2026-02-10"})._create_payments()

        self.assertIn(self.invoice.payment_state, ("paid", "in_payment"))
        self.assertAlmostEqual(self._balance(self.receivable), 0.00)
        self.assertAlmostEqual(self._balance(self.gain_account), -11900.00)

    def test_second_month_still_open(self):
        """An invoice still open a month later is revalued again."""
        self.env["res.currency.rate"].create(
            {
                "name": "2026-02-28",
                "rate": 1 / 92.00,
                "currency_id": self.usd.id,
                "company_id": self.company.id,
            }
        )
        self._revalue("2026-01-31")
        self._reverse("2026-01-31", "2026-02-01")
        self._revalue("2026-02-28")
        # 92.00 is below the invoice rate: a loss of 3,100.00.
        self.assertAlmostEqual(self._balance(self.receivable), 920000.00)
        self.assertAlmostEqual(self._balance(self.gain_account), 0.00)
        loss_account = self.company.expense_currency_exchange_account_id
        self.assertAlmostEqual(self._balance(loss_account), 3100.00)

    def test_other_company_untouched(self):
        """With both companies active, only the journal's company is revalued."""
        other = self.company_data["company"]
        self.env = self.env(
            context=dict(
                self.env.context, allowed_company_ids=[self.company.id, other.id]
            )
        )
        moves_before = self.env["account.move"].search([("company_id", "=", other.id)])
        self._revalue("2026-01-31")
        moves_after = self.env["account.move"].search([("company_id", "=", other.id)])
        self.assertEqual(moves_after, moves_before)
        self.assertAlmostEqual(self._balance(self.gain_account), -6700.00)
        self.assertEqual(fields.Date.to_string(self.invoice.date), "2026-01-15")

    def test_reverse_nothing_to_reverse(self):
        """A clear message, not a crash, when there is nothing to reverse."""
        wizard = self.env["wizard.reverse.currency.revaluation"].create(
            {"revaluation_interval_end_date": "2026-01-31"}
        )
        wizard.onchange_revaluation_interval_dates()
        with self.assertRaises(UserError):
            wizard.reverse_revaluate_currency()
