from unittest.mock import Mock

import pytest
from ib_async import Contract

from sysbrokers.IB.client.ib_price_client import ibPriceClient


@pytest.mark.parametrize("expiry", ["20261218 10:15:00 GB", "20261218", ""])
def test_historical_request_uses_date_without_altering_cached_contract(expiry):
    client = Mock()
    client.ib.reqHistoricalData.return_value = []
    contract = Contract(secType="FUT", conId=123, lastTradeDateOrContractMonth=expiry)
    ibPriceClient._ib_get_historical_data_of_duration_and_barSize(client, contract)
    sent = client.ib.reqHistoricalData.call_args.args[0]
    assert sent.lastTradeDateOrContractMonth == expiry.partition(" ")[0]
    assert sent.conId == contract.conId
    assert contract.lastTradeDateOrContractMonth == expiry
