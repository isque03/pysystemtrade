from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from syscore.constants import failure
from sysobjects.production.override import (
    NO_TRADE_OVERRIDE,
    REDUCE_ONLY_OVERRIDE,
    DEFAULT_OVERRIDE,
)
from sysobjects.production.roll_state import default_state, no_open_state
from sysproduction import interactive_update_roll_status as interactive
from sysproduction.data.controls import updateOverrides
from sysproduction.linux.scripts import auto_check_roll_status as wrapper
from sysproduction.linux.scripts import run_auto_roll_expired as expired
from sysproduction.reporting.data import rolls


@pytest.mark.parametrize(
    "code, prompts, expected", [(0, True, 0), (12, True, 12), (0, False, 1)]
)
def test_roll_wrapper_propagates_exit(monkeypatch, tmp_path, code, prompts, expected):
    script = tmp_path / "child"
    menu = [
        "Your choice? <RETURN for Manually input instrument codes>",
        "How many days ahead should I look for expiries? <RETURN for default>",
        "Use default parameters?",
        "Press return to continue",
    ]
    commands = (
        [f"echo '{prompt}'; read -r answer" for prompt in menu] if prompts else []
    )
    script.write_text("\n".join([*commands, f"exit {code}"]))
    monkeypatch.setattr(wrapper, "BASH_COMMAND", f'. "{script}"')
    assert wrapper.main() == expected


@pytest.mark.parametrize(
    "current, original, expected",
    [
        (REDUCE_ONLY_OVERRIDE, DEFAULT_OVERRIDE, None),
        (DEFAULT_OVERRIDE, DEFAULT_OVERRIDE, REDUCE_ONLY_OVERRIDE),
        (REDUCE_ONLY_OVERRIDE, NO_TRADE_OVERRIDE, NO_TRADE_OVERRIDE),
    ],
)
def test_retry_preserves_original_override(current, original, expected):
    overrides = Mock()
    overrides.db_override_data.get_override_for_instrument.return_value = current
    stored = overrides.db_temporary_override_data
    stored.does_instrument_have_override_stored.return_value = True
    stored.get_stored_override_for_instrument.return_value = original
    updateOverrides.add_temporary_reduce_only_for_instrument(overrides, "FTSE100")
    stored.add_stored_override.assert_not_called()
    if expected is None:
        overrides.update_override_for_instrument.assert_not_called()
    else:
        overrides.update_override_for_instrument.assert_called_once_with(
            "FTSE100", expected
        )


def test_missing_temporary_override_does_not_clear_current_override():
    overrides = Mock()
    overrides.db_temporary_override_data.does_instrument_have_override_stored.return_value = False
    updateOverrides.remove_temporary_override_for_instrument(overrides, "FTSE100")
    overrides.db_override_data.get_override_for_instrument.assert_not_called()
    overrides.update_override_for_instrument.assert_not_called()


def test_roll_check_keeps_scanning_after_instrument_failure(monkeypatch):
    data = Mock()
    check = Mock(side_effect=[RuntimeError("bad override"), None])
    publish = Mock()
    monkeypatch.setattr(interactive, "publish_roll_failures", publish)
    prices = Mock()
    prices.get_list_of_instruments_in_multiple_prices.return_value = ["MCL", "FTSE100"]
    monkeypatch.setattr(interactive, "diagPrices", Mock(return_value=prices))
    monkeypatch.setattr(interactive, "dataContracts", Mock())
    monkeypatch.setattr(
        interactive, "get_days_ahead_to_consider_when_auto_cycling", lambda: 10
    )
    monkeypatch.setattr(interactive, "get_auto_roll_parameters", Mock())
    monkeypatch.setattr(
        interactive, "include_instrument_in_auto_cycle", lambda *args: True
    )
    monkeypatch.setattr(interactive, "check_and_update_roll", check)
    with pytest.raises(RuntimeError, match="FTSE100"):
        interactive.update_roll_status_full_auto(Mock(), data)
    assert [call.args[2] for call in check.call_args_list] == ["FTSE100", "MCL"]
    publish.assert_called_once_with(
        data, "auto_check_roll_status", ["FTSE100", "MCL"], {"FTSE100": "bad override"}
    )


def test_rejects_forward_contract_outside_configured_cycle():
    contracts = Mock()
    contracts.get_current_contract_dict.return_value = SimpleNamespace(
        price="20270100", forward="20271200"
    )
    priced = contracts.get_contract_date_object_with_roll_parameters.return_value
    priced.next_held_contract.return_value.date_str = "20270200"
    with pytest.raises(RuntimeError, match="expected FORWARD 20270200"):
        rolls.validate_forward_contract(contracts, "CRUDE_W_micro")


@pytest.mark.parametrize("rollback_error", [None, OSError("rollback failed")])
def test_roll_writer_attempts_both_restores_on_partial_failure(
    monkeypatch, rollback_error
):
    data = Mock()
    roll = rolls.rollingAdjustedAndMultiplePrices(data, "MCL")
    roll._current_multiple_prices = Mock(name="original multiple")
    roll._current_adjusted_prices = Mock(name="original adjusted")
    roll._updated_multiple_prices = Mock(name="new multiple")
    roll._new_adjusted_prices = Mock(name="new adjusted")
    prices = Mock()
    prices.add_adjusted_prices.side_effect = [OSError("write failed"), rollback_error]
    monkeypatch.setattr(rolls, "updatePrices", Mock(return_value=prices))
    with pytest.raises(OSError, match="write failed"):
        roll.write_new_rolled_data()
    assert prices.add_multiple_prices.call_args.args[1] is roll.current_multiple_prices
    assert prices.add_adjusted_prices.call_args.args[1] is roll.current_adjusted_prices
    assert data.log.critical.called is (rollback_error is not None)


def test_adjusted_roll_failure_restores_no_open(monkeypatch):
    update_positions = Mock()
    restore_override = Mock()
    data = Mock()
    monkeypatch.setattr(
        interactive, "updatePositions", Mock(return_value=update_positions)
    )
    monkeypatch.setattr(
        interactive, "roll_adjusted_and_multiple_prices", Mock(return_value=failure)
    )
    monkeypatch.setattr(interactive, "roll_state_is_now_no_open", restore_override)
    assert (
        interactive.state_change_to_roll_adjusted_prices(data, "MCL", no_open_state)
        is failure
    )
    restore_override.assert_called_once_with(data, "MCL")
    update_positions.set_roll_state.assert_called_once_with("MCL", no_open_state)


def test_fresh_price_does_not_hide_stale_carry(monkeypatch):
    api = Mock()
    contracts = Mock()
    contracts.days_until_roll.return_value = -5
    contracts.get_actual_expiry.return_value = pd.Timestamp("2027-01-01")
    prices = Mock()
    prices.get_multiple_prices.return_value = pd.DataFrame(
        {
            "CARRY_CONTRACT": ["20261200"] * 2,
            "CARRY": [72.0, None],
            "PRICE": [71.0, 70.0],
        },
        index=pd.to_datetime(["2026-11-19", "2026-11-24"]),
    )
    monkeypatch.setattr(interactive, "diagPrices", Mock(return_value=prices))
    monkeypatch.setattr(interactive, "validate_forward_contract", Mock())
    monkeypatch.setattr(
        interactive,
        "setup_roll_data_with_state_reporting",
        Mock(return_value=SimpleNamespace(original_roll_status=default_state)),
    )
    monkeypatch.setattr(
        interactive,
        "auto_selected_roll_state_instrument",
        Mock(return_value=interactive.no_change_required),
    )
    with pytest.raises(RuntimeError, match="CARRY 20261200 is stale"):
        interactive.check_and_update_roll(api, contracts, "MCL", Mock())


def test_expired_job_keeps_scanning_and_exits_nonzero(monkeypatch):
    data = Mock()
    store = Mock()
    store.pending_contracts.return_value = {}
    store.all_issues.return_value = []
    prices = Mock()
    prices.get_list_of_instruments_in_multiple_prices.return_value = ["AA", "MCL"]
    attempt = Mock(side_effect=[OSError("bad write"), None])
    publish = Mock()
    monkeypatch.setattr(expired, "publish_roll_failures", publish)
    monkeypatch.setattr(expired, "RollIssueStore", Mock(return_value=store))
    monkeypatch.setattr(expired, "dataBlob", Mock(return_value=nullcontext(data)))
    monkeypatch.setattr(expired, "diagPrices", Mock(return_value=prices))
    monkeypatch.setattr(expired, "roll_instrument", attempt)
    assert expired.run_auto_roll_expired() == 1
    assert [call.args[1] for call in attempt.call_args_list] == ["AA", "MCL"]
    publish.assert_called_once_with(
        data, "run_auto_roll_expired", ["AA", "MCL"], {"AA": "bad write"}
    )


def test_publish_roll_failure_preserves_the_other_job_and_clears_only_checked_successes():
    data = Mock()
    issues = Mock()
    data.mongo_db.db = {"auto_roll_issues": issues}
    issues.update_many.return_value.modified_count = 1
    rolls.publish_roll_failures(
        data, "auto_check_roll_status", ["FTSE100", "MCL"], {"FTSE100": "bad override"}
    )
    update = issues.bulk_write.call_args.args[0][0]
    assert update._filter == {"instrument_code": "FTSE100"}
    field = "job_failures.auto_check_roll_status"
    assert set(update._doc["$set"]) == {field}
    assert update._doc["$set"][field]["reason"] == "bad override"
    issues.update_many.assert_called_once_with(
        {"instrument_code": {"$in": ["MCL"]}, field: {"$exists": True}},
        {"$unset": {field: ""}},
    )
    issues.delete_many.assert_called_once_with(
        {"status": {"$exists": False}, "job_failures": {}},
    )


def test_roll_check_skips_excluded_instruments_and_clears_their_failures(monkeypatch):
    data = Mock()
    check = Mock()
    publish = Mock()
    monkeypatch.setattr(interactive, "publish_roll_failures", publish)
    prices = Mock()
    prices.get_list_of_instruments_in_multiple_prices.return_value = [
        "MCL",
        "EDOLLAR",
        "US2Y_micro",
    ]
    monkeypatch.setattr(interactive, "diagPrices", Mock(return_value=prices))
    monkeypatch.setattr(interactive, "dataContracts", Mock())
    monkeypatch.setattr(
        interactive, "get_days_ahead_to_consider_when_auto_cycling", lambda: 10
    )
    monkeypatch.setattr(interactive, "get_auto_roll_parameters", Mock())
    monkeypatch.setattr(
        interactive, "include_instrument_in_auto_cycle", lambda *args: True
    )
    monkeypatch.setattr(interactive, "check_and_update_roll", check)
    interactive.update_roll_status_full_auto(Mock(), data)
    assert [call.args[2] for call in check.call_args_list] == ["MCL"]
    publish.assert_called_once_with(
        data, "auto_check_roll_status", ["EDOLLAR", "MCL", "US2Y_micro"], {}
    )
