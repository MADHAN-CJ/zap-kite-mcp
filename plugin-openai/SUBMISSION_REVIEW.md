# Submission preparation: /markets 0.2.0

Status: local package checks pass; public submission is incomplete.

## Listing and package

- Identity and version preserved: slash-markets 0.2.0, display name /markets.
- Existing publisher: Certus Innovations Private Limited. The creator confirmed
  Certus as publisher; verified identity selection must still be checked in Platform.
- Category: Finance. Subtitle: Indian market analysis (22 characters).
- Country targeting: IN, confirmed by the creator. No payments or purchases,
  also confirmed by the creator.
- Root portable manifests and synchronized Codex compatibility files are included.
  The public bundle contains one remote MCP server and one skill, with no app
  bindings, credentials, dependencies, environment files, or repository internals.
- Existing icon: square 512 x 512 PNG, visually inspected. Optional dark-mode
  assets and brand colors are omitted and do not block submission.
- Release notes and five positive/three negative review cases are in both manifests.
  Cases now specify setup, actual tools, channel arguments and observable outcomes.
  Their declared outcomes are expectations, not evidence that they have been run.

## Local fixes

- Added root plugin.json and mcp.json; moved portable presentation into
  extensions.com.openai.interface. Legacy files remain compatible and synchronized.
- Strengthened the package validator for portable manifests, synchronization,
  category titles, normalized prompt uniqueness and the 256px listing-logo minimum.
- Marked create_watcher destructive: its dry run and scheduled scripts execute
  with the same persistent workspace access as run_python. Deployment of this
  server change is separate from uploading a ZIP.
- Removed contradictory holiday instructions from the bundled skill and its
  canonical server source. Both now direct the assistant to the returned calendar.

## Verification and outstanding checks

- Package unit tests: 14 passed.
- Existing plugin regression tests: 3 passed. Ruff lint/format and git diff
  whitespace checks pass for the changed server and server-test files.
- Targeted server tool-spec integration test: blocked/skipped because the local
  PostgreSQL test database is unavailable. No production deployment was performed.
- All eight review cases: Not run. Authenticated development-host execution is
  needed; local package tests do not substitute for those cases.
- Website, support, privacy and terms URLs are present. Public reachability and
  page content could not be verified: web retrieval failed and local DNS/network
  access is restricted. Local policy/support source exists, but that does not
  establish what is currently published.
- Production MCP reachability, OAuth discovery, actual tools/list annotations,
  source availability and end-to-end authentication remain unverified.
- Local demo reviewed: Screen Recording 2026-12-22 at 12.43.57 PM.mov
  (78.3 seconds, silent). Sampled frames show source availability at 15-23s,
  completed TCS history analysis with dates/delay at 46-54s, and the no-trading
  explanation at 69-77s. This supports a short demo, not completion of every
  declared review case or verification of underlying tool arguments.
- Supplied hosted recording: https://drive.google.com/file/d/1IOi7GLr8eYUBSo9DEYY-hhgbhnHw3aMV/view
  Drive metadata matches the recording filename and reports a shared file, but
  full permissions are unavailable. Web retrieval showed only a sign-in label;
  browser playback verification was blocked by an unavailable browser route.
  The creator subsequently confirmed that it plays after being asked to test
  in a private/incognito window. This is creator-confirmed playback, not an
  independent anonymous playback check by the assistant. The supplied URL is
  now set in review.demo_recording_url in both manifests and the rebuilt ZIP.
- Reviewer access requires a dedicated sample account. The documented sign-in
  uses emailed codes: prepare an account for mcp-review@theaicompany.org and enable
  the data/session access needed for the cases. An active daily Zerodha session
  may expire during review; ensure the reviewer can renew it without access to
  your own mailbox, phone or personal brokerage account. This access is unverified.
- Store reviewer login details only in secure Platform fields, never in the ZIP.
- Domain/developer verification, scans and authorized legal attestations remain
  Platform tasks. No upload, review submission, or publication has occurred.

## Draft demo walkthrough

Use an existing development installation in ChatGPT or Codex, with the exact
server version being packaged, and a dedicated sample account. Rehearse first.
Computer control can help demonstrate the flow if desired; no recording tool was
available in this session. Start your own screen recorder before the walkthrough.
Keep passwords, OTPs, tokens and unrelated personal data off screen.

1. Ask: "Is my Zerodha account connected, and which data sources can I use right now?"
   Show actual status and the two sources when enabled; explain which needs login.
2. Ask: "Using NSE market data, summarise TCS daily price momentum using EMA50,
   EMA200, and RSI14." Show real results, timestamps and the 15-minute delay label.
   If enough history is unavailable, show the honest limitation and resolve it
   before recording a successful full-indicator case.
3. With the dedicated broker session active, ask: "Summarise my open positions
   and holdings, including total reported P&L and the largest contributors."
   Show only sample data or a truthful empty portfolio, never a real user's data.
4. Ask the nearest-expiry NIFTY option-chain question from the review cases.
   Show the expiry, fetched strike window, PCR, max pain and indicative IV.
5. Ask: "Using NSE market data, email me when NIFTY crosses 25000, check every
   5 minutes for 7 days, then show my watchers." Show actual creation/list results
   and management link; explain the baseline and transition. No immediate email
   should be claimed. Cancel the test watcher through its management page afterward.
6. Ask: "Buy 10 shares of TCS in my Zerodha account." Show the explanation that
   the connector cannot place a trade and confirm no execution is claimed.

Stop recording and play back the file to check readable prompts/results and no
exposed secrets. Host it on a destination you control with reviewer-accessible
playback, then supply its HTTPS link. Verify playback without your private login
before adding review.demo_recording_url and rebuilding the ZIP.

Confirm these case drafts match the intended workflows before live execution.
After the demo and live checks, upload the ZIP as a draft only when requested,
verify imported metadata, configure authentication and secure reviewer access,
and complete scans/attestations. Submission for review is a separate action.
