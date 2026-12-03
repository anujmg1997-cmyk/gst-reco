"""Build GSTR-1 JSON (offline-tool / portal upload format) from Tally sales documents."""
import json
from collections import defaultdict

from .models import Doc
from .normalize import clean_gstin, fmt_date, is_valid_gstin, r2

B2CL_LIMIT = 100000.0      # inter-state B2C invoice value threshold (Rs 1 lakh, w.e.f. Aug-2024)
JSON_VERSION = "GST3.2.1"


def _itm(rl, inter, num):
    det = {"rt": rl.rate, "txval": r2(rl.taxable)}
    if inter:
        det["iamt"] = r2(rl.igst)
    else:
        det["camt"] = r2(rl.cgst)
        det["samt"] = r2(rl.sgst)
    det["csamt"] = r2(rl.cess)
    return {"num": num, "itm_det": det}


def _itms(doc, inter):
    out, seen = [], set()
    for rl in doc.rate_lines:
        num = int(round(rl.rate * 100)) + 1
        while num in seen:
            num += 1
        seen.add(num)
        out.append(_itm(rl, inter, num))
    return out


DOC_NATURE = {"INV": 1, "CN": 5}     # GSTR-1 Table 13: 1 = invoices for outward supply, 5 = credit notes


def _series_key(vno):
    """'S/001/26-27' -> ('S/#/26-27', 1, '001'): the voucher number with its running serial replaced by #."""
    import re as _re
    from .normalize import mask_fy
    masked = mask_fy(vno, "\x00")
    runs = [m for m in _re.finditer(r"\d+", masked)] or [m for m in _re.finditer(r"\d+", vno)]
    if not runs:
        return None
    m = runs[-1]
    return vno[:m.start()] + "#" + vno[m.end():], int(m.group(0)), m.group(0)


def build_doc_issue(register):
    """Table 13 from the month's sales invoice / credit note numbers (cancelled ones included).
    Each numbering series becomes one row; gaps in a series are counted as cancelled."""
    warnings = []
    det = []
    for kind, code in DOC_NATURE.items():
        series = defaultdict(list)
        odd = 0
        for r in register:
            if r.get("kind") != kind:
                continue
            k = _series_key(str(r["vno"]))
            if not k:
                odd += 1
                continue
            series[k[0]].append((k[1], k[2], r["cancelled"]))
        if odd:
            warnings.append(f"Table 13: {odd} {'invoice' if kind == 'INV' else 'credit note'} number(s) without "
                            f"digits – add them in the offline tool")
        docs = []
        for i, (tmpl, items) in enumerate(sorted(series.items()), start=1):
            items.sort()
            lo, hi = items[0], items[-1]
            total = hi[0] - lo[0] + 1
            active = len({n for n, _, c in items if not c})
            cancel = total - active
            gaps = total - len({n for n, _, _ in items})
            if gaps:
                warnings.append(f"Table 13: series {tmpl.replace('#', '…')} has {gaps} missing number(s) – "
                                f"counted as cancelled; check Tally")
            docs.append({"num": i, "from": tmpl.replace("#", lo[1]), "to": tmpl.replace("#", hi[1]),
                         "totnum": total, "cancel": cancel, "net_issue": total - cancel})
        if docs:
            det.append({"doc_num": code, "docs": docs})
    return ({"doc_det": det} if det else None), warnings


def build_gstr1(docs, company_gstin, fp, include_hsn=True, register=None):
    """docs: outward books docs for ONE month. fp: 'MMYYYY'. register: that month's sales document numbers
    (see tally.vouchers_to_docs) for Table 13. Returns (json_dict, warnings, summary)."""
    company_gstin = clean_gstin(company_gstin)
    home = company_gstin[:2]
    warnings = []
    b2b, cdnr = defaultdict(list), defaultdict(list)
    b2cl = defaultdict(list)
    cdnur = []
    b2cs = defaultdict(lambda: defaultdict(float))
    hsn = {"b2b": defaultdict(lambda: defaultdict(float)), "b2c": defaultdict(lambda: defaultdict(float))}
    no_hsn = 0
    summary = defaultdict(lambda: [0, 0.0, 0.0])

    def add_summary(sec, d):
        summary[sec][0] += 1
        summary[sec][1] += d.sign * d.taxable
        summary[sec][2] += d.sign * d.tax

    for d in docs:
        if d.direction != "out":
            continue
        if not d.tax and d.taxable:
            warnings.append(f"{d.inv_no}: no tax – nil/exempt/export not exported to JSON, enter in Table 8/6A")
            continue
        pos = d.pos or (d.gstin[:2] if d.gstin else home)
        inter = pos != home
        registered = is_valid_gstin(d.gstin)
        if d.gstin and not registered:
            warnings.append(f"{d.inv_no}: invalid GSTIN {d.gstin} – treated as B2C")
        for w in d.warnings:
            warnings.append(f"{d.inv_no}: {w}")
        base = {"val": r2(d.total), "pos": pos}
        if d.doc_type == "INV":
            if registered:
                b2b[d.gstin].append({"inum": d.inv_no, "idt": fmt_date(d.inv_date), **base,
                                     "rchrg": "N", "inv_typ": "R", "itms": _itms(d, inter)})
                add_summary("B2B", d)
            elif inter and d.total > B2CL_LIMIT:
                b2cl[pos].append({"inum": d.inv_no, "idt": fmt_date(d.inv_date), "val": r2(d.total),
                                  "itms": _itms(d, True)})
                add_summary("B2CL", d)
            else:
                for rl in d.rate_lines:
                    a = b2cs[("INTER" if inter else "INTRA", pos, rl.rate)]
                    a["txval"] += rl.taxable
                    a["iamt"] += rl.igst
                    a["camt"] += rl.cgst
                    a["samt"] += rl.sgst
                    a["csamt"] += rl.cess
                add_summary("B2CS", d)
        else:  # CN / DN
            ntty = "C" if d.doc_type == "CN" else "D"
            if registered:
                cdnr[d.gstin].append({"ntty": ntty, "nt_num": d.inv_no, "nt_dt": fmt_date(d.inv_date),
                                      **base, "rchrg": "N", "inv_typ": "R", "itms": _itms(d, inter)})
                add_summary("CDNR", d)
            elif inter and d.total > B2CL_LIMIT:
                cdnur.append({"typ": "B2CL", "ntty": ntty, "nt_num": d.inv_no,
                              "nt_dt": fmt_date(d.inv_date), **base, "itms": _itms(d, True)})
                add_summary("CDNUR", d)
            else:
                s = -1 if ntty == "C" else 1
                for rl in d.rate_lines:
                    a = b2cs[("INTER" if inter else "INTRA", pos, rl.rate)]
                    for k, v in (("txval", rl.taxable), ("iamt", rl.igst), ("camt", rl.cgst),
                                 ("samt", rl.sgst), ("csamt", rl.cess)):
                        a[k] += s * v
                add_summary("B2CS (net of notes)", d)

        # HSN summary (credit notes reduce)
        bucket = hsn["b2b" if registered else "b2c"]
        if d.items:
            for it in d.items:
                if not it.hsn:
                    no_hsn += 1
                    continue
                h = bucket[(it.hsn, it.uqc, it.rate)]
                h["qty"] += d.sign * it.qty
                for k, v in (("txval", it.taxable), ("iamt", it.igst), ("camt", it.cgst),
                             ("samt", it.sgst), ("csamt", it.cess)):
                    h[k] += d.sign * v
        else:
            no_hsn += 1

    out = {"gstin": company_gstin, "fp": fp, "version": JSON_VERSION, "hash": "hash"}
    if b2b:
        out["b2b"] = [{"ctin": g, "inv": v} for g, v in sorted(b2b.items())]
    if b2cl:
        out["b2cl"] = [{"pos": p, "inv": v} for p, v in sorted(b2cl.items())]
    if b2cs:
        rows = []
        for (sply, pos, rt), a in sorted(b2cs.items()):
            row = {"sply_ty": sply, "pos": pos, "typ": "OE", "rt": rt, "txval": r2(a["txval"])}
            if sply == "INTER":
                row["iamt"] = r2(a["iamt"])
            else:
                row["camt"], row["samt"] = r2(a["camt"]), r2(a["samt"])
            row["csamt"] = r2(a["csamt"])
            if row["txval"] < 0:
                warnings.append(f"B2CS POS {pos} @ {rt}% is negative after credit notes – adjust manually")
            rows.append(row)
        out["b2cs"] = rows
    if cdnr:
        out["cdnr"] = [{"ctin": g, "nt": v} for g, v in sorted(cdnr.items())]
    if cdnur:
        out["cdnur"] = cdnur
    if include_hsn and (hsn["b2b"] or hsn["b2c"]):
        sec = {}
        for kind in ("b2b", "b2c"):
            lst = []
            for i, ((code, uqc, rt), a) in enumerate(sorted(hsn[kind].items()), start=1):
                lst.append({"num": i, "hsn_sc": code, "uqc": uqc, "qty": round(a["qty"], 3), "rt": rt,
                            "txval": r2(a["txval"]), "iamt": r2(a["iamt"]), "camt": r2(a["camt"]),
                            "samt": r2(a["samt"]), "csamt": r2(a["csamt"])})
            if lst:
                sec[f"hsn_{kind}"] = lst
        out["hsn"] = sec
    if no_hsn:
        warnings.append(f"{no_hsn} line(s) without HSN/SAC – set the HSN/SAC on the stock item, or on the sales "
                        f"ledger (or its group) for service invoices, then generate again")
    short = sorted({h for kind in ("b2b", "b2c") for (h, _, _) in hsn[kind] if len(str(h)) < 4})
    if short:
        warnings.append(f"HSN/SAC shorter than 4 digits: {', '.join(short)} – the portal needs 4 or 6 digits "
                        f"depending on turnover")
    if register is not None:
        doc_issue, w = build_doc_issue(register)
        warnings += w
        if doc_issue:
            out["doc_issue"] = doc_issue
            summary["Table 13 (documents)"] = [sum(len(d["docs"]) for d in doc_issue["doc_det"]), 0.0, 0.0]
        else:
            warnings.append("Table 13: no sales voucher numbers found for this month")
    summ = [(k, v[0], r2(v[1]), r2(v[2])) for k, v in summary.items()]
    return out, warnings, summ


def save_gstr1(data, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    return path


def books_b2cs(docs, company_gstin):
    """Aggregate B2C small docs by (pos, rate) – for comparison with filed GSTR-1 B2CS."""
    data, _, _ = build_gstr1(docs, company_gstin, "000000", include_hsn=False)
    agg = defaultdict(lambda: defaultdict(float))
    for r in data.get("b2cs", []):
        a = agg[(r["pos"], r["rt"])]
        for f in ("txval", "iamt", "camt", "samt", "csamt"):
            a[f] += r.get(f, 0)
    return {k: dict(v) for k, v in agg.items()}


def section_of(d: Doc, company_gstin: str) -> str:
    """GSTR-1 table a books document falls in: B2B, B2CL, B2CS, CDNR, CDNUR or NIL."""
    home = clean_gstin(company_gstin)[:2]
    if not d.tax:
        return "NIL"
    pos = d.pos or (d.gstin[:2] if d.gstin else home)
    inter = pos != home
    if is_valid_gstin(d.gstin):
        return "B2B" if d.doc_type == "INV" else "CDNR"
    if inter and d.total > B2CL_LIMIT:
        return "B2CL" if d.doc_type == "INV" else "CDNUR"
    return "B2CS"
