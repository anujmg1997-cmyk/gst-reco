"""GSTR-3B working from books + GSTR-2B (+ purchase reco)."""
from collections import defaultdict

from .normalize import STATE_CODES, clean_gstin, is_valid_gstin, r2

HEADS = ("taxable", "igst", "cgst", "sgst", "cess")


def _sum(docs, pred=lambda d: True):
    t = dict.fromkeys(HEADS, 0.0)
    for d in docs:
        if pred(d):
            for h in HEADS:
                t[h] += d.sign * getattr(d, h)
    return {h: r2(v) for h, v in t.items()}


def compute_3b(out_docs, in_books, portal_2b, purchase_rows=None, company_gstin="", claimed=None,
               rcm_journals=None):
    """Returns list of (section, label, dict(taxable, igst, cgst, sgst, cess)) rows.
    claimed: the purchase-reco rows the user ticked. When given, ITC (4A) comes only from them; each
    row uses its GSTR-2B figures, or the books figures if the bill is not in 2B."""
    home = clean_gstin(company_gstin)[:2]
    rows = []
    rows.append(("3.1(a)", "Outward taxable supplies (books)", _sum(out_docs, lambda d: d.tax > 0)))
    rows.append(("3.1(c)", "Nil-rated / exempt / no-tax outward (books, verify)",
                 _sum(out_docs, lambda d: d.tax == 0)))
    if purchase_rows:
        rcm_docs = [r.claim_doc for r in purchase_rows if r.rcm]
        rcm = _sum(rcm_docs)
        rows.append(("3.1(d)", f"Inward supplies liable to reverse charge (books + 2B, {len(rcm_docs)} bills)", rcm))
    else:
        rcm = _sum(portal_2b, lambda d: d.rcm)
        rows.append(("3.1(d)", "Inward supplies liable to reverse charge (per 2B)", rcm))

    if rcm_journals:
        booked = {h: r2(sum(j.get(h, 0.0) for j in rcm_journals)) for h in HEADS if h != "taxable"}
        rows.append(("Books", f"Reverse-charge tax booked in Tally journals ({len(rcm_journals)}) – compare "
                              f"with 3.1(d)", {**booked, "taxable": 0.0}))

    # 3.2 inter-state supplies to unregistered persons by place of supply
    by_pos = defaultdict(list)
    for d in out_docs:
        pos = d.pos or home
        if d.tax > 0 and not is_valid_gstin(d.gstin) and pos != home:
            by_pos[pos].append(d)
    for pos, docs in sorted(by_pos.items()):
        rows.append(("3.2", f"Inter-state to unregistered – {pos} {STATE_CODES.get(pos, '')}", _sum(docs)))

    itc_2b = _sum(portal_2b, lambda d: not d.rcm and d.itc_avail != "N")
    if claimed is not None:
        c_rcm = [r.claim_doc for r in claimed if r.rcm]
        c_other = [r.claim_doc for r in claimed if not r.rcm]
        itc_rcm = {**_sum(c_rcm), "taxable": 0.0}
        itc_other = _sum(c_other)
        not_in_2b = sum(1 for r in claimed if not r.portal and not r.rcm)
        blocked = sum(1 for r in claimed if r.portal and r.portal.itc_avail == "N")
        rows.append(("4(A)(3)", f"ITC – reverse charge, ticked bills ({len(c_rcm)})", itc_rcm))
        warn = []
        if not_in_2b:
            warn.append(f"{not_in_2b} not in 2B")
        if blocked:
            warn.append(f"{blocked} marked ITC not available in 2B")
        rows.append(("4(A)(5)", f"ITC – all other, ticked bills ({len(c_other)})"
                     + (f" – check: {', '.join(warn)}" if warn else ""), itc_other))
        rows.append(("Info", "ITC available per GSTR-2B (all bills, for reference)", itc_2b))
        itc_used = {h: r2(itc_other[h] + itc_rcm[h]) for h in HEADS}
    else:
        rows.append(("4(A)(3)", "ITC – inward supplies liable to reverse charge (per 2B)", {**rcm, "taxable": 0.0}))
        rows.append(("4(A)(5)", "ITC – all other ITC available per GSTR-2B", itc_2b))
        itc_used = {h: r2(itc_2b[h] + (rcm[h] if h != "taxable" else 0)) for h in HEADS}
    rows.append(("4(B)", "ITC not available per 2B (itcavl = N) – reverse / do not claim",
                 _sum(portal_2b, lambda d: d.itc_avail == "N")))
    rows.append(("Books", "ITC as per purchase books", _sum(in_books, lambda d: not d.rcm)))

    out = rows[0][2]
    net = {h: r2(out[h] - itc_used[h]) for h in HEADS if h != "taxable"}
    net["taxable"] = 0.0
    rows.append(("Net", "Indicative output tax − ITC claimed (before cross-utilisation; negative = carry "
                        "forward)", net))
    rows.append(("Cash", "Reverse-charge tax payable in cash (3.1(d))", {**rcm, "taxable": 0.0}))
    return rows
