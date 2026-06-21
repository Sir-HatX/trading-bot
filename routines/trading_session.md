# Trading Session Routine
*Scheduled: 08:15 UTC daily*

1. Read today's research report at `logs/research_YYYY-MM-DD.md`
2. Review open positions with:
   ```bash
   python scripts/trade_spot.py list
   python scripts/trade_perp.py list
   ```
3. Apply the Decision Framework from CLAUDE.md — evaluate each watchlist symbol against all 5 criteria
4. For any symbol meeting 3+ criteria:
   - State the setup clearly (entry reason, stop-loss level, target, R:R ratio)
   - Confirm it fits within portfolio risk limits
   - Place the order using the appropriate trade script
5. After any trades: log your reasoning in `logs/trades/reasoning_YYYY-MM-DD.md`

Do not trade if:
- USDT reserve would drop below 20%
- More than 3 positions are already open
- Daily drawdown has reached 5%
