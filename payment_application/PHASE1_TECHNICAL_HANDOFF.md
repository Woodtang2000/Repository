# Automated Payment Application: Phase 1 discovery and technical handoff

- **Date:** 2026-12-16
- **Author:** AR Collections agent (Claude Code), for Scott Woodland
- **Audience:** Scott, Claude Code sessions, and ChatGPT/Codex. Both environments should work from this document.
- **Scope:** discovery and planning only. Nothing in production was changed. No payments were entered. No new access was used.
- **Data handling:** no credentials, network addresses, customer names or balances, bank or card details are in this file. The statistics are aggregate percentages from the Alliant Feed.

---

## 0. Summary for Scott

Eight findings change or sharpen the plan:

1. **The "Alliant Windows application" is Alliant running in an Azure Virtual Desktop (AVD) session inside Chrome.** It is hosted by TEXO/Alliant. Donna already enters work in it every day: Claude Code plus the Claude-in-Chrome extension, on the **old M4 Mac mini**, from a job queue, with a "needs_person" fallback. That is a working pattern for supervised entry into Alliant and can be reused.
   - AVD is a pixel stream, not a web page, so **Playwright cannot read or click Alliant's fields there**.
   - **Update 2026-12-16 (Scott):** **Alliant BI is a normal web page** with a direct connection to Alliant. It supports payment application and has many reports. So **browser automation of BI (Playwright) is the preferred entry path**, and the AVD screen route is the fallback. See addendum A.
2. **Alliant has no API and no write-back** (Alliant confirmed this in October). So options 1 (API) and 2 (batch import) are very likely closed. Ask Alliant/TEXO once to be sure (section 10).
3. **The Alliant Feed no longer runs on a Mac mini.** It runs on **agent-server** (AWS, user `alliantfeed`), and agent-server is **the only machine on the TEXO VPN** to Alliant's SQL Server. Live read-only SQL already exists there for Donna (`alliant_live.py`: fixed queries, 30 per hour). The matching engine and its database belong on agent-server, not on a Mac mini.
4. **Check payer names are almost never stored in Alliant.** In the history, the `check_name` field is blank on about 99.9% of check (type P) lines; card lines carry the cardholder name. So a payer-name database **cannot be back-filled from Alliant for checks**. It has to be:
   - seeded from ACH bank-feed descriptions and card names;
   - built going forward from scanned checks and Sonja's confirmations.

   Check **numbers** are stored and readable for checks.
5. **Historical balances can be rebuilt exactly.** The CFO agent already rebuilt month-end AR item by item from the feed and tied it to the cent. The method:
   - start from the original amount;
   - subtract the payments dated on or before D;
   - key on `cust_id + invoice + seq`.
6. **Payment history looks automatable.** Checks in March and November 2026 (sample of 804 check payments):
   - about **94%** paid whole invoices;
   - **58%** paid a single invoice;
   - **85%** were for one location;
   - **99%** stayed within one account family.

   About 80% of the account families that paid by check paid more than once. Most of the difficulty is **identifying the customer**, not allocating the money.
7. **Unposted sessions are probably readable.** Alliant's schema has `arphdr`/`arpdtl` (session header/detail) next to `arphdt` (posted payment history). The feed exports only `arphdt`. Reading open sessions is a small read-only addition for Guardrail, the owner of the feed jobs. It needs verifying.
8. **Governance conflict.** GOALS v10 says "Nothing writes back to Alliant except Donna on approved requests", and the AR boundary is "never writes to NetSuite or Alliant". **Phase 4 needs Scott to change one of these.** The simplest compliant design: AR prepares approved payment-entry jobs, and **Donna's existing Alliant worker** keys them into an unposted batch. There is still only one Alliant writer.

---

## 1. Answers to the twelve questions

### Q1. What infrastructure already exists that we can reuse?

| Asset | Where | Reuse for payment application |
|---|---|---|
| Alliant Feed (nightly 3:30 export, 3:45 Service Desk, hourly Service Desk 6:05–22:05) | agent-server, user `alliantfeed`; files in private Dropbox `/Scott Woodland/Accounting/Alliant Feed/` | Open AR, payment history (from 2025-01), closed invoices, customers, invoice headers and lines. The core data for matching and backtesting. |
| Live read-only Alliant SQL (`service_changes/alliant_live.py`) | agent-server, over the TEXO VPN | Pattern for a fixed set of parameterised NOLOCK SELECTs with a rate cap, cache, log and scrubbed credentials. Gives intraday balances and open sessions. |
| Donna's Alliant worker (`service_changes/alliant_jobs.py`, `deploy/donna_alliant_rules.md`, `deploy/donna_workstation.md`) | Job queue on agent-server (webchat API); worker on the old M4 Mac mini (launchd + Claude Code + Chrome; AVD tab) | Job queue → worker → `entered` / `needs_person` → next-morning verify against the feed. The same lifecycle a payment-entry job needs. Has a screen "notebook" and Alliant University notes. |
| Sonja's daily list `receipts_to_post.csv` | Alliant Feed (built by the feed's NetSuite step) | Two parts:<br>• **a)** bank receipts with no Alliant payment, already with `combo:` invoice suggestions;<br>• **b)** Alliant payments with no bank line.<br>A ready shadow-mode input and a baseline to beat. |
| CFO nightly posting and deposit sweep | Cloud scheduled task; playbook `/Scott Woodland/Accounting/CFO/PLAYBOOK current …` | Exact-match rules already proven in production:<br>• single payment;<br>• whole session;<br>• customer family;<br>• one payment covering several bank lines;<br>• ±5 days, one-to-one;<br>• repeat-amount payers by applied invoice date.<br>Payment application must not disturb this chain. |
| NetSuite `BankingTransaction` (bank feed lines) plus CFO's deposits | NetSuite (read-only for AR) | ACH payer descriptions mapped to customers via historical deposits. Seeds the payer-alias table. |
| AR Collections code (`ar_collections/build.py`) | This repo | Feed loaders, the `customer_detail` handling (codes reused, active row wins), and receipt-to-customer name matching. These hold the "pending payment" logic Section 9 extends. |
| Agent Hub | Dropbox `/Scott Woodland/Agent Hub/` | Coordination: LOG, INBOX, GOALS. |
| Slack | Scott–Sonja DM; owning-agent channels | Review notifications and daily summaries. |
| Gmail (accounting@) | Gmail connector | Remittance emails. AR can read the mailbox; parsing is new work. |
| Tailscale and SSH | agent-server and Scott's machines | Admin path to agent-server. No new public ports. |
| 1Password | Team account | Alliant sign-ins for any worker. Nobody signs in as someone else. |

### Q2. What additional Alliant data is required?

In priority order. All are read-only, and Guardrail owns the feed changes.

1. **Open (unposted) payment sessions:** `arphdr` / `arpdtl`. Needed for:
   - duplicate prevention (a payment already keyed but not yet Updated);
   - session tracking (Awaiting Update → Posted);
   - Phase 3 comparison.

   Needed columns:
   - session number, date and user;
   - control total and posted flag;
   - per line: check name and number, amount, customer, invoice/seq and applied amount.
2. **Confirm where the check name lives.** `payments_*.csv` takes `check_name` from `arphdt`, and it is blank on check lines. Two possibilities:
   - Sonja doesn't key a name for checks (question for Sonja);
   - the name is stored in another column, e.g. on the session detail.

   Run `INFORMATION_SCHEMA` on `arphdt`, `arphdr` and `arpdtl` (`alliant_live.py describe` already does this).
3. **Customer relationships:** already exported in `customer_detail.csv`:
   - `account`, `billing_account`, `national_acct` / `national_name`, `group_acct`;
   - `consolidated_invoicing`, `statement_type`.

   Need to confirm with Scott/Sonja what `group_acct` and `national_acct` mean in practice.
4. **Credit and unapplied items:**
   - `open_ar.csv` types `P` / `F` are unapplied payments and `K` / `S` / `R` are other item types. Need a code table for AR item types (I, S, K, R, P, F).
   - `_reference/transaction_codes.csv` covers inventory transactions, not AR.
5. **Intraday freshness:** a live read-only payment query set (like Donna's) or an hourly AR delta. The nightly feed alone is too stale to enter payments safely the same day (see Q6).
6. **Historical** `ach_returned` / `writeoff_code` / `session_code`: these are present in the export, but empty in the sampled months. Confirm they populate when used.

### Q3. Can we reconstruct historical invoice balances accurately?

**Yes, with known caveats.** The CFO agent's month-end rebuild ties to `open_ar` to the cent. The method:

- **Item universe:** `open_ar.csv` plus `closed_invoices_YYYY-MM.csv` (from 2025-01; older in `_history/`).
- **Balance at time T:** `amount − Σ payments(pay_date ≤ T)` per `(cust_id, invoice, seq)`, counting item types I/S/K/R.
  - Use the `entered_at` timestamp rather than `pay_date` when reconstructing "what Sonja could see". `pay_date` can be back-dated to the receipt date.
- **Caveats to handle in code:**
  - Invoice numbers and customer codes are **reused**: never key on the invoice number alone.
  - **Redated invoices:** only `superseded = 0` headers in `invoices_*`.
  - **TLG healthcare S-tickets** roll into a healthcare invoice (`ar_invoice`). Consolidated invoices are carried under one AR item.
  - **Credit memos (C…) and unapplied P/F items** are negative AR items. Applying them is a "credit application", not cash.
  - **Write-offs (type W)** reduce balances but are not customer payments; exclude them from customer-identity training.
  - **Invoice availability lag:** an invoice reaches AR only after the route settles. Use the invoice's AR appearance date where known; the CFO lookback logic handles this.
  - A small set of 2025 AR items don't tie to invoice headers (38 in the October audit). Exclude them or flag them in backtests.

### Q4. Can we build historical payer-name associations?

**Partly from history; fully only going forward.**

| Payment type | Name in Alliant history? | Other source | Plan |
|---|---|---|---|
| Check (P) | **No**: `check_name` blank on about 99.9% of lines. Check number is readable. | Check image (going forward), Panini export (if available) | Build the alias table from Phase 3 onward: OCR'd payer name → Sonja-confirmed customer. Add a check-number sequence per account family as a supporting signal. |
| ACH / EDI (F) | Sometimes (about 10% of lines) | **Bank feed description** in NetSuite (`BankingTransaction`) + CFO deposits that link bank line → Alliant payments → customer | **Back-fill now**: normalised bank memo payer string → account family. Hundreds of verified pairs since 10/2026. |
| Card (E) | **Yes**: cardholder name on every line | Global Payments settlement | Back-fill now: cardholder name → customer (stored as a verified alias). |
| Customer portal ACH | Session marked `ONLINE` | Wells Fargo "OEWELLSFARGO" deposits | Already identified by Alliant; no matching needed. |
| Cash | Unknown (no cash type seen in the sample) | Receipt book? | Question for Sonja. |

Also possible, as a **Scott decision**: a **salted one-way fingerprint of the MICR routing and account numbers**, computed only on the secure intake machine and never stored in readable form. It is the strongest payer identity for checks: it survives name variations and corporate payers. GOALS currently allows bank numbers only in Alliant, the DocuSign form and payroll. A keyed hash arguably isn't the number, but Scott should rule on it.

### Q5. Can we identify unposted Alliant payment sessions?

**Probably yes, through `arphdr` / `arpdtl`**, but this is unverified. Steps:

1. Guardrail runs `alliant_live.py describe` (INFORMATION_SCHEMA) on `arphdr`, `arpdtl` and `arphdt`.
2. Find the posted/Update flag and the columns listed in Q2.
3. Add a read-only `open_sessions.csv` to the feed (hourly), or a live query in a new AR lookup set.

Sessions already have numbers (e.g. 23xxx) in `payments_*`. `entered_at` gives entry time and `entered_by` the user (SONJA, SCOTTY, ONLINE, others).

### Q6. Can we access current balances beyond the nightly feed?

**Technically yes; it needs Scott's OK.**

- Today only Donna has live read-only lookups (GOALS rule 4: fixed set, 30 per hour). "AP's planned garment match may use light read-only lookups" shows the rule can extend.
- Proposal: an **AR payment lookup set** in the same style:
  - a customer's open items with balances;
  - open sessions;
  - payments entered since the last export;
  - capped (for example 60 per hour);
  - running on agent-server under its own user.
- Without it, a payment matched against the 3:30 AM snapshot could collide with a payment Sonja keyed at 9 AM. The design therefore **re-checks live balances immediately before entry** (Phase 4) and in the daily verify.

### Q7. What is the best architecture for the office Mac mini?

There are two Mac minis:

- **old M4:** Donna's Alliant workstation, profile `alliantoperator`;
- **new M6:** Scott's workstation; no agent depends on it.

Neither can reach Alliant SQL. Only agent-server is on the TEXO VPN. Recommended split:

| Role | Host | Why |
|---|---|---|
| Matching engine, payment database, dashboard API, audit log, backtests | **agent-server**, new Linux user `arpay`, systemd service on a local port, behind the shared Caddy (Tailscale-only or SSO; no new public port without Scott) | Same pattern as AP and Donna. It has SQL and Dropbox. Has backups and snapshots. |
| **Secure document intake** (Epson ES-580W scans; Panini export if any) | A Mac mini at the office: **a dedicated macOS user `arintake`** on the old M4, or the new M6 if Scott frees it. FileVault on. | Check images stay on an office machine with encrypted disk. Local OCR (Apple Vision framework) extracts fields. Only **redacted** crops and extracted text leave the machine. |
| **Alliant entry worker** (Phase 4) | **Donna's existing worker** (old M4) with a new job kind `payment_entry`, or a second worker user on the same Mac with its own Alliant sign-in | Reuses the AVD tab, sign-in rules, queue, watchdog and verify loop. Keeps one Alliant writer if Scott keeps that rule. |
| Sonja's PC | Dashboard in the browser; optional Skydive for documenting her workflow only | No automation needs to run on her PC. |

**Scanner path:** create an ES-580W preset "AR Payments" that sends to a **network folder on the intake Mac** (SMB share on the LAN, write-only for the scanner), never to email or cloud. Two-sided scans, separated per document.

The intake job on the Mac:

1. OCR the scan.
2. Find the MICR band and **redact** it in every derived image.
3. Extract payer, amount (numeric and written), check number, date, memo, and remittance stub invoices.
4. Send structured JSON only, plus an optional redacted thumbnail, to agent-server over Tailscale.
5. Keep the original image in the intake vault, and purge it after the retention period Scott sets.

### Q8. What is the best approach to Alliant BI payment entry?

**Unknown until someone looks at Alliant BI.** The order of evaluation:

1. **API / import:** Alliant said there is no API or write-back. Still ask explicitly about payment-batch import or a lockbox file format. Many AR packages accept a lockbox file. (Section 10, question V1.)
2. **Alliant BI in a normal browser tab:** if it is a real web app (HTML forms), then:
   - **Playwright on the intake Mac or agent-server** is the most reliable option. It uses DOM selectors, gives deterministic waits and can take screenshots for the audit.
   - **It needs:**
     - the BI URL and how it is reached (plant VPN, public, or AVD);
     - a dedicated BI user for the bot;
     - confirmation that BI payment entry creates the same unposted session that Update later posts.
3. **AVD (the Windows app in Chrome):** only screen-level automation works here. Options are Donna's Claude-in-Chrome approach or OpenAI's computer-use / "Skydive". That is reliable enough for *supervised* entry, with keystroke recipes like Scott's ALT-E / ALT-R / ALT-I / ALT-P plus read-back. It is slower and more brittle; keep a person approving each batch.
4. **Chrome extension in Sonja's session:** possible only if BI is DOM-based. Lower value than (2), because it ties automation to her desk.

**In every option:**

- The worker creates or opens an **unposted** batch, keys only **approved** payments, verifies the Unapplied amount is zero and the batch control total matches, then stops.
- It **never runs Update**.
- Read-back comes from Alliant's own screen, then from the live SQL query, then from the next-morning feed.

### Q9. What additional information do we need from Sonja?

See section 10. The essentials:

- a screen-recorded walk-through of one check batch and one ACH payment;
- whether she keys check names;
- how she handles partial payments, overpayments, short-pays, credits, multi-location checks, cash and NSF checks;
- where remittances arrive;
- her daily volume and timing;
- when she runs Update and how she verifies the batch before it;
- her list of "difficult payers".

### Q10. What are the major technical risks?

| # | Risk | Mitigation |
|---|---|---|
| R1 | **Duplicate application:** the bot and Sonja apply the same check, or a payment already keyed but not yet Updated is applied again. | Read open sessions (Q5) and live balances immediately before entry. Use an idempotency key per document (intake hash + check no + amount + payer). One-to-one locking in the database. Daily verify. |
| R2 | **Wrong customer, right amount:** exact-amount coincidences across reused codes or similar names. | An amount alone never identifies a customer (hierarchy rule). Require an identity signal: invoice number on the stub, verified alias, account number, or MICR fingerprint. Tracked as a false-positive rate in backtests. |
| R3 | **AVD screen automation brittleness:** pop-ups, focus, disconnects, slow redraw. | Keystroke recipes plus read-back. Stop with `needs_person` on anything unrecognised. Small batches. Prefer BI/DOM if available. |
| R4 | **Check image leakage.** | Images stay on the intake Mac. MICR redacted before any derived image. No images in Dropbox, Slack, logs or cloud AI. Retention and purge. Audit who viewed what. |
| R5 | **Stale data:** nightly feed vs intraday entries. | Live lookup set (Q6). Re-check before entry. |
| R6 | **Data model quirks:** reused invoice numbers and codes, redates, S-tickets to healthcare invoices, consolidated invoices, negative items, write-offs. | Shared `InvoiceKey(cust_id, invoice, seq)`. Fixtures for each quirk. Backtests split by quirk. |
| R7 | **Interference with CFO posting:** payments flow Alliant → NetSuite nightly; deposits mirror bank lines. | No change: AR never touches NetSuite. Payments still enter Alliant and post after Sonja's Update. Coordinate any change of **timing** (e.g. more payments Updated earlier) with CFO through INBOX/CFO. |
| R8 | **Governance:** only Donna writes to Alliant; AR is drafts only. | Scott decision before Phase 4 (section 9). |
| R9 | **Single VPN path:** VPN tunnel 2 has been down since November; agent-server is the only VPN host. | Engine degrades to feed-only data plus "needs review". Guardrail is tracking the tunnel with TEXO. |
| R10 | **Combinatorial blow-up / false uniqueness** in invoice combination search. | Bounded exact subset-sum in integer cents. Cap the number of candidates. Require *uniqueness*: any second solution → review. Prefer oldest-first only if Scott sets that rule. |
| R11 | **Vendor terms / support:** automating the Alliant UI. | Ask Alliant/TEXO (V1–V3). Use a named bot user, never Sonja's login. |

### Q11. What is the recommended development sequence?

1. **Data layer:** feed loaders, `InvoiceKey`, AR item universe, as-of balance reconstruction. Exact Decimal / integer cents.
2. **Ground-truth extractor:** each historical payment as `{date, entered_at, type, session, check_no, amount, payer_text?, allocations[(InvoiceKey, cents)]}`, grouped by `(session, check_no, check_amount, type, pay_date)`. That grouping sums exactly in 758 of 759 November payments.
3. **Matching engine v0:**
   - candidate customers;
   - deterministic allocation (explicit invoices → exact single → unique exact combination);
   - an ambiguity detector;
   - an evidence record per decision.
4. **Backtest harness:** replay 2025-01 → 2026-11 as-of each `entered_at`, with no future data. Report the section 7 metrics.
5. **Alias store seeding:**
   - card names;
   - ACH bank memos via NetSuite deposits (read-only SuiteQL; needs the NetSuite connector re-authorised);
   - `receipts_to_post` history.
6. **Shadow mode on Sonja's list** (`receipts_to_post` part a) and on remittance emails. Compare with what she actually keys next day.
7. **Intake prototype** on the office Mac: scanner preset, local OCR, redaction, JSON to the server.
8. **Dashboard v0:** queue, evidence, approve or correct, control totals.
9. **Feed additions** (Guardrail): open sessions, check-name column, optional live AR lookup set.
10. **Entry spike:**
    - document Alliant BI;
    - one **test** payment in an unposted batch with Scott watching (Phase 4 gate);
    - then the supervised worker.

### Q12. What can we begin building immediately?

These need no new access and no production change, using the existing read-only feed files:

- Steps 1–4 above: data layer, ground truth, engine v0 and backtest.
- Step 5 for card and `receipts_to_post` aliases.
  - The ACH alias back-fill waits for the NetSuite connector to be signed in again.
- The database schema, the status machine and the audit log design (section 5), as code with tests.
- Remittance-email parsing on **synthetic** samples, then on real ones in shadow mode (Gmail read-only).

These need a person first:

- the scanner preset and intake user (Scott);
- the open-session feed (Guardrail);
- the BI walkthrough (Scott/Sonja);
- the Phase 4 governance decision (Scott).

---

## 2. Current-state system map (as of 2026-12-16)

```
Customers ──checks──► Sonja's desk ──Panini──► Bank remote deposit ─┐
          ──ACH/EDI─► Bank (Northrim / Wells Fargo) ────────────────┼─► NetSuite bank feed (BankingTransaction)
          ──card────► Global Payments (next-day gross settlement) ──┤
          ──portal──► Wells Fargo portal ACH ("OEWELLSFARGO") ──────┘
          ──remit emails──► accounting@ Gmail

Sonja keys payments in Alliant (AVD in Chrome): session → payment lines → apply to invoices → later "Update" (posts)
   │
   ▼  nightly 3:30 export (agent-server, read-only SQL over TEXO VPN)
Alliant Feed (Dropbox, private) ──► CFO nightly 5:37: payments → NetSuite Undeposited Funds → deposits mirror bank lines
                                └─► receipts_to_post.csv (Sonja's list: bank receipts w/o Alliant payment, and the reverse)
                                └─► AR Collections 6:52: drafts; pending-payment holds
Scott: Match Bank Data and reconciliation in NetSuite (never tick Cleared).
```

Payment volume by entry user (November 2026 sample):

- **checks:** keyed by Sonja (100%);
- **cards:** mostly Scott and the online portal;
- **ACH:** mostly Sonja.

In March 2026 Scott keyed most payments himself, so who enters payments changes over time.

The automation target is mainly **checks and ACH keyed by Sonja**.

---

## 3. Data available today (schemas)

All files are UTF-8 CSV with a header row, in the private `/Scott Woodland/Accounting/Alliant Feed/`. Monthly files refresh the current and prior month nightly; history goes back to 2025-01 (`_history/` holds older data). Money columns are decimal strings with 4 places: **parse with `Decimal`, never `float`**.

**Branch:** 1 = Snow White Inc (NetSuite sub 8), 2 = The Laundry Group (sub 9). **Customer code:** `account-branch-customer`, e.g. `1205-1-00004`; display only. **Key:** `cust_id` (Alliant internal).

### `payments_YYYY-MM.csv` (source `arphdt`, by pay date). One row per applied line.
```
cust_id, cust_code, branch, name, invoice, seq, inv_date, inv_amount, type, pay_amount, pay_date,
check_no, check_name, check_amount, session, entered_at, session_code, ach_returned, writeoff_code,
entered_by, national_acct, group_acct
```

**type**

| Code | Meaning | `check_no` | `check_name` |
|---|---|---|---|
| P | check | readable | almost always blank |
| E | card | encrypted | cardholder name |
| F | ACH / EDI | encrypted | sometimes filled |
| W | write-off | — | — |

**Other columns**

- `check_amount`: the whole payment's amount, repeated on every line.
- **Payment grouping:** one payment = `(session, check_no, check_amount, type, pay_date)`. The lines of a group sum to `check_amount`.
- `entered_at`: the timestamp when the payment was keyed. `entered_by`: the user (`ONLINE` = portal).

### `open_ar.csv` (source `aropen`). Every open AR item.
```
cust_id, cust_code, branch, name, invoice, seq, inv_date, amount, tax, type, ref, route,
national_acct, group_acct, period, paid_to_date, balance
```
- `amount` = the original amount.
- `balance` = amount − all-time payments.
- `type`:
  - **I** invoice;
  - **S** tickets and credits (C… numbers are negative);
  - **K** route cash-sale items;
  - **P/F** unapplied payment credits;
  - **R** other.
- The meaning of each type still needs a code table from Alliant (Q2.4).

### `closed_invoices_YYYY-MM.csv` (source `arclosed`, by invoice date)
```
cust_id, cust_code, branch, invoice, seq, inv_date, amount, tax, type, ref, route, closed_date, national_acct, group_acct
```

### `customer_detail.csv` (sources `ricustmr` + `racustar` + billing email + `aropen`)
```
cust_id, cust_code, branch, account, dept, name, bill_to_name, bill_addr1, bill_addr2, bill_city, bill_state, bill_zip,
address1, address2, city, state, zip, phone, contact, email, location_contact, location_email, route, delivery_days,
stop_sequence, frequency, active, start_date, stop_date, contract_start, contract_exp, sales_rep, national_acct,
national_name, group_acct, billing_account, payment_terms_days, terms, statement_type, statement_freq,
consolidated_invoicing, open_balance, aging_0_30, aging_31_60, aging_61_90, aging_91_120, aging_over_120
```
- Codes are reused: prefer the active row.
- `bill_to_name`, `national_name` and `billing_account` are the main **corporate-parent** signals.

### `customers.csv`
`cust_id, ar_id, cust_code, branch, name, active`.

### `invoices_YYYY-MM.csv` / `invoice_lines_YYYY-MM-{1,2}.csv` (sources `rainvhhd` / `rainvhdt`)
- Use only headers with `superseded = 0`.
- `ar_invoice` is the AR item that carries the invoice (S-tickets roll into the healthcare invoice; consolidated invoices).
- `total` = lines + charges + tax.

### `receipts_to_post.csv` (Sonja's list, rebuilt nightly)
```
list, status, age_business_days, date, account, payer, amount, cust_code, session, suggested_invoices
```
- `list` **a:** bank receipt with no Alliant payment.
  - `payer` is the bank description.
  - `suggested_invoices` is `combo: <cust_code> <invoice-seq> <amount>; …`, or explicit invoice dates.
- `list` **b:** Alliant payment with no bank line (`account` = check / ach / card).

### Alliant tables (read-only SQL; schema PDF "Alliant Systems File Layouts", 474 tables)

| Table | Contents |
|---|---|
| `ricustmr` | customers |
| `aropen` | open AR |
| `arclosed` | closed AR |
| `arphdt` | payment history (`ph_pay_dt`, `ph_chk_no`, `ph_chk_amt`, `ph_session`, `ph_actual_dt`) |
| **`arphdr` / `arpdtl`** | session header and detail (candidate for unposted sessions) |
| `racustar` | AR per account (contains bank and card columns: **never select them**) |
| `rainvhhd` / `rainvhdt` | invoices |

### NetSuite (read-only for AR)
- `BankingTransaction`: bank feed lines on accounts 232 / 234 / 236 / 238.
- Deposits: externalId `ALL-DEP-BT<id>`.
- Payments: `ALL-PAY-<session>-<n>`.

---

## 4. Feasibility statistics (aggregate, from the feed)

Sample: payments from March and November 2026, grouped as defined in section 3.

| Type | Payments | All lines paid in full | Single invoice | One location | One account family |
|---|---|---|---|---|---|
| Check (P) | 804 | 94% | 58% | 85% | 99% |
| ACH/EDI (F) | 328 | 93% | 61% | 81% | 98% |
| Card (E) | 469 | 99% | 13% | 86% | 100% |

- `check_name` is filled on 3 of about 2,500 check lines. It is always filled on card lines.
- Check payers: 178 account families paid by check in the sample, and 145 of them paid more than once.
- Repeated (account, check number) pairs: 6 (mostly zero-amount or correction entries). So the check number is a usable duplicate signal.
- The grouped lines summed exactly to the payment amount in 758 of 759 November payments.

**Reading:** allocation is mostly mechanical once the customer is known. Checks have no stored payer name, so **customer identification is the hard part.** It depends on the scanned check and stub, verified aliases and invoice numbers.

---

## 5. Proposed architecture

```
                ┌───────────────────────── office LAN ─────────────────────────┐
 Epson ES-580W ─┤ "AR Payments" preset → SMB drop folder (intake Mac, FileVault) │
 Panini export ─┤ (if the bank's RDC software can export)                        │
                │   intake worker: local OCR + MICR redaction + field extraction  │
                │   originals stay here (retention N days)                        │
                └──────────────┬───────────────────────────────────────────────┘
                               │ JSON (+ redacted thumbnail) over Tailscale
 accounting@ Gmail (remits) ───┤
 NetSuite bank feed (read) ────┤
 Alliant Feed files + live ────┤
 read-only SQL (agent-server)  ▼
                ┌───────────────── agent-server, user `arpay` ─────────────────┐
                │ payapp service                                               │
                │  • ingest: documents, bank lines, remittances                │
                │  • matching engine (deterministic, integer cents)            │
                │  • alias store (verified payer → customer, with provenance)  │
                │  • batch builder (control totals, per company/branch)        │
                │  • status machine + append-only audit log (SQLite→Postgres)  │
                │  • dashboard (Sonja/Scott) via Caddy, Tailscale/SSO only     │
                │  • job queue for Alliant entry (Phase 4)                     │
                └──────────────┬──────────────────────────────┬────────────────┘
                               │ approved entry jobs          │ Slack summaries / Hub LOG
                               ▼                              ▼
             Alliant entry worker (old M4 Mac, AVD/BI tab)   Scott–Sonja DM, #accounts-receivable (new)
             keys unposted batch → read-back → stops before Update
                               │
                   Sonja reviews the batch in Alliant and runs **Update** (always a person)
                               │
                   nightly feed → CFO posts to NetSuite (unchanged)
```

### Status machine
Each status has the entry condition in brackets.

1. **Received:** document or bank line ingested.
2. **Extracted:** fields parsed; MICR redacted.
3. **Matched:** customer and allocation proposed with evidence.
4. **Requires Review:** any rule in section 6 sends it here. The case leaves Requires Review only through a person.
5. **Approved for Entry:** Sonja approved the proposal as-is or corrected. Corrections write an alias or rule-feedback record.
6. **Entered in Alliant:** worker keyed it into an unposted batch.
7. **Verified:** read-back from screen and live SQL matches.
8. **Awaiting Update:** batch complete; control total equal.
9. **Posted:** Sonja ran Update; seen in `arphdt` / the payments feed.
10. **Reconciled:** CFO deposit and bank line matched in NetSuite (read from NetSuite; never written).

**Audit log:** append-only. Each record holds who or what, when, before and after, evidence hash, and the model or OCR version. Never store unredacted images or bank numbers.

### Data store (initial)
- **Tables:**
  - `documents`;
  - `payments` (extracted);
  - `candidates`;
  - `allocations`;
  - `aliases` (`payer_norm`, `customer` (cust_id or account family), `source`, `verified_by`, `verified_at`, `hits`);
  - `batches`;
  - `entry_jobs`;
  - `events` (audit).
- **Engine:** SQLite with WAL on agent-server at first, then Postgres if needed.
- **Backups:** nightly copy, as AP does.

---

## 6. Matching engine: rules for both environments

### Hard invariants
1. **Money:**
   - `Decimal` parse, then **integer cents**;
   - no floats;
   - round only at extraction, with OCR amount and written amount cross-checked.
2. **Identity key:** `InvoiceKey = (cust_id, invoice, seq)`. The invoice number alone is never a key.
3. **Company:** branch 1 and branch 2 payments never cross unless Scott sets an intercompany rule for that payer. Some payers (e.g. hospital systems) do pay both. Flag those cases; never auto-split them.
4. **Amount alone never proves identity.** An exact amount is allocation evidence, not customer evidence.
5. **Uniqueness or review:** if more than one customer or more than one invoice combination fits exactly, the case goes to review. No tie-breaking guesses (no oldest-first) unless Scott sets that rule.
6. **The engine never creates** discounts, credits, write-offs, adjustments or unapplied cash. Partial payments, overpayments and short-pays go to review until Scott sets rules.
7. **Duplicates.** Each payment gets an idempotency key: `(company, payer_norm or MICR fingerprint, check_no, amount_cents, date ± 5)`. The engine checks it against:
   - its own database;
   - open Alliant sessions;
   - `arphdt`;
   - `receipts_to_post` part b.

   **Live since 2026-12-16 (Scott):** the hourly feed (6 AM–10 PM, Guardrail) writes `Alliant Feed/Intraday/<date>/` with `payments_today_<date>_<HHMM>.csv` (arphdt rows entered today), `payments_pending_<date>_<HHMM>.csv` (arpdtl+arphdr: entered, Update not run) and `open_ar_<date>_<HHMM>.csv`. Before proposing or keying any payment, the engine reads the newest of these and **never keys a payment already entered or posted**: same account, same amount, and the same check number for checks. Card and ACH check numbers are blank in these files on purpose, so for E/F match on account + amount + date and route any near-match to Sonja. Re-read them right before entry, since they can be up to an hour old.
8. **No future data in backtests:** state as of the payment's `entered_at`.

### Hierarchy (first decisive step wins; later steps add evidence)

| Step | Signal | Effect |
|---|---|---|
| 1 | Explicit invoice numbers from stub, remittance or memo (`0152729`, `S0152747`, …) | Resolve to an InvoiceKey within the candidate company. Unique and open → allocation. Several customers share the number → disambiguate by payer; else review. |
| 2 | Verified alias (payer name, bank memo string, cardholder, MICR fingerprint) → customer or account family | Customer identified. |
| 3 | Customer or account number written on the stub or check (`1205-1-00004`, `1205`) | Customer identified. |
| 4 | Exact single open-invoice amount **within the identified customer or family** | Allocation (unique only). |
| 5 | Unique exact combination of open items within the customer or family | Bounded subset-sum, ≤ 40 items, cents. Allocation only if **exactly one** solution. |
| 6 | History: usual amount, cadence, check number sequence, typical locations paid together | Supporting confidence only; never decisive. |
| 7 | Otherwise | Requires Review, with the top candidates and their evidence. |

**Corporate / multi-location:**
- **Candidate set:** the account family (`account`) plus explicit `billing_account` / `national_acct` links.
- **Allocation** spans locations only when the stub lists invoices, or when exactly one combination over the family fits.

### Evidence record (per decision)
- `rule`, `inputs`, `candidates_considered`, `solutions_found`, `data_as_of`, `engine_version`.
- Shown on the dashboard, and kept for backtest diffs.

---

## 7. Historical testing (Phase 2)

- **Window:** 2025-01 → 2026-11, with headline results on the last 6–12 months.
- **Replay:** for each historical payment group:
  1. Rebuild the open items as of `entered_at` (section 1, Q3).
  2. Feed the engine only what it would have had:
     - **ACH:** the bank memo, if a bank line can be linked;
     - **cards:** the cardholder name;
     - **checks:** amount, check number and date, but **no name**. This is pessimistic for checks until scans exist; report it separately.
  3. Compare against Sonja's actual allocation.
- **Metrics:**
  - customer identification accuracy;
  - invoice allocation accuracy (exact match of the InvoiceKey→cents map);
  - exact-match rate;
  - multiple-solution rate;
  - **false-positive rate** (auto-decided but wrong): this is the gate, and the target is 0 in the auto tier;
  - exception rate;
  - share of payments and of dollars automatable;
  - estimated minutes saved, from Sonja's timing per payment type (section 10, S7).
- Break results down by type (P/F/E), company, single vs multi-location, and the quirk classes from R6.
- **Labels:** where Sonja's allocation itself was later reversed (write-off, re-application), mark the case as noisy rather than counting it as an engine error.

---

## 8. Security and data handling

- **Check images:**
  - only on the intake Mac (FileVault), with an access-logged vault directory;
  - never in Dropbox, Slack, email, Git, logs or cloud AI;
  - derived images have the MICR band redacted;
  - retention set by Scott; purge job with an audit entry.
- **AI use:**
  - cloud models get **redacted** crops and text only (payer, amount, date, memo, stub lines);
  - remittance emails and PDFs without bank details may go to cloud AI for extraction.
  - **Decisions are deterministic code**, never a model's say-so.
- **Bank numbers:** never stored. MICR fingerprint only with Scott's approval (Q4).
- **Credentials:**
  - 1Password and the machine that uses them;
  - the bot gets its own Alliant user, never Sonja's or Scott's.
- **Repository:**
  - no real customer data in Git;
  - tests use synthetic fixtures;
  - `.gitignore` for data dirs.
- **Live SQL:**
  - SELECT only, NOLOCK, fixed parameterised queries, rate-capped, logged without credentials;
  - never select `racustar` card or bank columns.

## 9. Decisions Scott must make (governance)

1. **Who writes to Alliant in Phase 4.**
   - **(a)** Donna's worker takes `payment_entry` jobs. This keeps the GOALS rule "only Donna writes Alliant". Recommended.
   - **(b)** Change GOALS so a separate AR worker may key unposted payment batches.

   Either way, **Update is always Sonja's**.
2. **AR boundary change:** from "drafts only" to "prepares payment applications and, in Phase 4+, queues approved entries".
3. **Live read-only Alliant lookups for AR** (extend GOALS rule 4) with a cap.
4. **MICR fingerprint:** allowed or not.
5. **Image retention** period and the intake machine:
   - option 1: the old M4, with a separate user `arintake`;
   - option 2: the new M6.
6. **Business rules for exceptions:**
   - partial payments, overpayments and short-pays;
   - whether oldest-first allocation is ever allowed for a verified customer;
   - small-difference tolerance (recommend: none).
7. **Cross-company payers** (SW/TLG in one payment): routing rule.
8. **Pending-payment holds in collections:** a verified pending payment suppresses reminders for that customer (recommended; section 11).

## 10. Open questions

### Sonja (S)
1. Screen-record one check batch, one ACH with emailed remittance, and one multi-location check. With Skydive this is the "documenting workflows" use; recordings stay local.
2. Do you type the Check/Card Name for checks? If yes, where does it show afterwards?
3. When do you run Update, and what do you check first (control total, a report)?
4. How do you handle partial payments, overpayments, short-pays, credits and NSF/returned checks? How do you handle cash?
5. Where do remittances arrive (accounting@, fax, mail, portals), and which payers send none?
6. Which payers are hard, and why (names that differ from Alliant, corporate checks, many locations)?
7. Volumes and minutes: checks per day, time per check and per ACH, time spent on Sonja's list.
8. Does the Panini/remote deposit software export a file (CSV/XML) with amount, check number, date and image references? Which bank's RDC is it?

### Scott (P)
1. The Alliant BI URL: how is it reached (plant network, VPN, public), and can it really apply payments? Does it create the same unposted session as the Windows app?
2. Which Mac mini will be the intake machine, and should it also be the entry worker?
3. The section 9 decisions.

### Alliant / TEXO (V), via Scott or Guardrail
1. Is there a supported **payment import / lockbox file** or an API for unposted payment batches?
2. Is automating BI or the AVD Windows client for payment entry permitted? Can we have a dedicated user for a bot?
3. A code table for AR item types (I, S, K, R, P, F) and the meaning of `group_acct` / `national_acct`.

### Guardrail (G), feed owner
1. Run INFORMATION_SCHEMA on `arphdr`, `arpdtl` and `arphdt`. Add `open_sessions.csv` (hourly) if a posted flag exists.
2. Confirm where the check name is stored.
3. Agree an AR live-lookup set, if Scott approves.

### CFO (C), via INBOX/CFO
1. Read access for a monthly extract of verified bank-line → Alliant payment links (deposit mapping) to seed ACH aliases. Is this already in `Alliant Feed/netsuite/`?
2. Confirm the plan changes nothing in the deposit and intercompany flow, and agree how payment-timing changes will be announced.

## 11. Integration with collections (immediate, low risk)

`ar_collections/build.py` already holds accounts with an unapplied bank receipt that names the customer (Sonja's list part a). Once the engine exists:

- **"Verified pending payment":** an engine match at Matched or above with an identity signal holds that customer's reminders.
- **"Possible pending payment":** an ambiguous match is listed for Sonja, not used to hold.

This is a read-only change inside AR and can ship before any Alliant entry.

## 12. Code locations, conventions and how Claude and Codex share the work

- **Repository:** `woodtang2000/repository` (GitHub).
  - `ar_collections/`: AR collections build (read the README and CLAUDE.md there).
  - `service_changes/`: Donna/Service Desk. Relevant here:
    - `alliant_live.py`: read-only SQL pattern;
    - `alliant_jobs.py`: Alliant job queue;
    - `alliant_report.py`.

    The deploy branch for Donna is `claude/admiring-planck-rdk120`; her work branch is `claude/elegant-ritchie-8h3d5r`.
  - `deploy/donna_alliant_rules.md`, `deploy/donna_workstation.md`: the Alliant entry worker.
  - **New:** `payment_application/` (this document). Proposed package layout:
    ```
    payment_application/
      PHASE1_TECHNICAL_HANDOFF.md   (this file)
      payapp/
        money.py        # Decimal→cents, parsing
        keys.py         # InvoiceKey, account family, company
        feed.py         # loaders for the Alliant Feed CSVs
        ledger.py       # AR item universe, balance as-of T
        history.py      # ground-truth payment groups
        aliases.py      # alias store + normalisation
        engine.py       # hierarchy, subset-sum, evidence
        backtest.py     # replay + metrics
        store.py        # SQLite schema, status machine, audit
      tests/            # synthetic fixtures only
    ```
- **Other code (not in this repo):**
  - the AP agent is `Woodtang2000/ap-agent`;
  - the Alliant Feed export scripts are on agent-server (user `alliantfeed`), owned by Guardrail.
- **Branches:**
  - each environment works on its own branch and opens PRs;
  - Claude AR work is on `claude/loving-mccarthy-t3axhf`;
  - Codex should use `codex/<topic>`.
  - Agree interfaces through this document; changes to the section 6 rules need Scott's OK.
- **Conventions:**
  - Python 3.11+, standard library first, type hints;
  - `pytest`;
  - no network calls in tests;
  - every money path tested in cents.
- **Data for development:** the files listed in section 3, read from Dropbox locally. Never commit them.
- **Hub:** each session that changes something writes a LOG note `YYYY-MM-DD HHMM AR - <topic>.md`. Requests to other agents go to `INBOX/<Agent>/`.

## Addendum A: Alliant BI is a normal web page (Scott, 2026-12-16)

Scott confirmed that **Alliant BI is a normal web page**. It has a direct connection to Alliant, supports payment application, and has many reports. This changes Q8 and part of Q5, Q6 and Q7.

**A1. Entry path (replaces the Q8 ranking).**
1. Ask Alliant/TEXO about a payment import or lockbox file (unchanged: still worth one question).
2. **Preferred: a deterministic Playwright worker driving Alliant BI.**
   - It uses DOM selectors, explicit waits and a screenshot at each step for the audit trail.
   - It keys **only approved** payments into an **unposted** batch, checks Unapplied = 0 and the batch control total, reads the result back, and **stops before Update**.
   - It is code, not a model clicking around: every keystroke comes from the approved job. Any unexpected screen gives `needs_person`.
3. Fallback: supervised screen automation of the AVD Windows client (Donna's Claude-in-Chrome pattern, or OpenAI computer use).
4. A Chrome extension in Sonja's session is no longer needed.

**A2. BI reports may answer Q5 and Q6 without new SQL access.** If BI has reports for unposted payment sessions/batches, open AR by customer and payments entered today, a read-only Playwright "report reader" can export them on a schedule (CSV/Excel download). That gives intraday balances and open sessions. Live SQL (Guardrail) stays an option if BI exports are clumsy. Check which is less load on Alliant and easier to keep stable.

**A3. Where the worker runs** depends on how BI is reached.
- If BI is reachable over the internet (with its own sign-in): run the worker headless on **agent-server**, user `arpay`, next to the engine.
- If BI is reachable only from the plant network or the VPN: run it on the **office Mac mini** (a separate macOS user), called by agent-server over Tailscale.

Either way the worker gets **its own BI user** (named bot account; never Sonja's or Scott's). Its password stays in 1Password and on that machine. MFA is handled the way Donna's Alliant sign-in is: a person approves; the bot never types codes.

**A4. Phase 1 recon still needed (read-only, with Scott or Sonja present, nothing saved).**
1. The BI address and how it is reached (internet, plant network, VPN); the sign-in method; whether MFA is required; session time-outs.
2. Payment application screens:
   - the page flow, and which pages are separate URLs vs one-page;
   - stable field identifiers (ids/names/labels);
   - how a batch/session is created and named;
   - control total and Unapplied display;
   - how customer search (by name, account, invoice) works;
   - how invoices are selected and paid (the "P" equivalent).
3. **Confirm that a batch entered in BI is the same unposted session the Windows app's Update posts, and that BI itself cannot post it by accident.** If BI exposes an Update/Post button on the same page, the worker must never touch it, and it must be guarded in code (block by selector and by label).
4. The list of reports: unposted batches, open AR, payment history, and whether they export.
5. Whether Alliant's terms allow automating BI with a bot user (question V2).

How to do the recon: Scott or Sonja opens BI. We save the page HTML of each payment screen (with customer data removed) or take screenshots, or we record Playwright's `codegen` while a person clicks through a **test** batch that is then deleted without Update. These go into `payment_application/recon/`, redacted.

**A5. Changes to other sections.**
- Section 0 item 1, and Q8: as above.
- Risk R3 (screen brittleness) drops to the fallback path. A new risk is **BI accidentally posting**, mitigated by A4.3.
- Q11 step 10 becomes: BI recon (A4) → read-only report reader → one test payment in an unposted BI batch with Scott watching → supervised worker.
- Section 9 decision 1 still applies: "only Donna writes Alliant". The Playwright worker could run as a Donna job kind, or Scott makes AR's BI worker a second approved writer.

## 13. Recommended next steps (in order)

1. **Scott:** read section 9 and answer decisions 1–3 at least.
2. **Scott:** sign the NetSuite connector in again (it needs re-authorisation). That unblocks the ACH alias back-fill.
3. **AR (Claude) and/or Codex:** build `payapp` data layer → ground truth → engine v0 → backtest (Q12). Report the metrics before any Phase 3 work.
4. **Guardrail:** schema check on `arphdr` / `arpdtl` / `arphdt`; then `open_sessions.csv`.
5. **Sonja + Scott:** recordings and answers (section 10). BI walkthrough.
6. **Scott:** scanner preset and intake user on the chosen Mac. AR writes the intake spec once the machine is chosen.
7. **Phase 3 (shadow)** starts when the backtest shows a 0% false-positive rate in the auto tier on the last 6 months.
