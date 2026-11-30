"""The weekly PDF: page 1 is the one sentence, the counts and the flagged holdings with their
alternative; then new names, departures, one-week drops and every holding's scores.

Layout only. Every figure is computed elsewhere (``rules``, ``report``, ``holdings``); nothing is
worked out here. A4 portrait with large-enough type to read on a phone. ``reportlab`` is imported
when a PDF is written, so the package imports without it.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional
from xml.sax.saxutils import escape

from . import report
from .config import Config

DISCLAIMER = "Screened by maths, not a recommendation."
FONT_DIRS = (Path("C:/Windows/Fonts"), Path("/usr/share/fonts/truetype/dejavu"))
FONT_FILES = (("arial.ttf", "arialbd.ttf"), ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"))


def _fonts() -> tuple[str, str, bool]:
    """(regular, bold, unicode). A system TrueType font when there is one, so company names in
    any script print; otherwise the built-in Helvetica and names are reduced to Latin-1."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    for folder in FONT_DIRS:
        for regular, bold in FONT_FILES:
            if (folder / regular).exists() and (folder / bold).exists():
                try:
                    pdfmetrics.registerFont(TTFont("ScanText", str(folder / regular)))
                    pdfmetrics.registerFont(TTFont("ScanText-Bold", str(folder / bold)))
                    pdfmetrics.registerFontFamily("ScanText", normal="ScanText", bold="ScanText-Bold",
                                                  italic="ScanText", boldItalic="ScanText-Bold")
                    return "ScanText", "ScanText-Bold", True
                except Exception:               # noqa: BLE001 - a broken font file is not fatal
                    continue
    return "Helvetica", "Helvetica-Bold", False


def _pct(value, signed: bool = True) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.0f}%" if signed else f"{value:.0f}%"


def _valuation(row: dict) -> str:
    if row.get("fwd_pe") is None or row.get("avg_pe") is None:
        return "n/a"
    gap = (row["fwd_pe"] / row["avg_pe"] - 1) * 100
    return f"{row['fwd_pe']:.1f} vs {row['avg_pe']:.1f} ({gap:+.0f}%)"


def _chip(row: dict) -> str:
    return " (chip or AI-related)" if row.get("chip_ai") else ""


def write_pdf(path: Path, *, day, headline: str, counts: str, changes, result, cfg: Config,
              holdings=None, holdings_error: str = "", why: Optional[dict] = None, why_note: str = "",
              problem: str = "", dry_run: bool = False) -> Path:
    """Write the report. ``changes`` / ``result`` are the scan's; ``holdings`` is a
    ``HoldingsResult`` or None when the check did not run (``holdings_error`` says why)."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    regular, bold, unicode_ok = _fonts()

    def clean(text) -> str:
        text = str(text)
        if not unicode_ok:
            text = text.encode("latin-1", "replace").decode("latin-1")
        return escape(text)

    body = ParagraphStyle("body", fontName=regular, fontSize=10.5, leading=14)
    small = ParagraphStyle("small", parent=body, fontSize=8.5, leading=11, textColor=colors.HexColor("#444444"))
    cell = ParagraphStyle("cell", parent=body, fontSize=8.5, leading=10.5)
    head = ParagraphStyle("head", parent=cell, fontName=bold)
    title = ParagraphStyle("title", parent=body, fontName=bold, fontSize=17, leading=21)
    lead = ParagraphStyle("lead", parent=body, fontName=bold, fontSize=13, leading=17)
    section = ParagraphStyle("section", parent=body, fontName=bold, fontSize=12.5, leading=16, spaceBefore=10,
                             spaceAfter=4)
    alert = ParagraphStyle("alert", parent=body, fontName=bold, textColor=colors.HexColor("#a40000"))
    width = A4[0] - 28 * mm

    def para(text, style=body):
        return Paragraph(clean(text), style)

    def table(header: list, rows: list, widths: list, shade_pairs: bool = False):
        data = [[Paragraph(clean(h), head) for h in header]]
        data += [[c if hasattr(c, "wrap") else Paragraph(clean(c), cell) for c in row] for row in rows]
        total = sum(widths)
        made = Table(data, colWidths=[width * w / total for w in widths], repeatRows=1)
        style = [("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#bbbbbb")),
                 ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8e8e8")),
                 ("VALIGN", (0, 0), (-1, -1), "TOP"),
                 ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                 ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5)]
        if shade_pairs:
            for index in range(1, len(data), 2):                 # the holding's line of each pair
                style.append(("BACKGROUND", (0, index), (-1, index), colors.HexColor("#fff4d6")))
        made.setStyle(TableStyle(style))
        return made

    def bullets(lines: list) -> list:
        return [Paragraph("• " + clean(line), body) for line in lines] or [para("None.")]

    name = report.display_name
    story = [para(f"Weekly bargain scan – {day.isoformat()}" + (" (dry run)" if dry_run else ""), title),
             Spacer(1, 4)]
    if problem:
        story += [para(problem, alert), Spacer(1, 4)]
    story += [para(headline, lead), Spacer(1, 6), para(counts)]
    since = f"the scan of {changes.previous_date}" if changes.previous_date else "no earlier scan"
    story += [para(f"Compared with {since}. {result.funnel.get('passing', 0)} companies are on the "
                   f"bargain list now ({changes.previous_count} before).", small),
              para(DISCLAIMER, small)]

    # ---- page 1: flagged holdings, each above its alternative --------------------------
    story.append(para("Holdings worth a look: possible switch", section))
    measures = ["Below 1-year high", "Profit forecast, change", "Price / expected profit vs own average",
                "Analyst upside"]
    measure_widths = [11, 11, 17, 10]

    def measure_cells(row: dict) -> list:
        return [_pct(row.get("pct_below_high"), False), _pct(row.get("fc_change_pct")), _valuation(row),
                _pct(row.get("analyst_upside_pct"))]

    if holdings is None:
        story.append(para(holdings_error or "The holdings check did not run this week."))
    elif holdings.note and not holdings.rows:
        story.append(para(holdings.note))
    elif not holdings.flagged:
        story.append(para(f"None of your {len(holdings.rows)} single-stock holdings is flagged this week: "
                          f"no company on the bargain list in the same sector or region is clearly "
                          f"better on all three measures."))
    else:
        rows = []
        for item in holdings.flagged:
            mine, other = item["holding"], item["alternative"]
            rows.append([Paragraph(f"<b>You hold:</b> {clean(name(mine))}{clean(_chip(mine))}"
                                   f"<br/>{clean(mine.get('account') or '')}", cell),
                         *measure_cells(mine), f"Selling would mean {mine['sale']}."])
            rows.append([Paragraph(f"<b>Alternative:</b> {clean(name(other))}{clean(_chip(other))}"
                                   f"<br/>{clean(other.get('home_country') or other.get('region') or '')}, "
                                   f"{clean(item['basis'])}", cell),
                         *measure_cells(other), "Why: " + "; ".join(item["reasons"]) + "."])
        story.append(table(["Company", *measures, "Note"], rows, [27, *measure_widths, 24],
                           shade_pairs=True))
        story.append(Spacer(1, 4))
        story.append(para("Each shaded line is a holding; the line under it is the bargain-list company it "
                          "is compared with. A holding is flagged only when the alternative is better on "
                          "all three of profit forecast, price against its own average and analyst upside. "
                          "The fall from the one-year high is shown and decides nothing. Gains and losses "
                          "are estimates from your last broker export; for a "
                          "holding in a tax-sheltered account, check whether tax applies at all.", small))
    if holdings is not None and holdings.rows:
        chips = list(dict.fromkeys(name(r) for r in holdings.rows if r.get("chip_ai")))
        if chips:
            story.append(Spacer(1, 4))
            story.append(para(f"Chip or AI-related among your holdings ({len(chips)}): " + ", ".join(chips) + "."))
    story.append(PageBreak())

    # ---- new on the list ---------------------------------------------------------------
    story.append(para(f"New on the bargain list ({len(changes.new)})", section))
    if changes.first_run:
        story.append(para("This is the first scan, so every company counts as new.", small))
    if changes.new:
        rows = []
        for row in changes.new:
            caution = "; ".join(row.get("flags") or []) or "–"
            analysts = "" if row.get("n_analysts") is None else f" ({row['n_analysts']:.0f} analysts)"
            rows.append([f"{name(row)}{report._tags(row)}", row.get("home_country") or row.get("region") or "",
                         report._size(row), *measure_cells(row)[:3],
                         _pct(row.get("analyst_upside_pct")) + analysts, caution])
        story.append(table(["Company", "Country", "Size", *measures, "Caution"], rows,
                           [22, 11, 12, 8, 9, 15, 11, 17]))
    else:
        story.append(para("None."))

    story.append(para(f"Left the list ({len(changes.left)})", section))
    story += bullets([f"{name(old)}{report._tags(old)}: {reason}." for old, reason in changes.left])

    story.append(para(f"Fell 10% or more in one week ({len(changes.fell)})", section))
    story += bullets([f"{name(row)}{report._tags(row)}: {row['week_change_pct']:+.0f}% this week, now "
                      f"{row['pct_below_high']:.0f}% below its one-year high." for row in changes.fell])

    if why or why_note:
        story.append(para("Possible reasons (web search, not verified)", section))
        lines = []
        for ticker, item in (why or {}).items():
            row = result.rows.get(ticker) or changes.companies.get(ticker) or {"name": ticker}
            source = f" Source: {item['url']}" if item.get("url") else ""
            lines.append(f"{name(row)}: {item['line']}{source}")
        if why_note:
            lines.append(why_note)
        story += bullets(lines)

    # ---- every holding's scores --------------------------------------------------------
    story.append(para("Your holdings: full scores", section))
    if holdings is None:
        story.append(para(holdings_error or "The holdings check did not run this week."))
    else:
        if holdings.rows:
            rows = []
            for row in holdings.rows:
                notes = ([row["chip_ai"] if row["chip_ai"] != "yes" else "chip or AI-related"]
                         if row.get("chip_ai") else []) + list(row.get("notes") or [])
                rows.append([f"{name(row)}", row.get("account") or "", *measure_cells(row),
                             row["sale"], "; ".join(notes) or "–"])
            story.append(table(["Holding", "Account", *measures, "If sold", "Note"], rows,
                               [20, 9, 8, 9, 15, 8, 14, 20]))
            if holdings.as_of:
                story.append(para(f"Holdings and purchase prices as in your broker exports (oldest: "
                                  f"{holdings.as_of}). A position bought or sold since then is not "
                                  f"reflected until a newer export is imported.", small))
        elif holdings.note:
            story.append(para(holdings.note))
        if holdings.skipped:
            story.append(Spacer(1, 4))
            story.append(para(f"Not scored: funds and ETFs ({len(holdings.skipped)}). Only single stocks are "
                              "scored. Skipped: " + ", ".join(h.name for h in holdings.skipped) + ".", small))
        if holdings.unresolved:
            story.append(Spacer(1, 4))
            reasons: dict = {}
            for h, reason in holdings.unresolved:
                reasons.setdefault(reason, []).append(h.name)
            story.append(para("Could not be scored: " + "; ".join(
                f"{', '.join(names)}: {reason}" for reason, names in reasons.items()) + ".", small))
        if holdings.waiting:
            story.append(para("Waiting for an EODHD lookup (next run): " + ", ".join(holdings.waiting) + ".", small))

    # ---- housekeeping ------------------------------------------------------------------
    story.append(para("About this run", section))
    funnel = result.funnel
    lines = [f"EODHD units: {result.units_run:,} this run (stop {cfg.units.per_run_stop:,}), "
             f"{result.units_month:,} this month (cap {cfg.units.monthly_cap:,})."
             + (f" Stopped early: {result.stop}." if result.stop else ""),
             f"{funnel.get('universe', 0):,} companies in the index for these markets; "
             f"{funnel.get('liquid', 0):,} trade enough; {funnel.get('fallen', 0):,} are "
             f"{cfg.thresholds.min_fall_pct:.0f}% or more below their one-year high; "
             f"{funnel.get('profitable', 0):,} made a profit in each of the last three years; "
             f"{funnel.get('debt_ok', 0):,} pass the debt test; {funnel.get('covered', 0):,} have analyst "
             f"cover; {funnel.get('passing', 0):,} pass every test."]
    if changes.unchecked:
        lines.append(f"Kept on the list but not checked this week ({len(changes.unchecked)}): "
                     + ", ".join(name(row) for row, _, _ in changes.unchecked) + ".")
    if result.waiting:
        lines.append(f"Waiting for an EODHD lookup, carried to the next run ({len(result.waiting)}): "
                     + ", ".join(name(result.rows[t]) for t in result.waiting) + ".")
    lines += list(result.notes)
    story += [para(line, small) for line in lines]
    story.append(para(DISCLAIMER + " Company sizes come from the market index and can be weeks old.", small))

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont(regular, 8)
        canvas.setFillColor(colors.HexColor("#666666"))
        canvas.drawString(14 * mm, 8 * mm, f"Weekly bargain scan – {day.isoformat()} – {DISCLAIMER}")
        canvas.drawRightString(A4[0] - 14 * mm, 8 * mm, f"Page {document.page}")
        canvas.restoreState()

    path.parent.mkdir(parents=True, exist_ok=True)
    SimpleDocTemplate(str(path), pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm, topMargin=14 * mm,
                      bottomMargin=14 * mm, title=f"Weekly bargain scan – {day.isoformat()}",
                      author="Aristos bargain scan").build(story, onFirstPage=footer, onLaterPages=footer)
    return path
