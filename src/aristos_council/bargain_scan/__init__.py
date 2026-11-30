"""BARGAIN-SCAN-1 - the weekly bargain scan. A SEPARATE TOOL that lives here.

It reruns one fixed screen (a big fall from the one-year high, three profitable years, modest
debt, a profit forecast that is not being cut, cheap against the company's own history) over the
market index once a week and reports only what CHANGED: companies new to the list, companies
that left it, and companies on it that fell 10% or more in the week.

It is not part of the council: no strategy is loaded, no verdict is written, nothing in
``app.py`` imports it. It reads the market index (read-only), the EODHD key from the local
``.env`` and nothing else. All arithmetic is in ``rules.py``; the one optional language-model
step (``why.py``) may only write a line of prose about a company it was handed, and runs under
the owner's subscription login or not at all. ``docs/BARGAIN_SCAN.md``.
"""
