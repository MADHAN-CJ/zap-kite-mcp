# Slash Markets

Analyse Indian market data and your connected Zerodha account in ChatGPT and Codex.
The submission ZIP contains portable `plugin.json` and `mcp.json`, plus synchronized
Codex compatibility files. Build with `npm run plugin:openai:build`; validate with
`npm run plugin:openai:check` and `npm run plugin:openai:test`. These offline checks
do not complete live connection checks, reviewer access, or public submission.

The `run_python` tool combines reads and calculations on the /markets server and
returns only the printed result. Intermediate candles, chains, and account rows can
stay on the server, keeping complex answers compact.

## Data sources

One connection serves two data sources. The assistant lists the ones available to
you, uses the one you name, and asks when a question could be answered by more than one.

- **Zerodha**: your own account plus live market data. Needs a Zerodha login in the
  account app, renewed each trading day.
- **NSE market data**: NSE stocks, indices and futures, 15 minutes delayed. Works
  without a broker login. No account data, options, BSE or MCX.

## Connect

1. Install /markets and connect its MCP server through OAuth.
2. Sign in to /markets using your email and the code delivered to your inbox.
3. Visit [the account app](https://app.slash.markets), sign in with that same email,
   and connect Zerodha. Renew that broker session each trading day.
4. Ask about your portfolio, market prices, indicators, or option chains, and say which
   data source to use when you have a preference. Ask explicitly to create an email
   watcher when you want scheduled notifications. Step 3 is optional if NSE market data
   is all you need.

Never paste broker credentials or login codes into the conversation. Complete sign-in
on the relevant login page.

## Capabilities and boundaries

- Positions, holdings, funds, orders and trades are read-only broker data. No order
  placement, modification, or cancellation is available.
- Quotes, candles, instrument lookup, indicators, and derived option chains support
  Indian exchanges. Availability depends on market-data entitlements and session status.
- Computed option greeks and implied volatility are indicative. Analytics are not
  investment advice or a guarantee of future performance.
- Python can create, overwrite, or delete your persistent workspace files. This is
  separate from your brokerage account; deleted or overwritten files may not be recoverable.
- Scripts use a bounded read gateway for the chosen data source; arbitrary network
  access is unavailable.
- Watcher creation uses a separate tool and can send scheduled email alerts on either
  source; a watcher on delayed data reacts that much later. The first
  check establishes a baseline; an already-true condition must become false and then
  true to alert. Use the returned management link to pause or cancel a watcher.

[Privacy](https://app.slash.markets/privacy) · [Terms](https://app.slash.markets/terms) ·
[Support](https://app.slash.markets/support)

Operated by Certus Innovations Private Limited. Not affiliated with Zerodha or NSE.
