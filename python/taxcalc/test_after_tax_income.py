#!/usr/bin/env python3
"""Unit tests for after_tax_income.py."""

from __future__ import annotations

from decimal import Decimal
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import after_tax_income as ati


class TestAfterTaxIncome(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tables = ati.load_tax_tables()

    def test_simple_single_2026_hand_verified(self) -> None:
        """Verify exact Federal + FICA + CA + SDI math on a clean $100k salary."""
        profile = ati.IncomeProfile(
            tax_year=2026,
            filing_status="single",
            salary=Decimal("100000"),
        )
        res = ati.estimate_taxes(profile, self.tables)

        # Federal: AGI 100,000 - Std Ded 16,100 = Taxable 83,900
        # 10% of 12,400 = 1,240
        # 12% of (50,400 - 12,400 = 38,000) = 4,560
        # 22% of (83,900 - 50,400 = 33,500) = 7,370
        # Total Fed Ordinary = 13,170.00
        self.assertEqual(res.fed_taxable_income, Decimal("83900.00"))
        self.assertEqual(res.fed_ordinary_tax, Decimal("13170.00"))
        self.assertEqual(res.fed_ltcg_tax, Decimal("0.00"))
        self.assertEqual(res.fed_niit_tax, Decimal("0.00"))

        # FICA: SS 6.2% = 6,200; Medicare 1.45% = 1,450; Addl Med = 0
        self.assertEqual(res.social_security_tax, Decimal("6200.00"))
        self.assertEqual(res.medicare_base_tax, Decimal("1450.00"))
        self.assertEqual(res.additional_medicare_tax, Decimal("0.00"))

        # California: AGI 100,000 - Std Ded 5,900 = Taxable 94,100
        # 1% * 11,456 = 114.56
        # 2% * (27,157 - 11,456 = 15,701) = 314.02
        # 4% * (42,861 - 27,157 = 15,704) = 628.16
        # 6% * (59,498 - 42,861 = 16,637) = 998.22
        # 8% * (75,197 - 59,498 = 15,699) = 1,255.92
        # 9.3% * (94,100 - 75,197 = 18,903) = 1,757.979
        # Base CA tax = 5,068.859 -> 5,068.86; minus credit 158 = 4,910.86
        self.assertEqual(res.ca_taxable_income, Decimal("94100.00"))
        self.assertEqual(res.ca_exemption_credit, Decimal("158.00"))
        self.assertEqual(res.ca_income_tax, Decimal("4910.86"))
        self.assertEqual(res.ca_mental_health_tax, Decimal("0.00"))
        # CA SDI 2026: 1.3% * 100,000 = 1,300.00
        self.assertEqual(res.ca_sdi_tax, Decimal("1300.00"))

        expected_total_tax = Decimal("13170.00") + Decimal("7650.00") + Decimal("6210.86")
        self.assertEqual(res.total_taxes, expected_total_tax)
        self.assertEqual(res.net_take_home, Decimal("100000.00") - expected_total_tax)

        # Marginal W-2 rate at $100k: Fed 22% + SS 6.2% + Med 1.45% + CA 9.3% + SDI 1.3% = 40.25%
        self.assertEqual(res.marginal_w2_rate, Decimal("0.4025"))

    def test_pretax_deduction_distinctions_401k_sec125_hsa(self) -> None:
        """Verify 401k vs Section 125 vs HSA taxability across Fed, FICA, CA, SDI."""
        profile = ati.IncomeProfile(
            tax_year=2026,
            filing_status="single",
            salary=Decimal("150000"),
            traditional_401k=Decimal("24500"),
            section_125=Decimal("4000"),
            hsa=Decimal("4400"),
            other_pretax=Decimal("1000"),
        )
        res = ati.estimate_taxes(profile, self.tables)

        # FICA wages = 150,000 - 4,000 (sec125) - 4,400 (hsa) = 141,600 (401k & other do NOT reduce)
        self.assertEqual(res.fica_wages, Decimal("141600.00"))
        # CA SDI wages = 150,000 - 4,000 (sec125) = 146,000 (401k AND HSA stay taxable for SDI)
        self.assertEqual(res.ca_sdi_wages, Decimal("146000.00"))
        # Fed AGI = 150,000 - 24,500 - 4,000 - 4,400 - 1,000 = 116,100
        self.assertEqual(res.fed_agi, Decimal("116100.00"))
        # CA AGI = 150,000 - 24,500 - 4,000 - 1,000 = 120,500 (HSA added back!)
        self.assertEqual(res.ca_agi, Decimal("120500.00"))
        self.assertEqual(res.ca_agi - res.fed_agi, Decimal("4400.00"))
        self.assertEqual(res.tax_advantaged_savings, Decimal("28900.00"))
        self.assertEqual(res.net_plus_savings - res.net_take_home, Decimal("28900.00"))
        self.assertTrue(any("HSA non-conformity" in w for w in res.warnings))

    def test_ltcg_stacking_across_0_and_15_brackets(self) -> None:
        """Verify LTCG stacks on top of ordinary taxable income at 0% -> 15% boundary."""
        # Single 2026: Std Ded 16,100; 0% LTCG ceiling 49,450.
        # Salary 56,100 -> ordinary taxable = 40,000.
        # LTCG 20,000 -> first 9,450 at 0%, remaining 10,550 at 15% = 1,582.50.
        profile = ati.IncomeProfile(
            tax_year=2026,
            filing_status="single",
            salary=Decimal("56100"),
            long_term_cap_gains=Decimal("20000"),
        )
        res = ati.estimate_taxes(profile, self.tables)
        self.assertEqual(res.fed_ordinary_taxable, Decimal("40000.00"))
        self.assertEqual(res.fed_preferential_taxable, Decimal("20000.00"))
        self.assertEqual(res.fed_ltcg_tax, Decimal("1582.50"))
        # California taxes LTCG at ordinary rates (no preferential rate): CA AGI = 76,100
        self.assertEqual(res.ca_agi, Decimal("76100.00"))

    def test_niit_and_additional_medicare_and_ss_cap_and_mh_tax(self) -> None:
        """Verify high-earner taxes: SS cap, Addl Medicare, NIIT, CA MH tax, CA credit phaseout."""
        profile = ati.IncomeProfile(
            tax_year=2026,
            filing_status="single",
            salary=Decimal("900000"),
            bonus=Decimal("100000"),
            rsu=Decimal("100000"),
            long_term_cap_gains=Decimal("200000"),
            qualified_dividends=Decimal("50000"),
            taxable_interest=Decimal("10000"),
        )
        res = ati.estimate_taxes(profile, self.tables)

        # FICA wages = 1,100,000 -> SS capped at 184,500 * 6.2% = 11,439.00
        self.assertEqual(res.social_security_tax, Decimal("11439.00"))
        # Addl Medicare = (1,100,000 - 200,000) * 0.9% = 8,100.00
        self.assertEqual(res.additional_medicare_tax, Decimal("8100.00"))
        # NIIT = min(NII=260,000, MAGI-200k=1,160,000) * 3.8% = 9,880.00
        self.assertEqual(res.fed_niit_tax, Decimal("9880.00"))
        # CA Mental Health Tax: CA taxable = 1,360,000 - 5,900 = 1,354,100 -> 1% of 354,100 = 3,541.00
        self.assertEqual(res.ca_mental_health_tax, Decimal("3541.00"))
        # CA Exemption Credit fully phased out well above $260,778
        self.assertEqual(res.ca_exemption_credit, Decimal("0.00"))
        # CA SDI uncapped: 1.3% * 1,100,000 = 14,300.00
        self.assertEqual(res.ca_sdi_tax, Decimal("14300.00"))

        # Marginal rates at top brackets:
        # W-2: Fed 37% + Med 1.45% + Addl Med 0.9% + CA 12.3% + CA MH 1% + CA SDI 1.3% = 53.95%
        self.assertEqual(res.marginal_w2_rate, Decimal("0.5395"))
        # LTCG: Fed 20% + NIIT 3.8% + CA 12.3% + CA MH 1% = 37.1%
        self.assertEqual(res.marginal_ltcg_rate, Decimal("0.371"))
        # STCG: Fed 37% + NIIT 3.8% + CA 12.3% + CA MH 1% = 54.1%
        self.assertEqual(res.marginal_stcg_rate, Decimal("0.541"))

    def test_niit_capped_by_magi_excess(self) -> None:
        """When MAGI barely exceeds threshold, NIIT applies to excess MAGI, not full NII."""
        # Single threshold $200,000; AGI = $210,000 -> excess = $10,000; NII = $50,000.
        # NIIT = 3.8% * $10,000 = $380.00
        profile = ati.IncomeProfile(
            tax_year=2026,
            filing_status="single",
            salary=Decimal("160000"),
            long_term_cap_gains=Decimal("50000"),
        )
        res = ati.estimate_taxes(profile, self.tables)
        self.assertEqual(res.fed_niit_tax, Decimal("380.00"))

    def test_ca_exemption_credit_partial_phaseout_single_and_mfs(self) -> None:
        """Verify FTB Form 540 ceiling-step phaseout ($2,500 Single vs $1,250 MFS)."""
        # Single threshold 2026: $260,778. AGI = $260,779 -> 1 step -> -$6 => $152.
        p_single = ati.IncomeProfile(
            tax_year=2026,
            filing_status="single",
            salary=Decimal("260779"),
        )
        res_single = ati.estimate_taxes(p_single, self.tables)
        self.assertEqual(res_single.ca_exemption_credit, Decimal("152.00"))

        # MFS threshold 2026: $260,778; increment $1,250. Excess = $1,251 -> 2 steps -> -$12 => $146.
        p_mfs = ati.IncomeProfile(
            tax_year=2026,
            filing_status="mfs",
            salary=Decimal("262029"),
        )
        res_mfs = ati.estimate_taxes(p_mfs, self.tables)
        self.assertEqual(res_mfs.ca_exemption_credit, Decimal("146.00"))

    def test_schedule_d_capital_loss_netting_and_carryover(self) -> None:
        """Verify ST/LT loss netting, $3k ($1.5k MFS) deduction cap, and ST-first carryover."""
        # Case 1: ST carryover offsets LT gain partially
        p1 = ati.IncomeProfile(
            tax_year=2026,
            filing_status="single",
            salary=Decimal("120000"),
            long_term_cap_gains=Decimal("10000"),
            cap_loss_carryover_st=Decimal("4000"),
        )
        r1 = ati.estimate_taxes(p1, self.tables)
        self.assertEqual(r1.taxable_ltcg, Decimal("6000.00"))
        self.assertEqual(r1.cap_loss_deduction, Decimal("0.00"))
        self.assertEqual(r1.fed_agi, Decimal("126000.00"))

        # Case 2: Both ST and LT net losses -> ST used first toward $3,000 cap
        p2 = ati.IncomeProfile(
            tax_year=2026,
            filing_status="single",
            salary=Decimal("120000"),
            short_term_cap_gains=Decimal("-2000"),
            long_term_cap_gains=Decimal("-5000"),
        )
        r2 = ati.estimate_taxes(p2, self.tables)
        self.assertEqual(r2.cap_loss_deduction, Decimal("3000.00"))
        self.assertEqual(r2.new_carryover_st, Decimal("0.00"))
        self.assertEqual(r2.new_carryover_lt, Decimal("4000.00"))
        self.assertEqual(r2.fed_agi, Decimal("117000.00"))
        # Next $1 of LTCG is absorbed by remaining carryover -> 0% marginal tax
        self.assertEqual(r2.marginal_ltcg_rate, Decimal("0"))

        # Case 3: MFS capital loss deduction capped at $1,500
        p3 = ati.IncomeProfile(
            tax_year=2026,
            filing_status="mfs",
            salary=Decimal("120000"),
            cap_loss_carryover_lt=Decimal("5000"),
        )
        r3 = ati.estimate_taxes(p3, self.tables)
        self.assertEqual(r3.cap_loss_deduction, Decimal("1500.00"))
        self.assertEqual(r3.new_carryover_lt, Decimal("3500.00"))

    def test_2027_limits_and_sdi_rate(self) -> None:
        """Verify 2027 SS wage base ($192,300), Fed std ded ($33,200 MFJ), and CA SDI (1.4%)."""
        profile = ati.IncomeProfile(
            tax_year=2027,
            filing_status="mfj",
            salary=Decimal("250000"),
            traditional_401k=Decimal("25500"),
        )
        res = ati.estimate_taxes(profile, self.tables)
        self.assertEqual(res.fed_standard_deduction, Decimal("33200.00"))
        # SS 2027 cap: 192,300 * 6.2% = 11,922.60
        self.assertEqual(res.social_security_tax, Decimal("11922.60"))
        # CA SDI 2027: 1.4% * 250,000 = 3,500.00
        self.assertEqual(res.ca_sdi_tax, Decimal("3500.00"))
        self.assertEqual(res.table_status, "preliminary_ca_ftb")

    def test_config_toml_json_and_cli_override_and_interactive(self) -> None:
        """Verify TOML/JSON config load/save, CLI overrides, JSON output, and interactive prompts."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            toml_path = tmp / "plan.toml"
            json_path = tmp / "plan.json"

            sample = ati.IncomeProfile(
                tax_year=2026,
                filing_status="hoh",
                salary=Decimal("180000"),
                bonus=Decimal("20000"),
                long_term_cap_gains=Decimal("15000"),
                traditional_401k=Decimal("24500"),
                section_125=Decimal("3000"),
                hsa=Decimal("4400"),
            )
            ati.save_config_file(sample, toml_path)
            ati.save_config_file(sample, json_path)

            loaded_toml = ati.build_profile_from_dict(
                ati.load_config_file(toml_path)
            )
            loaded_json = ati.build_profile_from_dict(
                ati.load_config_file(json_path)
            )
            self.assertEqual(loaded_toml, sample)
            self.assertEqual(loaded_json, sample)

            # CLI override + --json output
            stdout_buf = io.StringIO()
            with mock.patch("sys.stdout", stdout_buf):
                rc = ati.main(
                    [
                        "--config",
                        str(toml_path),
                        "--ltcg",
                        "30000",
                        "--year",
                        "2027",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            parsed = json.loads(stdout_buf.getvalue())
            self.assertEqual(parsed["profile"]["tax_year"], 2027)
            self.assertEqual(parsed["profile"]["long_term_cap_gains"], 30000.0)
            self.assertEqual(parsed["profile"]["filing_status"], "hoh")
            self.assertAlmostEqual(
                parsed["summary"]["net_take_home"]["monthly_avg"],
                round(parsed["summary"]["net_take_home"]["annual"] / 12, 2),
                places=2,
            )
            self.assertAlmostEqual(
                parsed["summary"]["net_take_home"]["biweekly"],
                round(parsed["summary"]["net_take_home"]["annual"] / 26, 2),
                places=2,
            )

            # Interactive mode with mocked answers
            answers = iter(
                [
                    "2026",    # tax year
                    "single",  # filing status
                    "150000",  # salary
                    "0",       # bonus
                    "0",       # rsu
                    "24500",   # 401k
                    "2400",    # sec 125
                    "4400",    # hsa
                    "0",       # other pretax
                    "1000",    # stcg
                    "5000",    # ltcg
                    "0",       # carryover st
                    "0",       # carryover lt
                    "0",       # qual div
                    "0",       # ord div
                    "0",       # interest
                ]
            )
            interactive_out = io.StringIO()
            with (
                mock.patch("builtins.input", side_effect=lambda _: next(answers)),
                mock.patch("sys.stdout", interactive_out),
            ):
                rc_i = ati.main(["--interactive"])
            self.assertEqual(rc_i, 0)
            self.assertIn("NET TAKE-HOME PAY (CASH)", interactive_out.getvalue())


if __name__ == "__main__":
    unittest.main()
