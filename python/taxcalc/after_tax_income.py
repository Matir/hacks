#!/usr/bin/env python3
"""Estimate after-tax income for Federal + California (2026 / 2027).

Supports JSON/TOML config files, CLI flags (which override config values),
and an interactive prompt mode. Displays annual, monthly average (/12), and
biweekly (/26) amounts.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
import json
from pathlib import Path
import sys
import tomllib
from typing import Any

ZERO = Decimal("0")
ONE = Decimal("1")
CENT = Decimal("0.01")
MONTHS_PER_YEAR = Decimal("12")
BIWEEKLY_PERIODS_PER_YEAR = Decimal("26")

DEFAULT_TAX_TABLES_PATH = Path(__file__).resolve().parent / "tax_tables.json"
VALID_FILING_STATUSES = ("single", "mfj", "mfs", "hoh")
FILING_STATUS_LABELS = {
    "single": "Single",
    "mfj": "Married Filing Jointly",
    "mfs": "Married Filing Separately",
    "hoh": "Head of Household",
}
FILING_STATUS_ALIASES = {
    "s": "single",
    "single": "single",
    "mfj": "mfj",
    "married": "mfj",
    "married_filing_jointly": "mfj",
    "joint": "mfj",
    "mfs": "mfs",
    "married_filing_separately": "mfs",
    "separate": "mfs",
    "hoh": "hoh",
    "head_of_household": "hoh",
}


def d(value: Any) -> Decimal:
    """Convert numeric/string values cleanly to Decimal without binary float noise."""
    if isinstance(value, Decimal):
        return value
    if value is None:
        return ZERO
    if isinstance(value, bool):
        raise ValueError(f"Expected numeric value, got boolean: {value!r}")
    text = str(value).strip().replace(",", "").replace("$", "")
    if not text:
        return ZERO
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric value: {value!r}") from exc


def money(value: Decimal) -> Decimal:
    """Round a Decimal to 2 decimal places (standard half-up currency rounding)."""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def normalize_filing_status(raw: str) -> str:
    key = raw.strip().lower().replace("-", "_").replace(" ", "_")
    if key not in FILING_STATUS_ALIASES:
        valid = ", ".join(VALID_FILING_STATUSES)
        raise ValueError(
            f"Unsupported filing status {raw!r}. Choose one of: {valid}."
        )
    return FILING_STATUS_ALIASES[key]


@dataclass(frozen=True)
class IncomeProfile:
    """User income and pre-tax deduction inputs."""

    tax_year: int = 2026
    filing_status: str = "single"
    # Earned W-2 income
    salary: Decimal = ZERO
    bonus: Decimal = ZERO
    rsu: Decimal = ZERO
    # Investment income
    short_term_cap_gains: Decimal = ZERO
    long_term_cap_gains: Decimal = ZERO
    cap_loss_carryover_st: Decimal = ZERO
    cap_loss_carryover_lt: Decimal = ZERO
    qualified_dividends: Decimal = ZERO
    ordinary_dividends: Decimal = ZERO
    taxable_interest: Decimal = ZERO
    # Pre-tax deductions
    traditional_401k: Decimal = ZERO
    section_125: Decimal = ZERO
    hsa: Decimal = ZERO
    other_pretax: Decimal = ZERO

    def validate(self) -> None:
        if self.filing_status not in VALID_FILING_STATUSES:
            raise ValueError(f"Invalid filing_status: {self.filing_status!r}")
        non_negative_fields = (
            "salary",
            "bonus",
            "rsu",
            "cap_loss_carryover_st",
            "cap_loss_carryover_lt",
            "qualified_dividends",
            "ordinary_dividends",
            "taxable_interest",
            "traditional_401k",
            "section_125",
            "hsa",
            "other_pretax",
        )
        for field_name in non_negative_fields:
            if getattr(self, field_name) < ZERO:
                raise ValueError(f"{field_name} cannot be negative.")


@dataclass(frozen=True)
class TaxBreakdown:
    """Full Federal + California tax and take-home calculation output."""

    profile: IncomeProfile
    table_status: str
    table_notes: tuple[str, ...]
    warnings: tuple[str, ...]
    # Gross income
    gross_w2: Decimal
    gross_investment_income: Decimal
    gross_income: Decimal
    # Capital gains netting
    taxable_stcg: Decimal
    taxable_ltcg: Decimal
    cap_loss_deduction: Decimal
    new_carryover_st: Decimal
    new_carryover_lt: Decimal
    # Deductions
    total_pretax_deductions: Decimal
    tax_advantaged_savings: Decimal
    # Wage / income bases
    fica_wages: Decimal
    ca_sdi_wages: Decimal
    fed_agi: Decimal
    fed_standard_deduction: Decimal
    fed_taxable_income: Decimal
    fed_ordinary_taxable: Decimal
    fed_preferential_taxable: Decimal
    ca_agi: Decimal
    ca_standard_deduction: Decimal
    ca_taxable_income: Decimal
    # Federal taxes
    fed_ordinary_tax: Decimal
    fed_ltcg_tax: Decimal
    fed_niit_tax: Decimal
    social_security_tax: Decimal
    medicare_base_tax: Decimal
    additional_medicare_tax: Decimal
    total_federal_income_tax: Decimal
    total_fica_tax: Decimal
    total_federal_all_taxes: Decimal
    # California taxes
    ca_base_tax: Decimal
    ca_exemption_credit: Decimal
    ca_income_tax: Decimal
    ca_mental_health_tax: Decimal
    ca_sdi_tax: Decimal
    total_california_taxes: Decimal
    # Totals & Net
    total_taxes: Decimal
    net_take_home: Decimal
    net_plus_savings: Decimal
    # Rates (as decimals, e.g. 0.3125 for 31.25%)
    effective_total_tax_rate: Decimal
    effective_fed_income_rate: Decimal
    effective_ca_income_rate: Decimal
    marginal_w2_rate: Decimal
    marginal_ltcg_rate: Decimal
    marginal_stcg_rate: Decimal


def load_tax_tables(path: Path = DEFAULT_TAX_TABLES_PATH) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Tax tables file not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or not data:
        raise ValueError(f"Invalid tax tables structure in {path}")
    return data


def calc_progressive_tax(
    taxable_income: Decimal,
    brackets: list[list[Any]],
) -> Decimal:
    """Compute progressive bracket tax on taxable_income starting from 0."""
    if taxable_income <= ZERO:
        return ZERO
    tax = ZERO
    lower = ZERO
    for upper_raw, rate_raw in brackets:
        rate = d(rate_raw)
        if upper_raw is None:
            tax += (taxable_income - lower) * rate
            break
        upper = d(upper_raw)
        if taxable_income <= upper:
            tax += (taxable_income - lower) * rate
            break
        tax += (upper - lower) * rate
        lower = upper
    return tax


def calc_stacked_tax(
    base_income: Decimal,
    stacked_amount: Decimal,
    brackets: list[list[Any]],
) -> Decimal:
    """Compute tax on stacked_amount sitting on top of base_income."""
    if stacked_amount <= ZERO:
        return ZERO
    start = max(ZERO, base_income)
    end = start + stacked_amount
    return calc_progressive_tax(end, brackets) - calc_progressive_tax(
        start, brackets
    )


def net_capital_gains(
    stcg: Decimal,
    ltcg: Decimal,
    carryover_st: Decimal,
    carryover_lt: Decimal,
    max_loss_deduction: Decimal,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Apply IRS/CA Schedule D netting rules.

    Returns:
        (taxable_stcg, taxable_ltcg, cap_loss_deduction,
         new_carryover_st, new_carryover_lt)
    """
    net_st = stcg - carryover_st
    net_lt = ltcg - carryover_lt

    if net_st >= ZERO and net_lt >= ZERO:
        return (net_st, net_lt, ZERO, ZERO, ZERO)

    if net_st < ZERO and net_lt >= ZERO:
        combined = net_lt + net_st
        if combined >= ZERO:
            return (ZERO, combined, ZERO, ZERO, ZERO)
        rem_st_loss = -combined
        deduction = min(rem_st_loss, max_loss_deduction)
        return (ZERO, ZERO, deduction, rem_st_loss - deduction, ZERO)

    if net_st >= ZERO and net_lt < ZERO:
        combined = net_st + net_lt
        if combined >= ZERO:
            return (combined, ZERO, ZERO, ZERO, ZERO)
        rem_lt_loss = -combined
        deduction = min(rem_lt_loss, max_loss_deduction)
        return (ZERO, ZERO, deduction, ZERO, rem_lt_loss - deduction)

    # Both net_st < 0 and net_lt < 0: ST loss is applied to the deduction limit first.
    st_loss = -net_st
    lt_loss = -net_lt
    st_used = min(st_loss, max_loss_deduction)
    lt_used = min(lt_loss, max_loss_deduction - st_used)
    return (
        ZERO,
        ZERO,
        st_used + lt_used,
        st_loss - st_used,
        lt_loss - lt_used,
    )


def calc_ca_exemption_credit(
    fed_agi: Decimal,
    filing_status: str,
    ca_table: dict[str, Any],
) -> Decimal:
    """Compute California personal exemption credit with AGI phaseout (FTB 540)."""
    base_credit = d(ca_table["personal_exemption_credit"][filing_status])
    threshold = d(ca_table["exemption_phaseout_agi"][filing_status])
    if fed_agi <= threshold:
        return base_credit

    increment = d(ca_table["exemption_phaseout_increment"][filing_status])
    exemption_count = d(ca_table["personal_exemption_count"][filing_status])
    reduction_per = d(ca_table["exemption_phaseout_reduction_per_exemption"])

    excess = fed_agi - threshold
    steps = (excess / increment).to_integral_value(rounding=ROUND_CEILING)
    reduction = steps * reduction_per * exemption_count
    return max(ZERO, base_credit - reduction)


def _compute_core_taxes(
    profile: IncomeProfile,
    year_table: dict[str, Any],
    fixed_ca_exemption_credit: Decimal | None = None,
) -> dict[str, Decimal]:
    """Compute unrounded tax components (reused for exact marginal rate deltas)."""
    fs = profile.filing_status
    limits = year_table["limits"]
    fed_table = year_table["federal"]
    ca_table = year_table["california"]

    gross_w2 = profile.salary + profile.bonus + profile.rsu
    gross_investment = (
        profile.short_term_cap_gains
        + profile.long_term_cap_gains
        + profile.qualified_dividends
        + profile.ordinary_dividends
        + profile.taxable_interest
    )
    gross_income = gross_w2 + gross_investment

    max_cap_loss_ded = d(limits["capital_loss_deduction_limit"][fs])
    (
        taxable_stcg,
        taxable_ltcg,
        cap_loss_deduction,
        new_carryover_st,
        new_carryover_lt,
    ) = net_capital_gains(
        profile.short_term_cap_gains,
        profile.long_term_cap_gains,
        profile.cap_loss_carryover_st,
        profile.cap_loss_carryover_lt,
        max_cap_loss_ded,
    )

    total_pretax = (
        profile.traditional_401k
        + profile.section_125
        + profile.hsa
        + profile.other_pretax
    )
    tax_advantaged_savings = profile.traditional_401k + profile.hsa

    # Payroll wage bases
    fica_wages = max(ZERO, gross_w2 - profile.section_125 - profile.hsa)
    ca_sdi_wages = max(ZERO, gross_w2 - profile.section_125)

    ss_cap = d(limits["social_security_wage_base"])
    ss_tax = min(fica_wages, ss_cap) * d(limits["social_security_rate"])
    medicare_base_tax = fica_wages * d(limits["medicare_rate"])
    addl_med_thresh = d(year_table["additional_medicare_threshold"][fs])
    addl_med_tax = max(ZERO, fica_wages - addl_med_thresh) * d(
        limits["additional_medicare_rate"]
    )
    ca_sdi_tax = ca_sdi_wages * d(limits["ca_sdi_rate"])

    # Federal AGI & taxable income
    fed_w2_taxable = max(
        ZERO,
        gross_w2 - profile.traditional_401k - profile.section_125 - profile.hsa,
    )
    net_cap_for_agi = taxable_stcg + taxable_ltcg - cap_loss_deduction
    fed_agi = max(
        ZERO,
        fed_w2_taxable
        + profile.ordinary_dividends
        + profile.qualified_dividends
        + profile.taxable_interest
        + net_cap_for_agi
        - profile.other_pretax,
    )
    fed_std_ded = d(fed_table["standard_deduction"][fs])
    fed_taxable_income = max(ZERO, fed_agi - fed_std_ded)

    preferential_total = taxable_ltcg + profile.qualified_dividends
    fed_preferential_taxable = min(fed_taxable_income, preferential_total)
    fed_ordinary_taxable = fed_taxable_income - fed_preferential_taxable

    fed_ordinary_tax = calc_progressive_tax(
        fed_ordinary_taxable, fed_table["ordinary_brackets"][fs]
    )
    fed_ltcg_tax = calc_stacked_tax(
        fed_ordinary_taxable,
        fed_preferential_taxable,
        fed_table["ltcg_brackets"][fs],
    )

    # Federal NIIT (3.8% Form 8960)
    niit_thresh = d(year_table["niit_threshold"][fs])
    nii = max(
        ZERO,
        net_cap_for_agi
        + profile.qualified_dividends
        + profile.ordinary_dividends
        + profile.taxable_interest,
    )
    magi_over_niit = max(ZERO, fed_agi - niit_thresh)
    fed_niit_tax = min(nii, magi_over_niit) * d(limits["niit_rate"])

    # California AGI & taxable income (HSA is NOT deductible in California)
    ca_w2_taxable = max(
        ZERO, gross_w2 - profile.traditional_401k - profile.section_125
    )
    ca_agi = max(
        ZERO,
        ca_w2_taxable
        + profile.ordinary_dividends
        + profile.qualified_dividends
        + profile.taxable_interest
        + net_cap_for_agi
        - profile.other_pretax,
    )
    ca_std_ded = d(ca_table["standard_deduction"][fs])
    ca_taxable_income = max(ZERO, ca_agi - ca_std_ded)

    ca_base_tax = calc_progressive_tax(
        ca_taxable_income, ca_table["ordinary_brackets"][fs]
    )
    if fixed_ca_exemption_credit is None:
        ca_exemption_credit = calc_ca_exemption_credit(fed_agi, fs, ca_table)
    else:
        ca_exemption_credit = fixed_ca_exemption_credit
    ca_income_tax = max(ZERO, ca_base_tax - ca_exemption_credit)

    mh_thresh = d(limits["ca_mental_health_threshold"])
    ca_mental_health_tax = max(ZERO, ca_taxable_income - mh_thresh) * d(
        limits["ca_mental_health_rate"]
    )

    total_fed_income = fed_ordinary_tax + fed_ltcg_tax + fed_niit_tax
    total_fica = ss_tax + medicare_base_tax + addl_med_tax
    total_fed_all = total_fed_income + total_fica
    total_ca = ca_income_tax + ca_mental_health_tax + ca_sdi_tax
    total_taxes = total_fed_all + total_ca

    return {
        "gross_w2": gross_w2,
        "gross_investment_income": gross_investment,
        "gross_income": gross_income,
        "taxable_stcg": taxable_stcg,
        "taxable_ltcg": taxable_ltcg,
        "cap_loss_deduction": cap_loss_deduction,
        "new_carryover_st": new_carryover_st,
        "new_carryover_lt": new_carryover_lt,
        "total_pretax_deductions": total_pretax,
        "tax_advantaged_savings": tax_advantaged_savings,
        "fica_wages": fica_wages,
        "ca_sdi_wages": ca_sdi_wages,
        "fed_agi": fed_agi,
        "fed_standard_deduction": fed_std_ded,
        "fed_taxable_income": fed_taxable_income,
        "fed_ordinary_taxable": fed_ordinary_taxable,
        "fed_preferential_taxable": fed_preferential_taxable,
        "ca_agi": ca_agi,
        "ca_standard_deduction": ca_std_ded,
        "ca_taxable_income": ca_taxable_income,
        "fed_ordinary_tax": fed_ordinary_tax,
        "fed_ltcg_tax": fed_ltcg_tax,
        "fed_niit_tax": fed_niit_tax,
        "social_security_tax": ss_tax,
        "medicare_base_tax": medicare_base_tax,
        "additional_medicare_tax": addl_med_tax,
        "total_federal_income_tax": total_fed_income,
        "total_fica_tax": total_fica,
        "total_federal_all_taxes": total_fed_all,
        "ca_base_tax": ca_base_tax,
        "ca_exemption_credit": ca_exemption_credit,
        "ca_income_tax": ca_income_tax,
        "ca_mental_health_tax": ca_mental_health_tax,
        "ca_sdi_tax": ca_sdi_tax,
        "total_california_taxes": total_ca,
        "total_taxes": total_taxes,
    }


def estimate_taxes(
    profile: IncomeProfile,
    tax_tables: dict[str, Any] | None = None,
) -> TaxBreakdown:
    """Calculate complete Federal + California tax breakdown for profile."""
    profile.validate()
    tables = tax_tables if tax_tables is not None else load_tax_tables()
    year_key = str(profile.tax_year)
    if year_key not in tables:
        supported = ", ".join(sorted(tables.keys()))
        raise ValueError(
            f"Tax year {profile.tax_year} not found in tax tables. "
            f"Available years: {supported}."
        )
    year_table = tables[year_key]
    limits = year_table["limits"]

    core = _compute_core_taxes(profile, year_table)

    # Compute exact smooth marginal rates on the next $1 (holding the discrete
    # CA exemption phaseout step fixed so bracket boundaries never spike).
    base_credit = core["ca_exemption_credit"]
    base_total = core["total_taxes"]

    w2_next = _compute_core_taxes(
        replace(profile, salary=profile.salary + ONE),
        year_table,
        fixed_ca_exemption_credit=base_credit,
    )["total_taxes"]
    ltcg_next = _compute_core_taxes(
        replace(profile, long_term_cap_gains=profile.long_term_cap_gains + ONE),
        year_table,
        fixed_ca_exemption_credit=base_credit,
    )["total_taxes"]
    stcg_next = _compute_core_taxes(
        replace(
            profile, short_term_cap_gains=profile.short_term_cap_gains + ONE
        ),
        year_table,
        fixed_ca_exemption_credit=base_credit,
    )["total_taxes"]

    marginal_w2_rate = w2_next - base_total
    marginal_ltcg_rate = ltcg_next - base_total
    marginal_stcg_rate = stcg_next - base_total

    # Collect helpful non-blocking warnings
    warnings: list[str] = []
    payroll_deductions = (
        profile.traditional_401k + profile.section_125 + profile.hsa
    )
    if payroll_deductions > core["gross_w2"] and payroll_deductions > ZERO:
        warnings.append(
            f"Pre-tax payroll deductions (${money(payroll_deductions):,.2f}) "
            f"exceed gross W-2 wages (${money(core['gross_w2']):,.2f}); "
            "taxable W-2 wages were floored at $0."
        )

    limit_401k = d(limits["traditional_401k_limit"])
    catchup_50 = d(limits["traditional_401k_catchup_50"])
    max_401k_note_limit = (
        limit_401k * 2 if profile.filing_status == "mfj" else limit_401k
    )
    if profile.traditional_401k > max_401k_note_limit:
        warnings.append(
            f"Traditional 401(k) (${money(profile.traditional_401k):,.2f}) "
            f"exceeds the standard {profile.tax_year} employee limit "
            f"(${limit_401k:,.0f}/person; +${catchup_50:,.0f} if age 50+)."
        )

    hsa_family_limit = d(limits["hsa_family_limit"])
    hsa_self_limit = d(limits["hsa_self_limit"])
    if profile.hsa > hsa_family_limit:
        warnings.append(
            f"HSA contribution (${money(profile.hsa):,.2f}) exceeds the "
            f"{profile.tax_year} family limit (${hsa_family_limit:,.0f}; "
            f"self-only is ${hsa_self_limit:,.0f}, +$1,000 if age 55+)."
        )
    if profile.hsa > ZERO:
        warnings.append(
            f"California HSA non-conformity applied: your ${money(profile.hsa):,.2f} "
            "HSA contribution reduced Federal & FICA taxes but remained taxable "
            "for California income tax and CA SDI."
        )
    if profile.filing_status == "mfj" and core["fica_wages"] > d(
        limits["social_security_wage_base"]
    ):
        warnings.append(
            "MFJ Social Security uses a single wage cap "
            f"(${d(limits['social_security_wage_base']):,.0f}). If two spouses "
            "both earn W-2 wages, actual Social Security tax will be higher."
        )

    # Round currency outputs cleanly
    fed_ordinary_tax = money(core["fed_ordinary_tax"])
    fed_ltcg_tax = money(core["fed_ltcg_tax"])
    fed_niit_tax = money(core["fed_niit_tax"])
    social_security_tax = money(core["social_security_tax"])
    medicare_base_tax = money(core["medicare_base_tax"])
    additional_medicare_tax = money(core["additional_medicare_tax"])
    total_federal_income_tax = fed_ordinary_tax + fed_ltcg_tax + fed_niit_tax
    total_fica_tax = (
        social_security_tax + medicare_base_tax + additional_medicare_tax
    )
    total_federal_all_taxes = total_federal_income_tax + total_fica_tax

    ca_base_tax = money(core["ca_base_tax"])
    ca_exemption_credit = money(core["ca_exemption_credit"])
    ca_income_tax = max(ZERO, ca_base_tax - ca_exemption_credit)
    ca_mental_health_tax = money(core["ca_mental_health_tax"])
    ca_sdi_tax = money(core["ca_sdi_tax"])
    total_california_taxes = ca_income_tax + ca_mental_health_tax + ca_sdi_tax

    total_taxes = total_federal_all_taxes + total_california_taxes
    gross_income = money(core["gross_income"])
    total_pretax_deductions = money(core["total_pretax_deductions"])
    tax_advantaged_savings = money(core["tax_advantaged_savings"])
    net_take_home = gross_income - total_pretax_deductions - total_taxes
    net_plus_savings = net_take_home + tax_advantaged_savings

    if gross_income > ZERO:
        effective_total_tax_rate = total_taxes / gross_income
        effective_fed_income_rate = total_federal_income_tax / gross_income
        effective_ca_income_rate = (
            ca_income_tax + ca_mental_health_tax
        ) / gross_income
    else:
        effective_total_tax_rate = ZERO
        effective_fed_income_rate = ZERO
        effective_ca_income_rate = ZERO

    return TaxBreakdown(
        profile=profile,
        table_status=str(year_table.get("status", "unknown")),
        table_notes=tuple(year_table.get("notes", ())),
        warnings=tuple(warnings),
        gross_w2=money(core["gross_w2"]),
        gross_investment_income=money(core["gross_investment_income"]),
        gross_income=gross_income,
        taxable_stcg=money(core["taxable_stcg"]),
        taxable_ltcg=money(core["taxable_ltcg"]),
        cap_loss_deduction=money(core["cap_loss_deduction"]),
        new_carryover_st=money(core["new_carryover_st"]),
        new_carryover_lt=money(core["new_carryover_lt"]),
        total_pretax_deductions=total_pretax_deductions,
        tax_advantaged_savings=tax_advantaged_savings,
        fica_wages=money(core["fica_wages"]),
        ca_sdi_wages=money(core["ca_sdi_wages"]),
        fed_agi=money(core["fed_agi"]),
        fed_standard_deduction=money(core["fed_standard_deduction"]),
        fed_taxable_income=money(core["fed_taxable_income"]),
        fed_ordinary_taxable=money(core["fed_ordinary_taxable"]),
        fed_preferential_taxable=money(core["fed_preferential_taxable"]),
        ca_agi=money(core["ca_agi"]),
        ca_standard_deduction=money(core["ca_standard_deduction"]),
        ca_taxable_income=money(core["ca_taxable_income"]),
        fed_ordinary_tax=fed_ordinary_tax,
        fed_ltcg_tax=fed_ltcg_tax,
        fed_niit_tax=fed_niit_tax,
        social_security_tax=social_security_tax,
        medicare_base_tax=medicare_base_tax,
        additional_medicare_tax=additional_medicare_tax,
        total_federal_income_tax=total_federal_income_tax,
        total_fica_tax=total_fica_tax,
        total_federal_all_taxes=total_federal_all_taxes,
        ca_base_tax=ca_base_tax,
        ca_exemption_credit=ca_exemption_credit,
        ca_income_tax=ca_income_tax,
        ca_mental_health_tax=ca_mental_health_tax,
        ca_sdi_tax=ca_sdi_tax,
        total_california_taxes=total_california_taxes,
        total_taxes=total_taxes,
        net_take_home=net_take_home,
        net_plus_savings=net_plus_savings,
        effective_total_tax_rate=effective_total_tax_rate,
        effective_fed_income_rate=effective_fed_income_rate,
        effective_ca_income_rate=effective_ca_income_rate,
        marginal_w2_rate=marginal_w2_rate,
        marginal_ltcg_rate=marginal_ltcg_rate,
        marginal_stcg_rate=marginal_stcg_rate,
    )


def fmt_currency(value: Decimal) -> str:
    rounded = money(value)
    if rounded < ZERO:
        return f"-${abs(rounded):,.2f}"
    return f"${rounded:,.2f}"


def fmt_pct(rate: Decimal) -> str:
    return f"{(rate * Decimal('100')).quantize(CENT, rounding=ROUND_HALF_UP)}%"


def format_report(result: TaxBreakdown) -> str:
    p = result.profile
    label_width = 40
    col_width = 14
    rule = "=" * (label_width + col_width * 3 + 6)
    thin = "-" * len(rule)

    def row(label: str, annual: Decimal, *, negate: bool = False) -> str:
        val = -annual if negate and annual > ZERO else annual
        monthly = val / MONTHS_PER_YEAR
        biweekly = val / BIWEEKLY_PERIODS_PER_YEAR
        return (
            f"{label:<{label_width}}  "
            f"{fmt_currency(val):>{col_width}}  "
            f"{fmt_currency(monthly):>{col_width}}  "
            f"{fmt_currency(biweekly):>{col_width}}"
        )

    lines: list[str] = [
        rule,
        (
            f"After-Tax Income Estimate — Tax Year {p.tax_year} | "
            f"{FILING_STATUS_LABELS[p.filing_status]} | California"
        ),
        rule,
        (
            f"{'Category':<{label_width}}  "
            f"{'Annual':>{col_width}}  "
            f"{'Monthly Avg':>{col_width}}  "
            f"{'Biweekly (/26)':>{col_width}}"
        ),
        thin,
        "INCOME",
    ]
    if p.salary != ZERO or result.gross_w2 == ZERO:
        lines.append(row("  Base Salary", p.salary))
    if p.bonus != ZERO:
        lines.append(row("  Bonus", p.bonus))
    if p.rsu != ZERO:
        lines.append(row("  RSU Vest Income", p.rsu))
    if p.short_term_cap_gains != ZERO:
        lines.append(row("  Short-Term Capital Gains", p.short_term_cap_gains))
    if p.long_term_cap_gains != ZERO:
        lines.append(row("  Long-Term Capital Gains", p.long_term_cap_gains))
    if p.qualified_dividends != ZERO:
        lines.append(row("  Qualified Dividends", p.qualified_dividends))
    if p.ordinary_dividends != ZERO:
        lines.append(row("  Ordinary Dividends", p.ordinary_dividends))
    if p.taxable_interest != ZERO:
        lines.append(row("  Taxable Interest", p.taxable_interest))
    lines.append(row("Total Gross Income", result.gross_income))

    if result.total_pretax_deductions > ZERO:
        lines.extend([thin, "PRE-TAX DEDUCTIONS"])
        if p.traditional_401k > ZERO:
            lines.append(
                row("  Traditional 401(k)", p.traditional_401k, negate=True)
            )
        if p.section_125 > ZERO:
            lines.append(
                row("  Section 125 (Health/FSA)", p.section_125, negate=True)
            )
        if p.hsa > ZERO:
            lines.append(
                row("  HSA (Fed/FICA only; CA taxable)", p.hsa, negate=True)
            )
        if p.other_pretax > ZERO:
            lines.append(
                row("  Other Pre-Tax (Fed/CA)", p.other_pretax, negate=True)
            )
        lines.append(
            row(
                "Total Pre-Tax Deductions",
                result.total_pretax_deductions,
                negate=True,
            )
        )

    lines.extend([thin, "FEDERAL TAXES"])
    lines.append(
        row("  Federal Ordinary Income Tax", result.fed_ordinary_tax, negate=True)
    )
    if result.fed_ltcg_tax > ZERO or result.fed_preferential_taxable > ZERO:
        lines.append(
            row(
                "  Federal LTCG & Qual. Div. Tax",
                result.fed_ltcg_tax,
                negate=True,
            )
        )
    if result.fed_niit_tax > ZERO:
        lines.append(
            row("  Net Investment Income Tax (3.8%)", result.fed_niit_tax, negate=True)
        )
    if result.social_security_tax > ZERO:
        lines.append(
            row("  Social Security (6.2%)", result.social_security_tax, negate=True)
        )
    if result.medicare_base_tax > ZERO:
        lines.append(
            row("  Medicare (1.45%)", result.medicare_base_tax, negate=True)
        )
    if result.additional_medicare_tax > ZERO:
        lines.append(
            row(
                "  Additional Medicare (0.9%)",
                result.additional_medicare_tax,
                negate=True,
            )
        )
    lines.append(
        row("Subtotal: Federal + FICA Taxes", result.total_federal_all_taxes, negate=True)
    )

    lines.extend([thin, "CALIFORNIA TAXES"])
    lines.append(
        row("  California Income Tax (net of credit)", result.ca_income_tax, negate=True)
    )
    if result.ca_mental_health_tax > ZERO:
        lines.append(
            row(
                "  CA Mental Health Tax (1% > $1M)",
                result.ca_mental_health_tax,
                negate=True,
            )
        )
    if result.ca_sdi_tax > ZERO:
        lines.append(row("  California SDI (uncapped)", result.ca_sdi_tax, negate=True))
    lines.append(
        row("Subtotal: California Taxes", result.total_california_taxes, negate=True)
    )

    lines.extend([rule, "SUMMARY"])
    lines.append(row("Gross Income", result.gross_income))
    if result.total_pretax_deductions > ZERO:
        lines.append(
            row("Pre-Tax Deductions", result.total_pretax_deductions, negate=True)
        )
    lines.append(row("Total Taxes (Federal + FICA + CA)", result.total_taxes, negate=True))
    lines.append(thin)
    lines.append(row("NET TAKE-HOME PAY (CASH)", result.net_take_home))
    if result.tax_advantaged_savings > ZERO:
        lines.append(
            row(
                "Net Take-Home + 401(k)/HSA Savings",
                result.net_plus_savings,
            )
        )
    lines.append(rule)

    lines.append("TAXABLE INCOME & RATES")
    lines.append(
        f"  Federal AGI: {fmt_currency(result.fed_agi)}   |   "
        f"Std Deduction: {fmt_currency(result.fed_standard_deduction)}   |   "
        f"Fed Taxable: {fmt_currency(result.fed_taxable_income)}"
    )
    lines.append(
        f"  CA AGI:      {fmt_currency(result.ca_agi)}   |   "
        f"Std Deduction: {fmt_currency(result.ca_standard_deduction)}   |   "
        f"CA Taxable:  {fmt_currency(result.ca_taxable_income)}   |   "
        f"CA Credit: {fmt_currency(result.ca_exemption_credit)}"
    )
    lines.append(
        f"  Effective Tax Rate (Total / Gross): {fmt_pct(result.effective_total_tax_rate)}  "
        f"(Fed Income: {fmt_pct(result.effective_fed_income_rate)}, "
        f"CA Income: {fmt_pct(result.effective_ca_income_rate)})"
    )
    lines.append(
        f"  Marginal Rate on Next $1:  "
        f"W-2 Wages: {fmt_pct(result.marginal_w2_rate)}  |  "
        f"LTCG/Qual Div: {fmt_pct(result.marginal_ltcg_rate)}  |  "
        f"STCG/Interest: {fmt_pct(result.marginal_stcg_rate)}"
    )
    if (
        result.cap_loss_deduction > ZERO
        or result.new_carryover_st > ZERO
        or result.new_carryover_lt > ZERO
    ):
        lines.append(
            f"  Capital Losses Applied vs Ordinary Income: {fmt_currency(result.cap_loss_deduction)}  |  "
            f"Carryover to Next Year: ST {fmt_currency(result.new_carryover_st)}, "
            f"LT {fmt_currency(result.new_carryover_lt)}"
        )

    if result.warnings:
        lines.append(thin)
        lines.append("NOTES & WARNINGS")
        for item in result.warnings:
            lines.append(f"  * {item}")

    if result.table_status != "official" and result.table_notes:
        lines.append(thin)
        lines.append(f"TAX TABLE NOTES ({p.tax_year})")
        for note in result.table_notes:
            lines.append(f"  - {note}")

    lines.append(rule)
    return "\n".join(lines)


def breakdown_to_json_dict(result: TaxBreakdown) -> dict[str, Any]:
    def periods(val: Decimal) -> dict[str, float]:
        return {
            "annual": float(money(val)),
            "monthly_avg": float(money(val / MONTHS_PER_YEAR)),
            "biweekly": float(money(val / BIWEEKLY_PERIODS_PER_YEAR)),
        }

    profile_dict = {
        k: (float(v) if isinstance(v, Decimal) else v)
        for k, v in asdict(result.profile).items()
    }
    return {
        "profile": profile_dict,
        "table_status": result.table_status,
        "table_notes": list(result.table_notes),
        "warnings": list(result.warnings),
        "income": {
            "gross_w2": periods(result.gross_w2),
            "gross_investment_income": periods(result.gross_investment_income),
            "gross_income": periods(result.gross_income),
            "taxable_stcg": float(result.taxable_stcg),
            "taxable_ltcg": float(result.taxable_ltcg),
            "cap_loss_deduction": float(result.cap_loss_deduction),
            "new_carryover_st": float(result.new_carryover_st),
            "new_carryover_lt": float(result.new_carryover_lt),
        },
        "deductions": {
            "total_pretax_deductions": periods(result.total_pretax_deductions),
            "tax_advantaged_savings": periods(result.tax_advantaged_savings),
        },
        "taxable_bases": {
            "fica_wages": float(result.fica_wages),
            "ca_sdi_wages": float(result.ca_sdi_wages),
            "fed_agi": float(result.fed_agi),
            "fed_standard_deduction": float(result.fed_standard_deduction),
            "fed_taxable_income": float(result.fed_taxable_income),
            "fed_ordinary_taxable": float(result.fed_ordinary_taxable),
            "fed_preferential_taxable": float(result.fed_preferential_taxable),
            "ca_agi": float(result.ca_agi),
            "ca_standard_deduction": float(result.ca_standard_deduction),
            "ca_taxable_income": float(result.ca_taxable_income),
        },
        "taxes": {
            "federal": {
                "ordinary_income_tax": periods(result.fed_ordinary_tax),
                "ltcg_and_qual_div_tax": periods(result.fed_ltcg_tax),
                "niit_tax": periods(result.fed_niit_tax),
                "social_security_tax": periods(result.social_security_tax),
                "medicare_base_tax": periods(result.medicare_base_tax),
                "additional_medicare_tax": periods(result.additional_medicare_tax),
                "total_federal_income_tax": periods(result.total_federal_income_tax),
                "total_fica_tax": periods(result.total_fica_tax),
                "total_federal_all_taxes": periods(result.total_federal_all_taxes),
            },
            "california": {
                "base_tax": float(result.ca_base_tax),
                "exemption_credit": float(result.ca_exemption_credit),
                "income_tax": periods(result.ca_income_tax),
                "mental_health_tax": periods(result.ca_mental_health_tax),
                "sdi_tax": periods(result.ca_sdi_tax),
                "total_california_taxes": periods(result.total_california_taxes),
            },
            "total_taxes": periods(result.total_taxes),
        },
        "summary": {
            "net_take_home": periods(result.net_take_home),
            "net_plus_savings": periods(result.net_plus_savings),
        },
        "rates": {
            "effective_total_tax_rate": float(
                result.effective_total_tax_rate.quantize(Decimal("0.0001"))
            ),
            "effective_fed_income_rate": float(
                result.effective_fed_income_rate.quantize(Decimal("0.0001"))
            ),
            "effective_ca_income_rate": float(
                result.effective_ca_income_rate.quantize(Decimal("0.0001"))
            ),
            "marginal_w2_rate": float(
                result.marginal_w2_rate.quantize(Decimal("0.0001"))
            ),
            "marginal_ltcg_rate": float(
                result.marginal_ltcg_rate.quantize(Decimal("0.0001"))
            ),
            "marginal_stcg_rate": float(
                result.marginal_stcg_rate.quantize(Decimal("0.0001"))
            ),
        },
    }


CONFIG_KEY_ALIASES: dict[str, str] = {
    "year": "tax_year",
    "tax_year": "tax_year",
    "filing_status": "filing_status",
    "salary": "salary",
    "base_salary": "salary",
    "bonus": "bonus",
    "rsu": "rsu",
    "rsus": "rsu",
    "short_term_cap_gains": "short_term_cap_gains",
    "stcg": "short_term_cap_gains",
    "long_term_cap_gains": "long_term_cap_gains",
    "ltcg": "long_term_cap_gains",
    "cap_loss_carryover_st": "cap_loss_carryover_st",
    "cap_loss_carryover_lt": "cap_loss_carryover_lt",
    "qualified_dividends": "qualified_dividends",
    "ordinary_dividends": "ordinary_dividends",
    "taxable_interest": "taxable_interest",
    "interest": "taxable_interest",
    "traditional_401k": "traditional_401k",
    "401k": "traditional_401k",
    "section_125": "section_125",
    "hsa": "hsa",
    "other_pretax": "other_pretax",
}


def load_config_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    suffix = path.suffix.lower()
    if suffix == ".toml":
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    elif suffix == ".json":
        with path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
    else:
        # Try JSON first, then TOML
        text = path.read_text(encoding="utf-8")
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            raw = tomllib.loads(text)

    if not isinstance(raw, dict):
        raise ValueError(f"Config file {path} must define a key/value mapping.")

    # Flatten one level of optional sections (e.g. [income], [deductions], [tax])
    flat: dict[str, Any] = {}
    for key, val in raw.items():
        if isinstance(val, dict):
            for sub_key, sub_val in val.items():
                flat[sub_key] = sub_val
        else:
            flat[key] = val

    mapped: dict[str, Any] = {}
    unknown: list[str] = []
    for key, val in flat.items():
        canonical = CONFIG_KEY_ALIASES.get(key.strip().lower())
        if canonical is None:
            unknown.append(key)
            continue
        mapped[canonical] = val
    if unknown:
        raise ValueError(
            f"Unknown config key(s) in {path}: {', '.join(sorted(unknown))}"
        )
    return mapped


def save_config_file(profile: IncomeProfile, path: Path) -> None:
    suffix = path.suffix.lower()
    if suffix == ".json":
        payload = {
            "tax_year": profile.tax_year,
            "filing_status": profile.filing_status,
            "income": {
                "salary": float(profile.salary),
                "bonus": float(profile.bonus),
                "rsu": float(profile.rsu),
                "short_term_cap_gains": float(profile.short_term_cap_gains),
                "long_term_cap_gains": float(profile.long_term_cap_gains),
                "cap_loss_carryover_st": float(profile.cap_loss_carryover_st),
                "cap_loss_carryover_lt": float(profile.cap_loss_carryover_lt),
                "qualified_dividends": float(profile.qualified_dividends),
                "ordinary_dividends": float(profile.ordinary_dividends),
                "taxable_interest": float(profile.taxable_interest),
            },
            "deductions": {
                "traditional_401k": float(profile.traditional_401k),
                "section_125": float(profile.section_125),
                "hsa": float(profile.hsa),
                "other_pretax": float(profile.other_pretax),
            },
        }
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return

    # Default to TOML format
    toml_text = (
        f"tax_year = {profile.tax_year}\n"
        f'filing_status = "{profile.filing_status}"\n'
        "\n"
        "[income]\n"
        f"salary = {profile.salary}\n"
        f"bonus = {profile.bonus}\n"
        f"rsu = {profile.rsu}\n"
        f"short_term_cap_gains = {profile.short_term_cap_gains}\n"
        f"long_term_cap_gains = {profile.long_term_cap_gains}\n"
        f"cap_loss_carryover_st = {profile.cap_loss_carryover_st}\n"
        f"cap_loss_carryover_lt = {profile.cap_loss_carryover_lt}\n"
        f"qualified_dividends = {profile.qualified_dividends}\n"
        f"ordinary_dividends = {profile.ordinary_dividends}\n"
        f"taxable_interest = {profile.taxable_interest}\n"
        "\n"
        "[deductions]\n"
        f"traditional_401k = {profile.traditional_401k}\n"
        f"section_125 = {profile.section_125}\n"
        f"hsa = {profile.hsa}\n"
        f"other_pretax = {profile.other_pretax}\n"
    )
    path.write_text(toml_text, encoding="utf-8")


def build_profile_from_dict(data: dict[str, Any]) -> IncomeProfile:
    kwargs: dict[str, Any] = {}
    if "tax_year" in data and data["tax_year"] is not None:
        kwargs["tax_year"] = int(data["tax_year"])
    if "filing_status" in data and data["filing_status"] is not None:
        kwargs["filing_status"] = normalize_filing_status(
            str(data["filing_status"])
        )
    decimal_fields = (
        "salary",
        "bonus",
        "rsu",
        "short_term_cap_gains",
        "long_term_cap_gains",
        "cap_loss_carryover_st",
        "cap_loss_carryover_lt",
        "qualified_dividends",
        "ordinary_dividends",
        "taxable_interest",
        "traditional_401k",
        "section_125",
        "hsa",
        "other_pretax",
    )
    for field_name in decimal_fields:
        if field_name in data and data[field_name] is not None:
            kwargs[field_name] = d(data[field_name])
    return IncomeProfile(**kwargs)


def prompt_interactive(
    defaults: IncomeProfile,
    available_years: list[int],
) -> IncomeProfile:
    """Prompt the user interactively for all income & deduction fields."""
    print("Interactive After-Tax Income Estimator (Federal + California)")
    print("Press Enter to keep the default value shown in [brackets].\n")

    def ask_year() -> int:
        years_str = "/".join(str(y) for y in available_years)
        while True:
            raw = input(f"Tax year ({years_str}) [{defaults.tax_year}]: ").strip()
            if not raw:
                return defaults.tax_year
            try:
                yr = int(raw)
                if yr in available_years:
                    return yr
                print(f"  Please choose one of: {years_str}")
            except ValueError:
                print("  Please enter a valid 4-digit year.")

    def ask_status() -> str:
        while True:
            raw = input(
                f"Filing status (single/mfj/mfs/hoh) [{defaults.filing_status}]: "
            ).strip()
            if not raw:
                return defaults.filing_status
            try:
                return normalize_filing_status(raw)
            except ValueError as exc:
                print(f"  {exc}")

    def ask_money(
        label: str, default: Decimal, *, allow_negative: bool = False
    ) -> Decimal:
        while True:
            raw = input(f"{label} [{default}]: ").strip()
            if not raw:
                return default
            try:
                val = d(raw)
                if not allow_negative and val < ZERO:
                    print("  Value cannot be negative.")
                    continue
                return val
            except ValueError:
                print("  Please enter a valid dollar amount (e.g. 150000).")

    tax_year = ask_year()
    filing_status = ask_status()

    print("\n--- W-2 Earned Income ---")
    salary = ask_money("Annual base salary ($)", defaults.salary)
    bonus = ask_money("Annual bonus ($)", defaults.bonus)
    rsu = ask_money("Annual RSU vest income ($)", defaults.rsu)

    print("\n--- Pre-Tax Deductions ---")
    traditional_401k = ask_money(
        "Traditional 401(k) deferral ($)", defaults.traditional_401k
    )
    section_125 = ask_money(
        "Section 125 health/dental/vision/FSA ($)", defaults.section_125
    )
    hsa = ask_money(
        "Payroll HSA contribution (Fed/FICA pre-tax, CA taxable) ($)",
        defaults.hsa,
    )
    other_pretax = ask_money(
        "Other pre-tax deductions (Fed & CA income tax only) ($)",
        defaults.other_pretax,
    )

    print("\n--- Investment Income (enter negative for realized capital losses) ---")
    stcg = ask_money(
        "Short-term capital gains/losses ($)",
        defaults.short_term_cap_gains,
        allow_negative=True,
    )
    ltcg = ask_money(
        "Long-term capital gains/losses ($)",
        defaults.long_term_cap_gains,
        allow_negative=True,
    )
    carry_st = ask_money(
        "Prior-year short-term capital loss carryover ($)",
        defaults.cap_loss_carryover_st,
    )
    carry_lt = ask_money(
        "Prior-year long-term capital loss carryover ($)",
        defaults.cap_loss_carryover_lt,
    )
    qual_div = ask_money(
        "Qualified dividends ($)", defaults.qualified_dividends
    )
    ord_div = ask_money("Ordinary dividends ($)", defaults.ordinary_dividends)
    interest = ask_money("Taxable interest ($)", defaults.taxable_interest)
    print()

    return IncomeProfile(
        tax_year=tax_year,
        filing_status=filing_status,
        salary=salary,
        bonus=bonus,
        rsu=rsu,
        short_term_cap_gains=stcg,
        long_term_cap_gains=ltcg,
        cap_loss_carryover_st=carry_st,
        cap_loss_carryover_lt=carry_lt,
        qualified_dividends=qual_div,
        ordinary_dividends=ord_div,
        taxable_interest=interest,
        traditional_401k=traditional_401k,
        section_125=section_125,
        hsa=hsa,
        other_pretax=other_pretax,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Estimate Federal + California after-tax income (annual, monthly "
            "average, and biweekly). Supports TOML/JSON config files, CLI "
            "flags, and interactive prompts."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  %(prog)s --interactive\n"
            "  %(prog)s --config income_config.example.toml\n"
            "  %(prog)s --config my_plan.toml --ltcg 50000 --year 2027\n"
            "  %(prog)s --filing-status single --salary 220000 --401k 24500 "
            "--section-125 3600 --hsa 4400 --ltcg 25000\n"
        ),
    )

    mode = parser.add_argument_group("Input & Output Options")
    mode.add_argument(
        "-c",
        "--config",
        type=Path,
        help="Path to a TOML or JSON config file.",
    )
    mode.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="Run in interactive prompt mode (pre-filled from --config if given).",
    )
    mode.add_argument(
        "--save-config",
        type=Path,
        help="Save the resolved inputs to a TOML or JSON config file.",
    )
    mode.add_argument(
        "--tax-tables",
        type=Path,
        default=DEFAULT_TAX_TABLES_PATH,
        help=f"Path to tax tables JSON (default: {DEFAULT_TAX_TABLES_PATH.name}).",
    )
    mode.add_argument(
        "--json",
        action="store_true",
        dest="output_json",
        help="Output the full breakdown as JSON.",
    )

    tax = parser.add_argument_group("Filing & Year")
    tax.add_argument(
        "--year",
        type=int,
        dest="tax_year",
        help="Tax year (e.g., 2026 or 2027; default: 2026).",
    )
    tax.add_argument(
        "--filing-status",
        type=str,
        help="Filing status: single, mfj, mfs, or hoh (default: single).",
    )

    inc = parser.add_argument_group("Income")
    inc.add_argument("--salary", type=str, help="Annual base W-2 salary ($).")
    inc.add_argument("--bonus", type=str, help="Annual cash bonus ($).")
    inc.add_argument("--rsu", type=str, help="Annual RSU vest income ($).")
    inc.add_argument(
        "--stcg",
        "--short-term-cap-gains",
        dest="short_term_cap_gains",
        type=str,
        help="Short-term capital gains or losses (negative for loss) ($).",
    )
    inc.add_argument(
        "--ltcg",
        "--long-term-cap-gains",
        dest="long_term_cap_gains",
        type=str,
        help="Long-term capital gains or losses (negative for loss) ($).",
    )
    inc.add_argument(
        "--cap-loss-carryover-st",
        type=str,
        help="Prior-year short-term capital loss carryover (positive $) ($).",
    )
    inc.add_argument(
        "--cap-loss-carryover-lt",
        type=str,
        help="Prior-year long-term capital loss carryover (positive $) ($).",
    )
    inc.add_argument(
        "--qualified-dividends",
        type=str,
        help="Qualified dividends ($).",
    )
    inc.add_argument(
        "--ordinary-dividends",
        type=str,
        help="Ordinary (non-qualified) dividends ($).",
    )
    inc.add_argument(
        "--interest",
        "--taxable-interest",
        dest="taxable_interest",
        type=str,
        help="Taxable interest income ($).",
    )

    ded = parser.add_argument_group("Pre-Tax Deductions")
    ded.add_argument(
        "--401k",
        "--traditional-401k",
        dest="traditional_401k",
        type=str,
        help="Traditional 401(k)/403(b) deferral (reduces Fed & CA, not FICA/SDI).",
    )
    ded.add_argument(
        "--section-125",
        type=str,
        help="Section 125 health/dental/vision/FSA (reduces Fed, CA, FICA, SDI).",
    )
    ded.add_argument(
        "--hsa",
        type=str,
        help="Payroll HSA contribution (reduces Fed & FICA; taxable in CA & SDI).",
    )
    ded.add_argument(
        "--other-pretax",
        type=str,
        help="Other pre-tax deductions (reduces Fed & CA income tax only).",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        tax_tables = load_tax_tables(args.tax_tables)
    except (OSError, ValueError) as exc:
        print(f"Error loading tax tables: {exc}", file=sys.stderr)
        return 2

    merged: dict[str, Any] = {}
    if args.config is not None:
        try:
            merged.update(load_config_file(args.config))
        except (OSError, ValueError) as exc:
            print(f"Error loading config file: {exc}", file=sys.stderr)
            return 2

    cli_fields = (
        "tax_year",
        "filing_status",
        "salary",
        "bonus",
        "rsu",
        "short_term_cap_gains",
        "long_term_cap_gains",
        "cap_loss_carryover_st",
        "cap_loss_carryover_lt",
        "qualified_dividends",
        "ordinary_dividends",
        "taxable_interest",
        "traditional_401k",
        "section_125",
        "hsa",
        "other_pretax",
    )
    has_cli_inputs = False
    for field_name in cli_fields:
        val = getattr(args, field_name)
        if val is not None:
            merged[field_name] = val
            has_cli_inputs = True

    try:
        profile = build_profile_from_dict(merged)
    except ValueError as exc:
        print(f"Invalid input: {exc}", file=sys.stderr)
        return 2

    should_prompt = args.interactive or (
        args.config is None and not has_cli_inputs and sys.stdin.isatty()
    )
    if args.config is None and not has_cli_inputs and not should_prompt:
        parser.print_help(sys.stderr)
        return 2

    if should_prompt:
        available_years = sorted(int(y) for y in tax_tables.keys())
        try:
            profile = prompt_interactive(profile, available_years)
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.", file=sys.stderr)
            return 130

    if args.save_config is not None:
        try:
            save_config_file(profile, args.save_config)
            print(f"Saved config to {args.save_config}", file=sys.stderr)
        except OSError as exc:
            print(f"Error saving config file: {exc}", file=sys.stderr)
            return 2

    try:
        result = estimate_taxes(profile, tax_tables=tax_tables)
    except ValueError as exc:
        print(f"Calculation error: {exc}", file=sys.stderr)
        return 2

    if args.output_json:
        print(json.dumps(breakdown_to_json_dict(result), indent=2))
    else:
        print(format_report(result))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
