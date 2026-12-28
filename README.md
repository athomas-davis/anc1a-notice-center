# ANC 1A Notice Center

A prototype of the single notice portal called for in ANC 1A Resolution 26-0032: permits, licenses, zoning cases, street projects, hearings and deadlines, filterable by Single-Member District.

`scripts/collect_notices.py` reads public District sources, puts them in one format, assigns each record to a Single-Member District by location, and writes `data/` and the RSS and calendar feeds in `feeds/`. The page only reads those files.

`.github/workflows/notices.yml` runs it every morning. Run it by hand from the Actions tab, or locally:

```bash
pip install python-dateutil   # also needs pdftotext (poppler-utils)
python3 scripts/collect_notices.py
python3 -m unittest discover tests
python3 -m http.server        # then open http://localhost:8000/
```

| Subject in the resolution | Source |
| --- | --- |
| Proposed developments | Affordable housing and WDCEP development pipelines |
| Zoning and land use | Office of Zoning cases and hearing calendar |
| Permits | DOB building, occupancy and home occupation permits |
| Licenses | DLCP business licenses; ABCA hearing and renewal notices, cancellations, cannabis licenses |
| Public space and transportation | DDOT Notices of Intent, public space, rental and tree permits |
| Hearings and meetings | ANC 1A calendar, zoning hearings, ABC Board hearings |
| Capital projects | DDOT ProTrack and bike lane projects |
| Service disruptions | DDOT emergency utility work |
| Enforcement | Vacant and blighted building list |
| Policy changes and grants | Not covered: the D.C. Register has no feed, and the Council's API needs an access token |

Things to know:

- Permits and licenses go back 90 days; pending cases and projects stay until they close.
- DOB publishes only issued permits as data, not applications under review.
- If a source fails, its last good records stay up and the page says so.
- Business owners' personal names are left out, and accessible-parking notices show only the block.
- To add a source, write a function that returns `notice(...)` records and add it to `SOURCES`.
