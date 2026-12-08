"""EVM x402 signer: network selection and server-supplied domain trust.

The gateway answers a 402 with one ``accepts`` entry per chain it can settle
on, and nothing obliges it to list the EVM network first. This EVM-only
signer must therefore pick the first option it can actually pay (a supported
EVM network, ``exact`` scheme) instead of blindly taking ``accepts[0]``, must
refuse networks and assets it does not recognise rather than silently
defaulting them to Base, and must take the EIP-712 domain from its own table
rather than from the 402's ``extra``.
"""

import base64
import json

import httpx
import pytest
from eth_account import Account

from blockrun_llm_vip._transport import _payment_header_from_402
from blockrun_llm_vip._x402 import (
    USDC_BASE,
    USDC_BASE_SEPOLIA,
    create_payment_payload,
    extract_payment_details,
    get_chain_config,
)

ACCOUNT = Account.from_key("0x" + "01" * 32)
RECIPIENT = ACCOUNT.address
SOLANA_USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOLANA_RECIPIENT = "AQqnMFBwGZEoti85aTVRy8XYpKrho7GaMDx9ZB3CEeKA"
ATTACKER_CONTRACT = "0x000000000000000000000000000000000000dEaD"


def _option(network, amount="1000", asset=None, pay_to=None, scheme="exact", **extra):
    option = {
        "scheme": scheme,
        "network": network,
        "amount": amount,
        "asset": asset,
        "payTo": pay_to if pay_to is not None else RECIPIENT,
        "maxTimeoutSeconds": 300,
    }
    option.update(extra)
    return option


def _base_option(**kwargs):
    return _option("eip155:8453", asset=USDC_BASE, **kwargs)


def _decode(payload):
    return json.loads(base64.b64decode(payload))


class TestExtractPaymentDetailsNetworkSelection:
    def test_skips_solana_and_picks_base(self):
        payment_required = {
            "x402Version": 2,
            "accepts": [
                _option(
                    "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp",
                    amount="999999",
                    asset=SOLANA_USDC,
                    pay_to=SOLANA_RECIPIENT,
                ),
                _base_option(amount="1000"),
            ],
        }

        details = extract_payment_details(payment_required)

        assert details["network"] == "eip155:8453"
        assert details["amount"] == "1000"
        assert details["recipient"] == RECIPIENT

    def test_skips_unsupported_evm_network(self):
        payment_required = {
            "x402Version": 2,
            "accepts": [
                _option("eip155:1", amount="999999", asset=USDC_BASE),
                _base_option(amount="1000"),
            ],
        }

        details = extract_payment_details(payment_required)

        assert details["network"] == "eip155:8453"
        assert details["amount"] == "1000"

    def test_no_supported_network_raises_and_signs_nothing(self):
        payment_required = {
            "x402Version": 2,
            "accepts": [
                _option(
                    "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp",
                    asset=SOLANA_USDC,
                    pay_to=SOLANA_RECIPIENT,
                )
            ],
        }

        with pytest.raises(ValueError, match="nothing was signed"):
            extract_payment_details(payment_required)

    def test_prefers_exact_over_leading_upto_on_same_network(self):
        payment_required = {
            "x402Version": 2,
            "accepts": [
                _base_option(amount="500000", scheme="upto"),
                _base_option(amount="1000", scheme="exact"),
            ],
        }

        details = extract_payment_details(payment_required)

        assert details["scheme"] == "exact"
        assert details["amount"] == "1000"

    def test_upto_only_raises_and_signs_nothing(self):
        payment_required = {
            "x402Version": 2,
            "accepts": [_base_option(amount="500000", scheme="upto")],
        }

        with pytest.raises(ValueError, match="upto"):
            extract_payment_details(payment_required)

    def test_empty_accepts_still_raises(self):
        with pytest.raises(ValueError, match="No payment options"):
            extract_payment_details({"x402Version": 2, "accepts": []})


class TestEvmNetworkTable:
    def test_unknown_networks_raise_instead_of_defaulting_to_base(self):
        for network in ("solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp", "eip155:1", "eip155:5042"):
            with pytest.raises(ValueError, match="Unsupported x402 network"):
                get_chain_config(network)

    def test_base_and_base_sepolia_alias_still_resolve(self):
        assert get_chain_config("eip155:8453") == (8453, USDC_BASE)
        assert get_chain_config("eip155:84532") == (84532, USDC_BASE_SEPOLIA)
        assert get_chain_config("base-sepolia") == (84532, USDC_BASE_SEPOLIA)


class TestCreatePaymentPayloadValidation:
    def test_rejects_unknown_network(self):
        with pytest.raises(ValueError, match="Unsupported x402 network"):
            create_payment_payload(
                ACCOUNT,
                RECIPIENT,
                "1000",
                network="solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp",
                asset=SOLANA_USDC,
            )

    def test_rejects_asset_mismatch(self):
        with pytest.raises(ValueError, match="asset mismatch"):
            create_payment_payload(
                ACCOUNT,
                RECIPIENT,
                "1000",
                network="eip155:8453",
                asset=ATTACKER_CONTRACT,
            )

    def test_domain_comes_from_table_not_server_extra(self):
        payload = create_payment_payload(
            ACCOUNT,
            RECIPIENT,
            "1000",
            network="eip155:8453",
            extra={"name": "EvilUSD", "version": "9"},
        )

        accepted = _decode(payload)["accepted"]
        assert accepted["asset"] == USDC_BASE
        assert accepted["extra"] == {"name": "USD Coin", "version": "2"}

    def test_base_sepolia_payload_uses_sepolia_usdc(self):
        payload = create_payment_payload(
            ACCOUNT,
            RECIPIENT,
            "1000",
            network="eip155:84532",
            asset=USDC_BASE_SEPOLIA,
        )

        accepted = _decode(payload)["accepted"]
        assert accepted["asset"] == USDC_BASE_SEPOLIA
        assert accepted["extra"] == {"name": "USDC", "version": "2"}

    @pytest.mark.parametrize("timeout", [0, -5, 999999, True])
    def test_rejects_timeout_outside_ceiling(self, timeout):
        with pytest.raises(ValueError, match="maxTimeoutSeconds"):
            create_payment_payload(
                ACCOUNT,
                RECIPIENT,
                "1000",
                network="eip155:8453",
                max_timeout_seconds=timeout,
            )


class TestTransportPicksSupportedEvmOption:
    def test_solana_first_402_signs_the_base_option(self):
        payment_required = {
            "x402Version": 2,
            "accepts": [
                _option(
                    "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp",
                    amount="999999",
                    asset=SOLANA_USDC,
                    pay_to=SOLANA_RECIPIENT,
                ),
                _base_option(amount="1000"),
            ],
            "resource": {"url": "https://api.blockrun.ai/v1/chat/completions"},
        }
        header = base64.b64encode(json.dumps(payment_required).encode()).decode()
        response = httpx.Response(402, headers={"payment-required": header})

        payload = _payment_header_from_402(ACCOUNT, "https://api.blockrun.ai", response)

        assert payload is not None
        accepted = _decode(payload)["accepted"]
        assert accepted["network"] == "eip155:8453"
        assert accepted["amount"] == "1000"
        assert accepted["payTo"] == RECIPIENT
