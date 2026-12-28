---
name: indian-market-analysis
description: Answer questions about Indian markets and the user's own Zerodha portfolio with the slash.markets Analysis connector. Use for NSE and BSE stocks and indices, futures and options, MCX commodities, currency, indicators, option chains, holdings, positions, funds, and email alerts on a market condition.
---

# Indian market analysis

The slash.markets Analysis connector reads market data and the user's own Zerodha account. It cannot
place, change or cancel orders, and it cannot move money.

## Tools

| Tool | What it does | Changes anything? |
| --- | --- | --- |
| `list_data_channels` | Shows the data sources the user can use now | No |
| `get_data_source_guide` | Function reference and examples for one data source | No |
| `analyze_markets` | Runs a market analysis script on /markets data and returns what it prints | No |
| `auth_status` | Shows whether the user's Zerodha account is connected | No |
| `list_watchers` | Lists the user's alerts | No |
| `create_watcher` | Creates an email alert | Yes, it can send emails to the user |
| `pause_watcher`, `resume_watcher` | Pauses an alert, or starts it again | Yes, can be undone |
| `cancel_watcher` | Ends an alert | Yes, cannot be undone |

## Answering a question

1. Call `list_data_channels` to see which sources are available.
2. Choose the source:
   - `kite` is the user's own Zerodha account with live prices. It covers NSE, BSE, futures and
     options, MCX and currency. Questions about holdings, positions, funds, orders or trades need it.
   - `nse` is NSE stocks, indices and futures, 15 minutes delayed. It works without Zerodha. It has
     no account data, options, BSE or MCX.
   - If the user named a source, use that one. If both could answer and the user has not said
     which, ask once and keep the answer for the rest of the conversation.
3. Read `get_data_source_guide` for that source once, to get the exact function names.
4. Write one complete Python script and run it with `analyze_markets`. Fetch and calculate in the
   same script, because nothing is saved between scripts. A script can run for up to 50 seconds. It has to use the
   library of the chosen source; the guide lists the few other modules that load.
5. Print only the result: a few numbers or a short table, not full candle lists or option chains.

## Alerts

- Create, pause, resume or cancel an alert only when the user asks for it.
- After creating one, say what it watches, how often it checks and when it ends.
- The first check sets the starting point and sends no email. An email is sent when the condition
  later becomes true. Alerts can be delayed.
- If the user connected as read only, alert changes are refused. The refusal explains how the
  user can allow them.

## Writing the answer

- Report numbers exactly as returned, with the source, the time in IST and any delay. Never fill in
  a missing number.
- Implied volatility and greeks are calculated by /markets, so call them indicative.
- This is analysis, not investment advice. Describe what the data shows. Do not predict prices or
  tell the user what to buy or sell.
- If the user asks to trade, say that /markets cannot do it and that they place their own orders
  with their broker.
