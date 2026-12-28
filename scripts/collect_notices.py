#!/usr/bin/env python3
"""Collect District notices affecting ANC 1A into one consistent format.

Reads public District data, assigns every record to a Single-Member District by
its location, and writes:

    data/notices.json        everything the page shows
    data/smds.json           SMD boundaries for the map
    feeds/<area>.xml, .ics   RSS and calendar feeds (all, 1A01 ... 1A10)

Each source runs on its own. If one fails, its records from the previous run are
kept and the page says the source is out of date, so an outage is never mistaken
for "no notices".

Requires python-dateutil and the `pdftotext` program (poppler-utils).
"""
import concurrent.futures
import datetime as dt
import email.utils
import hashlib
import html
import json
import math
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

from dateutil import rrule

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT
ET = ZoneInfo("America/New_York")
UTC = dt.timezone.utc
TODAY = dt.datetime.now(ET).date()
SITE = "https://athomas-davis.github.io/anc1a-notice-center/"

GIS = "https://maps2.dcgis.dc.gov/dcgis/rest/services/"
AGOL = "https://services.arcgis.com/neT9SoYxizqTHZPH/arcgis/rest/services/"
SMD_LAYER = GIS + "DCGIS_DATA/Administrative_Other_Boundaries_WebMercator/MapServer/55"
ABCA = "https://abca.dc.gov"
DCOZ = "https://app.dcoz.dc.gov"
ANC_CALENDAR = "https://calendar.google.com/calendar/ical/anc1aconnect%40gmail.com/public/basic.ics"

WINDOW = 90        # days of permits and licenses to keep
LONG_WINDOW = 365  # days for rarer records (liquor cancellations, new dispensaries)
EDGE_METERS = 20   # a street centerline this close to a district counts as in it

# Contact details are published on each agency's own site or notices.
CONTACT = {
    "DOB": {"name": "Department of Buildings", "url": "https://dob.dc.gov"},
    "DLCP": {"name": "Department of Licensing and Consumer Protection", "phone": "202-671-4500", "url": "https://dlcp.dc.gov"},
    "DDOT-PS": {"name": "DDOT public space permitting", "phone": "202-442-4670", "url": "https://ddot.dc.gov/service/public-space-management"},
    "DDOT": {"name": "District Department of Transportation", "url": "https://ddot.dc.gov"},
    "DCOZ": {"name": "Office of Zoning", "phone": "202-727-6311", "url": "https://dcoz.dc.gov"},
    "ABCA": {"name": "ABCA (petitions and letters)", "email": "abca.legal@dc.gov", "phone": "202-442-4423", "url": "https://abca.dc.gov"},
    "ANC 1A": {"name": "ANC 1A", "email": "1A@anc.dc.gov", "url": "https://anc1a.org"},
    "DMPED": {"name": "Deputy Mayor for Planning and Economic Development", "url": "https://dmped.dc.gov"},
}


# ---------- fetching ----------

def fetch(url, tries=3):
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; neighborhood-notice-center)"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            permanent = isinstance(e, urllib.error.HTTPError) and e.code < 500 and e.code != 429
            if permanent or attempt == tries - 1:
                raise
            time.sleep(2 ** (attempt + 1))


def fetch_json(url):
    return json.loads(fetch(url))


def query(layer, where="1=1", fields="*", area=None):
    """Every matching feature of an ArcGIS layer, following pagination."""
    params = {"f": "json", "where": where, "outFields": fields, "outSR": 4326, "returnGeometry": "true"}
    if area:
        params.update(geometry=",".join(f"{v:.6f}" for v in area), geometryType="esriGeometryEnvelope",
                      inSR=4326, spatialRel="esriSpatialRelIntersects")
    out = []
    while True:
        data = fetch_json(layer + "/query?" + urllib.parse.urlencode({**params, "resultOffset": len(out)}))
        if "error" in data:   # ArcGIS reports errors with HTTP 200
            raise RuntimeError(f"{layer}: {data['error'].get('message')}")
        feats = data.get("features", [])
        out += feats
        if not feats or not data.get("exceededTransferLimit"):
            return out


# ---------- geography ----------

class Districts:
    """Point-in-polygon lookup for the ten SMDs."""

    def __init__(self, features):
        self.rings = {}
        for f in features:
            name = re.search(r"1A\d\d", f["attributes"]["SMD_ID"]).group()
            self.rings[name] = f["geometry"]["rings"]
        pts = [p for rings in self.rings.values() for r in rings for p in r]
        lons, lats = [p[0] for p in pts], [p[1] for p in pts]
        pad = 0.0003
        self.bbox = (min(lons) - pad, min(lats) - pad, max(lons) + pad, max(lats) + pad)

    @staticmethod
    def inside(lon, lat, rings):
        hit = False
        for ring in rings:
            for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
                if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
                    hit = not hit
        return hit

    @staticmethod
    def distance(lon, lat, rings):
        """Meters from a point to the nearest edge."""
        kx, ky = 111320 * math.cos(math.radians(lat)), 110950
        best = math.inf
        for ring in rings:
            for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
                ax, ay = (x1 - lon) * kx, (y1 - lat) * ky
                dx, dy = (x2 - x1) * kx, (y2 - y1) * ky
                length = dx * dx + dy * dy
                t = max(0, min(1, -(ax * dx + ay * dy) / length)) if length else 0
                best = min(best, math.hypot(ax + t * dx, ay + t * dy))
        return best

    def at(self, lon, lat):
        """The district holding a point, or the nearest one within EDGE_METERS."""
        for name, rings in self.rings.items():
            if self.inside(lon, lat, rings):
                return [name]
        near = sorted((self.distance(lon, lat, r), n) for n, r in self.rings.items())
        return [near[0][1]] if near[0][0] <= EDGE_METERS else []

    def touching(self, paths):
        """Every district a line runs through or along."""
        found = set()
        for path in paths:
            points = [path[0]]
            for (x1, y1), (x2, y2) in zip(path, path[1:]):
                n = max(1, int(math.hypot((x2 - x1) * 86600, (y2 - y1) * 110950) / 15))
                points += [(x1 + (x2 - x1) * i / n, y1 + (y2 - y1) * i / n) for i in range(1, n + 1)]
            for lon, lat in points:
                if not (self.bbox[0] <= lon <= self.bbox[2] and self.bbox[1] <= lat <= self.bbox[3]):
                    continue
                for name, rings in self.rings.items():
                    if name not in found and (self.inside(lon, lat, rings) or self.distance(lon, lat, rings) <= EDGE_METERS):
                        found.add(name)
        return sorted(found)

    def locate(self, geometry):
        """(districts, [lat, lng] or None) for any ArcGIS geometry."""
        if not geometry:
            return [], None
        if "x" in geometry:
            if not isinstance(geometry["x"], (int, float)):
                return [], None
            return self.at(geometry["x"], geometry["y"]), [round(geometry["y"], 6), round(geometry["x"], 6)]
        paths = geometry.get("paths") or geometry.get("rings") or []
        smds = self.touching([p for p in paths if p])
        if not smds:
            return [], None
        pts = [p for path in paths for p in path]
        inside = [p for p in pts if self.at(p[0], p[1])] or pts
        mid = inside[len(inside) // 2]
        return smds, [round(mid[1], 6), round(mid[0], 6)]


# ---------- small helpers ----------

def day(ms):
    """ArcGIS epoch milliseconds -> Eastern calendar date (ISO)."""
    return dt.datetime.fromtimestamp(ms / 1000, ET).date().isoformat() if ms else None


def tops_day(ms):
    """DDOT's TOPS copy is shifted by the UTC offset twice; undo one of them."""
    if not ms:
        return None
    wall = dt.datetime.fromtimestamp(ms / 1000, ET).replace(tzinfo=UTC)
    return wall.astimezone(ET).date().isoformat()


def long_date(text):
    text = (text or "").strip().strip("*").strip()
    for fmt in ("%B %d, %Y", "%m/%d/%Y"):
        try:
            return dt.datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def ago(days):
    return TODAY - dt.timedelta(days=days)


def since(field, days):
    return f"{field} >= DATE '{ago(days)}'"


SMALL = {"of", "and", "the", "for", "to", "in", "on", "at", "or", "with", "a"}
KEEP = {"NW", "NE", "SW", "SE", "DC", "LLC", "LP", "LLP", "HVAC", "II", "III", "IV", "ADA", "PEPCO", "WMATA", "DDOT", "TV", "PV", "EV"}


def title(text):
    """Readable capitalization for the ALL-CAPS text many systems store."""
    text = re.sub(r"\s+", " ", re.sub(r",(?=[A-Za-z])", ", ", str(text or ""))).strip()
    if not text or text != text.upper():
        return text
    words = []
    for i, w in enumerate(text.split(" ")):
        bare = w.strip(".,()")
        if bare in KEEP:
            words.append(w)
        elif i and w.lower() in SMALL:
            words.append(w.lower())
        else:
            words.append(re.sub(r"[A-Z]+('[A-Z]+)?", lambda m: m.group().capitalize(), w) if not re.match(r"\d", w) else w.lower())
    return " ".join(words)


def address(text):
    text = re.sub(r",?\s*WASHINGTON\b.*$", "", str(text or ""), flags=re.I)
    return title(text.strip(" ,"))


def clip(text, n=600):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= n else text[: n - 1].rsplit(" ", 1)[0] + "…"


def link(url):
    """Only ever pass on web links from source data."""
    url = (url or "").strip()
    return url if re.match(r"https?://", url) else None


def notice(source, ref, **kw):
    """One record in the shared format. Empty fields are dropped."""
    item = {"id": f"{source}:{ref}", "source": source, "ref": str(ref), **kw}
    return {k: v for k, v in item.items() if v not in (None, "", [], False)}


def merge(items):
    """Permits covering several places appear once per place; join them."""
    out = {}
    for it in items:
        prev = out.get(it["id"])
        if prev is None:
            out[it["id"]] = it
        else:
            prev["smds"] = sorted(set(prev.get("smds", [])) | set(it.get("smds", [])))
            if it.get("address") and it["address"] not in prev.get("address", ""):
                prev["places"] = prev.get("places", 1) + 1
    return list(out.values())


# ---------- sources ----------
# Each returns a list of notices. `stage` is one of:
#   proposed  a decision has not been made yet
#   decided   issued, approved, denied or listed
#   event     a meeting or hearing

def building_permits(d):
    out = []
    for f in query(GIS + "FEEDS/DCRA/MapServer/4", area=d.bbox) + [
        x for layer in (18, 19) for x in query(GIS + f"FEEDS/DCRA/MapServer/{layer}", since("ISSUE_DATE", WINDOW), area=d.bbox)]:
        a = f["attributes"]
        smds, at = d.locate(f.get("geometry"))
        if not smds:
            continue
        kind = title(a["PERMIT_SUBTYPE_NAME"]) or title(a["PERMIT_TYPE_NAME"])
        out.append(notice("dob-permits", a["PERMIT_ID"], agency="DOB", category="permits", stage="decided",
                          title=f"Building permit: {kind}", summary=clip(a["DESC_OF_WORK"]),
                          status=title(a["APPLICATION_STATUS_NAME"]), address=address(a["FULL_ADDRESS"]),
                          smds=smds, at=at, posted=day(a["ISSUE_DATE"]), contact="DOB",
                          url="https://scout.dob.dc.gov/"))
    return merge(out)


def occupancy_certificates(d):
    out = []
    base = GIS + "DCGIS_DATA/Business_Licensing_and_Grants_WebMercator/MapServer/"
    for f in query(base + "46", since("ISSUE_DATE", WINDOW), area=d.bbox):
        a = f["attributes"]
        smds, at = d.locate(f.get("geometry"))
        if smds:
            out.append(notice("dob-occupancy", a["PERMIT_NUMBER"], agency="DOB", category="permits", stage="decided",
                              title="Certificate of occupancy" + (f": {title(a['TRADING_AS'])}" if a["TRADING_AS"] not in (None, "", "N/A") else ""),
                              summary=clip(a["DESCRIPTION_OF_OCCUPANCY"]), status="Issued", address=address(a["ADDRESS"]),
                              smds=smds, at=at, posted=day(a["ISSUE_DATE"]), contact="DOB", url="https://dob.dc.gov"))
    for f in query(base + "45", since("ISSUE_DATE", WINDOW), area=d.bbox):
        a = f["attributes"]
        smds, at = d.locate(f.get("geometry"))
        if smds:
            out.append(notice("dob-occupancy", a["HOP_PERMIT_NUMBER"], agency="DOB", category="permits", stage="decided",
                              title="Home occupation permit", summary=clip(a["DESCRIPTION"]), status="Issued",
                              address=address(a["ADDRESS"]), smds=smds, at=at, posted=day(a["ISSUE_DATE"]),
                              contact="DOB", url="https://dob.dc.gov"))
    return merge(out)


def business_licenses(d):
    out = []
    for f in query(GIS + "FEEDS/DCRA/MapServer/13", since("LICENSESTATUSDATE", WINDOW), area=d.bbox):
        a = f["attributes"]
        smds, at = d.locate(f.get("geometry"))
        if not smds:
            continue
        # People's names are left out; only business names are shown.
        activity = title(a["BUSINESSACTIVITY"])
        # Small landlords often register under their own name, so rentals show none.
        name = "" if "Rental" in activity else title(a["ENTITYTRADENAME"] or a["ENTITYNAME"])
        start, first = day(a["LICENSESTARTDATE"]), day(a["INITIALISSUEDATE"])
        new = first and first >= ago(WINDOW).isoformat()
        out.append(notice("dlcp-licenses", f"{a['CUSTOMERNUMBER']}-{activity}", agency="DLCP", category="licenses", stage="decided",
                          title=f"{'New business license' if new else 'Business license update'}: {activity}", summary=name,
                          status=title(a["LICENSESTATUS"]), address=address(a["PREMISEADDRESS"]), smds=smds, at=at,
                          posted=day(a["LICENSESTATUSDATE"]), effective=start, expires=day(a["LICENSEENDDATE"]),
                          routine="Rental" in activity and not new, contact="DLCP",
                          url="https://dlcp.dc.gov"))
    for it in out:
        it["ref"] = it["ref"].split("-")[0]
    return merge(out)


ROUTINE_OCCUPANCY = re.compile(r"moving|steel plate|ENP For|funeral|reserved parking|debris container|storage container", re.I)
PENDING = re.compile(r"assign|^pending|resubmit|reopened|review|submitted", re.I)


def public_space(d):
    out = []
    base = GIS + "DDOT/TOPS/MapServer/"
    # Everything applied for recently, plus older permits still in force.
    live = f"({since('ApplicationDate', WINDOW)} OR (IssueDate >= DATE '{ago(WINDOW)}'))"
    layers = [
        (0, "Public space construction", lambda a: a["TypeDetailNames"], lambda a: a["WorkDetail"], False),
        (1, None, lambda a: a["EventTypeDescription"] or a["OtherEventType"], lambda a: None, True),
        (3, "Annual public space rental", lambda a: a["EventTypeDescription"], lambda a: None, False),
        (4, "Tree removal", lambda a: None, lambda a: None, False),
    ]
    for layer, label, kind, detail, minor in layers:
        for f in query(base + str(layer), live, area=d.bbox):
            a = f["attributes"]
            smds, at = d.locate(f.get("geometry"))
            if not smds:
                continue
            what = title(kind(a))
            name = f"{label}: {what}" if label and what else label or f"Public space use: {what or 'not specified'}"
            notes = [clip(detail(a), 500)]
            if a.get("IsRoadClosed") == "Y":
                notes.append("Road closed.")
            if layer == 4:
                n = a["TotalTreeCount"] or 0
                notes.append(f"{n} tree{'' if n == 1 else 's'} covered by this permit.")
            status = a.get("StatusDescription") or title(a.get("Status"))
            applicant = a.get("ApplicantCompany")
            out.append(notice("ddot-permits", a["TrackingNumber"], agency="DDOT", category="transport",
                              stage="proposed" if PENDING.search(status or "") else "decided",
                              title=clip(name, 140), summary=" ".join(n for n in notes if n),
                              status=status, address=address(a.get("WorkLocationFullAddress") or a.get("TreeLocation")),
                              applicant=applicant if applicant not in ("N/A", None) else None,
                              smds=smds, at=at, posted=tops_day(a["ApplicationDate"]), decided=tops_day(a["IssueDate"]),
                              effective=tops_day(a["EffectiveDate"]), expires=tops_day(a["ExpirationDate"]),
                              routine=bool(minor and ROUTINE_OCCUPANCY.search(what or "")), contact="DDOT-PS",
                              url="https://tops.ddot.dc.gov/DDOTPERMITSYSTEM/DDOTPERMITONLINE/Landing.aspx"))
    return merge(out)


def emergency_work(d):
    out = []
    for f in query(GIS + "DDOT/TOPS/MapServer/2", since("ApplicationDate", WINDOW), area=d.bbox):
        a = f["attributes"]
        smds, at = d.locate(f.get("geometry"))
        if smds:
            kind = title(a["EmergencyTypeCode"])
            out.append(notice("ddot-emergency", a["RequestNumber"], agency="DDOT", category="service", stage="decided",
                              title=f"Emergency utility work: {kind or 'type not given'}", summary=clip(a["ProblemDetails"]),
                              status=a["StatusDescription"], address=address(a["LocationFullDescription"]), smds=smds, at=at,
                              posted=tops_day(a["ApplicationDate"]), effective=tops_day(a["EffectiveDate"]),
                              expires=tops_day(a["ExpirationDate"]), contact="DDOT-PS",
                              url="https://ddot.dc.gov/service/public-space-management"))
    return merge(out)


NOI_LAYERS = ("3f2a5c4cd6dd40f1a33d8473401825d2", "b0101fe6fa5d4be39fc2ff796c1c7d3b", "283281e5da8c4e688702f2168354358c")


def block(text):
    """'1557 Fort Dupont St' -> '1500 block of Fort Dupont St'."""
    return re.sub(r"\b(\d+)(\d\d)\b(?!\s*block)(?!(?:st|nd|rd|th)\b)", r"\g<1>00 block of", text or "", count=1, flags=re.I)


def notices_of_intent(d):
    out = []
    for key in NOI_LAYERS:
        for f in query(AGOL + f"survey123_{key}_results/FeatureServer/0", area=d.bbox):
            a = f["attributes"]
            closing, issued = day(a["closing_date"]), day(a["date_issued"])
            if (closing or issued or "") < ago(180).isoformat():
                continue
            smds, at = d.locate(f.get("geometry"))
            if not smds:
                continue
            what, where = clip(a["project_description"], 400), clip(a["project_location"], 200)
            url = link(a["add_the_link_to_your_noi"])
            if re.search(r"disab|handicap", what, re.I):
                # Do not pair a home address with a resident's disability.
                what, where = "Reserved residential accessible parking space", block(where)
                at = [round(at[0], 3), round(at[1], 3)]
                url = "https://ddot.dc.gov/service/notice-intent"
            out.append(notice("ddot-noi", a["noi_number"], agency="DDOT", category="transport",
                              stage="proposed" if closing and closing >= TODAY.isoformat() else "decided",
                              title=f"Notice of Intent: {clip(what, 110)}", summary=what if len(what) > 110 else None,
                              status="Open for comment" if closing and closing >= TODAY.isoformat() else "Comment period closed",
                              address=where, smds=smds, at=at, posted=issued, deadline=closing, deadlineLabel="Comments due",
                              contact="DDOT", contactEmail=(a["email_for_point_of_contact"] or "").strip(),
                              url=url or "https://ddot.dc.gov/service/notice-intent"))
    return merge(out)


def zoning_calendar():
    """Upcoming zoning hearings: {case number: [hearing, ...]}."""
    hearings = {}
    for ahead in range(6):
        month = TODAY.month - 1 + ahead
        y, m = TODAY.year + month // 12, month % 12 + 1
        for ev in fetch_json(f"{DCOZ}/DCOZPortal/api/zoning/calendar?year={y}&month={m}")["events"]:
            if ev["date"] < TODAY.isoformat():
                continue
            for item in ev["items"]:
                if re.search(r"postponed|withdrawn|removed", item["result"] or "", re.I):
                    continue
                hearings.setdefault(item["caseNo"].strip().upper(), []).append(
                    {"date": ev["date"], "time": ev["time"], "label": ev["description"], "url": link(ev["liveUrl"])})
    return hearings


def zoning_cases(d):
    hearings = zoning_calendar()
    cases = {}
    layer = GIS + "DCGIS_DATA/Planning_Landuse_and_Zoning_WebMercator/MapServer/34"
    for f in query(layer, since("DATEFILED", 3 * 365), area=d.bbox):
        a = f["attributes"]
        smds, at = d.locate(f.get("geometry"))
        if not smds:
            continue
        case = str(a["CASE_ID"]).strip()
        pending = (a["ACTION_TAKEN"] or "Pending").strip() == "Pending"
        upcoming = sorted(hearings.get(case.upper(), []), key=lambda h: h["date"])
        # DCOZ leaves some long-finished cases marked "Pending".
        if not upcoming and (day(a["DATEFILED"]) or "") < ago(LONG_WINDOW).isoformat():
            continue
        relief = a["CASE_TYPE_RELIEF"] or a["CASE_TYPE"]
        cases.setdefault(case, []).append(notice(
            "dcoz-cases", case, agency="DCOZ", category="zoning", stage="proposed" if pending else "decided",
            title=f"{a['CASE_TYPE']} case {case}: {relief}", summary=clip(a["DESCRIPTION"], 900),
            status=a["ACTION_TAKEN"] or "Pending", applicant=a["CASE_NAME"], address=address(a["PREMISE_ADDRESS"]),
            smds=smds, at=at, posted=day(a["DATEFILED"]), events=upcoming, contact="DCOZ",
            url=f"{DCOZ}/Home/ViewCase?case_id={urllib.parse.quote(case)}"))
    return merge([c for group in cases.values() for c in group])


def pdf_text(data):
    r = subprocess.run(["pdftotext", "-layout", "-", "-"], input=data, capture_output=True, check=True, timeout=60)
    return r.stdout.decode("utf-8", "replace")


def field(block_text, *labels):
    for label in labels:
        m = re.search(rf"^[ \t]*\**{label}[ \t]*:[ \t]*(.+?)[ \t]*$", block_text, re.M | re.I)
        if m:
            return re.split(r"\s{3,}", m.group(1).strip("* \t"))[0]
    return ""


def parse_protests(text):
    """Notices of public hearing: new licenses, transfers, substantial changes."""
    out = []
    for part in re.split(r"(?=NOTICE\s+OF\s+PUBLIC\s+HEARING)", text)[1:]:
        smd = re.search(r"SMD\s*(\d[A-H]\d\d)", part)
        ref = field(part, r"License No\.?", r"License Number")
        if not smd or not ref:
            continue
        ask = re.search(r"NATURE OF (?:THE )?(?:OPERATION|SUBSTANTIAL CHANGE|BUSINESS)[^\n]*\n(.+?)(?:\n\s*\n|\n[^\na-z]{12,}\n|\Z)", part, re.S)
        requested = re.search(r"(?:requested|applied for)\s+(?:an?\s+)?(.{4,60}?)\s+(?:to|under|for)\s", re.sub(r"\s+", " ", part))
        # What follows "**" in these notices marks corrected values.
        out.append(dict(smd=smd.group(1), ref=ref, name=field(part, "Trade Name"), kind=field(part, "License Class", "License Class/Type"),
                        address=field(part, "Address"), posted=long_date(field(part, "Placard Posting Date")),
                        deadline=long_date(field(part, r"(?:Protest )?Petition Deadline")),
                        hearing=long_date(field(part, r"(?:Roll Call )?Hearing Date")),
                        request=requested.group(1) if requested else "license application",
                        detail=clip(ask.group(1)) if ask else "", rescinded="RESCIND" in part.upper()))
    return out


def parse_renewals(text):
    out = []
    posted = re.search(r"\bON\s+(\d{1,2}/\d{1,2}/\d{4})", text)
    for part in re.split(r"(?=License Number:)", text)[1:]:
        smd = re.search(r"SMD:\s*(\d[A-H]\d\d)", part)
        ref = re.match(r"License Number:\s*(\S+)", part)
        if not smd or not ref:
            continue
        place = re.search(r"at the premises:\s*\n\s*(.+)", part)
        due = re.search(r"OR\s+BEFORE:\s*(\d{1,2}/\d{1,2}/\d{4})", part)
        hearing = re.search(r"HEARING WILL BE\s+HELD ON:\s*(\d{1,2}/\d{1,2}/\d{4})", part)
        kind = re.search(r"License Class/Type:\s*(.+)", part)
        out.append(dict(smd=smd.group(1), ref=ref.group(1), name=field(part, "Trade Name"), kind=kind.group(1).strip() if kind else "",
                        address=place.group(1).strip() if place else "", posted=long_date(posted.group(1)) if posted else None,
                        deadline=long_date(due.group(1)) if due else None, hearing=long_date(hearing.group(1)) if hearing else None,
                        request="Renewal", detail="", rescinded=False))
    return out


def plain_address(text):
    text = re.split(r",\s*WASH", text, flags=re.I)[0].upper().replace(".", "").replace("’", "'")
    text = re.sub(r",?\s*(?:UNIT|SUITE|STE|FLOOR|#)\s*[\w-]*", "", text)
    text = re.sub(r"\bAVE\b", "AVENUE", re.sub(r"\bRD\b", "ROAD", re.sub(r"\bPL\b", "PLACE", text)))
    text = re.sub(r"\bST (?=[NS][EW]\b)", "STREET ", text.replace(",", " "))
    return re.sub(r"\s+", " ", text).strip()


def geocode(text):
    where = plain_address(text).replace("'", "''")
    if not re.match(r"\d+ .+ [NS][EW]$", where):
        return None
    hits = query(GIS + "DCGIS_DATA/Location_WebMercator/MapServer/0", f"ADDRESS = '{where}'", "ADDRESS")
    return hits[0].get("geometry") if hits else None


def liquor_notices(d):
    query_string = urllib.parse.urlencode({"after": ago(120).strftime("%m/%d/%Y"), "before": (TODAY + dt.timedelta(1)).strftime("%m/%d/%Y"),
                                           "keys": "Notice", "sort_by": "date", "sort_order": "DESC", "type": "All"})
    pages, seen = [], set()
    for n in range(12):
        listing = fetch(f"{ABCA}/publications-list?{query_string}&page={n}").decode("utf-8", "replace")
        found = [p for p in re.findall(r'href="(/publication/[^"#?]*(?:protest|renewal)[^"#?]*)"', listing) if p not in seen]
        if not found:
            break
        seen.update(found)
        pages += list(dict.fromkeys(found))
    if not pages:
        raise RuntimeError("ABCA publication list had no notices; the page layout may have changed")

    records, parsed = [], 0

    def read(page):
        doc = fetch(ABCA + page).decode("utf-8", "replace")
        got = []
        for href in dict.fromkeys(re.findall(r'href="([^"]+\.pdf)[^"]*"', doc)):
            if "Notice" not in href:
                continue
            text = pdf_text(fetch(urllib.parse.urljoin(ABCA, html.unescape(href))))
            got += [(page, r) for r in parse_protests(text) + parse_renewals(text)]
        return got

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for got in pool.map(read, pages):
            parsed += len(got)
            records += [x for x in got if x[1]["smd"].startswith("1A")]
    if not parsed:
        raise RuntimeError("no ABCA notice could be read; the PDF layout may have changed")

    out = {}
    for page, r in records:   # newest first, so corrections replace originals
        key = f"{r['ref']}-{re.sub(r'[^a-z]+', '-', r['request'].lower())[:12].strip('-')}"
        if key in out:
            continue
        geometry = geocode(r["address"])
        smds, at = d.locate(geometry)
        renewal = r["request"] == "Renewal"
        still_open = bool(r["deadline"] and r["deadline"] >= TODAY.isoformat()) and not r["rescinded"]
        item = notice(
            "abca-notices", key, agency="ABCA", category="licenses",
            stage="proposed" if (r["hearing"] or "") >= TODAY.isoformat() and not r["rescinded"] else "decided",
            title=("Liquor license renewal" if renewal else "Liquor license hearing notice") + f": {title(r['name'])}",
            summary=" ".join(x for x in (r["kind"].replace("’", "'") + "." if r["kind"] else "", r["detail"]) if x),
            status="Rescinded" if r["rescinded"] else "Open for protest" if still_open else "Protest period closed",
            address=address(plain_address(r["address"])), smds=smds or [r["smd"]], at=at, posted=r["posted"],
            deadline=r["deadline"], deadlineLabel="Protest petitions due",
            events=[{"date": r["hearing"], "time": "10:00 AM", "label": "Roll call hearing" if not renewal else "ABC Board hearing",
                     "where": "899 North Capitol Street NE, Suite 4200-B"}] if r["hearing"] else [],
            contact="ABCA", url=ABCA + page)
        item["ref"] = r["ref"]
        out[key] = item
    return list(out.values())


def liquor_and_cannabis_changes(d):
    out = []
    for f in query(GIS + "DCGIS_DATA/Business_Licensing_and_Grants_WebMercator/MapServer/42", since("CANCELLATION_DATE", LONG_WINDOW), area=d.bbox):
        a = f["attributes"]
        smds, at = d.locate(f.get("geometry"))
        if smds:
            out.append(notice("abca-changes", a["LICENSE"], agency="ABCA", category="licenses", stage="decided",
                              title=f"Liquor license cancelled: {title(a['TRADE_NAME'])}", summary=f"Class {a['CLASS']} {a['TYPE'] or ''}".strip(),
                              status="Cancelled", address=address(a["ADDRESS"]), smds=smds, at=at,
                              posted=day(a["CANCELLATION_DATE"]), contact="ABCA", url=ABCA))
    for f in query(GIS + "DCGIS_DATA/Health_WebMercator/MapServer/31", since("ISSUE_DATE", LONG_WINDOW), area=d.bbox):
        a = f["attributes"]
        smds, at = d.locate(f.get("geometry"))
        if smds:
            out.append(notice("abca-changes", a["ABCA_NUMBER"], agency="ABCA", category="licenses", stage="decided",
                              title=f"Medical cannabis license: {title(a['TRADE_NAME'] or a['FACILITY_NAME'])}",
                              summary=" · ".join(x for x in (a["LICENSE_TYPE"], a["ENDORSEMENTS"]) if x), status=a["STATUS"],
                              address=address(a["ADDRESS"]), smds=smds, at=at, posted=day(a["ISSUE_DATE"]),
                              expires=day(a["EXPIRATION_DATE"]), contact="ABCA", url=ABCA))
    return merge(out)


PROJECT_STATUS = {1: "Pending award", 2: "Pending notice to proceed", 3: "Under construction", 4: "Under design",
                  5: "Under planning", 6: "Under study", 9: "Substantially complete", 10: "Completed"}


def capital_projects(d):
    base = GIS + "DCGIS_DATA/Transportation_Plans_Projects_Study_WebMercator/MapServer/"
    groups = {}
    for layer in (136, 138, 140):
        for f in query(base + str(layer), "PROJECTSTATUS IS NOT NULL AND PROJECTSTATUS < 9", area=d.bbox):
            a = f["attributes"]
            finish = day(a["ESTIMATEDCOMPLETIONDATE"])
            if finish and finish < ago(180).isoformat():   # never closed out in ProTrack
                continue
            smds, at = d.locate(f.get("geometry"))
            if not smds:
                continue
            year = a.get("BUDGETYEAR") or (finish or "")[:4]
            key = (re.sub(r"\s+", " ", a["PROJECTNAME"]).strip(), year, a["PROJECTSTATUS"])
            g = groups.setdefault(key, {"smds": set(), "segments": [], "at": at, "posted": "", "start": [], "finish": []})
            g["smds"].update(smds)
            g["posted"] = max(g["posted"], day(a["LASTUPDATEDDATE"]) or "")
            g["start"].append(day(a["ESTIMATEDSTARTDATE"]))
            g["finish"].append(finish)
            if a.get("ROUTENAME"):
                g["segments"].append(address(a["ROUTENAME"]) + (f" from {address(a['FROMSTREET'])} to {address(a['TOSTREET'])}" if a.get("FROMSTREET") and a.get("TOSTREET") else ""))
            elif a.get("COMMENTS"):
                g["segments"].append(clip(a["COMMENTS"], 120))
    out = []
    for (name, year, status), g in groups.items():
        spots = list(dict.fromkeys(g["segments"]))
        out.append(notice("ddot-projects", hashlib.sha1(f"{name}{year}{status}".encode()).hexdigest()[:10], agency="DDOT",
                          category="capital", stage="proposed" if status != 3 else "decided",
                          title=f"{name}" + (f" ({year} plan)" if year else ""), status=PROJECT_STATUS[status],
                          summary=clip("; ".join(spots), 1500), smds=sorted(g["smds"]), at=g["at"], posted=g["posted"],
                          effective=min((x for x in g["start"] if x), default=None), expires=max((x for x in g["finish"] if x), default=None),
                          contact="DDOT", url="https://projects.ddot.dc.gov"))
    for it in out:
        it.pop("ref")
    bikes = {}
    for f in query(GIS + "DCGIS_DATA/Transportation_Bikes_Trails_WebMercator/MapServer/3",
                   "PROJECTWORKSTATUS NOT IN ('Completed','Substantially Complete')", area=d.bbox):
        a = f["attributes"]
        smds, at = d.locate(f.get("geometry"))
        if smds:
            bikes.setdefault(a["PROJECT"], []).append(notice(
                "ddot-projects", "bike-" + a["PROJECT"], agency="DDOT", category="capital",
                stage="decided" if a["PROJECTWORKSTATUS"] == "Under Construction" else "proposed",
                title=f"Bike lane project: {a['PROJECT']}", summary=clip(f"{a['FACILITY'] or ''}. {title(a['LABEL'])}"),
                status=a["PROJECTWORKSTATUS"], smds=smds, at=at, posted=day(a["LASTUPDATEDDATE"]),
                contact="DDOT", url=link(a["PROJECTURL"]) or "https://bikelanes.ddot.dc.gov/"))
    for group in bikes.values():
        item = merge(group)[0]
        item.pop("ref")
        out.append(item)
    return out


def developments(d):
    out = []
    base = GIS + "DCGIS_DATA/Property_and_Land_WebMercator/MapServer/"
    for f in query(base + "62", "STATUS_PUBLIC IN ('Pipeline','Under Construction')", area=d.bbox):
        a = f["attributes"]
        smds, at = d.locate(f.get("geometry"))
        units = int(a["TOTAL_AFFORDABLE_UNITS"] or 0)
        if smds:
            out.append(notice("developments", "aff-" + str(a["OBJECTID"]), agency="DMPED", category="development",
                              stage="proposed" if a["STATUS_PUBLIC"] == "Pipeline" else "decided",
                              title=f"Affordable housing project: {a['PROJECT_NAME']}",
                              summary=f"{units} affordable unit{'' if units == 1 else 's'}. Lead agency: {a['AGENCY_CALCULATED']}.",
                              status=a["STATUS_PUBLIC"], address=address(a["FULLADDRESS"]), smds=smds, at=at,
                              expires=day(a["CONSTRUCTION_END_DATE"]), contact="DMPED",
                              url="https://opendata.dc.gov/datasets/DCGIS::affordable-housing"))
    for f in query(base + "74", "STATUS IN ('Pipeline','Under Construction')", area=d.bbox):
        a = f["attributes"]
        smds, at = d.locate(f.get("geometry"))
        if smds:
            facts = [a["PROJECTTYPE"], f"{int(a['UNITS'])} units" if a["UNITS"] else "", f"Developer: {a['DEVELOPER']}" if a["DEVELOPER"] else "",
                     f"Estimated delivery: {a['ESTDELIVERY']}" if a["ESTDELIVERY"] else ""]
            out.append(notice("developments", "wdcep-" + str(a["OBJECTID"]), agency="DMPED", category="development",
                              stage="proposed" if a["STATUS"] == "Pipeline" else "decided", title=f"Development: {a['PROJECTNAME']}",
                              summary=". ".join(x for x in facts if x) + ".", status=a["STATUS"], address=address(a["ADDRESS"]),
                              smds=smds, at=at, contact="DMPED", url="https://wdcep.com/"))
    for it in out:
        it.pop("ref")
    return out


def vacant_buildings(d):
    out = []
    for f in query(GIS + "DCGIS_DATA/Property_and_Land_WebMercator/MapServer/82", fields="ADDRESS,MAR_ID", area=d.bbox):
        a = f["attributes"]
        smds, at = d.locate(f.get("geometry"))
        if smds:
            it = notice("dob-vacant", int(a["MAR_ID"]), agency="DOB", category="enforcement", stage="decided",
                        title="Listed as vacant or blighted", status="Currently listed", address=address(a["ADDRESS"]),
                        smds=smds, at=at, contact="DOB", url="https://dob.dc.gov")
            it.pop("ref")
            out.append(it)
    return merge(out)


def ics_time(line):
    """(datetime in Eastern time, all_day) from a DTSTART-style line."""
    params, _, value = line.partition(":")
    value = value.strip()
    if len(value) == 8:
        return dt.datetime.strptime(value, "%Y%m%d"), True
    if value.endswith("Z"):
        return dt.datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).astimezone(ET).replace(tzinfo=None), False
    zone = re.search(r"TZID=([^;:]+)", params)
    when = dt.datetime.strptime(value, "%Y%m%dT%H%M%S")
    if zone and zone.group(1) != "America/New_York":
        try:
            when = when.replace(tzinfo=ZoneInfo(zone.group(1))).astimezone(ET).replace(tzinfo=None)
        except (KeyError, ValueError):
            pass
    return when, False


def parse_calendar(text, first, last):
    """Expand an .ics calendar into (start, all_day, properties) between two dates."""
    text = re.sub(r"\r?\n[ \t]", "", text)
    single, moved = [], set()
    for body in re.findall(r"BEGIN:VEVENT\r?\n(.*?)END:VEVENT", text, re.S):
        p, skip = {}, []
        for line in body.splitlines():
            key = re.split(r"[;:]", line, maxsplit=1)[0]
            if key == "EXDATE":
                head, _, values = line.partition(":")
                skip += [ics_time(f"{head}:{v}")[0] for v in values.split(",")]
            elif key in ("DTSTART", "RECURRENCE-ID"):
                p[key] = ics_time(line)
            elif key not in p:
                p[key] = line.partition(":")[2]
        if "RECURRENCE-ID" in p:
            moved.add((p.get("UID"), p["RECURRENCE-ID"][0]))
        if "DTSTART" in p:
            single.append((p, skip))
    out = []
    lo, hi = dt.datetime.combine(first, dt.time()), dt.datetime.combine(last, dt.time(23, 59))
    for p, skip in single:
        start, all_day = p["DTSTART"]
        if p.get("STATUS") == "CANCELLED":
            continue
        if "RRULE" in p and "RECURRENCE-ID" not in p:
            # UNTIL is in UTC while starts are local; both become Eastern here.
            rule = re.sub(r"UNTIL=(\w+)", lambda m: "UNTIL=" + ics_time("X:" + m.group(1))[0].strftime("%Y%m%dT%H%M%S"), p["RRULE"])
            starts = [s for s in rrule.rrulestr(rule, dtstart=start).between(lo, hi, inc=True)
                      if s not in skip and (p.get("UID"), s) not in moved]
        else:
            starts = [start] if lo <= start <= hi else []
        out += [(s, all_day, p) for s in starts]
    return sorted(out, key=lambda x: x[0])


def unescape(text):
    return re.sub(r"\\([,;\\])", r"\1", re.sub(r"\\n", " ", text or "")).strip()


def anc_meetings(d):
    out = {}
    text = fetch(ANC_CALENDAR).decode("utf-8", "replace")
    if "BEGIN:VCALENDAR" not in text:
        raise RuntimeError("ANC 1A calendar did not return calendar data")
    for start, all_day, p in parse_calendar(text, ago(30), TODAY + dt.timedelta(days=120)):
        name, where = unescape(p.get("SUMMARY")), unescape(p.get("LOCATION"))
        if not name or re.match(r"cancel", name, re.I):
            continue
        online = link(where.split()[0]) if where else None
        out[(start, name)] = notice(
            "anc-meetings", f"{start:%Y%m%d%H%M}-{hashlib.sha1(name.encode()).hexdigest()[:6]}", agency="ANC 1A", category="meetings",
            stage="event", title=name, status="Upcoming" if start.date() >= TODAY else "Past", smds=sorted(d.rings), wide=True,
            events=[{"date": start.date().isoformat(), "time": "" if all_day else start.strftime("%I:%M %p").lstrip("0"),
                     "label": "Meeting", "where": "Online" if online else clip(where, 160), "url": online}],
            contact="ANC 1A", url="https://anc1a.org/calendar/")
        out[(start, name)].pop("ref")
    return list(out.values())


SOURCES = [
    ("abca-notices", "ABCA hearing and renewal notices", liquor_notices, "https://abca.dc.gov/page/public-notices"),
    ("abca-changes", "ABCA cancellations and cannabis licenses", liquor_and_cannabis_changes, "https://opendata.dc.gov"),
    ("ddot-noi", "DDOT Notices of Intent", notices_of_intent, "https://dcgis.maps.arcgis.com/apps/dashboards/a4068f7279d8458eb6f0fcca51e1bbcc"),
    ("ddot-permits", "DDOT public space and tree permits", public_space, "https://opendata.dc.gov"),
    ("ddot-emergency", "DDOT emergency utility work", emergency_work, "https://opendata.dc.gov"),
    ("ddot-projects", "DDOT capital and bike projects", capital_projects, "https://projects.ddot.dc.gov"),
    ("dcoz-cases", "Zoning Commission and BZA cases", zoning_cases, "https://app.dcoz.dc.gov/Home/Calendar"),
    ("dob-permits", "DOB building permits issued", building_permits, "https://opendata.dc.gov"),
    ("dob-occupancy", "DOB occupancy permits", occupancy_certificates, "https://opendata.dc.gov"),
    ("dob-vacant", "Vacant and blighted buildings", vacant_buildings, "https://opendata.dc.gov"),
    ("dlcp-licenses", "DLCP business licenses", business_licenses, "https://opendata.dc.gov"),
    ("developments", "Development and affordable housing pipeline", developments, "https://opendata.dc.gov"),
    ("anc-meetings", "ANC 1A meetings", anc_meetings, "https://anc1a.org/calendar/"),
]


# ---------- output ----------

def when(iso):
    return dt.date.fromisoformat(iso).strftime("%b %-d, %Y")


def describe(it):
    bits = [it.get("address"), f"SMD {', '.join(it['smds'])}" if not it.get("wide") else "All of ANC 1A", it.get("status")]
    if it.get("deadline"):
        bits.append(f"{it['deadlineLabel']} {when(it['deadline'])}")
    bits += [f"{e['label']}: {when(e['date'])} {e.get('time', '')}".strip() for e in it.get("events", [])]
    return " | ".join(b for b in bits + [it.get("summary")] if b)


def rss(area, items):
    x = lambda s: html.escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(s)))
    rows = []
    for it in items:
        date = email.utils.format_datetime(dt.datetime.combine(dt.date.fromisoformat(it["posted"]), dt.time(12), ET))
        rows.append(f"<item><title>{x(it['title'])}</title><link>{x(SITE)}?id={x(urllib.parse.quote(it['id']))}</link>"
                    f"<guid isPermaLink=\"false\">{x(it['id'])}</guid><pubDate>{date}</pubDate>"
                    f"<category>{x(it['category'])}</category><description>{x(describe(it))}</description></item>")
    name = "ANC 1A" if area == "all" else f"SMD {area}"
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel>'
            f"<title>{name} notices</title><link>{x(SITE)}</link><description>District notices affecting {name}. "
            "Unofficial; confirm dates with the agency.</description>\n" + "\n".join(rows) + "\n</channel></rss>\n")


def ics(area, items):
    esc = lambda s: re.sub(r"([\\;,])", r"\\\1", str(s)).replace("\n", " ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//ANC 1A Notice Center//EN",
             f"X-WR-CALNAME:{'ANC 1A' if area == 'all' else 'SMD ' + area} deadlines and hearings", "X-WR-TIMEZONE:America/New_York"]
    stamp = dt.datetime.combine(TODAY, dt.time()).strftime("%Y%m%dT%H%M%SZ")
    for it in items:
        dates = [{"date": it["deadline"], "label": it["deadlineLabel"]}] if it.get("deadline") else []
        for e in dates + it.get("events", []):
            if e["date"] < TODAY.isoformat():
                continue
            uid = hashlib.sha1(f"{it['id']}{e['label']}{e['date']}".encode()).hexdigest()
            name = it["title"] if it["category"] == "meetings" else f"{e['label']}: {it['title']}"
            lines += ["BEGIN:VEVENT", f"UID:{uid}@anc1a-notices", f"DTSTAMP:{stamp}"]
            if e.get("time"):
                start = dt.datetime.strptime(f"{e['date']} {e['time']}", "%Y-%m-%d %I:%M %p").replace(tzinfo=ET).astimezone(UTC)
                lines += [f"DTSTART:{start:%Y%m%dT%H%M%SZ}", "DURATION:PT1H"]
            else:
                lines.append(f"DTSTART;VALUE=DATE:{e['date'].replace('-', '')}")
            lines += [f"SUMMARY:{esc(name)}", f"DESCRIPTION:{esc(describe(it))}", f"URL:{it['url']}"]
            if e.get("where") or it.get("address"):
                lines.append(f"LOCATION:{esc(e.get('where') or it['address'])}")
            lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    folded = []
    for line in lines:   # the format allows at most 75 bytes per line
        raw, first = line.encode(), True
        while raw:
            cut = 75 if first else 74
            while cut < len(raw) and raw[cut] & 0xC0 == 0x80:
                cut -= 1
            folded.append(("" if first else " ") + raw[:cut].decode())
            raw, first = raw[cut:], False
    return "\r\n".join(folded) + "\r\n"


def main():
    now = dt.datetime.now(ET).isoformat(timespec="minutes")
    data_file = OUT / "data" / "notices.json"
    old = json.loads(data_file.read_text()) if data_file.exists() else {"notices": [], "sources": []}
    old_status = {s["id"]: s for s in old["sources"]}

    smd_features = query(SMD_LAYER, "SMD_ID LIKE '%1A%'")
    districts = Districts(smd_features)
    if len(districts.rings) != 10:
        sys.exit(f"Expected 10 SMDs in ANC 1A, got {sorted(districts.rings)}")

    def run(source):
        key, label, fn, url = source
        started = time.time()
        try:
            items = fn(districts)
            print(f"ok      {key:16} {len(items):5}  {time.time() - started:.0f}s")
            return items, {"id": key, "label": label, "url": url, "ok": True, "checked": now, "count": len(items)}
        except Exception as e:   # one broken source must not hide the others
            kept = [n for n in old["notices"] if n["source"] == key]
            print(f"FAILED  {key:16} kept {len(kept)} old records: {type(e).__name__}: {e}", file=sys.stderr)
            return kept, {"id": key, "label": label, "url": url, "ok": False, "checked": old_status.get(key, {}).get("checked"), "count": len(kept)}

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        results = list(pool.map(run, SOURCES))
    notices = [n for items, _ in results for n in items]
    status = [s for _, s in results]
    if not any(s["ok"] for s in status):
        sys.exit("Every source failed; leaving the published data alone.")
    notices.sort(key=lambda n: (n.get("posted") or "", n["id"]), reverse=True)

    smds = [{"id": n, "rings": [[[round(y, 6), round(x, 6)] for x, y in r] for r in rings]} for n, rings in sorted(districts.rings.items())]
    people = {re.search(r"1A\d\d", f["attributes"]["SMD_ID"]).group(): f["attributes"] for f in smd_features}
    for s in smds:
        s["email"] = (people[s["id"]].get("EMAIL") or f"{s['id']}@anc.dc.gov").strip()
    (OUT / "data" / "smds.json").write_text(json.dumps(smds, separators=(",", ":")) + "\n")

    # One notice per line keeps the daily commits small and readable.
    rows = ",\n".join(json.dumps(n, ensure_ascii=False, separators=(",", ":"), sort_keys=True) for n in notices)
    head = json.dumps({"generated": now, "windowDays": WINDOW, "contacts": CONTACT, "sources": status}, ensure_ascii=False)
    data_file.write_text(head[:-1] + ',"notices":[\n' + rows + "\n]}\n")

    for area in ["all", *sorted(districts.rings)]:
        mine = [n for n in notices if area == "all" or area in n.get("smds", [])]
        recent = [n for n in mine if n.get("posted") and not n.get("routine") and n["category"] != "meetings"][:200]
        (OUT / "feeds" / f"{area}.xml").write_text(rss(area, recent))
        (OUT / "feeds" / f"{area}.ics").write_bytes(ics(area, mine).encode())
    print(f"{len(notices)} notices")


if __name__ == "__main__":
    main()
