# Submission preparation: /markets 0.1.0

Status: local package checks pass; public submission is incomplete.

## Listing and package

- Identity preserved: slash-markets, display name Slash Markets. First public submission
  version set to 0.1.0 at the creator's request.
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
- Corrected the Terms source: Zerodha eligibility applies only to its data
  source; NSE access needs no broker login. Only Zerodha watchers pause when
  that session ends; NSE watchers use delayed data independently. Terms now carry
  their own 22 December 2026 update date. TypeScript and Biome checks pass.
  These web-page changes are local and are not included in the plugin ZIP.

## Verification and outstanding checks

- Package unit tests: 14 passed.
- Existing plugin regression tests: 3 passed. Ruff lint/format and git diff
  whitespace checks pass for the changed server and server-test files.
- Targeted server tool-spec integration test: blocked/skipped because the local
  PostgreSQL test database is unavailable. No production deployment was performed.
- All eight review cases: Not run. Authenticated development-host execution is
  needed; local package tests do not substitute for those cases.
- Website, support, privacy and terms URLs: opened successfully in a Brave
  private window on 22 December 2026. Website identifies the product and Certus;
  support provides contact details; privacy identifies collection, sharing,
  retention and deletion; terms describe service scope, operator and free early
  access. Public content is verified, not legal compliance or every policy claim.
  The published terms still have the older broker requirement and watcher wording.
  The local source has been corrected; the website deployment remains pending.
- Production MCP reachability, OAuth discovery, actual tools/list annotations,
  source availability and end-to-end authentication remain unverified.
- Local demo reviewed: Screen Recording 2026-12-22 at 12.43.57 PM.mov
  (78.3 seconds, silent). Sampled frames show source availability at 15-23s,
  completed TCS history analysis with dates/delay at 46-54s, and the no-trading
  explanation at 69-77s. This supports a short demo, not completion of every
  declared review case or verification of underlying tool arguments.
- Supplied hosted recording: https://drive.google.com/file/d/1IOi7GLr8eYUBSo9DEYY-hhgbhnHw3aMV/view
  Independently opened the Drive viewer in Brave Private without Google sign-in
  on 22 December 2026. The video rendered and advanced to 0:04 of 1:18. This
  confirms anonymous hosted playback in addition to the prior local content
  review. The URL is set in both manifests and the rebuilt ZIP.
- Reviewer access: creator reports a dedicated review account with a fixed
  sign-in code and an already-connected Kite session. The creator will maintain
  that broker connection. Record the actual credentials only in secure Platform
  reviewer-access fields, alongside the OAuth sign-in steps. Account provisioning
  is creator-confirmed. A fresh private window was opened at the Slash sign-in
  form; the creator completed sign-in while confirmation was pending. Subsequent
  web-chat output confirmed the dedicated review account and active Kite session,
  expiring at 06:00 IST on 23 December 2026. The web app reported an INFY quote
  timestamped 13:24:44 IST. Its response remained in a loading state until stopped,
  revealing a partial answer. This is web-app access evidence only; the fixed-code
  login was not independently entered by the assistant, and MCP OAuth linking,
  tools/list and the eight exact host review cases remain unverified. Keep the
  Kite session and required access available throughout review and re-reviews.
- Store reviewer login details only in secure Platform fields, never in the ZIP.
- Domain/developer verification, scans and authorized legal attestations remain
  Platform tasks. No upload, review submission, or publication has occurred.

## Current online blockers

- Opened Platform's Plugins dashboard in the currently signed-in Personal
  organization. Upload is blocked by "Complete identity verification": the
  dashboard requires a verified developer identity before creating/uploading
  a plugin. No existing draft was listed and none was created.
- Opened Business verification for the intended Certus publisher. Platform
  requires a valid payment method set as the default before verification can
  begin. The creator must add the payment method and complete verification for
  the intended company/organization. No payment details or identity documents
  were entered, and no legal attestations were made.
- Attempted the documented production SSH status check; the connection to
  port 22 was denied with "Operation not permitted" by this environment.
  Neither production deployment nor the live watcher annotation was verified.
- MCP OAuth remains outside the current requested work. Exact saved-draft
  review cases and scans remain pending; the Platform identity prerequisite
  currently prevents reaching that draft setup stage.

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

## Additional non-blocking listing findings

- Replaced the generic public display name `/markets` with the existing brand
  `Slash Markets` in both package manifests and the packaged README. The stable
  package identifier remains `slash-markets`; version remains 0.1.0 as requested.
- Retention/disclosure findings remain open. The deployed privacy-policy source
  in slash-kite-eve-agent describes PostHog events, email-linked person profiles,
  AI-generated chat-topic labels, and error reports. Its retention table does
  not cover those categories or email-delivery metadata. Actual configured
  retention, deletion and analytics opt-out behavior need creator confirmation.
- The older policy in zap-kite-mcp still claims no third-party analytics; reconcile
  the policy copies according to the actual service behavior before deployment.
  No new retention promises, consent claims or opt-out controls were invented.
