#!/usr/bin/env python3
"""Find un-excluded duplicate transactions in a Rocket Money CSV export.

Matches transactions with the same date, amount, account (institution + account
number), and vendor (Name), skipping transactions already marked in
"Ignored From" and Rocket Money's auto-excluded transfer/payment categories
by default.
"""

import argparse
from collections import Counter, defaultdict
import csv
from datetime import date as Date
from decimal import Decimal, InvalidOperation
from pathlib import Path
import signal
import sys

AUTO_EXCLUDED_CATEGORIES = frozenset(
    {
        "credit card payment",
        "internal transfers",
        "savings transfer",
    }
)


def normalize_text(value: str) -> str:
    return " ".join(value.strip().split())


def parse_amount(raw: str) -> Decimal:
    try:
        return Decimal(raw.strip())
    except InvalidOperation as exc:
        raise ValueError(f"Invalid amount value: {raw!r}") from exc


def parse_iso_date(raw: str) -> Date:
    try:
        return Date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid date {raw!r}; expected YYYY-MM-DD."
        ) from exc


def account_key(row: dict[str, str]) -> tuple[str, str]:
    institution = normalize_text(row.get("Institution Name", ""))
    acct_num = normalize_text(row.get("Account Number", ""))
    if acct_num:
        return (institution.casefold(), acct_num.casefold())
    acct_name = normalize_text(row.get("Account Name", ""))
    return (institution.casefold(), acct_name.casefold())


def format_account(rows: list[dict[str, str]]) -> str:
    institution = normalize_text(rows[0].get("Institution Name", ""))
    acct_num = normalize_text(rows[0].get("Account Number", ""))
    acct_names = list(
        dict.fromkeys(
            normalize_text(r.get("Account Name", ""))
            for r in rows
            if normalize_text(r.get("Account Name", ""))
        )
    )
    name_part = " / ".join(acct_names) if acct_names else "Unknown Account"
    base = f"{institution} - {name_part}" if institution else name_part
    return f"{base} ({acct_num})" if acct_num else base


def format_description(rows: list[dict[str, str]]) -> str:
    seen: dict[str, str] = {}
    for r in rows:
        desc = normalize_text(r.get("Description", ""))
        if not desc:
            desc = normalize_text(r.get("Name", ""))
        seen.setdefault(desc.casefold(), desc)
    return " | ".join(seen.values())


def format_category(rows: list[dict[str, str]]) -> str:
    categories = list(
        dict.fromkeys(
            normalize_text(r.get("Category", ""))
            for r in rows
            if normalize_text(r.get("Category", ""))
        )
    )
    return " / ".join(categories)


def find_duplicates(
    csv_path: Path,
    include_ignored: bool = False,
    include_transfers: bool = False,
    account_filter: str | None = None,
    after: Date | None = None,
) -> list[dict[str, object]]:
    groups: dict[tuple[str, tuple[str, str], Decimal, str], list[dict[str, str]]] = (
        defaultdict(list)
    )

    with csv_path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if not include_ignored and row.get("Ignored From", "").strip():
                continue

            if (
                not include_transfers
                and normalize_text(row.get("Category", "")).casefold()
                in AUTO_EXCLUDED_CATEGORIES
            ):
                continue

            date_str = row.get("Date", "").strip()
            if after is not None and Date.fromisoformat(date_str) <= after:
                continue

            amount = parse_amount(row.get("Amount", "0"))
            acct = account_key(row)
            vendor = normalize_text(row.get("Name", "")).casefold()
            groups[(date_str, acct, amount, vendor)].append(row)

    results: list[dict[str, object]] = []
    acct_filter_cf = account_filter.casefold() if account_filter else None

    for (date, _acct_key, amount, _vendor), rows in groups.items():
        if len(rows) < 2:
            continue

        account_label = format_account(rows)
        if acct_filter_cf and acct_filter_cf not in account_label.casefold():
            continue

        results.append(
            {
                "date": date,
                "count": len(rows),
                "account": account_label,
                "amount": amount,
                "category": format_category(rows),
                "description": format_description(rows),
                "institution": normalize_text(rows[0].get("Institution Name", "")),
                "account_number": normalize_text(rows[0].get("Account Number", "")),
            }
        )

    results.sort(
        key=lambda item: (
            item["date"],
            item["account"],
            item["amount"],
            item["description"],
        )
    )
    return results


def print_table(results: list[dict[str, object]], show_summary: bool) -> None:
    if not results:
        print("No duplicate transactions found.")
        return

    headers = ("Date", "Count", "Account", "Amount", "Category", "Description")
    formatted_rows = [
        (
            str(r["date"]),
            f"x{r['count']}",
            str(r["account"]),
            f"{r['amount']:.2f}",
            str(r["category"]),
            str(r["description"]),
        )
        for r in results
    ]

    widths = [
        max(len(headers[i]), *(len(row[i]) for row in formatted_rows))
        for i in range(5)
    ]

    header_line = (
        f"{headers[0]:<{widths[0]}}  "
        f"{headers[1]:>{widths[1]}}  "
        f"{headers[2]:<{widths[2]}}  "
        f"{headers[3]:>{widths[3]}}  "
        f"{headers[4]:<{widths[4]}}  "
        f"{headers[5]}"
    )
    print(header_line)
    print("-" * len(header_line))

    for date, count, account, amount, category, desc in formatted_rows:
        print(
            f"{date:<{widths[0]}}  "
            f"{count:>{widths[1]}}  "
            f"{account:<{widths[2]}}  "
            f"{amount:>{widths[3]}}  "
            f"{category:<{widths[4]}}  "
            f"{desc}"
        )

    if show_summary:
        total_groups = len(results)
        total_txns = sum(int(r["count"]) for r in results)
        extra_txns = total_txns - total_groups

        by_account: Counter[str] = Counter()
        extra_by_account: Counter[str] = Counter()
        for r in results:
            label = f"{r['institution']} ({r['account_number']})"
            by_account[label] += 1
            extra_by_account[label] += int(r["count"]) - 1

        print()
        print(
            f"Summary: {total_groups} duplicate groups "
            f"({total_txns} transactions total, {extra_txns} extra/duplicate rows)"
        )
        print("By account:")
        for acct_label, group_count in sorted(by_account.items()):
            extras = extra_by_account[acct_label]
            g_word = "group" if group_count == 1 else "groups"
            r_word = "row" if extras == 1 else "rows"
            print(f"  {acct_label}: {group_count} {g_word} ({extras} extra {r_word})")


def print_csv(results: list[dict[str, object]]) -> None:
    writer = csv.writer(sys.stdout)
    writer.writerow(["Date", "Count", "Account", "Amount", "Category", "Description"])
    for r in results:
        writer.writerow(
            [
                r["date"],
                r["count"],
                r["account"],
                f"{r['amount']:.2f}",
                r["category"],
                r["description"],
            ]
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Find un-excluded duplicate transactions in a Rocket Money CSV export."
        )
    )
    parser.add_argument(
        "csv_file",
        nargs="?",
        default="rm-2026-12-10.csv",
        type=Path,
        help="Path to the Rocket Money CSV export (default: rm-2026-12-10.csv)",
    )
    parser.add_argument(
        "--include-ignored",
        action="store_true",
        help='Include transactions that have a value in "Ignored From".',
    )
    parser.add_argument(
        "--include-transfers",
        action="store_true",
        help=(
            "Include Rocket Money auto-excluded categories "
            "(Credit Card Payment, Internal Transfers, Savings Transfer)."
        ),
    )
    parser.add_argument(
        "--after",
        type=parse_iso_date,
        metavar="YYYY-MM-DD",
        help="Only show duplicates strictly newer than this date (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--account",
        help="Filter duplicate results to accounts matching this substring.",
    )
    parser.add_argument(
        "--format",
        choices=("table", "csv"),
        default="table",
        help="Output format (default: table).",
    )
    parser.add_argument(
        "--no-summary",
        action="store_true",
        help="Suppress the summary footer in table output.",
    )
    return parser.parse_args()


def main() -> int:
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)

    args = parse_args()
    if not args.csv_file.is_file():
        print(f"Error: CSV file not found: {args.csv_file}", file=sys.stderr)
        return 1

    results = find_duplicates(
        args.csv_file,
        include_ignored=args.include_ignored,
        include_transfers=args.include_transfers,
        account_filter=args.account,
        after=args.after,
    )

    try:
        if args.format == "csv":
            print_csv(results)
        else:
            print_table(results, show_summary=not args.no_summary)
    except BrokenPipeError:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
