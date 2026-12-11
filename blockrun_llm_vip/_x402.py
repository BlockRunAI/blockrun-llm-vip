"""x402 Payment Protocol v2 — signed payload creation (ported from blockrun-llm).

The private key is used ONLY for local EIP-712 signing and NEVER leaves the client.
"""

from __future__ import annotations

import json
import time
import base64
import secrets
from typing import Dict, Any, Optional

from eth_account import Account
from eth_account.messages import encode_typed_data

BASE_CHAIN_ID = 8453
USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
BASE_SEPOLIA_CHAIN_ID = 84532
USDC_BASE_SEPOLIA = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"

# The EVM networks this signer pays USDC on, keyed by the CAIP-2 ``network``
# a 402 carries, each with this SDK's OWN chain id, USDC address and EIP-712
# domain. The 402 selects a network from this table; it never supplies the
# domain or the asset. Until now every other network silently fell back to
# Base, so a Solana-first multi-chain 402 was signed as a Base authorization
# over the Solana mint (or failed encoding), and a server-supplied ``asset``
# became the verifying contract. The sibling ``blockrun-llm`` signer already
# refuses both; this port now does the same. (Solana payments do not use
# this module: they go through the ``[solana]`` extra's SVM signer.)
EVM_NETWORKS: Dict[str, Dict[str, Any]] = {
    "eip155:8453": {
        "name": "Base",
        "chain_id": BASE_CHAIN_ID,
        "usdc": USDC_BASE,
        "domain": {
            "name": "USD Coin",
            "version": "2",
            "chainId": BASE_CHAIN_ID,
            "verifyingContract": USDC_BASE,
        },
    },
    "eip155:84532": {
        "name": "Base Sepolia",
        "chain_id": BASE_SEPOLIA_CHAIN_ID,
        "usdc": USDC_BASE_SEPOLIA,
        "domain": {
            "name": "USDC",
            "version": "2",
            "chainId": BASE_SEPOLIA_CHAIN_ID,
            "verifyingContract": USDC_BASE_SEPOLIA,
        },
    },
}
# The pre-CAIP alias this SDK accepted for Base Sepolia.
_NETWORK_ALIASES = {"base-sepolia": "eip155:84532"}


def evm_network(network: str) -> Dict[str, Any]:
    """The table entry for a 402's ``network``, or a ValueError naming what IS supported."""
    net = EVM_NETWORKS.get(_NETWORK_ALIASES.get(network, network))
    if net is None:
        raise ValueError(
            f'Unsupported x402 network "{network}": this EVM signer pays USDC on '
            + ", ".join(EVM_NETWORKS)
        )
    return net


def get_chain_config(network: str) -> tuple[int, str]:
    """Chain ID and USDC contract for a network. Raises for an unknown one."""
    net = evm_network(network)
    return net["chain_id"], net["usdc"]


def get_usdc_domain_name(network: str) -> str:
    """The EIP-712 domain name for USDC on a network. Raises for an unknown one."""
    return evm_network(network)["domain"]["name"]


#: The longest an EVM authorization may stay valid, in seconds (see
#: ``create_payment_payload``). BlockRun's gateways ask for 300.
MAX_AUTHORIZATION_SECONDS = 3600


def create_nonce() -> str:
    return "0x" + secrets.token_hex(32)


def create_payment_payload(
    account: Account,
    recipient: str,
    amount: str,
    network: str = "eip155:8453",
    resource_url: str = "https://blockrun.ai/api/v1/chat/completions",
    resource_description: str = "BlockRun AI API call",
    max_timeout_seconds: int = 300,
    extra: Optional[Dict[str, str]] = None,
    extensions: Optional[Dict[str, Any]] = None,
    asset: Optional[str] = None,
) -> str:
    # The authorization is valid until now + max_timeout_seconds, so a 402
    # asking for months would produce a payment that can settle months later.
    # BlockRun asks for 300; an hour is the ceiling.
    if (
        isinstance(max_timeout_seconds, bool)
        or not isinstance(max_timeout_seconds, int)
        or not 0 < max_timeout_seconds <= MAX_AUTHORIZATION_SECONDS
    ):
        raise ValueError(
            f"x402 maxTimeoutSeconds {max_timeout_seconds!r} is outside 1..{MAX_AUTHORIZATION_SECONDS}: "
            "an authorization valid that long is refused; nothing was signed"
        )
    now = int(time.time())
    valid_after = now - 600
    valid_before = now + max_timeout_seconds
    nonce = create_nonce()

    # The domain and asset are this SDK's own values for the 402's network,
    # never the 402's ``asset`` or ``extra``. A 402 naming a network the
    # table lacks, or an asset that is not that network's USDC, is refused
    # rather than signed. ``extra`` is still accepted for compatibility.
    net = evm_network(network)
    usdc_address = net["usdc"]
    if asset and asset.lower() != usdc_address.lower():
        raise ValueError(
            f"x402 asset mismatch: the 402 asks for {asset} on {network}, "
            f"but this SDK only pays USDC there ({usdc_address})"
        )
    domain = dict(net["domain"])
    types = {
        "TransferWithAuthorization": [
            {"name": "from", "type": "address"},
            {"name": "to", "type": "address"},
            {"name": "value", "type": "uint256"},
            {"name": "validAfter", "type": "uint256"},
            {"name": "validBefore", "type": "uint256"},
            {"name": "nonce", "type": "bytes32"},
        ],
    }
    message = {
        "from": account.address,
        "to": recipient,
        "value": int(amount),
        "validAfter": valid_after,
        "validBefore": valid_before,
        "nonce": bytes.fromhex(nonce[2:]),
    }

    signable = encode_typed_data(domain, types, message)
    signed = account.sign_message(signable)
    sig_hex = signed.signature.hex()
    signature = sig_hex if sig_hex.startswith("0x") else "0x" + sig_hex

    payment_data = {
        "x402Version": 2,
        "resource": {
            "url": resource_url,
            "description": resource_description,
            "mimeType": "application/json",
        },
        "accepted": {
            "scheme": "exact",
            "network": network,
            "amount": amount,
            "asset": usdc_address,
            "payTo": recipient,
            "maxTimeoutSeconds": max_timeout_seconds,
            "extra": {"name": domain["name"], "version": domain["version"]},
        },
        "payload": {
            "signature": signature,
            "authorization": {
                "from": account.address,
                "to": recipient,
                "value": amount,
                "validAfter": str(valid_after),
                "validBefore": str(valid_before),
                "nonce": nonce,
            },
        },
        "extensions": extensions or {},
    }
    return base64.b64encode(json.dumps(payment_data).encode()).decode()


def parse_payment_required(header_value: str) -> Dict[str, Any]:
    try:
        return json.loads(base64.b64decode(header_value))
    except Exception:
        raise ValueError("Failed to parse payment-required header: invalid format")


def _is_supported_evm_option(option: Dict[str, Any]) -> bool:
    try:
        evm_network(option.get("network"))
    except (ValueError, TypeError):
        return False
    return True


def extract_payment_details(payment_required: Dict[str, Any]) -> Dict[str, Any]:
    accepts = payment_required.get("accepts", [])
    if not accepts:
        raise ValueError("No payment options in payment required response")
    # The first option this EVM signer can pay: a supported network on the
    # ``exact`` scheme. A multi-chain 402 may list Solana (or any network
    # this signer does not pay) first; taking ``accepts[0]`` blindly signed
    # that option as a Base authorization. An ``upto`` requirement signed as
    # an EIP-3009 transfer would authorize its whole ceiling as a fixed
    # amount, so non-exact schemes are never selected here.
    options = [o for o in accepts if isinstance(o, dict)]
    supported = [o for o in options if _is_supported_evm_option(o)]
    option = next(
        (o for o in supported if o.get("scheme") in (None, "exact")),
        None,
    )
    if option is None:
        if not supported:
            raise ValueError(
                "No payment option in this 402 uses a network this EVM signer supports ("
                + ", ".join(EVM_NETWORKS)
                + "); nothing was signed"
            )
        schemes = ", ".join(sorted({str(o.get("scheme")) for o in supported}))
        raise ValueError(
            "This 402 offers no 'exact' payment on a supported network "
            f"(schemes offered: {schemes}); nothing was signed"
        )
    amount = option.get("amount") or option.get("maxAmountRequired")
    if not amount:
        raise ValueError("No amount found in payment requirements")
    return {
        "amount": amount,
        "recipient": option.get("payTo"),
        "network": option.get("network"),
        "asset": option.get("asset"),
        "scheme": option.get("scheme"),
        "maxTimeoutSeconds": option.get("maxTimeoutSeconds", 300),
        "extra": option.get("extra"),
        "resource": payment_required.get("resource"),
    }
