import datetime as dt
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import collect_notices as c

SQUARE = lambda name, x: {"attributes": {"SMD_ID": name}, "geometry": {"rings": [[[x, 38.92], [x + .01, 38.92], [x + .01, 38.93], [x, 38.93], [x, 38.92]]]}}
DISTRICTS = c.Districts([SQUARE("1A01", -77.04), SQUARE("1A02", -77.03)])

PROTEST = """            ALCOHOLIC BEVERAGE AND CANNABIS ADMINISTRATION
                              NOTICE OF PUBLIC HEARING
**READVERTISEMENT
Placard Posting Date:         **December 25, 2026
Protest Petition Deadline:    **February 8, 2027
Roll Call Hearing Date:       **March 1, 2027

License No.:                  ABRA-000001
Trade Name:                   Test Tavern
License Class:                Retailer’s Class “C” Tavern
Address:                      3400 11th Street, N.W.

             WARD 1                  ANC 1A               SMD 1A04
Notice is hereby given that this licensee has requested a Substantial Change to their license under
the D.C. Alcoholic Beverage Control Act.

NATURE OF SUBSTANTIAL CHANGE
Request for a Sidewalk Café with 84 seats.
"""
RENEWAL = """   ALCOHOLIC BEVERAGE AND CANNABIS ADMINISTRATION
                 ON
              9/25/2026
Notice is hereby given that:
License Number: ABRA-000002        License Class/Type: B / Retail
Trade Name: Test Grocer
SMD: 1A06
Has applied for the renewal of an alcoholic beverage license at the premises:
                 3301 11TH STREET NW
PETITIONS/LETTERS OF OPPOSITION OR SUPPORT MUST BE FILED ON OR
                 BEFORE:
                11/9/2026
           A HEARING WILL BE HELD ON:
                11/30/2026
"""


class Parsing(unittest.TestCase):
    def test_protest_notice(self):
        [r] = c.parse_protests(PROTEST)
        self.assertEqual((r["ref"], r["smd"], r["name"]), ("ABRA-000001", "1A04", "Test Tavern"))
        self.assertEqual((r["posted"], r["deadline"], r["hearing"]), ("2026-12-25", "2027-02-08", "2027-03-01"))
        self.assertIn("Sidewalk Café", r["detail"])

    def test_renewal_deadline_split_across_lines(self):
        [r] = c.parse_renewals(RENEWAL)
        self.assertEqual((r["deadline"], r["hearing"], r["address"]), ("2026-11-09", "2026-11-30", "3301 11TH STREET NW"))

    def test_address_matches_city_format(self):
        self.assertEqual(c.plain_address("3400 11th Street, N.W."), "3400 11TH STREET NW")

    def test_accessible_parking_hides_house_number(self):
        self.assertEqual(c.block("3612 11th Street NW"), "3600 block of 11th Street NW")
        self.assertEqual(c.block("3600 block of 11th Street"), "3600 block of 11th Street")

    def test_only_web_links_pass(self):
        self.assertIsNone(c.link("javascript:alert(1)"))


class Dates(unittest.TestCase):
    def test_tops_double_shift_is_undone(self):
        # 10 p.m. Eastern on Dec 1 is stored five hours late in winter, four in summer.
        for local, shift in ((dt.datetime(2026, 12, 1, 22), 5), (dt.datetime(2026, 7, 1, 22), 4)):
            stored = (local.replace(tzinfo=c.ET) + dt.timedelta(hours=shift)).timestamp() * 1000
            self.assertEqual(c.tops_day(stored), local.date().isoformat())

    def test_recurring_meeting_skips_cancelled_and_moved_dates(self):
        cal = ("BEGIN:VEVENT\r\nUID:a\r\nDTSTART;TZID=America/New_York:20260121T190000\r\nRRULE:FREQ=MONTHLY;BYDAY=3WE;UNTIL=20260601T000000Z\r\n"
               "EXDATE;TZID=America/New_York:20260218T190000\r\nSUMMARY:Monthly\r\nEND:VEVENT\r\n"
               "BEGIN:VEVENT\r\nUID:a\r\nRECURRENCE-ID;TZID=America/New_York:20260318T190000\r\nDTSTART;TZID=America/New_York:20260325T183000\r\nSUMMARY:Moved\r\nEND:VEVENT\r\n")
        got = [f"{s:%m-%d %H:%M}" for s, _, _ in c.parse_calendar(cal, dt.date(2026, 1, 1), dt.date(2026, 12, 31))]
        self.assertEqual(got, ["01-21 19:00", "03-25 18:30", "04-15 19:00", "05-20 19:00"])


class Geography(unittest.TestCase):
    def test_points(self):
        self.assertEqual(DISTRICTS.at(-77.035, 38.925), ["1A01"])
        self.assertEqual(DISTRICTS.at(-77.035, 38.9301), ["1A01"])   # about 11 m outside
        self.assertEqual(DISTRICTS.at(-77.035, 38.94), [])

    def test_line_crossing_two_districts(self):
        smds, at = DISTRICTS.locate({"paths": [[[-77.05, 38.925], [-77.01, 38.925]]]})
        self.assertEqual(smds, ["1A01", "1A02"])
        self.assertIsNotNone(at)

    def test_merge_joins_places(self):
        a = c.notice("s", 1, smds=["1A01"], address="1 A St")
        b = c.notice("s", 1, smds=["1A02"], address="2 A St")
        [m] = c.merge([a, b])
        self.assertEqual((m["smds"], m["places"]), (["1A01", "1A02"], 2))


class Outage(unittest.TestCase):
    def test_failed_source_keeps_old_records_and_is_flagged(self):
        def broken(d):
            raise RuntimeError("down")
        fresh = lambda d: [c.notice("good", 1, title="New", category="permits", smds=["1A01"], posted="2026-12-01", url="https://x")]
        old = {"id": "bad:1", "source": "bad", "title": "Kept", "category": "permits", "smds": ["1A02"], "posted": "2026-11-01", "url": "https://x"}
        ten = [SQUARE(f"1A{n:02}", -77.1 + n / 100) for n in range(1, 11)]
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "data").mkdir(); (out / "feeds").mkdir()
            (out / "data/notices.json").write_text(json.dumps({"notices": [old], "sources": [{"id": "bad", "checked": "2026-11-02T06:00-05:00"}]}))
            with mock.patch.multiple(c, OUT=out, query=lambda *a, **k: ten, SOURCES=[("good", "Good", fresh, "u"), ("bad", "Bad", broken, "u")]):
                c.main()
                got = json.loads((out / "data/notices.json").read_text())
                self.assertEqual({n["title"] for n in got["notices"]}, {"New", "Kept"})
                bad = got["sources"][1]
                self.assertEqual((bad["ok"], bad["checked"]), (False, "2026-11-02T06:00-05:00"))
                before = (out / "data/notices.json").read_text()
                with mock.patch.object(c, "SOURCES", [("bad", "Bad", broken, "u")]), self.assertRaises(SystemExit):
                    c.main()
                self.assertEqual((out / "data/notices.json").read_text(), before)


if __name__ == "__main__":
    unittest.main()
