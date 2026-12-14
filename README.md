# Wallet signal paper trader

Watches 10 to 20 Solana wallets you've vetted. When 2 or more **independent** wallets buy the same pump.fun coin within 30 minutes, it runs safety checks on the coin and **paper-trades** the signal with realistic fills, fees and delay. You get Telegram alerts, a daily PnL report and a dashboard.

**Paper only.** No private keys, no wallet connection, nothing is ever signed or sent. It only reads public chain data.

## What it does

1. **Watches wallets** over a Helius websocket (with a slow poll as a safety net) and turns each transaction into a buy or sell.
2. **Confluence:** a signal fires when enough independent wallets buy the same coin. Wallets you put in the same `group`, wallets first funded by the same address, and wallets that funded each other count as **one** vote.
3. **Safety filters:** mint authority, freeze authority, top-10 holder share (bonding curve and pool excluded), dev holdings, bundled buys in the first slots, liquidity, and RugCheck. Signals that fail are still paper-traded in a separate "all signals" book, so you can see whether the filters actually help.
4. **Paper engine:** for every signal it opens one position per delay (2s, 10s, 30s) and exit strategy:
   - `mirror`: sell when the first leader wallet sells
   - `tp_sl`: +100% take profit or -40% stop loss
   - `time_stop`: sell after 60 minutes

   Fills come from the coin's real on-chain reserves at the moment of the fill (pump.fun bonding curve, or the PumpSwap pool after graduation), so price impact is exact. Every trade pays the platform fee, your bot's fee and a priority fee. Exits react with the same delay as the entry.
5. **Reports:** net SOL PnL, win rate, average win and loss, max drawdown, and the delay you actually achieved, per delay, strategy and book. Plus PnL credited to each wallet.

## Setup (about 20 minutes)

You need Python 3.11+.

```bash
git clone https://github.com/drewcamp/wallet-signal-paper-trader
cd wallet-signal-paper-trader
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
cp config.example.yaml config.yaml
```

1. **Helius key (free):** sign up at helius.dev, copy the API key into `.env` as `HELIUS_API_KEY`.
2. **Telegram bot (free):** in Telegram, message `@BotFather`, send `/newbot`, copy the token into `.env` as `TELEGRAM_BOT_TOKEN`. Send your new bot any message, then run `python -m paper_trader telegram-chat` and put the number it prints into `.env` as `TELEGRAM_CHAT_ID`.
3. **Wallets:** add your vetted wallets under `wallets:` in `config.yaml`.
4. **Check the wallets:** `python -m paper_trader linked` shows wallets that look like the same operator.
5. **Try a filter:** `python -m paper_trader check <TOKEN_MINT>` runs every safety check on one coin. Useful on its own for manual due diligence.

Run it:

```bash
python -m paper_trader run          # the tracker; leave it running
streamlit run dashboard/app.py      # dashboard at http://localhost:8501
python -m paper_trader report       # scorecard in the terminal
```

## Running it for the 2 to 4 week test

Your laptop sleeping kills the test, so run it on a small VPS (around $5/month: Hetzner, DigitalOcean, Vultr).

```bash
# on a fresh Ubuntu VPS, as root
adduser --disabled-password --gecos "" trader
git clone https://github.com/drewcamp/wallet-signal-paper-trader /opt/paper-trader
cd /opt/paper-trader && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
# copy your .env and config.yaml here, then:
chown -R trader:trader /opt/paper-trader
cp deploy/*.service /etc/systemd/system/
systemctl enable --now paper-trader dashboard
journalctl -u paper-trader -f     # live logs
```

The dashboard listens on localhost only. View it from your computer with `ssh -L 8501:localhost:8501 root@YOUR_VPS_IP`, then open http://localhost:8501.

## Reading the results

- Trust the **30s** rows more than the 2s rows. You are not going to react in 2 seconds by hand.
- Check the **real avg delay** column. If detection is slower than the nominal delay, the fill is recorded at the real time.
- Go-live gate: positive net PnL over **at least 50 signals**, in a delay you can actually hit, in the "passed filters" book. Anything less is noise.
- Paper is the best case. Real trades fail, get sandwiched and land late. Marginal on paper means negative live.

## Costs

- Helius free tier: 1M credits/month, 10 requests/sec. Should cover 20 wallets; upgrade to Developer ($49/month) only if you hit the limit.
- RugCheck public API and Telegram: free.
- VPS: about $5/month.

## Known limits

- Only SOL-quoted pump.fun coins are traded (bonding curve and PumpSwap). Token-to-token swaps are ignored.
- The independence check catches lazy alts (shared funder), not careful operators.
- Bundle detection only looks at the first 3 slots and needs the coin's launch to be within the last 5,000 curve transactions.
- PumpSwap fees use a flat `pool_fee_bps`. Large graduated coins pay less in reality, so this errs on the expensive side.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The tests run the whole pipeline on a fake chain: wallet buys, signal, filters, paper fills, take profit, leader sell, time stop and reports.
