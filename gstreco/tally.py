"""TallyPrime connector (XML over HTTP, default port 9000) and voucher -> GST document conversion.

Enable in TallyPrime:  F1 (Help) > Settings > Connectivity > Client/Server configuration
    TallyPrime acts as: Both (or Server),  Enable ODBC: Yes,  Port: 9000
The company must be open (loaded) in Tally while fetching.
"""
import os
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date, timedelta
from xml.sax.saxutils import escape

from .models import Doc, ItemLine, RateLine
from .normalize import (clean_gstin, is_valid_gstin, parse_date, r2, snap_rate, state_code,
                        to_float)


class TallyError(Exception):
    pass


_BAD_REF = re.compile(r"&#(?:0*(?:[0-8]|1[0-9]|2[0-9]|3[01])|x0*[0-1]?[0-9a-fA-F]);")
_BAD_CHR = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")
_TAG = re.compile(r"<[^<>!?][^<>]*>")
_PREFIXED_NAME = re.compile(r"^(</?)([A-Za-z_][\w.\-]*):(?=[A-Za-z_])")
_PREFIXED_ATTR = re.compile(r"(\s)([A-Za-z_][\w.\-]*):([A-Za-z_][\w.\-]*)(\s*=)")


def _strip_prefixes(tag: str) -> str:
    """Tally writes user-defined fields as <UDF:NAME ...> without declaring the prefix, which XML parsers
    reject ("unbound prefix"). Turn <UDF:NAME> into <UDF_NAME> (and the same for attributes)."""
    if ":" not in tag:
        return tag
    tag = _PREFIXED_NAME.sub(lambda m: f"{m.group(1)}{m.group(2)}_", tag)
    return _PREFIXED_ATTR.sub(lambda m: f"{m.group(1)}{m.group(2)}_{m.group(3)}{m.group(4)}", tag)


def _clean_xml(raw: bytes) -> str:
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8", errors="replace")
    text = _BAD_REF.sub("", text)
    text = _BAD_CHR.sub("", text)
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
    if ":" in text:
        text = _TAG.sub(lambda m: _strip_prefixes(m.group(0)), text)
    return text


def parse_xml(raw: bytes) -> ET.Element:
    try:
        return ET.fromstring(_clean_xml(raw))
    except ET.ParseError as e:
        raise TallyError(f"Could not read Tally XML: {e}")


def _txt(el, tag) -> str:
    v = el.findtext(tag)
    return v.strip() if v else ""


def _name(el) -> str:
    return (el.get("NAME") or _txt(el, "NAME")).strip()


def _yes(v) -> bool:
    return str(v).strip().lower() == "yes"


def _collection_request(coll, type_, fetch, company=None, d_from=None, d_to=None,
                        filters=None, systems="") -> str:
    sv = "<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>"
    if company:
        sv += f"<SVCURRENTCOMPANY>{escape(company)}</SVCURRENTCOMPANY>"
    if d_from and d_to:
        sv += (f"<SVFROMDATE TYPE=\"Date\">{d_from:%Y%m%d}</SVFROMDATE>"
               f"<SVTODATE TYPE=\"Date\">{d_to:%Y%m%d}</SVTODATE>")
    flt = f"<FILTERS>{','.join(filters)}</FILTERS>" if filters else ""
    return (
        "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST>"
        f"<TYPE>Collection</TYPE><ID>{coll}</ID></HEADER><BODY><DESC>"
        f"<STATICVARIABLES>{sv}</STATICVARIABLES><TDL><TDLMESSAGE>"
        f"<COLLECTION NAME=\"{coll}\" ISMODIFY=\"No\"><TYPE>{type_}</TYPE><FETCH>{fetch}</FETCH>{flt}"
        f"</COLLECTION>{systems}</TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
    )


VOUCHER_FETCH = ("DATE,VOUCHERNUMBER,VOUCHERTYPENAME,PARTYLEDGERNAME,PARTYNAME,PARTYGSTIN,"
                 "REFERENCE,REFERENCEDATE,PLACEOFSUPPLY,STATENAME,ISCANCELLED,ISOPTIONAL,ISDELETED,"
                 "ALLLEDGERENTRIES.LIST,LEDGERENTRIES.LIST,ALLINVENTORYENTRIES.LIST,INVENTORYENTRIES.LIST,"
                 "ISREVERSECHARGEAPPLICABLE,GSTNATUREOFRETURN,VCHGSTCLASS")
VOUCHER_FILTER = ('<SYSTEM TYPE="Formulae" NAME="GSTRVchFilter">NOT $IsOptional'
                  ' AND ($$IsSales:$VoucherTypeName OR $$IsPurchase:$VoucherTypeName OR'
                  ' $$IsCreditNote:$VoucherTypeName OR $$IsDebitNote:$VoucherTypeName OR'
                  ' $$IsJournal:$VoucherTypeName)</SYSTEM>')


class TallyClient:
    def __init__(self, host="localhost", port=9000, timeout=180):
        self.host, self.port, self.timeout = host, int(port), timeout

    @property
    def url(self):
        return f"http://{self.host}:{self.port}"

    def post_raw(self, xml: str) -> bytes:
        req = urllib.request.Request(self.url, data=xml.encode("utf-8"),
                                     headers={"Content-Type": "text/xml;charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.read()
        except (urllib.error.URLError, OSError) as e:
            raise TallyError(
                f"Could not reach Tally at {self.url}. Open TallyPrime with the company loaded and "
                f"enable the HTTP/ODBC server on port {self.port} (F1 > Settings > Connectivity). [{e}]")

    def post(self, xml: str) -> ET.Element:
        root = parse_xml(self.post_raw(xml))
        err = root.findtext(".//LINEERROR")
        if err:
            raise TallyError(f"Tally returned an error: {err.strip()}")
        return root

    def list_companies(self):
        root = self.post(_collection_request("GSTRCompanies", "Company", "NAME"))
        return sorted({_name(c) for c in root.iter("COMPANY") if _name(c)})

    def fetch_masters_raw(self, company):
        parts = [
            ("GSTRLedgers", "Ledger", "NAME,PARENT,PARTYGSTIN,GSTDUTYHEAD,TAXTYPE,LEDSTATENAME,"
                                      "GSTREGISTRATIONTYPE,LEDGSTREGDETAILS.LIST,GSTDETAILS.LIST,HSNDETAILS.LIST,"
                                      "ISREVERSECHARGEAPPLICABLE,GSTAPPLICABLE,GSTTYPEOFSUPPLY"),
            ("GSTRGroups", "Group", "NAME,PARENT,GSTDETAILS.LIST,HSNDETAILS.LIST"),
            ("GSTRVchTypes", "VoucherType", "NAME,PARENT"),
            ("GSTRItems", "StockItem", "NAME,BASEUNITS,GSTDETAILS.LIST,HSNDETAILS.LIST"),
        ]
        return [self._post_fallback(lambda f, c=c, t=t: _collection_request(c, t, f, company), f, t)
                for c, t, f in parts]

    def fetch_vouchers_raw(self, company, d_from, d_to) -> bytes:
        return self._post_fallback(lambda f: _collection_request("GSTRVouchers", "Voucher", f, company, d_from,
                                                                 d_to, ["GSTRVchFilter"], VOUCHER_FILTER),
                                   VOUCHER_FETCH, "Voucher")

    _OPTIONAL_FIELDS = ("ISREVERSECHARGEAPPLICABLE", "GSTNATUREOFRETURN", "VCHGSTCLASS", "GSTAPPLICABLE",
                        "GSTTYPEOFSUPPLY", "GSTDETAILS.LIST", "HSNDETAILS.LIST")

    def _post_fallback(self, make, fetch, type_):
        """Ask with the extra GST fields; if this Tally release rejects one, ask again without them."""
        raw = self.post_raw(make(fetch))
        if b"LINEERROR" in raw[:4000] or b"L\x00I\x00N\x00E\x00E\x00R\x00R\x00O\x00R" in raw[:8000]:
            keep = ",".join(f for f in fetch.split(",") if f not in self._OPTIONAL_FIELDS or type_ == "StockItem")
            raw = self.post_raw(make(keep))
        return raw


# ------------------------------------------------------------------ masters
class TallyMasters:
    def __init__(self):
        self.ledgers = {}   # name -> dict(parent, gstin, duty_head, state)
        self.groups = {}    # name -> parent
        self.vtypes = {}    # name -> parent
        self.items = {}     # name -> dict(unit, gst=[(from, hsn, rate)])
        self.group_gst = {}  # group name -> [(from, hsn, rate)]
        self.line_hsn = {}   # ledger -> HSN/SAC seen on voucher lines
        self._under = {}

    def load(self, root: ET.Element):
        for l in root.iter("LEDGER"):
            n = _name(l)
            if not n:
                continue
            gstin = _txt(l, "PARTYGSTIN")
            if not gstin:
                for g in l.iter("GSTIN"):
                    if g.text and g.text.strip():
                        gstin = g.text.strip()
            self.ledgers[n] = {
                "parent": _txt(l, "PARENT"), "gstin": clean_gstin(gstin),
                "duty_head": _txt(l, "GSTDUTYHEAD"), "tax_type": _txt(l, "TAXTYPE"),
                "state": _txt(l, "LEDSTATENAME"), "gst": _gst_entries(l), "rcm": _rcm_flag(l),
            }
        for g in root.iter("GROUP"):
            if _name(g):
                self.groups[_name(g)] = _txt(g, "PARENT")
                gst = _gst_entries(g)
                if gst:
                    self.group_gst[_name(g)] = gst
        for v in root.iter("VOUCHERTYPE"):
            if _name(v):
                self.vtypes[_name(v)] = _txt(v, "PARENT")
        for s in root.iter("STOCKITEM"):
            n = _name(s)
            if not n:
                continue
            self.items[n] = {"unit": _txt(s, "BASEUNITS"), "gst": _gst_entries(s)}
        return self

    def group_chain(self, g):
        chain, seen = [], set()
        while g and g not in seen and g.lower() != "primary":
            chain.append(g)
            seen.add(g)
            g = self.groups.get(g, "")
        return chain

    def ledger_under(self, ledger, group) -> bool:
        key = (ledger, group)
        hit = self._under.get(key)
        if hit is None:
            info = self.ledgers.get(ledger)
            hit = bool(info) and group.lower() in (x.lower() for x in self.group_chain(info["parent"]))
            self._under[key] = hit
        return hit

    def vtype_base(self, name) -> str:
        base, seen = name, set()
        while base in self.vtypes and self.vtypes[base] and self.vtypes[base] != base \
                and base not in seen and self.vtypes[base].lower() != "primary":
            seen.add(base)
            base = self.vtypes[base]
        if base in ("Sales", "Purchase", "Credit Note", "Debit Note", "Journal"):
            return base
        low = name.lower()   # fallback when masters are missing (file mode)
        if "journal" in low or low in ("jv", "jrnl"):
            return "Journal"
        if "credit" in low:
            return "Credit Note"
        if "debit" in low:
            return "Debit Note"
        if "sale" in low or "invoice" in low:
            return "Sales"
        if "purchase" in low:
            return "Purchase"
        return base

    def item_gst(self, item, on_date):
        info = self.items.get(item)
        if not info:
            return "", None, ""
        hsn, rate = _gst_on(info["gst"], on_date)
        return hsn, rate, info["unit"]

    def ledger_gst(self, ledger, on_date):
        """HSN/SAC and rate set on a ledger, else on its group or a parent group (Tally inherits them)."""
        info = self.ledgers.get(ledger) or {}
        hsn, rate = _gst_on(info.get("gst") or [], on_date)
        for g in self.group_chain(info.get("parent", "")):
            if hsn and rate is not None:
                break
            gh, gr = _gst_on(self.group_gst.get(g, []), on_date)
            hsn = hsn or gh
            rate = rate if rate is not None else gr
        return hsn, rate


def _gst_on(entries, on_date):
    hsn, rate = "", None
    for af, h, rt in sorted(entries, key=lambda e: e[0] or parse_date("19000101")):
        if af and on_date and af > on_date:
            continue
        hsn = h or hsn
        rate = rt if rt is not None else rate
    return hsn, rate


def _gst_entries(el):
    """[(applicable_from, hsn, rate)] from a master's GSTDETAILS.LIST / HSNDETAILS.LIST."""
    out = []
    for gd in el.iter("GSTDETAILS.LIST"):
        af = parse_date(_txt(gd, "APPLICABLEFROM"))
        hsn = _txt(gd, "HSNCODE") or _txt(gd, "HSN")
        igst = central = None
        for rd in gd.iter("RATEDETAILS.LIST"):
            head = _txt(rd, "GSTRATEDUTYHEAD").lower()
            if "integrated" in head:
                igst = to_float(_txt(rd, "GSTRATE"))
            elif "central" in head:
                central = to_float(_txt(rd, "GSTRATE"))
        rate = igst if igst is not None else (central * 2 if central is not None else None)
        if hsn or rate is not None:
            out.append((af, hsn, rate))
    for hd in el.iter("HSNDETAILS.LIST"):
        hsn = _txt(hd, "HSNCODE") or _txt(hd, "HSN")
        if hsn:
            out.append((parse_date(_txt(hd, "APPLICABLEFROM")), hsn, None))
    return out


def _rcm_flag(el):
    """True when any reverse-charge setting under this element is Yes, or a GST nature says reverse charge."""
    for e in el.iter():
        tag, text = e.tag.upper(), (e.text or "").strip()
        if "REVERSECHARGE" in tag and _yes(text):
            return True
        if text and _RCM.search(text) and ("NATURE" in tag or "CLASS" in tag or "TAXABILITY" in tag
                                           or "TYPEOFSUPPLY" in tag):
            return True
    return False


# ------------------------------------------------------------------ conversion
_TAX_PATTERNS = [("igst", r"\bIGST\b|INTEGRATED"), ("cgst", r"\bCGST\b|CENTRAL\s*TAX"),
                 ("sgst", r"\bSGST\b|\bUTGST\b|STATE\s*TAX|UT\s*TAX"), ("cess", r"\bCESS\b")]
_RCM = re.compile(r"\bRCM\b|REVERSE\s*CHARGE", re.I)
_PARTY_GROUPS = ("Sundry Debtors", "Sundry Creditors", "Cash-in-Hand", "Bank Accounts")
_BASE_MAP = {"Sales": ("out", "INV"), "Credit Note": ("out", "CN"),
             "Purchase": ("in", "INV"), "Debit Note": ("in", "DN")}
_UQC = {"NOS": "NOS", "NO": "NOS", "NUMBER": "NOS", "PCS": "PCS", "PC": "PCS", "PIECE": "PCS",
        "KG": "KGS", "KGS": "KGS", "KILOGRAM": "KGS", "GM": "GMS", "GMS": "GMS", "GRAM": "GMS",
        "LTR": "LTR", "LITRE": "LTR", "L": "LTR", "ML": "MLT", "MTR": "MTR", "METER": "MTR",
        "BOX": "BOX", "BAG": "BAG", "SET": "SET", "PAC": "PAC", "PKT": "PAC", "DOZ": "DOZ",
        "TON": "TON", "MT": "MTS", "SQM": "SQM", "SQF": "SQF", "SQFT": "SQF", "UNT": "UNT",
        "BTL": "BTL", "CTN": "CTN", "ROL": "ROL", "PRS": "PRS", "PAIR": "PRS"}


def to_uqc(unit: str) -> str:
    u = re.sub(r"[^A-Z]", "", str(unit or "").upper())
    return _UQC.get(u, "OTH" if u else "NA")


def tax_head(name, info):
    dh = (info or {}).get("duty_head", "").lower()
    if dh:
        if "integrated" in dh:
            return "igst"
        if "central" in dh:
            return "cgst"
        if "state" in dh or "ut" in dh:
            return "sgst"
        if "cess" in dh:
            return "cess"
    if info and info.get("tax_type") and info["tax_type"].upper() not in ("GST", ""):
        return None
    up = name.upper()
    if re.search(r"\bTDS\b|\bTCS\b", up):
        return None
    for head, pat in _TAX_PATTERNS:
        if re.search(pat, up):
            return head
    return None


def _ledger_lines(v):
    lines = []
    for e in v.findall("ALLLEDGERENTRIES.LIST") or v.findall("LEDGERENTRIES.LIST"):
        n = _txt(e, "LEDGERNAME")
        if n:
            lines.append((n, to_float(_txt(e, "AMOUNT"))))
    inv = v.findall("ALLINVENTORYENTRIES.LIST") or v.findall("INVENTORYENTRIES.LIST")
    for ie in inv:
        for a in ie.findall("ACCOUNTINGALLOCATIONS.LIST"):
            n = _txt(a, "LEDGERNAME")
            if n:
                lines.append((n, to_float(_txt(a, "AMOUNT"))))
    return lines, inv


def _line_hsn(e):
    for t in e.iter():
        if "HSN" in t.tag.upper() or "SACCODE" in t.tag.upper():
            txt = (t.text or "").strip()
            if txt[:2].isdigit():
                return re.sub(r"\D", "", txt)
    return ""


def _rcm_flag_voucher(v):
    for t in v:              # voucher-level fields only (the lists carry their own tags)
        tag, text = t.tag.upper(), (t.text or "").strip()
        if ("REVERSECHARGE" in tag and _yes(text)) or (text and _RCM.search(text) and
                                                      ("NATURE" in tag or "CLASS" in tag)):
            return True
    return False


def _parse_qty(s):
    m = re.match(r"\s*(-?[\d,]*\.?\d+)\s*([A-Za-z.]*)", s or "")
    if not m:
        return 0.0, ""
    return abs(to_float(m.group(1))), m.group(2)


def _journal_kind(lines, masters: TallyMasters):
    """A Journal voucher counts as a GST document when it has a supplier/customer ledger AND GST ledgers.
    Tally amounts: debit negative, credit positive.
      creditor + GST debited  -> purchase invoice      creditor + GST credited -> debit note (purchase return)
      debtor   + GST credited -> sales invoice         debtor   + GST debited  -> credit note
    Journals without GST (depreciation, provisions, TDS only, set-offs) are ignored."""
    parties = defaultdict(float)
    kinds = {}
    tax = tax_dr = tax_cr = 0.0
    for name, amt in lines:
        info = masters.ledgers.get(name)
        if tax_head(name, info):
            tax += amt
            if amt < 0:
                tax_dr += amt
            else:
                tax_cr += amt
        elif masters.ledger_under(name, "Sundry Creditors"):
            parties[name] += amt
            kinds[name] = "in"
        elif masters.ledger_under(name, "Sundry Debtors"):
            parties[name] += amt
            kinds[name] = "out"
    if not parties:
        rcm_cr = [n for n, a in lines if a > 0 and _RCM.search(n)]
        expense = [n for n, a in lines if a < 0 and not tax_head(n, masters.ledgers.get(n)) and not _RCM.search(n)]
        if tax_dr < -0.01 and (rcm_cr or tax_cr > 0.01) and expense:
            # pick the payable ledger as the 'party' (largest credit that is not tax, RCM or TDS)
            cands = [(a, n) for n, a in lines if a > 0 and not _RCM.search(n)
                     and not tax_head(n, masters.ledgers.get(n))
                     and not masters.ledger_under(n, "Duties & Taxes")
                     and (masters.ledgers.get(n) or {}).get("tax_type", "").upper() not in ("TDS", "TCS")]
            payee = max(cands)[1] if cands else ""
            return "in", "INV", payee, False
        return None
    party = max(parties, key=lambda k: abs(parties[k]))
    direction = kinds[party]
    if abs(tax) < 0.01:
        # input GST debited and RCM liability credited in the same journal: a reverse-charge purchase
        if direction == "in" and tax_dr < -0.01 and tax_cr > 0.01:
            return direction, "INV", party, len(parties) > 1
        return None
    if direction == "in":
        dtype = "INV" if tax < 0 else "DN"
    else:
        dtype = "INV" if tax > 0 else "CN"
    return direction, dtype, party, len(parties) > 1


def _bill_ref(v, party):
    """Invoice number from the party line's bill-wise allocation (journals often keep it there)."""
    for e in v.findall("ALLLEDGERENTRIES.LIST") or v.findall("LEDGERENTRIES.LIST"):
        if _txt(e, "LEDGERNAME") == party:
            for b in e.findall("BILLALLOCATIONS.LIST"):
                name = _txt(b, "NAME")
                if name:
                    return name
    return ""


def voucher_to_doc(v, masters: TallyMasters, company_state: str):
    vtname = _txt(v, "VOUCHERTYPENAME") or v.get("VCHTYPE", "")
    base = masters.vtype_base(vtname)
    lines, inv_entries = _ledger_lines(v)
    journal = base == "Journal"
    many_parties = False
    if journal:
        kind = _journal_kind(lines, masters)
        if not kind:
            return None
        direction, dtype, party, many_parties = kind
    elif base in _BASE_MAP:
        direction, dtype = _BASE_MAP[base]
        party = _txt(v, "PARTYLEDGERNAME") or _txt(v, "PARTYNAME")
    else:
        return None
    vdate = parse_date(_txt(v, "DATE"))

    # reverse charge, any of: GST both debited (input) and credited (RCM payable); an RCM-named ledger;
    # "reverse charge applicable" on the voucher, the party or an expense ledger in Tally
    tax_amts = [amt for name, amt in lines if tax_head(name, masters.ledgers.get(name))]
    rcm = direction == "in" and dtype == "INV" and (
        (any(a < -0.01 for a in tax_amts) and any(a > 0.01 for a in tax_amts))
        or any(_RCM.search(name) for name, _ in lines)
        or _rcm_flag_voucher(v)
        or any((masters.ledgers.get(name) or {}).get("rcm") for name, _ in lines)
        or (masters.ledgers.get(party) or {}).get("rcm", False))

    heads = defaultdict(float)
    other = party_amt = 0.0
    other_lines = defaultdict(float)      # income/expense ledger -> amount (for HSN of accounting invoices)
    # in a journal the value is on the same side as the GST: debit (negative) for purchases and credit notes
    side = -1 if (direction, dtype) in (("in", "INV"), ("out", "CN")) else 1
    for name, amt in lines:
        if name == party:
            party_amt += amt
            continue
        info = masters.ledgers.get(name)
        h = tax_head(name, info)
        if journal and not h and (amt * side <= 0 or _RCM.search(name)
                                  or (info or {}).get("tax_type", "").upper() in ("TDS", "TCS")):
            continue                       # payables, RCM liability, TDS: not part of the value
        if h:
            if rcm and amt > 0:
                continue                   # the RCM payable side; ITC = the debited side
            heads[h] += amt
        elif re.search(r"ROUND", name, re.I):
            continue
        elif masters.ledger_under(name, "Duties & Taxes"):
            continue                       # TDS / TCS etc. – not part of GST taxable value
        elif any(masters.ledger_under(name, g) for g in _PARTY_GROUPS):
            if not party:
                party, party_amt = name, party_amt + amt
            continue
        else:
            other += amt
            other_lines[name] += amt

    d = Doc(source="books", direction=direction, doc_type=dtype, voucher_type=vtname,
            voucher_no=_txt(v, "VOUCHERNUMBER"), party=party, rcm=rcm)
    d.taxable = r2(abs(other))
    d.igst, d.cgst, d.sgst, d.cess = (r2(abs(heads[h])) for h in ("igst", "cgst", "sgst", "cess"))
    d.total = r2(abs(party_amt)) if party_amt else r2(d.taxable + d.tax)

    pinfo = masters.ledgers.get(party, {})
    d.gstin = clean_gstin(_txt(v, "PARTYGSTIN") or pinfo.get("gstin", ""))
    if d.gstin and not is_valid_gstin(d.gstin):
        d.warnings.append(f"Invalid GSTIN {d.gstin}")
    ref = _txt(v, "REFERENCE") or (_bill_ref(v, party) if journal else "")
    if direction == "in":
        d.inv_no = ref or d.voucher_no
        d.inv_date = parse_date(_txt(v, "REFERENCEDATE")) or vdate
        if not ref:
            d.warnings.append("Supplier invoice no. (Reference / bill ref) blank – voucher no. used")
    else:
        d.inv_no, d.inv_date = (ref if journal and ref else d.voucher_no), vdate
    if rcm:
        d.note = (d.note + " Reverse charge").strip()
    if journal:
        d.note = ("Recorded as Journal " + d.note).strip()
        if many_parties:
            d.warnings.append("Journal has more than one party – check it was split correctly")
    d.pos = (state_code(_txt(v, "PLACEOFSUPPLY")) or (d.gstin[:2] if d.gstin else "")
             or state_code(_txt(v, "STATENAME")) or state_code(pinfo.get("state")) or company_state)

    # ---- items & rate split
    item_rows = []
    for ie in inv_entries:
        nm = _txt(ie, "STOCKITEMNAME")
        if not nm:
            continue
        qty, unit = _parse_qty(_txt(ie, "BILLEDQTY") or _txt(ie, "ACTUALQTY"))
        hsn, rate, base_unit = masters.item_gst(nm, vdate)
        item_rows.append([nm, hsn or _txt(ie, "GSTHSNNAME"), to_uqc(unit or base_unit), qty,
                          rate, abs(to_float(_txt(ie, "AMOUNT")))])

    # accounting-mode invoices (no stock items): one line per income/expense ledger, HSN/SAC and rate from
    # the voucher line, the ledger or its group
    if not item_rows and other_lines and d.taxable:
        main = 1 if other >= 0 else -1
        for e in v.findall("ALLLEDGERENTRIES.LIST") or v.findall("LEDGERENTRIES.LIST"):
            nm = _txt(e, "LEDGERNAME")
            if nm in other_lines and other_lines[nm] * main > 0:
                h = _line_hsn(e)
                if h:
                    masters.line_hsn[nm] = h
        for nm, amt in other_lines.items():
            if abs(amt) < 0.005:
                continue
            hsn, rate = masters.ledger_gst(nm, vdate)
            hsn = masters.line_hsn.get(nm) or hsn
            item_rows.append([nm, hsn, "NA" if str(hsn).startswith("99") else "OTH", 0.0, rate, amt * main])
        # discounts etc. (opposite sign) are spread over the other lines instead of becoming negative rows
        pos = [r for r in item_rows if r[5] > 0]
        tot_pos, net = sum(r[5] for r in pos), sum(r[5] for r in item_rows)
        if pos and tot_pos and net > 0 and len(pos) < len(item_rows):
            for r in pos:
                r[5] = r[5] * net / tot_pos
            item_rows = pos

    # reverse charge with no tax on the bill: work out the tax from the rate (shown in remarks)
    if rcm and not (d.igst or d.cgst or d.sgst) and d.taxable:
        rates = [r[4] for r in item_rows if r[4]]
        if rates:
            tax = r2(sum(r[5] * (r[4] or 0) / 100 for r in item_rows))
            inter = bool(d.gstin) and d.gstin[:2] != company_state
            if inter:
                d.igst = tax
            else:
                d.cgst = d.sgst = r2(tax / 2)
            d.note = (d.note + f" (RCM tax worked out at {max(rates):g}%)").strip()
        else:
            d.warnings.append("Reverse charge: set the GST rate on the expense ledger to work out the tax")

    gst_amt = d.igst + d.cgst + d.sgst
    inferred = None
    if d.taxable:
        raw = gst_amt / d.taxable * 100
        inferred, dist = snap_rate(raw)
        if dist > 0.5 and not (item_rows and all(r[4] is not None for r in item_rows)):
            d.warnings.append(f"Effective GST rate {raw:.2f}% – mixed rates? set item GST rates in Tally")
    for r in item_rows:
        if r[4] is None:
            r[4] = inferred if inferred is not None else 0

    item_total = sum(r[5] for r in item_rows)
    if item_rows and item_total:
        scale = d.taxable / item_total if d.taxable else 1
        weights = [r[5] * scale * (r[4] or 0) for r in item_rows]
        wsum = sum(weights)
        for r, w in zip(item_rows, weights):
            share = (w / wsum) if wsum else (r[5] / item_total)
            d.items.append(ItemLine(name=r[0], hsn=r[1], uqc=r[2], qty=r[3], rate=r[4],
                                    taxable=r2(r[5] * scale), igst=r2(d.igst * share),
                                    cgst=r2(d.cgst * share), sgst=r2(d.sgst * share),
                                    cess=r2(d.cess * share)))
        by_rate = defaultdict(lambda: RateLine(0))
        for it in d.items:
            rl = by_rate[it.rate]
            rl.rate = it.rate
            rl.taxable += it.taxable
            rl.igst += it.igst
            rl.cgst += it.cgst
            rl.sgst += it.sgst
            rl.cess += it.cess
        d.rate_lines = [RateLine(rl.rate, r2(rl.taxable), r2(rl.igst), r2(rl.cgst), r2(rl.sgst),
                                 r2(rl.cess)) for rl in by_rate.values()]
    else:
        d.rate_lines = [RateLine(inferred or 0, d.taxable, d.igst, d.cgst, d.sgst, d.cess)]

    supplier_state = company_state if direction == "out" else (d.gstin[:2] if d.gstin else "")
    if supplier_state and d.pos and (d.igst or d.cgst or d.sgst):
        inter = d.pos != supplier_state if direction == "out" else supplier_state != company_state
        if inter and (d.cgst or d.sgst):
            d.warnings.append("Inter-state supply but CGST/SGST charged")
        if not inter and d.igst:
            d.warnings.append("Intra-state supply but IGST charged")
    if abs(d.cgst - d.sgst) > 1 and (d.cgst or d.sgst):
        d.warnings.append(f"CGST {d.cgst:,.2f} and SGST {d.sgst:,.2f} differ – a tax line probably uses the wrong "
                          f"ledger in Tally (e.g. CGST ledger twice)")
    if direction == "out" and d.taxable and not gst_amt:
        d.warnings.append("No GST charged (nil/exempt/export?)")
    return d


def vouchers_to_docs(roots, masters: TallyMasters, company_gstin: str, d_from=None, d_to=None,
                     progress=None, register=None):
    """register (optional list) receives every sales invoice / credit note number, cancelled ones too
    (GSTR-1 Table 13), and reverse-charge tax booked through journals without a party."""
    company_state = clean_gstin(company_gstin)[:2]
    out_docs, in_docs = [], []
    seen = 0
    for root in roots:
        for v in root.iter("VOUCHER"):
            seen += 1
            if progress and seen % 5000 == 0:
                progress(f"  …{seen:,} vouchers read")
            if _yes(_txt(v, "ISOPTIONAL")) or _yes(_txt(v, "ISDELETED")):
                continue
            vd = parse_date(_txt(v, "DATE"))
            if d_from and vd and not (d_from <= vd <= d_to):
                continue
            cancelled = _yes(_txt(v, "ISCANCELLED"))
            if register is not None:
                base = masters.vtype_base(_txt(v, "VOUCHERTYPENAME") or v.get("VCHTYPE", ""))
                if base in ("Sales", "Credit Note") and _txt(v, "VOUCHERNUMBER"):
                    register.append({"kind": "INV" if base == "Sales" else "CN", "vno": _txt(v, "VOUCHERNUMBER"),
                                     "date": vd, "cancelled": cancelled,
                                     "vtype": _txt(v, "VOUCHERTYPENAME")})
                elif base == "Journal" and not cancelled:
                    adj = _rcm_adjustment(v, masters)
                    if adj:
                        register.append({"kind": "RCMADJ", "date": vd, "vno": _txt(v, "VOUCHERNUMBER"), **adj})
            if cancelled:
                continue
            doc = voucher_to_doc(v, masters, company_state)
            if doc is None or (not doc.taxable and not doc.tax):
                continue
            (out_docs if doc.direction == "out" else in_docs).append(doc)
    return out_docs, in_docs


def _rcm_adjustment(v, masters):
    """A journal with GST both debited and credited and no supplier/customer: Tally's 'increase of tax
    liability and input tax credit' entry for reverse charge. Returns the tax booked, or None."""
    lines, _ = _ledger_lines(v)
    if any(masters.ledger_under(n, "Sundry Creditors") or masters.ledger_under(n, "Sundry Debtors")
           for n, _ in lines):
        return None
    dr = defaultdict(float)
    has_cr = False
    for name, amt in lines:
        h = tax_head(name, masters.ledgers.get(name))
        if h and amt < 0:
            dr[h] += -amt
        elif h and amt > 0:
            has_cr = True
    if not dr or not has_cr:
        return None
    return {h: r2(dr.get(h, 0.0)) for h in ("igst", "cgst", "sgst", "cess")}


def _month_chunks(d_from, d_to):
    out, cur = [], d_from
    while cur <= d_to:
        nxt = date(cur.year + (cur.month == 12), 1 if cur.month == 12 else cur.month + 1, 1)
        out.append((cur, min(d_to, nxt - timedelta(days=1))))
        cur = nxt
    return out


def fetch_masters(client: TallyClient, company, cache_dir=None, progress=None):
    say = progress or (lambda m, f=None: None)
    say("Reading masters from Tally (ledgers, groups, voucher types, stock items)…")
    master_raws = client.fetch_masters_raw(company)
    masters = TallyMasters()
    for raw in master_raws:
        masters.load(parse_xml(raw))
    say(f"  {len(masters.ledgers):,} ledgers, {len(masters.items):,} stock items")
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
        for i, raw in enumerate(master_raws):
            with open(os.path.join(cache_dir, f"masters_{i}.xml"), "wb") as f:
                f.write(raw)
    return masters


def fetch_months(client: TallyClient, company, company_gstin, months, masters=None, cache_dir=None,
                 progress=None, registers=None):
    """Fetch the given months [(y, m), ...] one at a time. Returns (masters, {(y, m): (out_docs, in_docs)}).
    progress(message, fraction_done_or_None)."""
    say = progress or (lambda m, f=None: None)
    steps = len(months) + (0 if masters else 1)
    done = 0
    if masters is None:
        say("Connecting to Tally…", 0.02)
        masters = fetch_masters(client, company, cache_dir, progress)
        done += 1
    result = {}
    for (y, m) in months:
        a = date(y, m, 1)
        b = date(y + (m == 12), 1 if m == 12 else m + 1, 1) - timedelta(days=1)
        say(f"Reading vouchers {a:%b-%Y} from Tally…", done / steps)
        raw = client.fetch_vouchers_raw(company, a, b)
        raw_path = ""
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
            raw_path = os.path.join(cache_dir, f"vouchers_{a:%Y%m}.xml")
            with open(raw_path, "wb") as f:
                f.write(raw)
        say(f"Processing {a:%b-%Y}…", (done + 0.5) / steps)
        try:
            root = parse_xml(raw)
        except TallyError as e:
            raise TallyError(f"{e}\n\nTally's raw reply for {a:%b-%Y} is saved at:\n{raw_path or '(not saved)'}\n"
                             f"Send that file to support so the reader can be fixed.")
        reg = []
        o, i = vouchers_to_docs([root], masters, company_gstin, a, b, progress, reg)
        if registers is not None:
            registers[(y, m)] = reg
        say(f"  {a:%b-%Y}: {len(o):,} sales docs, {len(i):,} purchase docs")
        result[(y, m)] = (o, i)
        done += 1
    say("Tally data loaded.", 1.0)
    return masters, result


def fetch_from_tally(client: TallyClient, company, company_gstin, d_from, d_to, cache_dir=None, progress=None):
    """Convenience wrapper: whole period, returns (out_docs, in_docs)."""
    months = [(a.year, a.month) for a, _ in _month_chunks(d_from, d_to)]
    _, res = fetch_months(client, company, company_gstin, months, None, cache_dir, progress)
    out_docs, in_docs = [], []
    for ym in months:
        out_docs += res[ym][0]
        in_docs += res[ym][1]
    return out_docs, in_docs


def load_from_files(paths, company_gstin, d_from=None, d_to=None, progress=None, register=None):
    """Load Tally XML exports (Day Book / masters, or files cached by fetch_from_tally)."""
    say = progress or (lambda m, f=None: None)
    roots = []
    with_vouchers = []
    for n, p in enumerate(paths):
        say(f"Reading {os.path.basename(p)} ({os.path.getsize(p) / 1e6:,.1f} MB)…", n / (len(paths) + 1))
        with open(p, "rb") as f:
            root = parse_xml(f.read())
        roots.append(root)
        if root.find(".//VOUCHER") is not None:
            with_vouchers.append(root)
    masters = TallyMasters()
    for root in roots:
        masters.load(root)
    say("Converting vouchers…", len(paths) / (len(paths) + 1))
    return vouchers_to_docs(with_vouchers, masters, company_gstin, d_from, d_to, progress, register)


def diagnose(client: TallyClient, company, company_gstin, day, progress=None):
    """Step-by-step connection test. Returns [(ok: bool|None, message)] (None = information)."""
    say = progress or (lambda m, f=None: None)
    out = []
    say("Checking Tally connection…", 0.1)
    try:
        companies = client.list_companies()
    except TallyError as e:
        out.append((False, f"Cannot reach Tally at {client.url}. {e}"))
        out.append((None, "Fix: open TallyPrime → F1 › Settings › Connectivity › Client/Server configuration → "
                          "'TallyPrime acts as' = Both, Enable ODBC = Yes, Port = %d. Restart Tally." % client.port))
        return out
    out.append((True, f"Tally is answering on {client.url}."))
    out.append((bool(companies), "Companies open in Tally: " + (", ".join(companies) or "none – open the company")))
    if not company:
        out.append((False, "No Tally company is set for this client – set it in Manage clients."))
        return out
    exact = company in companies
    near = [c for c in companies if c.strip().lower() == company.strip().lower()]
    if exact:
        out.append((True, f"Company '{company}' is open."))
    elif near:
        out.append((False, f"Company name differs only in spelling/case: Tally has '{near[0]}'. Update it in "
                           f"Manage clients."))
        return out
    else:
        out.append((False, f"Company '{company}' is not open in Tally. Open it, or correct the name in "
                           f"Manage clients."))
        return out
    say("Reading masters…", 0.4)
    try:
        masters = fetch_masters(client, company)
        out.append((True, f"Masters read: {len(masters.ledgers):,} ledgers, {len(masters.groups):,} groups, "
                          f"{len(masters.items):,} stock items."))
    except TallyError as e:
        out.append((False, f"Reading masters failed: {e}"))
        return out
    say(f"Reading vouchers of {day:%d-%b-%Y}…", 0.7)
    try:
        raw = client.fetch_vouchers_raw(company, day, day)
        root = parse_xml(raw)
        n = sum(1 for _ in root.iter("VOUCHER"))
        o, i = vouchers_to_docs([root], masters, company_gstin, day, day)
        out.append((True, f"Vouchers read for {day:%d-%b-%Y}: {n} sales/purchase/note vouchers "
                          f"({len(o)} sales docs, {len(i)} purchase docs)."))
    except TallyError as e:
        out.append((False, f"Reading vouchers failed: {e}"))
        return out
    g = clean_gstin(company_gstin)
    out.append((None, f"Everything needed for fetching works. Client GSTIN in the app: {g or '(none)'}."))
    say("Connection test finished", 1.0)
    return out
