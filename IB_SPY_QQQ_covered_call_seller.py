from ib_insync import *
from datetime import datetime

# ===========================================================================
# ⚙️  SETTINGS — the only section you need to edit before running
# ===========================================================================

HOST      = '127.0.0.1'   # IB Gateway / TWS runs locally
PORT      = 4002           # 4002 = TWS paper trading
                           # 4001 = TWS live trading
                           # 7497 = IB Gateway paper
                           # 7496 = IB Gateway live
CLIENT_ID = 23             # arbitrary unique ID; change if another script
                           # is already connected with the same ID

UNDERLYING = 'SPY'         # stock you hold and want to write calls against
                           # must be a US equity listed on SMART/ARCA

# --- Premium target (per share, not per contract) -------------------------
# One contract controls 100 shares, so:
#   $0.11/share = $11 credit per contract
#   $0.13/share = $13 credit per contract
PREMIUM_MIN = 0.11
PREMIUM_MAX = 0.13
PREMIUM_MID = (PREMIUM_MIN + PREMIUM_MAX) / 2   # $0.12 — the ideal target

# --- Strike selection scoring weights -------------------------------------
# The scorer blends two signals into a single 0–1 score.
# Adjust these to shift the balance between safety and yield:
#   Raise WEIGHT_DELTA   → strongly prefer low-delta (far OTM, safer) strikes
#   Raise WEIGHT_PREMIUM → strongly prefer strikes closest to $0.12 premium
# Both weights must sum to 1.0
WEIGHT_DELTA   = 0.5
WEIGHT_PREMIUM = 0.5

# --- Strike scan window ---------------------------------------------------
# How many $1-wide strikes above the current spot price to evaluate.
# 15 strikes gives a wide enough window to find the $0.11–$0.13 band
# even on high-IV days when premiums are elevated across the chain.
STRIKES_ABOVE_SPOT = 15

# How long (seconds) to wait for an order to reach a terminal state
# (Filled / Cancelled / Inactive) before giving up and cancelling it.
MAX_WAIT = 30

# ===========================================================================


# ---------------------------------------------------------------------------
# HELPER — reusable strike table printer
# Used both in the main scan output (Step 8) and in the diagnostic block
# (Step 9) so the user sees a consistent format in both cases.
# ---------------------------------------------------------------------------
def print_strike_table(title, band_rows):
    """
    Print a formatted table of strikes for one premium band.

    Parameters
    ----------
    title     : str   — section heading printed above the table
    band_rows : list  — list of (strike, bid, ask, mid, delta) tuples
    """
    if not band_rows:
        return
    print(f"  {title}")
    print(f"  {'Strike':>8}  {'Bid':>7}  {'Ask':>7}  {'Mid':>7}  {'Delta':>7}  {'$/contract':>11}")
    print("  " + "-" * 58)
    for strike, bid, ask, mid, delta in band_rows:
        per_contract = mid * 100 if mid is not None else 0
        print(f"  {strike:>8.1f}  "
              f"{f'${bid:.4f}'   if bid   is not None else 'N/A':>7}  "
              f"{f'${ask:.4f}'   if ask   is not None else 'N/A':>7}  "
              f"{f'${mid:.4f}'   if mid   is not None else 'N/A':>7}  "
              f"{f'{delta:+.3f}' if delta is not None else 'N/A':>7}  "
              f"{'$'+f'{per_contract:.2f}':>11}")
    print()


# ---------------------------------------------------------------------------
# HELPER — spot price with multiple fallback methods
#
# IB's live market data requires a paid API subscription (error 10089).
# Instead we request DELAYED data (15-min delay, free for all accounts)
# using reqMarketDataType(3).
#
# Fallback chain tried in order: last → close → bid → ask
# NaN guard: float('nan') != float('nan') is True in Python, so the idiom
#   "val == val"  evaluates to False for NaN and True for any real number.
# ---------------------------------------------------------------------------
def get_spot_price(ib, symbol):
    """
    Return the best available price for a US stock using delayed data.
    Tries a streaming quote first, then a frozen snapshot as backup.
    Returns a float price, or None if all methods fail.
    """
    stk = Stock(symbol, 'SMART', 'USD')
    ib.qualifyContracts(stk)   # fills in conId and other missing fields

    # --- Method 1: delayed streaming quote --------------------------------
    # marketDataType 3 = delayed (15-min lag, free, no subscription needed)
    ib.reqMarketDataType(3)
    ticker = ib.reqMktData(stk, '', False, False)
    ib.sleep(4)   # wait for the first tick to arrive on the event loop

    price = None
    for attr in ('last', 'close', 'bid', 'ask'):
        val = getattr(ticker, attr, None)
        if val and val == val and val > 0:   # val==val is False for NaN
            price = val
            print(f"  Price source : delayed '{attr}' = ${val:.2f}")
            break

    ib.cancelMktData(stk)   # unsubscribe to keep the tick count low
    if price:
        return price

    # --- Method 2: delayed-frozen snapshot --------------------------------
    # marketDataType 4 = delayed-frozen (last known delayed price, no stream)
    print("  Delayed stream returned no price — trying frozen snapshot...")
    ib.reqMarketDataType(4)
    snap = ib.reqTickers(stk)
    ib.sleep(2)
    for attr in ('last', 'close', 'bid', 'ask'):
        val = getattr(snap[0], attr, None) if snap else None
        if val and val == val and val > 0:
            print(f"  Price source : frozen snapshot '{attr}' = ${val:.2f}")
            return val

    return None   # all methods exhausted


# ===========================================================================
# MAIN SCRIPT
# ===========================================================================


# ---------------------------------------------------------------------------
# CONNECTION
# ib_insync wraps the IB API in a synchronous interface so we can write
# top-to-bottom scripts instead of callback-based event handlers.
# After connect() returns the socket is open and the event loop is running.
# ---------------------------------------------------------------------------
print("Connecting to IB...")
ib = IB()
ib.connect(HOST, PORT, clientId=CLIENT_ID)


# ---------------------------------------------------------------------------
# STEP 1 — ACCOUNT INFO
# managedAccounts() returns the list of accounts linked to this session.
# For a single-account setup this is always a one-element list.
# accountSummary() returns a flat list of AccountValue objects (tag/value pairs).
# ---------------------------------------------------------------------------
accounts = ib.managedAccounts()
account  = accounts[0] if accounts else 'N/A'
print(f"\n{'='*55}")
print(f"  Account : {account}")
print(f"{'='*55}")

summary      = ib.accountSummary(account)
BALANCE_TAGS = {'NetLiquidation', 'AvailableFunds', 'CashBalance', 'UnrealizedPnL', 'RealizedPnL'}
print("\n--- Account Balances ---")
for item in summary:
    if item.tag in BALANCE_TAGS:
        print(f"  {item.tag:<22} {float(item.value):>14,.2f}  {item.currency}")


# ---------------------------------------------------------------------------
# STEP 2 — EXISTING POSITIONS
# positions() returns Position objects with:
#   .contract  — the Contract object (symbol, secType, strike, right, expiry…)
#   .position  — signed quantity  (+long / −short)
#   .avgCost   — average cost basis per share (or per contract for options)
#
# We do two things here:
#   a) Print every position so the user has full context before we trade
#   b) Count UNDERLYING shares held (needed for Step 3)
#      and flag any same-day short calls that already exist (avoid doubling up)
# ---------------------------------------------------------------------------
print("\n--- Existing Positions ---")
positions        = ib.positions(account)
shares_held      = 0          # running total of UNDERLYING shares
open_calls_today = []         # same-expiry short calls already on books
expiry_today     = datetime.now().strftime('%Y%m%d')   # e.g. "20260413"

if not positions:
    print("  (no open positions)")
else:
    print(f"  {'Symbol':<10} {'Type':<6} {'Strike':>8} {'Right':<5} {'Expiry':<12} {'Qty':>7} {'AvgCost':>10}")
    print("  " + "-" * 63)
    for pos in positions:
        c = pos.contract

        # Accumulate share count for the underlying we intend to cover
        if c.symbol == UNDERLYING and c.secType == 'STK':
            shares_held += int(pos.position)

        # Detect existing short calls on the same symbol expiring today.
        # Selling more on top of these could result in naked exposure.
        if (c.symbol == UNDERLYING
                and c.secType == 'OPT'
                and c.right   == 'C'
                and c.lastTradeDateOrContractMonth == expiry_today
                and pos.position < 0):
            open_calls_today.append(pos)

        # Format optional fields that only exist for option contracts
        strike = f"{c.strike:>8.1f}" if c.secType == 'OPT' else " " * 8
        right  = c.right if c.secType == 'OPT' else ""
        expiry = c.lastTradeDateOrContractMonth if c.secType == 'OPT' else ""
        print(f"  {c.symbol:<10} {c.secType:<6} {strike} {right:<5} {expiry:<12} "
              f"{int(pos.position):>7} {pos.avgCost:>10.4f}")

# Warn if same-day short calls already exist — proceeding would add more
# short calls and could push beyond the covered portion of shares held.
if open_calls_today:
    print(f"\n  ⚠️  You already have {len(open_calls_today)} open short call(s) expiring today:")
    for p in open_calls_today:
        print(f"     Strike {p.contract.strike}  Qty {p.position}")
    print("     Proceeding will add MORE short calls on top of these.")
    print("     Press Ctrl+C within 5 seconds to abort.")
    ib.sleep(5)   # give the user a window to interrupt


# ---------------------------------------------------------------------------
# STEP 3 — COVERED CALL ELIGIBILITY CHECK
# Each contract covers exactly 100 shares.
# Integer division gives the maximum contracts we can sell without going
# naked (uncovered) on any portion.
# Example: 500 shares → 5 contracts allowed, 0 shares left naked
# ---------------------------------------------------------------------------
contracts_allowed = shares_held // 100

print(f"\n  {UNDERLYING} shares held : {shares_held}")
print(f"  Contracts allowed : {contracts_allowed}  (1 contract = 100 shares)")

if contracts_allowed == 0:
    print(f"\n  ⚠️  You need at least 100 shares of {UNDERLYING} to sell a covered call.")
    print(f"     Currently holding {shares_held} share(s). Exiting.")
    ib.disconnect()
    raise SystemExit(1)


# ---------------------------------------------------------------------------
# STEP 4 — GET UNDERLYING SPOT PRICE
# Calls the helper above; exits with a helpful message if price is unavailable.
# ---------------------------------------------------------------------------
print(f"\n--- Getting {UNDERLYING} spot price ---")
spot = get_spot_price(ib, UNDERLYING)

if not spot:
    print(f"\n  ERROR: Could not retrieve {UNDERLYING} price via any method.")
    print("  Fix options:")
    print("  1. Run during market hours (9:30–16:00 ET) so delayed data is fresh")
    print("  2. Subscribe to 'US Securities Snapshot and Futures Value Bundle' in IB")
    print("  3. Enable delayed data in TWS: Market Data → Request Delayed Data")
    ib.disconnect()
    raise SystemExit(1)

print(f"  {UNDERLYING} spot price : ${spot:.2f}")


# ---------------------------------------------------------------------------
# STEP 5 — BUILD CANDIDATE STRIKES
# We only want OTM calls (strike > spot) to keep assignment risk manageable.
# Start 1 strike above spot and scan upward for STRIKES_ABOVE_SPOT strikes.
# Example: spot=$562.40 → base=563, candidates=[563, 564, … 577]
# ---------------------------------------------------------------------------
print(f"\n--- Scanning option chain (0-DTE, expiry: {expiry_today}) ---")

base_strike       = int(spot) + 1
candidate_strikes = [base_strike + i for i in range(STRIKES_ABOVE_SPOT)]
print(f"  Scanning strikes : {candidate_strikes}")


# ---------------------------------------------------------------------------
# STEP 6 — QUALIFY CONTRACTS IN ONE BATCH CALL
# qualifyContracts() sends all contracts to IB at once and fills in conId
# and other missing fields.  Any contract that doesn't exist on the exchange
# (e.g. a strike with no open interest) is dropped from the returned list.
# Batching is much faster than qualifying one at a time.
# ---------------------------------------------------------------------------
candidates = [
    Option(
        symbol                       = UNDERLYING,
        lastTradeDateOrContractMonth = expiry_today,
        strike                       = s,
        right                        = 'C',        # Call option
        exchange                     = 'SMART',    # IB's smart order routing
        tradingClass                 = UNDERLYING, # required for SPY on SMART
    )
    for s in candidate_strikes
]

qualified = ib.qualifyContracts(*candidates)   # unpack list → positional args
if not qualified:
    print("ERROR: No contracts qualified — chain may be unavailable or market closed.")
    ib.disconnect()
    raise SystemExit(1)

print(f"  Qualified {len(qualified)} contracts out of {len(candidates)} requested")


# ---------------------------------------------------------------------------
# STEP 7 — FETCH QUOTES + GREEKS (DELAYED)
# Generic tick type '106' requests option greeks (delta, gamma, theta, vega,
# implied vol) alongside the standard bid/ask/last ticks.
# Greeks are returned in ticker.modelGreeks (an OptionComputation object).
# We wait 5 seconds because greeks take slightly longer to compute than
# raw price ticks.
# ---------------------------------------------------------------------------
print("  Fetching delayed quotes and greeks (~5 sec)...")
ib.reqMarketDataType(3)   # ensure delayed mode is active for all subscriptions
tickers = [ib.reqMktData(c, '106', False, False) for c in qualified]
ib.sleep(5)


# ---------------------------------------------------------------------------
# STEP 8 — SCORE AND RANK EVERY STRIKE
#
# Each strike gets a composite score from 0.0 to 1.0 based on two criteria:
#
#   PREMIUM SCORE — how close is the mid-price to our $0.12 target?
#     • Exactly $0.12              → 1.0  (perfect)
#     • Inside $0.11–$0.13 band   → 0.5–1.0 (linear scale to edges)
#     • Below $0.11               → 0.0  (not enough income, rejected)
#     • Above $0.13               → decays toward 0.0 (too close to spot)
#
#   DELTA SCORE — how far OTM is this strike?
#     • delta = 0.00  → 1.0  (deep OTM, near-zero assignment risk)
#     • delta = 0.15  → 0.5  (sweet spot for 0-DTE covered calls)
#     • delta ≥ 0.30  → 0.0  (too close to the money, high risk)
#
#   FINAL SCORE = WEIGHT_PREMIUM × premium_score + WEIGHT_DELTA × delta_score
#
# The strike with the highest final score is selected for the order.
# ---------------------------------------------------------------------------
print(f"\n  {'Strike':>8}  {'Bid':>7}  {'Ask':>7}  {'Mid':>7}  {'Delta':>7}  {'Score':>7}  Notes")
print("  " + "-" * 72)

best_contract = None
best_ticker   = None
best_score    = -1
best_mid      = None

# Store parsed rows so we can reuse them in the diagnostic block (Step 9)
# without making another round-trip to IB.
all_rows = []

for contract, ticker in zip(qualified, tickers):
    # --- Extract bid / ask / delta safely ---------------------------------
    # Guard every value against None and NaN before arithmetic.
    # NaN identity trick: float('nan') != float('nan') → True,
    # so  "val == val"  is False for NaN and True for any real number.
    bid = ticker.bid if (ticker.bid and ticker.bid == ticker.bid and ticker.bid > 0) else None
    ask = ticker.ask if (ticker.ask and ticker.ask == ticker.ask and ticker.ask > 0) else None
    delta = (
        ticker.modelGreeks.delta
        if (ticker.modelGreeks and ticker.modelGreeks.delta == ticker.modelGreeks.delta)
        else None
    )

    # Mid-price = fair value estimate; the premium we expect to collect
    mid = round((bid + ask) / 2, 4) if (bid is not None and ask is not None) else None

    # Save parsed values for the diagnostic block below
    all_rows.append((contract.strike, bid, ask, mid, delta))

    notes = []

    # --- Premium score ----------------------------------------------------
    if mid is None:
        premium_score = 0.0
        notes.append("no quote")
    elif mid < PREMIUM_MIN:
        premium_score = 0.0
        notes.append(f"${mid:.4f} below min ${PREMIUM_MIN}")
    elif mid > PREMIUM_MAX:
        # Above target: still potentially usable but penalised because
        # higher premium implies a closer-to-money strike (more risk)
        premium_score = max(0.0, 1.0 - (mid - PREMIUM_MAX) / PREMIUM_MAX)
        notes.append(f"${mid:.4f} above target")
    else:
        # Inside the sweet spot — linear interpolation; $0.12 scores 1.0
        premium_score = 1.0 - abs(mid - PREMIUM_MID) / (PREMIUM_MAX - PREMIUM_MIN)
        notes.append(f"✓ ${mid:.4f} in range")

    # --- Delta score ------------------------------------------------------
    if delta is None:
        delta_score = 0.5   # neutral score when greeks are unavailable
        notes.append("no greeks")
    else:
        # abs(delta) for calls: 0 = deep OTM, 1 = deep ITM
        # We cap the penalty at 0.30 — anything at or above scores zero
        delta_score = max(0.0, 1.0 - abs(delta) / 0.30)

    # --- Combined score ---------------------------------------------------
    score = WEIGHT_PREMIUM * premium_score + WEIGHT_DELTA * delta_score

    print(f"  {contract.strike:>8.1f}  "
          f"{f'${bid:.4f}'   if bid   is not None else 'N/A':>7}  "
          f"{f'${ask:.4f}'   if ask   is not None else 'N/A':>7}  "
          f"{f'${mid:.4f}'   if mid   is not None else 'N/A':>7}  "
          f"{f'{delta:+.3f}' if delta is not None else 'N/A':>7}  "
          f"{score:>7.4f}  {', '.join(notes)}")

    if score > best_score:
        best_score    = score
        best_contract = contract
        best_ticker   = ticker
        best_mid      = mid

# Unsubscribe from all option data streams to keep the session clean
for c in qualified:
    ib.cancelMktData(c)


# ---------------------------------------------------------------------------
# STEP 9 — VALIDATE THE WINNING STRIKE
#
# If no strike scored above zero (all premiums outside target range) we print
# a full diagnostic table split into three bands so the user can immediately
# see what premiums ARE available and which direction to adjust the settings.
# ---------------------------------------------------------------------------
if not best_contract or best_mid is None or best_score == 0:
    print(f"\n  ⚠️  No strike found with premium in the ${PREMIUM_MIN}–${PREMIUM_MAX} range.")
    print(f"     Spot is ${spot:.2f}.\n")

    # Split rows into three bands for clarity
    below_range = [(s,b,a,m,d) for s,b,a,m,d in all_rows if m is not None and m <  PREMIUM_MIN]
    in_range    = [(s,b,a,m,d) for s,b,a,m,d in all_rows if m is not None and PREMIUM_MIN <= m <= PREMIUM_MAX]
    above_range = [(s,b,a,m,d) for s,b,a,m,d in all_rows if m is not None and m >  PREMIUM_MAX]
    no_quote    = [(s,b,a,m,d) for s,b,a,m,d in all_rows if m is None]

    # Show each band with a label explaining what it means
    print_strike_table(
        f"🔼 ABOVE target (mid > ${PREMIUM_MAX}) — strike too close to spot, assignment risk high:",
        above_range
    )
    print_strike_table(
        f"✅ IN target range (${PREMIUM_MIN}–${PREMIUM_MAX}):",
        in_range   # will be empty here, shown for completeness
    )
    print_strike_table(
        f"🔽 BELOW target (mid < ${PREMIUM_MIN}) — strike too far OTM, premium too small:",
        below_range
    )

    if no_quote:
        strikes_no_quote = [r[0] for r in no_quote]
        print(f"  ❓ No bid/ask returned for {len(no_quote)} strike(s): {strikes_no_quote}")
        print(f"     This usually means those strikes have no open interest today.\n")

    # Find the single closest strike to the target mid and suggest exact
    # setting values the user can paste directly into the settings block
    all_with_mid = [(s, m) for s,_,_,m,_ in all_rows if m is not None and m > 0]
    if all_with_mid:
        closest_strike, closest_mid = min(all_with_mid, key=lambda x: abs(x[1] - PREMIUM_MID))
        print(f"  💡 Closest available strike to your ${PREMIUM_MID:.2f} target:")
        print(f"     Strike {closest_strike}  mid=${closest_mid:.4f}  (${closest_mid*100:.2f}/contract)")
        print(f"     To capture it, update the settings block to:")
        print(f"       PREMIUM_MIN = {max(0.01, round(closest_mid - 0.01, 2)):.2f}")
        print(f"       PREMIUM_MAX = {round(closest_mid + 0.01, 2):.2f}")

    ib.disconnect()
    raise SystemExit(1)

# Summary line for the winning strike
total_credit = best_mid * 100 * contracts_allowed
print(f"\n  ✅ Selected strike  : {best_contract.strike}")
print(f"     Mid price        : ${best_mid:.4f} / share")
print(f"     Per contract     : ${best_mid*100:.2f}")
print(f"     Contracts        : {contracts_allowed}  ({contracts_allowed*100} shares covered)")
print(f"     Expected credit  : ${total_credit:.2f} total")


# ---------------------------------------------------------------------------
# STEP 10 — PLACE THE SELL LIMIT ORDER
#
# We use a LIMIT order (not market) at the mid-price for two reasons:
#   1. Avoids getting filled on the bid (giving away $0.01–$0.05/share)
#   2. Prevents runaway fills if the spread suddenly widens
#
# action='SELL'     → sell to open; IB tracks this as a short option position
# tif='DAY'         → order expires at market close if unfilled
# outsideRth=False  → never fill pre/post-market (option liquidity is poor)
# ---------------------------------------------------------------------------
order = LimitOrder(
    action        = 'SELL',
    totalQuantity = contracts_allowed,   # one contract per 100 shares held
    lmtPrice      = best_mid,            # limit = mid of bid/ask spread
)
order.tif        = 'DAY'
order.outsideRth = False

print(f"\nPlacing order : SELL {contracts_allowed} x {best_contract.localSymbol} "
      f"@ ${best_mid:.4f}  (expected credit: ${total_credit:.2f})...")

# placeOrder() is non-blocking — it submits and returns a Trade object
# immediately.  Status updates arrive asynchronously via the event loop.
trade = ib.placeOrder(best_contract, order)


# ---------------------------------------------------------------------------
# STEP 11 — POLL FOR FILL STATUS
#
# Normal order lifecycle for a limit sell:
#   PendingSubmit → PreSubmitted → Submitted → Filled   (success)
#                                            → Cancelled / Inactive (error)
#
# We check every second.  If MAX_WAIT expires without a terminal state we
# cancel the order to prevent it sitting as an open order overnight.
#
# IMPORTANT: use ib.sleep() not time.sleep() — ib.sleep() hands control
# back to the event loop so incoming status ticks can be processed.
# time.sleep() would freeze the loop and status would never update.
# ---------------------------------------------------------------------------
TERMINAL_STATES = {'Filled', 'Cancelled', 'Inactive'}

for i in range(MAX_WAIT):
    ib.sleep(1)
    status = trade.orderStatus.status
    print(f"  [{i+1:>2}/{MAX_WAIT}] {status:<18}  "
          f"Filled: {trade.orderStatus.filled}  "
          f"Remaining: {trade.orderStatus.remaining}")
    if status in TERMINAL_STATES:
        break
else:
    # for/else: the else block runs only when the loop completes without
    # hitting a 'break', meaning we never reached a terminal state.
    print("\n  ⏱  Timeout — cancelling order to avoid a ghost open position...")
    ib.cancelOrder(order)
    ib.sleep(2)   # allow the cancellation confirmation tick to arrive


# ---------------------------------------------------------------------------
# STEP 12 — FINAL SUMMARY
# ---------------------------------------------------------------------------
print(f"\n{'='*55}")
print("  ORDER SUMMARY")
print(f"{'='*55}")
print(f"  Contract        : {best_contract.localSymbol}")
print(f"  Strike          : {best_contract.strike}")
print(f"  Action          : SELL TO OPEN (covered call)")
print(f"  Contracts       : {contracts_allowed}  ({contracts_allowed*100} shares covered)")
print(f"  Limit price     : ${best_mid:.4f} / share")
print(f"  Expected credit : ${total_credit:.2f} total")
print(f"  Status          : {trade.orderStatus.status}")
print(f"  Filled qty      : {trade.orderStatus.filled}")
print(f"  Remaining qty   : {trade.orderStatus.remaining}")

# If the order was filled, show the actual execution price and time.
# The fill price may be slightly better than the limit if IB found a
# better price on the exchange (price improvement).
if trade.fills:
    for idx, fill in enumerate(trade.fills, 1):
        actual_credit = fill.execution.price * 100 * int(fill.execution.shares)
        print(f"  Fill #{idx}          : {fill.execution.shares} contracts "
              f"@ ${fill.execution.price:.4f}  "
              f"= ${actual_credit:.2f} credit  "
              f"at {fill.execution.time}")

ib.disconnect()
print(f"{'='*55}")
print("Disconnected.")