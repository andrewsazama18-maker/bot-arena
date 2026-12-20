# Bot Arena

Six paper-trading strategies, each starting with $1,000 of fake USD, trade six stocks (SPY, QQQ, AAPL, NVDA, TSLA, MSFT) and three cryptocurrencies (BTC, ETH, SOL) on their own.

- `bot/engine.py` runs every 15 minutes in GitHub Actions, pulls prices (Coinbase for crypto, Yahoo Finance for stocks), lets each strategy trade with a 0.1% fee per fill, and saves `docs/data/state.json`.
- `docs/` is the live dashboard on GitHub Pages. Crypto prices update every few seconds in the browser.

Practice only: no broker, no real money, not financial advice. To reset the contest, delete `docs/data/state.json`.
