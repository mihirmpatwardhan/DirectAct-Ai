# Direct Act — Brand Content Reference (facts the website may state)

Source of truth in code: `frontend/src/site/content.js` (covered by `src/site/__tests__/site.test.js`).

## Creators (supplied by the project team)
| Field | Anand Rokade | Mihir Patwardhan |
|---|---|---|
| Role | Project Creator | Project Creator |
| Institution | Pune Institute of Computer Technology (PICT), Pune | same |
| Department | Electronics and Telecommunication Engineering (E&TC Engineering) | same |
| LinkedIn | https://www.linkedin.com/in/anandarokade | https://www.linkedin.com/in/mihir-patwardhan-838517302 |
| Photo | `public/assets/team/anand-rokade.webp` (+ `-480`) | `public/assets/team/mihir-patwardhan.webp` (+ `-480`) |

Photo mapping verified by looking at the files: the portrait with **ROKADE** on the black suit, black background →
Anand Rokade (source on this PC: `Desktop\abr oic.jpeg`, 1254×1254). The portrait with glasses on a white background →
Mihir Patwardhan (source: the photo the team attached to the brief, `profile_Photo.jpeg`, 1254×1254; replaced an earlier
crop of the same portrait found in Downloads). Anand's attached photo is byte-identical to `Desktop\abr oic.jpeg`. Images were only resized and re-encoded to WebP (q84) — no crop, retouch or face edit.
Cards crop with `object-position` only.

## Guidance (exact phrase — do not change)
"Under the Guidance of Ms. A. R. Bankar Ma'am"
Shown: About page (after the creators section), Creators page, Home (compact), footer.
No photo, designation, qualification or biography is shown because none was supplied.

## Not stated anywhere (not supplied / not verified)
Job titles, founder/CEO/owner claims, experience, skills, awards, certifications, biographies, current student status,
institutional sponsorship/endorsement, PICT logo, customer numbers, testimonials, partnerships, company registration,
email addresses, phone numbers, office addresses.
The institute is described only as the creators' academic affiliation; Creators page and Terms say the site does not speak for it.

## Product claims
Every feature claim was checked against `README.md`, `.directact/CHROME_PROFILE_FIX_REPORT.md` and the backend code
(e.g. inspector masks password/card values; action policy approvals; 120 s HITL; memory redaction/retention;
egress proxy applies to Chrome launched by Direct Act). The home screenshot is the real app (a local workspace capture,
test account "Asha E2E", example.com address) converted to `public/assets/product/workspace-approval*.webp`.

## Items needing a decision from the team
- Privacy/Terms: data controller, contact details, log/contact-message retention, liability wording (marked "Legal review").
- Public domain for canonical/sitemap: build with `SITE_URL=https://…` (default is http://127.0.0.1:8000).
- Whether contact messages should also be emailed somewhere (currently stored in the DB only).
