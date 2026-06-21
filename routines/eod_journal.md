# End-of-Day Journal Routine
*Scheduled: 23:00 UTC daily*

1. Run the journal script:
   ```bash
   python scripts/journal.py
   ```

2. Read the generated journal at `logs/journal_YYYY-MM-DD.md`

3. Append a "Reflections" section answering:
   - What trades worked and why?
   - What trades didn't work — was it bad execution or bad strategy?
   - Did I follow all rules in CLAUDE.md? If not, which ones did I break and why?
   - What would I do differently tomorrow?
   - Any patterns noticed in the market today worth tracking?

4. Review all open perp positions — if any are in profit with a poor R:R remaining, consider closing.

5. Check funding rates — if extreme (>0.1%), note whether open positions are on the paying side.
