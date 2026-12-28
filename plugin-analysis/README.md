# slash.markets Analysis

Ask Claude about Indian markets and your own Zerodha portfolio.

slash.markets Analysis looks up data, calculates and explains. It **cannot place, change or cancel
orders, and it cannot move money**. It is for research and education, not investment advice.

## What you can do

- **Your portfolio:** see holdings, positions, funds, and today's orders and trades.
- **Prices and charts:** look up stocks and indices, futures and options, commodities and currency.
- **Analysis:** use indicators such as RSI, MACD and moving averages, and option chains with open
  interest and indicative greeks.
- **Email alerts:** ask for an email when a market condition becomes true. You can pause, resume or
  cancel your alerts in the chat.

## Two data sources

| Source | What it covers | Timing | Needs a Zerodha account? |
| --- | --- | --- | --- |
| Zerodha | Your account, plus NSE, BSE, futures and options, MCX and currency | Live | Yes |
| NSE data | NSE stocks, indices and futures | 15 minutes delayed | No |

## Set up

1. Install the plugin and connect **slash.markets Analysis**. A browser page opens where you sign in with
   your email address and a 6-digit code.
2. On the same page, choose **Read only**, or **Read, and manage my alerts**.
3. To use your Zerodha account, open https://app.slash.markets with the same email address and
   connect Zerodha there. Zerodha ends the connection each morning, so do this again on each day you
   want to use it. Skip this step if NSE data is enough.

## Examples

- "Using my Zerodha account, show my holdings and positions with today's profit or loss."
- "Using Zerodha, show the NIFTY option chain near the current price for the nearest expiry, and
  explain where open interest is highest."
- "Using NSE data, compare the latest prices of RELIANCE, TCS and INFY and today's change in each."
- "Email me if RELIANCE goes above 1,300, using NSE data. Check every 5 minutes for 7 days."

## What the plugin contains

- One connection to `https://mcp-claude.slash.markets/`, run by /markets.
- One short guide that tells Claude how to use the connector's tools.

Nothing in the plugin runs on your computer. It does not read files, settings or saved secrets from
your computer, and it has no install steps, hooks or scripts.

## What is sent and stored

- **Sent:** the Python analysis scripts Claude writes and the details of your alerts go to the
  /markets server. The scripts run there, and only what they print comes back to Claude.
- **Limits:** a script has to use the /markets data library, and can load only a fixed list of
  Python modules for calculating and formatting. It cannot open files, start programs or reach
  other websites. The server refuses a script that tries.
- **Analysis:** each script starts in an empty folder that is deleted when it ends. A copy of the
  script is kept for up to 24 hours to find faults.
- **Zerodha:** you connect Zerodha on the /markets website, never in the chat. The access Zerodha
  gives us is stored encrypted on the /markets server and is never shown to Claude.
- **Alerts:** we store each alert's condition, schedule and history so it can run without you.
  Alerts created through this connection are deleted after you disconnect it. If we are not told that
  you disconnected, this happens when the connection ends, at most 30 days after it was last renewed.

## Help

- Zerodha data is not available: connect Zerodha again at https://app.slash.markets.
- Claude says it cannot change an alert: connect again and choose **Read, and manage my alerts**.
- Anything else: support@slash.markets

[Documentation](https://mcp-claude.slash.markets/docs) ·
[Support](https://app.slash.markets/support) ·
[Privacy policy](https://app.slash.markets/privacy) ·
[Terms](https://app.slash.markets/terms) ·
[Source code](https://github.com/MADHAN-CJ/zap-kite-mcp)

/markets is operated by Certus Innovations Private Limited. It is not affiliated with Zerodha or
Anthropic.
