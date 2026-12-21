"""Amounts in report text, in the ad account's own currency."""


def money(amount: float, currency: str = "") -> str:
    """'EUR 120', or '120 (account currency)' when the currency is not known."""
    return f"{currency} {amount:,.0f}" if currency else f"{amount:,.0f} (account currency)"
