"""Automatic roll policy and scheduled entry points. No broker or storage writes."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, call

import numpy as np
import pandas as pd
import pytest

from syscore.constants import failure, success
from syscore.exceptions import missingData, missingFile
from sysobjects.contract_dates_and_expiries import contractDate, expiryDate
from sysobjects.futures_per_contract_prices import futuresContractPrices
from sysobjects.multiple_prices import futuresMultiplePrices
from sysobjects.production.roll_state import (
    RollState,
    default_state,
    no_open_state,
    roll_adj_state,
)
from sysobjects.rolls import contractDateWithRollParameters, rollParameters
from sysproduction import interactive_update_roll_status as scheduled
from sysproduction.linux.scripts import run_auto_roll_expired as expired
from sysproduction.reporting.data import rolls


INSTRUMENT = "CRUDE_W_micro"
OLD, TARGET, NEXT, OLD_CARRY = "20270100", "20270200", "20270300", "20261200"
TODAY = date(2026, 12, 2)
TAIL = "2026-12-02 14:00"
EARLIER = "2026-12-01 14:00"


PARAMS = SimpleNamespace(near_expiry_days=10)


def bars(*observations):
    times = pd.DatetimeIndex([time for time, _, _ in observations])
    prices = np.array([price for _, price, _ in observations], dtype=float)
    volume = np.array([qty for _, _, qty in observations], dtype=float)
    return futuresContractPrices(
        pd.DataFrame(
            {
                "OPEN": prices,
                "HIGH": prices,
                "LOW": prices,
                "FINAL": prices,
                "VOLUME": volume,
            },
            index=times,
        )
    )


@pytest.fixture
def market(monkeypatch):
    class FixedDate(date):
        @classmethod
        def today(cls):
            return TODAY

    monkeypatch.setattr(rolls, "date", FixedDate)
    monkeypatch.setattr(scheduled, "date", FixedDate)
    params = rollParameters("FGHJKMNQUVXZ", "FGHJKMNQUVXZ", roll_offset_day=-10)
    expiry = {
        OLD_CARRY: expiryDate(2026, 12, 3),
        OLD: expiryDate(2026, 12, 5),
        TARGET: expiryDate(2027, 1, 15),
    }
    positions = Mock()
    positions.get_position_for_contract.return_value = 0
    positions.get_roll_state.return_value = default_state
    contracts = Mock()
    contracts.get_contract_date_object_with_roll_parameters.side_effect = (
        lambda instrument, cid: contractDateWithRollParameters(
            contractDate(cid, expiry_date=expiry[cid]), params
        )
    )
    contracts.get_actual_expiry.side_effect = lambda instrument, cid: expiry[cid]
    data = Mock()
    multiple = futuresMultiplePrices(
        pd.DataFrame(
            {
                "PRICE": [75.0, 70.0],
                "FORWARD": [73.0, 68.0],
                "CARRY": [76.0, 71.0],
                "PRICE_CONTRACT": [OLD, OLD],
                "FORWARD_CONTRACT": [TARGET, TARGET],
                "CARRY_CONTRACT": [OLD_CARRY, OLD_CARRY],
            },
            index=pd.to_datetime([EARLIER, TAIL]),
        )
    )
    contracts.get_current_contract_dict.side_effect = lambda instrument: (
        multiple.current_contract_dict()
    )
    raw = {
        OLD: bars((EARLIER, 75, 60), (TAIL, 70, 100)),
        TARGET: bars((EARLIER, 73, 70), (TAIL, 68, 120)),
        NEXT: bars((TAIL, 66, 20)),
        OLD_CARRY: bars(),
    }
    diag = Mock()
    diag.get_multiple_prices.return_value = multiple
    diag.get_adjusted_prices.return_value = multiple.PRICE.copy()

    def get_raw(contract):
        result = raw[contract.date_str]
        if isinstance(result, Exception):
            raise result
        return result

    diag.get_merged_prices_for_contract_object.side_effect = get_raw
    monkeypatch.setattr(rolls, "diagPrices", Mock(return_value=diag))
    monkeypatch.setattr(rolls, "dataContracts", Mock(return_value=contracts))
    monkeypatch.setattr(rolls, "diagPositions", Mock(return_value=positions))
    updater = Mock()
    monkeypatch.setattr(rolls, "updatePrices", Mock(return_value=updater))
    return SimpleNamespace(
        data=data,
        contracts=contracts,
        expiry=expiry,
        raw=raw,
        diag=diag,
        positions=positions,
        multiple=multiple,
        updater=updater,
    )


def prepare(market):
    return rolls.rollingAdjustedAndMultiplePrices.for_automatic_roll(
        market.data, INSTRUMENT
    )


def test_due_roll_stitches_observed_raw_prices_and_preserves_history(market):
    roll = prepare(market)
    adjusted = roll.new_adjusted_prices
    multiple = roll.updated_multiple_prices
    assert multiple.index[-1] == pd.Timestamp(TAIL) + pd.Timedelta(seconds=1)
    assert multiple.iloc[-1][
        ["PRICE_CONTRACT", "FORWARD_CONTRACT", "CARRY_CONTRACT"]
    ].tolist() == [
        TARGET,
        NEXT,
        OLD,
    ]
    assert multiple.iloc[-1][["PRICE", "FORWARD", "CARRY"]].tolist() == [
        68.0,
        66.0,
        70.0,
    ]
    assert adjusted.tolist() == pytest.approx([73.0, 68.0, 68.0])
    assert market.multiple.PRICE.tolist() == [75.0, 70.0]
    assert not market.updater.mock_calls
    roll.write_new_rolled_data()
    assert market.updater.add_multiple_prices.call_args.args[1] is multiple
    assert market.updater.add_adjusted_prices.call_args.args[1] is adjusted


def test_can_advance_to_new_raw_overlap_and_keep_unpublished_priced_bars(market):
    interstitial, later = "2026-12-02 15:00", "2026-12-02 16:00"
    market.raw[OLD] = bars((TAIL, 70, 20), (interstitial, 69, 20), (later, 71, 20))
    market.raw[TARGET] = bars((later, 68, 99))
    market.raw[OLD_CARRY] = bars((interstitial, 72, 4))
    new = prepare(market).updated_multiple_prices
    assert new.loc[pd.Timestamp(interstitial), "PRICE"] == 69
    assert pd.isna(new.loc[pd.Timestamp(interstitial), "FORWARD"])
    assert new.loc[pd.Timestamp(interstitial), "CARRY"] == 72
    assert pd.isna(new.loc[pd.Timestamp(later), "CARRY"])
    assert new.loc[pd.Timestamp(later), ["PRICE", "FORWARD"]].tolist() == [71.0, 68.0]
    assert new.index[-1] == pd.Timestamp(later) + pd.Timedelta(seconds=1)


def test_uses_observation_to_fill_an_empty_published_leg_without_inference(market):
    market.multiple.at[pd.Timestamp(TAIL), "FORWARD"] = np.nan
    roll = prepare(market)
    assert roll.updated_multiple_prices.loc[pd.Timestamp(TAIL), "FORWARD"] == 68
    assert pd.isna(market.multiple.at[pd.Timestamp(TAIL), "FORWARD"])


def test_zero_and_negative_prices_are_observations(market):
    market.multiple.at[pd.Timestamp(TAIL), "PRICE"] = -2.0
    market.multiple.at[pd.Timestamp(TAIL), "FORWARD"] = 0.0
    market.raw[OLD] = bars((TAIL, -2, 3))
    market.raw[TARGET] = bars((TAIL, 0, 7))
    assert prepare(market).new_adjusted_prices.iloc[-1] == 0


@pytest.mark.parametrize(
    "offset, expiry", [(-10, expiryDate(2026, 12, 12)), (3, expiryDate(2026, 12, 2))]
)
def test_due_boundary_is_inclusive_for_preferred_date_or_expiry(market, offset, expiry):
    params = rollParameters("FGHJKMNQUVXZ", "FGHJKMNQUVXZ", roll_offset_day=offset)
    market.expiry[OLD] = expiry
    market.contracts.get_contract_date_object_with_roll_parameters.side_effect = (
        lambda instrument, cid: contractDateWithRollParameters(
            contractDate(cid, expiry_date=market.expiry[cid]), params
        )
    )
    assert prepare(market).updated_multiple_prices.PRICE_CONTRACT.iloc[-1] == TARGET


def test_blocks_roll_before_preferred_date_even_with_fresh_liquid_target(market):
    market.expiry[OLD] = expiryDate(2026, 12, 13)
    with pytest.raises(rolls.AutomaticRollBlocked, match="not due before 2026-12-03"):
        prepare(market)
    market.diag.get_merged_prices_for_contract_object.assert_not_called()


@pytest.mark.parametrize(
    "forward", ["20271200", "20270219", "20270100", "202702", None]
)
def test_requires_the_exact_configured_next_contract(market, forward):
    market.multiple.at[pd.Timestamp(TAIL), "FORWARD_CONTRACT"] = forward
    with pytest.raises(rolls.AutomaticRollBlocked, match="expected FORWARD 20270200"):
        prepare(market)
    market.diag.get_merged_prices_for_contract_object.assert_not_called()


def test_rejects_already_expired_target_even_if_raw_bars_look_fresh(market):
    market.expiry[TARGET] = expiryDate(2026, 12, 1)
    with pytest.raises(rolls.AutomaticRollBlocked, match="already expired"):
        prepare(market)
    market.diag.get_merged_prices_for_contract_object.assert_not_called()


@pytest.mark.parametrize("position", [-1, 1, 0.25, np.nan])
def test_a_nonflat_or_unknown_priced_position_blocks_price_roll(market, position):
    market.positions.get_position_for_contract.return_value = position
    with pytest.raises(rolls.AutomaticRollBlocked, match="position still held"):
        prepare(market)
    market.diag.get_merged_prices_for_contract_object.assert_not_called()


@pytest.mark.parametrize(
    "kind",
    [
        "empty",
        "missing",
        "missing_file",
        "stale",
        "zero_volume",
        "nan_volume",
        "nan_price",
        "infinite_price",
        "future_only",
    ],
)
def test_target_requires_an_observed_recent_trade(market, kind):
    market.raw[TARGET] = {
        "empty": bars(),
        "missing": missingData("missing target"),
        "missing_file": missingFile("gone"),
        "stale": bars(("2026-11-26 23:00", 68, 1)),
        "zero_volume": bars((TAIL, 68, 0)),
        "nan_volume": bars((TAIL, 68, np.nan)),
        "nan_price": bars((TAIL, np.nan, 10)),
        "infinite_price": bars((TAIL, np.inf, 10)),
        "future_only": bars(("2026-12-03 00:00", 68, 10)),
    }[kind]
    with pytest.raises(rolls.AutomaticRollTargetUnavailable) as caught:
        prepare(market)
    assert caught.value.target_contract == TARGET
    assert not market.updater.mock_calls


def test_trade_at_five_day_boundary_can_support_a_current_settlement_splice(market):
    market.raw[TARGET] = bars(("2026-11-27 20:00", 71, 2), (TAIL, 68, 0))
    assert prepare(market).new_adjusted_prices.iloc[-1] == 68


@pytest.mark.parametrize(
    "old_bar",
    [
        bars(),
        missingData("missing old"),
        missingFile("old file"),
        bars((TAIL, np.nan, 9)),
    ],
)
def test_missing_old_raw_prices_block_even_with_populated_published_rows(
    market, old_bar
):
    market.raw[OLD] = old_bar
    with pytest.raises(rolls.AutomaticRollBlocked, match="priced contract .* has no"):
        prepare(market)


@pytest.mark.parametrize("kind", ["only_older_overlap", "async_bars", "after_expiry"])
def test_never_infers_or_backdates_when_no_eligible_observed_overlap(market, kind):
    if kind == "only_older_overlap":
        market.raw[TARGET] = bars((EARLIER, 73, 10))
    elif kind == "async_bars":
        market.raw[TARGET] = bars(("2026-12-02 14:01", 68, 10))
    else:
        market.expiry[OLD] = expiryDate(2026, 12, 1)
    with pytest.raises(
        rolls.AutomaticRollBlocked, match="no observed PRICE/FORWARD overlap"
    ):
        prepare(market)


@pytest.mark.parametrize("leg", ["PRICE", "FORWARD"])
def test_conflicting_published_splice_is_not_rewritten(market, leg):
    market.multiple.at[pd.Timestamp(TAIL), leg] = 999.0
    with pytest.raises(rolls.AutomaticRollBlocked, match=f"published {leg} differs"):
        prepare(market)


@pytest.mark.parametrize("contract", [OLD, TARGET])
def test_duplicate_raw_bar_timestamps_are_ambiguous(market, contract):
    market.raw[contract] = bars((TAIL, 68, 3), (TAIL, 69, 4))
    with pytest.raises(
        rolls.AutomaticRollBlocked, match="duplicate raw price timestamps"
    ):
        prepare(market)


@pytest.mark.parametrize("history", ["empty", "duplicate", "unordered", "missing_time"])
def test_invalid_published_history_cannot_trigger_a_roll(market, history):
    previous = market.multiple
    frames = {
        "empty": previous.iloc[:0],
        "duplicate": previous.iloc[[0, 0]],
        "unordered": previous.iloc[::-1],
        "missing_time": previous.set_index(
            pd.DatetimeIndex([pd.NaT, pd.Timestamp(TAIL)])
        ),
    }
    market.diag.get_multiple_prices.return_value = futuresMultiplePrices(
        frames[history]
    )
    with pytest.raises(rolls.AutomaticRollBlocked, match="invalid published"):
        prepare(market)


def test_both_entry_points_write_the_verified_splice(market, monkeypatch):
    state_updates = Mock()
    trade_limits = Mock()
    for module in (scheduled, expired):
        monkeypatch.setattr(module, "updatePositions", Mock(return_value=state_updates))
    monkeypatch.setattr(expired, "diagPrices", Mock(return_value=market.diag))
    monkeypatch.setattr(expired, "diagPositions", Mock(return_value=market.positions))
    monkeypatch.setattr(scheduled, "check_trading_limits_for_roll_state", trade_limits)

    scheduled.modify_roll_state(
        market.data, INSTRUMENT, default_state, roll_adj_state, False
    )
    store = Mock()
    assert (
        expired.roll_instrument(market.data, INSTRUMENT, store, force=True) is success
    )
    assert state_updates.set_roll_state.call_args_list == [
        call(INSTRUMENT, roll_adj_state),
        call(INSTRUMENT, default_state),
        call(INSTRUMENT, roll_adj_state),
        call(INSTRUMENT, default_state),
    ]
    assert market.updater.add_adjusted_prices.call_count == 2
    a, b = [item.args[1] for item in market.updater.add_adjusted_prices.call_args_list]
    pd.testing.assert_series_equal(pd.Series(a), pd.Series(b))
    store.record_success.assert_called_once_with(INSTRUMENT)


@pytest.mark.parametrize("force", [False, True])
def test_stale_or_pending_roll_cannot_write_or_fetch_before_due(
    market, monkeypatch, force
):
    market.expiry[OLD] = expiryDate(2026, 12, 13)
    updates, fetch = Mock(), Mock()
    monkeypatch.setattr(expired, "diagPrices", Mock(return_value=market.diag))
    monkeypatch.setattr(
        expired, "_last_real_price_date", Mock(return_value=date(2026, 11, 20))
    )
    monkeypatch.setattr(expired, "updatePositions", updates)
    monkeypatch.setattr(expired, "_force_fetch_contract", fetch)
    store = Mock()
    assert (
        expired.roll_instrument(market.data, INSTRUMENT, store, force=force) is failure
    )
    assert "not due before" in str(store.record_failure.call_args.args[-1])
    updates.assert_not_called()
    fetch.assert_not_called()
    assert not market.updater.mock_calls


def test_blocked_scheduled_roll_keeps_existing_reduce_only_override(
    market, monkeypatch
):
    market.raw[TARGET] = bars(("2026-12-02 14:01", 68, 10))
    remove_override, update_state = Mock(), Mock()
    monkeypatch.setattr(
        scheduled, "roll_state_was_no_open_now_something_else", remove_override
    )
    monkeypatch.setattr(scheduled, "updatePositions", update_state)
    with pytest.raises(rolls.AutomaticRollBlocked, match="no observed"):
        scheduled.modify_roll_state(
            market.data, INSTRUMENT, no_open_state, roll_adj_state, False
        )
    remove_override.assert_not_called()
    update_state.assert_not_called()
    assert not market.updater.mock_calls


@pytest.mark.parametrize(
    "fetch_success,recovered", [(False, False), (True, False), (True, True)]
)
def test_expired_job_rechecks_all_evidence_after_one_target_fetch(
    market, monkeypatch, fetch_success, recovered
):
    existing = market.raw[TARGET]
    market.raw[TARGET] = bars()

    def fetch(data, ins, target):
        if recovered:
            market.raw[TARGET] = existing
        return fetch_success

    retry = Mock(side_effect=fetch)
    monkeypatch.setattr(expired, "_force_fetch_contract", retry)
    if recovered:
        roll = expired.prepare_roll(market.data, INSTRUMENT)
        assert roll.new_adjusted_prices.iloc[-1] == 68
    else:
        with pytest.raises(rolls.AutomaticRollTargetUnavailable):
            expired.prepare_roll(market.data, INSTRUMENT)
    retry.assert_called_once_with(market.data, INSTRUMENT, TARGET)
    assert not market.updater.mock_calls


def test_manual_confirmed_roll_still_uses_existing_manual_calculator(
    market, monkeypatch
):
    manual = Mock()
    monkeypatch.setattr(
        scheduled, "get_roll_adjusted_multiple_prices_object", Mock(return_value=manual)
    )
    monkeypatch.setattr(scheduled, "true_if_answer_is_yes", lambda prompt: True)
    automatic = Mock(side_effect=AssertionError("manual roll used automatic rules"))
    monkeypatch.setattr(
        rolls.rollingAdjustedAndMultiplePrices, "for_automatic_roll", automatic
    )
    assert (
        scheduled.roll_adjusted_and_multiple_prices(market.data, INSTRUMENT) is success
    )
    manual.write_new_rolled_data.assert_called_once_with()
    automatic.assert_not_called()


def test_expired_job_does_not_refetch_when_traded_contracts_have_no_overlap(
    market, monkeypatch
):
    market.raw[TARGET] = bars(("2026-12-02 14:01", 68, 1))
    fetch = Mock()
    monkeypatch.setattr(expired, "_force_fetch_contract", fetch)
    with pytest.raises(rolls.AutomaticRollBlocked, match="no observed .* overlap"):
        expired.prepare_roll(market.data, INSTRUMENT)
    fetch.assert_not_called()


def test_expired_job_preserves_healthy_non_retry_path(market, monkeypatch):
    monkeypatch.setattr(expired, "diagPrices", Mock(return_value=market.diag))
    attempt = Mock()
    monkeypatch.setattr(expired, "prepare_roll", attempt)
    assert expired.roll_instrument(market.data, INSTRUMENT, Mock()) is success
    attempt.assert_not_called()


@pytest.mark.parametrize(
    "days_ago, decision",
    [(-1, roll_adj_state), (0, RollState.No_Roll), (2, RollState.No_Roll)],
)
def test_scheduled_check_distinguishes_preference_date_from_an_overdue_unrolled_contract(
    market, monkeypatch, days_ago, decision
):
    from datetime import timedelta

    preferred = TODAY - timedelta(days=days_ago)
    market.contracts.when_to_roll_priced_contract.return_value = pd.Timestamp(preferred)
    monkeypatch.setattr(
        scheduled, "automatic_roll_due_date", lambda metadata: preferred
    )
    monkeypatch.setattr(scheduled, "diagPrices", Mock(return_value=market.diag))
    monkeypatch.setattr(
        scheduled,
        "setup_roll_data_with_state_reporting",
        Mock(return_value=SimpleNamespace(original_roll_status=default_state)),
    )
    monkeypatch.setattr(
        scheduled, "auto_selected_roll_state_instrument", Mock(return_value=decision)
    )
    modify = Mock()
    monkeypatch.setattr(scheduled, "modify_roll_state", modify)
    api = SimpleNamespace(data=market.data)

    if days_ago > 0:
        with pytest.raises(RuntimeError, match="preferred roll is 2d overdue"):
            scheduled.check_and_update_roll(api, market.contracts, INSTRUMENT, PARAMS)
    else:
        scheduled.check_and_update_roll(api, market.contracts, INSTRUMENT, PARAMS)
    assert modify.called == (decision is RollState.No_Roll)


def test_expired_job_restores_previous_state_and_reports_write_failure(
    market, monkeypatch
):
    updates = Mock()
    market.positions.get_roll_state.return_value = no_open_state
    market.updater.add_adjusted_prices.side_effect = [
        OSError("disk write failed"),
        None,
    ]
    monkeypatch.setattr(expired, "diagPrices", Mock(return_value=market.diag))
    monkeypatch.setattr(expired, "diagPositions", Mock(return_value=market.positions))
    monkeypatch.setattr(expired, "updatePositions", Mock(return_value=updates))
    overrides = Mock()
    monkeypatch.setattr(expired, "updateOverrides", overrides)
    store = Mock()

    with pytest.raises(OSError, match="disk write failed"):
        expired.roll_instrument(market.data, INSTRUMENT, store, force=True)

    assert updates.set_roll_state.call_args_list == [
        call(INSTRUMENT, roll_adj_state),
        call(INSTRUMENT, no_open_state),
    ]
    assert str(store.record_failure.call_args.args[-1]) == "disk write failed"
    store.record_success.assert_not_called()
    overrides.assert_not_called()


def test_stale_trade_cannot_be_refreshed_by_a_zero_volume_settlement(market):
    market.raw[TARGET] = bars(("2026-11-26 23:00", 69, 1), (TAIL, 68, 0))
    with pytest.raises(rolls.AutomaticRollTargetUnavailable, match="no trade"):
        prepare(market)


@pytest.mark.parametrize("missing", ["FORWARD", "PRICE"])
def test_thin_leg_uses_the_latest_shared_daily_bar_spread(market, missing):
    settle = "2026-12-01 23:00"
    market.multiple.at[pd.Timestamp(TAIL), missing] = np.nan
    market.raw[OLD] = bars((settle, 74, 50), (TAIL, 70, 100))
    market.raw[TARGET] = bars((settle, 71, 20), (TAIL, 68, 0))
    if missing == "FORWARD":
        market.raw[TARGET] = bars((settle, 71, 20))
    else:
        market.raw[OLD] = bars((settle, 74, 50))
    tail = prepare(market).updated_multiple_prices.loc[pd.Timestamp(TAIL)]
    # The observed settlement spread (71 - 74) sets the missing leg.
    assert tail.FORWARD - tail.PRICE == pytest.approx(-3.0)
    assert tail[{"FORWARD": "PRICE", "PRICE": "FORWARD"}[missing]] in (70.0, 68.0)


def test_shared_bar_spread_must_be_recent(market):
    settle = "2026-11-27 23:00"  # more than MAX_SPREAD_AGE before the tail
    market.multiple.at[pd.Timestamp(TAIL), "FORWARD"] = np.nan
    market.raw[OLD] = bars((settle, 74, 50), (TAIL, 70, 100))
    market.raw[TARGET] = bars((settle, 71, 20), ("2026-11-30 20:00", 71, 20))
    with pytest.raises(rolls.AutomaticRollBlocked, match="no observed PRICE/FORWARD"):
        prepare(market)


def test_spread_from_before_the_due_date_can_set_a_due_tail(market):
    # Today's due tail can take yesterday's settlement spread.
    market.expiry[OLD] = expiryDate(2026, 12, 12)  # due 2026-12-02 with offset -10
    settle = "2026-12-01 23:00"
    market.multiple.at[pd.Timestamp(TAIL), "FORWARD"] = np.nan
    market.raw[OLD] = bars((settle, 74, 50), (TAIL, 70, 100))
    market.raw[TARGET] = bars((settle, 71, 20))
    tail = prepare(market).updated_multiple_prices.loc[pd.Timestamp(TAIL)]
    assert tail[["PRICE", "FORWARD"]].tolist() == [70.0, 67.0]


def test_shared_bar_spread_requires_the_published_leg_to_be_observed(market):
    market.multiple.at[pd.Timestamp(TAIL), "FORWARD"] = np.nan
    market.raw[OLD] = bars((EARLIER, 75, 60), (TAIL, 69, 100))
    market.raw[TARGET] = bars((EARLIER, 73, 70))
    with pytest.raises(rolls.AutomaticRollBlocked, match="not an observed bar"):
        prepare(market)


def _scheduled_check(market, monkeypatch, decision, modify_result=None):
    monkeypatch.setattr(scheduled, "diagPrices", Mock(return_value=market.diag))
    monkeypatch.setattr(
        scheduled,
        "setup_roll_data_with_state_reporting",
        Mock(return_value=SimpleNamespace(original_roll_status=default_state)),
    )
    monkeypatch.setattr(
        scheduled, "auto_selected_roll_state_instrument", Mock(return_value=decision)
    )
    monkeypatch.setattr(scheduled, "modify_roll_state", Mock(return_value=modify_result))
    api = SimpleNamespace(data=market.data)
    scheduled.check_and_update_roll(api, market.contracts, INSTRUMENT, PARAMS)


def test_completed_roll_skips_checks_on_the_new_carry_and_priced_contracts(
    market, monkeypatch
):
    market.multiple["CARRY"] = np.nan
    market.contracts.when_to_roll_priced_contract.return_value = pd.Timestamp(
        "2026-11-01"
    )
    _scheduled_check(market, monkeypatch, roll_adj_state)


def test_expired_carry_contract_is_not_reported_as_stale(market, monkeypatch):
    market.multiple["CARRY"] = np.nan
    market.expiry[OLD_CARRY] = expiryDate(2026, 11, 24)
    market.contracts.when_to_roll_priced_contract.return_value = pd.Timestamp(TODAY)
    _scheduled_check(market, monkeypatch, scheduled.no_change_required)
    market.expiry[OLD_CARRY] = expiryDate(2026, 12, 3)
    with pytest.raises(RuntimeError, match="CARRY 20261200 is stale"):
        _scheduled_check(market, monkeypatch, scheduled.no_change_required)


def test_overdue_roll_only_fails_close_to_price_expiry(market, monkeypatch):
    market.contracts.when_to_roll_priced_contract.return_value = pd.Timestamp(
        "2026-11-20"
    )
    market.expiry[OLD] = expiryDate(2026, 12, 13)  # 11 days away: warn only
    _scheduled_check(market, monkeypatch, scheduled.no_change_required)
    market.data.log.warning.assert_called_once()
    assert "12d overdue" in market.data.log.warning.call_args.args[0]
    market.expiry[OLD] = expiryDate(2026, 12, 12)  # 10 days away: fail
    with pytest.raises(RuntimeError, match="12d overdue.*expires in 10d"):
        _scheduled_check(market, monkeypatch, scheduled.no_change_required)


def _roll_data(days_until_roll, position, relative_volume=0.1, forward_volume=20):
    return scheduled.RollDataWithStateReporting(
        instrument_code=INSTRUMENT,
        original_roll_status=RollState.No_Open,
        position_priced_contract=position,
        allowable_roll_states_as_list_of_str=[],
        days_until_roll=days_until_roll,
        relative_volume=relative_volume,
        absolute_forward_volume=forward_volume,
        days_until_expiry=30,
    )


@pytest.mark.parametrize(
    "days_until_roll, position, expected",
    [
        (-1, 0, roll_adj_state),  # past the roll date, nothing held: roll prices
        (-1, 2, RollState.No_Open),  # position held: never roll prices around it
        (0, 0, RollState.No_Open),  # due today but not yet past: wait for volume
        (20, 0, RollState.No_Roll),
    ],
)
def test_illiquid_forward_rolls_prices_once_past_the_preferred_date_without_position(
    days_until_roll, position, expected
):
    params = scheduled.autoRollParameters(
        auto_roll_if_relative_volume_higher_than=1.0,
        min_relative_volume=0.01,
        min_absolute_volume=100,
        near_expiry_days=10,
        default_roll_state_if_undecided=scheduled.ASK_FOR_STATE,
        auto_roll_expired=True,
    )
    roll_data = _roll_data(days_until_roll, position)
    assert scheduled.suggest_roll_state_for_instrument(roll_data, params) == expected
